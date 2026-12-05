"""Diagnostics for hardware tests, for rsl_bridge: saves and loads go to python.txt
with the script line, so a test can check from the log that a load returns to the
line that was saved (runs 25-26)."""
import os
import time

import renpy

_report_load = False


def where():
    """file:line of the game's current statement (below any menu context)."""
    try:
        node = renpy.game.script.lookup(renpy.game.contexts[0].current)
        return "%s:%d" % (node.filename, node.linenumber)
    except Exception as e:   # a diagnostic must never break a save or load
        return "unknown (%r)" % e


def _after_load():
    # Ren'Py runs this inside its _after_load label (00start.rpy), so the game's line is
    # only current at the next interaction: report_load() logs it there (run 25 logged 00start).
    global _report_load
    _report_load = True


def report_load():
    """Called by rsl_bridge.step() at every poll, so at the first interaction after a load."""
    global _report_load
    if _report_load:
        _report_load = False
        print("rsl: loaded, now at %s" % where(), flush=True)


# Movie-path diagnostics for the video fault: the texture-identity trace wraps
# renpy.display.video.get_movie_texture (call sites resolve the module global at
# runtime, so reassignment is live). It counts frames and texture-object switches:
# the user-observed flicker alternates between the movie frame and a stale still,
# which should show up as high switch counts or id churn. The 30 s line reads the
# accounting added to renpy/pygame/surface.pyx (patches/0002): leak_warns counts
# the not-owned warning branch, where the ffmedia frame wrappers collect.

_movie = {"calls": 0, "t0": None, "prev": None, "switches": 0}

def movie_frames():
    return _movie["calls"]

def movie_switches():
    return _movie["switches"]

def movie_trace():
    video = renpy.display.video
    orig = video.get_movie_texture
    surfmod = renpy.pygame.surface

    def traced(channel, mask_channel=None, side_mask=False, mipmap=None):
        rv = orig(channel, mask_channel, side_mask, mipmap)
        s = _movie
        if s["t0"] is None:
            s["t0"] = time.monotonic()
        s["calls"] += 1
        tex = rv[0]
        tid = id(tex) if tex is not None else 0
        if s["prev"] is not None and tid != s["prev"]:
            s["switches"] += 1
        s["prev"] = tid
        now = time.monotonic()
        if now - s["t0"] >= 30.0:
            s["t0"] = now
            try:
                updates = renpy.gl2.gl2texture._pending_updates
            except AttributeError:
                updates = -1
            print("rsl: movie %d frames, %d texture switches, %d updates in 30 s" % (s["calls"], s["switches"], updates), flush=True)
            print("rsl: surfaces live=%s total=%s leakwarns=%s" % (
                getattr(surfmod, "live_count", "?"), getattr(surfmod, "total_size", "?"),
                getattr(surfmod, "leak_warns", "?")), flush=True)
            ex = renpy.gl2.gl2texture

            def _g(name):
                try:
                    return getattr(ex, name)
                except AttributeError:
                    return -1

            census = getattr(renpy.display.video, "_movie_census", None)
            census = census if census else { }
            try:
                mt = len(renpy.display.video.movie_textures)
            except Exception:
                mt = -1
            print("rsl: census b=reg%s/cfg%s/stall%s/none%s pops=L%s/P%s/N%s/F%s/T%d regs%s qlen=%s mt=%s" % (
                census.get("reg", "?"), census.get("create", "?"), census.get("stall", "?"), census.get("none", "?"),
                _g("_loads"), _g("_pendings"), _g("_nopends"), _g("_flavours"), _g("_pops"),
                _g("_regs"), _g("_last_queue_len"), mt), flush=True)
        if s["calls"] % 90 == 0:
            print("rsl: movie frame %d tex %s new %s" % (s["calls"], tid, int(bool(rv[1]))), flush=True)
        return rv

    traced._rsl = True
    video.get_movie_texture = traced

def _diag_enabled():
    """
    Diagnostics are OFF by default on the device: every print here is a
    python.txt write, and the movie trace alone emits ~12 lines/min during
    playback. Fault hunts re-enable them without a rebuild by dropping an
    empty rsl_debug.flag file into the game folder (the runtime can read
    its own gamedir - it cannot open arbitrary SD paths), or by setting
    RSL_DEBUG in the host environment.
    """
    try:
        if os.path.exists(os.path.join(renpy.config.gamedir, "rsl_debug.flag")):
            return True
    except Exception:
        pass
    return bool(os.environ.get("RSL_DEBUG"))

def install():
    """Runs from rsl_bridge's display setup, once the game's config exists."""
    if not _diag_enabled():
        return

    movie_trace()
    loadsave = renpy.loadsave
    if not getattr(loadsave.save, "_rsl", False):
        save, load = loadsave.save, loadsave.load

        def logged_save(slotname, *args, **kwargs):
            print("rsl: save %s at %s" % (slotname, where()), flush=True)
            return save(slotname, *args, **kwargs)

        def logged_load(filename):
            print("rsl: load %s" % filename, flush=True)
            return load(filename)
        logged_save._rsl = True
        loadsave.save = renpy.exports.save = logged_save   # renpy.save in game code is renpy.exports.save
        loadsave.load = renpy.exports.load = logged_load
    if _after_load not in renpy.config.after_load_callbacks:   # 00start.rpy resets the list at init
        renpy.config.after_load_callbacks.append(_after_load)
