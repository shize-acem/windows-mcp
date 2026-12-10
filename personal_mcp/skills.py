r"""Agent skills kept in this repo (skills/<name>/SKILL.md), so they move with git to another computer.

The MCP serves them (list_skills / get_skill tools and one MCP prompt per skill), and
    .venv\Scripts\python.exe -m personal_mcp.skills --install
copies them into %USERPROFILE%\.claude\skills\<name>\ so Claude Code offers them as /<name>. An existing copy that
differs is kept as SKILL.md.bak-<time> before it is replaced; identical copies are left alone.
"""
from __future__ import annotations

import re
import shutil
import sys
import time
from pathlib import Path

from .paths import PROJECT

SKILLS = PROJECT / "skills"
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


def _front(text: str) -> dict:
    m = re.match(r"^---\s*\n(.*?)\n---\s*\n", text, re.S)
    out = {}
    for line in (m.group(1).splitlines() if m else []):
        if ":" in line:
            k, v = line.split(":", 1)
            out[k.strip()] = v.strip()
    return out


def list_skills() -> list[dict]:
    res = []
    for f in sorted(SKILLS.glob("*/SKILL.md")):
        fm = _front(f.read_text(encoding="utf-8"))
        res.append({"name": fm.get("name") or f.parent.name, "folder": f.parent.name,
                    "description": fm.get("description", ""), "path": str(f)})
    return res


def get_skill(name: str) -> str:
    if not NAME_RE.match(name or ""):
        raise ValueError("Skill names are lower-case letters, digits, '-' or '_'.")
    f = SKILLS / name / "SKILL.md"
    if not f.is_file():
        raise ValueError(f"No skill {name!r}; available: {', '.join(s['folder'] for s in list_skills()) or 'none'}.")
    return f.read_text(encoding="utf-8")


def install(dest: Path | None = None) -> list[str]:
    dest = dest or Path.home() / ".claude" / "skills"
    done = []
    for s in list_skills():
        src = SKILLS / s["folder"]
        tgt = dest / s["folder"]
        tgt.mkdir(parents=True, exist_ok=True)
        for f in src.rglob("*"):
            if f.is_dir():
                continue
            t = tgt / f.relative_to(src)
            t.parent.mkdir(parents=True, exist_ok=True)
            if t.exists() and t.read_bytes() == f.read_bytes():
                done.append(f"{s['folder']}/{f.name}: up to date")
                continue
            if t.exists():
                t.rename(t.with_name(t.name + time.strftime(".bak-%Y%m%d-%H%M%S")))
            shutil.copy2(f, t)
            done.append(f"{s['folder']}/{f.name}: installed -> {t}")
    return done


if __name__ == "__main__":
    if "--install" in sys.argv:
        for line in install():
            print(line)
    else:
        for s in list_skills():
            print(f"{s['name']}: {s['description'][:100]}")
