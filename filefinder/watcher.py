"""Live index updates: watch the indexed folders for changes (Windows ReadDirectoryChangesW) and apply them to the
index within seconds, plus the regular full refresh when the index is older than auto_update_minutes.

    python -m filefinder watch          the background service (one at a time; the MCP and the window start it)

The service holds watch.lock in the data folder while it runs and writes watch.json (pid, started, last change
applied, errors) for the status display. A change burst is applied when the folders have been quiet for QUIET_S
seconds (or after MAX_WAIT_S at the latest). If Windows drops events (buffer overflow), that root gets a full
re-scan. Changes that arrive while a full update holds the index are kept and applied after it.
"""
from __future__ import annotations

import ctypes
import json
import os
import threading
import time
from ctypes import wintypes
from pathlib import Path

from . import config, indexer

QUIET_S = 1.5
MAX_WAIT_S = 10.0
BUF = 64 * 1024

FILE_LIST_DIRECTORY = 0x0001
SHARE_ALL = 0x7
OPEN_EXISTING = 3
FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
NOTIFY = 0x1 | 0x2 | 0x8 | 0x10      # FILE_NAME | DIR_NAME | SIZE | LAST_WRITE
INVALID_HANDLE = ctypes.c_void_p(-1).value


def _k32():
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
                              wintypes.DWORD, wintypes.HANDLE]
    k.CreateFileW.restype = wintypes.HANDLE
    k.ReadDirectoryChangesW.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD, wintypes.BOOL,
                                        wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p,
                                        ctypes.c_void_p]
    k.OpenThread.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k.OpenThread.restype = wintypes.HANDLE
    k.CancelSynchronousIo.argtypes = [wintypes.HANDLE]
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    return k


def parse_notify(buf: bytes, n: int) -> list[tuple[int, str]]:
    """(action, relative name) from a FILE_NOTIFY_INFORMATION chain."""
    out, off = [], 0
    while off < n:
        nxt, action, length = int.from_bytes(buf[off:off + 4], "little"), \
            int.from_bytes(buf[off + 4:off + 8], "little"), int.from_bytes(buf[off + 8:off + 12], "little")
        out.append((action, buf[off + 12:off + 12 + length].decode("utf-16-le", "replace")))
        if not nxt:
            break
        off += nxt
    return out


class Watcher:
    """Collects changed paths below the roots. changes() hands them over (and empties the set)."""

    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.lock = threading.Lock()
        self.pending: set[str] = set()
        self.rescan: set[str] = set()
        self.first = self.last = 0.0
        self.stop = threading.Event()
        self.threads: list[threading.Thread] = []
        self.tids: dict[str, int] = {}
        self.errors: list[str] = []
        names = {n.lower() for n in cfg["exclude_names"]}
        self._skip_names = names
        self._skip_paths = [os.path.normcase(os.path.join(os.path.normpath(p), "")) for p in cfg["exclude_paths"]]

    def start(self) -> "Watcher":
        for root in self.cfg["roots"]:
            if os.path.isdir(root):
                t = threading.Thread(target=self._watch, args=(root,), daemon=True, name=f"watch {root}")
                t.start()
                self.threads.append(t)
            else:
                self.errors.append(f"{root}: not found, not watched")
        return self

    def _noise(self, path: str) -> bool:
        """Cheap filter before anything is queued (AppData, .git, node_modules ... change all the time)."""
        low = os.path.normcase(path)
        if any(low.startswith(p) or low + os.sep == p for p in self._skip_paths):
            return True
        return any(part in self._skip_names for part in low.split(os.sep))

    def add(self, paths, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        with self.lock:
            for p in paths:
                if not self._noise(p):
                    if not self.pending and not self.rescan:
                        self.first = now
                    self.pending.add(p)
                    self.last = now

    def due(self, now: float | None = None) -> bool:
        now = time.monotonic() if now is None else now
        with self.lock:
            if not self.pending and not self.rescan:
                return False
            return now - self.last >= QUIET_S or now - self.first >= MAX_WAIT_S

    def changes(self) -> tuple[set[str], set[str]]:
        with self.lock:
            p, r = self.pending, self.rescan
            self.pending, self.rescan = set(), set()
            return p, r

    def put_back(self, paths: set[str], roots: set[str]) -> None:
        with self.lock:
            self.pending |= paths
            self.rescan |= roots
            self.last = time.monotonic()

    def _watch(self, root: str) -> None:
        k = _k32()
        self.tids[root] = threading.get_native_id()
        h = k.CreateFileW(root, FILE_LIST_DIRECTORY, SHARE_ALL, None, OPEN_EXISTING, FILE_FLAG_BACKUP_SEMANTICS, None)
        if not h or h == INVALID_HANDLE:
            self.errors.append(f"{root}: cannot watch (error {ctypes.get_last_error()})")
            return
        buf = ctypes.create_string_buffer(BUF)
        n = wintypes.DWORD()
        try:
            while not self.stop.is_set():
                ok = k.ReadDirectoryChangesW(h, buf, BUF, True, NOTIFY, ctypes.byref(n), None, None)
                if self.stop.is_set():
                    break
                if not ok:
                    self.errors.append(f"{root}: watching stopped (error {ctypes.get_last_error()})")
                    break
                if n.value == 0:          # too many changes at once: Windows dropped them
                    with self.lock:
                        if not self.pending and not self.rescan:
                            self.first = time.monotonic()
                        self.rescan.add(root)
                        self.last = time.monotonic()
                    continue
                self.add(os.path.join(root, name) for _a, name in parse_notify(buf.raw, n.value))
        finally:
            k.CloseHandle(h)

    def close(self) -> None:
        self.stop.set()
        k = _k32()
        for tid in self.tids.values():     # wake the blocked ReadDirectoryChangesW calls
            th = k.OpenThread(0x0001, False, tid)    # THREAD_TERMINATE: needed by CancelSynchronousIo
            if th:
                k.CancelSynchronousIo(th)
                k.CloseHandle(th)
        for t in self.threads:
            t.join(timeout=2)


# ================================================================ the service
def lock_path() -> Path:
    return config.data_dir() / "watch.lock"


def state_path() -> Path:
    return config.data_dir() / "watch.json"


def running() -> bool:
    """True if a watch service holds the lock."""
    p = lock_path()
    if not p.exists():
        return False
    try:
        f = open(p, "a+")
    except OSError:
        return True
    try:
        import msvcrt
        f.seek(0)
        msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
        return False
    except OSError:
        return True
    finally:
        f.close()


def read_state() -> dict:
    try:
        return json.loads(state_path().read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def _write_state(d: dict) -> None:
    tmp = state_path().with_suffix(".tmp")
    tmp.write_text(json.dumps(d, indent=1), encoding="utf-8")
    os.replace(tmp, state_path())


def serve(cfg: dict | None = None, stop: threading.Event | None = None) -> int:
    """Run until stopped: live changes, plus a full update whenever the index is older than auto_update_minutes."""
    import msvcrt

    from . import db
    cfg = cfg or config.load()
    stop = stop or threading.Event()
    f = open(lock_path(), "a+")
    try:
        f.seek(0)
        msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        f.close()
        return 3                                      # another service is already watching
    w = Watcher(cfg).start()
    state = {"pid": os.getpid(), "started": time.time(), "roots": cfg["roots"], "applied": 0, "last_change": None,
             "last_full": None, "errors": []}
    _write_state(state)
    minutes = float(cfg["auto_update_minutes"])
    next_full = time.monotonic()                      # checked at once: an old index is refreshed at start
    try:
        while not stop.is_set():
            stop.wait(0.5)
            now = time.monotonic()
            if minutes > 0 and now >= next_full:
                next_full = now + 300                 # look again in 5 minutes
                con = db.connect()
                try:
                    last = db.get_meta(con, "last_update")
                finally:
                    con.close()
                if not last or time.time() - float(last) > minutes * 60:
                    try:
                        indexer.update(cfg, stop=stop)
                        state["last_full"] = time.time()
                    except indexer.Busy:
                        next_full = now + 60
            if w.due():
                paths, roots = w.changes()
                try:
                    if roots:
                        indexer.update(dict(cfg, roots=sorted(roots)), stop=stop)
                    if paths:
                        st = indexer.apply_changes(paths, cfg, stop=stop)
                        state["applied"] += st.scanned + st.removed
                    state["last_change"] = time.time()
                except indexer.Busy:
                    w.put_back(paths, roots)
                except Exception as e:  # noqa: BLE001 - one bad batch never stops the service
                    state["errors"] = (state["errors"] + [f"{type(e).__name__}: {e}"])[-10:]
                state["errors"] = (state["errors"] + w.errors)[-10:]
                w.errors.clear()
                _write_state(state)
    finally:
        w.close()
        state["stopped"] = time.time()
        _write_state(state)
        f.close()
    return 0


def ensure_service(cfg: dict | None = None) -> str:
    """Start the watch service in the background if live updates are on and none is running. Returns what it did:
    "running", "started" or "off"."""
    import subprocess
    import sys
    cfg = cfg or config.load()
    if not cfg.get("watch", False):
        return "off"
    if running():
        return "running"
    exe = Path(sys.executable)
    quiet = exe.with_name("pythonw.exe")             # no console window
    repo = Path(__file__).resolve().parent.parent
    env = dict(os.environ, PYTHONPATH=str(repo) + os.pathsep + os.environ.get("PYTHONPATH", ""))
    subprocess.Popen([str(quiet if quiet.exists() else exe), "-m", "filefinder", "watch"], cwd=str(repo), env=env,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True,
                     creationflags=0x00000008 | 0x00000200 | 0x08000000)  # DETACHED, NEW_PROCESS_GROUP, NO_WINDOW
    return "started"
