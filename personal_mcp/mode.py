"""Operating mode: how much the MCP may do. Only a person changes it, in the Tester; it ends by itself.

  observer    (default; also whenever no mode is set or it has run out) look only: L0-L1
  user        L2 actions run; L3 actions are refused
  supervisor  L2 actions run; each L3 action waits until a person clicks Approve in the Tester, unless the person
              has switched on auto-approve (see below)
L4 is refused in every mode. The READONLY switch forces observer.

The mode is a file in the data folder (state/mode.json) that only the Tester writes.
"""
from __future__ import annotations

import datetime as dt
import json
import time

from .paths import sub
from .policy import audit, readonly_forced

MODES = ("observer", "user", "supervisor")
AUTO_MAX = {"observer": "L1", "user": "L2", "supervisor": "L2"}  # highest level that runs without a person
MAX_HOURS = {"user": 8, "supervisor": 48}  # supervisor 8 -> 12 h on 2026-10-08, -> 48 h on 2026-10-18 (person's request)
AUTO_MAX_HOURS = 48                           # auto-approve: separate cap, and never longer than supervisor mode
                                              # (8 -> 48 h on 2026-10-18 at the person's request)


def _file():
    return sub("state") / "mode.json"


def state() -> dict:
    if readonly_forced():
        return {"mode": "observer", "readonly": True, "set": False}
    try:
        d = json.loads(_file().read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {"mode": "observer", "set": False}
    if time.time() >= float(d.get("until", 0)) or d.get("mode") not in MODES:
        return {"mode": "observer", "set": False, "ended": d.get("until")}
    return {**d, "set": True, "minutes_left": max(0, round((float(d["until"]) - time.time()) / 60))}


def mode() -> str:
    return state()["mode"]


def decide(level: str) -> str:
    """'run', 'approve' (a person must approve it) or 'refuse' for an action of this level in the current mode."""
    from .safety import rank
    m = mode()
    if level == "L4":
        return "refuse"
    if rank(level) <= rank(AUTO_MAX[m]):
        return "run"
    if level == "L3" and m == "supervisor":
        return "approve"
    return "refuse"


def explain(level: str) -> str:
    m = mode()
    if level == "L4":
        return "L4 (Never) actions are refused in every mode; the person does them by hand."
    if m == "observer":
        return (f"The operating mode is observer (look only). A {level} action needs the person to switch the mode to "
                f"{'user' if level == 'L2' else 'supervisor'} in the Tester.")
    if m == "user" and level == "L3":
        return "L3 (Supervisor) actions need supervisor mode, which only the person can switch on in the Tester."
    return f"{level} is not allowed in {m} mode."


def switch(new_mode: str, hours: float, by: str) -> dict:
    """Tester only."""
    if new_mode not in MODES:
        raise ValueError(f"mode must be one of {MODES}")
    if new_mode != "supervisor":
        auto_off(by)                       # auto-approve never outlives supervisor mode
    if new_mode == "observer":
        _file().unlink(missing_ok=True)
        audit("operating_mode", {"mode": "observer", "by": by}, "set")
        return state()
    hours = max(0.25, min(float(hours), MAX_HOURS[new_mode]))
    d = {"mode": new_mode, "until": time.time() + hours * 3600, "by": by, "hours": hours,
         "started": dt.datetime.now().isoformat(timespec="seconds")}
    tmp = _file().with_suffix(".tmp")
    tmp.write_text(json.dumps(d), encoding="utf-8")
    tmp.replace(_file())
    audit("operating_mode", {"mode": new_mode, "hours": hours, "by": by}, "set")
    return state()


# ------------------------------------------------------------------ auto-approve (Tester only)
# A switch the person turns on in the Tester: while it is on (and the mode is supervisor), L3 actions in its scope
# run without the Approve click. It is time-limited, ends when the mode leaves supervisor or STOP is pressed, and
# never covers L4 or the tools below. Each auto-approved action is in the audit log.
AUTO_SCOPES = {"cluster": "cluster tools only (upload, submit, cancel, mkdir)", "all": "all L3 actions"}
NEVER_AUTO = {"cluster_remove": "deleting files always needs your click",
              "cluster_connect": "logging in always needs your click"}


def _auto_file():
    return sub("state") / "auto_approve.json"


def auto_state() -> dict:
    try:
        d = json.loads(_auto_file().read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {"on": False}
    if readonly_forced() or mode() != "supervisor" or time.time() >= float(d.get("until", 0)) \
            or d.get("scope") not in AUTO_SCOPES:
        return {"on": False, "ended": d.get("until")}
    return {**d, "on": True, "minutes_left": max(0, round((float(d["until"]) - time.time()) / 60))}


def set_auto(scope: str, hours: float, by: str) -> dict:
    """Tester only. Needs supervisor mode; ends with it (or earlier)."""
    if scope not in AUTO_SCOPES:
        raise ValueError(f"scope must be one of {list(AUTO_SCOPES)}")
    st = state()
    if st["mode"] != "supervisor":
        raise ValueError("Auto-approve only works in supervisor mode; switch to supervisor first.")
    until = min(time.time() + max(0.25, min(float(hours), AUTO_MAX_HOURS)) * 3600, float(st["until"]))
    d = {"scope": scope, "until": until, "by": by, "started": dt.datetime.now().isoformat(timespec="seconds")}
    tmp = _auto_file().with_suffix(".tmp")
    tmp.write_text(json.dumps(d), encoding="utf-8")
    tmp.replace(_auto_file())
    audit("auto_approve", {"scope": scope, "minutes": round((until - time.time()) / 60), "by": by}, "on")
    return auto_state()


def auto_off(by: str) -> None:
    if _auto_file().exists():
        _auto_file().unlink(missing_ok=True)
        audit("auto_approve", {"by": by}, "off")


def auto_approves(tool_name: str, level: str) -> bool:
    """True if this action (which would wait for the person's Approve) may run under the auto-approve switch."""
    if level != "L3" or tool_name in NEVER_AUTO:
        return False
    a = auto_state()
    if not a["on"]:
        return False
    return a["scope"] == "all" or tool_name.startswith("cluster_")
