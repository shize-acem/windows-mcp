r"""Stdio bridge to the shared server, for clients that only start stdio MCP servers (Claude Desktop's local
config, Codex / ChatGPT desktop configs, ...).

  .venv\Scripts\python.exe -m personal_mcp.bridge [--port 8765]

It reads JSON-RPC messages (one per line) on stdin, posts each to http://127.0.0.1:<port>/mcp with the token from
the person's token file (read here, never printed), and writes the replies (plain JSON or an SSE stream) to stdout.
It keeps the Mcp-Session-Id the server hands out and ends that session when the client closes stdin, which frees the
desktop control if this client held it. It never starts the server: if the shared server is not running it says so
on stderr and exits with code 1.

A small JSON-RPC proxy instead of the mcp library's client and server classes: those would re-implement every MCP
method on both sides, while forwarding the raw messages passes everything (tools, prompts, approvals, future
methods) through unchanged and keeps the real client's name in `initialize`, so the server knows who is asking.
"""
from __future__ import annotations

import argparse
import http.client
import json
import socket
import sys
import threading

from . import httpserve

READ_TIMEOUT_S = 3600      # a tool call can wait a long time (approvals, cluster transfers)
CONNECT_TIMEOUT_S = 3


class Bridge:
    def __init__(self, port: int, token: str, out, err=None, host: str = httpserve.HOST):
        self.host, self.port, self._token = host, port, token
        self.out, self.err = out, err or sys.stderr
        self.session = ""            # Mcp-Session-Id from the server
        self.protocol = ""           # protocol version agreed in initialize
        self._init_ids: set = set()
        self._lock = threading.Lock()
        self._threads: list[threading.Thread] = []
        self._renew_lock = threading.Lock()

    # ------------------------------------------------------------ output
    def _write(self, msg) -> None:
        line = json.dumps(msg, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"
        with self._lock:
            self.out.write(line)
            self.out.flush()

    def _say(self, text: str) -> None:
        print(f"personal-pc bridge: {text}", file=self.err, flush=True)

    def _error(self, req_id, text: str, code: int = -32603) -> None:
        if req_id is not None:
            self._write({"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": text}})

    def _emit(self, raw: bytes | str, req_id) -> None:
        """One message from the server to the client (and note the protocol version of an initialize reply)."""
        try:
            msg = json.loads(raw)
        except ValueError:
            self._say(f"server sent something that is not JSON: {raw[:200]!r}")
            return
        for m in msg if isinstance(msg, list) else [msg]:
            if isinstance(m, dict) and m.get("id") in self._init_ids and isinstance(m.get("result"), dict):
                self.protocol = str(m["result"].get("protocolVersion") or self.protocol)
        self._write(msg)

    # ------------------------------------------------------------ HTTP
    def _headers(self, fresh: bool = False) -> dict:
        h = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
             "Authorization": f"Bearer {self._token}"}
        if self.session and not fresh:             # an initialize always starts a fresh session
            h["Mcp-Session-Id"] = self.session
        if self.protocol:
            h["MCP-Protocol-Version"] = self.protocol
        return h

    def forward(self, body: bytes, req_id, init: bool = False, retry: bool = False) -> None:
        """POST one client message and pass the server's answer back. Only a SUCCESSFUL initialize sets the session
        id: newer clients first send probes (e.g. server/discover) that this server answers with an error plus a
        throw-away session id, which it ends at once; keeping that id broke the real initialize (2026-10-19)."""
        conn = http.client.HTTPConnection(self.host, self.port, timeout=READ_TIMEOUT_S)
        used = self.session
        try:
            conn.request("POST", httpserve.MCP_PATH, body=body, headers=self._headers(fresh=init))
            r = conn.getresponse()
            sid = r.getheader("mcp-session-id")
            _trace(f"POST -> {r.status} {r.getheader('content-type')} new_sid={(sid or '')[:8]} req={req_id}")
            if sid and init and r.status < 300:
                self.session = sid
            if r.status == 202:                       # a notification or a reply was accepted
                r.read()
                return
            ctype = (r.getheader("content-type") or "").lower()
            if r.status == 404 and self.session and not init and not retry and getattr(self, "_init_body", None):
                r.read()
                if self._renew(used):                 # the server ended the idle session: renew, then retry once
                    return self.forward(body, req_id, retry=True)
            if r.status >= 400:
                self._http_error(r, req_id)
                return
            if ctype.startswith("text/event-stream"):
                self._sse(r, req_id)
            else:
                data = r.read()
                if data.strip():
                    self._emit(data, req_id)
        except (ConnectionError, socket.timeout, OSError, http.client.HTTPException) as ex:
            self._say(f"lost the shared server at {httpserve.url(self.port)} ({type(ex).__name__}: {ex}).")
            self._error(req_id, "The shared personal-pc server is not reachable (was it stopped?). The person "
                                "starts it again with Start-SharedMCP.bat; then reconnect this client.")
        finally:
            conn.close()

    def _http_error(self, r, req_id) -> None:
        data = r.read()
        if r.status == 401:
            self._say("the server refused the token. The token file and the server must match; if the person "
                      "replaced the token, restart the shared server.")
            self._error(req_id, "The shared server refused this client's token (401).")
            return
        if r.status == 404 and self.session:
            self._say("the server no longer knows this session (it was restarted or the session timed out).")
            self.session = ""
            self._error(req_id, "The shared server forgot this session (restart or timeout); reconnect this client.")
            return
        try:                                          # a JSON-RPC error body: pass it on with the request's id
            msg = json.loads(data)
            if isinstance(msg, dict) and "error" in msg:
                if req_id is not None:
                    msg["id"] = req_id
                    self._write(msg)
                return
        except ValueError:
            pass
        self._error(req_id, f"Shared server answered HTTP {r.status}: {data[:200].decode('utf-8', 'replace')}")

    def _sse(self, r, req_id) -> None:
        """Server-sent events: each 'message' event's data is one JSON-RPC message."""
        data: list[str] = []
        event = "message"
        while True:
            line = r.readline()
            if not line:
                break
            line = line.decode("utf-8").rstrip("\r\n")
            if not line:                               # end of one event
                if data and event == "message":
                    self._emit("\n".join(data), req_id)
                data, event = [], "message"
            elif line.startswith(":"):
                continue                               # comment / keep-alive
            else:
                field, _, value = line.partition(":")
                value = value[1:] if value.startswith(" ") else value
                if field == "data":
                    data.append(value)
                elif field == "event":
                    event = value or "message"
        if data and event == "message":
            self._emit("\n".join(data), req_id)

    def _renew(self, used: str) -> bool:
        """Start a new session with the client's original initialize (its reply is NOT passed to the client, which
        already has one), then send notifications/initialized. The library ends sessions idle for 30 min; without this
        the client would have to reconnect by hand after every quiet spell (2026-10-19)."""
        with self._renew_lock:
            if self.session and self.session != used:  # another request renewed it meanwhile
                return True
            old = self.session
            conn = http.client.HTTPConnection(self.host, self.port, timeout=READ_TIMEOUT_S)
            try:
                conn.request("POST", httpserve.MCP_PATH, body=self._init_body, headers=self._headers(fresh=True))
                r = conn.getresponse(); sid = r.getheader("mcp-session-id"); r.read()
                if r.status >= 300 or not sid:
                    self._say(f"could not renew the session (HTTP {r.status}).")
                    return False
                self.session = sid
            except (ConnectionError, socket.timeout, OSError, http.client.HTTPException) as ex:
                self._say(f"could not renew the session ({type(ex).__name__}: {ex}).")
                return False
            finally:
                conn.close()
            note = json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}).encode()
            conn = http.client.HTTPConnection(self.host, self.port, timeout=CONNECT_TIMEOUT_S)
            try:
                conn.request("POST", httpserve.MCP_PATH, body=note, headers=self._headers()); conn.getresponse().read()
            except Exception:  # noqa: BLE001
                pass
            finally:
                conn.close()
            self._say(f"session {old[:8]} had ended on the server; renewed as {self.session[:8]}.")
            _trace(f"RENEW {old[:8]} -> {self.session[:8]}")
            return True

    def end_session(self) -> None:
        """Tell the server this client is gone (frees its desktop control)."""
        _trace(f"END session={self.session[:8]}")
        if not self.session:
            return
        conn = http.client.HTTPConnection(self.host, self.port, timeout=CONNECT_TIMEOUT_S)
        try:
            conn.request("DELETE", httpserve.MCP_PATH, headers=self._headers())
            conn.getresponse().read()
        except Exception:  # noqa: BLE001  (the server may be gone already)
            pass
        finally:
            conn.close()

    # ------------------------------------------------------------ main loop
    def handle_line(self, line: bytes) -> None:
        if not line.strip():
            return
        _trace(f"IN  {_summ(line)} session={self.session[:8]}")
        try:
            msg = json.loads(line)
        except ValueError:
            self._write({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
            return
        items = msg if isinstance(msg, list) else [msg]
        reqs = [m for m in items if isinstance(m, dict) and "method" in m and m.get("id") is not None]
        req_id = reqs[0]["id"] if len(reqs) == 1 and not isinstance(msg, list) else None
        body = line.strip()
        if any(m.get("method") == "initialize" for m in reqs):
            self._init_ids.update(m["id"] for m in reqs if m.get("method") == "initialize")
            self._init_body = body                     # kept to renew the session if the server reaps it
            self.forward(body, req_id, init=True)      # in order: later messages need the session id
        elif reqs:                                     # requests run side by side (one may wait for an approval)
            t = threading.Thread(target=self.forward, args=(body, req_id), daemon=True)
            self._threads = [x for x in self._threads if x.is_alive()] + [t]
            t.start()
        else:                                          # notifications and replies: in order, quick
            self.forward(body, None)

    def run(self, stdin) -> None:
        for line in iter(stdin.readline, b""):
            self.handle_line(line)
        for t in self._threads:                        # the client closed stdin: let quick answers finish
            t.join(timeout=5)
        self.end_session()


def _trace(text: str) -> None:
    """Opt-in debug trace (env PMCP_BRIDGE_TRACE=file): message methods and HTTP status only - never content or token."""
    import os, time
    f = os.environ.get("PMCP_BRIDGE_TRACE")
    if f:
        with open(f, "a", encoding="utf-8") as fh:
            fh.write(f"{time.strftime('%H:%M:%S')} {os.getpid()} {text}" + chr(10))


def _summ(line: bytes) -> str:
    try:
        m = json.loads(line); items = m if isinstance(m, list) else [m]
        return ",".join(f"{i.get('method', 'reply')}#{i.get('id', '-')}" for i in items if isinstance(i, dict))
    except ValueError:
        return "?"


def server_running(port: int, host: str = httpserve.HOST) -> bool:
    try:
        socket.create_connection((host, port), timeout=CONNECT_TIMEOUT_S).close()
        return True
    except OSError:
        return False


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="python -m personal_mcp.bridge",
                                 description="stdio bridge to the shared personal-pc MCP server on 127.0.0.1")
    ap.add_argument("--port", type=int, default=httpserve.DEFAULT_PORT, help="port of the shared server")
    args = ap.parse_args(argv)
    tok = httpserve.read_token()
    if not tok:
        print(f"personal-pc bridge: no token file yet ({httpserve.token_file()}). The person creates it (see the "
              "README, 'Several clients at once') and starts the shared server.", file=sys.stderr, flush=True)
        sys.exit(2)
    if not server_running(args.port):
        print(f"personal-pc bridge: the shared server is not running on {httpserve.url(args.port)}. Start it with "
              "Start-SharedMCP.bat (in the PersonalPCMCP folder), then reconnect this client.",
              file=sys.stderr, flush=True)
        sys.exit(1)
    Bridge(args.port, tok, sys.stdout.buffer).run(sys.stdin.buffer)


if __name__ == "__main__":
    main()
