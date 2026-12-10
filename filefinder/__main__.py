"""FileFinder command line.

    python -m filefinder                      open the window
    python -m filefinder index [--names-only] [--retry-failed]   build / refresh the index (Build-FileIndex.bat)
    python -m filefinder search WORDS... [--mode names|content|both] [-n 30]
    python -m filefinder stats                index size and state
    python -m filefinder watch                optional background service: live updates as files change (watcher.py)
"""
from __future__ import annotations

import argparse
import sys
import time


def main(argv=None) -> int:
    for s in (sys.stdout, sys.stderr):
        if s is not None and hasattr(s, "reconfigure"):
            s.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(prog="filefinder", description="Search file names and the text inside files.")
    sub = ap.add_subparsers(dest="cmd")
    p = sub.add_parser("index", help="build or refresh the index")
    p.add_argument("--names-only", action="store_true", help="skip reading inside files")
    p.add_argument("--retry-failed", action="store_true",
                   help="read again the files that failed or were too large before (after an update of FileFinder)")
    p = sub.add_parser("search", help="search the index")
    p.add_argument("words", nargs="+")
    p.add_argument("--mode", choices=["names", "content", "both"], default="both")
    p.add_argument("-n", type=int, default=30)
    sub.add_parser("stats", help="index size and state")
    sub.add_parser("gui", help="open the window (default)")
    sub.add_parser("watch", help="background service: keep the index up to date as files change")
    a = ap.parse_args(argv)

    if a.cmd in (None, "gui"):
        from .gui import run
        run()
        return 0

    from . import config, db, indexer, search
    if a.cmd == "watch":
        from . import watcher
        return watcher.serve()
    if a.cmd == "index":
        def report(st):
            if st.phase == "scanning":
                msg = f"scanning names: {st.scanned:,}"
            elif st.phase == "reading":
                msg = f"reading inside files: {st.content_done:,}/{st.content_total:,}"
            else:
                msg = st.phase
            print(f"\r{msg:<70}", end="", file=sys.stderr, flush=True)

        t0 = time.time()
        try:
            st = indexer.update(config.load(), report=report, content=not a.names_only,
                                retry_failed=a.retry_failed)
        except indexer.Busy as e:
            print(e, file=sys.stderr)
            return 1
        print(file=sys.stderr)
        print(f"{st.scanned:,} names scanned, {st.removed:,} removed, {st.content_done:,} files read "
              f"({st.content_ok:,} with text, {st.content_failed:,} failed, {st.online_only:,} online-only skipped) "
              f"in {time.time() - t0:.0f} s")
        for err in st.errors[:10]:
            print("  note:", err)
        if len(st.errors) > 10:
            print(f"  ... and {len(st.errors) - 10} more folders that could not be read")
        return 0

    con = db.connect()
    if a.cmd == "search":
        hits = search.search(con, " ".join(a.words), a.mode, limit=a.n)
        for h in hits[:a.n]:
            when = time.strftime("%Y-%m-%d", time.localtime(h.mtime))
            print(f"{when}  {h.path}")
            if h.snippet:
                print(f"            {h.snippet}")
        print(f"({len(hits)} shown)", file=sys.stderr)
    elif a.cmd == "stats":
        s = indexer.stats(con)
        last = time.strftime("%Y-%m-%d %H:%M", time.localtime(s["last_update"])) if s["last_update"] else "never"
        print(f"{s['files']:,} files, {s['folders']:,} folders; text indexed for {s['text_indexed']:,} files")
        print(f"read results: {s['content']}")
        print(f"last update: {last}; index: {s['db']} ({s['db_mb']} MB)")
        print(f"settings: {config.config_path()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
