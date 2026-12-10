r"""Workflow Recorder: records a screen area for training videos, together with what happened in it.

    .venv\Scripts\pythonw.exe recorder\workflow_recorder.py      (or Start-WorkflowRecorder.bat)

The person runs it from its window, or an AI agent drives it through the personal-pc MCP tools recorder_* (local
control channel: 127.0.0.1, random port, token in %LOCALAPPDATA%\WorkflowRecorder\control.json; see class Control).
The Viewer window shows the area live and plays back the recording so far while it keeps recording.
One recording session gives a folder with:
  <name>.mp4            the screen area (ffmpeg gdigrab, 15 fps, H.264 that PowerPoint and YouTube play)
  <name>.srt            captions: your clicks and shortcuts, the MCP agent's actions and approvals, step marks
  <name>.timeline.md    a readable table of the same, with the MCP mode and a summary
  <name>.events.jsonl   every event with its time in the video (for tools)
  <name>.chapters.txt   YouTube chapters, when steps were marked

What is recorded besides the picture, and only while recording (the input hooks exist only then):
  - mouse: clicks, double-clicks, drags (from -> to) and wheel scrolls (direction, notches), with the screen
    point and program, marked "you" or "agent" (the MCP marks its own input);
  - keys: shortcuts (Ctrl/Alt/Win + key) and named keys (Enter, Esc, Tab, arrows, F-keys). Typed text is NOT
    recorded by default: typing becomes "typed N characters". Only with "Log typed text" switched on (off at
    every start of the program; from an agent it needs the person's approval) the characters are kept, never
    in a password field. In windows whose title is on the privacy block list of config/registry.yaml (banking,
    password managers, private browsing) no input is recorded at all;
  - the MCP server's audit log (tool calls, refusals, approvals, mode changes) and its operating mode. These are
    only READ from the server's data folder; the recorder never writes there.
Optional overlays, drawn inside the area so they ARE in the video: a ring where a click lands (red = you,
blue = agent) and a caption bar with the latest key and agent action. The recorder window itself is hidden from
the video (Windows 10 2004+), and a red frame / dark veil marks the area outside it.

Hotkeys while recording: Ctrl+Alt+P pause/resume, Ctrl+Alt+M mark a step, Ctrl+Alt+S stop and save.
Pause ends the current piece and Resume starts a new one; pieces are MPEG-TS (playable while they grow) and Stop
joins them into one MP4. Files are never overwritten.
"""
from __future__ import annotations

import ctypes
import json
import os
import queue
import re
import shutil
import subprocess
import tempfile
import threading
import time
import tkinter as tk
from ctypes import wintypes
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox

APP = "Workflow Recorder"
DEFAULT_DIR = Path(os.environ.get("WORKFLOW_RECORDER_DIR") or   # the env variable is for tests
                   Path.home() / "Videos" / "Workflow_recordings")
REPO = Path(__file__).resolve().parent.parent
FPS = 15
FRAME = 3            # red frame width (px), drawn outside the recorded area
DIM_ALPHA = 0.55     # darkness of the veil over the rest of the screen while recording
NO_WINDOW = 0x08000000   # CREATE_NO_WINDOW: no console window for ffmpeg
CAPTION_S = 2.5      # how long a caption / overlay line stays
TYPING_GAP_S = 1.2   # typing pauses longer than this end a "typed N characters" event

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
try:  # physical pixels everywhere, so the dragged rectangle, hook points and gdigrab agree
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
except Exception:  # noqa: BLE001
    user32.SetProcessDPIAware()


# ================================================================ small helpers
def ffmpeg_exe() -> str:
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    for p in Path("C:/").glob("ffmpeg*/bin/ffmpeg.exe"):
        return str(p)
    raise FileNotFoundError("ffmpeg not found (put it on PATH)")


def virtual_screen() -> tuple[int, int, int, int]:
    m = user32.GetSystemMetrics
    return m(76), m(77), m(78), m(79)   # x, y, width, height of all monitors together


def primary_screen() -> tuple[int, int, int, int]:
    m = user32.GetSystemMetrics
    return 0, 0, m(0), m(1)


def safe_name(s: str) -> str:
    s = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', " ", s).strip().strip(".")
    return re.sub(r"\s+", "_", s)[:60] or "workflow"


def fmt_clock(t: float) -> str:
    t = max(0, int(t))
    return f"{t // 3600}:{t // 60 % 60:02d}:{t % 60:02d}" if t >= 3600 else f"{t // 60:02d}:{t % 60:02d}"


def fmt_srt(t: float) -> str:
    ms = max(0, int(round(t * 1000)))
    return f"{ms // 3600000:02d}:{ms // 60000 % 60:02d}:{ms // 1000 % 60:02d},{ms % 1000:03d}"


def mcp_data_dir() -> Path:
    """The MCP server's data folder (READ ONLY here: audit log, operating mode, the MCP-input marker)."""
    if os.environ.get("PERSONAL_MCP_DATA"):
        return Path(os.environ["PERSONAL_MCP_DATA"])
    return Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "PersonalPCMCP"


def block_patterns() -> list[re.Pattern]:
    """Privacy title rules from config/registry.yaml (settings.block_titles); a built-in set if it can't be read."""
    pats = []
    try:
        import yaml
        data = yaml.safe_load((REPO / "config" / "registry.yaml").read_text(encoding="utf-8")) or {}
        pats = (data.get("settings") or {}).get("block_titles") or []
    except Exception:  # noqa: BLE001
        pass
    if not pats:
        pats = [r"\b(bank|banking|paypal|brokerage)\b", r"\b(password|passwords|1password|bitwarden|lastpass|keepass)",
                r"\binprivate\b|\bincognito\b"]
    out = []
    for p in pats:
        try:
            out.append(re.compile(p, re.I))
        except re.error:
            pass
    return out


def hide_from_capture(win: tk.Misc) -> None:
    """Keep a window out of screen captures (it stays visible to the person). Windows 10 2004+; else no-op."""
    try:
        win.update_idletasks()
        hwnd = user32.GetAncestor(win.winfo_id(), 2)   # GA_ROOT
        user32.SetWindowDisplayAffinity(hwnd, 0x11)     # WDA_EXCLUDEFROMCAPTURE
    except Exception:  # noqa: BLE001
        pass


def _click_through(win: tk.Toplevel) -> None:
    """Mouse clicks pass through this window; it is also kept off the taskbar / Alt+Tab and never takes focus."""
    win.update_idletasks()
    hwnd = user32.GetAncestor(win.winfo_id(), 2)
    style = user32.GetWindowLongW(hwnd, -20)            # GWL_EXSTYLE
    user32.SetWindowLongW(hwnd, -20, style | 0x80000 | 0x20 | 0x80 | 0x08000000)  # LAYERED|TRANSPARENT|TOOLWINDOW|NOACTIVATE


# ================================================================ windows under the pointer / in front
user32.WindowFromPoint.argtypes = [wintypes.POINT]
user32.WindowFromPoint.restype = wintypes.HWND
user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
user32.GetAncestor.restype = wintypes.HWND
user32.GetForegroundWindow.restype = wintypes.HWND
user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                                ctypes.POINTER(wintypes.DWORD)]
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]


def window_info(hwnd) -> tuple[str, str, int]:
    """(process exe name, window title, process id) of a top-level window; ('', '', 0) if unknown."""
    if not hwnd:
        return "", "", 0
    buf = ctypes.create_unicode_buffer(512)
    user32.GetWindowTextW(hwnd, buf, 512)
    title = buf.value
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    exe = ""
    h = kernel32.OpenProcess(0x1000, False, pid.value)   # PROCESS_QUERY_LIMITED_INFORMATION
    if h:
        try:
            n = wintypes.DWORD(512)
            pbuf = ctypes.create_unicode_buffer(512)
            if kernel32.QueryFullProcessImageNameW(h, 0, pbuf, ctypes.byref(n)):
                exe = Path(pbuf.value).name
        finally:
            kernel32.CloseHandle(h)
    return exe, title, pid.value


def window_at(x: int, y: int) -> tuple[str, str, int]:
    return window_info(user32.GetAncestor(user32.WindowFromPoint(wintypes.POINT(x, y)), 2))


def mcp_acting(t: float) -> bool:
    """True if the MCP server marked t as a moment it was sending input itself (state/mcp_input.json)."""
    try:
        d = json.loads((mcp_data_dir() / "state" / "mcp_input.json").read_text(encoding="utf-8"))
        return float(d["from"]) - 0.5 <= t <= float(d["until"])
    except Exception:  # noqa: BLE001
        return False


# ================================================================ keys
MODIFIERS = {0x10: "Shift", 0xA0: "Shift", 0xA1: "Shift", 0x11: "Ctrl", 0xA2: "Ctrl", 0xA3: "Ctrl",
             0x12: "Alt", 0xA4: "Alt", 0xA5: "Alt", 0x5B: "Win", 0x5C: "Win"}
NAMED = {0x08: "Backspace", 0x09: "Tab", 0x0D: "Enter", 0x1B: "Esc", 0x20: "Space", 0x21: "PgUp", 0x22: "PgDn",
         0x23: "End", 0x24: "Home", 0x25: "Left", 0x26: "Up", 0x27: "Right", 0x28: "Down", 0x2C: "PrtSc",
         0x2D: "Insert", 0x2E: "Delete", 0x5D: "Menu", 0x14: "CapsLock", 0x90: "NumLock", 0x91: "ScrollLock",
         0x13: "Pause", 0xAD: "Mute", 0xAE: "Vol-", 0xAF: "Vol+", 0xB0: "Next track", 0xB1: "Prev track",
         0xB3: "Play/Pause", 0xBA: ";", 0xBB: "=", 0xBC: ",", 0xBD: "-", 0xBE: ".", 0xBF: "/", 0xC0: "`",
         0xDB: "[", 0xDC: "\\", 0xDD: "]", 0xDE: "'"}
# keys that, pressed alone (or with Shift only), are part of typing text: letters, digits, punctuation, space,
# numpad digits/operators, Backspace. Their identity is recorded only with "Log typed text" on.
TYPING_VKS = set(range(0x30, 0x3A)) | set(range(0x41, 0x5B)) | set(range(0x60, 0x70)) | \
    {0x20, 0x08, 0xBA, 0xBB, 0xBC, 0xBD, 0xBE, 0xBF, 0xC0, 0xDB, 0xDC, 0xDD, 0xDE, 0xE2, 0xE7}
VK_PACKET = 0xE7  # a Unicode character sent by a program (SendInput KEYEVENTF_UNICODE): the character is the scan code
OWN_HOTKEYS = {ord("P"): "pause", ord("M"): "mark", ord("S"): "stop"}   # with Ctrl+Alt
MASK_VK = 0xE8    # unassigned key code, sent after a hotkey (as AutoHotkey does) so Alt-up opens no menu


def key_name(vk: int) -> str:
    if 0x30 <= vk <= 0x39 or 0x41 <= vk <= 0x5A:
        return chr(vk)
    if 0x70 <= vk <= 0x87:
        return f"F{vk - 0x6F}"
    if 0x60 <= vk <= 0x69:
        return f"Num{vk - 0x60}"
    return NAMED.get(vk, f"VK{vk:02X}")


def classify_key(vk: int, mods: set[str]) -> tuple[str, str] | None:
    """('shortcut'|'key'|'typing', label) for a key press with the modifiers already held; None for modifiers.
    Typing returns no label (the character, if wanted at all, is worked out by typed_char)."""
    if vk in MODIFIERS:
        return None
    strong = [m for m in ("Ctrl", "Alt", "Win") if m in mods]
    if strong:
        order = [m for m in ("Ctrl", "Alt", "Shift", "Win") if m in mods]
        return "shortcut", "+".join(order + [key_name(vk)])
    if vk in TYPING_VKS:
        return "typing", ""
    return "key", ("Shift+" if "Shift" in mods else "") + key_name(vk)


def typed_char(vk: int, scan: int, shift: bool, caps: bool, hkl=None) -> str:
    """The character a typing key produces with the current keyboard layout ("" if none, "\b" for Backspace).
    Only used when the person switched on "Log typed text". Flag 4 keeps ToUnicodeEx from changing the keyboard
    state, so dead keys (accents) still work in the program being typed into."""
    if vk == 0x08:
        return "\b"
    if vk == VK_PACKET:
        return chr(scan) if 0x20 <= scan < 0xD800 or 0xE000 <= scan <= 0xFFFF else ""
    state = (ctypes.c_ubyte * 256)()
    if shift:
        state[0x10] = 0x80
    if caps:
        state[0x14] = 0x01
    buf = ctypes.create_unicode_buffer(8)
    n = user32.ToUnicodeEx(vk, scan, state, buf, 8, 4, hkl)
    return buf.value[:n] if n > 0 and buf.value[:n].isprintable() else ""


def foreground_layout():
    """Keyboard layout (HKL) of the program in front: each program can have its own input language."""
    tid = user32.GetWindowThreadProcessId(user32.GetForegroundWindow(), None)
    return user32.GetKeyboardLayout(tid)


def apply_typed(text: str, ch: str) -> str:
    """Add one typed character; Backspace removes the last one."""
    return text[:-1] if ch == "\b" else text + ch


def focus_is_password() -> bool:
    """True if the keyboard focus is a password field (UI Automation, which also covers browsers; Win32 ES_PASSWORD
    as fallback). Errs on the safe side: if the focus can't be checked, it counts as a password field."""
    try:
        import comtypes.client  # noqa: F401  (pywinauto's UIA wrapper initialises COM for this thread)
        from pywinauto.uia_defines import IUIA
        el = IUIA().iuia.GetFocusedElement()
        return bool(el.CurrentIsPassword)
    except Exception:  # noqa: BLE001
        pass
    try:
        info = GUITHREADINFO(cbSize=ctypes.sizeof(GUITHREADINFO))
        if user32.GetGUIThreadInfo(0, ctypes.byref(info)) and info.hwndFocus:
            return bool(user32.GetWindowLongW(info.hwndFocus, -16) & 0x20)    # GWL_STYLE & ES_PASSWORD
        return False
    except Exception:  # noqa: BLE001
        return True


def control_at(x: int, y: int) -> dict | None:
    """The control under a screen point, for the timeline and the digital twin: {"type", "name", "aid"} for
    command-like controls (buttons, menu items, ...); only {"type"} for content (list items, documents, fields,
    file names, e-mail addresses: the rule of personal_mcp/catalog.keep). None for password fields or on error."""
    try:
        import comtypes.gen.UIAutomationClient as UIA
        from pywinauto.uia_defines import IUIA
        iuia = IUIA()
        el = iuia.iuia.ElementFromPoint(UIA.tagPOINT(x, y))
        if el.CurrentIsPassword:
            return None
        ctype = iuia.known_control_type_ids.get(el.CurrentControlType, "?")
        name = (el.CurrentName or "").strip()
        try:
            import sys
            if str(REPO) not in sys.path:
                sys.path.insert(0, str(REPO))
            from personal_mcp.catalog import keep
        except Exception:  # noqa: BLE001
            def keep(_t, _n):
                return False
        if keep(ctype, name):
            d = {"type": ctype, "name": name}
            if el.CurrentAutomationId:
                d["aid"] = str(el.CurrentAutomationId)[:80]
            return d
        return {"type": ctype}
    except Exception:  # noqa: BLE001
        return None


class GUITHREADINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("flags", wintypes.DWORD), ("hwndActive", wintypes.HWND),
                ("hwndFocus", wintypes.HWND), ("hwndCapture", wintypes.HWND), ("hwndMenuOwner", wintypes.HWND),
                ("hwndMoveSize", wintypes.HWND), ("hwndCaret", wintypes.HWND), ("rcCaret", wintypes.RECT)]


user32.ToUnicodeEx.argtypes = [wintypes.UINT, wintypes.UINT, ctypes.POINTER(ctypes.c_ubyte), wintypes.LPWSTR,
                               ctypes.c_int, wintypes.UINT, wintypes.HKL]
user32.GetKeyboardLayout.restype = wintypes.HKL
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.c_void_p]


# ================================================================ mouse gestures (merged in the UI thread)
DRAG_PX = 8           # a button press that moves farther than this before release is a drag
SCROLL_GAP_S = 1.0    # wheel notches closer together than this are one "scroll" event
WHEEL_DELTA = 120


def double_click_s() -> float:
    try:
        return user32.GetDoubleClickTime() / 1000.0
    except Exception:  # noqa: BLE001
        return 0.5


class Gestures:
    """Turns raw button down/up and wheel events into clicks, double-clicks, drags and scrolls. Pure logic (no
    Windows calls), so it is tested offline. feed() returns a list of actions:
        ("new", gesture)              a new timeline event
        ("upgrade", gesture)          the previous click became a double-click (same event, changed in place)
        ("scroll", gesture, merged)   a scroll; merged=True: add the notches to the previous scroll event
    A gesture is a dict: kind (click / double-click / drag / scroll), button, x, y, (x2, y2), w, app, injected,
    notches, direction."""

    def __init__(self, dbl_s: float = 0.5, dbl_px: int = 4):
        self.dbl_s, self.dbl_px = dbl_s, dbl_px
        self.down: dict[str, dict] = {}      # button -> its press
        self.last_click: dict | None = None
        self.last_scroll: dict | None = None

    def feed(self, r: dict) -> list[tuple]:
        k = r["kind"]
        if k == "down":
            self.down[r["button"]] = r
            return []
        if k == "up":
            d = self.down.pop(r["button"], None)
            if d is None:
                return []                    # pressed in the recorder itself or a private window
            g = {"button": d["button"], "x": d["x"], "y": d["y"], "w": d["w"], "app": d.get("app", ""),
                 "injected": d.get("injected", False)}
            if d.get("control"):
                g["control"] = d["control"]
            if max(abs(r["x"] - d["x"]), abs(r["y"] - d["y"])) > DRAG_PX:
                self.last_click = None
                return [("new", dict(g, kind="drag", x2=r["x"], y2=r["y"]))]
            lc = self.last_click
            if (lc and lc["kind"] == "click" and lc["button"] == g["button"] and d["w"] - lc["w"] <= self.dbl_s
                    and abs(lc["x"] - g["x"]) <= self.dbl_px and abs(lc["y"] - g["y"]) <= self.dbl_px):
                lc["kind"] = "double-click"
                self.last_click = None       # a third click starts a new click
                return [("upgrade", lc)]
            g["kind"] = "click"
            self.last_click = g
            return [("new", g)]
        if k == "wheel":
            notches = r["delta"] / WHEEL_DELTA
            direction = ("right" if notches > 0 else "left") if r.get("horizontal") else \
                ("up" if notches > 0 else "down")
            s = self.last_scroll
            if (s and s["direction"] == direction and s.get("app") == r.get("app")
                    and r["w"] - s["_last"] <= SCROLL_GAP_S and s["injected"] == r.get("injected", False)):
                s["notches"] += abs(notches)
                s["_last"] = r["w"]
                return [("scroll", s, True)]
            s = {"kind": "scroll", "direction": direction, "notches": abs(notches), "x": r["x"], "y": r["y"],
                 "w": r["w"], "_last": r["w"], "app": r.get("app", ""), "injected": r.get("injected", False)}
            self.last_scroll = s
            return [("scroll", s, False)]
        return []


def gesture_text(g: dict) -> str:
    if g["kind"] == "scroll":
        n = g["notches"]
        n_txt = f"{n:g}" if n != int(n) else str(int(n))
        return f"Scroll {g['direction']} ({n_txt} notch{'es' if n != 1 else ''})"
    b = g["button"]
    c = g.get("control") or {}
    on = f" on {c['type']} '{c['name']}'" if c.get("name") else ""
    if g["kind"] == "drag":
        return f"{b} drag ({g['x']}, {g['y']}) -> ({g['x2']}, {g['y2']}){on}"
    return f"{b} {'double-click' if g['kind'] == 'double-click' else 'click'}{on}"


# ================================================================ input hooks (own thread, only while recording)
LRESULT = ctypes.c_ssize_t
HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)


class MSLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [("pt", wintypes.POINT), ("mouseData", wintypes.DWORD), ("flags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [("vkCode", wintypes.DWORD), ("scanCode", wintypes.DWORD), ("flags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD]
user32.SetWindowsHookExW.restype = wintypes.HHOOK
user32.CallNextHookEx.argtypes = [wintypes.HHOOK, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
user32.CallNextHookEx.restype = LRESULT
user32.UnhookWindowsHookEx.argtypes = [wintypes.HHOOK]
user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
user32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
OWN_PID = os.getpid()
BUTTONS_DOWN = {0x201: "Left", 0x204: "Right", 0x207: "Middle", 0x20B: "X"}
BUTTONS_UP = {0x202: "Left", 0x205: "Right", 0x208: "Middle", 0x20C: "X"}
WHEELS = {0x20A: False, 0x20E: True}    # WM_MOUSEWHEEL, WM_MOUSEHWHEEL (horizontal)


class InputHooks(threading.Thread):
    """Low-level mouse and keyboard hooks; the keyboard hook also catches the recorder's hotkeys. Puts raw events on `out` as dicts with
    wall time `w`. The hook callbacks stay short; naming and privacy decisions happen here, merging in the UI."""

    def __init__(self, out: queue.Queue, blocked: list[re.Pattern], log_text: bool = False):
        super().__init__(daemon=True)
        self.out, self.blocked = out, blocked
        self.log_text = log_text          # translate typing keys to characters (only if the person switched it on)
        self.mods: set[str] = set()
        self.tid = 0
        self.ready = threading.Event()
        self.hotkeys_ok = False
        self._fg = (None, "", False, False)   # cache: (hwnd, exe, private?, the recorder's own window?)
        self._swallowed: set[int] = set()

    def _private(self, title: str) -> bool:
        return any(p.search(title or "") for p in self.blocked)

    def _foreground(self):
        hwnd = user32.GetForegroundWindow()
        if hwnd != self._fg[0]:
            exe, title, pid = window_info(hwnd)
            self._fg = (hwnd, exe, self._private(title), pid == OWN_PID)
        return self._fg[1], self._fg[2], self._fg[3]

    def run(self):
        self.tid = kernel32.GetCurrentThreadId()

        def on_mouse(code, wp, lp):
            if code == 0 and (wp in BUTTONS_DOWN or wp in BUTTONS_UP or wp in WHEELS):
                try:
                    s = MSLLHOOKSTRUCT.from_address(lp)
                    now = time.time()
                    if wp in BUTTONS_UP:          # where it is released does not matter: the press decides
                        self.out.put({"w": now, "kind": "up", "button": BUTTONS_UP[wp], "x": s.pt.x, "y": s.pt.y})
                        return user32.CallNextHookEx(None, code, wp, lp)
                    exe, title, pid = window_at(s.pt.x, s.pt.y)
                    if pid == OWN_PID:
                        pass                              # the recorder's own buttons
                    elif self._private(title):
                        self.out.put({"w": now, "kind": "private"})
                    elif wp in WHEELS:
                        delta = ctypes.c_short(s.mouseData >> 16).value
                        self.out.put({"w": now, "kind": "wheel", "delta": delta, "horizontal": WHEELS[wp],
                                      "x": s.pt.x, "y": s.pt.y, "app": exe, "injected": bool(s.flags & 1)})
                    else:
                        self.out.put({"w": now, "kind": "down", "button": BUTTONS_DOWN[wp], "x": s.pt.x,
                                      "y": s.pt.y, "app": exe, "injected": bool(s.flags & 1)})
                except Exception:  # noqa: BLE001  (a hook must never raise)
                    pass
            return user32.CallNextHookEx(None, code, wp, lp)

        def on_key(code, wp, lp):
            if code == 0:
                try:
                    s = KBDLLHOOKSTRUCT.from_address(lp)
                    vk, down = s.vkCode, wp in (0x100, 0x104)
                    if vk == MASK_VK:
                        pass                              # our own menu-mask key
                    elif vk in MODIFIERS:
                        (self.mods.add if down else self.mods.discard)(MODIFIERS[vk])
                    elif vk in self._swallowed and not down:
                        self._swallowed.discard(vk)
                        return 1                          # key-up of our hotkey: swallowed too
                    elif down:
                        mods = set(self.mods)
                        if mods >= {"Ctrl", "Alt"} and vk in OWN_HOTKEYS:
                            # the recorder's own hotkey: handled here and kept from other programs (even one
                            # that registered the same combination), and not part of the logged workflow
                            if vk not in self._swallowed:     # no auto-repeat
                                self._swallowed.add(vk)
                                self.out.put({"w": time.time(), "kind": "hotkey", "action": OWN_HOTKEYS[vk]})
                                # an unused key in between, so releasing Alt does not open the window's menu
                                user32.keybd_event(MASK_VK, 0, 0, 0)
                                user32.keybd_event(MASK_VK, 0, 2, 0)
                            return 1
                        else:
                            c = classify_key(vk, mods)
                            if c:
                                exe, private, own = self._foreground()
                                now = time.time()
                                if own:
                                    pass                  # typing in the recorder's own windows (name, viewer)
                                elif private:
                                    self.out.put({"w": now, "kind": "private"})
                                else:
                                    r = {"w": now, "kind": c[0], "label": c[1], "app": exe,
                                         "injected": bool(s.flags & 0x10)}
                                    if c[0] == "typing" and self.log_text:
                                        r["char"] = typed_char(vk, s.scanCode, "Shift" in mods,
                                                               bool(user32.GetKeyState(0x14) & 1),
                                                               foreground_layout())
                                    self.out.put(r)
                except Exception:  # noqa: BLE001
                    pass
            return user32.CallNextHookEx(None, code, wp, lp)

        self._mouse_cb, self._key_cb = HOOKPROC(on_mouse), HOOKPROC(on_key)   # keep references alive
        hm = user32.SetWindowsHookExW(14, self._mouse_cb, None, 0)   # WH_MOUSE_LL
        hk = user32.SetWindowsHookExW(13, self._key_cb, None, 0)     # WH_KEYBOARD_LL
        self.hotkeys_ok = bool(hk)
        self.ready.set()
        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:   # hooks are called from this loop
            pass
        if hm:
            user32.UnhookWindowsHookEx(hm)
        if hk:
            user32.UnhookWindowsHookEx(hk)

    def stop(self):
        if self.tid:
            user32.PostThreadMessageW(self.tid, 0x0012, 0, 0)   # WM_QUIT
        self.join(timeout=3)


# ================================================================ MCP audit log (read only)
SKIP_ARGS = {"window", "element_id", "expect_type", "expect_name", "hwnd"}


def mcp_client(label: str) -> str:
    return re.sub(r"\s*\[[0-9a-f]+\]$", "", label or "").strip()


def describe_mcp(rec: dict) -> str | None:
    """One caption line for an MCP audit record; None for records not worth showing."""
    tool, a, res = rec.get("tool", "?"), rec.get("args") or {}, rec.get("result", "ok")
    if tool == "auto_approved":
        return f"auto-approved: {(rec.get('desc') or a.get('tool', ''))[:90]}"
    if tool == "approval_requested":
        return f"asks your approval for {a.get('tool', '?')} (L3)"
    if tool == "approval_decided":
        return f"{a.get('tool', '?')} {res} by {rec.get('by', 'the person')}"
    if tool == "approved_action_run":
        return f"runs approved {a.get('tool', '?')}"
    if tool == "operating_mode":
        return f"operating mode set to {a.get('mode', '?')}"
    if tool == "auto_approve":
        return f"auto-approve {res}"
    if tool == "desktop_lease":
        return f"desktop control {res}"
    if tool.startswith("recorder_"):
        return None                                    # the recorder's own control calls (start, mark, view...)
    if tool in ("registry_reload", "http_request", "server_start", "kid_mode"):
        return f"{tool.replace('_', ' ')}: {res}"
    target = ""
    if a.get("expect_type") or a.get("expect_name"):
        target = f" {a.get('expect_type', '')} '{a.get('expect_name', '')}'".replace(" ''", "")
    rest = ", ".join(f"{k}={v}" for k, v in a.items() if k not in SKIP_ARGS and v not in (None, ""))
    line = f"{tool}{target}" + (f" ({rest[:70]})" if rest else "")
    if res == "refused":
        line += f" - REFUSED: {str(rec.get('reason', ''))[:80]}"
    elif res == "error":
        line += f" - error: {str(rec.get('reason', ''))[:80]}"
    elif res not in ("ok", ""):
        line += f" - {res}"
    return line


class AuditTail:
    """Reads new lines of the MCP server's actions-YYYYMMDD.jsonl from the moment recording starts."""

    def __init__(self):
        self.path, self.pos = None, 0
        self._open_today(at_end=True)

    def _today(self) -> Path:
        return mcp_data_dir() / "logs" / f"actions-{datetime.now():%Y%m%d}.jsonl"

    def _open_today(self, at_end: bool):
        self.path = self._today()
        self.pos = self.path.stat().st_size if (at_end and self.path.exists()) else 0

    def read(self) -> list[dict]:
        out = []
        if self._today() != self.path:          # midnight: finish the old file, then follow the new one
            out += self._read_from(self.path)
            self._open_today(at_end=False)
        out += self._read_from(self.path)
        return out

    def _read_from(self, path: Path) -> list[dict]:
        try:
            if not path.exists():
                return []
            with open(path, "rb") as f:
                f.seek(self.pos)
                data = f.read()
            end = data.rfind(b"\n")
            if end < 0:
                return []
            self.pos += end + 1
            recs = []
            for line in data[:end].splitlines():
                try:
                    recs.append(json.loads(line.decode("utf-8")))
                except Exception:  # noqa: BLE001
                    pass
            return recs
        except OSError:
            return []


def mcp_mode() -> str:
    """'supervisor until 17:22' style text from state/mode.json, or '' if there is no MCP server here."""
    try:
        d = json.loads((mcp_data_dir() / "state" / "mode.json").read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return ""
    mode, until = d.get("mode", "?"), d.get("until")
    if until and float(until) < time.time() and mode != "observer":
        return f"observer ({mode} expired)"
    return f"{mode}" + (f" until {datetime.fromtimestamp(float(until)):%a %H:%M}" if until else "")


# ================================================================ timeline (video time vs wall time)
class Timeline:
    """Recorded pieces as (wall start, wall end or None, video offset). Maps wall time to video time; None when
    the moment is not in the video (before start, during a pause)."""

    def __init__(self):
        self.pieces: list[list] = []

    def begin(self, w: float):
        self.pieces.append([w, None, self.duration(w)])

    def end(self, w: float):
        if self.pieces and self.pieces[-1][1] is None:
            self.pieces[-1][1] = w

    def duration(self, now: float | None = None) -> float:
        now = time.time() if now is None else now
        return sum((e if e is not None else now) - s for s, e, _ in self.pieces)

    def video_time(self, w: float) -> float | None:
        for s, e, off in self.pieces:
            if s <= w and (e is None or w <= e):
                return off + (w - s)
        return None


# ================================================================ outputs
def write_srt(events: list[dict], path: Path) -> None:
    cues = [e for e in events if e.get("caption")]
    lines = []
    for i, e in enumerate(cues, start=1):
        t0 = e["t"]
        t1 = t0 + e.get("dur", CAPTION_S)
        lines += [str(i), f"{fmt_srt(t0)} --> {fmt_srt(t1)}", e["caption"], ""]
    path.write_text("\n".join(lines), encoding="utf-8")


def write_chapters(events: list[dict], path: Path) -> bool:
    marks = [e for e in events if e["kind"] == "step"]
    if not marks:
        return False
    rows = [] if marks[0]["t"] < 1 else ["00:00 Start"]
    rows += [f"{fmt_clock(e['t'])} {e['text']}" for e in marks]
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")
    return True


def write_timeline(events: list[dict], meta: dict, path: Path) -> None:
    who_n = {}
    for e in events:
        who_n[(e["who"], e["kind"])] = who_n.get((e["who"], e["kind"]), 0) + 1
    mouse = ("click", "double-click", "drag")
    clicks_you = sum(v for (w, k), v in who_n.items() if w == "you" and k in mouse)
    clicks_agent = sum(v for (w, k), v in who_n.items() if w == "agent" and k in mouse)
    text_logged = any("typed" in e for e in events)
    agent_calls = sum(v for (w, k), v in who_n.items() if w == "agent" and k == "mcp")
    typed = sum(e.get("chars", 0) for e in events if e["kind"] == "typing")
    out = [f"# {meta['title']}", "",
           f"- Recorded: {meta['started']}  ·  length {fmt_clock(meta['duration'])}  ·  area {meta['area']}",
           f"- Video: `{meta['video']}`",
           f"- MCP operating mode at start: {meta['mode'] or 'no MCP server found'}"
           + (f"  ·  agent client(s): {', '.join(meta['clients'])}" if meta.get("clients") else ""),
           f"- Your clicks and drags: {clicks_you}  ·  your typed characters: {typed} "
           f"({'typed text logged' if text_logged else 'text not recorded'})  ·  "
           f"agent tool calls: {agent_calls}  ·  agent clicks: {clicks_agent}  ·  steps: "
           f"{sum(1 for e in events if e['kind'] == 'step')}", "",
           "| Time | Who | What | Program |", "|---|---|---|---|"]
    for e in events:
        text = e["text"].replace("|", "\\|")
        if e["kind"] == "step":
            text = f"**{text}**"
        out.append(f"| {fmt_clock(e['t'])} | {e['who']} | {text} | {e.get('app', '')} |")
    path.write_text("\n".join(out) + "\n", encoding="utf-8")


# ================================================================ on-screen pieces
class RegionPicker:
    """Dim all screens; the person drags a rectangle. Returns (x, y, w, h) in screen pixels, or None (Esc)."""

    def __init__(self, root: tk.Tk):
        self.result = None
        vx, vy, vw, vh = virtual_screen()
        self.vx, self.vy = vx, vy
        self.top = tk.Toplevel(root)
        self.top.overrideredirect(True)
        self.top.geometry(f"{vw}x{vh}+{vx}+{vy}")
        self.top.attributes("-topmost", True)
        self.top.attributes("-alpha", 0.3)
        self.c = tk.Canvas(self.top, bg="black", cursor="crosshair", highlightthickness=0)
        self.c.pack(fill="both", expand=True)
        self.c.create_text(-vx + primary_screen()[2] // 2, -vy + 60, fill="white", font=("Segoe UI", 20),
                           text="Drag over the area to record  -  Esc to cancel")
        self.rect, self.start = None, None
        self.c.bind("<ButtonPress-1>", self._down)
        self.c.bind("<B1-Motion>", self._move)
        self.c.bind("<ButtonRelease-1>", self._up)
        self.top.bind("<Escape>", lambda e: self.top.destroy())
        self.top.focus_force()
        self.top.grab_set()
        root.wait_window(self.top)

    def _down(self, e):
        self.start = (e.x, e.y)
        self.rect = self.c.create_rectangle(e.x, e.y, e.x, e.y, outline="red", width=3)

    def _move(self, e):
        if self.rect:
            self.c.coords(self.rect, *self.start, e.x, e.y)

    def _up(self, e):
        if not self.start:
            return
        x0, y0 = min(self.start[0], e.x), min(self.start[1], e.y)
        w, h = abs(e.x - self.start[0]), abs(e.y - self.start[1])
        if w >= 40 and h >= 40:
            self.result = (x0 + self.vx, y0 + self.vy, w, h)
        self.top.destroy()


class Frame:
    """Marks the recorded rectangle without being in it: thin red bars just outside it and, with dim=True, a
    click-through dark veil over the rest of the screen."""

    def __init__(self, root: tk.Tk, x, y, w, h, dim: bool = True):
        self.wins = []
        if dim:
            vx, vy, vw, vh = virtual_screen()
            right, bottom = vx + vw, vy + vh
            for g in ((vx, vy, vw, y - FRAME - vy), (vx, y + h + FRAME, vw, bottom - (y + h + FRAME)),
                      (vx, y - FRAME, x - FRAME - vx, h + 2 * FRAME),
                      (x + w + FRAME, y - FRAME, right - (x + w + FRAME), h + 2 * FRAME)):
                if g[2] > 0 and g[3] > 0:
                    self._bar(root, *g, "black", DIM_ALPHA)
        for g in ((x - FRAME, y - FRAME, w + 2 * FRAME, FRAME), (x - FRAME, y + h, w + 2 * FRAME, FRAME),
                  (x - FRAME, y, FRAME, h), (x + w, y, FRAME, h)):
            self._bar(root, *g, "red", 1.0)
        root.lift()

    def _bar(self, root, gx, gy, gw, gh, colour, alpha):
        b = tk.Toplevel(root)
        b.overrideredirect(True)
        b.attributes("-topmost", True)
        b.attributes("-alpha", alpha)
        b.configure(bg=colour)
        b.geometry(f"{gw}x{gh}+{gx}+{gy}")
        _click_through(b)
        self.wins.append(b)

    def destroy(self):
        for b in self.wins:
            b.destroy()


class Overlays:
    """Drawn INSIDE the recorded area, so they are in the video: click rings and a caption bar."""
    KEY = "#010203"   # transparent colour of the ring windows

    def __init__(self, root: tk.Tk, area, clicks: bool, captions: bool):
        self.root, self.area, self.clicks = root, area, clicks
        self.bar = None
        self.lines: dict[str, tuple[str, float]] = {}    # source -> (text, shown at)
        if captions:
            x, y, w, h = area
            bw, bh = max(200, w - 40), 58
            self.bar = tk.Toplevel(root)
            self.bar.overrideredirect(True)
            self.bar.attributes("-topmost", True)
            self.bar.attributes("-alpha", 0.82)
            self.bar.configure(bg="#202124")
            self.bar.geometry(f"{bw}x{bh}+{x + (w - bw) // 2}+{y + h - bh - 16}")
            self.label = tk.Label(self.bar, bg="#202124", fg="white", font=("Segoe UI", 12), anchor="w",
                                  justify="left", padx=10)
            self.label.pack(fill="both", expand=True)
            _click_through(self.bar)
            self.bar.withdraw()

    def ring(self, x, y, agent: bool):
        ax, ay, aw, ah = self.area
        if not self.clicks or not (ax <= x < ax + aw and ay <= y < ay + ah):
            return
        r = 22
        t = tk.Toplevel(self.root)
        t.overrideredirect(True)
        t.attributes("-topmost", True)
        t.attributes("-transparentcolor", self.KEY)
        t.configure(bg=self.KEY)
        t.geometry(f"{2 * r}x{2 * r}+{x - r}+{y - r}")
        c = tk.Canvas(t, width=2 * r, height=2 * r, bg=self.KEY, highlightthickness=0)
        c.pack()
        colour = "#1e88e5" if agent else "#e53935"
        oval = c.create_oval(4, 4, 2 * r - 4, 2 * r - 4, outline=colour, width=4)
        _click_through(t)

        def grow(step=0):
            if step >= 6:
                t.destroy()
                return
            d = 4 + step * 2
            c.coords(oval, 14 - d, 14 - d, 2 * r - 14 + d, 2 * r - 14 + d)
            t.after(70, grow, step + 1)
        grow()

    def say(self, source: str, text: str):
        if not self.bar:
            return
        self.lines[source] = (text, time.time())
        self._render()

    def _render(self):
        if not self.bar:
            return
        now = time.time()
        live = [(s, txt) for s, (txt, t0) in self.lines.items() if now - t0 < CAPTION_S]
        if not live:
            self.bar.withdraw()
            return
        order = {"step": 0, "you": 1, "agent": 2}
        live.sort(key=lambda p: order.get(p[0], 9))
        self.label.config(text="\n".join(f"{'You' if s == 'you' else 'Agent' if s == 'agent' else 'Step'}:  {txt}"
                                         for s, txt in live[:2]))
        self.bar.deiconify()
        self.bar.lift()

    def refresh(self):
        self._render()

    def destroy(self):
        if self.bar:
            self.bar.destroy()
            self.bar = None


# ================================================================ frames: grab, decode, play
PREVIEW_FPS = 5      # live preview stream from the recording ffmpeg (viewer)
PREVIEW_W = 640
PLAY_FPS = 10        # playback in the viewer


def read_ppm(f) -> bytes | None:
    """One binary PPM frame from an ffmpeg image2pipe stream; None at the end."""
    magic = f.readline()
    if not magic:
        return None
    dims = f.readline()
    maxv = f.readline()
    try:
        w, h = map(int, dims.split())
    except ValueError:
        return None
    data = f.read(w * h * 3)
    if len(data) < w * h * 3:
        return None
    return magic + dims + maxv + data


def _scale(max_w: int) -> list[str]:
    return ["-vf", f"scale='min({max_w},iw)':-2"] if max_w else []


def _run_ppm(cmd: list[str], timeout: float = 30) -> bytes:
    r = subprocess.run(cmd, capture_output=True, timeout=timeout, creationflags=NO_WINDOW)
    return r.stdout if r.stdout.startswith(b"P6") else b""


def grab_area(area, max_w: int = 0) -> bytes:
    """A picture of a screen area now (PPM). The recorder's own windows are not in it; overlays are."""
    x, y, w, h = area
    return _run_ppm([ffmpeg_exe(), "-hide_banner", "-loglevel", "quiet", "-f", "gdigrab", "-offset_x", str(x),
                     "-offset_y", str(y), "-video_size", f"{w}x{h}", "-draw_mouse", "1", "-i", "desktop",
                     "-frames:v", "1", *_scale(max_w), "-c:v", "ppm", "-f", "image2pipe", "pipe:1"])


def frame_at(path: Path, local_t: float, max_w: int = 0) -> bytes:
    """The frame at local_t seconds of a video file, also one still being written (fast seek 2 s before, then exact)."""
    pre = max(0.0, local_t - 2.0)
    return _run_ppm([ffmpeg_exe(), "-hide_banner", "-loglevel", "quiet", "-ss", f"{pre:.3f}", "-i", str(path),
                     "-ss", f"{local_t - pre:.3f}", "-frames:v", "1", *_scale(max_w), "-c:v", "ppm",
                     "-f", "image2pipe", "pipe:1"])


def find_segment(segs: list[tuple], t: float):
    """(path, offset, duration) holding video time t; t past the end -> None."""
    for path, off, dur in segs:
        if off <= t < off + dur:
            return path, off, dur
    return None


class FrameReader(threading.Thread):
    """Drains a pipe of PPM frames and keeps only the latest (so the recording ffmpeg never waits for it)."""

    def __init__(self, stream):
        super().__init__(daemon=True)
        self.stream, self.latest, self.seq = stream, None, 0

    def run(self):
        try:
            while True:
                fr = read_ppm(self.stream)
                if fr is None:
                    return
                self.latest, self.seq = fr, self.seq + 1
        except (OSError, ValueError):
            pass


class Player(threading.Thread):
    """Plays the recording from video time t0 at real speed into `latest`, across pieces, also while the recording
    goes on. Stops at the end of what has been recorded so far (reached_end) or when stop() is called."""

    def __init__(self, segments, t0: float, width: int = PREVIEW_W):
        super().__init__(daemon=True)
        self.segments, self.t, self.width = segments, max(0.0, t0), width
        self.latest, self.seq, self.reached_end = None, 0, False
        self._halt, self.proc = threading.Event(), None

    def run(self):
        t = self.t
        while not self._halt.is_set():
            segs = self.segments()
            seg = find_segment(segs, t)
            if seg is None:
                self.reached_end = True
                return
            path, off, dur = seg
            local = t - off
            pre = max(0.0, local - 2.0)
            cmd = [ffmpeg_exe(), "-hide_banner", "-loglevel", "quiet", "-ss", f"{pre:.3f}", "-i", str(path),
                   "-ss", f"{local - pre:.3f}", "-vf", f"fps={PLAY_FPS},scale='min({self.width},iw)':-2",
                   "-c:v", "ppm", "-f", "image2pipe", "pipe:1"]
            self.proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                         stderr=subprocess.DEVNULL, creationflags=NO_WINDOW)
            wall0, n = time.time(), 0
            while not self._halt.is_set():
                fr = read_ppm(self.proc.stdout)
                if fr is None:
                    break
                delay = wall0 + n / PLAY_FPS - time.time()
                if delay > 0:
                    self._halt.wait(delay)
                self.latest, self.seq = fr, self.seq + 1
                self.t = off + local + n / PLAY_FPS
                n += 1
            self._kill()
            t = off + local + n / PLAY_FPS
            is_last = (path, off) == (segs[-1][0], segs[-1][1])
            if is_last and t < off + dur - 0.3:
                self.reached_end = True       # caught up with a piece that is still being written
                return
            t = max(t, off + dur) + 0.001     # on to the next piece

    def _kill(self):
        if self.proc and self.proc.poll() is None:
            self.proc.kill()

    def stop(self):
        self._halt.set()
        self._kill()


# ================================================================ viewer: live view and playback
class Viewer:
    """Live view of the area (what is being recorded) and playback of the recording so far, while it goes on;
    after saving it plays the saved video. Double-click an event to jump to it. Hidden from the recording."""

    def __init__(self, rec: "Recorder"):
        self.rec = rec
        self.top = tk.Toplevel(rec.root)
        self.top.title(f"{APP} - live view and playback")
        self.top.protocol("WM_DELETE_WINDOW", self.close)
        self.img = tk.PhotoImage(width=PREVIEW_W, height=360)
        self.pic = tk.Label(self.top, image=self.img, bg="black")
        self.pic.pack(padx=6, pady=(6, 2))
        self.badge = tk.Label(self.top, text="", fg="white", bg="#c62828", font=("Segoe UI", 9, "bold"))
        self.badge.place(x=12, y=12)
        self.caption = tk.Label(self.top, text="", anchor="w", justify="left", font=("Segoe UI", 10), height=2)
        self.caption.pack(fill="x", padx=8)
        row = tk.Frame(self.top)
        row.pack(fill="x", padx=6, pady=2)
        self.b_live = tk.Button(row, text="Live", width=6, command=self.go_live)
        self.b_play = tk.Button(row, text="Play", width=6, command=self.toggle_play)
        self.b_live.pack(side="left")
        self.b_play.pack(side="left", padx=2)
        tk.Button(row, text="-10 s", command=lambda: self.seek(self.pos - 10)).pack(side="left")
        tk.Button(row, text="+10 s", command=lambda: self.seek(self.pos + 10)).pack(side="left", padx=2)
        self.scale = tk.Scale(row, from_=0, to=1, orient="horizontal", resolution=0.1, showvalue=False, length=300)
        self.scale.pack(side="left", padx=4, fill="x", expand=True)
        self.scale.bind("<ButtonPress-1>", lambda e: setattr(self, "dragging", True))
        self.scale.bind("<ButtonRelease-1>", self._released)
        self.clock = tk.Label(row, text="00:00 / 00:00", width=13)
        self.clock.pack(side="left")
        tk.Button(row, text="Open...", command=self.open_file).pack(side="left", padx=2)
        lf = tk.Frame(self.top)
        lf.pack(fill="both", expand=True, padx=6, pady=(2, 6))
        self.list = tk.Listbox(lf, height=9, font=("Consolas", 9), activestyle="none")
        sb = tk.Scrollbar(lf, command=self.list.yview)
        self.list.config(yscrollcommand=sb.set)
        self.list.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.list.bind("<Double-Button-1>", self._jump)
        self.mode = "live"               # live | play | paused
        self.pos = 0.0                   # playback position (video seconds)
        self.player: Player | None = None
        self.dragging = False
        self.shown = None                # identity of the frame on screen
        self.still = None                # PPM of a paused frame, filled by a worker thread
        self.snap = None                 # live snapshot when not recording
        self._snap_busy = False
        self._snap_t = 0.0
        self.listed = 0
        self.listed_for = None
        hide_from_capture(self.top)
        self.tick()

    # ---------------------------------------------------------------- state
    def duration(self) -> float:
        segs = self.rec.segments()
        return (segs[-1][1] + segs[-1][2]) if segs else 0.0

    def _show(self, ppm: bytes | None):
        if ppm and ppm is not self.shown:
            try:
                self.img.configure(data=ppm, format="PPM", width=0, height=0)
                self.shown = ppm
            except tk.TclError:
                pass

    def _stop_player(self):
        if self.player:
            self.player.stop()
            self.player = None

    def go_live(self):
        self._stop_player()
        self.mode = "live"

    def toggle_play(self):
        if self.mode == "play":
            self._stop_player()
            self.mode = "paused"
            return
        dur = self.duration()
        if dur <= 0:
            return
        start = self.pos if self.mode == "paused" and self.pos < dur - 0.5 else max(0.0, dur - 10)
        if self.mode == "paused" and self.pos >= dur - 0.5:
            start = 0.0
        self._play_from(start)

    def _play_from(self, t: float):
        self._stop_player()
        self.pos = t
        self.player = Player(self.rec.segments, t)
        self.player.start()
        self.mode = "play"

    def seek(self, t: float):
        dur = self.duration()
        if dur <= 0:
            return
        t = min(max(0.0, t), max(0.0, dur - 0.2))
        if self.mode == "play":
            self._play_from(t)
            return
        self._stop_player()
        self.mode, self.pos, self.still = "paused", t, None
        segs = self.rec.segments()

        def work():
            seg = find_segment(segs, t)
            if seg:
                self.still = frame_at(seg[0], t - seg[1], PREVIEW_W)
        threading.Thread(target=work, daemon=True).start()

    def _released(self, _e):
        self.dragging = False
        self.seek(float(self.scale.get()))

    def _jump(self, _e):
        sel = self.list.curselection()
        evs = self.rec.view_events()
        if sel and sel[0] < len(evs):
            self.seek(max(0.0, evs[sel[0]]["t"] - 1.0))

    def open_file(self):
        if self.rec.state != "idle":
            messagebox.showinfo(APP, "Stop the recording first to open another one.", parent=self.top)
            return
        f = filedialog.askopenfilename(parent=self.top, filetypes=[("Video", "*.mp4")],
                                       initialdir=str(self.rec.out_dir) if self.rec.out_dir.exists() else None)
        if f:
            self.rec.load_review(Path(f))
            self.go_live()
            self.seek(0)

    # ---------------------------------------------------------------- loop
    def tick(self):
        if not self.top.winfo_exists():
            return
        rec = self.rec
        dur = self.duration()
        if self.mode == "play" and self.player:
            self._show(self.player.latest)
            self.pos = self.player.t
            if self.player.reached_end:
                self._stop_player()
                self.mode = "live" if rec.state == "rec" else "paused"
        elif self.mode == "paused":
            self._show(self.still)
        else:   # live
            if rec.state == "rec" and rec.preview:
                self._show(rec.preview.latest)
            elif time.time() - self._snap_t > 1.0 and not self._snap_busy:
                self._snap_busy, self._snap_t = True, time.time()
                area = rec.area()

                def work():
                    try:
                        self.snap = grab_area(area, PREVIEW_W)
                    finally:
                        self._snap_busy = False
                threading.Thread(target=work, daemon=True).start()
            if rec.state != "rec":
                self._show(self.snap)
            self.pos = dur
        badge = {"live": "LIVE" + (" - REC" if rec.state == "rec" else " - PAUSED" if rec.state == "paused" else
                                   " - area preview"),
                 "play": "PLAYBACK", "paused": "PAUSED (playback)"}[self.mode]
        self.badge.config(text=f" {badge} ", bg="#c62828" if self.mode == "live" and rec.state == "rec" else "#455a64")
        self.b_play.config(text="Pause" if self.mode == "play" else "Play")
        self.b_live.config(relief="sunken" if self.mode == "live" else "raised")
        self.scale.config(to=max(dur, 0.1))
        if not self.dragging:
            self.scale.set(min(self.pos, dur))
        self.clock.config(text=f"{fmt_clock(self.pos)} / {fmt_clock(dur)}")
        # events list and captions
        evs = rec.view_events()
        if self.listed_for is not evs or len(evs) < self.listed:
            self.list.delete(0, "end")
            self.listed, self.listed_for = 0, evs
        for e in evs[self.listed:]:
            self.list.insert("end", f"{fmt_clock(e['t'])}  {e['who']:<5}  {e['text']}")
        if len(evs) > self.listed and self.mode == "live":
            self.list.see("end")
        self.listed = len(evs)
        now = [e.get("caption") or e["text"] for e in evs
               if self.pos - e.get("dur", CAPTION_S) <= e["t"] <= self.pos + 0.05]
        self.caption.config(text="\n".join(now[-2:]))
        self.top.after(100, self.tick)

    def close(self):
        self._stop_player()
        self.top.destroy()
        self.rec.viewer = None


# ================================================================ control channel (for AI agents via the MCP server)
CONTROL_FILE = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "WorkflowRecorder" / "control.json"


def read_control() -> dict | None:
    try:
        return json.loads(CONTROL_FILE.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None


def control_call(cmd: str, timeout: float = 10, **args):
    """Send one command to a running recorder (what the MCP server does). JSON reply, or bytes for 'frame'."""
    import urllib.request
    c = read_control()
    if not c:
        raise ConnectionError("the Workflow Recorder is not running")
    req = urllib.request.Request(f"http://127.0.0.1:{c['port']}/cmd", data=json.dumps({"cmd": cmd, **args}).encode(),
                                 headers={"X-Recorder-Token": c["token"], "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        body = r.read()
        return body if r.headers.get("Content-Type", "").startswith("image/") else json.loads(body)


class Control:
    """Local HTTP control (127.0.0.1 only, random port, a token in %LOCALAPPDATA%\\WorkflowRecorder\\control.json that
    only this Windows user can read). Commands run on the UI thread; frames are made on the request thread."""

    def __init__(self, rec: "Recorder"):
        import secrets
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        self.rec, self.token = rec, secrets.token_urlsafe(24)
        ctl = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code: int, body: bytes, ctype: str = "application/json"):
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                if self.path != "/cmd" or not secrets.compare_digest(self.headers.get("X-Recorder-Token", ""),
                                                                    ctl.token):
                    return self._send(403, b'{"error": "forbidden"}')
                try:
                    d = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
                    cmd = d.pop("cmd", "")
                    if cmd == "frame":
                        ppm = ctl.rec.frame_bytes(d.get("t"), int(d.get("max_width") or 0))
                        if not ppm:
                            return self._send(404, b'{"error": "no frame at that time"}')
                        return self._send(200, ppm, "image/x-portable-pixmap")
                    res = ctl.rec.call_ui(cmd, d)
                    return self._send(200, json.dumps(res, ensure_ascii=False, default=str).encode())
                except Exception as ex:  # noqa: BLE001
                    return self._send(500, json.dumps({"error": f"{type(ex).__name__}: {ex}"}).encode())

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        CONTROL_FILE.parent.mkdir(parents=True, exist_ok=True)
        CONTROL_FILE.write_text(json.dumps({"port": self.server.server_address[1], "token": self.token,
                                            "pid": OWN_PID, "started": datetime.now().isoformat()}), encoding="utf-8")

    def close(self):
        try:
            self.server.shutdown()
        except Exception:  # noqa: BLE001
            pass
        c = read_control()
        if c and c.get("pid") == OWN_PID:
            try:
                CONTROL_FILE.unlink()
            except OSError:
                pass


def other_instance() -> bool:
    try:
        return bool(control_call("status", timeout=2))
    except Exception:  # noqa: BLE001
        return False


# ================================================================ the recorder window
class Recorder:
    def __init__(self, control: bool = True):
        self.root = tk.Tk()
        self.root.title(APP)
        self.root.attributes("-topmost", True)
        self.root.resizable(False, False)
        self.region = None
        self.area_label, self.area_source = "main screen", "screen-default"
        self.out_dir = DEFAULT_DIR
        self.blocked = block_patterns()
        self.state = "idle"
        self.proc = None
        self.preview: FrameReader | None = None
        self.ff_log = None
        self.tmp = None
        self.pieces: list[Path] = []
        self.frame = self.overlays = self.hooks = self.audit = self.viewer = None
        self.timeline = Timeline()
        self.events: list[dict] = []
        self.raw: queue.Queue = queue.Queue()
        self.jobs: queue.Queue = queue.Queue()
        self.typing = None
        self.gestures = Gestures(double_click_s())
        self.scroll_event: dict | None = None
        self.last_private = 0.0
        self.clients: set[str] = set()
        self.last_saved: dict | None = None
        self.review: dict | None = None      # saved/opened recording shown in the viewer: {segments, events}
        self.log_input = True
        self.log_text = False
        self.started = datetime.now()
        self.mode_at_start = ""
        self.started_by = "person"

        pad = dict(padx=4, pady=3)
        r1 = tk.Frame(self.root)
        r1.pack(fill="x", **pad)
        self.b_region = tk.Button(r1, text="Select region", width=12, command=self.pick)
        self.b_start = tk.Button(r1, text="Start", width=8, bg="#c62828", fg="white", command=self.start)
        self.b_pause = tk.Button(r1, text="Pause", width=8, state="disabled", command=self.pause)
        self.b_mark = tk.Button(r1, text="Mark step", width=9, state="disabled", command=self.mark)
        self.b_stop = tk.Button(r1, text="Stop", width=8, state="disabled", command=self.stop)
        self.b_view = tk.Button(r1, text="Viewer", width=8, command=self.toggle_viewer)
        for b in (self.b_region, self.b_start, self.b_pause, self.b_mark, self.b_stop, self.b_view):
            b.pack(side="left", padx=2)

        r2 = tk.Frame(self.root)
        r2.pack(fill="x", **pad)
        tk.Label(r2, text="Name").pack(side="left")
        self.title = tk.StringVar(value="workflow")
        tk.Entry(r2, textvariable=self.title, width=28).pack(side="left", padx=3)
        tk.Label(r2, text="Next step").pack(side="left", padx=(8, 0))
        self.step_label = tk.StringVar()
        tk.Entry(r2, textvariable=self.step_label, width=22).pack(side="left", padx=3)
        tk.Button(r2, text="Folder...", command=self.choose_dir).pack(side="left", padx=4)

        r3 = tk.Frame(self.root)
        r3.pack(fill="x", **pad)
        self.opt = {k: tk.BooleanVar(value=v) for k, v in
                    (("dim", True), ("clicks", True), ("captions", True), ("input", True), ("mcp", True),
                     ("countdown", True), ("text", False))}
        for k, text in (("input", "Log clicks & keys"), ("text", "Log typed text"), ("mcp", "Log MCP agent"),
                        ("clicks", "Show clicks"), ("captions", "Show captions"), ("dim", "Dim outside"),
                        ("countdown", "3-s countdown")):
            tk.Checkbutton(r3, text=text, variable=self.opt[k]).pack(side="left")

        r4 = tk.Frame(self.root)
        r4.pack(fill="x", **pad)
        self.status = tk.Label(r4, anchor="w", width=70, justify="left")
        self.status.pack(side="left")
        self.b_open = tk.Button(r4, text="Play", state="disabled", command=self.open_video)
        self.b_folder = tk.Button(r4, text="Show folder", state="disabled", command=self.open_folder)
        self.b_folder.pack(side="right", padx=2)
        self.b_open.pack(side="right", padx=2)
        self.mcp_label = tk.Label(self.root, anchor="w", fg="#555")
        self.mcp_label.pack(fill="x", padx=8, pady=(0, 4))

        self.control = Control(self) if control else None
        self.show(f"Ready. Area: main screen. Folder: {self.out_dir}")
        self.root.protocol("WM_DELETE_WINDOW", self.quit)
        hide_from_capture(self.root)
        self.tick()
        self.poll()

    # ---------------------------------------------------------------- helpers
    def show(self, text):
        self.status.config(text=text)

    def area(self):
        x, y, w, h = self.region or primary_screen()
        return x, y, w - w % 2, h - h % 2          # H.264 needs even sizes

    def set_buttons(self):
        s = self.state
        idle, busy = s == "idle", s in ("rec", "paused")
        for b in (self.b_region, self.b_start):
            b.config(state="normal" if idle else "disabled")
        self.b_pause.config(state="normal" if busy else "disabled", text="Resume" if s == "paused" else "Pause")
        self.b_mark.config(state="normal" if s == "rec" else "disabled")
        self.b_stop.config(state="normal" if busy else "disabled")

    def tick(self):
        if self.state == "rec":
            x, y, w, h = self.area()
            self.show(f"REC {fmt_clock(self.timeline.duration())}  -  {w}x{h}  -  {len(self.events)} events   "
                      "(Ctrl+Alt+P pause, Ctrl+Alt+M step, Ctrl+Alt+S stop)")
        mode = mcp_mode()
        self.mcp_label.config(text=f"MCP: {mode}" if mode else "MCP: no server data found (agent log off)")
        self.root.after(500, self.tick)

    def add(self, w: float, who: str, kind: str, text: str, caption: str | None = None, **extra) -> dict | None:
        t = self.timeline.video_time(w)
        if t is None:
            return None
        e = {"t": round(t, 2), "ts": datetime.fromtimestamp(w).isoformat(timespec="milliseconds"), "who": who,
             "kind": kind, "text": text, **extra}
        if caption:
            e["caption"] = caption
        self.events.append(e)
        return e

    def segments(self) -> list[tuple]:
        """(path, video offset, duration) of what can be played: the pieces of the running recording, else the
        saved / opened recording."""
        if self.state in ("rec", "paused") and self.pieces:
            now = time.time()
            return [(p, off, (e if e is not None else now) - s)
                    for p, (s, e, off) in zip(list(self.pieces), [list(x) for x in self.timeline.pieces])]
        if self.review:
            return self.review["segments"]
        return []

    def view_events(self) -> list[dict]:
        if self.state in ("rec", "paused") or not self.review:
            return self.events
        return self.review["events"]

    def frame_bytes(self, t, max_w: int = 0) -> bytes:
        """PPM: the area now (t None or < 0), else the recording at video time t (clamped to what exists)."""
        if t is None or float(t) < 0:
            return grab_area(self.area(), max_w)
        segs = self.segments()
        if not segs:
            return b""
        end = segs[-1][1] + segs[-1][2]
        t = min(max(0.0, float(t)), max(0.0, end - 0.4))
        seg = find_segment(segs, t) or segs[-1]
        local = min(max(0.0, t - seg[1]), max(0.0, seg[2] - 0.4))
        for back in (0.0, 1.0, 2.5):          # the newest second of a growing piece may not be on disk yet
            ppm = frame_at(seg[0], max(0.0, local - back), max_w)
            if ppm:
                return ppm
        return b""

    def load_review(self, video: Path, events: list[dict] | None = None, duration: float | None = None):
        ev_file = video.with_name(video.stem + ".events.jsonl")
        if events is None:
            events = []
            if ev_file.exists():
                for line in ev_file.read_text(encoding="utf-8").splitlines():
                    d = json.loads(line)
                    if "meta" in d:
                        duration = duration or d["meta"].get("duration")
                    else:
                        events.append(d)
        if not duration:
            probe = Path(ffmpeg_exe()).with_name("ffprobe.exe")
            r = subprocess.run([str(probe), "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0",
                                str(video)], capture_output=True, text=True, creationflags=NO_WINDOW)
            duration = float(r.stdout.strip() or 0)
        self.review = {"segments": [(video, 0.0, float(duration))], "events": events, "video": str(video)}

    def toggle_viewer(self):
        if self.viewer:
            self.viewer.close()
        else:
            self.viewer = Viewer(self)

    # ---------------------------------------------------------------- agent commands (run on the UI thread)
    def call_ui(self, cmd: str, args: dict, timeout: float = 90):
        box: dict = {}
        done = threading.Event()
        self.jobs.put((cmd, args, box, done))
        if not done.wait(timeout):
            raise TimeoutError(f"the recorder did not finish '{cmd}' in {timeout:.0f} s")
        if "error" in box:
            raise RuntimeError(box["error"])
        return box["result"]

    def _status(self) -> dict:
        x, y, w, h = self.area()
        return {"state": self.state, "area": {"x": x, "y": y, "w": w, "h": h, "label": self.area_label,
                                              "source": self.area_source},
                "name": self.title.get(), "duration": round(self.timeline.duration(), 1) if self.state != "idle"
                else (self.review["segments"][0][2] if self.review else 0),
                "events": len(self.view_events()), "started_by": self.started_by,
                "hotkeys": bool(self.hooks and self.hooks.hotkeys_ok), "folder": str(self.out_dir),
                "viewer_open": bool(self.viewer), "log_text": bool(self.opt["text"].get()), "last_saved": self.last_saved,
                "reviewing": self.review.get("video") if self.review and self.state == "idle" else None}

    def _do(self, cmd: str, a: dict):
        if cmd == "status":
            return self._status()
        if cmd == "set_area":
            if self.state != "idle":
                raise RuntimeError("stop the recording before changing the area")
            x, y, w, h = (int(a[k]) for k in ("x", "y", "w", "h"))
            vx, vy, vw, vh = virtual_screen()
            x0, y0, x1, y1 = max(x, vx), max(y, vy), min(x + w, vx + vw), min(y + h, vy + vh)
            if x1 - x0 < 40 or y1 - y0 < 40:
                raise ValueError(f"the area {w}x{h} at ({x}, {y}) is off screen or smaller than 40x40")
            self.region = (x0, y0, x1 - x0, y1 - y0)
            self.area_label, self.area_source = str(a.get("label") or "area set by the agent"), str(
                a.get("source") or "mcp")
            self.show(f"Area: {self.area_label} - {x1 - x0}x{y1 - y0} at ({x0}, {y0}).")
            return self._status()
        if cmd == "start":
            if self.state != "idle":
                raise RuntimeError(f"already {self.state}")
            if a.get("name"):
                self.title.set(str(a["name"]))
            for k in ("dim", "clicks", "captions", "input", "mcp", "countdown", "text"):
                if k in a and a[k] is not None:
                    self.opt[k].set(bool(a[k]))
            self.started_by = str(a.get("by") or "agent")
            self.start(popup=False)
            return self._status()
        if cmd == "pause":
            if self.state == "rec":
                self.pause()
            return self._status()
        if cmd == "resume":
            if self.state == "paused":
                self.pause()
            return self._status()
        if cmd == "mark":
            if self.state != "rec":
                raise RuntimeError("marks are only possible while recording")
            if a.get("label"):
                self.step_label.set(str(a["label"]))
            self.mark()
            return self._status()
        if cmd == "stop":
            if self.state not in ("rec", "paused"):
                raise RuntimeError("not recording")
            self.stop(popup=False)
            return self._status()
        if cmd == "events":
            evs = self.view_events()
            since, limit = int(a.get("since") or 0), int(a.get("limit") or 200)
            who = a.get("who") or ""
            sel = [dict(e, i=i) for i, e in enumerate(evs) if i >= since and (not who or e["who"] == who)]
            return {"count": len(evs), "events": sel[:limit]}
        if cmd == "viewer":
            if bool(a.get("show", True)) != bool(self.viewer):
                self.toggle_viewer()
            return self._status()
        raise ValueError(f"unknown command {cmd!r}")

    # ---------------------------------------------------------------- event intake (UI thread)
    def poll(self):
        try:
            while True:
                cmd, args, box, done = self.jobs.get_nowait()
                try:
                    box["result"] = self._do(cmd, args)
                except Exception as ex:  # noqa: BLE001
                    box["error"] = f"{type(ex).__name__}: {ex}"
                done.set()
        except queue.Empty:
            pass
        try:
            while True:
                self.on_raw(self.raw.get_nowait())
        except queue.Empty:
            pass
        if self.typing and time.time() - self.typing["_last"] > TYPING_GAP_S:
            self.close_typing()
        if self.audit and self.state in ("rec", "paused"):
            for rec in self.audit.read():
                self.on_mcp(rec)
        if self.overlays:
            self.overlays.refresh()
        self.root.after(50, self.poll)

    def on_raw(self, r: dict):
        k, w = r["kind"], r["w"]
        if k == "hotkey":
            {"pause": self.pause, "mark": self.mark, "stop": self.stop}[r["action"]]()
            return
        if self.state != "rec":
            return
        if k in ("down", "up", "wheel"):
            self.on_mouse(r)
            return
        if not self.log_input:
            return
        if k == "private":
            if w - self.last_private > 10:
                self.last_private = w
                self.add(w, "you", "private", "input in a private window (not recorded)")
            return
        agent = r.get("injected") and mcp_acting(w)
        who = "agent" if agent else "you"
        if k == "typing":
            ch = r.get("char")
            if self.typing and self.typing["who"] == who and self.typing.get("app") == r.get("app"):
                self.typing["chars"] += 1
                self.typing["_last"] = w
            else:
                self.close_typing()
                e = self.add(w, who, "typing", "", app=r.get("app", ""), chars=1)
                if e:
                    e["_last"] = w
                    # typed text only if switched on, and never in a password field (checked per burst)
                    e["_text"] = "" if ch is not None and not focus_is_password() else None
                    self.typing = e
            if self.typing and self.typing.get("_text") is not None and ch:
                self.typing["_text"] = apply_typed(self.typing["_text"], ch)
            if self.overlays and self.typing:
                t = self.typing.get("_text")
                self.overlays.say(who, f"typing: {t[-40:]}" if t else
                                  f"typing ({self.typing['chars']} characters)")
            return
        self.close_typing()
        if k in ("shortcut", "key"):
            e = self.add(w, who, k, r["label"], caption=f"[{who}] {r['label']}", app=r.get("app", ""))
            if e and self.overlays:
                self.overlays.say(who, r["label"])

    def on_mouse(self, r: dict):
        """Button presses, releases and wheel notches -> click / double-click / drag / scroll events."""
        if r["kind"] == "down" and self.overlays:       # the ring shows at once, also when input is not logged
            self.overlays.ring(r["x"], r["y"], bool(r.get("injected") and mcp_acting(r["w"])))
        if r["kind"] == "down" and self.log_input:      # what was pressed, while the UI still shows it
            c = control_at(r["x"], r["y"])
            if c:
                r["control"] = c
        for act in self.gestures.feed(r):
            g = act[1]
            who = "agent" if g.get("injected") and mcp_acting(g["w"]) else "you"
            text = gesture_text(g)
            caption = f"[{who}] {text}" + (f" in {g['app']}" if g.get("app") else "")
            if not self.log_input:
                continue
            if act[0] == "upgrade":                     # the click just logged was the first of a double-click
                e = g.get("_event")
                if e:
                    e.update(kind="double-click", text=text, caption=caption)
            elif act[0] == "scroll" and act[2] and self.scroll_event:
                self.scroll_event.update(text=text, caption=caption, notches=g["notches"])
            else:
                self.close_typing()
                extra = {"x": g["x"], "y": g["y"]}
                if g["kind"] == "drag":
                    extra.update(x2=g["x2"], y2=g["y2"])
                if g["kind"] == "scroll":
                    extra["notches"] = g["notches"]
                if g.get("control"):
                    extra["control"] = g["control"]
                e = self.add(g["w"], who, g["kind"], text, caption=caption, app=g.get("app", ""), **extra)
                g["_event"] = e
                if g["kind"] == "scroll":
                    self.scroll_event = e
            if self.overlays:
                self.overlays.say(who, text)

    def close_typing(self):
        e, self.typing = self.typing, None
        if not e:
            return
        last = e.pop("_last")
        n = e["chars"]
        typed = e.pop("_text", None)
        if typed:
            e["typed"] = typed
            e["text"] = f'typed "{typed}"'
        else:
            e["text"] = f"typed {n} character{'s' if n != 1 else ''}"
        e["caption"] = f"[{e['who']}] {e['text']}"
        t_end = self.timeline.video_time(last)
        e["dur"] = max(CAPTION_S, (t_end - e["t"] + 1.0) if t_end is not None else CAPTION_S)

    def on_mcp(self, rec: dict):
        text = describe_mcp(rec)
        if not text:
            return
        try:
            w = datetime.fromisoformat(rec["ts"]).timestamp()
        except Exception:  # noqa: BLE001
            w = time.time()
        if rec.get("client"):
            self.clients.add(mcp_client(rec["client"]))
        a = rec.get("args") or {}
        extra = {}
        if a.get("expect_type") or a.get("expect_name"):   # the control the agent acted on (for the digital twin)
            extra["control"] = {"type": a.get("expect_type", ""), "name": a.get("expect_name", "")}
        e = self.add(w, "agent", "mcp", text, caption=f"[agent] {text}", tool=rec.get("tool"),
                     result=rec.get("result"), client=mcp_client(rec.get("client", "")), **extra)
        if e and self.overlays:
            self.overlays.say("agent", text)

    # ---------------------------------------------------------------- actions
    def pick(self):
        self.root.withdraw()
        time.sleep(0.2)
        r = RegionPicker(self.root).result
        self.root.deiconify()
        if r:
            self.region = r
            self.area_label, self.area_source = "selected by the person", "person"
            self.show(f"Area: {r[2]}x{r[3]} at ({r[0]}, {r[1]}). Press Start.")

    def choose_dir(self):
        d = filedialog.askdirectory(initialdir=str(self.out_dir) if self.out_dir.exists() else None)
        if d:
            self.out_dir = Path(d)
            self.show("Folder: " + d)

    def start(self, popup: bool = True):
        try:
            ffmpeg_exe()
        except FileNotFoundError as ex:
            if popup:
                messagebox.showerror(APP, str(ex))
                return
            raise
        if popup:
            self.started_by = "person"
        self.state = "starting"
        self.set_buttons()
        if self.opt["countdown"].get():
            self.countdown(3)
        else:
            self._really_start()

    def countdown(self, n: int):
        x, y, w, h = self.area()
        t = tk.Toplevel(self.root)
        t.overrideredirect(True)
        t.attributes("-topmost", True)
        t.attributes("-alpha", 0.8)
        t.configure(bg="#202124")
        t.geometry(f"160x160+{x + w // 2 - 80}+{y + h // 2 - 80}")
        lab = tk.Label(t, text="", fg="white", bg="#202124", font=("Segoe UI", 64, "bold"))
        lab.pack(expand=True, fill="both")
        _click_through(t)

        def step(k):
            if k == 0:
                t.destroy()
                self.root.after(150, self._really_start)    # the number is gone before the first frame
                return
            lab.config(text=str(k))
            self.root.after(1000, step, k - 1)
        step(n)

    def _really_start(self):
        self.tmp = tempfile.mkdtemp(prefix="workflow-rec-")
        self.pieces = []
        self.events, self.timeline, self.typing, self.clients = [], Timeline(), None, set()
        self.gestures, self.scroll_event = Gestures(double_click_s()), None
        self.review = None
        self.started = datetime.now()
        self.mode_at_start = mcp_mode()
        x, y, w, h = self.area()
        self.frame = Frame(self.root, x, y, w, h, dim=self.opt["dim"].get())
        self.overlays = Overlays(self.root, (x, y, w, h), self.opt["clicks"].get(), self.opt["captions"].get())
        self.raw = queue.Queue()
        self.log_input = self.opt["input"].get()
        self.log_text = self.log_input and self.opt["text"].get()
        self.hooks = InputHooks(self.raw, self.blocked, self.log_text)   # always: it also carries the hotkeys
        self.hooks.start()
        self.hooks.ready.wait(2)
        self.audit = AuditTail() if self.opt["mcp"].get() else None
        self._start_piece()
        self.state = "rec"
        self.set_buttons()
        if self.mode_at_start:
            self.add(time.time(), "agent", "mode", f"MCP operating mode: {self.mode_at_start}")
        if not self.hooks.hotkeys_ok:
            self.show("Recording. (Input hooks could not start: no hotkeys or input log; use the buttons.)")

    def _start_piece(self):
        """One piece = one ffmpeg: H.264 in MPEG-TS (playable while it grows) plus a small PPM preview stream."""
        x, y, w, h = self.area()
        n = len(self.pieces)
        piece = Path(self.tmp) / f"piece_{n:03d}.ts"
        cmd = [ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-f", "gdigrab", "-framerate", str(FPS),
               "-offset_x", str(x), "-offset_y", str(y), "-video_size", f"{w}x{h}", "-draw_mouse", "1",
               "-i", "desktop",
               "-map", "0:v", "-c:v", "libx264", "-preset", "veryfast", "-tune", "zerolatency", "-crf", "23",
               "-pix_fmt", "yuv420p", "-g", str(FPS), "-flush_packets", "1", "-f", "mpegts", str(piece),
               "-map", "0:v", "-vf", f"fps={PREVIEW_FPS},scale='min({PREVIEW_W},iw)':-2", "-c:v", "ppm",
               "-f", "image2pipe", "pipe:1"]
        self.ff_log = open(Path(self.tmp) / f"ffmpeg_{n:03d}.log", "wb")
        self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.ff_log,
                                     creationflags=NO_WINDOW)
        self.preview = FrameReader(self.proc.stdout)
        self.preview.start()
        self.pieces.append(piece)
        self.timeline.begin(time.time())

    def _end_piece(self):
        if not self.proc:
            return
        self.timeline.end(time.time())
        try:
            self.proc.stdin.write(b"q")                  # 'q' = finish the file cleanly
            self.proc.stdin.flush()
            self.proc.stdin.close()
        except OSError:
            pass
        try:
            self.proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            self.proc.kill()
        if self.preview:
            self.preview.join(timeout=2)
        if self.ff_log:
            self.ff_log.close()
            self.ff_log = None
        self.proc = None

    def pause(self):
        if self.state == "rec":
            self.close_typing()
            self._end_piece()
            self.state = "paused"
            self.show(f"PAUSED at {fmt_clock(self.timeline.duration())} - Resume (Ctrl+Alt+P) or Stop")
        elif self.state == "paused":
            self._start_piece()
            self.state = "rec"
        self.set_buttons()

    def mark(self):
        if self.state != "rec":
            return
        n = sum(1 for e in self.events if e["kind"] == "step") + 1
        label = self.step_label.get().strip() or f"Step {n}"
        self.step_label.set("")
        self.add(time.time(), "step", "step", label, caption=f"Step: {label}", dur=3.5)
        if self.overlays:
            self.overlays.say("step", label)

    def stop(self, popup: bool = True):
        if self.state not in ("rec", "paused"):
            return
        self.close_typing()
        if self.audit:                                   # the last agent lines written before the stop
            time.sleep(0.3)
            for rec in self.audit.read():
                self.on_mcp(rec)
        self._end_piece()
        if self.hooks:
            self.hooks.stop()
        self.hooks = None
        for thing in (self.frame, self.overlays):
            if thing:
                thing.destroy()
        self.frame = self.overlays = self.audit = None
        self.preview = None
        self.state = "idle"
        self.set_buttons()
        err = self.save()
        if err:
            if popup:
                messagebox.showerror(APP, err)
            else:
                raise RuntimeError(err)

    def save(self) -> str | None:
        """Join the pieces and write the outputs; returns an error text or None."""
        pieces = [p for p in self.pieces if p.exists() and p.stat().st_size > 0]
        if not pieces:
            self.show("Nothing recorded.")
            return "nothing was recorded"
        self.events.sort(key=lambda e: e["t"])
        base = f"{self.started:%Y-%m-%d_%H%M}_{safe_name(self.title.get())}"
        folder = self.out_dir / base
        n = 1
        while folder.exists():                            # never overwrite
            folder = self.out_dir / f"{base}_{n}"
            n += 1
        try:
            folder.mkdir(parents=True)
        except OSError as ex:
            self.show(f"Could not create {folder}; pieces kept in {self.tmp}")
            return f"could not create {folder}: {ex}; the pieces are kept in {self.tmp}"
        video = folder / f"{base}.mp4"
        lst = Path(self.tmp) / "pieces.txt"
        lst.write_text("".join(f"file '{p.as_posix()}'\n" for p in pieces), encoding="utf-8")
        r = subprocess.run([ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-f", "concat", "-safe", "0",
                            "-i", str(lst), "-c", "copy", "-movflags", "+faststart", "-n", str(video)],
                           capture_output=True, creationflags=NO_WINDOW)
        if r.returncode != 0 or not video.exists():
            self.show(f"Joining failed; pieces kept in {self.tmp}")
            return f"joining failed ({r.stderr.decode(errors='replace')[-300:]}); the pieces are kept in {self.tmp}"
        dur = self.timeline.duration()
        x, y, w, h = self.area()
        meta = {"title": self.title.get().strip() or "workflow", "started": f"{self.started:%Y-%m-%d %H:%M}",
                "duration": dur, "area": f"{w}x{h} at ({x}, {y})", "area_label": self.area_label,
                "started_by": self.started_by, "video": video.name, "mode": self.mode_at_start,
                "clients": sorted(c for c in self.clients if c)}
        files = {"video": str(video)}
        with open(folder / f"{base}.events.jsonl", "w", encoding="utf-8") as f:
            f.write(json.dumps({"meta": meta}, ensure_ascii=False) + "\n")
            for e in self.events:
                f.write(json.dumps(e, ensure_ascii=False) + "\n")
        files["events"] = str(folder / f"{base}.events.jsonl")
        write_srt(self.events, folder / f"{base}.srt")
        files["captions"] = str(folder / f"{base}.srt")
        write_timeline(self.events, meta, folder / f"{base}.timeline.md")
        files["timeline"] = str(folder / f"{base}.timeline.md")
        if write_chapters(self.events, folder / f"{base}.chapters.txt"):
            files["chapters"] = str(folder / f"{base}.chapters.txt")
        shutil.rmtree(self.tmp, ignore_errors=True)       # our own temporary pieces
        self.last_saved = {"folder": str(folder), "duration": round(dur, 1), "events": len(self.events), **files}
        self.review = {"segments": [(video, 0.0, dur)], "events": list(self.events), "video": str(video)}
        self.b_open.config(state="normal")
        self.b_folder.config(state="normal")
        self.show(f"Saved {video.name} ({fmt_clock(dur)}, {len(self.events)} events) in {folder.parent}")
        return None

    def open_video(self):
        if self.last_saved and Path(self.last_saved["video"]).exists():
            os.startfile(self.last_saved["video"])

    def open_folder(self):
        if self.last_saved and Path(self.last_saved["video"]).exists():
            subprocess.Popen(["explorer", "/select,", self.last_saved["video"]])

    def quit(self):
        if self.state in ("rec", "paused"):
            if not messagebox.askyesno(APP, "A recording is in progress. Stop and save it first?"):
                return
            self.stop()
        if self.viewer:
            self.viewer.close()
        if self.control:
            self.control.close()
        self.root.destroy()


if __name__ == "__main__":
    if other_instance():
        r = tk.Tk()
        r.withdraw()
        messagebox.showinfo(APP, "The Workflow Recorder is already running (look for its window).")
    else:
        Recorder().root.mainloop()
