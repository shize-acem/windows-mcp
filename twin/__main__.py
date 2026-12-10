"""Command line for digital twins (see twin/__init__.py)."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import build, export, model, recordings_dir, twins_dir


def _rate():
    """The level the personal-pc MCP gives a control now (read-only use of its rules), or None."""
    try:
        from personal_mcp import policy, safety
        pol = policy.Policy()

        def rate(app, ctype, name):
            r = safety.rate_control(pol.app_for(app), ctype, name)
            return r.level, r.basis
        return rate
    except Exception:  # noqa: BLE001
        return None


def _folder(arg: str) -> Path:
    p = Path(arg)
    return p if p.is_absolute() or p.exists() else recordings_dir() / arg


def main(argv=None) -> int:
    for s in (sys.stdout, sys.stderr):
        if s is not None and hasattr(s, "reconfigure"):
            s.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(prog="python -m twin", description="Digital twins of recorded desktop workflows.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("build")
    p.add_argument("name")
    p.add_argument("recordings", nargs="+", help="recording folders (or their names in the recordings folder)")
    p.add_argument("--typed", action="store_true", help="include typed text examples (if they were logged)")
    p.add_argument("--no-frames", action="store_true")
    p = sub.add_parser("check")
    p.add_argument("name")
    p.add_argument("recording")
    p = sub.add_parser("simulate")
    p.add_argument("name")
    p.add_argument("--runs", type=int, default=1000)
    sub.add_parser("list")
    a = ap.parse_args(argv)
    if a.cmd == "build":
        recs = [model.load_recording(_folder(r)) for r in a.recordings]
        t = build.build(recs, a.name, include_typed=a.typed)
        folder = export.save(t, twins_dir(), _rate(), frames=not a.no_frames)
        print(f"Twin '{a.name}': {len(t['steps'])} steps from {len(recs)} recording(s) -> {folder}")
    elif a.cmd == "check":
        t = export.load_twin(twins_dir(), a.name)
        print(json.dumps(build.check(t, model.load_recording(_folder(a.recording))), indent=1, ensure_ascii=False))
    elif a.cmd == "simulate":
        print(json.dumps(build.simulate(export.load_twin(twins_dir(), a.name), a.runs), indent=1))
    elif a.cmd == "list":
        for f in sorted(recordings_dir().glob("*/*.events.jsonl")):
            print("recording:", f.parent.name)
        for f in sorted(twins_dir().glob("*/v[0-9][0-9][0-9]")):
            print("twin:", f.parent.name, f.name)
    return 0


if __name__ == "__main__":
    sys.exit(main())
