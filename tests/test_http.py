import os as _os
import tempfile as _tempfile
# Never the real data folder (secrets, approvals): run_offline.py sets a throw-away one; a plain
# "unittest discover" run gets its own here.
_os.environ.setdefault("PERSONAL_MCP_DATA", _tempfile.mkdtemp(prefix="pmcp-test-"))
import asyncio
import contextlib
import datetime as dt
import io
import json
import socket
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from personal_mcp import approvals, caller, httpserve, mode, policy, safety
from personal_mcp.caller import Caller, DesktopLease
from personal_mcp.paths import sub

TOKEN = "0123456789abcdef" * 4


def _asgi(app, method="POST", headers=None, peer="127.0.0.1", path="/mcp") -> int:
    """Run one request through an ASGI app; returns the HTTP status."""
    hs = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    scope = {"type": "http", "method": method, "path": path, "raw_path": path.encode(), "query_string": b"",
             "headers": hs, "client": (peer, 50000), "server": ("127.0.0.1", 8765), "scheme": "http",
             "http_version": "1.1", "root_path": ""}
    sent = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(m):
        sent.append(m)
    asyncio.run(app(scope, receive, send))
    return next(m["status"] for m in sent if m["type"] == "http.response.start")


async def _ok_app(scope, receive, send):
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"ok"})


def _ok_headers(**extra):
    return {"host": "127.0.0.1:8765", "authorization": f"Bearer {TOKEN}", **extra}


def _last_audit() -> list[dict]:
    f = sub("logs") / f"actions-{dt.datetime.now():%Y%m%d}.jsonl"
    return [json.loads(x) for x in f.read_text(encoding="utf-8").splitlines()]


class TokenAndHost(unittest.TestCase):
    def setUp(self):
        self.app = httpserve.Guard(_ok_app, TOKEN)

    def test_good_token(self):
        self.assertEqual(_asgi(self.app, headers=_ok_headers()), 200)
        self.assertEqual(_asgi(self.app, headers=_ok_headers(host="localhost:8765", origin="http://localhost:3000")),
                         200)

    def test_bad_or_missing_token(self):
        self.assertEqual(_asgi(self.app, headers={"host": "127.0.0.1:8765"}), 401)
        self.assertEqual(_asgi(self.app, headers=_ok_headers(authorization="Bearer wrong")), 401)
        self.assertEqual(_asgi(self.app, headers=_ok_headers(authorization=f"Bearer {TOKEN}x")), 401)
        self.assertEqual(_asgi(self.app, headers=_ok_headers(authorization=f"Basic {TOKEN}")), 401)
        self.assertEqual(_asgi(self.app, headers=_ok_headers(authorization=TOKEN)), 401)

    def test_refused_requests_never_log_the_token(self):
        _asgi(self.app, headers=_ok_headers(authorization="Bearer wrong-secret-xyz"))
        self.assertNotIn("wrong-secret-xyz", json.dumps(_last_audit()))

    def test_host_and_origin(self):
        self.assertEqual(_asgi(self.app, headers=_ok_headers(host="evil.example:8765")), 421)
        self.assertEqual(_asgi(self.app, headers=_ok_headers(host="localhost.evil.example:8765")), 421)
        self.assertEqual(_asgi(self.app, headers=_ok_headers(host="")), 421)
        self.assertEqual(_asgi(self.app, headers=_ok_headers(origin="http://evil.example")), 403)
        self.assertEqual(_asgi(self.app, headers=_ok_headers(origin="https://127.0.0.1.evil.example:1")), 403)
        self.assertEqual(_asgi(self.app, headers=_ok_headers(), peer="10.0.0.5"), 403)

    def test_localhost_only(self):
        from personal_mcp import server
        with self.assertRaises(ValueError):
            httpserve.make_server(server.mcp, TOKEN, 8765, host="0.0.0.0")
        with self.assertRaises(ValueError):
            httpserve.Guard(_ok_app, "")


class TokenFile(unittest.TestCase):
    def setUp(self):
        self.dir = Path(_tempfile.mkdtemp(prefix="pmcp-tok-"))
        self.file = self.dir / "mcp_http_token.txt"
        self.patch = mock.patch.object(httpserve, "token_file", lambda: self.file)
        self.patch.start()

    def tearDown(self):
        self.patch.stop()

    def test_missing_file_explains(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertIsNone(httpserve.load_token())
        self.assertIn(str(self.file), err.getvalue())
        self.assertIn("RandomNumberGenerator", err.getvalue())

    def test_short_token_refused(self):
        self.file.write_text("short\n", encoding="utf-8")
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertIsNone(httpserve.load_token())

    def test_token_read(self):
        self.file.write_text(f"MCP_HTTP_TOKEN={TOKEN}\n", encoding="utf-8")
        self.assertEqual(httpserve.load_token(), TOKEN)

    def test_server_refuses_to_start_without_token(self):
        from personal_mcp import server
        with mock.patch.object(server, "_claim_single_instance", side_effect=AssertionError("must not claim")), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            with self.assertRaises(SystemExit) as cm:
                server.main(["--http"])
        self.assertEqual(cm.exception.code, 2)
        self.assertIn(str(self.file), err.getvalue())

    def test_second_server_exits_already_running(self):
        from personal_mcp import server
        self.file.write_text(TOKEN, encoding="utf-8")
        with mock.patch.object(server, "_claim_single_instance", return_value=False), \
                self.assertRaises(SystemExit) as cm:
            server.main(["--http"])
        self.assertEqual(cm.exception.code, server.EXIT_ALREADY_RUNNING)

    def test_bridge_refuses_without_token(self):
        from personal_mcp import bridge
        with contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit) as cm:
            bridge.main([])
        self.assertEqual(cm.exception.code, 2)
        self.assertIn(str(self.file), err.getvalue())

    def test_bridge_refuses_when_server_not_running(self):
        from personal_mcp import bridge
        self.file.write_text(TOKEN, encoding="utf-8")
        with contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit) as cm:
            bridge.main(["--port", str(_free_port())])
        self.assertEqual(cm.exception.code, 1)
        self.assertIn("not running", err.getvalue())


class Lease(unittest.TestCase):
    def setUp(self):
        self.now = [1000.0]
        self.lease = DesktopLease(idle_s=300, clock=lambda: self.now[0])
        self.a = Caller("claude-code", "2.1", "aaaa1111", "http")
        self.b = Caller("codex-mcp-client", "0.5", "bbbb2222", "http")

    def test_second_client_refused_until_idle(self):
        self.assertIsNone(self.lease.claim(self.a))
        msg = self.lease.claim(self.b)
        self.assertIn("in use by Claude Code", msg)
        self.assertIn("5 minutes", msg)
        self.now[0] += 200
        self.assertIsNone(self.lease.claim(self.a))       # the holder keeps it and resets the idle time
        self.now[0] += 299
        self.assertIsNotNone(self.lease.claim(self.b))
        self.now[0] += 1
        self.assertIsNone(self.lease.claim(self.b))       # idle for 5 minutes: free
        self.assertIn("in use by Codex", self.lease.claim(self.a))

    def test_touch_and_disconnect(self):
        self.lease.claim(self.a)
        self.now[0] += 290
        self.lease.touch(self.a)
        self.now[0] += 100
        self.assertIsNotNone(self.lease.claim(self.b))
        self.assertFalse(self.lease.release_session("bbbb2222"))
        self.assertTrue(self.lease.release_session("aaaa1111"))
        self.assertIsNone(self.lease.claim(self.b))

    def test_guard_frees_lease_on_delete(self):
        lease = DesktopLease()
        lease.claim(self.a)
        with mock.patch.object(caller, "LEASE", lease):
            app = httpserve.Guard(_ok_app, TOKEN)
            _asgi(app, "DELETE", _ok_headers(**{"mcp-session-id": "bbbb2222"}))
            self.assertTrue(lease.state()["held"])
            _asgi(app, "DELETE", _ok_headers(**{"mcp-session-id": "aaaa1111"}))
            self.assertFalse(lease.state()["held"])

    def test_stdio_client_always_holds(self):
        lease = DesktopLease()
        self.assertIsNone(lease.claim(Caller()))
        self.assertIsNone(lease.claim(Caller(name="claude-code")))   # stdio: one client, whatever its name

    def test_desktop_tool_refused_for_other_client(self):
        from personal_mcp import server
        lease = DesktopLease()
        lease.claim(self.a)
        with mock.patch.object(caller, "LEASE", lease):
            tok = caller.CURRENT.set(self.b)
            try:
                out = server.reveal(window="no-such-window-xyz", element_id="0")
            finally:
                caller.CURRENT.reset(tok)
        self.assertIn("REFUSED BY SAFETY POLICY", out)
        self.assertIn("Desktop control is in use by Claude Code", out)


class Identity(unittest.TestCase):
    def tearDown(self):
        mode.switch("observer", 0, "test")
        approvals.cancel()

    def test_audit_records_client(self):
        tok = caller.CURRENT.set(Caller("claude-code", "2.1.0", "abcdef0123456789", "http"))
        try:
            policy.audit("identity_test", {}, "ok")
        finally:
            caller.CURRENT.reset(tok)
        rec = [r for r in _last_audit() if r["tool"] == "identity_test"][-1]
        self.assertEqual(rec["client"], "Claude Code 2.1.0 [abcdef01]")

    def test_approval_says_who_asked_and_belongs_to_it(self):
        from personal_mcp import server
        server.APPROVAL_WAIT_S = 0
        mode.switch("supervisor", 1, "test")
        a, b = Caller("claude-code", "2.1", "s-aaaa", "http"), Caller("claude-ai", "0.9", "s-bbbb", "http")
        tok = caller.CURRENT.set(a)
        try:
            out = server._act("fake_tool", {"x": 1}, "fake action", safety.Rating("L3", "t"), lambda: "did it")
        finally:
            caller.CURRENT.reset(tok)
        self.assertIn("WAITING FOR APPROVAL", out)
        req = approvals.pending()[-1]
        self.assertEqual(req["desc"], "Claude Code 2.1 [s-aaaa] asked: fake action")
        self.assertEqual(req["client"], "Claude Code 2.1 [s-aaaa]")
        token = out.split('token="')[1].split('"')[0]
        tok = caller.CURRENT.set(b)
        try:
            self.assertIn("another client", server.check_approval(token=token, wait_s=0))
            self.assertIn("Withdrew 0", server.cancel_action())        # can't withdraw another client's request
        finally:
            caller.CURRENT.reset(tok)
        self.assertIn(token, server.PENDING)
        server.PENDING.pop(token, None)


class InProcessIdentity(unittest.TestCase):
    """The middleware names the client in stdio-style (in-process) use too, for both protocol eras."""

    def _call(self, mode_: str) -> dict:
        import anyio
        from mcp import Client
        from mcp_types import Implementation
        from personal_mcp import server

        async def go():
            async with Client(server.mcp, mode=mode_, client_info=Implementation(name="claude-code", version="9.9")) as c:
                await c.call_tool("operating_mode", {})
        anyio.run(go)
        return [r for r in _last_audit() if r["tool"] == "operating_mode"][-1]

    def test_legacy_handshake(self):
        self.assertEqual(self._call("legacy")["client"], "Claude Code 9.9")

    def test_modern(self):
        self.assertEqual(self._call("auto")["client"], "Claude Code 9.9")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class EndToEnd(unittest.TestCase):
    """The real MCP app on a free localhost port, used through two bridges (two clients)."""

    @classmethod
    def setUpClass(cls):
        from personal_mcp import server
        cls.port = _free_port()
        cls.srv = httpserve.make_server(server.mcp, TOKEN, cls.port)
        cls.thread = threading.Thread(target=cls.srv.run, daemon=True)
        cls.thread.start()
        for _ in range(100):
            if cls.srv.started:
                break
            time.sleep(0.05)
        assert cls.srv.started, "test server did not start"

    @classmethod
    def tearDownClass(cls):
        cls.srv.should_exit = True
        cls.thread.join(10)

    def setUp(self):
        self.lease = mock.patch.object(caller, "LEASE", DesktopLease())
        self.lease.start()
        self.ids = 0

    def tearDown(self):
        self.lease.stop()

    def _client(self, name, version="1.0"):
        from personal_mcp import bridge
        out = io.BytesIO()
        b = bridge.Bridge(self.port, TOKEN, out, err=io.StringIO())
        self._send(b, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                     "clientInfo": {"name": name, "version": version}})
        b.handle_line(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}).encode())
        return b, out

    def _send(self, b, method, params):
        self.ids += 1
        b.handle_line(json.dumps({"jsonrpc": "2.0", "id": self.ids, "method": method, "params": params}).encode())
        for t in b._threads:
            t.join(30)
        return self.ids

    def _reply(self, out, rid) -> dict:
        for line in out.getvalue().splitlines():
            m = json.loads(line)
            if m.get("id") == rid:
                return m
        self.fail(f"no reply to {rid}: {out.getvalue()[:500]!r}")

    def _tool_text(self, b, out, name, args) -> str:
        rid = self._send(b, "tools/call", {"name": name, "arguments": args})
        m = self._reply(out, rid)
        self.assertIn("result", m, m)
        return "".join(c.get("text", "") for c in m["result"]["content"])

    def test_bridge_forwarding_identity_and_lease(self):
        a, out_a = self._client("claude-ai", "0.9")
        self.assertTrue(a.session)
        self.assertTrue(a.protocol)
        init = json.loads(out_a.getvalue().splitlines()[0])
        self.assertEqual(init["result"]["serverInfo"]["name"], "personal-pc")
        rid = self._send(a, "tools/list", {})
        names = {t["name"] for t in self._reply(out_a, rid)["result"]["tools"]}
        self.assertIn("operating_mode", names)

        self.assertIn('"mode"', self._tool_text(a, out_a, "operating_mode", {}))
        rec = [r for r in _last_audit() if r["tool"] == "operating_mode"][-1]
        self.assertEqual(rec["client"], f"Claude Desktop 0.9 [{a.session[:8]}]")

        # client A takes desktop control (the window does not exist; the lease is taken first)
        self.assertNotIn("in use by", self._tool_text(a, out_a, "hide_popups", {"window": "no-such-window-xyz"}))
        b, out_b = self._client("codex-mcp-client", "0.5")
        self.assertNotEqual(a.session, b.session)
        self.assertIn("Desktop control is in use by Claude Desktop",
                      self._tool_text(b, out_b, "hide_popups", {"window": "no-such-window-xyz"}))
        self.assertIn('"mode"', self._tool_text(b, out_b, "operating_mode", {}))   # reading is shared
        a.end_session()                                                          # A disconnects
        self.assertNotIn("in use by", self._tool_text(b, out_b, "hide_popups", {"window": "no-such-window-xyz"}))
        b.end_session()

    def test_probe_before_initialize_does_not_poison_the_session(self):
        """Claude Code sends server/discover first; the server answers with an error plus a throw-away session id and
        ends that session at once. The bridge must not keep it: the real initialize starts fresh (2026-10-19 bug)."""
        from personal_mcp import bridge
        out = io.BytesIO()
        b = bridge.Bridge(self.port, TOKEN, out, err=io.StringIO())
        b.handle_line(b'{"jsonrpc":"2.0","id":"probe-1","method":"server/discover","params":{}}')
        for t in b._threads:
            t.join(30)
        probe = self._reply(out, "probe-1")
        self.assertIn("error", probe)
        self.assertEqual(b.session, "")                    # no session adopted from a failed request
        self._send(b, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                     "clientInfo": {"name": "claude-code", "version": "2"}})
        self.assertTrue(b.session)
        b.handle_line(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}).encode())
        rid = self._send(b, "tools/list", {})
        self.assertIn("result", self._reply(out, rid))
        b.end_session()

    def test_session_reaped_by_server_is_renewed(self):
        """The library ends sessions idle for 30 min; the bridge renews with the stored initialize and retries."""
        import http.client
        b, out = self._client("claude-code", "2")
        old = b.session
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)     # end it behind the bridge's back
        conn.request("DELETE", "/mcp", headers=b._headers()); conn.getresponse().read(); conn.close()
        rid = self._send(b, "tools/list", {})
        self.assertIn("result", self._reply(out, rid))
        self.assertTrue(b.session)
        self.assertNotEqual(b.session, old)
        b.end_session()

    def test_wrong_token_gets_an_error_reply(self):
        from personal_mcp import bridge
        out = io.BytesIO()
        b = bridge.Bridge(self.port, "x" * 40, out, err=io.StringIO())
        b.handle_line(b'{"jsonrpc":"2.0","id":7,"method":"initialize","params":{"protocolVersion":"2025-06-18",'
                      b'"capabilities":{},"clientInfo":{"name":"t","version":"1"}}}')
        m = json.loads(out.getvalue().splitlines()[0])
        self.assertEqual(m["id"], 7)
        self.assertIn("401", m["error"]["message"])


if __name__ == "__main__":
    unittest.main()
