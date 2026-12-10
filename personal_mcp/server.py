"""PersonalPCMCP server.

Run:  .venv\\Scripts\\python.exe -m personal_mcp.server                      stdio, for one client (the default)
      .venv\\Scripts\\python.exe -m personal_mcp.server --http [--port 8765]   shared: several clients at once on
                                                                             http://127.0.0.1:8765/mcp (httpserve.py)
"""
from __future__ import annotations

import argparse
import contextvars
import functools
import json
import os
import re
import sys
import time
from typing import Literal

from mcp.server.mcpserver import Image, MCPServer

from . import approvals, caller, catalog, connections, desktop, mode, recorder_link, safety, sendguard, single
from .paths import config_mtime
from .policy import INTERACT, OBSERVE, Policy, PolicyError, audit, readonly_forced

_WHERE = "desktop apps (Office, Outlook, Edge/Chrome, File Explorer) on the owner's PERSONAL PC"
INSTRUCTIONS = f"""\
Sees and operates {_WHERE}.
The owner's data safety comes first. Only programs listed in registry.yaml can be seen at all; everything
else (and private windows such as banking or password managers) is blocked.
Every action has a SAFETY LEVEL: L0 Observer (read), L1 Viewer (menus, tabs, window layout), L2 User (everyday
edits you can undo), L3 Supervisor (save, send, move, settings: the PERSON approves each one in the Tester),
L4 Never (delete, discard, overwrite, payments, passwords: always refused, the person does these by hand).
What runs depends on the operating mode the person sets: observer (look only), user (up to L2),
supervisor (up to L2, plus L3 with the person's approval). Call operating_mode first.
How to work: list_windows -> screenshot / get_ui_tree to understand a window -> act on element ids. Ids are
paths like "0.3.1" and go stale when the UI changes: re-read the tree after each action, and pass expect_type
and expect_name (from the tree) so a changed control is caught. Prefer element actions over click_at.
Sending (e-mail, chat, web forms in Chrome/Edge, posts, bookings) is always L3 and never auto-approved; a loop
guard refuses more than a few sends in 10 minutes, the same send twice, and the same L3 action repeated: send
one thing at a time, each because the person asked for it, never in a loop.
When a reply says WAITING FOR APPROVAL, tell the person what you asked for and call check_approval(token).
To find a file, use file_search (names and text inside files; snippets only) and file_show_in_folder to open it
in Explorer; there are no tools that read or change files directly.
Other agents may use this server at the same time: one of them at a time controls the desktop (clicks, typing,
menus); if you are told desktop control is in use, wait or work on something else. Never try to work around a refusal, and never ask the person to lower a safety rule for you.
"""

mcp = MCPServer("personal-pc", instructions=INSTRUCTIONS)
mcp.middleware.append(caller.IdentifyCaller())  # every request knows its client (audit log, approvals, desktop lease)
policy = Policy()
_registry_mtime = config_mtime("registry.yaml")
TOOL_NAMES: list[str] = []
# tools that send mouse/keyboard input (the recorder must not mistake it for the person's)
INPUT_TOOLS = {"click_element", "set_text", "set_toggle", "select_item", "type_text", "send_keys", "click_at",
               "reveal", "hide_popups", "arrange_window", "check_approval"}
APPROVAL_WAIT_S = 45  # how long an L3 call waits for the person before returning a token

_approved = contextvars.ContextVar("approved", default=None)  # fingerprint of the action a person approved
PENDING: dict[str, dict] = {}  # token -> {tool, kwargs, fingerprint, level, expires}


def _reload_registry() -> None:
    """A person's edit of registry.yaml counts from the next call, no restart needed. If the edited file can't
    be read, the last good registry stays in force (an edit can never open more than what was there before)."""
    global policy, _registry_mtime
    try:
        m = config_mtime("registry.yaml")
        if m == _registry_mtime:
            return
        _registry_mtime = m
        policy = Policy()
        audit("registry_reload", {}, "ok", apps=len(policy.apps))
    except Exception as ex:  # noqa: BLE001
        audit("registry_reload", {}, "error", reason=f"{type(ex).__name__}: {ex} (previous registry kept)")


def tool(**kw):
    """Register a tool: COM initialised, audit, safety level in the description, refusals and errors as text."""
    def deco(fn):
        TOOL_NAMES.append(fn.__name__)
        lv = safety.tool_level(fn.__name__)
        tag = (f"Safety level: {lv['level']}" + (f" (at least {lv['floor']})" if lv.get("floor") else "")
               + f" - {lv.get('basis', '')}") if lv else "Safety level: UNASSIGNED (treated as L3)"
        fn.__doc__ = (fn.__doc__ or "").rstrip() + "\n    " + tag

        @functools.wraps(fn)
        def run(*a, **k):
            who = caller.current()
            connections.touch(fn.__name__, who.label)
            _reload_registry()
            desktop.thread_init()
            try:
                if fn.__name__ in caller.DESKTOP_TOOLS:  # one client at a time acts on the desktop
                    busy = caller.LEASE.claim(who)
                    if busy:
                        raise PolicyError(busy)
                if fn.__name__ in INPUT_TOOLS:
                    with single.mcp_input():
                        res = fn(*a, **k)
                else:
                    res = fn(*a, **k)
                audit(fn.__name__, k, "ok")
                return res
            except PolicyError as ex:
                audit(fn.__name__, k, "refused", reason=str(ex))
                return f"REFUSED BY SAFETY POLICY: {ex}"
            except Exception as ex:  # noqa: BLE001
                audit(fn.__name__, k, "error", reason=f"{type(ex).__name__}: {ex}")
                return f"ERROR: {type(ex).__name__}: {ex}"
            finally:
                if fn.__name__ in caller.DESKTOP_TOOLS:
                    caller.LEASE.touch(who)
        return mcp.tool(**kw)(run)
    return deco


# ============================================================ helpers
def _window(window: str, needed: str = OBSERVE) -> desktop.Win:
    w = desktop.resolve_window(window)
    policy.require(needed, w.process, w.cls, w.title, w.pid)
    return w


def _allowed_windows() -> tuple[list[desktop.Win], int]:
    ok, blocked = [], 0
    for w in desktop.top_windows():
        if policy.tier_for(w.process, w.cls, w.title, w.pid) == "blocked":
            blocked += 1
        else:
            ok.append(w)
    return ok, blocked


def _element(window: str, element_id: str, expect_type: str = "", expect_name: str = "", needed: str = INTERACT):
    w = _window(window, needed)
    e = desktop.element_at(w.hwnd, element_id)
    desktop.check_element(e, w.pid, expect_type or None, expect_name or None)
    return w, e


def _where(w: desktop.Win, e) -> str:
    app = policy.app_for(w.process)
    return f"{e.control_type} {(e.name or '(unnamed)')!r} in {app.name if app else w.process} / {w.title.strip()!r}"


def _rate(w: desktop.Win, ctype: str, name: str, tool_name: str) -> safety.Rating:
    """The control's rating, raised to the tool's floor."""
    r = safety.rate_control(policy.app_for(w.process), ctype, name)
    floor = safety.tool_level(tool_name).get("floor")
    if floor and r.level != "L4" and safety.rank(floor) > safety.rank(r.level):
        return safety.Rating(floor, f"{r.basis}; raised to this tool's floor {floor}", r.person_set)
    return r


def _act(tool_name: str, kwargs: dict, desc: str, rating: safety.Rating, run, control: dict | None = None,
         app: str = ""):
    """The safety gate for every action: refuse, run, or hold for the person's approval."""
    if rating.level == "L4":
        raise PolicyError(f"{desc} is L4 Never ({rating.basis}). The person does this by hand.")
    send = sendguard.classify(tool_name, kwargs, control or ({"app": app} if app else None))
    if send and safety.rank(rating.level) < safety.rank("L3"):   # sending is always the person's decision
        rating = safety.Rating("L3", f"sends something ({send}); {rating.basis}", rating.person_set)
    fp = approvals.fingerprint(tool_name, kwargs)
    try:   # loop guard: checked before asking and again before running (also for an approved action)
        sendguard.check(tool_name, kwargs, fp, send, rating.level)
    except sendguard.LoopGuard as e:
        audit("loop_guard", {"tool": tool_name}, "refused", desc=desc)
        raise PolicyError(f"{desc}: refused. {e}") from None
    inner = run

    def run():
        res = inner()
        sendguard.record(tool_name, kwargs, fp, send, rating.level)
        return res
    if control and rating.basis.startswith("not rated yet"):   # the agent needs it: rate-worthy for the person
        try:
            catalog.record(control["app"], [control], wanted=True)
        except Exception:  # noqa: BLE001
            pass
    if _approved.get() == fp:  # check_approval re-running exactly what the person approved
        return run()
    decision = mode.decide(rating.level)
    if decision == "refuse":
        raise PolicyError(f"{desc}: level {rating.text()}. {mode.explain(rating.level)}")
    if decision == "run":
        return f"[{rating.level} {safety.NAMES[rating.level]}, {mode.mode()} mode] " + str(run())
    if not send and mode.auto_approves(tool_name, rating.level):   # the person's auto-approve switch (Tester);
                                                                  # never for a send: each one needs a click
        a = mode.auto_state()
        audit("auto_approved", {"tool": tool_name}, "ok", desc=desc, scope=a.get("scope"), by=a.get("by"))
        return f"[{rating.level} {safety.NAMES[rating.level]}, AUTO-APPROVED (switch set by {a.get('by')})] " + str(run())
    who = caller.current()
    asked = f"{who.label} asked: {desc}" if who.name else desc  # the Tester shows which client asked
    tok = approvals.request(tool_name, kwargs, asked, rating.level, control, client=who.label if who.name else "")
    PENDING[tok] = {"tool": tool_name, "kwargs": kwargs, "fingerprint": fp, "level": rating.level,
                    "expires": time.time() + approvals.TTL_S, "desc": desc, "client": who.key}
    d = approvals.wait(tok, APPROVAL_WAIT_S)
    if d is not None:
        return _finish(tok, d)
    return (f"WAITING FOR APPROVAL ({rating.text()}): {desc}\nNothing has been done yet. The person must click Approve "
            f"in the Windows MCP window (the Tester). Tell them what you asked for, then call check_approval(token=\"{tok}\").")


def _finish(tok: str, d: dict) -> str:
    p = PENDING.pop(tok, None)
    approvals.consume(tok)
    if p is None:
        raise ValueError("Unknown token (the server may have restarted); ask again.")
    if not d.get("approved"):
        return f"REJECTED by {d.get('by', 'the person')}: {p['desc']}" + (f" Note: {d['note']}" if d.get("note") else "")
    if d.get("fingerprint") != p["fingerprint"]:
        raise PolicyError("The approval does not match the requested action; nothing was done.")
    if time.time() > p["expires"]:
        raise PolicyError("The approval came after the request expired; nothing was done. Ask again.")
    if mode.decide(p["level"]) not in ("approve", "run"):
        raise PolicyError(f"The operating mode is now {mode.mode()}; the approved action was not run.")
    reset = _approved.set(p["fingerprint"])
    try:
        res = IMPLS[p["tool"]](**p["kwargs"])  # every check runs again on the live UI
    finally:
        _approved.reset(reset)
    audit("approved_action_run", {"tool": p["tool"]}, "ok", token=tok, by=d.get("by"))
    return f"APPROVED by {d.get('by', 'the person')} and done: {p['desc']}\n{res}"


def _guard_busy(hwnd: int) -> None:
    if desktop.is_busy(hwnd) and desktop.wait_until_responsive(hwnd, 20) < 0:
        raise RuntimeError("The window is not responding (busy for 20 s). Nothing was sent; try again later.")


# ============================================================ read (L0)
@tool()
def list_apps() -> str:
    """The programs this MCP may see or operate (registry), their tier, and whether they are running."""
    running = {w.process.lower() for w in desktop.top_windows()}
    rows = [{"id": a.id, "name": a.name, "process": a.process, "tier": a.tier,
             "running": a.process.lower() in running, "can_open": bool(a.open_app and a.exe)} for a in policy.apps]
    return json.dumps({"apps": rows, "readonly_switch": readonly_forced(), "mode": mode.state()["mode"]}, indent=1)


@tool()
def list_windows(title_regex: str = "") -> str:
    """Visible windows of allowed programs, front to back (the first is in front). Blocked windows are only counted."""
    ok, blocked = _allowed_windows()
    rows = [w.brief() | {"app": policy.app_for(w.process).id,
                         "tier": policy.tier_for(w.process, w.cls, w.title, w.pid)}
            for w in ok if not title_regex or re.search(title_regex, w.title, re.I)]
    return json.dumps({"windows": rows, "blocked_windows_not_shown": blocked}, indent=1, ensure_ascii=False)


@tool()
def screenshot(window: str, max_width: int = 1400, region: str = "") -> Image | str:
    """Picture of ONE allowed window (by hwnd or title regex). Works when it is covered; never changes focus.
    Whole-screen pictures are not offered: they could show blocked windows.
    region (optional) crops the picture, e.g. for slides: "x,y,w,h" in window pixels (as get_ui_tree prints them),
    or "element:<id>" for one control's box plus a 12 px margin (clipped to what is visible in the window)."""
    w = _window(window)
    img = desktop.capture_window(w.hwnd)
    if region.strip():
        if region.startswith("element:"):
            ex, ey, ew, eh = desktop.element_box(w.hwnd, desktop.element_at(w.hwnd, region.split(":", 1)[1].strip()))
            x, y, cw, ch = ex - 12, ey - 12, ew + 24, eh + 24
        else:
            try:
                x, y, cw, ch = (int(float(v)) for v in region.split(","))
            except ValueError:
                raise ValueError('region is "x,y,w,h" (window pixels) or "element:<id>".') from None
        box = (max(0, x), max(0, y), min(img.width, x + cw), min(img.height, y + ch))
        if box[2] <= box[0] or box[3] <= box[1]:
            raise ValueError(f"region {region!r} is outside the visible window ({img.width}x{img.height}); scroll first.")
        img = img.crop(box)
    return Image(data=desktop.encode(img, max_width), format="jpeg")


@tool()
def get_ui_tree(window: str, root: str = "0", max_depth: int = 6, max_nodes: int = 400,
                only_interactive: bool = False) -> str:
    """The UI Automation tree of an allowed window: [id] type 'name' value @x,y,w,h (window-relative pixels).
    Start at root='0' (the window) or a sub-element id to read deeper. Password values are never shown."""
    w = _window(window)
    nodes = desktop.ui_tree(w.hwnd, max_depth, max_nodes, only_interactive, root)
    _catalog_nodes(w, nodes)
    return f"Window {w.hwnd} {w.title!r} ({w.process})\n" + desktop.format_tree(nodes)


@tool()
def find_elements(window: str, name_regex: str = "", control_type: str = "", automation_id: str = "",
                  max_results: int = 30) -> str:
    """Search an allowed window's controls by name regex, control type and/or automation id."""
    w = _window(window)
    nodes = desktop.find(w.hwnd, name_regex or None, control_type or None, automation_id or None, max_results)
    _catalog_nodes(w, nodes)
    return desktop.format_tree(nodes) or "No match."


def _catalog_nodes(w: desktop.Win, nodes: list[dict]) -> None:
    """Commands seen in a tree read go into the control catalogue (for the person's bulk rating); never fails."""
    try:
        app = policy.app_for(w.process)
        catalog.record_nodes(app.id if app else w.process, nodes)
    except Exception:  # noqa: BLE001
        pass


@tool()
def scan_controls(window: str, show: int = 25) -> str:
    """Read ALL controls of an allowed window at once (fast: one UI Automation call) and add its commands to the
    control catalogue, so the person can rate many controls at once in the Tester (Controls tab) instead of approving
    each one when you first need it. Returns how many controls there are per level and the unrated ones with a
    suggested level. Only the person sets levels; use this before a workflow in an app you have not used much."""
    w = _window(window)
    app = policy.app_for(w.process)
    app_id = app.id if app else w.process
    found = catalog.scan_window(w.hwnd)
    catalog.record_nodes(app_id, found)
    catalog.flush()
    by_level: dict[str, int] = {}
    unrated, seen = [], set()
    person = safety.person_levels()
    for c in found:
        if not catalog.keep(c["type"], c["name"]) or (c["type"], c["name"]) in seen:
            continue
        seen.add((c["type"], c["name"]))
        r = safety.rate_control(app, c["type"], c["name"])
        by_level[r.level] = by_level.get(r.level, 0) + 1
        if r.basis == "not rated yet":
            sug = catalog.suggest(app_id, c["type"], c["name"], person)
            unrated.append({"type": c["type"], "name": c["name"], **({"suggested": sug[0], "why": sug[1]} if sug else {})})
    unrated.sort(key=lambda d: "suggested" not in d)
    return json.dumps({"window": f"{w.title.strip()} ({w.process})", "controls_read": len(found),
                       "commands": len(seen), "by_level": dict(sorted(by_level.items())),
                       "unrated": len(unrated), "unrated_with_suggestion": sum("suggested" in d for d in unrated),
                       "first_unrated": unrated[:max(0, min(show, 200))],
                       "next": "Ask the person to review these in the Tester (Controls tab > Discovered): they can accept "
                               "the suggestions in one go. You cannot set levels."}, indent=1, ensure_ascii=False)


@tool()
def read_text(window: str, element_id: str = "0", max_chars: int = 6000) -> str:
    """The text of a control (document, email body, field) or of the whole window. Password fields are never read."""
    w = _window(window)
    return desktop.read_text(desktop.element_at(w.hwnd, element_id), max_chars) or "(no text)"


@tool()
def operating_mode() -> str:
    """The operating mode the person set (observer / user / supervisor), how long it lasts, and what it allows."""
    st = mode.state()
    allows = {"observer": "L0-L1 (look only)", "user": "L0-L2", "supervisor": "L0-L2, and L3 with the person's approval"}
    out = {**{k: v for k, v in st.items() if k != "until"}, "allows": allows[st["mode"]],
           "never": "L4 is refused in every mode",
           "send_guard": sendguard.status()}   # sends (e-mail, web forms, posts, bookings): limits and recent ones
    return json.dumps(out, indent=1, ensure_ascii=False)


@tool()
def tool_safety() -> str:
    """The safety level of every tool (config/tool_safety.yaml)."""
    return json.dumps({n: safety.tool_level(n) or "UNASSIGNED (L3)" for n in TOOL_NAMES}, indent=1)


@tool()
def control_level(window: str, element_id: str) -> str:
    """The safety level of one control and why (name rules, a person's setting, its type, or not rated yet)."""
    w, e = _element(window, element_id, needed=OBSERVE)
    r = safety.rate_control(policy.app_for(w.process), e.control_type or "", e.name or "")
    return json.dumps({"control": _where(w, e), "level": r.level, "name": safety.NAMES[r.level], "basis": r.basis,
                       "set_by_person": r.person_set, "in_this_mode": mode.decide(r.level)}, indent=1, ensure_ascii=False)


# ============================================================ view (L1)
@tool()
def reveal(window: str, element_id: str, expand: bool = True, expect_name: str = "") -> str:
    """Open or close a menu, drop-down, expander or tree node, or select a tab, to see what's inside. It never
    presses anything else (it refuses ordinary buttons). Then re-read the tree; popups are separate windows of
    the same program (list_windows)."""
    w, e = _element(window, element_id, expect_name=expect_name, needed=OBSERVE)
    r = safety.rate_control(policy.app_for(w.process), e.control_type or "", e.name or "")
    if r.level == "L4":
        raise PolicyError(f"{_where(w, e)} is L4 Never ({r.basis}); not even opened.")
    if mode.decide("L1") != "run":
        raise PolicyError(mode.explain("L1"))
    _guard_busy(w.hwnd)
    return f"{desktop.reveal(e, expand)}: {_where(w, e)}"


@tool()
def hide_popups(window: str) -> str:
    """Close the open menus and drop-downs of the window's program (never its main window)."""
    w = _window(window)
    n = desktop.close_popups(w.pid)
    return f"Closed {n} popup(s)." if n else "No open popups."


@tool()
def arrange_window(window: str, how: Literal["restore", "maximize", "minimize", "front", "rect"] = "front",
                   rect: list[int] | None = None) -> str:
    """Restore, maximize, minimize, bring to the front, or place a window at rect=[x, y, w, h]. Changes the view only."""
    w = _window(window)
    if mode.decide("L1") != "run":
        raise PolicyError(mode.explain("L1"))
    return desktop.arrange(w.hwnd, how, rect)


_OPEN_TRIES: dict[str, float] = {}  # app id -> time of the last start (one start per app per 5 min)


def _show_outlook_inbox() -> bool:
    """Outlook started by the calendar reader (COM) runs without a window, and starting OUTLOOK.EXE again does
    nothing then. Ask the running Outlook to show its Inbox instead (view only; reads no mail)."""
    import win32com.client
    win32com.client.Dispatch("Outlook.Application").GetNamespace("MAPI").GetDefaultFolder(6).Display()
    return True


@tool()
def open_app(app: str) -> str:
    """Start an allowed program, or show its window, by its registry id (see list_apps), e.g. 'outlook' for
    Outlook (classic). Only programs a person marked `open_app: true` (with an `exe` path) in the registry can be started, with no
    arguments: it never opens a file, link or account. If a window of the program is already open, nothing is
    started. Outlook running without a window (started by outlook_busy) is asked to show its Inbox."""
    a = next((x for x in policy.apps if x.id == app), None)
    if a is None:
        raise PolicyError(f"'{app}' is not in registry.yaml; list_apps shows the allowed ids.")
    if not (a.open_app and a.exe):
        raise PolicyError(f"'{app}' is not marked open_app: true with an exe path in registry.yaml, so it can't be "
                          "started; only the person can add that.")
    if policy.tier_for(a.process) == "blocked":
        raise PolicyError(f"Refused: {a.name} is blocked.")
    if mode.decide("L2") != "run":
        raise PolicyError(mode.explain("L2"))

    def windows():
        return [w for w in desktop.top_windows() if w.process.lower() == a.process.lower()]

    def wait(what: str) -> str:
        for _ in range(40):  # up to ~20 s for its first window
            time.sleep(0.5)
            if windows():
                return f"{what}; its window is open (list_windows)."
        return f"{what}; no window yet (it may still be loading or asking to sign in). Check list_windows."

    if windows():
        return f"{a.name} is already open; nothing started (list_windows shows its windows)."
    last = _OPEN_TRIES.get(a.id, 0.0)
    if time.time() - last < 300:
        raise PolicyError(f"{a.name} was started {int(time.time() - last)} s ago and still has no window; "
                          "not starting it again within 5 minutes. The person can check the PC.")
    import subprocess
    exe = os.path.normpath(a.exe)
    if os.path.basename(exe).lower() != a.process.lower() or not os.path.isfile(exe):
        raise PolicyError(f"Refused: exe {a.exe!r} is missing or is not {a.process}.")
    _OPEN_TRIES[a.id] = time.time()
    running = desktop.process_running(a.process)
    if running:  # a copy without a window: never start a second one
        if a.process.lower() == "outlook.exe":
            _show_outlook_inbox()
            return wait(f"{a.name} was running without a window; asked it to show the Inbox")
        return f"{a.name} is running without a window; not starting a second copy. The person can check the PC."
    subprocess.Popen([exe], cwd=os.path.dirname(exe), close_fds=True,
                     creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP)
    return wait(f"Started {a.name}")


# ============================================================ act (L2-L3)
@tool()
def click_element(window: str, element_id: str, expect_type: str = "", expect_name: str = "") -> str:
    """Activate a control (button, menu item, link, list item) by element id, using UI Automation (a real mouse
    click only as a fallback). Pass expect_type and expect_name from get_ui_tree so a changed control is caught."""
    w, e = _element(window, element_id, expect_type, expect_name)
    rating = _rate(w, e.control_type or "", e.name or "", "click_element")

    def run():
        _guard_busy(w.hwnd)
        return f"Activated {_where(w, e)} via {desktop.invoke(e, w.hwnd)}."
    return _act("click_element", {"window": str(w.hwnd), "element_id": element_id, "expect_type": e.control_type or "",
                                  "expect_name": e.name or ""},
                f"Press {_where(w, e)}", rating, run, _control(w, e))


@tool()
def set_toggle(window: str, element_id: str, on: bool, expect_type: str = "CheckBox", expect_name: str = "") -> str:
    """Set a checkbox or toggle on or off (nothing happens if it already is)."""
    w, e = _element(window, element_id, expect_type, expect_name)
    if desktop.toggle_state(e) == on:
        return f"{e.name!r} is already {'on' if on else 'off'}."
    rating = _rate(w, e.control_type or "", e.name or "", "set_toggle")

    def run():
        _guard_busy(w.hwnd)
        for _ in range(3):
            if desktop.toggle_state(e) == on:
                break
            desktop.toggle(e)
        return f"{e.name!r} is {'on' if desktop.toggle_state(e) else 'off'}."
    return _act("set_toggle", {"window": str(w.hwnd), "element_id": element_id, "on": on,
                               "expect_type": e.control_type or "", "expect_name": e.name or ""},
                f"Switch {_where(w, e)} {'on' if on else 'off'}", rating, run, _control(w, e))


@tool()
def select_item(window: str, element_id: str, item: str, expect_type: str = "", expect_name: str = "") -> str:
    """Select an item by its visible text in a list, tree or combo box (element_id = the container). In lists and
    trees this only selects (it does not open the item)."""
    w, e = _element(window, element_id, expect_type, expect_name)
    app = policy.app_for(w.process)
    item_r = safety.rate_control(app, "ListItem", item)
    if item_r.level == "L4":
        raise PolicyError(f"Item {item!r} is L4 Never ({item_r.basis}).")
    if e.control_type in ("List", "Tree", "DataGrid", "Table"):
        rating = safety.Rating("L2", "selecting an item in a list only changes the selection")
        if item_r.basis.startswith("name matches supervisor"):
            rating = item_r
    else:
        rating = _rate(w, e.control_type or "", e.name or "", "select_item")
        if safety.rank(item_r.level) > safety.rank(rating.level) and item_r.basis != "not rated yet":
            rating = item_r

    def run():
        _guard_busy(w.hwnd)
        desktop.select(e, item)
        return f"Selected {item!r} in {_where(w, e)}."
    return _act("select_item", {"window": str(w.hwnd), "element_id": element_id, "item": item,
                                "expect_type": e.control_type or "", "expect_name": e.name or ""},
                f"Select {item!r} in {_where(w, e)}", rating, run, _control(w, e))


SET_TEXT_MAX_EXISTING = 200


@tool()
def set_text(window: str, element_id: str, text: str, expect_type: str = "Edit", expect_name: str = "") -> str:
    """Replace the value of a short field (search box, subject line, cell editor). It refuses password fields,
    documents and fields that already hold long text (that would be lost): use type_text at the cursor instead."""
    w, e = _element(window, element_id, expect_type, expect_name)
    if desktop.is_password(e):
        raise PolicyError("Password fields are never filled by the MCP.")
    if e.control_type == "Document":
        raise PolicyError("set_text would replace the whole document; use type_text at the cursor instead.")
    cur = desktop.value_of(e) or ""
    if len(cur) > SET_TEXT_MAX_EXISTING:
        raise PolicyError(f"The field already holds {len(cur)} characters that set_text would replace; "
                          "use type_text at the cursor instead.")
    rating = _rate(w, e.control_type or "", e.name or "", "set_text")

    def run():
        _guard_busy(w.hwnd)
        desktop.set_value(e, text)
        return f"Set {_where(w, e)} ({len(text)} characters)."
    return _act("set_text", {"window": str(w.hwnd), "element_id": element_id, "text": text,
                             "expect_type": e.control_type or "", "expect_name": e.name or ""},
                f"Set {_where(w, e)} to {text[:80]!r}" + ("..." if len(text) > 80 else ""), rating, run, _control(w, e))


@tool()
def type_text(window: str, text: str) -> str:
    """Type plain text at the cursor of the focused control in the window (brought to the front first). No Enter,
    Tab or shortcuts, except that line breaks are allowed in a document or email body. Refused in password fields."""
    w = _window(window, INTERACT)
    if "\t" in text:
        raise ValueError("Tabs are not typed; move between fields with element tools.")

    def run():
        _guard_busy(w.hwnd)
        desktop.focus(w.hwnd)
        time.sleep(0.15)
        fg = desktop.foreground()
        if fg is None or fg.pid != w.pid:
            raise RuntimeError("Could not bring the window to the front; nothing was typed.")
        f = desktop.focused_element()
        if f is None or f.process_id != w.pid:
            raise RuntimeError("No focused control in that window; click into the field first.")
        if desktop.is_password(f):
            raise PolicyError("The cursor is in a password field; the MCP never types there.")
        app = policy.app_for(w.process)
        if ("\n" in text or "\r" in text) and app and not app.allow_line_breaks:
            raise PolicyError(f"Line breaks act as Enter in {app.name}, which sends the message; type the text "
                              "without line breaks (sending is a separate L3 step).")
        if ("\n" in text or "\r" in text) and f.control_type != "Document":
            raise PolicyError("Line breaks act as Enter in a single-line field (that can submit or send). "
                              "Line breaks are only typed into a document or email body.")
        r = safety.rate_control(policy.app_for(w.process), f.control_type or "", f.name or "")
        if r.level == "L4" or (r.person_set and safety.rank(r.level) > safety.rank("L2")):
            raise PolicyError(f"The focused control is {r.text()}; typing there is not allowed as L2.")
        desktop.type_text(text)
        return f"Typed {len(text)} characters into {f.control_type} {(f.name or '')[:40]!r} of {w.title.strip()!r}."
    return _act("type_text", {"window": str(w.hwnd), "text": text}, f"Type {len(text)} characters into "
                f"{w.title.strip()!r}", safety.Rating("L2", "plain typing at the cursor"), run)


@tool()
def send_keys(window: str, keys: str) -> str:
    """Bring the window to the front and send shortcut keys (pywinauto syntax: {ENTER}, ^s = Ctrl+S, %f = Alt+F,
    {UP}; on a Mac ^ is Command, % Option, + Shift, # Control, so ^s = Cmd+S). Always L3 Supervisor (a person
    approves); keys that delete are L4 Never."""
    w = _window(window, INTERACT)
    rating = safety.rate_keys(keys)

    def run():
        _guard_busy(w.hwnd)
        desktop.focus(w.hwnd)
        time.sleep(0.15)
        fg = desktop.foreground()
        if fg is None or fg.pid != w.pid:
            raise RuntimeError("Could not bring the window to the front; keys not sent.")
        f = desktop.focused_element()
        if f is not None and desktop.is_password(f):
            raise PolicyError("The cursor is in a password field; the MCP never types there.")
        desktop.send_keys(keys)
        return f"Sent keys to {w.title.strip()!r}."
    app = policy.app_for(w.process)
    return _act("send_keys", {"window": str(w.hwnd), "keys": keys}, f"Send keys {keys!r} to {w.title.strip()!r}",
                rating, run, app=app.id if app else w.process)


@tool()
def click_at(window: str, x: float, y: float, button: Literal["left", "right"] = "left", double: bool = False) -> str:
    """Fallback click on a point of a window: x, y are FRACTIONS of the window's width and height (0..1, measured
    on its screenshot). The point must be on that window (not covered), and the control under it is rated too.
    At least L3 Supervisor."""
    w = _window(window, INTERACT)
    if not (0 <= x <= 1 and 0 <= y <= 1):
        raise ValueError("x and y are fractions between 0 and 1.")
    if w.minimized:
        raise ValueError("The window is minimized.")
    sx, sy = w.rect[0] + int(x * w.rect[2]), w.rect[1] + int(y * w.rect[3])
    if desktop.top_window_at(sx, sy) != w.hwnd:
        raise PolicyError("Another window covers that point; nothing clicked.")
    e = desktop.element_from_point(sx, sy)
    if e.process_id != w.pid:
        raise PolicyError("The point is not on a control of that window; nothing clicked.")
    r = safety.rate_control(policy.app_for(w.process), e.control_type or "", e.name or "")
    rating = r if r.level == "L4" else safety.Rating(safety.higher("L3", r.level), f"click on a point; control: {r.basis}")

    def run():
        _guard_busy(w.hwnd)
        if desktop.top_window_at(sx, sy) != w.hwnd:
            raise RuntimeError("Another window now covers that point; nothing clicked.")
        desktop.click_screen(sx, sy, button, double)
        return f"Clicked {button} on {_where(w, e)}."
    return _act("click_at", {"window": str(w.hwnd), "x": x, "y": y, "button": button, "double": double},
                f"{'Double-' if double else ''}{button}-click {_where(w, e)}", rating, run, _control(w, e))


def _control(w: desktop.Win, e) -> dict:
    app = policy.app_for(w.process)
    return {"app": app.id if app else w.process, "type": e.control_type or "", "name": e.name or ""}


# ============================================================ approvals
@tool()
def check_approval(token: str, wait_s: float = 60) -> str:
    """After WAITING FOR APPROVAL: wait up to wait_s seconds for the person's decision in the Tester. If they
    approved, the action runs now (every check is repeated on the live window first)."""
    if token not in PENDING:
        raise ValueError("Unknown or already used token (or the server restarted); ask again.")
    who = caller.current()
    if PENDING[token].get("client", who.key) != who.key:
        raise PolicyError("That request was made by another client; only it can check or run it.")
    if PENDING[token]["tool"] in caller.DESKTOP_TOOLS:
        busy = caller.LEASE.claim(who)
        if busy:
            raise PolicyError(busy)
    d = approvals.wait(token, min(max(wait_s, 0), 300))
    if d is None:
        if approvals.get_request(token) is None:
            PENDING.pop(token, None)
            return "The request expired or was cancelled; nothing was done."
        return f"Still waiting for the person to approve or reject in the Tester (token {token})."
    return _finish(token, d)


@tool()
def cancel_action(token: str = "") -> str:
    """Withdraw a request waiting for approval (or all of yours if token is empty)."""
    me = caller.current().key
    toks = [t for t in ([token] if token else list(PENDING)) if PENDING.get(t, {}).get("client", me) == me]
    for t in toks:
        PENDING.pop(t, None)
    n = sum(approvals.cancel(t) for t in toks) if toks else 0
    return f"Withdrew {n} request(s)."


# ============================================================ cluster (Bitvise SSH, one session the person unlocks)
from . import cluster as cl  # noqa: E402


def _cluster_roots(cluster: str) -> tuple[list[str], list[str]]:
    c = cl.cluster_cfg(cluster)
    return list(c.get("remote_roots") or []), list(c.get("local_roots") or [])


def _cluster_call(fn):
    try:
        return fn()
    except cl.ClusterRefused as ex:
        raise PolicyError(str(ex))


@tool()
def cluster_status(cluster: str = "") -> str:
    """Whether a session to the cluster is open (the person unlocks it in the session window), and the allowed
    remote and local folders."""
    cluster = cl.default_id(cluster)
    remote, local = _cluster_roots(cluster)
    return json.dumps({**cl.status(cluster), "remote_folders": remote, "local_folders": local}, indent=1)


@tool()
def cluster_connect(cluster: str = "") -> str:
    """Open the cluster session: after the person approves, a session window opens where THE PERSON types the
    Bitvise key passphrase and answers Duo. The agent never sees those. Then call cluster_status until it is open."""
    cluster = cl.default_id(cluster)
    cl.cluster_cfg(cluster)
    return _act("cluster_connect", {"cluster": cluster}, f"Log in to {cl.cluster_cfg(cluster).get('name', cluster)} "
                f"(the person unlocks the session)", safety.Rating("L3", "logs in to a remote machine"),
                lambda: cl.launch_session(cluster))


@tool()
def cluster_disconnect(cluster: str = "") -> str:
    """Close the cluster session."""
    cluster = cl.default_id(cluster)
    return cl.close_session(cluster)


@tool()
def cluster_run(command: str, cluster: str = "") -> str:
    """Run a READ-ONLY command in the first allowed remote folder: ls, cat, head, tail, grep, find, du, squeue,
    sacct, seff, scontrol show, ... optionally piped (|). No ; && > $ or other shell features, and paths must stay
    in the allowed folders. Writes use cluster_mkdir / cluster_upload / cluster_submit / cluster_cancel."""
    cluster = cl.default_id(cluster)
    remote, _ = _cluster_roots(cluster)
    cfg = cl.config()
    _cluster_call(lambda: cl.check_read_only(command, cfg, remote, remote[0]))
    out, code = cl.run_script(cluster, f"cd {cl.q(remote[0])} && {command}")
    lim = int((cfg.get("limits") or {}).get("output_max_chars", 20000))
    more = f"\n... ({len(out) - lim} more characters cut)" if len(out) > lim else ""
    return f"[exit {code}]\n{out[:lim]}{more}"


@tool()
def cluster_relay_status(cluster: str = "") -> str:
    """Whether cluster commands run on a relay job (a small CPU job, see cluster_relay_start) or on the login node,
    and the relay job's state. A relay that has ended is forgotten here (commands go back to the login node)."""
    cluster = cl.default_id(cluster)
    jid = cl.relay_job(cluster)
    if not jid:
        return "No relay: commands run on the login node."
    out, code = cl.run_script(cluster, cl.relay_status_script(jid), direct=True)
    if out.strip() == "GONE":
        cl.set_relay_job(cluster, None)
        return f"Relay job {jid} has ended; forgotten. Commands run on the login node again."
    return f"Relay job {jid} (user|state|name|node|time left): {out.strip()} [exit {code}]"


@tool()
def cluster_relay_start(cluster: str = "") -> str:
    """Start a relay: a small CPU job (partition, cpus, mem, time from the 'relay' block in cluster.yaml, which the
    person writes) that every later cluster command runs on via srun, instead of on the login node. Use it when the
    login node hangs on the project storage. The job is submitted from /tmp; nothing is written to the project folder."""
    cluster = cl.default_id(cluster)
    rc = _cluster_call(lambda: cl.relay_cfg(cluster))
    old = cl.relay_job(cluster)
    if old:
        out, _ = cl.run_script(cluster, cl.relay_status_script(old), direct=True)
        if out.strip() != "GONE":
            return f"A relay is already registered: job {old} ({out.strip()}). Stop it first with cluster_relay_stop."
        cl.set_relay_job(cluster, None)

    def run():
        out, code = cl.run_script(cluster, cl.relay_start_script(rc), direct=True)
        jid = out.strip().split(";")[0]
        if code != 0 or not re.fullmatch(r"\d+", jid):
            return f"[exit {code}] {out.strip()[:500]}"
        cl.set_relay_job(cluster, jid)
        return (f"Relay job {jid} submitted ({rc['partition']}, {rc['cpus']} CPU, {rc['mem']}, {rc['time']}). "
                "Commands go through it once it is RUNNING (cluster_relay_status); until then they report RELAY.")
    return _act("cluster_relay_start", {"cluster": cluster},
                f"Start a relay job on {cluster} ({rc['partition']}, {rc['cpus']} CPU, {rc['mem']}, {rc['time']})",
                safety.Rating("L3", "starts a small CPU job that uses the allocation"), run)


@tool()
def cluster_relay_stop(cluster: str = "") -> str:
    """Cancel the relay job and run commands on the login node again."""
    cluster = cl.default_id(cluster)
    jid = cl.relay_job(cluster)
    if not jid:
        return "No relay registered."

    def run():
        out, code = cl.run_script(cluster, cl.cancel_script(jid), direct=True)
        if code == 0 or "no such queued/running job" in out:
            cl.set_relay_job(cluster, None)
        return f"[exit {code}] {out.strip()}" + ("; relay forgotten" if cl.relay_job(cluster) is None else "")
    return _act("cluster_relay_stop", {"cluster": cluster}, f"Cancel relay job {jid} on {cluster}",
                safety.Rating("L3", "cancels the relay job (one of the person's own jobs)"), run)


@tool()
def cluster_report(name: str = "", params: dict[str, str] | None = None, cluster: str = "") -> str:
    """Run a SAVED read-only report from cluster.yaml by name, e.g. gpu_status (free GPUs per partition and type),
    start_estimate (when a job would start if submitted now; nothing is submitted), my_jobs, job_history.
    Without a name: lists the saved reports and their parameters (with defaults). params: {"partitions": "gpu_devel,gpu_b200"}."""
    cluster = cl.default_id(cluster)
    remote, _ = _cluster_roots(cluster)
    cfg = cl.config()
    if not name:
        return json.dumps(cl.list_reports(cfg), indent=1)
    script = _cluster_call(lambda: cl.report_script(name, params, cfg, remote, remote[0]))
    out, code = cl.run_script(cluster, script)
    lim = int((cfg.get("limits") or {}).get("output_max_chars", 20000))
    more = f"\n... ({len(out) - lim} more characters cut)" if len(out) > lim else ""
    return f"[exit {code}]\n{out[:lim]}{more}"


@tool()
def cluster_mkdir(remote_dir: str, cluster: str = "") -> str:
    """Create a folder (and its parents) inside the allowed remote folders."""
    cluster = cl.default_id(cluster)
    remote, _ = _cluster_roots(cluster)
    remote_dir = _cluster_call(lambda: cl.check_remote_path(remote_dir, remote, remote[0]))   # absolute: snippets may run on a relay
    return _act("cluster_mkdir", {"remote_dir": remote_dir, "cluster": cluster}, f"Create folder {remote_dir} on {cluster}",
                safety.Rating("L2", "creates a folder; nothing is overwritten"),
                lambda: "\n".join(map(str, cl.run_script(cluster, cl.mkdir_script(remote_dir, remote)))))


@tool()
def cluster_upload(local_path: str, remote_path: str, cluster: str = "") -> str:
    """Upload a small local file (scripts, YAML; size limit in cluster.yaml) to a NEW remote file inside the allowed
    folders. Never overwrites: choose a new name. L3: the person approves each upload."""
    cluster = cl.default_id(cluster)
    remote, local = _cluster_roots(cluster)
    lim = int((cl.config().get("limits") or {}).get("upload_max_mb", 5)) * 1024 * 1024
    lp = _cluster_call(lambda: cl.check_local_path(local_path, local))
    remote_path = _cluster_call(lambda: cl.check_remote_path(remote_path, remote, remote[0]))   # absolute: snippets may run on a relay
    if not lp.is_file():
        raise ValueError(f"{lp} is not a file.")
    if lp.stat().st_size > lim:
        raise PolicyError(f"{lp.stat().st_size} bytes is over the upload limit ({lim} bytes); large data transfers "
                          "are done in the Bitvise SFTP window by the person.")

    def run():
        out, code = cl.run_script(cluster, cl.upload_script(remote_path, lp.read_bytes(), remote))
        return f"[exit {code}] {out.strip()}"
    return _act("cluster_upload", {"local_path": local_path, "remote_path": remote_path, "cluster": cluster},
                f"Upload {lp.name} ({lp.stat().st_size} bytes) to {remote_path} on {cluster}",
                safety.Rating("L3", "puts a file on a remote machine"), run)


@tool()
def cluster_download(remote_path: str, local_path: str, cluster: str = "") -> str:
    """Download a remote file (size limit in cluster.yaml) to a NEW local file inside the allowed local folders.
    Never overwrites a local file."""
    cluster = cl.default_id(cluster)
    remote, local = _cluster_roots(cluster)
    lim = int((cl.config().get("limits") or {}).get("download_max_mb", 50)) * 1024 * 1024
    remote_path = _cluster_call(lambda: cl.check_remote_path(remote_path, remote, remote[0]))   # absolute: snippets may run on a relay
    lp = _cluster_call(lambda: cl.check_local_path(local_path, local))
    if lp.exists():
        raise PolicyError(f"{lp} already exists; downloads never overwrite. Choose a new name.")
    if not lp.parent.is_dir():
        raise ValueError(f"Local folder {lp.parent} does not exist.")

    def run():
        import base64
        timeout = max(600, 2 * lim / 1e6)      # ~2 s per MB of the limit, at least 10 min
        if cl.can_fetch(cluster):
            # raw bytes through the same session into a new .part file, SHA-256 checked against the cluster's copy
            t0 = time.time()
            part = lp.with_name(lp.name + ".pmcp-part")
            if part.exists():
                raise PolicyError(f"{part} exists (an earlier download stopped); remove it by hand first.")
            r = cl.fetch(cluster, cl.fetch_script(remote_path, remote, lim), str(part), lim, timeout)
            if not r.get("bytes"):
                return f"[exit {r.get('exit')}] {r.get('output', '')[:500]}"
            out, code = cl.run_script(cluster, cl.checksum_script(remote_path, remote), timeout=max(120, lim / 2e8))
            if code != 0 or out.strip() != r["sha256"]:
                part.unlink(missing_ok=True)
                return f"Checksum mismatch or error ([exit {code}] {out.strip()[:200]}); nothing kept."
            os.rename(part, lp)                 # fails if lp appeared meanwhile: never overwrites
            dt = time.time() - t0
            return (f"Downloaded {r['bytes']} bytes to {lp} in {dt:.0f} s ({r['bytes'] / 1e6 / max(dt, 0.1):.1f} MB/s), "
                    f"SHA-256 verified.")
        # sessions started before binary fetch existed: base64 text (~1 MB/s)
        out, code = cl.run_script(cluster, cl.download_script(remote_path, remote, lim), timeout=timeout)
        if code != 0 or "__PMCP_B64_START__" not in out:
            return f"[exit {code}] {out.strip()[:500]}"
        data = base64.b64decode(out.split("__PMCP_B64_START__", 1)[1])
        with open(lp, "xb") as f:  # exclusive create: never overwrites
            f.write(data)
        return f"Downloaded {len(data)} bytes to {lp}."
    return _act("cluster_download", {"remote_path": remote_path, "local_path": local_path, "cluster": cluster},
                f"Download {remote_path} from {cluster} to {lp}", safety.Rating("L2", "new local file; never overwrites"), run)


@tool()
def cluster_submit(script_path: str, cluster: str = "") -> str:
    """Submit a Slurm job script (sbatch) that is already inside the allowed remote folders; it runs in the script's
    folder. Returns the job id. L3: the person approves each submission."""
    cluster = cl.default_id(cluster)
    remote, _ = _cluster_roots(cluster)
    script_path = _cluster_call(lambda: cl.check_remote_path(script_path, remote, remote[0]))   # absolute: snippets may run on a relay
    return _act("cluster_submit", {"script_path": script_path, "cluster": cluster}, f"Submit job {script_path} on {cluster}",
                safety.Rating("L3", "starts a job on the cluster (uses the allocation)"),
                lambda: "[exit {1}] {0}".format(*cl.run_script(cluster, cl.submit_script(script_path, remote))))


@tool()
def cluster_cancel(job_id: str, cluster: str = "") -> str:
    """Cancel ONE of your own jobs by id. Cancelling all jobs or other users' jobs is not possible."""
    cluster = cl.default_id(cluster)
    script = _cluster_call(lambda: cl.cancel_script(job_id))
    return _act("cluster_cancel", {"job_id": job_id, "cluster": cluster}, f"Cancel job {job_id} on {cluster}",
                safety.Rating("L3", "stops a running job (its progress may be lost)"),
                lambda: "[exit {1}] {0}".format(*cl.run_script(cluster, script)))


@tool()
def cluster_remove(paths: list[str], cluster: str = "") -> str:
    """Remove up to 20 FILES that are logs, settings or scripts (.txt .log .yaml .yml .sub .py .json) inside the
    allowed remote folders, e.g. leftovers of failed or cancelled jobs. Data and results (.raw .hdf5 .tif .sqlite3 ...)
    and folders can never be removed. L3: the person approves each request in the Tester."""
    cluster = cl.default_id(cluster)
    remote, _ = _cluster_roots(cluster)
    paths = [_cluster_call(lambda p=p: cl.check_remote_path(p, remote, remote[0])) for p in paths]   # absolute
    script = _cluster_call(lambda: cl.remove_script(list(paths), remote))
    return _act("cluster_remove", {"paths": list(paths), "cluster": cluster},
                f"Remove {len(paths)} file(s) on {cluster}: " + ", ".join(p.rsplit('/', 1)[-1] for p in paths),
                safety.Rating("L3", "removes logs/settings/scripts; data and results are never removable"),
                lambda: "[exit {1}] {0}".format(*cl.run_script(cluster, script)))


# ============================================================ PPMS (read-only statistics; site in site.yaml)
from . import ppms as pp, ppms_stats as ps  # noqa: E402
from datetime import date as _date, datetime as _datetime  # noqa: E402

PPMS_STAT_COLS = ["sessions", "past_booked_h", "used_h", "used_pct", "unbooked", "unbooked_used_h", "no_shows", "no_show_h", "upcoming", "cancelled",
                  "cancelled_h", "cancel_after_start", "cancel_lt_24h", "cancel_1_3d", "cancel_3_7d", "cancel_gt_7d",
                  "median_cancel_lead_h", "median_booking_lead_d", "assisted"]


def _ppms_call(fn):
    try:
        return fn()
    except pp.PPMSRefused as ex:
        raise PolicyError(str(ex))


def _ppms_dates(start: str, end: str) -> tuple[_date, _date]:
    try:
        s, e = _date.fromisoformat(start), _date.fromisoformat(end)
    except ValueError:
        raise ValueError("start and end are dates like 2026-09-01.") from None
    if e < s:
        raise ValueError("end is before start.")
    if (e - s).days > 400:
        raise PolicyError("At most 400 days per request (one PPMS call per instrument per day); split the period.")
    return s, e


@tool()
def ppms_status(core: str = "") -> str:
    """PPMS connection for one core (empty = the default core; others from cores: in site.yaml): whether its API key
    is in place, the core, and its instruments (id, name). If the core's id is not set yet, lists the cores its key
    sees (GetCoresList) instead."""
    cfg = _ppms_call(lambda: pp.config(core))
    info = {"core": cfg.get("core_label"), "core_id": cfg.get("core_id"), "key_in_place": pp.has_key(cfg),
            "key_name": cfg.get("key_name") or "PPMS_API_KEY", "key_file": str(pp.key_path()),
            "allowed_actions": cfg.get("allowed_actions")}
    if info["key_in_place"]:
        c = pp.Client(cfg)
        if cfg.get("core_id") is None:
            info["cores_seen_by_key"] = _ppms_call(lambda: c.get("GetCoresList"))
        else:
            info["instruments"] = _ppms_call(c.systems)
    return json.dumps(info, indent=1, default=str)


@tool()
def ppms_sessions(start: str, end: str, instrument: str = "", max_rows: int = 200, core: str = "") -> str:
    """List PPMS sessions (bookings, cancelled ones included) between start and end (YYYY-MM-DD, inclusive) for all
    instruments of the core (empty = the default core, or a name from cores: in site.yaml) or one (name part, or id). Columns: start, instrument, user, group, booked and
    used hours, cancelled / when / by, no-show, unbooked (used without a booking), booked date. A CSV with every row is saved in the report folder."""
    s, e = _ppms_dates(start, end)
    rows = _ppms_call(lambda: ps.collect(s, e, instrument, "all", client=pp.Client(pp.config(core))))
    out = ps.report_dir() / f"sessions_{core + '_' if core else ''}{s}_{e}_{instrument or 'all'}_{_datetime.now():%Y%m%d-%H%M%S}.csv"
    ps.write_csv(rows, out)
    view = [{"start": r["start"].strftime("%Y-%m-%d %H:%M"), "instrument": r["system"], "user": r["user"],
             "group": r["group"], "booked_h": r["booked_h"], "used_h": r["used_h"],
             "cancelled": "yes" if r["cancelled"] else "", "cancelled_at": r["cancelled_at"].strftime("%Y-%m-%d %H:%M")
             if r["cancelled_at"] else "", "cancel_lead_h": r["cancel_lead_h"], "cancelled_by": r["cancelled_by"],
             "no_show": "yes" if r["no_show"] else "", "unbooked": "yes" if r["unbooked"] else "",
             "booked_lead_d": r["booking_lead_d"]} for r in rows]
    return f"{len(rows)} sessions; CSV: {out}\n\n" + ps.markdown(view, limit=max(1, min(max_rows, 1000)))


@tool()
def ppms_stats(start: str, end: str, by: str = "instrument", instrument: str = "", core: str = "") -> str:
    """Usage statistics from PPMS between start and end (YYYY-MM-DD, inclusive), grouped by one or more of
    instrument, month, week, weekday, user, group (comma-separated, e.g. "instrument,month").
    Per group: sessions, booked vs used hours (used_pct), no-shows (ended, never unlocked, no time used), upcoming,
    cancellations (count, hours) by how early they came (after start, <24 h, 1-3 d, 3-7 d, >7 d before the start),
    median cancellation lead (h), median booking lead (days), assisted sessions. Tables are saved as CSV.
    core: empty = the default core, or another core from cores: in site.yaml."""
    s, e = _ppms_dates(start, end)
    rows = _ppms_call(lambda: ps.collect(s, e, instrument, "all", client=pp.Client(pp.config(core))))
    agg = ps.aggregate(rows, by)
    stamp = f"{core + '_' if core else ''}{s}_{e}_{instrument or 'all'}_{_datetime.now():%Y%m%d-%H%M%S}"
    out = ps.report_dir() / f"stats_{by.replace(',', '-')}_{stamp}.csv"
    ps.write_csv(agg, out)
    ps.write_csv(rows, ps.report_dir() / f"sessions_{stamp}.csv")
    keys = [k.strip() for k in by.split(",") if k.strip()]
    return (f"{len(rows)} sessions ({sum(r['cancelled'] for r in rows)} cancelled), {s} to {e}, "
            f"{instrument or 'all instruments'}. CSV: {out}\n"
            "used_pct = used / booked hours of past, not-cancelled booked sessions; unbooked = used without a booking "
            "(billed by PPMS, in used_h); cancel_* = how long before the start.\n\n"
            + ps.markdown(agg, keys + PPMS_STAT_COLS, limit=200))


from . import ppms_billing as pb  # noqa: E402


@tool()
def ppms_billing_review(month: str, core: str = "", max_rows: int = 80) -> str:
    """Monthly business and billing review of a PPMS core (month like "2026-10"; core empty = the default core, or a name from cores: in site.yaml).
    Every session of the month (bookings, cancellations, use without a booking) is checked for billing gaps: used
    but not priced, no group, priced but not invoiced, time used on cancelled sessions, unlocked without time,
    overruns, charged cancellations, no-shows and late cancellations (policy), staff groups. Also: totals, amount and
    invoiced / not invoiced per instrument and group with hourly-rate outliers, instruments with no sessions,
    unreported / untracked / pending sessions, incidents, and invoices compared with the month's session prices.
    Service orders and fees: fee items (late-cancel / no-show / training fees...) of the month, orders not priced or
    not invoiced, fees at differing prices, and per group the no-shows and late cancellations against what was
    charged for them (in the session or as a fee order).
    Anything PPMS refuses is listed under 'could not check'. Saves the report (Markdown) and CSVs (sessions with
    flags, findings, per group) in the report folder."""
    rows_limit = max(1, min(max_rows, 1000))
    res = _ppms_call(lambda: pb.review(pp.Client(pp.config(core)), month))
    stamp = f"{core + '_' if core else ''}{month}_{_datetime.now():%Y%m%d-%H%M%S}"
    d = ps.report_dir()
    ps.write_csv(res["rows"], d / f"billing_sessions_{stamp}.csv")
    ps.write_csv(res["flags"], d / f"billing_findings_{stamp}.csv")
    ps.write_csv(res["groups"], d / f"billing_groups_{stamp}.csv")
    report = d / f"billing_review_{stamp}.md"
    report.write_text(pb.markdown_report(res, limit=1000), encoding="utf-8")
    return (f"Report: {report}\nCSVs: billing_sessions_ / billing_findings_ / billing_groups_{stamp}.csv\n\n"
            + pb.markdown_report(res, limit=rows_limit))


# ---- training planning and late starts (read-only; booking and cancelling happen on the PPMS website)
from . import ppms_plan as pl, outlook_cal as oc  # noqa: E402


def _hm_rows(rows: list[dict]) -> list[dict]:
    return [{k: (v.strftime("%a %Y-%m-%d %H:%M") if isinstance(v, _datetime) else v) for k, v in r.items()}
            for r in rows]


def _outlook_busy(s: _date, e: _date):
    try:
        return oc.appointments(s, e)
    except oc.OutlookUnavailable as ex:
        raise PolicyError(str(ex))


@tool()
def ppms_training_requests(core: str = "") -> str:
    """Open PPMS training requests of the core (empty = the default core): request id, date, trainee, request form, type.
    Refused and already planned requests are left out by PPMS. The form answers (e.g. preferred times) are not in the
    API: read them on the PPMS website (Admin > Training requests)."""
    c = pp.Client(pp.config(core))
    # 'mine' is required but its spelling is not documented beyond "boolean": try the usual forms in turn
    errors = []
    for mine in ("0", "false", "False", None):
        try:
            rows = _ppms_call(lambda: c.get("GetTrainingRequestsList", mine=mine))
        except RuntimeError as ex:
            errors.append(f"mine={mine}: {str(ex)[:120]}")
            continue
        rows = rows if isinstance(rows, list) else []
        return f"{len(rows)} open training requests (mine={mine})\n\n" + ps.markdown(rows, limit=200)
    raise RuntimeError("PPMS refused every form of the request:\n" + "\n".join(errors))


@tool()
def ppms_free_slots(start: str, end: str, instrument: str = "", min_hours: float = 1.0, day_start: str = "09:00",
                    day_end: str = "17:00", weekends: bool = False, core: str = "") -> str:
    """Open time on PPMS instruments between start and end (YYYY-MM-DD, inclusive): stretches of at least min_hours
    inside day_start-day_end (HH:MM) with no live booking, past time left out. instrument: name part or id
    (empty = all of the core)."""
    s, e = _ppms_dates(start, end)
    if (e - s).days > 31:
        raise PolicyError("At most 31 days for free slots.")
    rows = _ppms_call(lambda: pl.free_slots(pp.Client(pp.config(core)), instrument, s, e, day_start, day_end,
                                            weekends, min_hours))
    for r in rows:
        r["hours"] = round((r["end"] - r["start"]).total_seconds() / 3600, 2)
    return f"{len(rows)} free stretches\n\n" + ps.markdown(_hm_rows(rows), limit=300)


@tool()
def outlook_busy(start: str, end: str) -> str:
    """The person's Outlook (classic) calendar between start and end (YYYY-MM-DD, inclusive), read-only:
    start, end, free/busy status, all-day, subject. 'blocks' = tentative, busy or out of office."""
    s, e = _ppms_dates(start, end)
    rows = _outlook_busy(s, e)
    return f"{len(rows)} appointments\n\n" + ps.markdown(_hm_rows(rows), limit=300)


@tool()
def training_slots(instrument: str, start: str, end: str, hours: float = 2.0, trainee_windows: str = "",
                   day_start: str = "09:00", day_end: str = "17:00", max_slots: int = 5, core: str = "") -> str:
    """Propose training slots: where the PPMS instrument is free, the person's Outlook calendar is free (busy,
    tentative and out-of-office block) and the trainee is available. trainee_windows (from the training request):
    ';'-separated, e.g. "2026-11-05 10:00-15:00; Tue 13:00-17:00; weekdays 09:00-12:00"; empty = any time.
    Earliest first, one slot per instrument per day. Nothing is booked: the person books the chosen slot on the
    PPMS website and adds it to Outlook."""
    s, e = _ppms_dates(start, end)
    if (e - s).days > 31:
        raise PolicyError("At most 31 days for training slots.")
    free = _ppms_call(lambda: pl.free_slots(pp.Client(pp.config(core)), instrument, s, e, day_start, day_end,
                                            False, hours))
    appts = _outlook_busy(s, e)
    person = [(a["start"], a["end"]) for a in appts if a["blocks"]]
    trainee = pl.parse_windows(trainee_windows, s, e) if trainee_windows.strip() else None
    slots = pl.match_slots(free, person, trainee, hours, max(1, min(max_slots, 20)))
    return (f"{len(slots)} proposed {hours} h slots ({len(free)} free instrument stretches, "
            f"{len(person)} blocking Outlook appointments, trainee windows: {trainee_windows or 'any'})\n\n"
            + ps.markdown(_hm_rows(slots), limit=50))


@tool()
def ppms_late_starts(grace_min: int = 15, instrument: str = "", core: str = "") -> str:
    """Check today's PPMS bookings (dry run): 'late' = started more than grace_min minutes ago, not ended, and
    never unlocked (no real-time start, no time used) - the sessions a no-start rule would cancel. Also lists
    sessions still within the grace time and those started. Nothing is cancelled; the person cancels on the
    PPMS website. Every check is appended to late_starts_log.csv in the report folder."""
    if not 1 <= grace_min <= 240:
        raise ValueError("grace_min is 1-240 minutes.")
    res = _ppms_call(lambda: pl.late_starts(pp.Client(pp.config(core)), instrument, grace_min))
    log = ps.report_dir() / "late_starts_log.csv"
    new = not log.exists()
    with log.open("a", encoding="utf-8", newline="") as f:
        if new:
            f.write("checked_at,core,grace_min,session_id,instrument,user,start,minutes_late\n")
        for r in res["late"]:
            f.write(f"{res['checked_at']:%Y-%m-%d %H:%M},{core or 'default'},{grace_min},{r['session_id']},"
                    f"\"{r['instrument']}\",\"{r['user']}\",{r['start']:%Y-%m-%d %H:%M},{r['minutes_late']}\n")
    parts = [f"Checked {res['checked_at']:%Y-%m-%d %H:%M}, grace {grace_min} min. Log: {log}"]
    for k, title in (("late", "WOULD CANCEL (not started after the grace time)"), ("waiting", "within grace time"),
                     ("started", "started"), ("ended", "ended today")):
        parts.append(f"\n## {title}: {len(res[k])}\n" + (ps.markdown(_hm_rows(res[k]), limit=100) if res[k] else ""))
    return "\n".join(parts)


# ============================================================ Zotero (the person's library; nothing can be deleted)
from . import zotero as zt  # noqa: E402


def _zt_call(fn):
    try:
        return fn()
    except zt.ZoteroRefused as ex:
        raise PolicyError(str(ex))


def _zt_web() -> "zt.Web":
    w = _zt_call(zt.Web)
    if not _zt_call(w.can_write):
        raise PolicyError("The Zotero key in the secrets file has no write access to the personal library; the person "
                          "makes a new key with library, notes and write access.")
    return w


def _zt_collection(web: "zt.Web", collection: str, cfg: dict) -> str:
    """The key of the named collection; '' (empty name) means the inbox collection, made on first use."""
    colls = web.collections()
    if collection:
        c = zt.resolve_collection(collection, colls)
        if not c:
            raise ValueError(f"No collection {collection!r}. See zotero_collections, or make it with zotero_create_collection.")
        return c["key"]
    name = cfg.get("inbox_collection") or ""
    if not name:
        return ""
    c = zt.resolve_collection(name, colls)
    return c["key"] if c else web.create([{"name": name, "parentCollection": False}], "collections")[0]


def _zt_tags(tags: list[str] | None, cfg: dict) -> list[dict]:
    names = [t.strip() for t in (tags or []) if t and t.strip()] + ([cfg["added_tag"]] if cfg.get("added_tag") else [])
    return [{"tag": t} for t in dict.fromkeys(names)]


@tool()
def zotero_status() -> str:
    """Zotero connection: whether the local API (reading) is on, whether the web API key (writing) is in place and
    what it may do, the inbox collection and tag used for what the agent adds, and the folders files may come from."""
    cfg = zt.config()
    info = {"local_api": zt.local_status(cfg), "key_in_place": zt.has_key(), "key_file": str(zt.key_path()),
            "data_dir": cfg.get("data_dir"), "inbox_collection": cfg.get("inbox_collection"),
            "added_tag": cfg.get("added_tag"), "attach_roots": cfg.get("attach_roots")}
    if info["key_in_place"]:
        try:
            u = zt.Web(cfg).user()
            info["web_user"] = u.get("username")
            info["web_access"] = (u.get("access") or {}).get("user")
        except Exception as ex:  # noqa: BLE001
            info["web_error"] = str(ex)
    return json.dumps(info, indent=1, default=str)


@tool()
def zotero_search(query: str = "", everything: bool = False, collection: str = "", tag: str = "", item_type: str = "",
                  sort: Literal["relevance", "dateAdded", "dateModified", "title", "creator", "date"] = "dateAdded",
                  limit: int = 25, start: int = 0) -> str:
    """Search the person's Zotero library (top-level items). query matches title, creators and year; everything=True
    also searches all fields and indexed full text. Filters: collection (name, 'Parent/Child' or key), tag
    (e.g. "mcp-added"; "a || b" = either), item_type (journalArticle, book, ...; "-attachment" = not). An empty query
    lists the newest items. Each hit: key, type, title, creators, year, journal/DOI/ISBN, tags, collections."""
    cfg = zt.config()
    path = "/items/top"
    if collection:
        c = zt.resolve_collection(collection, _zt_call(lambda: zt.local_get("/collections", {"limit": 100}, cfg)) or [])
        if not c:
            raise ValueError(f"No collection {collection!r}; see zotero_collections.")
        path = f"/collections/{c['key']}/items/top"
    lim = max(1, min(limit, zt._lim(cfg, "search_max", 100)))
    params = {"q": query, "qmode": "everything" if everything else "titleCreatorYear", "tag": tag,
              "itemType": item_type, "limit": lim, "start": max(0, start),
              "sort": "" if sort == "relevance" else sort, "direction": "asc" if sort in ("title", "creator") else "desc"}
    items = _zt_call(lambda: zt.local_get(path, params, cfg)) or []
    return json.dumps({"count": len(items), "start": start, "items": [zt.brief(i) for i in items]}, indent=1)


@tool()
def zotero_item(key: str) -> str:
    """One Zotero item in full: all fields, tags, collections, notes (as text) and attachments (local file path,
    whether Zotero has indexed its full text)."""
    cfg = zt.config()
    it = _zt_call(lambda: zt.local_get(f"/items/{zt.check_key(key)}", cfg=cfg))
    kids = _zt_call(lambda: zt.local_get(f"/items/{key}/children", cfg=cfg)) or []
    d = {k: v for k, v in (it.get("data") or {}).items() if v not in ("", [], {}, None)}
    if d.get("itemType") == "note":
        d["note"] = zt.note_text(d.get("note", ""))
    if d.get("itemType") == "attachment":
        d["attachment"] = zt.attachment_info(it, cfg)
    d["notes"] = [{"key": n["key"], "text": zt.note_text(n["data"].get("note", ""))[:4000]}
                  for n in kids if n["data"].get("itemType") == "note"]
    d["attachments"] = [zt.attachment_info(a, cfg) for a in kids if a["data"].get("itemType") == "attachment"]
    return json.dumps(d, indent=1, ensure_ascii=False)


@tool()
def zotero_collections() -> str:
    """All collections of the person's library as a tree (key, name indented by depth, number of items)."""
    cfg = zt.config()
    colls, start = [], 0
    while True:
        page = _zt_call(lambda: zt.local_get("/collections", {"limit": 100, "start": start}, cfg)) or []
        colls += page
        start += 100
        if len(page) < 100:
            break
    return json.dumps(zt.collection_tree(colls), indent=1, ensure_ascii=False)


@tool()
def zotero_fulltext(key: str, start: int = 0, max_chars: int = 20000) -> str:
    """The text of an item's PDF/EPUB as Zotero indexed it (key of the item or of the attachment). Long texts come
    in pages: call again with start = the 'next' value. If nothing is indexed, the person can open the item in Zotero
    (zotero_open) or the agent reads the attachment file from zotero_item."""
    cfg = zt.config()
    it = _zt_call(lambda: zt.local_get(f"/items/{zt.check_key(key)}", cfg=cfg))
    atts = [it] if it["data"].get("itemType") == "attachment" else [
        a for a in (_zt_call(lambda: zt.local_get(f"/items/{key}/children", cfg=cfg)) or [])
        if a["data"].get("itemType") == "attachment"]
    atts.sort(key=lambda a: (a["data"].get("contentType") != "application/pdf", a["data"].get("contentType") != "application/epub+zip"))
    for a in atts:
        text = zt.fulltext(a["key"], cfg)
        if text:
            n = max(1, min(max_chars, zt._lim(cfg, "fulltext_max_chars", 40000)))
            s = max(0, start)
            part = text[s:s + n]
            nxt = s + n if s + n < len(text) else None
            return (f"[attachment {a['key']} {a['data'].get('title')!r}, characters {s}-{s + len(part)} of {len(text)}"
                    + (f", next start={nxt}" if nxt else ", end") + "]\n" + part)
    return (f"No indexed full text for {key} ({len(atts)} attachment(s)). "
            + ("Files: " + "; ".join(str(zt.attachment_info(a, cfg).get("file", a['key'])) for a in atts) if atts else ""))


@tool()
def zotero_cite(keys: list[str], format: Literal["bibliography", "citation", "bibtex", "biblatex", "ris", "csljson"] = "bibliography",
                style: str = "american-physics-society") -> str:
    """Formatted references for Zotero items: a bibliography or in-text citations in a CSL style (e.g.
    american-physics-society, apa, nature, ieee, chicago-author-date), or an export as BibTeX, BibLaTeX, RIS or
    CSL-JSON."""
    cfg = zt.config()
    want = [zt.check_key(k) for k in keys[:100]]
    ks = ",".join(want)
    if format == "bibliography":
        text, _ = _zt_call(lambda: zt.local_get("/items", {"itemKey": ks, "format": "bib", "style": style}, cfg, raw=True))
        entries = re.split(r'<div class="csl-entry"', text)[1:]
        return "\n".join(re.sub(r"\s+", " ", zt.note_text("<div" + e)).strip() for e in entries) or zt.note_text(text)
    if format == "citation":
        # the local API also returns child attachments of the requested items: keep only the requested ones, in order
        items = _zt_call(lambda: zt.local_get("/items", {"itemKey": ks, "format": "json", "include": "citation",
                                                         "style": style}, cfg)) or []
        by_key = {i["key"]: i for i in items}
        return "\n".join(f"{k}: {zt.note_text(by_key[k].get('citation', ''))}" for k in want if k in by_key)
    text, _ = _zt_call(lambda: zt.local_get("/items", {"itemKey": ks, "format": format}, cfg, raw=True))
    return text


@tool()
def zotero_open(key: str, pdf: bool = False) -> str:
    """Show an item to the person in the Zotero window (selects it), or with pdf=True open its PDF in Zotero's reader."""
    uri = f"zotero://{'open-pdf' if pdf else 'select'}/library/items/{zt.check_key(key)}"
    return _act("zotero_open", {"key": key, "pdf": pdf}, f"Show Zotero item {key}" + (" (PDF)" if pdf else ""),
                safety.Rating("L1", "changes what the Zotero window shows"), lambda: (zt.startfile(uri), f"Opened {uri}")[1])


@tool()
def zotero_add(identifier: str, collection: str = "", tags: list[str] | None = None, note: str = "",
               allow_duplicate: bool = False) -> str:
    """Add a paper or book to the person's Zotero library by DOI, arXiv id or ISBN (metadata from doi.org / Open
    Library). It goes into `collection` (name, path or key) or else the inbox collection, tagged with the agent tag
    and `tags`; `note` (text or simple Markdown) becomes a child note. If the library already has the DOI/ISBN, the
    existing item is returned instead (allow_duplicate=True adds it anyway). Reaches the Zotero window at the next sync."""
    cfg = zt.config()
    kind, ident = zt.parse_identifier(identifier)
    if not allow_duplicate:
        hits = _zt_call(lambda: zt.local_get("/items/top", {"q": ident, "qmode": "everything", "limit": 10}, cfg)) or []
        field = "DOI" if kind == "doi" else "ISBN"
        same = [h for h in hits if ident.lower().replace("-", "") in (h["data"].get(field) or "").lower().replace("-", "")]
        if same:
            return "Already in the library (nothing added):\n" + json.dumps([zt.brief(h) for h in same], indent=1)
    if kind == "doi":
        itype, fields = zt.csl_to_fields(zt.csl_lookup(ident))
    else:
        itype, fields = zt.openlibrary_to_fields(zt.isbn_lookup(ident), ident)

    def run():
        web = _zt_web()
        item, unknown = zt.fill_template(web.template(itype), fields)
        item["collections"] = [k for k in [_zt_collection(web, collection, cfg)] if k]
        item["tags"] = _zt_tags(tags, cfg)
        key = web.create([item])[0]
        out = f"Added {itype} {key}: {fields.get('title')!r}"
        if note.strip():
            nk = web.create([{"itemType": "note", "parentItem": key, "note": zt.text_to_note_html(note),
                              "tags": _zt_tags([], cfg), "collections": [], "relations": {}}])[0]
            out += f", note {nk}"
        return out + (f". Fields this type has no place for: {unknown}" if unknown else "")
    return _act("zotero_add", {"identifier": identifier, "collection": collection, "tags": tags, "note": note,
                               "allow_duplicate": allow_duplicate},
                f"Add {fields.get('title')!r} ({ident}) to Zotero", safety.Rating("L2", "adds a new item; nothing is changed"), run)


@tool()
def zotero_add_item(item_type: str, fields: dict, collection: str = "", tags: list[str] | None = None) -> str:
    """Add an item that has no DOI/ISBN (manual, report, thesis, webpage, document, ...). fields uses Zotero field
    names, e.g. {"title": ..., "creators": [{"creatorType": "author", "firstName": ..., "lastName": ...}],
    "date": "2025", "url": ..., "institution": ...}. Collection and tags as in zotero_add."""
    cfg = zt.config()
    if not re.fullmatch(r"[a-zA-Z]{2,40}", item_type or "") or item_type in ("note", "attachment"):
        raise ValueError("item_type is a Zotero item type such as book, report, thesis, webpage, document "
                         "(notes: zotero_add_note; files: zotero_attach_file).")

    def run():
        web = _zt_web()
        item, unknown = zt.fill_template(web.template(item_type), fields)
        if unknown:
            raise ValueError(f"A {item_type} has no field(s) {unknown}; nothing was added.")
        item["collections"] = [k for k in [_zt_collection(web, collection, cfg)] if k]
        item["tags"] = _zt_tags(tags, cfg)
        return f"Added {item_type} {web.create([item])[0]}: {fields.get('title')!r}"
    return _act("zotero_add_item", {"item_type": item_type, "fields": fields, "collection": collection, "tags": tags},
                f"Add {item_type} {fields.get('title')!r} to Zotero", safety.Rating("L2", "adds a new item; nothing is changed"), run)


@tool()
def zotero_add_note(parent_key: str, text: str, tags: list[str] | None = None) -> str:
    """Add a note under an item (reading notes, summaries, links to data). text is plain text or simple Markdown
    (paragraphs, '- ' lists, '# ' headings, **bold**). The person sees it under the item in Zotero."""
    cfg = zt.config()
    zt.check_key(parent_key)
    if not text.strip():
        raise ValueError("The note is empty.")

    def run():
        web = _zt_web()
        k = web.create([{"itemType": "note", "parentItem": parent_key, "note": zt.text_to_note_html(text),
                         "tags": _zt_tags(tags, cfg), "collections": [], "relations": {}}])[0]
        return f"Added note {k} under {parent_key}."
    return _act("zotero_add_note", {"parent_key": parent_key, "text": text, "tags": tags},
                f"Add a note ({len(text)} characters) under Zotero item {parent_key}",
                safety.Rating("L2", "adds a note; nothing is changed"), run)


@tool()
def zotero_add_tags(keys: list[str], tags: list[str]) -> str:
    """Add tags to existing items (existing tags stay; removing tags is done by the person)."""
    ks = [zt.check_key(k) for k in keys][:50]
    new = [t.strip() for t in tags if t and t.strip()]
    if not new:
        raise ValueError("No tags given.")

    def change(d):
        have = {x["tag"] for x in d.get("tags", [])}
        add = [{"tag": t} for t in new if t not in have]
        return {"tags": d.get("tags", []) + add} if add else {}

    def run():
        web = _zt_web()
        for k in ks:
            web.patch(k, change)
        return f"Tagged {len(ks)} item(s) with {new}."
    return _act("zotero_add_tags", {"keys": ks, "tags": new}, f"Add tags {new} to {len(ks)} Zotero item(s)",
                safety.Rating("L2", "adds tags; nothing is removed"), run)


@tool()
def zotero_create_collection(name: str, parent: str = "") -> str:
    """Create a collection (folder), optionally inside `parent` (name, path or key)."""
    cfg = zt.config()
    if not name.strip() or "/" in name:
        raise ValueError("Give one collection name without '/'; put it inside another with parent=.")

    def run():
        web = _zt_web()
        colls = web.collections()
        pk = ""
        if parent:
            p = zt.resolve_collection(parent, colls)
            if not p:
                raise ValueError(f"No collection {parent!r}.")
            pk = p["key"]
        same = [c for c in colls if c["data"]["name"].lower() == name.strip().lower()
                and (c["data"].get("parentCollection") or "") == pk]
        if same:
            return f"Collection {name!r} already exists ({same[0]['key']})."
        return f"Created collection {name!r} ({web.create([{'name': name.strip(), 'parentCollection': pk or False}], 'collections')[0]})."
    return _act("zotero_create_collection", {"name": name, "parent": parent},
                f"Create Zotero collection {name!r}" + (f" in {parent!r}" if parent else ""),
                safety.Rating("L2", "adds an empty collection"), run)


@tool()
def zotero_file_items(keys: list[str], collection: str, remove_from: str = "") -> str:
    """File items into a collection (name, path or key); with remove_from (e.g. the inbox collection) they are taken
    out of that one, i.e. moved. Items are never deleted. L3: the person approves."""
    cfg = zt.config()
    ks = [zt.check_key(k) for k in keys][:50]

    def run():
        web = _zt_web()
        colls = web.collections()
        to = zt.resolve_collection(collection, colls)
        if not to:
            raise ValueError(f"No collection {collection!r}.")
        frm = zt.resolve_collection(remove_from, colls) if remove_from else None
        if remove_from and not frm:
            raise ValueError(f"No collection {remove_from!r}.")

        def change(d):
            cur = list(d.get("collections") or [])
            new = [c for c in cur if not frm or c != frm["key"]] + ([to["key"]] if to["key"] not in cur else [])
            return {"collections": new} if new != cur else {}
        for k in ks:
            web.patch(k, change)
        return f"Filed {len(ks)} item(s) in {to['data']['name']!r}" + (f", out of {frm['data']['name']!r}" if frm else "") + "."
    return _act("zotero_file_items", {"keys": ks, "collection": collection, "remove_from": remove_from},
                f"File {len(ks)} Zotero item(s) in {collection!r}" + (f" (out of {remove_from!r})" if remove_from else ""),
                safety.Rating("L3", "changes where existing items are filed"), run)


@tool()
def zotero_update_item(key: str, fields: dict) -> str:
    """Change fields of an existing item (e.g. fix a title, date, creators, abstract, extra). Tags: zotero_add_tags;
    collections: zotero_file_items; trash/delete: never (the person does it). L3: the person approves."""
    cfg = zt.config()
    zt.check_key(key)
    bad = [f for f in fields if f in set(cfg.get("protected_fields") or [])]
    if bad:
        raise PolicyError(f"Field(s) {bad} can't be changed through the MCP.")
    if not fields:
        raise ValueError("No fields given.")

    def run():
        web = _zt_web()
        before = {}

        def change(d):
            unknown = [f for f in fields if f not in d]
            if unknown:
                raise ValueError(f"A {d.get('itemType')} has no field(s) {unknown}; nothing was changed.")
            before.update({f: d.get(f) for f in fields})
            return dict(fields)
        web.patch(key, change)
        return f"Updated {key}. Before: " + json.dumps(before, ensure_ascii=False)[:2000]
    return _act("zotero_update_item", {"key": key, "fields": fields},
                f"Change {', '.join(fields)} of Zotero item {key}: " + json.dumps(fields, ensure_ascii=False)[:300],
                safety.Rating("L3", "changes an existing item"), run)


@tool()
def zotero_attach_file(local_path: str, parent_key: str = "", title: str = "", collection: str = "") -> str:
    """Store a local file (PDF, EPUB, ... from the allowed folders in config/zotero.yaml) in Zotero: under the item
    parent_key, or as a new stand-alone item (in `collection` or the inbox). It is uploaded to Zotero storage and
    reaches the Zotero window at the next sync. L3: the person approves."""
    cfg = zt.config()
    p = _zt_call(lambda: zt.check_attach_path(local_path, cfg))
    if parent_key:
        zt.check_key(parent_key)

    def run():
        web = _zt_web()
        att, _ = zt.fill_template(web.template("attachment", "imported_file"),
                                  {"title": title or p.name, "filename": p.name, "contentType": zt.content_type(p)})
        att["tags"] = _zt_tags([], cfg)
        if parent_key:
            att["parentItem"] = parent_key
        else:
            att["collections"] = [k for k in [_zt_collection(web, collection, cfg)] if k]
        k = web.create([att])[0]
        return f"Attachment {k} ({p.name}): " + zt.upload_file(web, k, p)
    return _act("zotero_attach_file", {"local_path": local_path, "parent_key": parent_key, "title": title,
                                       "collection": collection},
                f"Upload {p.name} ({p.stat().st_size / 1e6:.1f} MB) to Zotero" + (f" under {parent_key}" if parent_key else ""),
                safety.Rating("L3", "uploads a file to Zotero storage (uses the quota)"), run)


# ============================================================ Workflow Recorder (training videos the agent records)
# The recorder is its own window (recorder/workflow_recorder.py); these tools drive it through recorder_link.
# Areas: one allowed window, a part of it, or one of its controls (L2), checked like screenshot. A whole screen or a
# free rectangle can show blocked windows, so the person approves it (L3).

def _dwm_rect(hwnd: int) -> tuple[int, int, int, int]:
    """The visible window frame in screen pixels (without the invisible resize borders): x, y, w, h."""
    import ctypes
    from ctypes import wintypes
    r = wintypes.RECT()
    if ctypes.windll.dwmapi.DwmGetWindowAttribute(wintypes.HWND(hwnd), 9, ctypes.byref(r), ctypes.sizeof(r)) != 0:
        import win32gui
        r.left, r.top, r.right, r.bottom = win32gui.GetWindowRect(hwnd)
    return r.left, r.top, r.right - r.left, r.bottom - r.top


def _monitors() -> list[tuple[int, int, int, int]]:
    """Monitors as x, y, w, h; the primary one first."""
    import win32api
    mons = []
    for h, _dc, (l, t, r, b) in win32api.EnumDisplayMonitors():
        primary = bool(win32api.GetMonitorInfo(h).get("Flags", 0) & 1)
        mons.append((not primary, (l, t, r - l, b - t)))
    return [m for _p, m in sorted(mons, key=lambda p: p[0])]


_RECT_RE = re.compile(r"^\s*(-?\d+)\s*,\s*(-?\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*$")


def _recorder_area(area: str, margin: int = 0) -> tuple[tuple[int, int, int, int], str, safety.Rating, int | None]:
    """Resolve an area spec to (screen rect, label, rating, hwnd to bring to the front or None)."""
    s = (area or "").strip()
    low = s.lower()
    hwnd = None
    if low.startswith("element:"):
        win, _, eid = s[8:].rpartition(":")
        if not win or not eid:
            raise ValueError('element area is "element:<window>:<element_id>" (ids from get_ui_tree).')
        w = _window(win)
        r = desktop.element_at(w.hwnd, eid.strip()).rectangle
        rect, hwnd = (r.left, r.top, r.width(), r.height()), w.hwnd
        label = f"control {eid.strip()} in {policy.app_for(w.process).name if policy.app_for(w.process) else w.process}"
        rating = safety.Rating("L2", "records one control of an allowed window")
    elif low.startswith("screen"):
        mons = _monitors()
        n = s.split(":", 1)[1].strip() if ":" in s else "0"
        if n.lower() == "all":
            import win32api
            vx, vy = win32api.GetSystemMetrics(76), win32api.GetSystemMetrics(77)
            rect, label = (vx, vy, win32api.GetSystemMetrics(78), win32api.GetSystemMetrics(79)), "all screens"
        else:
            if not n.isdigit() or int(n) >= len(mons):
                raise ValueError(f"screen:<n> with n from 0 (primary) to {len(mons) - 1}, or screen:all.")
            rect, label = mons[int(n)], f"screen {n}" + (" (primary)" if n == "0" else "")
        rating = safety.Rating("L3", "a whole screen can show blocked or private windows")
    elif low.startswith("rect:"):
        m = _RECT_RE.match(s[5:])
        if not m:
            raise ValueError('rect area is "rect:x,y,w,h" in screen pixels.')
        rect, label = tuple(int(v) for v in m.groups()), "screen rectangle"
        rating = safety.Rating("L3", "a free screen rectangle can show blocked or private windows")
    else:
        body = s[7:] if low.startswith("window:") else s
        if not body:
            raise ValueError('area is "window:<hwnd or title>", "window:<hwnd>:x,y,w,h", "element:<hwnd>:<id>", '
                             '"screen[:n]" or "rect:x,y,w,h".')
        head, _, tail = body.rpartition(":")
        sub = _RECT_RE.match(tail) if head else None
        w = _window(head if sub else body)
        if w.minimized:
            raise ValueError("The window is minimized; restore it first (arrange_window how='restore').")
        app = policy.app_for(w.process)
        name = app.name if app else w.process
        hwnd = w.hwnd
        if sub:
            import win32gui
            wl, wt, *_ = win32gui.GetWindowRect(w.hwnd)        # the origin get_ui_tree and screenshot use
            x, y, cw, ch = (int(v) for v in sub.groups())
            rect, label = (wl + x, wt + y, cw, ch), f"part of the {name} window"
        else:
            rect, label = _dwm_rect(w.hwnd), f"the {name} window"
        rating = safety.Rating("L2", "records an allowed window")
    x, y, w_, h_ = rect
    m = max(0, int(margin))
    return (x - m, y - m, w_ + 2 * m, h_ + 2 * m), label, rating, hwnd


def _rec_status_text(st: dict) -> str:
    a = st.get("area") or {}
    out = [f"Recorder: {st.get('state')}  ·  area: {a.get('label')} {a.get('w')}x{a.get('h')} at "
           f"({a.get('x')}, {a.get('y')})  ·  name: {st.get('name')}"]
    if st.get("state") in ("rec", "paused", "starting"):
        out.append(f"Recording: {st.get('duration')} s, {st.get('events')} events, started by {st.get('started_by')}.")
    if st.get("last_saved"):
        ls = st["last_saved"]
        out.append(f"Last saved: {ls.get('video')} ({ls.get('duration')} s, {ls.get('events')} events); "
                   f"folder {ls.get('folder')}")
    return "\n".join(out)


def _rec_set_area(area: str, margin: int, front: bool) -> str:
    rect, label, rating, hwnd = _recorder_area(area, margin)
    if front and hwnd:
        try:
            desktop.arrange(hwnd, "front")
        except Exception:  # noqa: BLE001
            pass
    src = "mcp-approved" if rating.level == "L3" else "mcp"
    st = recorder_link.call("set_area", x=rect[0], y=rect[1], w=rect[2], h=rect[3], label=label, source=src)
    return _rec_status_text(st)


@tool()
def recorder_status() -> str:
    """Workflow Recorder state: running or not, the area, recording time and events, the last saved files.
    Workflow: recorder_open -> recorder_area (check the preview) -> recorder_start -> work, recorder_mark at each
    step, recorder_view to watch live or play back -> recorder_stop (returns the saved video, captions, timeline)."""
    try:
        st = recorder_link.call("status", timeout=5)
    except recorder_link.NotRunning:
        return "The Workflow Recorder is not running. recorder_open starts it."
    return _rec_status_text(st) + "\n" + json.dumps(st, ensure_ascii=False, default=str)


@tool()
def recorder_open(show_viewer: bool = False) -> str:
    """Start the Workflow Recorder window (if it is not running) so it can record training videos. show_viewer opens
    its live-view / playback window for the person too. Starts nothing else and records nothing yet."""
    if mode.decide("L2") != "run":
        raise PolicyError(mode.explain("L2"))
    started = False
    if not recorder_link.running():
        recorder_link.launch()
        started = True
    if show_viewer:
        recorder_link.call("viewer", show=True)
    st = recorder_link.call("status")
    return ("Started the Workflow Recorder. " if started else "The Workflow Recorder is already running. ") + \
        _rec_status_text(st) + "\nNext: recorder_area(...) to choose what to record."


@tool()
def recorder_area(area: str, margin: int = 0, front: bool = True) -> list | str:
    """Choose what the Workflow Recorder records and get a preview picture of exactly that area. area is one of:
      "window:<hwnd or title regex>"   a whole allowed window (as list_windows shows it)           L2
      "window:<hwnd>:x,y,w,h"          part of it, in window pixels as get_ui_tree / screenshot use  L2
      "element:<hwnd>:<element_id>"    one control and what is inside it (e.g. a pane or a dialog)  L2
      "screen" / "screen:<n>" / "screen:all"   a whole monitor (0 = primary)                       L3
      "rect:x,y,w,h"                   a free screen rectangle                                      L3
    margin adds pixels on every side. front=True brings the window to the front, so nothing covers it (the video
    shows whatever is on top of the area). Call it again to adjust; the area stays until changed."""
    kwargs = {"area": area, "margin": margin, "front": front}
    rect, label, rating, _h = _recorder_area(area, margin)
    desc = f"Set the recording area to {label} ({rect[2]}x{rect[3]} at {rect[0]},{rect[1]})"
    res = _act("recorder_area", kwargs, desc, rating, lambda: _rec_set_area(area, margin, front))
    if _approved.get() is not None or str(res).startswith(("WAITING", "REJECTED")):
        return res
    try:
        jpg, w, h = recorder_link.ppm_to_jpeg(recorder_link.call("frame", t=-1, max_width=1200), 1200)
        return [str(res) + f"\nPreview of the area ({w}x{h} shown):", Image(data=jpg, format="jpeg")]
    except Exception as ex:  # noqa: BLE001
        return str(res) + f"\n(no preview: {ex})"


def _rec_start(name: str, area: str, margin: int, opts: dict) -> str:
    if area:
        _rec_set_area(area, margin, True)
    st = recorder_link.call("start", name=name, by=caller.current().label or "agent", **opts)
    return _rec_status_text(st) + ("\nRecording. recorder_mark(label) at each step; recorder_stop when done."
                                   if st.get("state") == "rec" else "")


@tool()
def recorder_start(name: str = "workflow", area: str = "", margin: int = 0, show_clicks: bool = True,
                   captions: bool = True, log_input: bool = True, log_agent: bool = True, dim: bool = False,
                   countdown: bool = False, log_text: bool = False) -> str:
    """Start recording a training video of the chosen area (or pass area=... as in recorder_area). Besides the
    picture it logs the person's clicks, double-clicks, drags, scrolls and shortcuts, your MCP actions and step
    marks; it saves captions (.srt), a timeline and YouTube chapters with the video. Typed text is only counted
    ("typed N characters") unless log_text=True, which keeps the typed characters (never in password fields or
    blocked windows) and needs the person's approval (L3). show_clicks / captions draw click rings and a caption
    bar into the video; dim darkens the screen outside the area for the person."""
    kwargs = {"name": name, "area": area, "margin": margin, "show_clicks": show_clicks, "captions": captions,
              "log_input": log_input, "log_agent": log_agent, "dim": dim, "countdown": countdown,
              "log_text": log_text}
    opts = {"clicks": show_clicks, "captions": captions, "input": log_input, "mcp": log_agent, "dim": dim,
            "countdown": countdown, "text": bool(log_text and log_input)}
    if area:
        rect, label, rating, _h = _recorder_area(area, margin)
    else:
        st = recorder_link.call("status")
        a = st["area"]
        rect, label = (a["x"], a["y"], a["w"], a["h"]), a["label"]
        if a.get("source") == "screen-default":
            rating = safety.Rating("L3", "no area was chosen: the whole main screen, which can show blocked windows")
        else:
            rating = safety.Rating("L2", f"records the area chosen before ({a.get('source')})")
    if opts["text"]:
        rating = safety.Rating("L3", "logs the typed text (not only its length)" +
                               (f"; {rating.basis}" if rating.level == "L3" else ""))
    desc = f"Start recording '{name}': {label} ({rect[2]}x{rect[3]} at {rect[0]},{rect[1]})"
    return _act("recorder_start", kwargs, desc, rating, lambda: _rec_start(name, area, margin, opts))


@tool()
def recorder_mark(label: str = "") -> str:
    """Mark a step in the running recording (a chapter in the video, a line in the timeline and captions)."""
    return _act("recorder_mark", {"label": label}, f"Mark step '{label or 'next step'}'",
                safety.Rating("L1", "adds a step mark to the recording"),
                lambda: _rec_status_text(recorder_link.call("mark", label=label)))


@tool()
def recorder_pause(resume: bool = False) -> str:
    """Pause the recording (nothing is recorded meanwhile), or resume=True to continue it."""
    return _act("recorder_pause", {"resume": resume}, "Resume the recording" if resume else "Pause the recording",
                safety.Rating("L1", "pauses or resumes the recording"),
                lambda: _rec_status_text(recorder_link.call("resume" if resume else "pause")))


@tool()
def recorder_stop() -> str:
    """Stop and save the recording. Returns the files: video (.mp4), captions (.srt), timeline (.md), events
    (.jsonl) and chapters, in a new folder (nothing is overwritten)."""
    def run():
        st = recorder_link.call("stop", timeout=180)
        ls = st.get("last_saved") or {}
        return "Saved.\n" + "\n".join(f"{k}: {v}" for k, v in ls.items())
    return _act("recorder_stop", {}, "Stop and save the recording", safety.Rating("L2", "saves the recording"), run)


@tool()
def recorder_view(t: float = -1, max_width: int = 1200, sheet: int = 0) -> list | str:
    """See the recording: t < 0 is the area live now (also before starting: a preview of the area); t >= 0 is the
    frame at t seconds of the current recording (also while it is still recording) or, when stopped, of the saved
    one. sheet=N returns N frames spread over the whole recording in one picture, to review it quickly. The
    captions of that moment come with it."""
    st = recorder_link.call("status")
    a = st.get("area") or {}
    dur = float(st.get("duration") or 0)
    if t < 0 and not sheet and a.get("source") == "screen-default" and st.get("state") == "idle":
        raise PolicyError("No area is chosen (it would show the whole screen). Choose one with recorder_area.")
    if sheet:
        n = max(2, min(int(sheet), 16))
        if dur <= 0:
            raise ValueError("There is no recording to review yet.")
        times = [dur * (i + 0.5) / n for i in range(n)]
        frames = [(tt, recorder_link.call("frame", t=tt, max_width=640, timeout=60)) for tt in times]
        jpg = recorder_link.contact_sheet(frames, cols=4 if n > 9 else 3)
        return [f"{n} frames over {dur:.0f} s of the recording ({st.get('state')}).", Image(data=jpg, format="jpeg")]
    ppm = recorder_link.call("frame", t=t, max_width=max_width, timeout=60)
    jpg, w, h = recorder_link.ppm_to_jpeg(ppm, max_width)
    at = dur if t < 0 else min(t, dur)
    evs = recorder_link.call("events", since=0, limit=100000).get("events", []) if dur else []
    near = [e.get("caption") or e["text"] for e in evs if at - e.get("dur", 2.5) <= e["t"] <= at + 0.05]
    head = (f"Live: {a.get('label')} ({st.get('state')})" if t < 0 else f"Frame at {at:.1f} s of {dur:.1f} s") + \
        (f"\nCaptions: " + " | ".join(near[-3:]) if near else "")
    return [head, Image(data=jpg, format="jpeg")]


@tool()
def recorder_events(since: int = 0, limit: int = 100, who: str = "") -> str:
    """The recording's timeline: clicks, shortcuts, typing counts, MCP actions and steps with their video time t.
    since = index to continue from (each event has i); who = you | agent | step to filter."""
    d = recorder_link.call("events", since=since, limit=limit, who=who)
    rows = [f"[{e['i']}] {int(e['t']) // 60:02d}:{e['t'] % 60:04.1f} {e['who']}: {e['text']}"
            + (f" ({e['app']})" if e.get("app") else "") for e in d.get("events", [])]
    return f"{d.get('count', 0)} events in total.\n" + "\n".join(rows)


# ============================================================ files (FileFinder index: names and snippets, read-only)
# The agent can FIND files (personal_mcp/files.py): names, folders, dates, sizes and short snippets from the
# FileFinder index, opened read-only. It still can't read, write or delete files; secret-looking files and paths on
# the privacy block list never appear. To work with a file, show it in Explorer and use the app windows as usual.
@tool()
def file_search(query: str, mode: Literal["both", "names", "content"] = "both", limit: int = 30) -> str:
    """Find files and folders on this PC by name/folder and by the text inside them (Word, PowerPoint, Excel, PDF,
    text, code, notebooks), from the person's FileFinder index. Query syntax: words must all appear ("yale talk");
    "exact phrase"; -word leaves out; ext:pptx,pdf; path:2023 (path must contain); folder: / file: (only folders /
    files). mode: both (name hits first, then text hits), names, content. Each result: path, kind, modified, size
    and, for text hits, found_inside (a short snippet; secret-looking values hidden). Files that may hold secrets
    are never listed. You can't open or read files; file_show_in_folder shows one in Explorer."""
    from . import files
    q = (query or "").strip()
    if not q:
        raise ValueError("Give some words to search for (see the query syntax).")
    try:
        return json.dumps(files.run_search(q, mode, limit, policy.title_blocked), indent=1, ensure_ascii=False)
    except files.NoIndex as e:
        return str(e)


@tool()
def file_index_status() -> str:
    """The FileFinder index: how many files and folders, how many with their text indexed, when it was last
    refreshed, and the indexed folders. The index is a cache the person refreshes with Build-FileIndex.bat; the
    agent can't refresh it (ask the person if recent files are missing)."""
    from . import files
    return json.dumps(files.status(), indent=1, ensure_ascii=False)


@tool()
def file_show_in_folder(path: str) -> str:
    """Open an Explorer window with this file selected (a path from file_search), to work with it through the app
    windows (list_windows, then the usual tools). Only indexed, non-private paths."""
    from . import files
    real = files.known_path(path)
    why = files.allowed(real, policy.title_blocked)
    if why:
        raise PolicyError(f"Refused: {real} {why}.")

    def run():
        import subprocess
        target = real if os.path.exists(real) else os.path.dirname(real)
        if os.path.isdir(target) and target != real:
            subprocess.Popen(["explorer", target])
            return f"{real} no longer exists; opened its folder instead. list_windows shows the Explorer window."
        subprocess.Popen(["explorer", "/select,", target])
        return f"Explorer shows {real} (list_windows for the window)."
    return _act("file_show_in_folder", {"path": real}, f"Show {real} in Explorer",
                safety.Rating("L2", "opens an Explorer window; opens no file"), run)


# ============================================================ digital twins (twin/: models of recorded workflows)
# Built only from Workflow Recorder sessions in the recorder's folders (names, never free paths), written only to
# <recordings>/_twins/<name>/vNNN (never overwritten).
def _rec_dirs() -> list:
    from pathlib import Path

    import twin
    dirs = [twin.recordings_dir()]
    try:
        f = Path(recorder_link.call("status", timeout=3).get("folder") or "")
        if f and f not in dirs:
            dirs.append(f)
    except Exception:  # noqa: BLE001 - recorder not running
        pass
    return dirs


def _recording(name: str):
    import re as _re
    if not name or _re.search(r"[\\/:]|\.\.", name):
        raise ValueError(f"{name!r}: give a recording's folder name as twin_list shows it (no paths).")
    for d in _rec_dirs():
        f = d / name
        if f.is_dir() and any(f.glob("*.events.jsonl")):
            return f
    raise ValueError(f"No recording {name!r} in the recorder's folder (twin_list shows them).")


def _twin_rate():
    def rate(app, ctype, name):
        r = safety.rate_control(policy.app_for(app), ctype, name)
        return r.level, r.basis
    return rate


@tool()
def twin_list() -> str:
    """Workflow recordings (folder names, length, steps) and the digital twins built from them."""
    import twin
    from twin import model
    recs = []
    for d in _rec_dirs():
        for f in sorted(d.glob("*/*.events.jsonl")):
            try:
                r = model.load_recording(f.parent)
                recs.append({"recording": f.parent.name, "title": r.meta.get("title", ""),
                             "duration_s": round(r.duration), "steps": [s.title for s in r.steps][:20]})
            except Exception as ex:  # noqa: BLE001
                recs.append({"recording": f.parent.name, "error": str(ex)[:120]})
    twins = [{"twin": f.parent.name, "version": f.name} for f in sorted(twin.twins_dir().glob("*/v[0-9][0-9][0-9]"))]
    latest = {}
    for t in twins:
        latest[t["twin"]] = t["version"]
    return json.dumps({"recordings": recs, "twins": [{"twin": k, "latest": v} for k, v in latest.items()]},
                      indent=1, ensure_ascii=False)


@tool()
def twin_build(name: str, recordings: list[str], include_typed: bool = False) -> str:
    """Build a digital twin of a workflow from one or more recordings of it (folder names from twin_list): its
    steps (from the step marks; else cut by program changes and pauses), the typical actions of each step and their
    variants, timings, the process graph, a procedure with a picture per step (sop.md), a replay plan for this MCP
    with the level of each action (plan.json) and a draft skill (SKILL.draft.md). More recordings of the same
    workflow make a better twin; each build is a new version. include_typed adds logged typed text as examples
    (L3, the person approves)."""
    import twin
    from twin import build, export, model
    folders = [_recording(r) for r in recordings]
    rating = safety.Rating("L3" if include_typed else "L2", "writes a new twin folder next to the recordings"
                           + ("; copies typed text into it" if include_typed else "") + "; never overwrites")

    def run():
        recs = [model.load_recording(f) for f in folders]
        t = build.build(recs, name, include_typed=include_typed)
        folder = export.save(t, twin.twins_dir(), _twin_rate())
        p = json.loads((folder / "plan.json").read_text(encoding="utf-8"))
        return json.dumps({"twin": name, "folder": str(folder), "steps": [s["title"] for s in t["steps"]],
                           "usual_duration_s": t["duration"].get("mean"), "needs_person": len(p["needs_person"]),
                           "files": sorted(x.name for x in folder.iterdir())}, indent=1, ensure_ascii=False)
    return _act("twin_build", {"name": name, "recordings": list(recordings), "include_typed": include_typed},
                f"Build the digital twin '{name}' from {len(folders)} recording(s)", rating, run)


@tool()
def twin_show(name: str, part: Literal["summary", "sop", "plan", "process", "skill"] = "summary") -> str:
    """A twin (latest version): summary (steps, timings, consistency, controls), sop (procedure, Markdown), plan
    (MCP replay plan with levels and what needs the person), process (Mermaid graph) or skill (draft SKILL.md)."""
    import twin
    from twin import export
    f = export.latest(twin.twins_dir(), name)
    if not f:
        raise ValueError(f"No twin named {name!r} (twin_list).")
    files = {"sop": "sop.md", "plan": "plan.json", "process": "process.mmd", "skill": "SKILL.draft.md"}
    if part in files:
        return (f / files[part]).read_text(encoding="utf-8")
    t = json.loads((f / "twin.json").read_text(encoding="utf-8"))
    return json.dumps({"twin": t["name"], "version": f.name, "built": t["built"],
                       "recordings": [r["name"] for r in t["recordings"]], "duration": {
                           k: v for k, v in t["duration"].items() if k != "samples"},
                       "steps": [{"title": s["title"], "occurrences": s["occurrences"],
                                  "mean_s": s["duration"].get("mean"), "actions": len(s["actions"]),
                                  "variants": s["variants"], "consistency": s["consistency"], "apps": s["apps"]}
                                 for s in t["steps"]]}, indent=1, ensure_ascii=False)


@tool()
def twin_check(name: str, recording: str) -> str:
    """Compare a recording (e.g. the agent's own run) with a twin: missing, extra or reordered steps, slow steps,
    steps done differently, controls the twin has not seen, and a conformance score (0..1)."""
    import twin
    from twin import build, export, model
    return json.dumps(build.check(export.load_twin(twin.twins_dir(), name), model.load_recording(_recording(recording))),
                      indent=1, ensure_ascii=False)


@tool()
def twin_simulate(name: str, runs: int = 1000) -> str:
    """Simulate a twin: walk its process graph many times with the observed step times, for the expected total
    time (p10 / p50 / p90) and how often each step occurs."""
    import twin
    from twin import build, export
    return json.dumps(build.simulate(export.load_twin(twin.twins_dir(), name), max(1, min(runs, 100000))), indent=1)


# ============================================================ skills kept in the repo (skills/<name>/SKILL.md)
from . import skills as sk  # noqa: E402


@tool()
def list_skills() -> str:
    """Agent skills stored with this MCP (name, description). Read one with get_skill(name) and follow it."""
    return json.dumps([{k: s[k] for k in ("name", "description")} for s in sk.list_skills()], indent=1)


@tool()
def get_skill(name: str) -> str:
    """The full instructions (SKILL.md) of one skill stored with this MCP, e.g. "zotero"."""
    return sk.get_skill(name)


def _register_skill_prompts() -> None:
    for s in sk.list_skills():
        def make(folder=s["folder"]):
            def prompt_fn() -> str:
                return sk.get_skill(folder)
            return prompt_fn
        mcp.prompt(name=s["folder"], description=s["description"][:300])(make())


_register_skill_prompts()


IMPLS = {f.__name__: f.__wrapped__ for f in (click_element, set_toggle, select_item, set_text, type_text, send_keys,
                                             click_at, cluster_connect, cluster_mkdir, cluster_upload,
                                             cluster_download, cluster_submit, cluster_cancel, cluster_remove,
                                             zotero_open, zotero_add, zotero_add_item, zotero_add_note, zotero_add_tags,
                                             zotero_create_collection, zotero_file_items, zotero_update_item,
                                             zotero_attach_file, recorder_area, recorder_start, recorder_mark,
                                             recorder_pause, recorder_stop)}


SERVER_MUTEX = "PersonalPCMCP-server"
SHARED_LAUNCHER = "Start-SharedMCP.bat"
EXIT_ALREADY_RUNNING = 3  # Start-SharedMCP.bat tells this apart from a server that ran and stopped

def _claim_single_instance() -> bool:
    """Only one MCP server runs on this desktop: two would mean two agents acting on the same apps without knowing
    of each other. The first one keeps it; a stdio server whose client (Claude Code) has already gone is ended and
    replaced. The shared HTTP server (--http) is never treated as orphaned: several clients use it and its parent
    window may be gone. The Tester's Restart MCP button frees it too."""
    if single.acquire(SERVER_MUTEX):
        return True
    procs = connections.processes()
    holders = [pid for pid, r in single.own_roles().items() if r == "server" and pid != os.getpid()]
    shared = {int(c["pid"]): c for c in connections.clients() if c.get("transport") == "http"}
    # orphaned: its client (parent) has ended
    orphans = [pid for pid in holders if pid not in shared and procs.get(pid, (0, ""))[0] not in procs]
    if orphans and len(orphans) == len(holders):
        single.end_pids(orphans)
        for _ in range(50):  # Windows releases the mutex when the process has ended
            if single.acquire(SERVER_MUTEX):
                audit("server_start", {}, "ok", replaced=orphans)
                return True
            time.sleep(0.1)
    running = [shared[p] for p in holders if p in shared]
    if running:
        msg = (f"The shared personal-pc server is already running ({running[0].get('url', '')}, pid "
               f"{running[0]['pid']}). Only one server may run at a time: connect this client to the shared server "
               "(README, 'Several clients at once') instead of starting another one.")
    else:
        who = ", ".join(f"pid {p}, used by {connections.describe_client(p)['client']}" for p in holders) or "?"
        msg = (f"personal-pc MCP is already running ({who}). Only one server may run at a time. "
               "Use it from that Claude Code window, or press Restart MCP in the Tester and reconnect here (/mcp). "
               f"To use several clients at once, start the shared server ({SHARED_LAUNCHER}) and connect them to it.")
    print(msg, file=sys.stderr, flush=True)
    audit("server_start", {}, "refused", reason=msg)
    return False


def main(argv: list[str] | None = None) -> None:
    from . import httpserve
    ap = argparse.ArgumentParser(prog="python -m personal_mcp.server",
                                 description="personal-pc MCP server: stdio for one client (default), or --http for "
                                             "one shared server on 127.0.0.1 that several clients use at once.")
    ap.add_argument("--http", action="store_true",
                    help=f"shared server on http://{httpserve.HOST}:<port>{httpserve.MCP_PATH} (localhost only, "
                         "token required)")
    ap.add_argument("--port", type=int, default=httpserve.DEFAULT_PORT, help="port for --http (default %(default)s)")
    args = ap.parse_args(argv)
    if not args.http:
        if not _claim_single_instance():
            sys.exit(EXIT_ALREADY_RUNNING)
        single.register_own_pid("server")
        connections.register_server()
        mcp.run("stdio")
        return
    if not 1024 <= args.port <= 65535:
        ap.error("--port must be between 1024 and 65535")
    token = httpserve.load_token()  # checked first: a server that can't start must not take the mutex
    if token is None:
        sys.exit(2)
    if not _claim_single_instance():
        sys.exit(EXIT_ALREADY_RUNNING)
    single.register_own_pid("server")
    caller.TRANSPORT = "http"
    url = httpserve.url(args.port)
    connections.register_server(transport="http", url=url, client=f"shared server {url}", via="localhost HTTP")
    audit("server_start", {}, "ok", transport="http", url=url)
    httpserve.serve(mcp, token, args.port)


if __name__ == "__main__":
    main()
