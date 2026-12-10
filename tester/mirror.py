"""Live mirror: what the MCP sees right now, so the person can confirm it at a glance.

A background thread (never the Tk thread) follows the app in front, captures its allowed windows (PrintWindow) IN
MEMORY ONLY (nothing is written to disk), and reads the control under the mouse pointer with its safety level. The Tk side only draws the latest snapshot.
"""
from __future__ import annotations

import threading
import time

from PIL import Image

from personal_mcp import desktop, safety, single
from personal_mcp.policy import Policy

THUMB_W = 900  # in-memory picture width cap
SHELL_CLASSES = {"Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd"}  # desktop and taskbar: not drawn


class MirrorFeed:
    def __init__(self, period_s: float = 1.2):
        self.period_s = period_s
        self.latest: dict | None = None
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.last_pid: int | None = None
        self.last_pointed: dict | None = None  # the last control pointed at outside the Tester
        self.thread = threading.Thread(target=self._loop, daemon=True, name="mirror")

    def start(self):
        self.thread.start()

    def snapshot(self) -> dict | None:
        with self.lock:
            return self.latest

    def _loop(self):
        desktop.thread_init()
        while not self.stop.is_set():
            t0 = time.time()
            try:
                snap = self._read()
            except Exception as ex:  # noqa: BLE001  (keep running; show the error)
                snap = {"error": f"{type(ex).__name__}: {ex}", "t": time.time()}
            with self.lock:
                self.latest = snap
            self.stop.wait(max(0.2, self.period_s - (time.time() - t0)))

    def _read(self) -> dict:
        policy = Policy()  # re-read the registry each round: a person's edit shows at once
        own = single.own_pids()
        fg = desktop.foreground()
        if fg is not None and fg.pid not in own and fg.cls not in SHELL_CLASSES:
            self.last_pid = fg.pid
        tops = desktop.top_windows()  # front to back
        if self.last_pid is None:  # the Tester itself is in front: start with the frontmost allowed window
            first = next((w for w in tops if w.pid not in own and policy.tier_for(w.process, w.cls, w.title, w.pid)
                          != "blocked"), None)
            self.last_pid = first.pid if first else None
        snap: dict = {"t": time.time(), "windows": [], "app": None, "pointed": None}
        if self.last_pid is None:
            return snap
        wins = [w for w in tops if w.pid == self.last_pid and w.cls not in SHELL_CLASSES]
        if not wins:
            return snap
        proc = wins[0].process
        app = policy.app_for(proc)
        snap["app"] = {"process": proc, "name": app.name if app else proc, "registered": app is not None,
                       "tier": app.tier if app else "blocked"}
        for w in reversed(wins[:8]):  # back to front, so the window in front is drawn last
            tier = policy.tier_for(w.process, w.cls, w.title, w.pid)
            item = {"hwnd": w.hwnd, "title": w.title, "rect": w.rect, "tier": tier, "minimized": w.minimized,
                    "busy": desktop.is_busy(w.hwnd), "image": None,
                    "blocked_why": None if tier != "blocked" else (
                        "privacy title rule" if app and policy.title_blocked(w.title) else "not allowed")}
            if tier != "blocked" and not w.minimized and not item["busy"]:
                try:
                    img = desktop.capture_window(w.hwnd)
                    if img.width > THUMB_W:
                        img = img.resize((THUMB_W, round(img.height * THUMB_W / img.width)), Image.BILINEAR)
                    item["image"] = img
                except Exception:  # noqa: BLE001
                    pass
            snap["windows"].append(item)
        snap["pointed"] = self._pointed(policy, own)
        return snap

    def _pointed(self, policy: Policy, own: set[int]) -> dict | None:
        """The control under the mouse pointer and its level (only in allowed windows)."""
        x, y = desktop.cursor_pos()
        top = desktop.top_window_at(x, y)
        if not top:
            return self.last_pointed
        try:
            tw = desktop.win_info(top)
        except Exception:  # noqa: BLE001
            return self.last_pointed
        if tw.pid in own:
            return self.last_pointed  # the mouse is on the Tester: keep showing the last control
        if policy.tier_for(tw.process, tw.cls, tw.title, tw.pid) == "blocked" or desktop.is_busy(top):
            return None
        e = desktop.element_from_point(x, y)
        if e.process_id != tw.pid:
            return None
        app = policy.app_for(tw.process)
        r = safety.rate_control(app, e.control_type or "", e.name or "")
        self.last_pointed = {"app": app.id if app else tw.process, "app_name": app.name if app else tw.process,
                             "type": e.control_type or "", "name": e.name or "", "level": r.level,
                             "basis": r.basis, "person_set": r.person_set, "window": tw.title}
        return self.last_pointed
