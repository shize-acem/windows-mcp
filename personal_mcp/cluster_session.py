"""Cluster session window: one SSH session (Bitvise sexec running `bash -s`) that the PERSON unlocks.

Started by the MCP server after the person approved cluster_connect. It shows Bitvise's own login prompts
(key passphrase, Duo) and sends what the person types straight to Bitvise: answers are never stored, logged or
passed to the MCP server. Afterwards it runs the shell snippets the MCP server sends over a localhost socket
(protected by a random token in the data folder) and returns their output. It closes after the idle time, when
the person presses Disconnect, or when the SSH session ends.

    pythonw -m personal_mcp.cluster_session <cluster-id>
"""
from __future__ import annotations

import hashlib
import json
import os
import queue
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import simpledialog, ttk


from .paths import PROJECT, load_config, sub
from .single import acquire, register_own_pid

SEXEC = r"C:\Program Files (x86)\Bitvise SSH Client\sexec.exe"
FAKE_SEXEC = os.environ.get("PMCP_FAKE_SEXEC")   # tests only: a python script standing in for sexec
# Bitvise waits for an answer when its output stops after one of these. It does not flush the prompt itself
# ("Passphrase: ") until it gets an answer, so the line before it is what we can see.
PROMPT_RX = re.compile(r"(Press \[Esc\] for more authentication choices\.|[^\n]*(?i:passcode or option)[^\n]*"
                       r"|[^\n]*:[ \t]*|[^\n]*\?[ \t]*)\s*$")   # Duo: "... Passcode or option (1-2)" then an unflushed ':'
SECRET_RX = re.compile(r"(?i)passphrase|password|passcode")
UI_FONT = "Segoe UI"
READY_MARK = "__PMCP_SHELL_READY__"
REMOTE_MARGIN_S = 10       # commands are stopped on the cluster this long before the local timeout
KEEPALIVE_S = 240          # a quiet session sends a no-op this often so firewalls/login nodes don't drop it


def log_event(cid: str, text: str) -> None:
    """Append a line to the session log in the data folder (why sessions open and close; never login answers)."""
    try:
        with open(sub("logs") / "cluster_session.log", "a", encoding="utf-8") as fh:
            fh.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} [{cid}] {text}\n")
    except OSError:
        pass


def state_file(cid: str):
    return sub("state") / f"cluster_{cid}.json"


class Session:
    def __init__(self, cid: str, cfg: dict, ui: "Window"):
        self.cid, self.cfg, self.ui = cid, cfg, ui
        self.proc: subprocess.Popen | None = None
        self.out_q: "queue.Queue[bytes]" = queue.Queue()
        self.err_buf = ""
        self.err_lock = threading.Lock()
        self.ready = threading.Event()
        self.dead = threading.Event()
        self.run_lock = threading.RLock()   # re-entrant: keepalive() holds it around run()
        self.last_use = time.time()
        self.last_traffic = time.time()
        self.answered_at = 0.0
        self.answered_len = 0
        self.prompt_pending = False

    # ------------------------------------------------------------ start + login
    def start(self):
        # The remote side announces itself the moment the shell starts. Until that marker arrives, Bitvise may still
        # be reading login answers from the same input, so nothing but the person's answers is ever written.
        args = [SEXEC, f"-profile={self.cfg['profile']}", "-unat=n", "-inputEOL=lf",
                f"-cmd=echo {READY_MARK}; exec bash --noprofile --norc -s"]
        if FAKE_SEXEC:
            args = [sys.executable, FAKE_SEXEC, READY_MARK]
        self.proc = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                     creationflags=subprocess.CREATE_NO_WINDOW)
        threading.Thread(target=self._read_out, daemon=True).start()
        threading.Thread(target=self._read_err, daemon=True).start()
        threading.Thread(target=self._login_watch, daemon=True).start()

    def _read_out(self):
        while True:
            b = self.proc.stdout.read1(65536) if hasattr(self.proc.stdout, "read1") else self.proc.stdout.read(1)
            if not b:
                break
            self.out_q.put(b)
        self.dead.set()

    def _read_err(self):
        while True:
            b = self.proc.stderr.read1(4096) if hasattr(self.proc.stderr, "read1") else self.proc.stderr.read(1)
            if not b:
                break
            with self.err_lock:
                self.err_buf = (self.err_buf + b.decode("utf-8", "replace"))[-20000:]
        self.dead.set()

    def _login_watch(self):
        """Relay Bitvise's prompts to the person until the remote shell's ready marker arrives on the output."""
        last_len, quiet_since = -1, time.time()
        out = b""
        while not self.dead.is_set() and not self.ready.is_set():
            time.sleep(0.25)
            while not self.out_q.empty():
                out += self.out_q.get_nowait()
            if READY_MARK.encode() in out:
                self.ready_at = time.time()
                log_event(self.cid, "connected")
                self.ready.set()
                self.ui.connected()
                return
            with self.err_lock:
                buf = self.err_buf
            if len(buf) != last_len:
                last_len, quiet_since = len(buf), time.time()
                self.ui.set_log(buf)
                continue
            quiet = time.time() - quiet_since
            m = PROMPT_RX.search(buf)
            if m and quiet > 0.8 and not self.prompt_pending and len(buf) > self.answered_len:
                self.prompt_pending = True
                tail = "\n".join(buf.rstrip().splitlines()[-18:])
                key = "Press [Esc]" in m.group(1)
                hint = ("Bitvise is waiting for the PASSPHRASE of this key." if key else "")
                self.ui.ask((hint + "\n\n" if hint else "") + tail, key or bool(SECRET_RX.search(m.group(1))),
                            self._answer)
        if not self.ready.is_set():
            self.ui.failed(self.err_tail())

    def _answer(self, text: str | None):
        """Send the person's answer to Bitvise (never stored). None = cancel."""
        try:
            if text is None:
                self.proc.stdin.write(b"c\n")   # 'c) cancel' in Bitvise's menu; harmless at a text prompt
            else:
                self.proc.stdin.write(text.encode("utf-8") + b"\n")
            self.proc.stdin.flush()
        except OSError:
            pass
        finally:
            text = None  # noqa: F841  (drop the reference at once)
            self.answered_at = time.time()
            with self.err_lock:
                self.answered_len = len(self.err_buf)  # ask again only after Bitvise has said something new
            self.prompt_pending = False

    def err_tail(self) -> str:
        with self.err_lock:
            return "\n".join(self.err_buf.rstrip().splitlines()[-12:])

    # ------------------------------------------------------------ run
    def run(self, script: str, timeout: float) -> tuple[str, int]:
        if self.dead.is_set():
            raise RuntimeError("The SSH session has ended.")
        with self.run_lock:
            nonce = secrets.token_hex(8)
            end = f"__PMCP_END_{nonce}__"
            eof = f"__PMCP_EOF_{nonce}__"
            # The snippet runs in its own bash (a guard's `exit` ends only the snippet, never the session's shell)
            # under GNU timeout, which stops it AND its children on the cluster REMOTE_MARGIN_S before we give up
            # here. A slow command (e.g. sacct while Slurm is busy) then ends with exit 124 and the end marker
            # still arrives, so the session stays usable; it is only closed when the cluster stops answering.
            # The script goes through a here-document into a private temp file (no argument-length limit).
            remote = max(3, int(timeout) - REMOTE_MARGIN_S)
            wrapped = (f"__pmcp_f=$(mktemp)\ncat > \"$__pmcp_f\" <<'{eof}'\n{script}\n{eof}\n"
                       f"timeout -k 5 {remote} bash \"$__pmcp_f\" 2>&1 </dev/null; __pmcp_rc=$?\n"
                       f"rm -f \"$__pmcp_f\"\n"
                       f"[ $__pmcp_rc -eq 124 ] && printf '\\n[stopped on the cluster after {remote} s]\\n'\n"
                       f"printf '\\n{end} %s\\n' \"$__pmcp_rc\"\n")
            while not self.out_q.empty():
                self.out_q.get_nowait()
            self.proc.stdin.write(wrapped.encode("utf-8"))
            self.proc.stdin.flush()
            buf = bytearray()          # grows in place; only the new part is searched (large outputs stay linear)
            t_end = time.time() + timeout
            marker = end.encode()
            seen = 0
            while True:
                buf += self._next(t_end, timeout)
                i = buf.find(marker, max(0, seen - len(marker)))
                seen = len(buf)
                if i >= 0 and buf.find(b"\n", i) >= 0:
                    tail = bytes(buf[i + len(marker):buf.find(b"\n", i)]).strip()
                    self.last_use = self.last_traffic = time.time()
                    out = bytes(buf[:i]).decode("utf-8", "replace")
                    return out[:-1] if out.endswith("\n") else out, int(tail or b"-1")

    def _next(self, t_end: float, timeout: float) -> bytes:
        while True:
            left = t_end - time.time()
            if left <= 0:
                self.close("a command timed out (the session state is unknown, so it was closed)")
                raise TimeoutError(f"No answer within {timeout:.0f} s; the session was closed for safety.")
            try:
                return self.out_q.get(timeout=min(left, 1.0))
            except queue.Empty:
                if self.dead.is_set():
                    raise RuntimeError("The SSH session ended during the command.")

    def fetch(self, script: str, path: str, max_bytes: int, timeout: float) -> dict:
        """Binary download in the same session: the script prints '__PMCP_BIN__ <size>' and then the raw bytes, which
        go straight into `path` (a new file; never overwritten) while their SHA-256 is computed."""
        from .cluster import BIN_HEADER
        if self.dead.is_set():
            raise RuntimeError("The SSH session has ended.")
        with self.run_lock:
            end = f"__PMCP_END_{secrets.token_hex(8)}__".encode()
            hdr = (BIN_HEADER + " ").encode()
            wrapped = f"(\n{script}\n) 2>/dev/null </dev/null\nprintf '\\n%s %s\\n' '{end.decode()}' \"$?\"\n"
            # exclusive create BEFORE anything is sent: never overwrites, and a refusal here leaves the session clean
            f = open(path, "xb")
            buf, n, got, h, ok = bytearray(), None, 0, hashlib.sha256(), False
            try:
                while not self.out_q.empty():
                    self.out_q.get_nowait()
                self.proc.stdin.write(wrapped.encode("utf-8"))
                self.proc.stdin.flush()
                t_end = time.time() + timeout
                while True:
                    buf += self._next(t_end, timeout)
                    if n is None:                                  # before the data: header, or a refusal
                        i = buf.find(hdr)
                        if i >= 0 and buf.find(b"\n", i) >= 0:
                            j = buf.find(b"\n", i)
                            n = int(bytes(buf[i + len(hdr):j]))
                            if n > max_bytes:
                                raise ValueError(f"{n} bytes is over the limit")
                            del buf[:j + 1]
                        else:
                            k = buf.find(end)
                            if k >= 0 and buf.find(b"\n", k) >= 0:   # ended without data: a guard refused
                                code = int(bytes(buf[k + len(end):buf.find(b"\n", k)]).strip() or b"-1")
                                return {"bytes": 0, "exit": code,
                                        "output": bytes(buf[:k]).decode("utf-8", "replace").strip()}
                            continue
                    if got < n:
                        take = min(len(buf), n - got)
                        f.write(buf[:take])
                        h.update(buf[:take])
                        got += take
                        del buf[:take]
                        if got < n:
                            continue
                    k = buf.find(end)
                    if k >= 0 and buf.find(b"\n", k) >= 0:
                        code = int(bytes(buf[k + len(end):buf.find(b"\n", k)]).strip() or b"-1")
                        self.last_use = time.time()
                        ok = True
                        return {"bytes": n, "sha256": h.hexdigest(), "exit": code, "output": ""}
            finally:
                f.close()
                if not ok:
                    try:
                        os.remove(path)                              # never leave a partial or empty file
                    except OSError:
                        pass

    def keepalive(self) -> None:
        """Send a no-op if the session has been quiet for KEEPALIVE_S. Skipped while a command is running; does not
        count as use (the idle timer keeps running). If the cluster no longer answers, run() closes the session."""
        if self.dead.is_set() or not self.ready.is_set() or time.time() - self.last_traffic < KEEPALIVE_S:
            return
        if not self.run_lock.acquire(blocking=False):
            return
        try:
            used = self.last_use
            self.run(":", 60)
        except Exception:  # noqa: BLE001  (run() has already closed and logged a dead session)
            pass
        finally:
            self.last_use = used
            self.run_lock.release()

    def close(self, why: str = "closed"):
        if not getattr(self, "_close_logged", False):
            self._close_logged = True
            up = f", connected {round((time.time() - self.ready_at) / 60)} min" if getattr(self, "ready_at", 0) else ""
            # Bitvise's own last messages (its status/errors on stderr; login answers are never on stderr)
            log_event(self.cid, f"closed: {why}{up}; last use {round(time.time() - self.last_use)} s ago; "
                                f"Bitvise: {' | '.join(self.err_tail().splitlines()[-4:])}")
        if self.proc and self.proc.poll() is None:
            try:
                self.proc.stdin.write(b"exit\n")
                self.proc.stdin.flush()
                self.proc.wait(5)
            except Exception:  # noqa: BLE001
                self.proc.kill()
        self.dead.set()
        state_file(self.cid).unlink(missing_ok=True)
        self.ui.closed(why)


class Server(threading.Thread):
    """Localhost socket for the MCP server: one JSON request per line, token-checked."""

    def __init__(self, session: Session):
        super().__init__(daemon=True)
        self.s = session
        self.token = secrets.token_hex(16)
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(4)
        self.port = self.sock.getsockname()[1]

    def run(self):
        while not self.s.dead.is_set():
            try:
                self.sock.settimeout(1.0)
                conn, _ = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self.handle, args=(conn,), daemon=True).start()

    def handle(self, conn):
        with conn:
            f = conn.makefile("rwb")
            try:
                req = json.loads(f.readline().decode("utf-8"))
                if not secrets.compare_digest(str(req.get("token", "")), self.token):
                    raise PermissionError("bad token")
                op = req.get("op")
                if op == "status":
                    res = {"ok": True, "ready": self.s.ready.is_set(), "dead": self.s.dead.is_set(),
                           "idle_s": round(time.time() - self.s.last_use), "fetch": True}
                elif op == "fetch":
                    if not self.s.ready.is_set():
                        raise RuntimeError("The session is not unlocked yet (waiting for the person in the session window).")
                    path = os.path.abspath(str(req["path"]))
                    roots = [os.path.abspath(r) for r in (self.s.cfg.get("local_roots") or [])]
                    if not any(os.path.commonpath([path, r]) == r for r in roots if os.path.splitdrive(r)[0].lower()
                               == os.path.splitdrive(path)[0].lower()):
                        raise PermissionError(f"{path} is outside the allowed local folders")   # checked here too
                    res = {"ok": True, **self.s.fetch(req["script"], path, int(req["max_bytes"]),
                                                      float(req.get("timeout", 600)))}
                elif op == "run":
                    if not self.s.ready.is_set():
                        raise RuntimeError("The session is not unlocked yet (waiting for the person in the session window).")
                    out, code = self.s.run(req["script"], float(req.get("timeout", 120)))
                    res = {"ok": True, "output": out, "exit": code}
                elif op == "close":
                    self.s.close("closed by the MCP")
                    res = {"ok": True}
                else:
                    raise ValueError("unknown op")
            except Exception as ex:  # noqa: BLE001
                res = {"ok": False, "error": f"{type(ex).__name__}: {ex}"}
            f.write((json.dumps(res) + "\n").encode("utf-8"))
            f.flush()


class Window(tk.Tk):
    def __init__(self, cid: str, cfg: dict):
        super().__init__()
        self.cid, self.cfg = cid, cfg
        self._idle_checked = self._ka_at = 0.0
        self.title(f"Windows MCP: {cfg.get('name', cid)} session")
        self.geometry("620x380")
        self.attributes("-topmost", True)
        self.status = tk.Label(self, text="Connecting...", font=(UI_FONT, 12, "bold"), fg="white", bg="#e65100",
                               padx=8, pady=4)
        self.status.pack(fill="x")
        client = "Bitvise"
        tk.Label(self, text=f"Type the answers to {client}'s login prompts here. They go only to {client}; they are "
                            "never stored, logged or shown to the agent.", wraplength=600, justify="left").pack(anchor="w", padx=8, pady=4)
        self.log = tk.Text(self, height=12, font=("Consolas", 9))
        self.log.pack(fill="both", expand=True, padx=8)
        bar = ttk.Frame(self)
        bar.pack(fill="x", padx=8, pady=6)
        self.idle_lbl = ttk.Label(bar, text="")
        self.idle_lbl.pack(side="left")
        tk.Button(bar, text="Disconnect", bg="#b71c1c", fg="white", command=lambda: self.session.close("disconnected by the person")).pack(side="right")
        self.session = Session(cid, cfg, self)
        self.after(100, self._tick)

    # thread-safe UI calls
    def set_log(self, text):
        self.after(0, lambda: (self.log.delete("1.0", "end"), self.log.insert("end", "\n".join(text.splitlines()[-40:])),
                               self.log.see("end")))

    def ask(self, prompt_tail, secret, cb):
        def go():
            self.lift()
            self.attributes("-topmost", True)
            client = "Bitvise"
            ans = simpledialog.askstring(f"{client} login", prompt_tail + f"\n\n(your answer goes only to {client})",
                                         show="*" if secret else None, parent=self)
            cb(ans)
        self.after(0, go)

    def connected(self):
        self.after(0, lambda: (self.status.config(text="Connected: the MCP can use this session", bg="#2e7d32"),
                               self.attributes("-topmost", False)))

    def failed(self, tail):
        self.after(0, lambda: self.status.config(text="Login failed or cancelled", bg="#b71c1c"))
        self.after(0, lambda: self.log.insert("end", "\n\n" + tail))
        state_file(self.cid).unlink(missing_ok=True)
        self.after(8000, self.destroy)

    def closed(self, why):
        self.after(0, lambda: self.status.config(text=f"Session closed: {why}", bg="#616161"))
        self.after(3000, self.destroy)

    def _reload_idle(self):
        """Re-read idle_minutes from config/cluster.yaml once a minute, so a change applies to an open session."""
        if time.time() - self._idle_checked < 60:
            return
        self._idle_checked = time.time()
        try:
            new = load_config("cluster.yaml")["clusters"][self.cid]["idle_minutes"]
        except Exception:  # noqa: BLE001  (unreadable or half-saved file: keep the current value)
            return
        if isinstance(new, (int, float)) and new > 0 and new != self.cfg.get("idle_minutes"):
            log_event(self.cid, f"idle_minutes {self.cfg.get('idle_minutes')} -> {new} (config changed)")
            self.cfg["idle_minutes"] = new

    def _tick(self):
        s = self.session
        if s.ready.is_set() and not s.dead.is_set():
            self._reload_idle()
            idle = time.time() - s.last_use
            left = self.cfg.get("idle_minutes", 30) * 60 - idle
            self.idle_lbl.config(text=f"idle {int(idle // 60)} min; closes in {max(0, int(left // 60))} min")
            if left <= 0:
                s.close(f"idle for {self.cfg.get('idle_minutes', 30)} min")
            elif time.time() - s.last_traffic >= KEEPALIVE_S and time.time() - self._ka_at >= 30:
                self._ka_at = time.time()     # at most one attempt per 30 s (keepalive() skips a busy session)
                threading.Thread(target=s.keepalive, daemon=True).start()
        elif s.dead.is_set() and s.ready.is_set():
            s.close("the SSH session ended")
            return
        self.after(1000, self._tick)


def main():
    cid = sys.argv[1]
    cfg = load_config("cluster.yaml")["clusters"][cid]
    if not acquire(f"PersonalPCMCP-cluster-{cid}"):
        return
    register_own_pid("cluster_session")
    w = Window(cid, cfg)
    srv = Server(w.session)
    srv.start()
    tmp = state_file(cid).with_suffix(".tmp")
    tmp.write_text(json.dumps({"port": srv.port, "token": srv.token, "pid": os.getpid()}), encoding="utf-8")
    tmp.replace(state_file(cid))
    w.session.start()
    w.mainloop()
    state_file(cid).unlink(missing_ok=True)


if __name__ == "__main__":
    main()
