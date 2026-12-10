import os as _os
import tempfile as _tempfile
# Never the real data folder (secrets, approvals): run_offline.py sets a throw-away one; a plain
# "unittest discover" run gets its own here.
_os.environ.setdefault("PERSONAL_MCP_DATA", _tempfile.mkdtemp(prefix="pmcp-test-"))
import json
import os
import time
import unittest

from personal_mcp import approvals, mode, policy
from personal_mcp.paths import data_dir, sub
from personal_mcp.policy import Policy, PolicyError


class PolicyChecks(unittest.TestCase):
    def setUp(self):
        self.p = Policy()

    def test_unregistered_blocked(self):
        self.assertEqual(self.p.tier_for("notepad.exe", "Notepad", "x"), "blocked")
        self.assertEqual(self.p.tier_for("KeePass.exe", "x", "x"), "blocked")
        with self.assertRaises(PolicyError):
            self.p.require("observe", "notepad.exe", "Notepad", "x")

    def test_explorer_only_folder_windows(self):
        self.assertEqual(self.p.tier_for("explorer.exe", "CabinetWClass", "Documents"), "interact")
        for cls in ("Shell_TrayWnd", "Progman", "#32770", "OperationStatusWindow"):
            self.assertEqual(self.p.tier_for("explorer.exe", cls, "x"), "blocked", cls)

    def test_private_titles_blocked(self):
        for t in ["Chase Bank - Google Chrome", "Bitwarden", "New InPrivate tab - Microsoft Edge", "MyChart - Home"]:
            self.assertEqual(self.p.tier_for("msedge.exe", "Chrome_WidgetWin_1", t), "blocked", t)
        self.assertEqual(self.p.tier_for("msedge.exe", "Chrome_WidgetWin_1", "University News - Microsoft Edge"), "interact")

    def test_own_process_blocked(self):
        self.assertEqual(self.p.tier_for("WINWORD.EXE", "OpusApp", "Doc", pid=os.getpid()), "blocked")

    def test_readonly_switch(self):
        f = data_dir() / "READONLY"
        f.write_text("x")
        try:
            self.assertEqual(self.p.tier_for("WINWORD.EXE", "OpusApp", "Doc"), "observe")
            self.assertEqual(mode.mode(), "observer")
        finally:
            f.unlink()

    def test_audit_has_no_content(self):
        policy.audit("set_text", {"window": "123", "text": "my secret letter", "keys": "^s",
                                  "expect_name": "x" * 100}, "ok")
        f = sub("logs") / f"actions-{time.strftime('%Y%m%d')}.jsonl"
        rec = json.loads(f.read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual(rec["args"]["text"], "<16 chars>")
        self.assertEqual(rec["args"]["keys"], "<2 chars>")
        self.assertLessEqual(len(rec["args"]["expect_name"]), 40)
        self.assertNotIn("secret", f.read_text(encoding="utf-8"))


class Modes(unittest.TestCase):
    def tearDown(self):
        mode.switch("observer", 0, "test")

    def test_default_observer(self):
        mode.switch("observer", 0, "test")
        self.assertEqual(mode.mode(), "observer")
        self.assertEqual([mode.decide(l) for l in ("L0", "L1", "L2", "L3", "L4")],
                         ["run", "run", "refuse", "refuse", "refuse"])

    def test_user(self):
        mode.switch("user", 1, "test")
        self.assertEqual([mode.decide(l) for l in ("L1", "L2", "L3", "L4")], ["run", "run", "refuse", "refuse"])

    def test_supervisor(self):
        mode.switch("supervisor", 1, "test")
        self.assertEqual([mode.decide(l) for l in ("L2", "L3", "L4")], ["run", "approve", "refuse"])

    def test_expires_and_caps(self):
        st = mode.switch("supervisor", 100, "test")
        self.assertLessEqual(st["minutes_left"], mode.MAX_HOURS["supervisor"] * 60)
        self.assertGreater(mode.switch("supervisor", 12, "test")["minutes_left"], 11.9 * 60)   # supervisor: up to 12 h
        self.assertLessEqual(mode.switch("user", 12, "test")["minutes_left"], 8 * 60)        # user stays at 8 h
        mode.switch("supervisor", 12, "test")
        self.assertLessEqual(mode.set_auto("cluster", 12, "test")["minutes_left"], mode.AUTO_MAX_HOURS * 60)
        mode.auto_off("test")
        st = mode.switch("supervisor", 100, "test")
        f = sub("state") / "mode.json"
        d = json.loads(f.read_text())
        d["until"] = time.time() - 1
        f.write_text(json.dumps(d))
        self.assertEqual(mode.mode(), "observer")

    def test_hand_edited_bad_mode(self):
        (sub("state") / "mode.json").write_text(json.dumps({"mode": "admin", "until": time.time() + 999}))
        self.assertEqual(mode.mode(), "observer")


class Approvals(unittest.TestCase):
    def setUp(self):
        from personal_mcp import server
        self.s = server
        self.ran = []
        self.s.IMPLS["fake_tool"] = lambda **kw: self.s._act("fake_tool", kw, "fake action",
                                                              __import__("personal_mcp.safety").safety.Rating("L3", "t"),
                                                              lambda: self.ran.append(kw) or "did it")
        self.s.APPROVAL_WAIT_S = 0
        mode.switch("supervisor", 1, "test")

    def tearDown(self):
        mode.switch("observer", 0, "test")
        self.s.IMPLS.pop("fake_tool", None)

    def test_flow(self):
        out = self.s.IMPLS["fake_tool"](a=1)
        self.assertIn("WAITING FOR APPROVAL", out)
        self.assertEqual(self.ran, [])
        tok = out.split('token="')[1].split('"')[0]
        self.assertEqual([r["token"] for r in approvals.pending()], [tok])
        approvals.decide(tok, True, "person")
        res = self.s._finish(tok, approvals.wait(tok, 1))
        self.assertIn("APPROVED", res)
        self.assertEqual(self.ran, [{"a": 1}])
        with self.assertRaises(ValueError):  # used once
            self.s._finish(tok, {"approved": True})

    def test_reject(self):
        out = self.s.IMPLS["fake_tool"](a=2)
        tok = out.split('token="')[1].split('"')[0]
        approvals.decide(tok, False, "person", "not now")
        self.assertIn("REJECTED", self.s._finish(tok, approvals.wait(tok, 1)))
        self.assertEqual(self.ran, [])

    def test_mismatched_approval(self):
        out = self.s.IMPLS["fake_tool"](a=3)
        tok = out.split('token="')[1].split('"')[0]
        approvals.decide(tok, True, "person")
        d = approvals.wait(tok, 1)
        d["fingerprint"] = "0" * 64
        with self.assertRaises(PolicyError):
            self.s._finish(tok, d)
        self.assertEqual(self.ran, [])

    def test_mode_dropped_before_run(self):
        out = self.s.IMPLS["fake_tool"](a=4)
        tok = out.split('token="')[1].split('"')[0]
        approvals.decide(tok, True, "person")
        mode.switch("user", 1, "test")
        with self.assertRaises(PolicyError):
            self.s._finish(tok, approvals.wait(tok, 1))
        self.assertEqual(self.ran, [])

    def test_l3_refused_outside_supervisor(self):
        mode.switch("user", 1, "test")
        with self.assertRaises(PolicyError):
            self.s.IMPLS["fake_tool"](a=5)

    def test_bad_token(self):
        with self.assertRaises(ValueError):
            approvals.wait("../x", 0)


if __name__ == "__main__":
    unittest.main()


class AutoApprove(unittest.TestCase):
    def setUp(self):
        from personal_mcp import server, safety
        self.s, self.ran = server, []
        self.act = lambda tool, level="L3": self.s._act(tool, {"x": 1}, f"{tool} action", safety.Rating(level, "t"),
                                                        lambda: self.ran.append(tool) or "did it")
        self.s.APPROVAL_WAIT_S = 0

    def tearDown(self):
        mode.switch("observer", 0, "test")
        approvals.cancel()

    def test_needs_supervisor(self):
        mode.switch("user", 1, "test")
        with self.assertRaises(ValueError):
            mode.set_auto("all", 1, "test")
        self.assertFalse(mode.auto_state()["on"])

    def test_cluster_scope(self):
        mode.switch("supervisor", 1, "test")
        mode.set_auto("cluster", 1, "test")
        self.assertIn("AUTO-APPROVED", self.act("cluster_submit"))
        self.assertIn("WAITING FOR APPROVAL", self.act("click_element"))   # outside the scope: still asks
        self.assertEqual(self.ran, ["cluster_submit"])

    def test_never_auto(self):
        mode.switch("supervisor", 1, "test")
        mode.set_auto("all", 1, "test")
        self.assertIn("AUTO-APPROVED", self.act("send_keys"))
        for t in ("cluster_remove", "cluster_connect"):
            self.assertIn("WAITING FOR APPROVAL", self.act(t))
        with self.assertRaises(policy.PolicyError):
            self.act("cluster_submit", "L4")
        self.assertEqual(self.ran, ["send_keys"])

    def test_ends_with_supervisor_stop_and_time(self):
        mode.switch("supervisor", 1, "test")
        mode.set_auto("all", 5, "test")
        self.assertLessEqual(mode.auto_state()["minutes_left"], 60)          # never outlives the mode
        mode.switch("user", 1, "test")
        self.assertFalse(mode.auto_state()["on"])
        mode.switch("supervisor", 1, "test")
        self.assertFalse(mode.auto_state()["on"])                            # does not come back by itself
        mode.set_auto("all", 1, "test")
        f = data_dir() / "READONLY"
        f.write_text("x")
        try:
            self.assertFalse(mode.auto_state()["on"])
        finally:
            f.unlink()
        af = sub("state") / "auto_approve.json"
        d = json.loads(af.read_text())
        d["until"] = time.time() - 1
        af.write_text(json.dumps(d))
        self.assertFalse(mode.auto_state()["on"])
        self.assertIn("WAITING FOR APPROVAL", self.act("cluster_submit"))
