"""Digital twin of a desktop workflow, built from Workflow Recorder sessions (recorder/workflow_recorder.py).

A recording folder holds <name>.events.jsonl (first line {"meta": ...}, then one event per line: t (seconds in the
video), who (you / agent / step), kind (click, double-click, drag, scroll, typing, shortcut, key, mcp, step, ...),
text, app, x/y, control {type, name, aid} when known, typed (only if the person logged typed text)) and <name>.mp4.

This module reads such a folder into a Recording of Steps of Actions:
- steps are the person's step marks ("Mark step"); before the first mark, actions form a "Start" step;
- without marks, steps are cut where the program changes or after a pause of GAP_S seconds ("auto" steps).
"""
from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path

GAP_S = 8.0
ACTION_KINDS = {"click", "double-click", "drag", "scroll", "typing", "shortcut", "key", "mcp"}


@dataclass
class Action:
    t: float
    who: str
    kind: str
    app: str = ""
    text: str = ""
    control: dict | None = None
    x: int | None = None
    y: int | None = None
    x2: int | None = None
    y2: int | None = None
    tool: str = ""
    result: str = ""
    chars: int = 0
    typed: str | None = None

    @property
    def target(self) -> str:
        c = self.control or {}
        if c.get("name"):
            return f"{c.get('type', '?')} '{c['name']}'"
        return c.get("type", "") or ""

    def signature(self) -> str:
        """What the action IS, independent of who did it and when: compared across recordings."""
        c = self.control or {}
        app = (self.app or "").lower()
        if self.kind == "mcp":
            return f"mcp:{self.tool}|{c.get('type', '')}:{c.get('name', '')}"
        if self.kind in ("click", "double-click", "drag"):
            return f"{self.kind}|{app}|{c.get('type', '')}:{c.get('name', '')}"
        if self.kind in ("shortcut", "key"):
            return f"{self.kind}|{app}|{self.text}"
        return f"{self.kind}|{app}"

    def describe(self) -> str:
        """One readable line, e.g. "Click Button 'Submit' in chrome.exe"."""
        where = f" in {self.app}" if self.app else ""
        if self.kind == "mcp":
            return f"Agent: {self.text}"
        if self.kind in ("click", "double-click", "drag"):
            verb = {"click": "Click", "double-click": "Double-click", "drag": "Drag"}[self.kind]
            what = self.target or (f"at ({self.x}, {self.y})" if self.x is not None else "")
            if self.kind == "drag" and self.x2 is not None:
                what = (f"{self.target} " if self.target else "") + f"from ({self.x}, {self.y}) to ({self.x2}, {self.y2})"
            return f"{verb} {what}{where}".replace("  ", " ")
        if self.kind == "typing":
            return (f'Type "{self.typed}"' if self.typed else f"Type {self.chars} characters") + where
        if self.kind in ("shortcut", "key"):
            return f"Press {self.text}{where}"
        if self.kind == "scroll":
            return f"{self.text}{where}"
        return f"{self.text}{where}"


@dataclass
class Step:
    title: str
    t0: float
    t1: float
    actions: list[Action] = field(default_factory=list)
    auto: bool = False            # cut automatically (no step mark)

    @property
    def duration(self) -> float:
        return max(0.0, self.t1 - self.t0)

    @property
    def apps(self) -> list[str]:
        seen = []
        for a in self.actions:
            if a.app and a.app not in seen:
                seen.append(a.app)
        return seen


@dataclass
class Recording:
    folder: str
    name: str
    meta: dict
    video: str | None
    steps: list[Step]
    actions: list[Action]

    @property
    def duration(self) -> float:
        return float(self.meta.get("duration") or (self.steps[-1].t1 if self.steps else 0.0))


def norm_title(title: str) -> str:
    """Step titles compared across recordings: case, spaces, leading numbering and punctuation do not matter."""
    t = re.sub(r"^\s*(step\s*)?\d+[\.\):\-]?\s*", "", title or "", flags=re.I)
    return re.sub(r"[^\w]+", " ", t).strip().lower()


def _action(e: dict) -> Action:
    return Action(t=float(e.get("t", 0)), who=e.get("who", ""), kind=e["kind"], app=e.get("app", "") or "",
                  text=e.get("text", "") or "", control=e.get("control"), x=e.get("x"), y=e.get("y"),
                  x2=e.get("x2"), y2=e.get("y2"),
                  tool=e.get("tool", "") or "", result=e.get("result", "") or "", chars=int(e.get("chars", 0) or 0),
                  typed=e.get("typed"))


def load_recording(folder: str | Path) -> Recording:
    folder = Path(folder)
    files = sorted(folder.glob("*.events.jsonl"))
    if not files:
        raise FileNotFoundError(f"no .events.jsonl in {folder} (not a Workflow Recorder session)")
    meta, events = {}, []
    with open(files[0], encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            d = json.loads(line)
            if "meta" in d:
                meta = d["meta"]
            else:
                events.append(d)
    events.sort(key=lambda e: e.get("t", 0))
    video = folder / meta["video"] if meta.get("video") else None
    duration = float(meta.get("duration") or (events[-1]["t"] if events else 0.0))
    actions = [_action(e) for e in events if e.get("kind") in ACTION_KINDS
               and not (e.get("kind") == "mcp" and e.get("result") in ("refused", "error"))]
    marks = [e for e in events if e.get("kind") == "step"]
    steps = segment(actions, marks, duration)
    name = files[0].name[:-len(".events.jsonl")]
    return Recording(str(folder), name, meta, str(video) if video and video.exists() else None, steps, actions)


def segment(actions: list[Action], marks: list[dict], duration: float) -> list[Step]:
    if marks:
        steps: list[Step] = []
        bounds = [(m["t"], m.get("text") or f"Step {i + 1}") for i, m in enumerate(marks)]
        first = bounds[0][0]
        pre = [a for a in actions if a.t < first]
        if pre:
            steps.append(Step("Start", 0.0, first, pre))
        for i, (t0, title) in enumerate(bounds):
            t1 = bounds[i + 1][0] if i + 1 < len(bounds) else duration
            steps.append(Step(title, t0, max(t0, t1), [a for a in actions if t0 <= a.t < t1 or
                                                       (i + 1 == len(bounds) and a.t >= t0)]))
        return steps
    # no marks: cut at program changes and long pauses
    steps, cur = [], None
    for a in actions:
        new = cur is None or (a.app and cur.actions and a.app != cur.actions[-1].app and a.kind != "mcp") or \
            (cur.actions and a.t - cur.actions[-1].t > GAP_S)
        if new:
            if cur:
                cur.t1 = a.t
            cur = Step(f"{a.app or 'agent'} ({len(steps) + 1})", a.t, a.t, [], auto=True)
            steps.append(cur)
        cur.actions.append(a)
    if cur:
        cur.t1 = max(cur.actions[-1].t, duration)
    for s in steps:      # name auto steps after their program and first named control
        named = next((a.target for a in s.actions if a.control and a.control.get("name")), "")
        s.title = f"{s.apps[0] if s.apps else 'agent'}: {named}" if named else (s.apps[0] if s.apps else "agent")
    return steps


def to_dict(obj) -> dict:
    return asdict(obj)
