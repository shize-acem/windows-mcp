"""The control catalogue: which controls the MCP has met in allowed apps, so the PERSON can rate many of them at
once in the Tester (Controls tab) instead of approving each one when the agent first needs it.

- Controls are collected passively from every get_ui_tree / find_elements read, actively by scan_controls (agent,
  L0) and by the Tester's "Scan open windows" button (the person), and "wanted" is counted each time the agent asked
  for an unrated control (it then needed approval or was refused).
- scan_window reads a whole window in ONE UI Automation round trip (pywinauto's IUIAutomation with a cache request
  for the subtree), instead of one cross-process call per property per control: fast enough for big Office ribbons.
- Only command-like controls are kept (buttons, menu items, tabs, check boxes, ...), with short names; list items,
  document text, fields, long names and names with e-mail addresses or long numbers are content, not commands, and
  are never stored. No window titles, values or positions are stored.
- suggest() proposes a level for controls nobody has rated: L1 for view-only commands, L2 for everyday undoable
  edits, or the level the person already gave the same control in another app. It is only a suggestion: levels
  are set by the person in the Tester (safety.set_control_level); the agent can't set or accept them.

File: <data folder>/catalog/controls.json (written by the server and the Tester, read-merge-write under a lock).
"""
from __future__ import annotations

import atexit
import json
import os
import re
import threading
import time
from contextlib import contextmanager

from . import safety
from .paths import sub

# TabItem is left out: tabs are L1 by type anyway, and their names are often documents or web pages (content)
COMMAND_TYPES = {"Button", "SplitButton", "MenuItem", "CheckBox", "RadioButton", "ComboBox", "Hyperlink", "Spinner",
                 "Slider", "HeaderItem"}
MAX_NAME = 40
# e-mail addresses, long numbers, URLs, paths and file names ("report.docx", "plan.py. Unmodified.")
CONTENT_LIKE = re.compile(r"@|\d{4,}|https?://|[\\/].*[\\/]|\w\.[A-Za-z][A-Za-z0-9]{0,4}\b(?!\.\.)")
FLUSH_S = 5.0

_lock = threading.Lock()
_pending: dict[str, dict] = {}       # changes not written yet
_last_flush = 0.0


def catalog_file():
    return sub("catalog") / "controls.json"


def keep(ctype: str, name: str) -> bool:
    """Is this a command worth rating (and no personal content)?"""
    name = (name or "").strip()
    return bool(name) and ctype in COMMAND_TYPES and len(name) <= MAX_NAME and not CONTENT_LIKE.search(name)


def _key(app: str, ctype: str, name: str) -> str:
    return f"{app}\x1f{ctype}\x1f{name}"


# ------------------------------------------------------------------ recording
def record(app: str, controls, wanted: bool = False) -> int:
    """Count controls (dicts with type, name and optionally aid) seen in app. wanted=True: the agent asked to act
    on it. Returns how many were kept."""
    global _last_flush
    n = 0
    now = time.time()
    with _lock:
        for c in controls:
            ctype, name = c.get("type") or "", (c.get("name") or "").strip()
            if not keep(ctype, name):
                continue
            k = _key(app, ctype, name)
            e = _pending.setdefault(k, {"app": app, "type": ctype, "name": name, "seen": 0, "wanted": 0,
                                        "first": now, "last": now})
            e["last"] = now
            if wanted:
                e["wanted"] += 1
            else:
                e["seen"] += 1
            if c.get("aid") and not e.get("aid"):
                e["aid"] = str(c["aid"])[:80]
            n += 1
        due = now - _last_flush >= FLUSH_S
    if due:
        flush()
    return n


def record_nodes(app: str, nodes: list[dict]) -> int:
    """From desktop.ui_tree / find nodes; the same control seen twice in one read counts once."""
    seen, uniq = set(), []
    for d in nodes:
        k = (d.get("type"), (d.get("name") or "").strip())
        if k not in seen:
            seen.add(k)
            uniq.append(d)
    return record(app, uniq)


@contextmanager
def _file_lock():
    import msvcrt
    f = open(sub("catalog") / "controls.lock", "a+")
    try:
        for _ in range(100):
            try:
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                break
            except OSError:
                time.sleep(0.05)
        else:
            raise TimeoutError("the control catalogue is busy")
        try:
            yield
        finally:
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
    finally:
        f.close()


def load() -> dict[str, dict]:
    try:
        items = json.loads(catalog_file().read_text(encoding="utf-8")).get("controls") or []
    except (FileNotFoundError, ValueError):
        items = []
    return {_key(c["app"], c["type"], c["name"]): c for c in items if c.get("app") and c.get("type")}


def flush() -> None:
    """Merge what was recorded since the last flush into the file."""
    global _last_flush
    with _lock:
        if not _pending:
            _last_flush = time.time()
            return
        todo = dict(_pending)
        _pending.clear()
        _last_flush = time.time()
    try:
        with _file_lock():
            cur = load()
            for k, e in todo.items():
                c = cur.get(k)
                if c is None:
                    cur[k] = e
                    continue
                c["seen"] = c.get("seen", 0) + e["seen"]
                c["wanted"] = c.get("wanted", 0) + e["wanted"]
                c["last"] = max(c.get("last", 0), e["last"])
                c["first"] = min(c.get("first", e["first"]), e["first"])
                if e.get("aid") and not c.get("aid"):
                    c["aid"] = e["aid"]
            p = catalog_file()
            tmp = p.with_suffix(".tmp")
            tmp.write_text(json.dumps({"controls": sorted(cur.values(), key=lambda c: (c["app"], c["type"],
                                                                                       c["name"]))},
                                      ensure_ascii=False, indent=0), encoding="utf-8")
            os.replace(tmp, p)
    except Exception:  # noqa: BLE001 - the catalogue is a help, never a reason for a tool to fail
        with _lock:
            for k, e in todo.items():
                _pending.setdefault(k, e)


atexit.register(flush)


# ------------------------------------------------------------------ fast scan (pywinauto UI Automation, cached)
_PROPS = {"name": 30005, "type": 30003, "aid": 30011, "enabled": 30010, "offscreen": 30022}


def scan_window(hwnd: int, max_nodes: int = 20000) -> list[dict]:
    """Every control of a window as {type, name, aid, enabled}, read in one UI Automation call: a cache request for
    the whole subtree (Control view), then the cached tree is walked locally."""
    from pywinauto.uia_defines import IUIA
    iuia = IUIA()
    cr = iuia.iuia.CreateCacheRequest()
    for pid in _PROPS.values():
        cr.AddProperty(pid)
    cr.TreeScope = 7                                   # element, children, descendants
    cr.TreeFilter = iuia.iuia.ControlViewCondition
    root = iuia.iuia.ElementFromHandle(hwnd).BuildUpdatedCache(cr)
    types = iuia.known_control_type_ids
    out: list[dict] = []
    stack = [root]
    while stack and len(out) < max_nodes:
        el = stack.pop()
        try:
            ct = el.CachedControlType
            out.append({"type": types.get(ct, str(ct)),
                        "name": el.CachedName or "", "aid": el.CachedAutomationId or "",
                        "enabled": bool(el.CachedIsEnabled)})
            kids = el.GetCachedChildren()
        except Exception:  # noqa: BLE001 - an element that went away
            continue
        if kids:
            for i in range(kids.Length - 1, -1, -1):
                stack.append(kids.GetElement(i))
    return out


# ------------------------------------------------------------------ suggestions
_VIEW = re.compile(
    r"^(view|zoom( in| out)?|fit( to (page|width|window))?|refresh|reload|back|next|previous|prev|"
    r"page (up|down)|scroll (up|down|left|right)|expand( all)?|collapse( all)?|show (more|less|details|all)|"
    r"more|more (options|actions|commands)|see more|minimi[sz]e|maximi[sz]e|restore( down)?|full ?screen|search|find|"
    r"filter|sort( by .*)?|group by .*|reading view|print layout|web layout|outline|draft|navigation pane|"
    r"reading pane|folder pane|preview pane|details pane|details|list|tiles|content|(extra large|large|medium|small) "
    r"icons|ribbon display options|collapse the ribbon|help|tell me|what do you want to do\??|"
    r"line (up|down|left|right)|column (left|right)|(vertical|horizontal) (small|large) (increase|decrease))$", re.I)
# top-level menus (a MenuItem with one of these names only opens its menu)
_MENUS = re.compile(r"^(file|edit|view|insert|format|tools|window|help|home|draw|design|layout|references|"
                    r"mailings|review|data|formulas|table|message|system|history|bookmarks|go|run|terminal)$", re.I)
_EDIT = re.compile(
    r"^(bold|italic|underline|strikethrough|subscript|superscript|font|font size|font colou?r|grow font|shrink font|"
    r"change case|text highlight colou?r|highlight|clear( all)? formatting|align (left|right|center|text left|"
    r"text right)|cent(er|re)|justify|bullets|numbering|multilevel list|(increase|decrease) (indent|font size)|"
    r"line (and paragraph )?spacing|styles?|heading [1-6]|normal|title|subtitle|undo( .*)?|redo( .*)?|copy|"
    r"select all|format painter|insert( .*)?|table|pictures?|shapes|icons|text box|hyperlink|link|(new )?comment|"
    r"reply|reply all|forward|new (email|message|slide|sheet|document|item|tab|window)|attach file|spelling"
    r"( (&|and) grammar)?|editor|word count|translate|sort (a to z|z to a|smallest to largest|largest to smallest)|"
    r"(auto)?sum|wrap text|merge (&|and) cent(er|re)|number format|percent style|comma style|borders?|"
    r"fill colou?r|freeze panes|new folder|layout|duplicate slide|add new tab|new tab)$", re.I)


def suggest(app_id: str, ctype: str, name: str, person: list[dict] | None = None) -> tuple[str, str] | None:
    """(level, why) for an unrated control, or None (leave it at L3 / for the person to decide)."""
    if person is None:
        person = safety.person_levels()
    same = [c for c in person if c.get("type") == ctype and str(c.get("name")) == name and c.get("app") != app_id
            and c.get("level") in safety.LEVELS[:4]]
    if same:
        lvl = max((c["level"] for c in same), key=safety.rank)    # the most careful of the person's choices
        return lvl, f"you rated it {lvl} in {', '.join(sorted({c['app'] for c in same}))}"
    if ctype in ("CheckBox", "RadioButton", "ComboBox", "Hyperlink", "Slider", "Spinner"):
        return None                       # settings and links: the person decides
    if _VIEW.match(name):
        return "L1", "only changes the view"
    if ctype == "MenuItem" and _MENUS.match(name):
        return "L1", "opens a menu"
    if _EDIT.match(name):
        return "L2", "everyday edit you can undo"
    return None


def review(app_filter: str = "") -> list[dict]:
    """The catalogue with each control's current level and, for unrated ones, a suggestion; most wanted first.
    Includes what is still in memory (not flushed)."""
    flush()
    person = safety.person_levels()
    apps = _apps()
    out = []
    for c in load().values():
        if app_filter and c["app"] != app_filter:
            continue
        r = safety.rate_control(apps.get(c["app"]), c["type"], c["name"])
        d = dict(c, level=r.level, basis=r.basis, unrated=(r.basis == "not rated yet"))
        if d["unrated"]:
            s = suggest(c["app"], c["type"], c["name"], person)
            if s:
                d["suggested"], d["why"] = s
        out.append(d)
    out.sort(key=lambda d: (not d["unrated"], -d.get("wanted", 0), "suggested" not in d, -d.get("seen", 0),
                            d["app"], d["name"].lower()))
    return out


def _apps() -> dict:
    from .policy import Policy
    try:
        return {a.id: a for a in Policy().apps}
    except Exception:  # noqa: BLE001
        return {}
