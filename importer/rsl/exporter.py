"""Writing an analysed game into the library, on disk or over FTP."""
import contextlib
import ftplib
import json
import os
import shutil
import tempfile
import time
import unicodedata

from .common import ERRORS, Refused, examples
from .analysis import load
from .library import Ftp, fs_name, games_dir, in_game_folder, is_ftp, library_game, open_library
from .media import ART, FFPROBE, convert_art, find_tool, probe_video, reencode, within_limits
from .rpa import packable, PACKED, Rpa
from .tools import rmtree


PACKED_MAX = 2 << 30               # bytes per archive, well under FAT32's 4 GiB


def manifest_json(manifest):
    return json.dumps(manifest, indent=2, ensure_ascii=False) + "\n"


def copy_files(manifest, gamedir, files, extra, progress, put, workdir):
    """Passes every exported file to put(local path, rel, tick); a video to re-encode is
    written into workdir first, and packable() files go into PACKED archives built there.
    tick(fraction) reports progress within a file."""
    convert = manifest["performance"]["converted"]
    extra = extra or {}
    todo = list(dict.fromkeys([r for r, _ in files] + sorted(extra)))   # decompiled .rpy are in both
    recode = [r for r in todo if r in convert]
    rpa, count = None, 0

    def finish(done):
        rpa.close()
        rel = PACKED + ("-%d" % count if count > 1 else "") + ".rpa"
        progress(done, len(todo), rel, "")
        put(rpa.path, rel, lambda fraction: progress(done, len(todo), rel, ""))
        os.remove(rpa.path)

    try:
        for done, rel in enumerate(todo):
            source = extra.get(rel) or os.path.join(gamedir, *rel.split("/"))
            if rel in convert:
                progress(done, len(todo), rel, "re-encoding %d/%d" % (recode.index(rel) + 1, len(recode)))
                target = os.path.join(workdir, "reencoded" + os.path.splitext(rel)[1])
                codec, dims = convert[rel] if isinstance(convert[rel], tuple) else (convert[rel], None)
                probed = probe_video(find_tool(FFPROBE), source)   # its own rate, if ffprobe is here
                error = reencode(source, target, codec, dims, probed["fps"] if probed else None)
                if error:
                    del convert[rel]
                    manifest["performance"]["issues"].append("%s: re-encoding failed (%s); copied unchanged" % (rel, error))
                else:
                    source = target
            else:
                progress(done, len(todo), rel, "")
            if not packable(rel):
                put(source, rel, lambda fraction, done=done, rel=rel: progress(done + fraction, len(todo), rel, ""))
                continue
            if rpa and rpa.index and rpa.f.tell() + os.path.getsize(source) > PACKED_MAX:
                finish(done)
                rpa = None
            if rpa is None:
                count += 1
                rpa = Rpa(os.path.join(workdir, "packed.rpa"))
            rpa.add(unicodedata.normalize("NFC", rel), source)   # as a script spells it; macOS may hand back NFD
        if rpa:
            finish(len(todo))
    except BaseException:
        if rpa:
            rpa.f.close()   # workdir is removed by the caller, also on Windows
        raise
    progress(len(todo), len(todo), "", "")


def backup_export(export_dir, game_id, suffix, progress=None):
    """Copies an existing export's files into <switch>/rpynx-backups/exports/<id>-<suffix>-<stamp>,
    everything in the export but its game/saves (Ren'Py keeps saves across replaces, and they
    also live in saves/<id>). Checks the drive has room first and refuses without copying a byte
    when it has not, so --replace and --videos-only can call this just before they change
    anything, on the safe side of their one-way steps. progress(done, total, rel, note) tracks
    the copy. Returns the backup folder; raises Refused leaving nothing behind."""
    progress = progress or (lambda *a: None)
    loader = None
    p = os.path.abspath(export_dir)
    for _ in range(6):
        if os.path.basename(p).lower() == "renpy-loader":
            loader = p
            break
        p = os.path.dirname(p)
    if loader:
        # <out>/switch/renpy-loader/... -> backups next to the runtime backups
        # at <out>/switch/rpynx-backups.
        root = os.path.join(os.path.dirname(loader), "rpynx-backups", "exports")
    else:   # a tree set up by hand; keep the backup inside the export root
        root = os.path.join(export_dir, "rpynx-backups", "exports")
    if is_ftp(root):
        return None   # the other side of an FTP link is out of this process's reach
    todo, total = [], 0
    for base, dirs, names in os.walk(export_dir):
        if base == os.path.join(export_dir, "game"):
            dirs[:] = [d for d in dirs if d != "saves"]   # kept through replaces; also in saves/<id>
        for name in names:
            todo.append(os.path.join(base, name))
            total += os.path.getsize(os.path.join(base, name))
    os.makedirs(root, exist_ok=True)
    free = shutil.disk_usage(root).free
    if free < total:
        raise Refused("backing up %s first needs %s free on the card, only %s left; free some space "
                      "or skip the backup (--no-backup on the command line, the window's checkbox)"
                      % (human_bytes(total), human_bytes(free)))
    stamp = time.strftime("%Y%m%d-%H%M%S")
    backup = os.path.join(root, "%s-%s-%s" % (game_id, suffix, stamp))
    n = 1   # two replaces inside one minute
    while os.path.lexists(backup):
        n += 1
        backup = os.path.join(root, "%s-%s-%s-%d" % (game_id, suffix, stamp, n))
    os.makedirs(backup)
    try:
        for i, source in enumerate(sorted(todo)):
            target = os.path.join(backup, os.path.relpath(source, export_dir))
            os.makedirs(os.path.dirname(target), exist_ok=True)
            shutil.copyfile(source, target)
            progress(i + 1, len(todo), os.path.relpath(source, export_dir), "backing up")
        with open(os.path.join(backup, "RESTORE.txt"), "w", encoding="utf-8") as f:
            f.write("Backup of the rpynx export of %s made before it was replaced (%s).\n"
                    "To restore: quit the loader, delete games/%s on the card, and copy the\n"
                    "contents of this folder (game/, manifest.json, ...) back to games/%s/.\n"
                    % (game_id, time.strftime("%Y-%m-%d %H:%M"), game_id, game_id))
        progress(len(todo), len(todo), "", "backed up the previous export to %s" % backup)
    except BaseException:
        shutil.rmtree(backup, ignore_errors=True)   # nothing half-made stays behind a refusal
        raise
    return backup


def human_bytes(n):
    for unit, step in (("GB", 1000 ** 3), ("MB", 1000 ** 2), ("KB", 1000)):
        if n >= step:
            return "%.1f %s" % (n / step, unit)
    return "%d bytes" % n


def keep_chosen(manifest, art, old):
    """--replace: a cover the user chose before (in the window, with --cover or on the
    Switch) stays, unless this export brings a chosen one too. Updates manifest and art;
    returns the file names to keep from the old export."""
    keep = []
    for key in ART:
        name = old.get(key) if isinstance(old, dict) and old.get(key + "_custom") else None
        if in_game_folder(name) and "/" not in name and not manifest.get(key + "_custom"):
            manifest[key], manifest[key + "_custom"] = old[key], True
            art.pop(key, None)
            keep.append(old[key])
    return keep


def export(manifest, gamedir, files, out, replace, extra=None, progress=None, art=None, backup=False):
    """Writes games/<id>/game, manifest.json and the pictures in art ({key: path}, from
    make_art()). Refuses to overwrite unless replace; keeps game/saves (Ren'Py writes saves
    there too) and the pictures the user chose, and never touches saves/<id>.
    progress(done, total, rel, note) is called before each file, note being "re-encoding
    1/2" or ""; if it raises, the staged copy is removed and the old export stays as it was.
    Over FTP it is also called during an upload, with done + the fraction sent.
    A replace that gets backup=True copies the existing export to switch/rpynx-backups/exports/
    first (refusing the whole export if the card lacks the room), --no-backup leaves it off."""
    if manifest["status"] == "unsupported":
        raise Refused("not exported: no runtime can run this game")
    progress = progress or (lambda *a: None)
    manifest, art = dict(manifest), dict(art or {})   # what --replace keeps is this export's only
    if is_ftp(out):
        return ftp_export(manifest, gamedir, files, out, replace, extra, progress, art)
    games = games_dir(out)
    dest = os.path.join(games, manifest["id"])
    if os.path.lexists(dest) and not replace:
        raise Refused("%s already exists; pass --replace to update its game/ and manifest.json "
                      "(saves are kept)" % dest)
    if replace and backup and os.path.isdir(dest):
        backup_export(dest, manifest["id"], "pre-replace", progress)
    # -- pre-flight the card: room for the export (and, with the backup on, for that
    # second copy too - it lands before the swap and is about the same size), and on
    # FAT32 every file under its 4-GiB bar. Cheaper to refuse now than to die halfway
    # through a 2-GB copy.
    extra = extra or {}
    todo = list(dict.fromkeys([r for r, _ in files] + sorted(extra)))
    export_size = 0
    for rel in todo:
        source = extra.get(rel) or os.path.join(gamedir, *rel.split("/"))
        if os.path.isfile(source):
            export_size += os.path.getsize(source)
    if replace and backup and os.path.isdir(dest):
        for base, dirs, names in os.walk(dest):
            if base == os.path.join(dest, "game"):
                dirs[:] = [d for d in dirs if d != "saves"]   # what the backup copies
            export_size += sum(os.path.getsize(os.path.join(base, f)) for f in names)
    probe = dest if os.path.isdir(dest) else out
    while probe and not os.path.isdir(probe):
        probe = os.path.dirname(probe)   # the card's folder may not exist yet; its drive does
    free = shutil.disk_usage(probe or os.path.abspath(out)).free
    if free < export_size:
        raise Refused("the card needs %s for this export%s and only %s is free; free some "
                      "space and rerun" % (human_bytes(export_size),
                                           " (export + backup)" if replace and backup else "",
                                           human_bytes(free)))
    fat = fs_name(out)
    if fat == "FAT32":
        fat32_cap = (4 << 30) - 1
        big = [("%s (%s)" % (rel, human_bytes(os.path.getsize(source))))
               for rel, source in ((rel, extra.get(rel) or os.path.join(gamedir, *rel.split("/")))
                                   for rel in todo)
               if os.path.isfile(source) and os.path.getsize(source) > fat32_cap]
        if big:
            raise Refused("%s is FAT32: files cannot exceed 4 GiB-1 there, and %s is over; "
                          "pack or split such files by hand first"
                          % (os.path.abspath(out)[:3] or out, examples(big, 2)))
    try:
        with open(os.path.join(dest, "manifest.json"), encoding="utf-8") as f:
            keep_chosen(manifest, art, json.load(f))   # the kept files stay where they are
    except (OSError, ValueError):
        pass
    os.makedirs(games, exist_ok=True)
    stage = tempfile.mkdtemp(prefix=".rsl-import-", dir=games)   # same volume: renames are atomic
    try:
        new = os.path.join(stage, "game")

        def put(source, rel, tick):
            target = os.path.join(new, *rel.split("/"))
            os.makedirs(os.path.dirname(target), exist_ok=True)
            shutil.copyfile(source, target)
        copy_files(manifest, gamedir, files, extra, progress, put, stage)
        os.makedirs(new, exist_ok=True)
        for key, path in art.items():
            shutil.copyfile(path, os.path.join(stage, manifest[key]))
        with open(os.path.join(stage, "manifest.json"), "w", encoding="utf-8") as f:
            f.write(manifest_json(manifest))
        os.makedirs(dest, exist_ok=True)
        old = os.path.join(dest, "game")
        if os.path.isdir(os.path.join(old, "saves")):
            os.rename(os.path.join(old, "saves"), os.path.join(new, "saves"))
        if os.path.lexists(old):
            os.rename(old, os.path.join(stage, "old-game"))
        os.rename(new, old)
        for key in art:
            os.replace(os.path.join(stage, manifest[key]), os.path.join(dest, manifest[key]))
        os.replace(os.path.join(stage, "manifest.json"), os.path.join(dest, "manifest.json"))
    finally:
        rmtree(stage)
    return dest


def videos_only(source, tmp, progress=None, backup=False):
    """--videos-only: re-encode an existing export's oversized or over-fps videos in place,
    without touching the rest of the export. source is the export root (the games/<id>/
    folder): its game tree is scanned as a source, every conversion is written back into
    game/ as a loose copy (Ren'Py loads loose files before the archive's), and the export's
    manifest is updated in place. The archive member stays for the PC game; a copy already
    in game/ that is within the Switch's limits is kept as is (it shadows the archive).
    With backup=True the game/ is copied to switch/rpynx-backups/exports/ first, before
    anything is written into it. Returns the summary line for the CLI."""
    with open(os.path.join(source, "manifest.json"), encoding="utf-8") as f:
        exported = json.load(f)
    manifest, gamedir, files, extra = load(source, tmp, exported["id"], optimize=True)
    convert = manifest["performance"]["converted"]
    if not convert:
        return "%s: all its videos are already within the Switch's limits" % exported["id"]
    backup_dir = None
    if backup and os.path.isdir(os.path.join(source, "game")):
        backup_dir = backup_export(source, exported["id"], "pre-videos", progress)
    ffprobe = find_tool(FFPROBE)
    total, encoded, shadowed, failed, errors = len(convert), [], [], [], {}
    for done, rel in enumerate(sorted(convert)):
        progress(done, total, rel, "re-encoding %d/%d" % (done + 1, total))
        target = os.path.join(gamedir, *rel.split("/"))
        os.makedirs(os.path.dirname(target), exist_ok=True)   # loose copies may live in new directories
        if ffprobe and os.path.exists(target) and within_limits(probe_video(ffprobe, target)):
            shadowed.append(rel)   # an in-game copy already plays instead of the archive
            continue
        codec, dims = convert[rel] if isinstance(convert[rel], tuple) else (convert[rel], None)
        encode_from = extra.get(rel) or target
        probed = probe_video(ffprobe, encode_from)
        error = reencode(encode_from, target, codec, dims, probed["fps"] if probed else None)
        if error is None:
            encoded.append(rel)
        else:
            failed.append(rel)
            errors[rel] = error
    progress(total, total, "", "")
    if encoded:
        exported["performance"]["converted"] = {rel: convert[rel] for rel in encoded}
        exported["warnings"] = exported.get("warnings", []) + [
            "in place (--videos-only): %d of %d oversized or over-fps videos re-encoded to the "
            "1280x720 screen as loose overrides inside game/" % (len(encoded), total)]
    if shadowed:
        fixed = "in place (--videos-only): an earlier pass already left within-limits copies in game/"
        if not any(w.startswith("in place (--videos-only): an earlier pass")
                   for w in exported.get("warnings", [])):
            exported["warnings"] = exported.get("warnings", []) + [fixed]
    if failed:
        exported["performance"]["issues"] = exported.get("performance", {}).get("issues", []) + [
            "%s: in-place re-encoding failed (%s)" % (rel, errors[rel]) for rel in failed]
    with open(os.path.join(source, "manifest.json"), "w", encoding="utf-8") as f:
        f.write(manifest_json(exported))
    parts = ["re-encoded %d" % len(encoded) if encoded else "nothing re-encoded"]
    if shadowed:
        parts.append("kept %d in-game copies" % len(shadowed))
    if failed:
        parts.append("%d FAILED (%s)" % (len(failed), errors[failed[0]]))
    summary = "%s: %s (of %d)" % (exported["id"], ", ".join(parts), total)
    if backup_dir:
        summary += "; the previous game/ is backed up to %s" % backup_dir
    return summary


def ftp_export(manifest, gamedir, files, out, replace, extra, progress, art):
    """export() to the Switch: uploads into games/.uploading-<id>, then renames it into
    place. The previous version waits in games/.old-<id> until its game/saves and chosen
    pictures are moved over."""
    gid = manifest["id"]
    dest, stage, old = "games/" + gid, "games/.uploading-" + gid, "games/.old-" + gid
    with contextlib.closing(Ftp(out)) as ftp:
        have = ftp.entries("games")
        if gid in have and not replace:
            raise Refused("%s/%s already exists; replace it to update its game/ and manifest.json "
                          "(saves are kept)" % (games_dir(out), gid))
        if ".old-" + gid in have:
            raise Refused("%s/.old-%s is left from an update that stopped half way and may hold saves "
                          "(game/saves); move what you need out of it, delete it, then try again"
                          % (games_dir(out), gid))
        if ".uploading-" + gid in have:
            ftp.rmtree(stage)   # a cancelled or failed upload; it never holds saves
        keep = keep_chosen(manifest, art, library_game(ftp, gid)) if gid in have else []
        # The sources' size: what is sent, give or take a re-encoded video and the archive index.
        extra = extra or {}
        ftp.announce(sum(os.path.getsize(extra.get(rel) or os.path.join(gamedir, *rel.split("/")))
                         for rel in dict.fromkeys([r for r, _ in files] + sorted(extra)))
                     + sum(os.path.getsize(p) for p in art.values()))
        try:
            work = tempfile.mkdtemp(prefix="rsl-import-")
            try:
                copy_files(manifest, gamedir, files, extra, progress,
                           lambda source, rel, tick: ftp.put(source, stage + "/game/" + rel, tick), work)
            finally:
                rmtree(work)
            for key, path in art.items():
                ftp.put(path, stage + "/" + manifest[key])
            ftp.mkdirs(stage + "/game")
            ftp.write(stage + "/manifest.json", manifest_json(manifest).encode("utf-8"))
        except BaseException:
            ftp.close()   # it may be mid-transfer: clean up over a new connection
            with contextlib.suppress(*ERRORS), contextlib.closing(Ftp(out)) as again:
                again.rmtree(stage)
            raise
        try:
            if gid in have:
                ftp.rename(dest, old)
            ftp.rename(stage, dest)
            if gid in have:
                if "saves" in ftp.entries(old + "/game"):
                    ftp.rename(old + "/game/saves", dest + "/game/saves")
                for name in keep:
                    if name in ftp.entries(old):
                        ftp.rename(old + "/" + name, dest + "/" + name)
                ftp.rmtree(old)
        except ftplib.all_errors as e:
            raise Refused("the upload is complete, but moving it into place stopped (%s). In %s, "
                          ".uploading-%s is the new copy and .old-%s the previous one with its game/saves"
                          % (e, games_dir(out), gid, gid))
    return games_dir(out) + "/" + gid


def set_art(out, game_id, key, image):
    """A cover the user chose for a game already in the library: image made
    into games/<id>/<key>.jpg and named in its manifest.json as chosen, so that an export
    with --replace keeps it."""
    work = tempfile.mkdtemp(prefix="rsl-art-")
    try:
        path = os.path.join(work, key + ".jpg")
        error = convert_art(image, path, ART[key])
        if error:
            raise Refused("%s: %s" % (os.path.basename(image), error))
        with contextlib.closing(open_library(out)) as lib:
            manifest = library_game(lib, game_id)
            if manifest is None:
                raise Refused("%s has no manifest.json, which names the pictures; export it with "
                              "the importer first" % game_id)
            with open(path, "rb") as f:
                lib.write("games/%s/%s.jpg" % (game_id, key), f.read())
            manifest[key], manifest[key + "_custom"] = key + ".jpg", True
            lib.write("games/%s/manifest.json" % game_id, manifest_json(manifest).encode("utf-8"))
    finally:
        rmtree(work)
