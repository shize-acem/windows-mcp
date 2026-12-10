"""Windows desktop access: windows, screenshots, UI Automation trees and input.

Adapted from SpectraUltraMCP (desktop.py), without the microscope parts. Element ids are child-index paths
from the window root ("0" = the window, "0.2.5" = 6th child of the 3rd child). They are re-resolved on every
call and checked against the expected type and name, so a stale id can't silently hit another control.

Privacy: password fields are never read (their value is not returned) and never typed into.
"""
from __future__ import annotations

import ctypes
import io
import re
import time
from dataclasses import dataclass

import win32api
import win32con
import win32gui
import win32process
import win32ui
from PIL import Image

try:  # physical pixels everywhere
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
except Exception:  # noqa: BLE001
    ctypes.windll.user32.SetProcessDPIAware()

from pywinauto import keyboard, mouse  # noqa: E402
from pywinauto.controls.uiawrapper import UIAWrapper  # noqa: E402
from pywinauto.uia_element_info import UIAElementInfo  # noqa: E402

INTERACTIVE_TYPES = {
    "Button", "MenuItem", "CheckBox", "RadioButton", "Edit", "ComboBox", "Slider", "TabItem", "ListItem",
    "Hyperlink", "SplitButton", "Spinner", "DataItem", "TreeItem", "HeaderItem", "Document", "MenuBar",
}


# ---------------------------------------------------------------- windows
@dataclass
class Win:
    hwnd: int
    title: str
    cls: str
    pid: int
    process: str
    rect: tuple[int, int, int, int]  # left, top, width, height
    minimized: bool

    def brief(self) -> dict:
        return {"hwnd": self.hwnd, "title": self.title, "process": self.process, "rect": list(self.rect),
                "minimized": self.minimized, "class": self.cls}


_proc_cache: dict[int, str] = {}


def process_name(pid: int) -> str:
    if pid in _proc_cache:
        return _proc_cache[pid]
    name = "?"
    try:
        h = win32api.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        try:
            name = win32process.GetModuleFileNameEx(h, 0).rsplit("\\", 1)[-1]
        finally:
            win32api.CloseHandle(h)
    except Exception:  # noqa: BLE001
        pass
    if len(_proc_cache) > 2000:
        _proc_cache.clear()
    _proc_cache[pid] = name
    return name


def win_info(hwnd: int) -> Win:
    _, pid = win32process.GetWindowThreadProcessId(hwnd)
    l, t, r, b = win32gui.GetWindowRect(hwnd)
    return Win(hwnd, win32gui.GetWindowText(hwnd), win32gui.GetClassName(hwnd), pid, process_name(pid),
               (l, t, r - l, b - t), bool(win32gui.IsIconic(hwnd)))


def _cloaked(h: int) -> bool:
    c = ctypes.c_int(0)
    ctypes.windll.dwmapi.DwmGetWindowAttribute(h, 14, ctypes.byref(c), 4)  # DWMWA_CLOAKED
    return bool(c.value)


def top_windows() -> list[Win]:
    """Visible, titled, uncloaked top-level windows, front to back (z-order)."""
    out: list[Win] = []

    def cb(h, _):
        if win32gui.IsWindowVisible(h) and win32gui.GetWindowText(h) and not _cloaked(h):
            try:
                out.append(win_info(h))
            except Exception:  # noqa: BLE001  (closed meanwhile)
                pass
        return True

    win32gui.EnumWindows(cb, None)
    return out


def resolve_window(window: str | int) -> Win:
    """Accept an hwnd (int or numeric string) or a case-insensitive regex on the title."""
    s = str(window).strip()
    if s.isdigit() or s.lower().startswith("0x"):
        h = int(s, 0)
        if not win32gui.IsWindow(h):
            raise ValueError(f"No window with hwnd {s}")
        return win_info(h)
    matches = [w for w in top_windows() if re.search(s, w.title, re.I)]
    if not matches:
        raise ValueError(f"No visible window title matches {s!r}")
    if len(matches) > 1:
        exact = [w for w in matches if w.title.lower() == s.lower()]
        if len(exact) == 1:
            return exact[0]
        raise ValueError("Ambiguous window; use the hwnd: " + "; ".join(f"{w.hwnd}={w.title!r}" for w in matches))
    return matches[0]


def foreground() -> Win | None:
    h = win32gui.GetForegroundWindow()
    try:
        return win_info(h) if h else None
    except Exception:  # noqa: BLE001
        return None


# ---------------------------------------------------------------- screenshots
def is_busy(hwnd: int) -> bool:
    """True while Windows considers the window hung. Never send input to it or PrintWindow it (that can block)."""
    try:
        return bool(ctypes.windll.user32.IsHungAppWindow(hwnd))
    except Exception:  # noqa: BLE001
        return False


def capture_window(hwnd: int) -> Image.Image:
    """PrintWindow capture of ONE window: works when it is covered, never changes focus, never shows other
    windows (unlike a screen grab, which could include a blocked app on top)."""
    if win32gui.IsIconic(hwnd):
        raise ValueError("Window is minimized; nothing to capture.")
    if is_busy(hwnd):
        raise RuntimeError("Window is not responding; not captured.")
    l, t, r, b = win32gui.GetWindowRect(hwnd)
    w, h = r - l, b - t
    if w <= 0 or h <= 0:
        raise ValueError("Window has no size.")
    hwin_dc = win32gui.GetWindowDC(hwnd)
    src = win32ui.CreateDCFromHandle(hwin_dc)
    mem = src.CreateCompatibleDC()
    bmp = win32ui.CreateBitmap()
    bmp.CreateCompatibleBitmap(src, w, h)
    mem.SelectObject(bmp)
    try:
        ctypes.windll.user32.PrintWindow(hwnd, mem.GetSafeHdc(), 2)  # PW_RENDERFULLCONTENT
        info = bmp.GetInfo()
        img = Image.frombuffer("RGB", (info["bmWidth"], info["bmHeight"]), bmp.GetBitmapBits(True), "raw", "BGRX", 0, 1)
    finally:
        win32gui.DeleteObject(bmp.GetHandle())
        mem.DeleteDC()
        src.DeleteDC()
        win32gui.ReleaseDC(hwnd, hwin_dc)
    return img


def encode(img: Image.Image, max_width: int = 1400, fmt: str = "jpeg") -> bytes:
    if img.width > max_width:
        img = img.resize((max_width, round(img.height * max_width / img.width)), Image.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format=fmt.upper(), **({"quality": 82} if fmt == "jpeg" else {}))
    return buf.getvalue()


# ---------------------------------------------------------------- UIA tree
def is_password(e: UIAElementInfo) -> bool:
    try:
        return bool(e.element.CurrentIsPassword)
    except Exception:  # noqa: BLE001
        return False


def value_of(e: UIAElementInfo) -> str | None:
    """The control's value, or None. Password fields never return a value."""
    if is_password(e):
        return None
    try:
        v = UIAWrapper(e).iface_value.CurrentValue
        return str(v) if v else None
    except Exception:  # noqa: BLE001
        return None


def _info(e: UIAElementInfo, path: str, origin: tuple[int, int]) -> dict:
    r = e.rectangle
    d = {"id": path, "type": e.control_type or "?", "name": (e.name or "")[:150]}
    if e.automation_id:
        d["aid"] = e.automation_id
    if r.width() > 0 and r.height() > 0:
        d["rect"] = [r.left - origin[0], r.top - origin[1], r.width(), r.height()]
    if not e.enabled:
        d["disabled"] = True
    if is_password(e):
        d["password"] = True
    else:
        v = value_of(e)
        if v:
            d["value"] = v[:200]
    return d


def element_at(hwnd: int, path: str) -> UIAElementInfo:
    parts = path.split(".")
    if parts[0] != "0":
        raise ValueError("Element ids start with '0' (the window itself).")
    e = UIAElementInfo(hwnd)
    for p in parts[1:]:
        kids = e.children()
        i = int(p)
        if i >= len(kids):
            raise ValueError(f"Element {path} no longer exists (the UI changed). Re-read the tree.")
        e = kids[i]
    return e


def ui_tree(hwnd: int, max_depth: int = 6, max_nodes: int = 600, only_interactive: bool = False,
            root_path: str = "0", time_limit_s: float = 20.0) -> list[dict]:
    nodes = _ui_tree(hwnd, max_depth, max_nodes, only_interactive, root_path, time_limit_s)
    # Electron/Chromium apps (GitHub Desktop, Edge, Chrome) build their accessibility tree only after a UI
    # Automation client asks for it: the first read returns a few empty panes. Ask once more after a moment.
    if root_path == "0" and len(nodes) <= 12 and win32gui.GetClassName(hwnd).startswith("Chrome_WidgetWin"):
        time.sleep(1.5)
        nodes = _ui_tree(hwnd, max_depth, max_nodes, only_interactive, root_path, time_limit_s)
    return nodes


def _ui_tree(hwnd: int, max_depth: int, max_nodes: int, only_interactive: bool, root_path: str,
             time_limit_s: float) -> list[dict]:
    root = element_at(hwnd, root_path)
    wl, wt, *_ = win32gui.GetWindowRect(hwnd)
    out: list[dict] = []
    stack = [(root, root_path, root_path.count("."))]
    t_end = time.time() + time_limit_s
    while stack and len(out) < max_nodes and time.time() < t_end:
        e, path, depth = stack.pop()
        d = _info(e, path, (wl, wt))
        d["depth"] = depth
        if not only_interactive or d["type"] in INTERACTIVE_TYPES or path == root_path:
            out.append(d)
        if depth < max_depth:
            try:
                kids = e.children()
            except Exception:  # noqa: BLE001
                kids = []
            for i in range(len(kids) - 1, -1, -1):
                stack.append((kids[i], f"{path}.{i}", depth + 1))
    if stack:
        out.append({"id": "...", "type": "(truncated)", "name": f"stopped at {len(out)} nodes / time limit",
                    "depth": 0})
    return out


def find(hwnd: int, name: str | None = None, control_type: str | None = None, automation_id: str | None = None,
         max_results: int = 50) -> list[dict]:
    rx = re.compile(name, re.I) if name else None
    hits = []
    for d in ui_tree(hwnd, max_depth=40, max_nodes=5000):
        if rx and not rx.search(d["name"]):
            continue
        if control_type and d["type"].lower() != control_type.lower():
            continue
        if automation_id and d.get("aid") != automation_id:
            continue
        hits.append(d)
        if len(hits) >= max_results:
            break
    return hits


def format_tree(nodes: list[dict]) -> str:
    lines = []
    for d in nodes:
        bits = [f"{'  ' * d.get('depth', 0)}[{d['id']}] {d['type']}"]
        if d["name"]:
            bits.append(repr(d["name"]))
        if d.get("password"):
            bits.append("(password field: value hidden)")
        if d.get("value"):
            bits.append(f"value={d['value']!r}")
        if d.get("aid"):
            bits.append(f"aid={d['aid']}")
        if d.get("rect"):
            bits.append("@" + ",".join(map(str, d["rect"])))
        if d.get("disabled"):
            bits.append("(disabled)")
        lines.append(" ".join(bits))
    return "\n".join(lines)


def read_text(e: UIAElementInfo, max_chars: int = 6000) -> str:
    """Text of a control: its TextPattern / value, else the names of its descendants. Password fields: nothing."""
    if is_password(e):
        return "(password field: not read)"
    w = UIAWrapper(e)
    try:
        t = w.iface_text.DocumentRange.GetText(max_chars)
        if t:
            return t[:max_chars]
    except Exception:  # noqa: BLE001
        pass
    v = value_of(e)
    if v:
        return v[:max_chars]
    parts, n = [], 0
    try:
        for d in w.descendants():
            info = d.element_info
            if is_password(info):
                continue
            s = (info.name or "").strip()
            if s:
                parts.append(s)
                n += len(s) + 1
                if n >= max_chars:
                    break
    except Exception:  # noqa: BLE001
        pass
    return "\n".join(parts)[:max_chars]


# ---------------------------------------------------------------- input
def wrapper(e: UIAElementInfo) -> UIAWrapper:
    return UIAWrapper(e)


def check_element(e: UIAElementInfo, pid: int, expect_type: str | None, expect_name: str | None = None) -> None:
    if e.process_id != pid:
        raise ValueError("The element does not belong to the target window's program.")
    if expect_type and (e.control_type or "").lower() != expect_type.lower():
        raise ValueError(f"Element changed (expected type {expect_type}, found {e.control_type}). Re-read the tree.")
    if expect_name is not None and expect_name != "" and (e.name or "") != expect_name:
        raise ValueError(f"Element changed (expected {expect_name!r}, found {e.name!r}). Re-read the tree.")
    if not e.enabled:
        raise ValueError("The element is disabled.")


def element_from_point(x: int, y: int) -> UIAElementInfo:
    import comtypes.gen.UIAutomationClient as UIA
    from pywinauto.uia_defines import IUIA
    return UIAElementInfo(IUIA().iuia.ElementFromPoint(UIA.tagPOINT(x, y)))


def top_window_at(x: int, y: int) -> int:
    return win32gui.GetAncestor(win32gui.WindowFromPoint((x, y)), win32con.GA_ROOT)


def invoke(e: UIAElementInfo, hwnd: int) -> str:
    """Activate a control: UIA patterns first; a real mouse click only if none works and nothing covers it."""
    w = wrapper(e)
    for how, fn in (("invoke", lambda: w.iface_invoke.Invoke()),
                    ("select", lambda: w.iface_selection_item.Select()),
                    ("toggle", lambda: w.iface_toggle.Toggle()),
                    ("expand", lambda: w.iface_expand_collapse.Expand())):
        try:
            fn()
            return how
        except Exception:  # noqa: BLE001
            continue
    r = e.rectangle
    cx, cy = (r.left + r.right) // 2, (r.top + r.bottom) // 2
    if top_window_at(cx, cy) != hwnd:
        raise RuntimeError("The control has no UIA action and is covered by another window; nothing clicked.")
    click_screen(cx, cy)
    return "mouse click (cursor restored)"


def click_screen(x: int, y: int, button: str = "left", double: bool = False) -> None:
    """Real mouse click, then put the cursor back where the person left it."""
    home = win32api.GetCursorPos()
    try:
        (mouse.double_click if double else mouse.click)(button=button, coords=(x, y))
    finally:
        win32api.SetCursorPos(home)


def focus(hwnd: int) -> None:
    if win32gui.IsIconic(hwnd):
        raise ValueError("Window is minimized; restore it first (arrange_window mode='restore').")
    try:
        win32gui.SetForegroundWindow(hwnd)
    except Exception:  # noqa: BLE001
        keyboard.send_keys("%")  # an Alt tap lets SetForegroundWindow succeed
        win32gui.SetForegroundWindow(hwnd)


def focused_element() -> UIAElementInfo | None:
    try:
        from pywinauto.uia_defines import IUIA
        return UIAElementInfo(IUIA().iuia.GetFocusedElement())
    except Exception:  # noqa: BLE001
        return None


def wait_until_responsive(hwnd: int, timeout_s: float = 30.0, poll_s: float = 0.5) -> float:
    t0 = time.time()
    while is_busy(hwnd):
        if time.time() - t0 > timeout_s:
            return -1.0
        time.sleep(poll_s)
    return round(time.time() - t0, 1)


# ---------------------------------------------------------------- reveal (view-only)
DROPDOWN_GLYPH = re.compile(r"[▾▼▸►⌄˅⏷▿]\s*$")


def can_reveal(e: UIAElementInfo) -> str | None:
    """How an element can be revealed (opened/closed without doing anything), or None."""
    if e.control_type == "TabItem":
        return "tab"
    w = wrapper(e)
    try:
        w.iface_expand_collapse
        return "expand"
    except Exception:  # noqa: BLE001
        pass
    if e.control_type in ("Button", "SplitButton", "MenuItem") and DROPDOWN_GLYPH.search(e.name or ""):
        return "dropdown-button"
    return None


def reveal(e: UIAElementInfo, expand: bool = True) -> str:
    how = can_reveal(e)
    w = wrapper(e)
    if how == "tab":
        if not expand:
            return "tabs can't be closed; reveal another tab instead"
        try:
            w.iface_selection_item.Select()
        except Exception:  # noqa: BLE001
            w.iface_invoke.Invoke()
        return f"selected tab {e.name!r}"
    if how == "expand":
        if e.control_type == "ComboBox":
            raise ValueError("Combo boxes are not opened by reveal (closing one can re-apply its selection); "
                             "read its items with get_ui_tree or use select_item.")
        (w.iface_expand_collapse.Expand if expand else w.iface_expand_collapse.Collapse)()
        return "expanded" if expand else "collapsed"
    if how == "dropdown-button":
        if not expand:
            n = close_popups(e.process_id)
            return f"closed drop-down ({n})" if n else "no open drop-down"
        w.iface_invoke.Invoke()
        return "opened drop-down (close it with expand=False or hide_popups)"
    raise ValueError(f"{e.control_type} {e.name!r} is not a tab, menu, drop-down or expander, so reveal won't press it.")


POPUP_CLASS = re.compile(r"Popup|^#32768$|DropDown|ComboLBox|NetUIToolWindow")


def open_popups(pid: int) -> list[int]:
    out = []

    def cb(h, _):
        try:
            if win32gui.IsWindowVisible(h) and win32process.GetWindowThreadProcessId(h)[1] == pid:
                style = win32gui.GetWindowLong(h, win32con.GWL_STYLE)
                if style & win32con.WS_POPUP and POPUP_CLASS.search(win32gui.GetClassName(h)):
                    out.append(h)
        except Exception:  # noqa: BLE001
            pass
        return True

    win32gui.EnumWindows(cb, None)
    return out


def close_popups(pid: int) -> int:
    """Close open menus/drop-downs of a program by posting WM_CLOSE to each popup (no focus change)."""
    closed, quiet = 0, 0
    for _ in range(8):
        targets = open_popups(pid)
        if not targets:
            quiet += 1
            if quiet >= 2:
                break
        else:
            quiet = 0
            for h in targets:
                try:
                    win32api.PostMessage(h, win32con.WM_CLOSE, 0, 0)
                except Exception:  # noqa: BLE001
                    pass
            closed += len(targets)
        time.sleep(0.3)
    return closed


# ---------------------------------------------------------------- layout
def arrange(hwnd: int, mode: str = "restore", rect: list[int] | None = None) -> str:
    """mode: restore | maximize | minimize | front | rect (x, y, w, h in screen pixels)."""
    if mode == "minimize":
        win32gui.ShowWindow(hwnd, win32con.SW_SHOWMINNOACTIVE)
        return "minimized"
    if mode == "maximize":
        win32gui.ShowWindow(hwnd, win32con.SW_MAXIMIZE)
        return "maximized"
    if mode == "restore":
        win32gui.ShowWindow(hwnd, win32con.SW_RESTORE if win32gui.IsIconic(hwnd) else win32con.SW_SHOWNOACTIVATE)
        return "restored"
    if mode == "front":
        if win32gui.IsIconic(hwnd):
            win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
        focus(hwnd)
        return "brought to the front"
    if mode == "rect":
        if not rect or len(rect) != 4:
            raise ValueError("mode 'rect' needs rect=[x, y, w, h].")
        win32gui.SetWindowPos(hwnd, 0, *rect, win32con.SWP_NOZORDER | win32con.SWP_NOACTIVATE)
        return f"placed at {rect}"
    raise ValueError(f"unknown mode {mode!r}")


# ---------------------------------------------------------------- platform-neutral helpers (server.py, mirror.py)
# The server calls these instead of pywinauto directly, so desktop_mac.py can offer the same functions.
def thread_init() -> None:
    """COM for this thread (UI Automation and Outlook need it); harmless if already done."""
    import pythoncom
    try:
        pythoncom.CoInitializeEx(pythoncom.COINIT_MULTITHREADED)
    except pythoncom.com_error:
        pass


def cursor_pos() -> tuple[int, int]:
    return win32api.GetCursorPos()


def element_box(hwnd: int, e: UIAElementInfo) -> tuple[int, int, int, int]:
    """The element's rectangle relative to its window: x, y, w, h (screenshot pixels)."""
    r = e.rectangle
    wl, wt, *_ = win32gui.GetWindowRect(hwnd)
    return r.left - wl, r.top - wt, r.width(), r.height()


def toggle_state(e: UIAElementInfo) -> bool:
    return bool(wrapper(e).get_toggle_state())


def toggle(e: UIAElementInfo) -> None:
    wrapper(e).toggle()


def select(e: UIAElementInfo, item: str) -> None:
    wrapper(e).select(item)


def set_value(e: UIAElementInfo, text: str) -> None:
    wr = wrapper(e)
    try:
        wr.iface_value.SetValue(text)
    except Exception:  # noqa: BLE001
        wr.set_edit_text(text)


_KEY_ESCAPE = re.compile(r"([+^%~(){}\[\]])")


def type_text(text: str) -> None:
    """Type plain characters at the cursor of the focused control (line breaks as Enter)."""
    keys = _KEY_ESCAPE.sub(r"{\1}", text).replace("\r\n", "\n").replace("\n", "{ENTER}")
    keyboard.send_keys(keys, with_spaces=True, with_newlines=False, pause=0.01)


def send_keys(keys: str) -> None:
    """Shortcut keys in pywinauto syntax ({ENTER}, ^s = Ctrl+S, %f = Alt+F, +x = Shift+X)."""
    keyboard.send_keys(keys, with_spaces=True)


def process_running(process: str) -> bool:
    import subprocess
    return process.lower() in subprocess.run(
        ["tasklist", "/FI", f"IMAGENAME eq {process}", "/NH"], capture_output=True, text=True,
        creationflags=subprocess.CREATE_NO_WINDOW).stdout.lower()
