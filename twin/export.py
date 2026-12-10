"""Outputs of a twin, saved in a versioned folder (never overwritten):

    <twins folder>/<name>/v001/
        twin.json          the model (build.build)
        sop.md             a step-by-step procedure with a picture of each step (keyframes/)
        process.mmd        the process graph as a Mermaid flowchart (GitHub, VS Code and Obsidian draw it)
        plan.json          a replay plan for the personal-pc MCP: each action as a tool call with its expected
                           safety level, and what needs the person's approval
        SKILL.draft.md     a draft agent skill for this workflow (the person reviews it before it becomes a skill)
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

KEYS = {"Enter": "{ENTER}", "Esc": "{ESC}", "Tab": "{TAB}", "Backspace": "{BACKSPACE}", "Delete": "{DELETE}",
        "Space": "{SPACE}", "Up": "{UP}", "Down": "{DOWN}", "Left": "{LEFT}", "Right": "{RIGHT}", "Home": "{HOME}",
        "End": "{END}", "PgUp": "{PGUP}", "PgDn": "{PGDN}", "Insert": "{INSERT}"}
MODS = {"Ctrl": "^", "Alt": "%", "Shift": "+"}


def safe_name(s: str) -> str:
    s = re.sub(r"[^\w\-]+", "_", s or "").strip("_")
    return s[:60] or "workflow"


def to_pywinauto(keys: str) -> str | None:
    """"Ctrl+Shift+S" -> "^+s"; "Enter" -> "{ENTER}"; None if it can't be sent (Win key)."""
    parts = keys.split("+") if keys != "+" else ["+"]
    *mods, key = parts if parts else [""]
    if "Win" in mods:
        return None
    out = "".join(MODS.get(m, "") for m in mods)
    if key in KEYS:
        return out + KEYS[key]
    m = re.fullmatch(r"F(\d{1,2})", key)
    if m:
        return out + "{F" + m.group(1) + "}"
    if len(key) == 1:
        return out + ("{%s}" % key if key in "+^%~(){}[]" else key.lower())
    return None


# ------------------------------------------------------------------ replay plan
def plan(twin: dict, rate=None) -> dict:
    """Each canonical action as a personal-pc MCP call. rate(app, type, name) -> (level, basis) gives the level the
    MCP would apply now (None: unknown). Steps an MCP tool can't do are marked manual."""
    steps, approvals = [], []
    for s in twin["steps"]:
        calls = []
        for a in s["actions"]:
            c = a.get("control") or {}
            call: dict = {"do": a["describe"], "app": a.get("app", "")}
            if a["kind"] in ("click", "double-click") and c.get("name"):
                call.update(tool="click_element", find={"name_regex": "^" + re.escape(c["name"]) + "$",
                                                        "control_type": c.get("type", "")})
                if a["kind"] == "double-click":
                    call["note"] = "double-click: if one click_element is not enough, click_at(..., double=True)"
                if rate:
                    call["level"], call["basis"] = rate(a.get("app", ""), c.get("type", ""), c["name"])
            elif a["kind"] in ("click", "double-click"):
                call.update(tool="click_at", level="L3", note="no control was recorded: find it with get_ui_tree / "
                            "screenshot first (screen positions change); click_at is the last resort")
            elif a["kind"] == "mcp":
                call.update(tool=a.get("tool", ""))
                if c.get("name") or c.get("type"):
                    call["find"] = {"name_regex": "^" + re.escape(c.get("name", "")) + "$",
                                    "control_type": c.get("type", "")}
                    if rate and c.get("name"):
                        call["level"], call["basis"] = rate(a.get("app", ""), c.get("type", ""), c["name"])
            elif a["kind"] == "typing":
                call.update(tool="type_text", text="<parameter>", note="or set_text on the field (short fields)")
            elif a["kind"] in ("shortcut", "key"):
                k = to_pywinauto(a.get("keys", ""))
                if k is None:
                    call.update(tool=None, manual=True, note="key can't be sent by the MCP")
                else:
                    call.update(tool="send_keys", keys=k, level="L3", basis="send_keys is always L3")
            elif a["kind"] == "scroll":
                call.update(tool=None, note="no scrolling needed: UI Automation finds controls that are off screen "
                            "(or use reveal)")
            else:      # drag
                call.update(tool=None, manual=True, note="drags have no MCP tool: the person does this one")
            if call.get("level") == "L3" or call.get("manual"):
                approvals.append({"step": s["title"], "do": a["describe"],
                                  "why": "manual" if call.get("manual") else call.get("basis") or call.get("note", "L3")})
            if call.get("level") == "L4":
                call["manual"] = True
                approvals.append({"step": s["title"], "do": a["describe"], "why": "L4 Never: the person does this"})
            calls.append(call)
        steps.append({"step": s["title"], "apps": s["apps"], "calls": calls})
    return {"twin": twin["name"], "steps": steps, "needs_person": approvals,
            "parameters": [p for s in twin["steps"] for p in s["parameters"]]}


# ------------------------------------------------------------------ documents
def mermaid(twin: dict) -> str:
    ids = {s["key"]: f"s{i}" for i, s in enumerate(twin["steps"])}
    ids.update(START="START", END="END")
    lines = ["flowchart TD", "    START((start))", "    END((end))"]
    for s in twin["steps"]:
        title = s["title"].replace('"', "'")
        lines.append(f'    {ids[s["key"]]}["{title}<br/>~{s["duration"].get("mean", 0):.0f} s"]')
    for t in twin["transitions"]:
        if t["from"] in ids and t["to"] in ids:
            lines.append(f'    {ids[t["from"]]} -->|{t["count"]}| {ids[t["to"]]}')
    return "\n".join(lines) + "\n"


def sop(twin: dict, frames: dict[str, str] | None = None) -> str:
    frames = frames or {}
    d = twin["duration"]
    out = [f"# {twin['name']}", "",
           f"Built {twin['built']} from {len(twin['recordings'])} recording(s); usually takes "
           f"{d.get('mean', 0):.0f} s (from {d.get('min', 0):.0f} to {d.get('max', 0):.0f} s).", ""]
    for i, s in enumerate(twin["steps"], 1):
        sd = s["duration"]
        out += [f"## {i}. {s['title']}", "",
                f"*{', '.join(s['apps']) or 'agent'} · about {sd.get('mean', 0):.0f} s · seen in "
                f"{s['occurrences']} of {len(twin['recordings'])} recording(s)"
                + (f" · {s['variants']} ways of doing it" if s["variants"] > 1 else "") + "*", ""]
        if s["key"] in frames:
            out += [f"![{s['title']}]({frames[s['key']]})", ""]
        out += [f"{j}. {a['describe']}" for j, a in enumerate(s["actions"], 1)] or ["(no recorded actions)"]
        out.append("")
    out += ["## Process", "", "```mermaid", mermaid(twin).rstrip(), "```", ""]
    return "\n".join(out)


def skill_draft(twin: dict, p: dict) -> str:
    name = safe_name(twin["name"]).lower().replace("_", "-")
    apps = sorted({a for s in twin["steps"] for a in s["apps"]})
    out = ["---", f"name: {name}",
           f"description: Perform the '{twin['name']}' workflow ({', '.join(apps)}) through the personal-pc MCP, "
           f"following the steps recorded by the person. DRAFT generated from {len(twin['recordings'])} recording(s); "
           "review before use.", "---", "", f"# {twin['name']} (draft from recordings)", "",
           "Generated by the digital twin (twin/). Check every step, replace <parameter> values, and remove what "
           "should not be automated.", "", "## Before starting",
           "1. `operating_mode` (needs user or supervisor mode).",
           "2. `list_windows`; open the programs if needed (`open_app`).",
           "3. Optional: record the run (`recorder_open`, `recorder_area`, `recorder_start`) and compare it with "
           "the twin afterwards (`twin_check`).", "", "## Steps"]
    for i, s in enumerate(p["steps"], 1):
        out.append(f"{i}. **{s['step']}** ({', '.join(s['apps']) or 'agent'})")
        for c in s["calls"]:
            if c.get("manual") or not c.get("tool"):
                out.append(f"   - {c['do']}: {c.get('note', 'ask the person to do this')}")
            elif c.get("find"):
                f = c["find"]
                out.append(f"   - {c['do']}: `find_elements(name_regex=\"{f['name_regex']}\", control_type="
                           f"\"{f['control_type']}\")`, then `{c['tool']}`" + (f" ({c['level']})" if c.get("level")
                                                                                 else ""))
            elif c.get("keys"):
                out.append(f"   - {c['do']}: `send_keys(keys=\"{c['keys']}\")` (L3)")
            else:
                out.append(f"   - {c['do']}: `{c['tool']}`" + (f" - {c['note']}" if c.get("note") else ""))
    if p["needs_person"]:
        out += ["", "## Needs the person (approval or by hand)"]
        out += [f"- {n['step']}: {n['do']} ({n['why']})" for n in p["needs_person"]]
    if p["parameters"]:
        out += ["", "## Parameters (ask the person or take them from the task)"]
        out += [f"- `{x['slot']}` ({x['app']}, about {x['chars']} characters)" for x in p["parameters"]]
    return "\n".join(out) + "\n"


# ------------------------------------------------------------------ keyframes and saving
def keyframes(twin: dict, folder: Path, width: int = 960) -> dict[str, str]:
    """One picture per step from the recording its canonical sequence came from (needs ffmpeg)."""
    ff = shutil.which("ffmpeg")
    if not ff:
        return {}
    videos = {r["name"]: r.get("video") for r in twin["recordings"]}
    out = {}
    (folder / "keyframes").mkdir(exist_ok=True)
    for i, s in enumerate(twin["steps"], 1):
        src = s["canonical_from"]
        video = videos.get(src["recording"])
        if not video or not Path(video).exists():
            continue
        rel = f"keyframes/step_{i:02d}.jpg"
        r = subprocess.run([ff, "-hide_banner", "-loglevel", "error", "-ss", f"{src['t'] + 0.5:.2f}", "-i", video,
                            "-frames:v", "1", "-vf", f"scale='min({width},iw)':-2", "-n", str(folder / rel)],
                           capture_output=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if r.returncode == 0 and (folder / rel).exists():
            out[s["key"]] = rel
    return out


def save(twin: dict, twins_dir: Path, rate=None, frames: bool = True) -> Path:
    base = Path(twins_dir) / safe_name(twin["name"])
    base.mkdir(parents=True, exist_ok=True)
    n = 1
    while (base / f"v{n:03d}").exists():
        n += 1
    folder = base / f"v{n:03d}"
    folder.mkdir()
    twin = dict(twin, folder=str(folder))
    (folder / "twin.json").write_text(json.dumps(twin, indent=1, ensure_ascii=False), encoding="utf-8")
    kf = keyframes(twin, folder) if frames else {}
    (folder / "sop.md").write_text(sop(twin, kf), encoding="utf-8")
    (folder / "process.mmd").write_text(mermaid(twin), encoding="utf-8")
    p = plan(twin, rate)
    (folder / "plan.json").write_text(json.dumps(p, indent=1, ensure_ascii=False), encoding="utf-8")
    (folder / "SKILL.draft.md").write_text(skill_draft(twin, p), encoding="utf-8")
    return folder


def latest(twins_dir: Path, name: str) -> Path | None:
    base = Path(twins_dir) / safe_name(name)
    vs = sorted(base.glob("v[0-9][0-9][0-9]")) if base.exists() else []
    return vs[-1] if vs else None


def load_twin(twins_dir: Path, name: str) -> dict:
    f = latest(twins_dir, name)
    if not f:
        raise FileNotFoundError(f"no twin named {name!r} (twin_list shows them)")
    return json.loads((f / "twin.json").read_text(encoding="utf-8"))
