import os as _os
import tempfile as _tempfile
# Never the real data folder (secrets, approvals): run_offline.py sets a throw-away one; a plain
# "unittest discover" run gets its own here.
_os.environ.setdefault("PERSONAL_MCP_DATA", _tempfile.mkdtemp(prefix="pmcp-test-"))
import json
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

if sys.platform == "win32":
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "recorder"))
    import workflow_recorder as wr


def wr_ffmpeg() -> bool:
    try:
        return bool(wr.ffmpeg_exe())
    except Exception:  # noqa: BLE001
        return False


@unittest.skipUnless(sys.platform == "win32", "the Workflow Recorder is Windows-only")
class WorkflowRecorderLogic(unittest.TestCase):
    def test_keys_never_reveal_typed_text(self):
        self.assertEqual(wr.classify_key(ord("A"), set()), ("typing", ""))
        self.assertEqual(wr.classify_key(ord("A"), {"Shift"}), ("typing", ""))
        self.assertEqual(wr.classify_key(0x08, set()), ("typing", ""))          # Backspace is part of typing
        self.assertEqual(wr.classify_key(ord("S"), {"Ctrl"}), ("shortcut", "Ctrl+S"))
        self.assertEqual(wr.classify_key(0x09, {"Alt", "Shift"}), ("shortcut", "Alt+Shift+Tab"))
        self.assertEqual(wr.classify_key(0x0D, set()), ("key", "Enter"))
        self.assertEqual(wr.classify_key(0x09, {"Shift"}), ("key", "Shift+Tab"))
        self.assertEqual(wr.classify_key(0x73, set()), ("key", "F4"))
        self.assertIsNone(wr.classify_key(0xA2, {"Ctrl"}))                      # a modifier alone

    def test_timeline_skips_pauses(self):
        t = wr.Timeline()
        t.begin(100.0)
        t.end(110.0)
        t.begin(200.0)
        t.end(205.0)
        self.assertEqual(t.video_time(105.0), 5.0)
        self.assertIsNone(t.video_time(150.0))                                  # paused
        self.assertEqual(t.video_time(202.0), 12.0)
        self.assertEqual(t.duration(), 15.0)
        self.assertIsNone(t.video_time(99.0))

    def test_describe_mcp(self):
        self.assertEqual(wr.describe_mcp({"tool": "click_element", "args": {"window": "5", "element_id": "0.1",
                                          "expect_type": "Button", "expect_name": "Send"}, "result": "ok"}),
                         "click_element Button 'Send'")
        line = wr.describe_mcp({"tool": "send_keys", "args": {"keys": "<5 chars>"}, "result": "refused",
                                "reason": "L4"})
        self.assertIn("REFUSED", line)
        self.assertIn("asks your approval", wr.describe_mcp({"tool": "approval_requested", "args": {"tool": "x"}}))
        self.assertEqual(wr.mcp_client("Claude Code 2.1 [10270c35]"), "Claude Code 2.1")

    def test_outputs(self):
        ev = [{"t": 0.5, "who": "you", "kind": "click", "text": "Left click", "caption": "[you] Left click",
               "app": "chrome.exe"},
              {"t": 3.0, "who": "step", "kind": "step", "text": "Open the booking", "caption": "Step: Open"},
              {"t": 4.0, "who": "you", "kind": "typing", "text": "typed 7 characters", "chars": 7,
               "caption": "[you] typed 7 characters", "dur": 4.0},
              {"t": 65.2, "who": "agent", "kind": "mcp", "text": "click_element Button 'Save'",
               "caption": "[agent] click_element Button 'Save'"}]
        d = Path(tempfile.mkdtemp())
        wr.write_srt(ev, d / "a.srt")
        srt = (d / "a.srt").read_text(encoding="utf-8")
        self.assertIn("00:00:00,500 --> 00:00:03,000", srt)
        self.assertIn("00:00:04,000 --> 00:00:08,000", srt)
        self.assertTrue(wr.write_chapters(ev, d / "c.txt"))
        self.assertEqual((d / "c.txt").read_text(encoding="utf-8").splitlines(), ["00:00 Start",
                                                                                  "00:03 Open the booking"])
        meta = {"title": "t", "started": "2026-12-07 16:00", "duration": 70, "area": "10x10 at (0, 0)",
                "video": "a.mp4", "mode": "supervisor", "clients": ["Claude Code"]}
        wr.write_timeline(ev, meta, d / "t.md")
        md = (d / "t.md").read_text(encoding="utf-8")
        self.assertIn("your typed characters: 7", md)
        self.assertIn("| 01:05 | agent |", md)

    def test_audit_tail_reads_only_new_lines(self):
        logs = Path(_os.environ["PERSONAL_MCP_DATA"]) / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        f = logs / f"actions-{datetime.now():%Y%m%d}.jsonl"
        f.write_text(json.dumps({"tool": "old"}) + "\n", encoding="utf-8")
        tail = wr.AuditTail()
        with open(f, "a", encoding="utf-8") as h:
            h.write(json.dumps({"tool": "new"}) + "\n" + '{"tool": "half')
        self.assertEqual([r["tool"] for r in tail.read()], ["new"])
        with open(f, "a", encoding="utf-8") as h:
            h.write('"}\n')
        self.assertEqual([r["tool"] for r in tail.read()], ["half"])

    def test_safe_name(self):
        self.assertEqual(wr.safe_name('PPMS: modify booking?'), "PPMS_modify_booking")
        self.assertEqual(wr.safe_name("  "), "workflow")

    # ---- mouse gestures
    @staticmethod
    def _press(g, w, x, y, x2=None, y2=None, button="Left"):
        out = g.feed({"kind": "down", "button": button, "x": x, "y": y, "w": w, "app": "EXCEL.EXE"})
        out += g.feed({"kind": "up", "button": button, "x": x if x2 is None else x2, "y": y if y2 is None else y2,
                       "w": w + 0.05})
        return out

    def test_click_and_double_click(self):
        g = wr.Gestures(dbl_s=0.5)
        (a,) = self._press(g, 10.0, 100, 100)
        self.assertEqual((a[0], a[1]["kind"]), ("new", "click"))
        (b,) = self._press(g, 10.3, 102, 101)
        self.assertEqual(b[0], "upgrade")
        self.assertIs(b[1], a[1])                          # the same event becomes the double-click
        self.assertEqual(wr.gesture_text(b[1]), "Left double-click")
        (c,) = self._press(g, 10.6, 102, 101)              # a third click is a new click
        self.assertEqual((c[0], c[1]["kind"]), ("new", "click"))
        (d,) = self._press(g, 12.0, 102, 101)              # too late for a double-click
        self.assertEqual(d[0], "new")
        (e,) = self._press(g, 12.2, 102, 101, button="Right")   # other button: not a double-click
        self.assertEqual((e[0], wr.gesture_text(e[1])), ("new", "Right click"))

    def test_drag(self):
        g = wr.Gestures()
        (a,) = self._press(g, 1.0, 100, 100, 300, 150)
        self.assertEqual(a[1]["kind"], "drag")
        self.assertEqual(wr.gesture_text(a[1]), "Left drag (100, 100) -> (300, 150)")
        (b,) = self._press(g, 1.2, 100, 100, 105, 104)     # a small wobble is still a click
        self.assertEqual(b[1]["kind"], "click")

    def test_release_without_press_is_ignored(self):
        g = wr.Gestures()
        self.assertEqual(g.feed({"kind": "up", "button": "Left", "x": 1, "y": 1, "w": 1.0}), [])

    def test_scroll_merges_notches(self):
        g = wr.Gestures()
        w = {"kind": "wheel", "delta": -120, "x": 5, "y": 5, "app": "WINWORD.EXE"}
        (a,) = g.feed(dict(w, w=1.0))
        self.assertEqual((a[0], a[2], wr.gesture_text(a[1])), ("scroll", False, "Scroll down (1 notch)"))
        (b,) = g.feed(dict(w, w=1.4))
        (c,) = g.feed(dict(w, w=1.8))
        self.assertTrue(b[2] and c[2])
        self.assertEqual(wr.gesture_text(c[1]), "Scroll down (3 notches)")
        (d,) = g.feed(dict(w, w=1.9, delta=240))           # the other way: a new scroll
        self.assertEqual((d[2], wr.gesture_text(d[1])), (False, "Scroll up (2 notches)"))
        (e,) = g.feed(dict(w, w=5.0, delta=240))           # after a gap: new
        self.assertFalse(e[2])
        (f,) = g.feed(dict(w, w=5.1, delta=120, horizontal=True))
        self.assertEqual(wr.gesture_text(f[1]), "Scroll right (1 notch)")

    # ---- typed text (only when switched on)
    def test_typed_char(self):
        self.assertEqual(wr.typed_char(0x08, 0x0E, False, False), "\b")
        self.assertEqual(wr.typed_char(wr.VK_PACKET, ord("é"), False, False), "é")   # injected Unicode
        self.assertEqual(wr.typed_char(wr.VK_PACKET, 0xD800, False, False), "")      # lone surrogate: dropped
        self.assertEqual(wr.classify_key(wr.VK_PACKET, set()), ("typing", ""))
        self.assertEqual(wr.apply_typed("ab", "\b"), "a")
        self.assertEqual(wr.apply_typed("", "\b"), "")
        self.assertEqual(wr.apply_typed("ab", "c"), "abc")
        layout = wr.user32.LoadKeyboardLayoutW("00000409", 0)            # US English
        self.assertEqual(wr.typed_char(ord("A"), 0x1E, False, False, layout), "a")
        self.assertEqual(wr.typed_char(ord("A"), 0x1E, True, False, layout), "A")
        self.assertEqual(wr.typed_char(ord("A"), 0x1E, False, True, layout), "A")    # Caps Lock
        self.assertEqual(wr.typed_char(ord("1"), 0x02, True, False, layout), "!")

    def test_timeline_with_typed_text_and_gestures(self):
        evs = [{"t": 0.0, "who": "you", "kind": "double-click", "text": "Left double-click", "app": "x"},
               {"t": 1.0, "who": "you", "kind": "drag", "text": "Left drag (1, 2) -> (30, 40)", "app": "x"},
               {"t": 2.0, "who": "you", "kind": "typing", "text": 'typed "hello"', "typed": "hello", "chars": 5}]
        p = Path(tempfile.mkdtemp()) / "t.md"
        wr.write_timeline(evs, {"title": "T", "started": "now", "duration": 3.0, "area": "a", "video": "v.mp4",
                                "mode": ""}, p)
        md = p.read_text(encoding="utf-8")
        self.assertIn("Your clicks and drags: 2", md)
        self.assertIn("typed text logged", md)


@unittest.skipUnless(sys.platform == "win32" and wr_ffmpeg(), "needs Windows and ffmpeg")
class WorkflowRecorderPlayback(unittest.TestCase):
    def setUp(self):
        import subprocess
        self.d = Path(tempfile.mkdtemp())
        self.ts = []
        for i in range(2):   # two 3-s pieces, as a recording with one pause leaves them
            p = self.d / f"p{i}.ts"
            subprocess.run([wr.ffmpeg_exe(), "-loglevel", "quiet", "-f", "lavfi", "-i",
                            "testsrc=size=320x180:rate=15", "-t", "3", "-c:v", "libx264", "-pix_fmt", "yuv420p",
                            "-g", "15", "-f", "mpegts", str(p)], check=True)
            self.ts.append(p)
        self.segs = [(self.ts[0], 0.0, 3.0), (self.ts[1], 3.0, 3.0)]

    def test_frame_at_and_segments(self):
        self.assertEqual(wr.find_segment(self.segs, 4.0)[1], 3.0)
        self.assertIsNone(wr.find_segment(self.segs, 6.5))
        ppm = wr.frame_at(self.ts[1], 1.5, 160)
        self.assertTrue(ppm.startswith(b"P6\n160 90\n"))

    def test_player_crosses_pieces_and_ends(self):
        import time
        pl = wr.Player(lambda: self.segs, 2.0, width=160)
        pl.start()
        pl.join(timeout=15)
        self.assertTrue(pl.reached_end)
        self.assertGreater(pl.t, 5.0)            # played on into the second piece
        self.assertGreater(pl.seq, 20)
        self.assertTrue(pl.latest.startswith(b"P6"))


@unittest.skipUnless(sys.platform == "win32", "the Workflow Recorder is Windows-only")
class RecorderAreaLevels(unittest.TestCase):
    def test_area_specs(self):
        from personal_mcp import server
        rect, label, rating, hwnd = server._recorder_area("rect:10,20,300,200", margin=5)
        self.assertEqual(rect, (5, 15, 310, 210))
        self.assertEqual(rating.level, "L3")
        self.assertIsNone(hwnd)
        rect, label, rating, _ = server._recorder_area("screen")
        self.assertEqual(rating.level, "L3")
        self.assertIn("primary", label)
        for bad in ("", "rect:1,2", "screen:99", "element:nowindow"):
            with self.assertRaises(Exception):
                server._recorder_area(bad)

    def test_logging_typed_text_needs_approval(self):
        from unittest import mock
        from personal_mcp import safety, server
        seen = []
        with mock.patch.object(server, "_recorder_area",
                               return_value=((0, 0, 400, 300), "window X", safety.Rating("L2", "allowed window"), 1)), \
                mock.patch.object(server, "_act", side_effect=lambda *a, **k: seen.append(a[3]) or "ok"):
            server.recorder_start(name="t", area="window:1")
            server.recorder_start(name="t", area="window:1", log_text=True)
            server.recorder_start(name="t", area="window:1", log_text=True, log_input=False)
        self.assertEqual([r.level for r in seen], ["L2", "L3", "L2"])
        self.assertIn("typed text", seen[1].basis)

    def test_tools_have_levels(self):
        from personal_mcp import safety
        for t in ("recorder_status", "recorder_open", "recorder_area", "recorder_start", "recorder_mark",
                  "recorder_pause", "recorder_stop", "recorder_view", "recorder_events"):
            self.assertTrue(safety.tool_level(t), t)


if __name__ == "__main__":
    unittest.main()
