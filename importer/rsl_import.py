#!/usr/bin/env python3
"""rpynx importer (Milestone 5).

Analyses a DRM-free Ren'Py game (folder, .zip, .7z or .rar), writes a compatibility
report and, with --out, an SD-ready tree:

    <out>/switch/renpy-loader/games/<id>/game/...
    <out>/switch/renpy-loader/games/<id>/manifest.json

--out ftp://HOST:PORT uploads the same tree to the Switch over FTP: the loader's own server
(+ > Add games over Wi-Fi) or sphaira's.

Standard library only; runs on Python 3.9+ on Windows, macOS (/usr/bin/python3) and
Linux. This file is the command line; the code is the rsl/ package next to it (rsl/__init__.py
lists its parts), and importer/rsl_import_gui.py is a window over the same package. It never executes
game code, never unpickles anything and never writes to the source. The optional --decompile
hands copies of .rpyc files to unrpyc, run in its own process. See docs/IMPORTER.md.

usage: python3 importer/rsl_import.py SOURCE [--out DIR] [--id ID] [--replace] [--cover IMAGE]
"""
import argparse
import os
import sys
import tempfile

from rsl import (DECOMPILERS, ERRORS, align_pc_engine, export, games_dir, human_bytes, ID_MAX, load,
                 make_art, make_id, report, rmtree, TOOL_DIRS, verify_export, videos_only, delete_game,
                 exported_games, save_direction)


def main(argv=None):
    ap = argparse.ArgumentParser(description="Analyse a Ren'Py game and export it for rpynx on the Switch.")
    ap.add_argument("source", nargs="?", help="game folder, .zip, .7z or .rar; with --videos-only "
                                                "or --verify: the export root (the games/<id>/ folder)")
    ap.add_argument("--out", help="export root, e.g. the SD card, or ftp://HOST:PORT for the Switch over "
                                  "FTP (the loader's Add games over Wi-Fi, or sphaira); writes switch/renpy-loader/games/<id>")
    ap.add_argument("--id", help="game id (folder name); default from the title; with --verify/--debug: the game on the target")
    ap.add_argument("--replace", action="store_true", help="update an existing export (saves are kept)")
    ap.add_argument("--no-backup", action="store_true",
                    help="--replace and --videos-only copy the export they change to "
                         "switch/rpynx-backups/exports first; pass this to skip that (e.g. on a "
                         "second replace within minutes of the first)")
    ap.add_argument("--list", action="store_true",
                    help="list what the target holds (id, title, version, status, optimized videos, "
                         "size, save direction) instead of importing; needs --out")
    ap.add_argument("--align", metavar="ENGINE_DIR",
                    help="SOURCE is a PC game install: replace its lib/ and renpy/ with the renpy "
                         "8.5.3 distribution in ENGINE_DIR, backing the old engine up first, so "
                         "Switch saves load in the PC copy too")
    ap.add_argument("--verify", action="store_true",
                    help="check an existing export - manifest, boot entry, the optimized-to-loose "
                         "videos, cover - and exit 1 with the problems found; SOURCE is the export "
                         "root, or --out with --id")
    ap.add_argument("--remove", metavar="ID",
                    help="remove that game from the target (needs --out); a dry run unless --yes")
    ap.add_argument("--saves", action="store_true",
                    help="with --remove --yes: delete the game's saves/<id>/ too")
    ap.add_argument("--yes", action="store_true", help="with --remove: actually delete")
    ap.add_argument("--debug", choices=("on", "off"), metavar="on|off",
                    help="write or remove the game-folder flag that turns the loader runtime's "
                         "diagnostics on (the movie trace and census lines; silent without it); "
                         "needs --out and --id")
    ap.add_argument("--optimize", action="store_true",
                    help="re-encode videos above 30 fps at 30 fps (same size, needs FFmpeg)")
    ap.add_argument("--videos-only", action="store_true",
                    help="re-encode the oversized or over-fps videos of an existing export in place "
                         "(loose overrides inside its game/); SOURCE is that export root "
                         "(the games/<id>/ folder); nothing else is touched; needs FFmpeg")
    ap.add_argument("--recompile", action="store_true",
                    help="Python 2 game with .rpy sources: export without .rpyc for Ren'Py 8 to recompile")
    ap.add_argument("--decompile", action="store_true",
                    help="--recompile, and first rebuild .rpy for .rpyc that have none, with the "
                         "--decompiler, run as a separate process")
    ap.add_argument("--decompiler", choices=DECOMPILERS,
                    help="with --decompile: unrpyc (default; third_party/unrpyc/fetch.sh) or rpycdec "
                         "(pip install rpycdec, Python 3.10+); docs/IMPORTER.md compares them")
    ap.add_argument("--rpycdec-python", metavar="PYTHON",
                    help="Python 3.10+ interpreter that has rpycdec installed; default: rpycdec on PATH")
    ap.add_argument("--cover", metavar="IMAGE",
                    help="the game's cover in the loader, any picture FFmpeg reads (a 2:3 poster suits it "
                         "best; other shapes are cut from the middle); default: the middle of its menu art. "
                         "--replace keeps a cover chosen before")
    ap.add_argument("--tools", metavar="DIR", help="folder with ffmpeg/ffprobe or 7z, if they are not on PATH")
    a = ap.parse_args(argv)
    if a.id is not None and make_id(a.id) != a.id:
        ap.error("--id must be lowercase a-z, 0-9 and '-', at most %d chars (try %r)" % (ID_MAX, make_id(a.id)))
    if a.videos_only and (a.out or a.replace or a.optimize or a.id or a.recompile or a.decompile or a.cover):
        ap.error("--videos-only re-encodes an export in place; only SOURCE (the export root) is used")
    for stream in (sys.stdout, sys.stderr):   # a Windows code page cannot encode every title
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    if a.decompiler and not a.decompile:
        ap.error("--decompiler needs --decompile")
    if a.rpycdec_python and a.decompiler != "rpycdec":
        ap.error("--rpycdec-python needs --decompile --decompiler rpycdec")
    if a.tools:
        TOOL_DIRS[:] = [a.tools]

    def show(done, total, rel, note):
        if note:
            print("  %s: %s" % (note, rel), flush=True)

    modes = [n for n, v in (("list", a.list), ("verify", a.verify), ("remove", a.remove),
                            ("align", a.align), ("debug", a.debug)) if v]
    if len(modes) > 1:
        ap.error("--list, --verify, --remove, --align and --debug are separate modes; use one at a time")
    if a.align:
        if a.out:
            ap.error("--align works on the PC copy; --out is not involved")
        if not a.source:
            ap.error("--align needs SOURCE: the PC game install folder (with lib/ and renpy/)")
        try:
            r = align_pc_engine(a.source, a.align, show)
        except ERRORS as e:
            print("error: %s" % e, file=sys.stderr)
            return 1
        print("Backed up the old engine (renpy %s) to %s" % (r["current"], r["backup"]), flush=True)
        print("Aligned to renpy %s: %s" % (r["new"], r["text"]), flush=True)
        return 0
    if a.list:
        if not a.out:
            ap.error("--list needs --out")
        found = exported_games(a.out)
        if not found:
            print("no games in %s" % games_dir(a.out), flush=True)
            return 0
        for game_id, m in found:
            if not m:
                print("%-24s %s" % (game_id, "no manifest.json (copied by hand?)"))
                continue
            size = 0
            for base, _, names in os.walk(os.path.join(games_dir(a.out), game_id)):
                size += sum(os.path.getsize(os.path.join(base, n)) for n in names)
            conv = len((m.get("performance") or {}).get("converted") or {})
            verdict = save_direction(m.get("renpy_version"))[0]
            print("%-24s %-30s %-12s converted=%-4d saves=%-14s %s" % (
                game_id, "%s %s" % (m.get("title", "?"), m.get("version", "")),
                m.get("status", "?"), conv, verdict, human_bytes(size)), flush=True)
        return 0
    if a.verify:
        root = a.source or (os.path.join(games_dir(a.out), a.id) if a.out and a.id else None)
        if not root or not os.path.isdir(root):
            ap.error("--verify needs an export root: SOURCE (the games/<id>/ folder) or --out with --id")
        problems = verify_export(root)
        if problems:
            for p in problems:
                print("problem: %s" % p, file=sys.stderr, flush=True)
            return 1
        print("%s: verified, no problems found" % os.path.basename(os.path.normpath(root)), flush=True)
        return 0
    if a.remove:
        if not a.out:
            ap.error("--remove needs --out")
        dest = os.path.join(games_dir(a.out), a.remove)
        if not os.path.isdir(dest):
            print("no game %s in %s" % (a.remove, games_dir(a.out)), file=sys.stderr, flush=True)
            return 1
        if not a.yes:
            print("[dry run] would remove %s%s; rerun with --yes to delete"
                  % (dest, " and its saves/%s/ folder too" % a.remove if a.saves else ""), flush=True)
            return 0
        delete_game(a.out, a.remove, a.saves)
        print("removed %s%s" % (dest, " and its saves" if a.saves else ""), flush=True)
        return 0
    if a.debug:
        if not (a.out and a.id):
            ap.error("--debug needs --out and --id")
        flag = os.path.join(games_dir(a.out), a.id, "game", "rsl_debug.flag")
        if a.debug == "on":
            os.makedirs(os.path.dirname(flag), exist_ok=True)
            with open(flag, "w", encoding="utf-8") as f:
                f.write("diagnostics enabled\n")
            print("diagnostics ON for %s: the runtime writes its movie trace and census "
                  "lines to python.txt" % a.id, flush=True)
        elif os.path.lexists(flag):
            os.remove(flag)
            print("diagnostics OFF for %s: quiet default boots" % a.id, flush=True)
        else:
            print("diagnostics are already off for %s" % a.id, flush=True)
        return 0

    if a.videos_only:
        tmp = tempfile.mkdtemp(prefix="rsl-videos-")
        try:
            print(videos_only(a.source, tmp, show, not a.no_backup), flush=True)
        except ERRORS as e:
            print("error: %s" % e, file=sys.stderr)
            return 1
        finally:
            rmtree(tmp)
        return 0

    if not a.source:
        ap.error("a source is required: a game folder, .zip, .7z or .rar (or use --list, "
                 "--verify, --remove, --debug, --videos-only)")
    tmp = tempfile.mkdtemp(prefix="rsl-import-")
    try:
        decompile = (a.decompiler or DECOMPILERS[0]) if a.decompile else None
        manifest, gamedir, files, extra = load(a.source, tmp, a.id, a.recompile, a.optimize, decompile,
                                               a.rpycdec_python)
        art = make_art(manifest, gamedir, files, tmp, a.cover)
        print(report(manifest), flush=True)
        if a.out:
            print("Exported to %s" % export(manifest, gamedir, files, a.out, a.replace, extra, show, art,
                                            not a.no_backup))
        return 0
    except ERRORS as e:
        print("error: %s" % e, file=sys.stderr)
        return 1
    finally:
        rmtree(tmp)


if __name__ == "__main__":
    sys.exit(main())
