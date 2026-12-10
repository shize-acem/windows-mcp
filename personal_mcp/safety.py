"""Safety levels of controls and keys.

Levels: L0 Observer, L1 Viewer, L2 User, L3 Supervisor (a person approves each action), L4 Never (refused).
A control's level, first match wins:
  1. L4 if its name matches a `never` rule (global or the app's never_names): nothing overrides this
  2. the level a person set in config/control_levels.yaml
  3. L3 if its name matches a `supervisor` rule (global or the app's supervisor_names)
  4. the level for its control type (`by_type`)
  5. `unrated` (L3)
Rules are read from config/ each time they're used (small files), so a person's edit applies at once.
"""
from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass

import yaml

from .paths import CONFIG, load_config

LEVELS = ["L0", "L1", "L2", "L3", "L4"]
NAMES = {"L0": "Observer", "L1": "Viewer", "L2": "User", "L3": "Supervisor", "L4": "Never"}
RULES_FILE = CONFIG / "safety_rules.yaml"
CONTROLS_FILE = CONFIG / "control_levels.yaml"
TOOLS_FILE = CONFIG / "tool_safety.yaml"

# Names of these types are often personal content (email subjects, file names, document text), not commands.
# Long names of these types are not matched against the name rules (a subject line "please delete ..." is not
# a Delete command); short ones still are.
CONTENT_TYPES = {"ListItem", "DataItem", "TreeItem", "Edit", "Document", "Text", "Custom", "Pane", "Group"}
CONTENT_NAME_MAX = 40


def rank(level: str) -> int:
    return LEVELS.index(level) if level in LEVELS else LEVELS.index("L3")


def higher(a: str, b: str) -> str:
    return a if rank(a) >= rank(b) else b


def _load(path) -> dict:
    if path in (RULES_FILE, TOOLS_FILE):   # shared file + the Mac overlay (paths.load_config)
        return load_config(path.name)
    try:
        return yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except FileNotFoundError:
        return {}


def rules() -> dict:
    return _load(RULES_FILE)


def tool_level(tool: str) -> dict:
    return (_load(TOOLS_FILE).get("tools") or {}).get(tool) or {}


@dataclass
class Rating:
    level: str
    basis: str
    person_set: bool = False

    def text(self) -> str:
        return f"{self.level} {NAMES[self.level]} ({self.basis})"


def _match(patterns, name: str) -> str | None:
    for p in patterns or []:
        if re.search(p, name or "", re.I):
            return p
    return None


def _person_level(app_id: str, ctype: str, name: str) -> dict | None:
    for c in _load(CONTROLS_FILE).get("controls") or []:
        if c.get("app") not in (app_id, "*"):
            continue
        if c.get("type", "*") not in ("*", ctype):
            continue
        want = str(c.get("name", ""))
        if want.startswith("re:"):
            if re.search(want[3:], name or "", re.I):
                return c
        elif want == (name or ""):
            return c
    return None


def rate_control(app, ctype: str, name: str) -> Rating:
    """The level of a control (app: policy.App or None)."""
    r = rules()
    name = (name or "").strip()
    named = name and not (ctype in CONTENT_TYPES and len(name) > CONTENT_NAME_MAX)
    app_id = app.id if app else "?"
    if named:
        p = _match(r.get("never"), name) or _match(getattr(app, "never_names", None), name)
        if p:
            return Rating("L4", f"name matches never-rule {p!r}")
        p = _match(r.get("supervisor_fixed"), name)
        if p:
            return Rating("L3", f"name matches fixed supervisor-rule {p!r}")
    person = _person_level(app_id, ctype, name)
    if person and person.get("level") in LEVELS[:4]:
        return Rating(person["level"], f"set by {person.get('set_by', 'a person')} {person.get('set_at', '')}".strip(),
                      True)
    if named:
        p = _match(r.get("supervisor"), name) or _match(getattr(app, "supervisor_names", None), name)
        if p:
            return Rating("L3", f"name matches supervisor-rule {p!r}")
        for lvl, pats in (getattr(app, "name_levels", None) or {}).items():
            p = _match(pats, name)
            if p and lvl in LEVELS[:4]:
                return Rating(lvl, f"{app_id} rule {p!r}")
    t = (r.get("by_type") or {}).get(ctype)
    if t in LEVELS:
        return Rating(t, f"control type {ctype}")
    return Rating(r.get("unrated", "L3") if r.get("unrated") in LEVELS else "L3", "not rated yet")


def rate_keys(keys: str) -> Rating:
    """send_keys: L4 if a key string matches keys_never, else L3 (any shortcut can trigger anything)."""
    r = rules()
    p = _match(r.get("keys_never"), keys)
    if p:
        return Rating("L4", f"keys match never-rule {p!r}")
    p = _match(r.get("keys_supervisor"), keys)
    return Rating("L3", f"keys match supervisor-rule {p!r}" if p else "shortcut keys")


def set_control_level(app_id: str, ctype: str, name: str, level: str, by: str) -> dict:
    """Record a person's level for a control (called by the Tester only). Replaces an existing entry."""
    return set_control_levels([(app_id, ctype, name, level)], by)[0]


def set_control_levels(entries: list[tuple[str, str, str, str]], by: str) -> list[dict]:
    """Record a person's levels for several controls at once ((app, type, name, level) each; Tester only)."""
    for e in entries:
        if e[3] not in LEVELS[:4]:
            raise ValueError("A person can set L0-L3; L4 controls are refused by the never-rules.")
    data = _load(CONTROLS_FILE)
    keys = {(a, t, n) for a, t, n, _l in entries}
    items = [c for c in data.get("controls") or []
             if (c.get("app"), c.get("type", "*"), str(c.get("name"))) not in keys]
    now = dt.datetime.now().isoformat(timespec="seconds")
    added = [{"app": a, "type": t, "name": n, "level": lvl, "set_by": by, "set_at": now} for a, t, n, lvl in entries]
    items += added
    head = "".join(line + "\n" for line in CONTROLS_FILE.read_text(encoding="utf-8").splitlines()
                   if line.startswith("#")) if CONTROLS_FILE.exists() else ""
    CONTROLS_FILE.write_text(head + yaml.safe_dump({"controls": items}, sort_keys=False, allow_unicode=True),
                             encoding="utf-8")
    return added


def remove_control_level(app_id: str, ctype: str, name: str) -> bool:
    data = _load(CONTROLS_FILE)
    items = data.get("controls") or []
    keep = [c for c in items if not (c.get("app") == app_id and c.get("type", "*") == ctype
                                     and str(c.get("name")) == name)]
    if len(keep) == len(items):
        return False
    head = "".join(line + "\n" for line in CONTROLS_FILE.read_text(encoding="utf-8").splitlines()
                   if line.startswith("#"))
    CONTROLS_FILE.write_text(head + yaml.safe_dump({"controls": keep}, sort_keys=False, allow_unicode=True),
                             encoding="utf-8")
    return True


def person_levels() -> list[dict]:
    return list(_load(CONTROLS_FILE).get("controls") or [])
