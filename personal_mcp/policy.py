"""App registry, window checks and the audit log.

A window may be touched only if ALL of these hold:
  - its program is listed in config/registry.yaml (anything else is blocked, screenshots included)
  - its window class is allowed for that program (if the entry lists window_classes)
  - its title matches none of settings.block_titles (banking, password managers, private browsing, ...)
  - it is not one of the MCP's own windows (the Tester and its approval buttons)
The READONLY switch (a file READONLY in the data folder or the project, or PERSONAL_MCP_READONLY=1) turns every
app into observe.
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import re
from dataclasses import dataclass, field

import yaml

from . import caller as _caller
from .paths import CONFIG, PROJECT, data_dir, load_config, sub

REGISTRY_PATH = CONFIG / "registry.yaml"
OBSERVE, INTERACT, BLOCKED = "observe", "interact", "blocked"
_RANK = {BLOCKED: 0, OBSERVE: 1, INTERACT: 2}


class PolicyError(PermissionError):
    """Raised when an action is refused by the safety policy."""


@dataclass
class App:
    id: str
    name: str
    process: str
    tier: str = OBSERVE
    exe: str | None = None
    # True: open_app may start this program from `exe` (a person opts each program in; default no)
    open_app: bool = False
    notes: str = ""
    window_classes: list[str] | None = None
    never_names: list[str] = field(default_factory=list)
    supervisor_names: list[str] = field(default_factory=list)
    # Levels for this app's controls by name, e.g. {L1: ['^Zoom in$']}; used after the never, person and
    # supervisor rules (so they can't lower a Delete or a Save), before the type defaults
    name_levels: dict[str, list[str]] = field(default_factory=dict)
    # False: type_text never types line breaks in this app (in chat apps Enter sends the message)
    allow_line_breaks: bool = True


def readonly_forced() -> bool:
    return (os.environ.get("PERSONAL_MCP_READONLY") == "1" or (PROJECT / "READONLY").exists()
            or (data_dir() / "READONLY").exists())


def load_registry(path=None) -> tuple[list[App], dict]:
    raw = load_config("registry.yaml") if path is None else (yaml.safe_load(path.read_text(encoding="utf-8")) or {})
    apps = []
    for a in raw.get("apps") or []:
        if a.get("tier", OBSERVE) not in _RANK:
            raise ValueError(f"registry: bad tier {a.get('tier')!r} for {a.get('id')}")
        apps.append(App(**{k: v for k, v in a.items() if k in App.__dataclass_fields__}))
    return apps, raw.get("settings") or {}


class Policy:
    def __init__(self, apps: list[App] | None = None, settings: dict | None = None):
        if apps is None:
            apps, settings = load_registry()
        self.apps = apps
        self.settings = settings or {}
        self._by_proc = {a.process.lower(): a for a in self.apps}

    def app_for(self, process_name: str) -> App | None:
        return self._by_proc.get((process_name or "").lower())

    def title_blocked(self, title: str) -> str | None:
        for p in self.settings.get("block_titles") or []:
            if re.search(p, title or "", re.I):
                return p
        return None

    def tier_for(self, process_name: str, window_class: str | None = None, title: str = "",
                 pid: int | None = None) -> str:
        app = self.app_for(process_name)
        if app is None:
            return BLOCKED
        if app.window_classes is not None and window_class not in app.window_classes:
            return BLOCKED
        if self.title_blocked(title):
            return BLOCKED
        if pid is not None:
            from .single import own_pids
            if pid in own_pids():
                return BLOCKED
        if readonly_forced() and app.tier == INTERACT:
            return OBSERVE
        return app.tier

    def require(self, needed: str, process_name: str, window_class: str | None = None, title: str = "",
                pid: int | None = None) -> App:
        tier = self.tier_for(process_name, window_class, title, pid)
        if _RANK[tier] < _RANK[needed]:
            if tier == BLOCKED:
                why = ("its title is on the privacy block list" if self.app_for(process_name) and
                       self.title_blocked(title) else "it is not an allowed program/window in registry.yaml")
                raise PolicyError(f"Refused: this window of '{process_name}' is blocked ({why}).")
            ro = " (the READONLY switch is on)" if readonly_forced() else ""
            raise PolicyError(f"Refused: '{process_name}' is tier '{tier}', the action needs '{needed}'{ro}.")
        return self.app_for(process_name)


# ---------------------------------------------------------------- audit
# The audit log records WHAT the MCP did, not content: typed text and keys are stored as their length, long
# names (email subjects, file names) are cut short, window titles are not stored (they hold document names).
_TEXT_ARGS = {"text", "keys", "item"}


def _redact(args: dict) -> dict:
    out = {}
    for k, v in args.items():
        if isinstance(v, (int, float, bool)) or v is None:
            out[k] = v
        elif k in _TEXT_ARGS:
            out[k] = f"<{len(str(v))} chars>"
        else:
            s = str(v)
            out[k] = s if len(s) <= 40 else s[:37] + "..."
    return out


def audit(tool: str, args: dict, result: str = "ok", **extra) -> None:
    now = _dt.datetime.now()
    rec = {"ts": now.isoformat(timespec="milliseconds"), "tool": tool, "args": _redact(args), "result": result,
           **{k: (v if not isinstance(v, str) or len(v) <= 200 else v[:197] + "...") for k, v in extra.items()}}
    who = _caller.CURRENT.get()  # the client of this request (shared server: several at once)
    if who is not None and "client" not in rec:
        rec["client"] = who.label
    try:
        with open(sub("logs") / f"actions-{now:%Y%m%d}.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, default=str, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001  (the audit must never break a tool)
        pass
