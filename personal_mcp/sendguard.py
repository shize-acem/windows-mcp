"""Loop guard for actions that send something out of this PC: e-mails (Outlook, web mail), chat messages, web forms
submitted in a browser (Chrome, Edge, Firefox), posts, bookings. An agent in a loop must not be able to send many
things, even if each one looks fine and even if the person clicks Approve on autopilot.

Rules (config/safety_rules.yaml, `outbound`):
- what counts as a send: a control whose name matches `outbound.names` (Send, Submit, Post, Book, ...), a shortcut in
  `outbound.keys` (Ctrl+Enter, Alt+S), and Enter sent to a browser window (`outbound.browser_apps`: Enter submits the
  form that has the focus);
- a send is at least L3 (the person approves each one) and is NEVER auto-approved by the auto-approve switch;
- at most `limits.per_10_min` sends in 10 minutes and `limits.per_day` in 24 hours (all clients together), with at
  least `limits.min_gap_s` seconds between two sends; past a limit sends are refused (the person sends by hand);
- the same send twice (same tool, window and control or point) within `limits.same_send_min` minutes is refused;
- any other L3 action repeated exactly (same tool and arguments) more than `repeat.same_action_per_10_min` times in
  10 minutes is refused too: catches a loop that clicks one unnamed point (click_at) again and again.

The counts are kept in <data folder>/guard/sends.json (times and short descriptions only, never typed text), so a
restart of the server does not reset them.
"""
from __future__ import annotations

import json
import re
import threading
import time

from . import safety
from .paths import sub

DEFAULTS = {
    "names": [r"^send\b|\bsend now\b|^post\b|^publish\b|^submit\b|^book\b|^reply\b.*\bsend\b|^tweet\b"],
    "keys": [r"\^\{ENTER\}|\^~|%s"],
    "browser_apps": ["chrome", "msedge", "firefox"],
    "limits": {"per_10_min": 3, "per_day": 20, "min_gap_s": 30, "same_send_min": 60},
    "repeat": {"same_action_per_10_min": 3},
}
ENTER = re.compile(r"\{ENTER\}|~|\{RETURN\}", re.I)
_lock = threading.Lock()


class LoopGuard(Exception):
    """A send or repeated action refused by the loop guard."""


def cfg() -> dict:
    c = {k: (dict(v) if isinstance(v, dict) else v) for k, v in DEFAULTS.items()}
    user = safety.rules().get("outbound") or {}
    for k, v in user.items():
        if isinstance(v, dict) and isinstance(c.get(k), dict):
            c[k].update(v)
        elif k in c:
            c[k] = v
    return c


def _any(patterns, text: str) -> bool:
    return any(re.search(p, text or "", re.I) for p in patterns)


def classify(tool_name: str, kwargs: dict, control: dict | None) -> str | None:
    """What this action sends ("send 'Send' in outlook", ...) or None if it sends nothing."""
    c = cfg()
    name = (control or {}).get("name", "")
    app = (control or {}).get("app", "")
    if tool_name in ("click_element", "click_at", "select_item", "set_toggle") and name and _any(c["names"], name):
        return f"{(control or {}).get('type', '')} {name.strip()[:60]!r} in {app or 'a window'}"
    if tool_name == "send_keys":
        keys = str(kwargs.get("keys", ""))
        if _any(c["keys"], keys):
            return f"send shortcut {keys!r}" + (f" in {app}" if app else "")
        if app in c["browser_apps"] and ENTER.search(keys):
            return f"Enter in {app} (submits the focused form)"
    return None


def _file():
    return sub("guard") / "sends.json"


def _load() -> dict:
    try:
        d = json.loads(_file().read_text(encoding="utf-8"))
        return {"sends": list(d.get("sends", [])), "actions": list(d.get("actions", []))}
    except (FileNotFoundError, ValueError):
        return {"sends": [], "actions": []}


def _save(d: dict) -> None:
    now = time.time()
    d["sends"] = [s for s in d["sends"] if now - s["t"] < 86400]
    d["actions"] = [a for a in d["actions"] if now - a["t"] < 600]
    p = _file()
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(d), encoding="utf-8")
    tmp.replace(p)


def target(tool_name: str, kwargs: dict) -> str:
    """The same send = same tool and window and the same control (element / point / keys), whatever the text."""
    k = {x: kwargs.get(x) for x in ("window", "element_id", "expect_name", "x", "y", "keys") if x in kwargs}
    return tool_name + json.dumps(k, sort_keys=True)


def check(tool_name: str, kwargs: dict, fingerprint: str, send: str | None, level: str) -> None:
    """Raise LoopGuard if this action may not run now. Called before asking for approval and again before running."""
    if not send and level != "L3":
        return
    c, now = cfg(), time.time()
    with _lock:
        d = _load()
    if send:
        lim = c["limits"]
        recent = [s for s in d["sends"] if now - s["t"] < 600]
        day = [s for s in d["sends"] if now - s["t"] < 86400]
        if day and now - max(s["t"] for s in day) < float(lim["min_gap_s"]):
            wait = float(lim["min_gap_s"]) - (now - max(s["t"] for s in day))
            raise LoopGuard(f"Loop guard: the last send was {now - max(s['t'] for s in day):.0f} s ago; sends need "
                            f"at least {lim['min_gap_s']} s between them. Wait {wait:.0f} s; never send in a loop.")
        if len(recent) >= int(lim["per_10_min"]):
            raise LoopGuard(f"Loop guard: {len(recent)} sends in the last 10 minutes (limit {lim['per_10_min']}). "
                            "Stop and tell the person; they send any more by hand.")
        if len(day) >= int(lim["per_day"]):
            raise LoopGuard(f"Loop guard: {len(day)} sends in the last 24 hours (limit {lim['per_day']}). "
                            "Stop and tell the person; they send any more by hand.")
        tgt = target(tool_name, kwargs)
        same = [s for s in day if s.get("target") == tgt and now - s["t"] < float(lim["same_send_min"]) * 60]
        if same:
            raise LoopGuard(f"Loop guard: this exact send ({send}) was done {(now - same[-1]['t']) / 60:.0f} min ago. "
                            "The same send twice is refused; if it is really needed, the person does it by hand.")
    n = sum(1 for a in d["actions"] if a.get("fp") == fingerprint and now - a["t"] < 600)
    limit = int(c["repeat"]["same_action_per_10_min"])
    if level == "L3" and n >= limit:
        raise LoopGuard(f"Loop guard: this exact action was done {n} times in the last 10 minutes (limit {limit}). "
                        "That looks like a loop: stop and tell the person.")


def record(tool_name: str, kwargs: dict, fingerprint: str, send: str | None, level: str) -> None:
    if not send and level != "L3":
        return
    with _lock:
        d = _load()
        now = time.time()
        if send:
            d["sends"].append({"t": now, "what": send[:120], "target": target(tool_name, kwargs)})
        if level == "L3":
            d["actions"].append({"t": now, "fp": fingerprint})
        _save(d)


def status() -> dict:
    c, now = cfg(), time.time()
    d = _load()
    return {"sends_last_10_min": sum(1 for s in d["sends"] if now - s["t"] < 600),
            "sends_last_24_h": sum(1 for s in d["sends"] if now - s["t"] < 86400),
            "limits": c["limits"], "recent": [{"at": time.strftime("%H:%M:%S", time.localtime(s["t"])),
                                               "what": s["what"]} for s in d["sends"][-5:]]}
