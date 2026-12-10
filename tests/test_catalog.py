"""The control catalogue (personal_mcp/catalog.py): what is kept, suggestions, merging, bulk levels, server hooks.
Temp data folder and a temp control_levels.yaml only: the person's real levels are never touched."""
import os as _os
import tempfile as _tempfile
# Never the real data folder (secrets, approvals): run_offline.py sets a throw-away one; a plain
# "unittest discover" run gets its own here.
_os.environ.setdefault("PERSONAL_MCP_DATA", _tempfile.mkdtemp(prefix="pmcp-test-"))
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from personal_mcp import catalog, safety  # noqa: E402


class TempLevels(unittest.TestCase):
    def setUp(self):
        self.levels = Path(tempfile.mkdtemp()) / "control_levels.yaml"
        self.levels.write_text("# test levels\ncontrols: []\n", encoding="utf-8")
        self.p = mock.patch.object(safety, "CONTROLS_FILE", self.levels)
        self.p.start()
        catalog.flush()
        if catalog.catalog_file().exists():
            catalog.catalog_file().unlink()

    def tearDown(self):
        self.p.stop()


class Keep(unittest.TestCase):
    def test_only_commands_without_content(self):
        self.assertTrue(catalog.keep("Button", "Bold"))
        self.assertTrue(catalog.keep("MenuItem", "Save as..."))
        for t, n in (("ListItem", "Budget 2026"), ("Edit", "Subject"), ("TabItem", "plan.py. Unmodified."),
                     ("Button", "report.docx"), ("Hyperlink", "me@example.org"), ("Button", "Invoice 123456"),
                     ("Button", "https://x.org"), ("Button", r"C:\Users\me\x"), ("Button", ""),
                     ("Button", "x" * 41)):
            self.assertFalse(catalog.keep(t, n), (t, n))


class Suggest(unittest.TestCase):
    def test_suggestions(self):
        self.assertEqual(catalog.suggest("word", "Button", "Bold", [])[0], "L2")
        self.assertEqual(catalog.suggest("word", "Button", "Zoom In", [])[0], "L1")
        self.assertEqual(catalog.suggest("word", "MenuItem", "File", [])[0], "L1")
        self.assertIsNone(catalog.suggest("word", "Button", "File", []))           # a button named File: unknown
        self.assertIsNone(catalog.suggest("word", "CheckBox", "Bold", []))         # settings: the person decides
        self.assertIsNone(catalog.suggest("word", "Button", "Frobnicate", []))
        self.assertIsNone(catalog.suggest("word", "Button", "Reset", []))

    def test_same_control_rated_in_another_app(self):
        person = [{"app": "excel", "type": "Button", "name": "Frobnicate", "level": "L2"},
                  {"app": "powerpoint", "type": "Button", "name": "Frobnicate", "level": "L3"}]
        lvl, why = catalog.suggest("word", "Button", "Frobnicate", person)
        self.assertEqual(lvl, "L3")                                                # the most careful one
        self.assertIn("excel", why)


class Catalogue(TempLevels):
    def test_record_merge_and_review(self):
        n = catalog.record_nodes("word", [{"type": "Button", "name": "Bold", "aid": "b1"},
                                          {"type": "Button", "name": "Bold"},     # same read: once
                                          {"type": "ListItem", "name": "my email subject"},
                                          {"type": "Button", "name": "Frobnicate"},
                                          {"type": "Button", "name": "Save"}])
        self.assertEqual(n, 3)
        catalog.record("word", [{"type": "Button", "name": "Frobnicate"}], wanted=True)
        catalog.flush()
        catalog.record_nodes("word", [{"type": "Button", "name": "Bold"}])
        catalog.flush()
        data = catalog.load()
        bold = next(c for c in data.values() if c["name"] == "Bold")
        self.assertEqual((bold["seen"], bold.get("aid")), (2, "b1"))
        text = catalog.catalog_file().read_text(encoding="utf-8")
        self.assertNotIn("my email subject", text)
        rows = catalog.review()
        self.assertEqual(rows[0]["name"], "Frobnicate")                            # wanted first
        self.assertEqual(rows[0]["wanted"], 1)
        save = next(r for r in rows if r["name"] == "Save")
        self.assertFalse(save["unrated"])                                          # a supervisor rule rates it
        self.assertEqual(next(r for r in rows if r["name"] == "Bold")["suggested"], "L2")

    def test_bulk_levels_rate_them(self):
        catalog.record_nodes("word", [{"type": "Button", "name": "Bold"}, {"type": "Button", "name": "Italic"}])
        safety.set_control_levels([("word", "Button", "Bold", "L2"), ("word", "Button", "Italic", "L2")], "tester")
        self.assertEqual(len(safety.person_levels()), 2)
        self.assertTrue(self.levels.read_text(encoding="utf-8").startswith("# test levels"))
        self.assertFalse(any(r["unrated"] for r in catalog.review()))
        safety.set_control_level("word", "Button", "Bold", "L3", "tester")         # replaces, not duplicates
        self.assertEqual(len(safety.person_levels()), 2)
        with self.assertRaises(ValueError):
            safety.set_control_levels([("word", "Button", "Bold", "L4")], "tester")

    def test_agent_asking_for_unrated_control_counts_as_wanted(self):
        from personal_mcp import server
        with mock.patch.object(server.mode, "decide", return_value="refuse"), mock.patch.object(server, "audit"):
            with self.assertRaises(server.PolicyError):
                server._act("click_element", {"x": 1}, "Press Button 'Frobnicate'",
                            safety.Rating("L3", "not rated yet"), lambda: "ran",
                            {"app": "word", "type": "Button", "name": "Frobnicate"})
        catalog.flush()
        self.assertEqual(next(iter(catalog.load().values()))["wanted"], 1)

    def test_tool(self):
        from personal_mcp import server
        self.assertIn("scan_controls", server.TOOL_NAMES)
        self.assertEqual(safety.tool_level("scan_controls")["level"], "L0")


@unittest.skipUnless(sys.platform == "win32", "UI Automation")
class ScanWindow(unittest.TestCase):
    def test_reads_a_whole_window_at_once(self):
        import win32con
        import win32gui
        hwnd = win32gui.CreateWindow("STATIC", "catalog scan test", win32con.WS_OVERLAPPEDWINDOW | win32con.WS_VISIBLE, 0, 0, 300, 200,
                                     0, 0, 0, None)
        for i, name in enumerate(("Bold", "Zoom In", "Frobnicate")):
            win32gui.CreateWindow("BUTTON", name, win32con.WS_CHILD | win32con.WS_VISIBLE, 10, 10 + 30 * i, 120, 25,
                                  hwnd, 0, 0, None)
        win32gui.PumpWaitingMessages()
        try:
            t = time.time()
            found = catalog.scan_window(hwnd)
            self.assertLess(time.time() - t, 5)
            names = {(c["type"], c["name"]) for c in found}
            self.assertIn(("Button", "Bold"), names)
            self.assertIn(("Button", "Frobnicate"), names)
        finally:
            win32gui.DestroyWindow(hwnd)


if __name__ == "__main__":
    unittest.main()
