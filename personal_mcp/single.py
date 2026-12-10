"""One copy of each role, the MCP's own processes, and marking the MCP's own input.

Adapted from SpectraUltraMCP (single.py): a Windows named mutex per role, released by Windows when the process
ends (even after a crash, so there is no stale lock). On macOS: an flock on a file in the data folder, which the
system likewise releases when the process ends.
"""
from __future__ import annotations

import ctypes
import json
import os
import signal
import sys
import time

IS_WINDOWS = sys.platform == "win32"

ERROR_ALREADY_EXISTS = 183
_held: dict[str, object] = {}  # name -> mutex handle (Windows) or open lock file (macOS)


def _k32():
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateMutexW.restype = ctypes.c_void_p
    k32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
    return k32


def acquire(name: str) -> bool:
    """True if this process now holds the mutex `name` (per desktop session); False if another process does."""
    if name in _held:
        return True
    if not IS_WINDOWS:
        return _acquire_flock(name)
    k32 = _k32()
    h = k32.CreateMutexW(None, False, f"Local\\{name}")
    if not h:
        return False
    if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
        k32.CloseHandle(ctypes.c_void_p(h))
        return False
    _held[name] = h
    return True


def _acquire_flock(name: str) -> bool:
    """macOS / Unix: an exclusive lock on state/locks/<name>.lock, held by this process's open file until it ends."""
    import fcntl
    from .paths import sub
    f = open(sub("state") / f"{name}.lock", "a+")  # noqa: SIM115  (kept open: the lock lasts as long as the file)
    try:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return False
    _held[name] = f
    return True


def _pids_file():
    from .paths import sub
    return sub("state") / "mcp_pids.json"


def register_own_pid(role: str) -> None:
    """The server and the Tester note their process id, so the MCP never treats its own windows (the Tester and
    its Approve button) as an app it may read or click."""
    try:
        p = _pids_file()
        d = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
        d = {k: v for k, v in d.items() if _alive(int(k))}
        d[str(os.getpid())] = role
        p.write_text(json.dumps(d), encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass


def own_pids() -> set[int]:
    try:
        return {int(k) for k in json.loads(_pids_file().read_text(encoding="utf-8"))} | {os.getpid()}
    except Exception:  # noqa: BLE001
        return {os.getpid()}


def own_roles() -> dict[int, str]:
    try:
        return {int(k): v for k, v in json.loads(_pids_file().read_text(encoding="utf-8")).items() if _alive(int(k))}
    except Exception:  # noqa: BLE001
        return {}


def end_role(role: str) -> list[int]:
    """End every running MCP process of this role (the Tester's Restart button); returns the pids ended."""
    return end_pids([pid for pid, r in own_roles().items() if r == role])


def end_pids(pids) -> list[int]:
    """End these MCP processes (never this one); returns the pids ended."""
    if not IS_WINDOWS:
        ended = []
        for pid in pids:
            if pid == os.getpid():
                continue
            try:
                os.kill(pid, signal.SIGTERM)
                ended.append(pid)
            except OSError:
                pass
        return ended
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    ended = []
    for pid in pids:
        if pid == os.getpid():
            continue
        h = k32.OpenProcess(0x0001, False, pid)  # PROCESS_TERMINATE
        if not h:
            continue
        try:
            if k32.TerminateProcess(ctypes.c_void_p(h), 1):
                ended.append(pid)
        finally:
            k32.CloseHandle(ctypes.c_void_p(h))
    return ended


def _alive(pid: int) -> bool:
    if not IS_WINDOWS:
        try:
            os.kill(pid, 0)
            return True
        except PermissionError:   # exists, owned by someone else
            return True
        except OSError:
            return False
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    h = k32.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
    if not h:
        return False
    try:
        return k32.WaitForSingleObject(ctypes.c_void_p(h), 0) == 0x102  # WAIT_TIMEOUT = still running
    finally:
        k32.CloseHandle(ctypes.c_void_p(h))


class mcp_input:
    """with mcp_input(): ...  marks that the MCP itself is sending input, so the usage recorder (Phase 2) can tell
    the MCP's input from a person's (remote-desktop input is 'injected' too, so the flag alone can't)."""

    def __enter__(self):
        self._t0 = time.time()
        _mark(self._t0, self._t0 + 600)
        return self

    def __exit__(self, *exc):
        _mark(self._t0, time.time() + 1.5)


def _mark(t0: float, t1: float) -> None:
    try:
        (_pids_file().with_name("mcp_input.json")).write_text(json.dumps({"from": t0, "until": t1}), encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass


def mcp_acting(t: float) -> bool:
    try:
        d = json.loads(_pids_file().with_name("mcp_input.json").read_text(encoding="utf-8"))
        return float(d["from"]) - 0.5 <= t <= float(d["until"])
    except Exception:  # noqa: BLE001
        return False
