import os as _os
import tempfile as _tempfile
# Never the real data folder (secrets, approvals): run_offline.py sets a throw-away one; a plain
# "unittest discover" run gets its own here.
_os.environ.setdefault("PERSONAL_MCP_DATA", _tempfile.mkdtemp(prefix="pmcp-test-"))
import time
import unittest
from unittest import mock

from personal_mcp import approvals, mode, safety, sendguard
from personal_mcp.policy import PolicyError

OUTLOOK_SEND = {"app": "outlook", "type": "Button", "name": "Send"}
GMAIL_SEND = {"app": "chrome", "type": "Button", "name": "Send ‪(Ctrl-Enter)‬"}


def clear():
    f = sendguard._file()
    if f.exists():
        f.unlink()


class Classify(unittest.TestCase):
    def test_what_counts_as_a_send(self):
        c = sendguard.classify
        self.assertTrue(c("click_element", {}, OUTLOOK_SEND))
        self.assertTrue(c("click_element", {}, GMAIL_SEND))
        self.assertTrue(c("click_at", {}, {"app": "chrome", "type": "Button", "name": "Submit"}))
        self.assertTrue(c("click_element", {}, {"app": "chrome", "type": "Button", "name": "Book the selected sessions"}))
        self.assertTrue(c("send_keys", {"keys": "^{ENTER}"}, {"app": "outlook"}))
        self.assertTrue(c("send_keys", {"keys": "%s"}, {"app": "outlook"}))
        self.assertTrue(c("send_keys", {"keys": "{ENTER}"}, {"app": "chrome"}))     # Enter submits a web form
        self.assertTrue(c("send_keys", {"keys": "~"}, {"app": "msedge"}))
        self.assertIsNone(c("send_keys", {"keys": "{ENTER}"}, {"app": "word"}))     # a new paragraph, not a send
        self.assertIsNone(c("click_element", {}, {"app": "chrome", "type": "Button", "name": "Posts"}))
        self.assertIsNone(c("click_element", {}, {"app": "outlook", "type": "Button", "name": "Reply"}))
        self.assertIsNone(c("type_text", {"text": "send it"}, None))


class Limits(unittest.TestCase):
    def setUp(self):
        clear()

    def send(self, i, t):
        kw = {"window": "1", "element_id": f"0.{i}"}
        with mock.patch.object(sendguard.time, "time", return_value=t):
            sendguard.check("click_element", kw, f"fp{i}", "Button 'Send'", "L3")
            sendguard.record("click_element", kw, f"fp{i}", "Button 'Send'", "L3")

    def test_gap_per_10_min_and_day(self):
        t0 = 1_000_000.0
        self.send(1, t0)
        with self.assertRaisesRegex(sendguard.LoopGuard, "between them"):
            self.send(2, t0 + 5)                                     # too soon
        self.send(2, t0 + 40)
        self.send(3, t0 + 80)
        with self.assertRaisesRegex(sendguard.LoopGuard, "10 minutes"):
            self.send(4, t0 + 120)                                   # 4th in 10 minutes
        t = t0 + 700
        for i in range(4, 21):                                       # spread out: 3 per 10 minutes
            self.send(i, t)
            t += 201
        with self.assertRaisesRegex(sendguard.LoopGuard, "24 hours"):
            self.send(99, t + 700)
        self.assertEqual(sendguard.status()["limits"]["per_day"], 20)

    def test_same_send_twice(self):
        t0 = 2_000_000.0
        self.send(1, t0)
        with self.assertRaisesRegex(sendguard.LoopGuard, "same send twice"):
            self.send(1, t0 + 600)
        self.send(1, t0 + 3700)                                      # after an hour: allowed again

    def test_repeated_l3_action(self):
        kw = {"window": "1", "x": 0.5, "y": 0.5}
        for _ in range(3):
            sendguard.check("click_at", kw, "same", None, "L3")
            sendguard.record("click_at", kw, "same", None, "L3")
        with self.assertRaisesRegex(sendguard.LoopGuard, "loop"):
            sendguard.check("click_at", kw, "same", None, "L3")
        sendguard.check("click_element", kw, "same", None, "L2")     # L2 actions are not limited

    def test_no_text_kept(self):
        sendguard.record("send_keys", {"window": "1", "keys": "%s"}, "fp", "send shortcut '%s'", "L3")
        self.assertNotIn("text", sendguard._file().read_text(encoding="utf-8"))


class InTheGate(unittest.TestCase):
    """The guard inside server._act: sends are L3, never auto-approved, and limited."""

    def setUp(self):
        from personal_mcp import server
        clear()
        self.s, self.ran = server, []
        self.s.APPROVAL_WAIT_S = 0

    def tearDown(self):
        mode.switch("observer", 0, "test")
        approvals.cancel()
        clear()

    def act(self, i, level="L2", control=OUTLOOK_SEND):
        return self.s._act("click_element", {"window": "1", "element_id": f"0.{i}"}, f"Press Send {i}",
                           safety.Rating(level, "t"), lambda: self.ran.append(i) or "sent", control)

    def test_send_needs_a_click_even_with_auto_approve(self):
        mode.switch("supervisor", 1, "test")
        mode.set_auto("all", 1, "test")
        self.assertIn("WAITING FOR APPROVAL", self.act(1))           # rated L2 by someone: still L3, still asks
        self.assertEqual(self.ran, [])

    def test_user_mode_cannot_send(self):
        mode.switch("user", 1, "test")
        with self.assertRaises(PolicyError):
            self.act(1)

    def test_loop_refused_in_the_gate(self):
        mode.switch("supervisor", 1, "test")
        for i in range(3):                                           # three sends the person approved
            self.s._approved.set(approvals.fingerprint("click_element", {"window": "1", "element_id": f"0.{i}"}))
            with mock.patch.object(sendguard.time, "time", return_value=3_000_000.0 + 40 * i):
                self.assertEqual(self.act(i), "sent")
        self.s._approved.set(None)
        with mock.patch.object(sendguard.time, "time", return_value=3_000_000.0 + 200):
            with self.assertRaisesRegex(PolicyError, "Loop guard"):
                self.act(3)                                          # refused before even asking
        self.assertEqual(self.ran, [0, 1, 2])

    def test_other_actions_unchanged(self):
        mode.switch("supervisor", 1, "test")
        r = self.act(1, "L2", {"app": "word", "type": "Button", "name": "Bold"})
        self.assertIn("sent", r)
        self.assertEqual(sendguard.status()["sends_last_24_h"], 0)


if __name__ == "__main__":
    unittest.main()
