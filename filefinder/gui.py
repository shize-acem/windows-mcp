"""The FileFinder window: type to search, results update as you type. Double-click / Enter opens a file,
right-click for more. The index is a cache built by Build-FileIndex.bat (or the Update button); the window does not
re-index on its own unless live updates ("watch": true in config.json) are on."""
from __future__ import annotations

import ctypes
import dataclasses
import os
import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import ttk

from . import config, db, indexer, search

MODES = {"File names": "names", "Inside files": "content", "Both": "both"}
HELP = ('Words can match anywhere in the path   ·   "exact phrase"   ·   -leave_out   ·   ext:pptx,pdf   ·   '
        'path:2023   ·   folder:')


def human_size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return ""


def open_path(path: str) -> None:
    if os.name == "nt":
        os.startfile(path)  # noqa: S606 - opening the user's own file is the point
    else:
        subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", path])


def show_in_folder(path: str) -> None:
    if os.name == "nt":
        subprocess.Popen(f'explorer /select,"{path}"')
    else:
        open_path(os.path.dirname(path))


class App:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.cfg = config.load()
        self.con = db.connect()
        self.hits: list[search.Hit] = []
        self.sort_key = None
        self.after_id = None
        self.events: queue.Queue = queue.Queue()
        self.stop = threading.Event()
        self.worker: threading.Thread | None = None

        root.title("FileFinder")
        root.geometry("1300x750")
        style = ttk.Style()
        style.configure("Treeview", rowheight=int(22 * self._scale()))

        top = ttk.Frame(root, padding=(8, 8, 8, 2))
        top.pack(fill="x")
        self.query = tk.StringVar()
        self.entry = ttk.Entry(top, textvariable=self.query, font=("Segoe UI", 12))
        self.entry.pack(side="left", fill="x", expand=True)
        self.mode = tk.StringVar(value="Both")
        mode = ttk.Combobox(top, textvariable=self.mode, values=list(MODES), state="readonly", width=12)
        mode.pack(side="left", padx=6)
        self.btn = ttk.Button(top, text="Update index", command=self.toggle_update)
        self.btn.pack(side="left")
        ttk.Label(root, text=HELP, foreground="#666", padding=(10, 0)).pack(fill="x")

        mid = ttk.Frame(root, padding=(8, 4))
        mid.pack(fill="both", expand=True)
        cols = ("name", "folder", "size", "modified", "match")
        self.tree = ttk.Treeview(mid, columns=cols, show="headings", selectmode="extended")
        for c, w, title in (("name", 300, "Name"), ("folder", 430, "Folder"), ("size", 80, "Size"),
                            ("modified", 130, "Modified"), ("match", 420, "Found inside")):
            self.tree.heading(c, text=title, command=lambda c=c: self.sort_by(c))
            self.tree.column(c, width=w, anchor="e" if c == "size" else "w", stretch=c in ("folder", "match"))
        ysb = ttk.Scrollbar(mid, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=ysb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        ysb.pack(side="left", fill="y")

        bottom = ttk.Frame(root, padding=(8, 2, 8, 6))
        bottom.pack(fill="x")
        self.result_label = ttk.Label(bottom, text="")
        self.result_label.pack(side="left")
        self.index_label = ttk.Label(bottom, text="", foreground="#555")
        self.index_label.pack(side="right")

        self.menu = tk.Menu(root, tearoff=0)
        self.menu.add_command(label="Open", command=self.open_selected)
        self.menu.add_command(label="Show in folder", command=self.show_selected)
        self.menu.add_separator()
        self.menu.add_command(label="Copy full path", command=lambda: self.copy("path"))
        self.menu.add_command(label="Copy name", command=lambda: self.copy("name"))

        self.query.trace_add("write", lambda *_: self.schedule_search())
        mode.bind("<<ComboboxSelected>>", lambda _e: self.schedule_search(0))
        self.entry.bind("<Return>", lambda _e: self.open_first())
        self.entry.bind("<Down>", lambda _e: self.focus_results())
        self.tree.bind("<Double-1>", lambda _e: self.open_selected())
        self.tree.bind("<Return>", lambda _e: self.open_selected())
        self.tree.bind("<Button-3>", self.popup)
        self.tree.bind("<Control-c>", lambda _e: self.copy("path"))
        self.tree.bind("<Escape>", lambda _e: self.entry.focus_set())
        root.bind("<Control-l>", lambda _e: (self.entry.focus_set(), self.entry.select_range(0, "end")))
        root.protocol("WM_DELETE_WINDOW", self.close)
        self.entry.focus_set()

        self.show_index_info()
        root.after(800, self.auto_update)
        root.after(200, self.poll)

    @staticmethod
    def _scale() -> float:
        try:
            return ctypes.windll.shcore.GetScaleFactorForDevice(0) / 100
        except Exception:
            return 1.0

    # ---------------------------------------------------------------- search
    def schedule_search(self, delay: int = 180) -> None:
        if self.after_id:
            self.root.after_cancel(self.after_id)
        self.after_id = self.root.after(delay, self.run_search)

    def run_search(self) -> None:
        self.after_id = None
        text = self.query.get().strip()
        t0 = time.perf_counter()
        self.hits = search.search(self.con, text, MODES[self.mode.get()]) if text else []
        ms = (time.perf_counter() - t0) * 1000
        self.sort_key = None
        self.fill()
        if text:
            n = len(self.hits)
            self.result_label.config(text=f"{n:,} result{'s' if n != 1 else ''}{' (first ones shown)' if n >= 500 else ''}"
                                          f"  ·  {ms:.0f} ms")
        else:
            self.result_label.config(text="")

    def fill(self) -> None:
        self.tree.delete(*self.tree.get_children())
        for i, h in enumerate(self.hits):
            folder = os.path.dirname(h.path)
            name = ("\U0001F4C1 " if h.is_dir else "") + h.name
            self.tree.insert("", "end", iid=str(i), values=(
                name, folder, "" if h.is_dir else human_size(h.size),
                time.strftime("%Y-%m-%d %H:%M", time.localtime(h.mtime)), h.snippet))

    def sort_by(self, col: str) -> None:
        key = {"name": lambda h: h.name.lower(), "folder": lambda h: h.path.lower(), "size": lambda h: h.size,
               "modified": lambda h: h.mtime, "match": lambda h: h.snippet}[col]
        rev = self.sort_key == col
        self.hits.sort(key=key, reverse=rev)
        self.sort_key = None if rev else col
        self.fill()

    # ---------------------------------------------------------------- actions
    def selected(self) -> list[search.Hit]:
        return [self.hits[int(i)] for i in self.tree.selection()]

    def open_selected(self) -> None:
        for h in self.selected()[:10]:
            self._try(open_path, h.path)

    def open_first(self) -> None:
        if self.hits:
            self._try(open_path, self.hits[0].path)

    def show_selected(self) -> None:
        for h in self.selected()[:5]:
            self._try(show_in_folder, h.path)

    def copy(self, what: str) -> None:
        sel = self.selected()
        if sel:
            self.root.clipboard_clear()
            self.root.clipboard_append("\n".join(h.path if what == "path" else h.name for h in sel))

    def focus_results(self) -> None:
        kids = self.tree.get_children()
        if kids:
            self.tree.focus_set()
            self.tree.selection_set(kids[0])
            self.tree.focus(kids[0])

    def popup(self, e) -> None:
        row = self.tree.identify_row(e.y)
        if row:
            if row not in self.tree.selection():
                self.tree.selection_set(row)
            self.menu.tk_popup(e.x_root, e.y_root)

    def _try(self, fn, path: str) -> None:
        try:
            fn(path)
        except OSError as e:
            self.result_label.config(text=f"Could not open {path}: {e.strerror or e}")

    # ---------------------------------------------------------------- index
    def show_index_info(self) -> None:
        s = indexer.stats(self.con)
        if not s["files"]:
            self.index_label.config(text="No index yet: run Build-FileIndex.bat once (or press Update); the first run takes a while.")
            return
        last = time.strftime("%Y-%m-%d %H:%M", time.localtime(s["last_update"])) if s["last_update"] else "never"
        self.index_label.config(text=f"{s['files']:,} files, {s['text_indexed']:,} with text indexed  ·  "
                                     f"updated {last}")

    def auto_update(self) -> None:
        """Only the optional live updates: start the watch service when "watch" is on in config.json. Otherwise the
        index stays as Build-FileIndex.bat (or the Update button) left it."""
        from . import watcher
        try:
            if watcher.ensure_service(self.cfg) != "off":
                self.root.after(60000, self.auto_update)
        except Exception:  # noqa: BLE001 - live updates are optional
            pass

    def toggle_update(self) -> None:
        if self.worker and self.worker.is_alive():
            self.stop.set()
            self.btn.config(text="Stopping…", state="disabled")
        else:
            self.start_update()

    def start_update(self) -> None:
        if self.worker and self.worker.is_alive():
            return
        self.stop = threading.Event()
        stop, events = self.stop, self.events

        def run():
            try:
                st = indexer.update(self.cfg, stop, lambda s: events.put(("status", dataclasses.replace(s))))
                events.put(("done", st))
            except indexer.Busy as e:
                events.put(("busy", str(e)))
            except Exception as e:  # noqa: BLE001 - shown in the window
                events.put(("error", f"{type(e).__name__}: {e}"))

        self.worker = threading.Thread(target=run, daemon=True, name="indexer")
        self.worker.start()
        self.btn.config(text="Stop updating", state="normal")

    def poll(self) -> None:
        try:
            while True:
                kind, val = self.events.get_nowait()
                if kind == "status":
                    if val.phase == "scanning":
                        self.index_label.config(text=f"Scanning names… {val.scanned:,}")
                    elif val.phase == "reading":
                        extra = f", {val.online_only:,} online-only skipped" if val.online_only else ""
                        self.index_label.config(text=f"Reading inside files… {val.content_done:,} / "
                                                     f"{val.content_total:,}{extra}")
                elif kind in ("done", "busy", "error"):
                    self.btn.config(text="Update index", state="normal")
                    if kind == "done":
                        self.show_index_info()
                        if self.query.get().strip():
                            self.schedule_search(0)
                    else:
                        self.index_label.config(text=val)
        except queue.Empty:
            pass
        self.root.after(250, self.poll)

    def close(self) -> None:
        self.stop.set()
        if self.worker and self.worker.is_alive():
            self.worker.join(timeout=5)
        self.root.destroy()


def run() -> None:
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    root = tk.Tk()
    try:
        ttk.Style().theme_use("vista")
    except tk.TclError:
        pass
    App(root)
    root.mainloop()
