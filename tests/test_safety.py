import os as _os
import tempfile as _tempfile
# Never the real data folder (secrets, approvals): run_offline.py sets a throw-away one; a plain
# "unittest discover" run gets its own here.
_os.environ.setdefault("PERSONAL_MCP_DATA", _tempfile.mkdtemp(prefix="pmcp-test-"))
import shutil
import tempfile
import unittest
from pathlib import Path

from personal_mcp import safety
from personal_mcp.policy import Policy


class SafetyRules(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.orig = safety.CONTROLS_FILE
        safety.CONTROLS_FILE = self.tmp / "control_levels.yaml"
        shutil.copy(self.orig, safety.CONTROLS_FILE)
        p = Policy()
        self.word, self.explorer, self.outlook = p.app_for("WINWORD.EXE"), p.app_for("explorer.exe"), p.app_for("OUTLOOK.EXE")

    def tearDown(self):
        safety.CONTROLS_FILE = self.orig
        shutil.rmtree(self.tmp, ignore_errors=True)

    def lvl(self, app, ctype, name):
        return safety.rate_control(app, ctype, name).level

    def test_never(self):
        for name in ["Delete", "Permanently delete", "Empty Recycle Bin", "Don't Save", "Don’t Save", "Discard",
                     "Replace the file in the destination", "Overwrite", "Remove", "Buy now", "Uninstall",
                     "Clear browsing data", "Change password", "Delete folder"]:
            self.assertEqual(self.lvl(self.word, "Button", name), "L4", name)
        self.assertEqual(self.lvl(self.word, "MenuItem", "Delete"), "L4")

    def test_not_falsely_never(self):
        for name in ["Format Painter", "Replace", "Bold", "Paste", "Find", "Reply"]:
            self.assertNotEqual(self.lvl(self.word, "Button", name), "L4", name)

    def test_supervisor(self):
        for name in ["Save", "Save As", "Send", "Rename", "Options", "Print", "Export", "OK", "Close", "Download"]:
            self.assertEqual(self.lvl(self.word, "Button", name), "L3", name)
        self.assertEqual(self.lvl(self.explorer, "Button", "Paste"), "L3")
        self.assertEqual(self.lvl(self.explorer, "Button", "Cut"), "L3")
        self.assertEqual(self.lvl(self.outlook, "Button", "Move to"), "L3")

    def test_types_and_unrated(self):
        self.assertEqual(self.lvl(self.word, "TabItem", "Home"), "L1")
        self.assertEqual(self.lvl(self.word, "Edit", "Search"), "L2")
        self.assertEqual(self.lvl(self.word, "Button", "Bold"), "L3")  # not rated yet

    def test_content_names_are_not_commands(self):
        subject = "Please delete the old draft files from the shared folder before Friday"
        self.assertNotEqual(self.lvl(self.outlook, "ListItem", subject), "L4")
        self.assertEqual(self.lvl(self.explorer, "ListItem", "delete me.txt"), "L4")  # short names still count

    def test_person_level(self):
        safety.set_control_level("word", "Button", "Bold", "L2", "tester")
        self.assertEqual(self.lvl(self.word, "Button", "Bold"), "L2")
        self.assertTrue(safety.rate_control(self.word, "Button", "Bold").person_set)
        safety.set_control_level("word", "Button", "Save", "L2", "tester")  # a person may lower an L3 rule
        self.assertEqual(self.lvl(self.word, "Button", "Save"), "L2")
        chrome = Policy().app_for("chrome.exe")
        self.assertEqual(self.lvl(chrome, "Button", "Cancel Session"), "L3")  # PPMS session cancel
        safety.set_control_level("chrome", "Button", "Cancel Session", "L2", "tester")  # a fixed L3 rule holds
        self.assertEqual(self.lvl(chrome, "Button", "Cancel Session"), "L3")
        self.assertNotEqual(self.lvl(chrome, "Button", "Cancel"), "L4")
        safety.set_control_level("word", "Button", "Delete", "L2", "tester")  # but never an L4 rule
        self.assertEqual(self.lvl(self.word, "Button", "Delete"), "L4")
        with self.assertRaises(ValueError):
            safety.set_control_level("word", "Button", "X", "L4", "tester")
        self.assertTrue(safety.remove_control_level("word", "Button", "Bold"))
        self.assertEqual(self.lvl(self.word, "Button", "Bold"), "L3")
        self.assertTrue(safety.CONTROLS_FILE.read_text(encoding="utf-8").startswith("#"))  # header comments kept

    def test_wechat(self):
        p = Policy()
        for proc in ("Weixin.exe", "WeChat.exe"):
            wx = p.app_for(proc)
            self.assertIsNotNone(wx, proc)
            self.assertFalse(wx.allow_line_breaks)
            for name in ["删除", "删除聊天记录", "清空聊天记录", "撤回", "转账", "红包", "支付", "Transfer"]:
                self.assertEqual(self.lvl(wx, "Button", name), "L4", name)
            for name in ["发送", "发送(S)", "转发", "Send", "Forward", "语音通话", "确定"]:
                self.assertEqual(self.lvl(wx, "Button", name), "L3", name)
        self.assertEqual(p.tier_for("WeChatAppEx.exe", "x", "mini program"), "blocked")  # mini programs stay blocked

    def test_vesta(self):
        v = Policy().app_for("VESTA.exe")
        self.assertIsNotNone(v)
        for name in ["View along the a axis", "View along the c* axis", "Rotate around the x axis", "Zoom in",
                     "Fit to the screen", "Translate leftward"]:
            self.assertEqual(self.lvl(v, "Button", name), "L1", name)
        self.assertEqual(self.lvl(v, "Button", "Properties..."), "L2")
        self.assertEqual(self.lvl(v, "MenuItem", "Save File"), "L3")
        self.assertEqual(self.lvl(v, "MenuItem", "Export Data..."), "L3")
        self.assertEqual(self.lvl(v, "Button", "Delete"), "L4")  # app rules never lower a never-rule
        self.assertEqual(self.lvl(v, "Button", "Translate"), "L3")  # not an exact match: unrated

    def test_remote_access(self):
        p = Policy()
        bv = p.app_for("BvSsh.exe")
        for name in ["Client key manager", "Export key", "Generate New key", "Delete profile", "Remove"]:
            self.assertEqual(self.lvl(bv, "Button", name), "L4", name)
        for name in ["Log in", "Upload", "Download", "Rename", "Accept and Save", "New terminal console", "Save profile"]:
            self.assertEqual(self.lvl(bv, "Button", name), "L3", name)
        for proc in ("bvtermc.exe", "nxplayer.exe", "nxplayer.bin", "BvSsh.exe"):
            self.assertFalse(p.app_for(proc).allow_line_breaks, proc)
        nx = p.app_for("nxplayer.exe")
        for name in ["Terminate session", "Shut down", "Reboot"]:
            self.assertEqual(self.lvl(nx, "Button", name), "L4", name)
        for name in ["Connect", "Disconnect", "Upload a file"]:
            self.assertEqual(self.lvl(nx, "Button", name), "L3", name)
        self.assertEqual(p.tier_for("nxserver.bin", "x", "x"), "blocked")  # this PC's own NoMachine server

    def test_github_desktop(self):
        g = Policy().app_for("GitHubDesktop.exe")
        self.assertIsNotNone(g)
        for name in ["Discard changes", "Discard all changes…", "Delete branch", "Remove repository", "Force push origin",
                     "Reset to commit", "Drop stash"]:
            self.assertEqual(self.lvl(g, "Button", name), "L4", name)
        for name in ["Commit to dev", "Push origin", "Pull origin", "Publish branch", "Undo", "Revert changes in commit",
                     "Merge into current branch", "Rebase current branch", "Stash all changes", "Create pull request",
                     "Clone repository", "New branch", "Switch branch", "Pull origin Last fetched 8 minutes ago"]:
            self.assertEqual(self.lvl(g, "Button", name), "L3", name)
        for name in ["Current branch dev", "Current repository py4D-browser"]:
            self.assertEqual(self.lvl(g, "Button", name), "L1", name)
        self.assertEqual(self.lvl(g, "Button", "Push, pull, fetch options"), "L3")  # global 'options' rule
        self.assertEqual(self.lvl(g, "TabItem", "History"), "L1")
        for name in ["Fetch origin", "Show in Explorer", "View on GitHub", "Open in Notepad++"]:
            self.assertEqual(self.lvl(g, "Button", name), "L2", name)

    def test_keys(self):
        for k in ["{DEL}", "+{DEL}", "{DELETE}", "^d", "abc{DEL}"]:
            self.assertEqual(safety.rate_keys(k).level, "L4", k)
        for k in ["^s", "^{ENTER}", "{F2}", "^v", "{ENTER}", "^b"]:
            self.assertEqual(safety.rate_keys(k).level, "L3", k)


if __name__ == "__main__":
    unittest.main()
