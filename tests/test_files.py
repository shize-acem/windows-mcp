"""File search in the MCP (personal_mcp/files.py) and FileFinder's privacy filter, live changes and watcher.
Temp folders only: the person's real file index is never touched."""
import os as _os
import tempfile as _tempfile
# Never the real data folders (secrets, approvals; the person's file index): run_offline.py sets throw-away ones.
_os.environ.setdefault("PERSONAL_MCP_DATA", _tempfile.mkdtemp(prefix="pmcp-test-"))
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

TMP = Path(tempfile.mkdtemp(prefix="files_test_"))
os.environ["FILEFINDER_DATA"] = str(TMP / "data0")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from filefinder import config, db, indexer, privacy, watcher  # noqa: E402


class PrivacyRules(unittest.TestCase):
    def test_secret_names(self):
        for name in ("keys.txt", "github-recovery-codes (1).txt", "API_KEY.md", ".env", ".env.local", "server.pem",
                     "id_rsa", "id_ed25519.pub", "passwords.xlsx", "My Passwords.docx", "vault.kdbx",
                     "aws credentials.csv", "tokens.json", "seed phrase.txt", "backup codes.pdf", ".git-credentials"):
            self.assertTrue(privacy.secret_name(name), name)
        for name in ("Key findings.docx", "keynote.pptx", "monkey.txt", "Token economics.pdf", "talk.pptx",
                     "passport scan plan.md", "secretary notes.docx", "keyboard.txt", "turkey.csv"):
            self.assertFalse(privacy.secret_name(name), name)

    def test_secret_folders(self):
        self.assertTrue(privacy.secret_path(r"C:\Users\me\.ssh\config"))
        self.assertTrue(privacy.secret_path(r"C:\Users\me\AppData\Local\PersonalPCMCP\state\mode.json"))
        self.assertTrue(privacy.secret_path(r"E:\work\secrets\site.yaml"))
        self.assertFalse(privacy.secret_path(r"E:\work\talks\2023 Yale.pptx"))

    def test_redact(self):
        r = privacy.redact("login: me password: hunter22 and api_key=sk-abcdef0123 next")
        self.assertNotIn("hunter22", r)
        self.assertNotIn("sk-abcdef0123", r)
        self.assertIn("password: [hidden]", r)
        self.assertNotIn("ghp_1234567890abcdefABCDEF123456", privacy.redact("x ghp_1234567890abcdefABCDEF123456 y"))
        plain = "Electron ptychography achieves atomic resolution"
        self.assertEqual(privacy.redact(plain), plain)


def _make(root: Path) -> None:
    (root / "talks").mkdir(parents=True)
    (root / "talks" / "yale talk.md").write_text("Electron ptychography at ACEM", encoding="utf-8")
    (root / "keys.txt").write_text("ptychography key: zzSECRETzz0123456789abcdefgh", encoding="utf-8")
    (root / "notes.txt").write_text("ptychography server password: hunter22 bye", encoding="utf-8")
    (root / "Bank of Nowhere statement.txt").write_text("ptychography statement", encoding="utf-8")


class LiveChanges(unittest.TestCase):
    def setUp(self):
        self.data = Path(tempfile.mkdtemp(dir=TMP))
        os.environ["FILEFINDER_DATA"] = str(self.data)
        self.root = self.data / "files"
        _make(self.root)
        self.cfg = config.load()
        self.cfg.update(roots=[str(self.root)], workers=0, exclude_paths=[str(self.root / "skip")])
        indexer.update(self.cfg)

    def paths(self):
        con = db.connect()
        try:
            return {r[0] for r in con.execute("SELECT path FROM files")}
        finally:
            con.close()

    def text_hits(self, word):
        from filefinder import search
        con = db.connect()
        try:
            return [h.name for h in search.search(con, word, "content")]
        finally:
            con.close()

    def test_secret_file_text_is_never_read(self):
        self.assertNotIn("keys.txt", self.text_hits("zzSECRETzz0123456789abcdefgh"))
        self.assertNotIn("keys.txt", self.text_hits("ptychography"))
        self.assertIn("notes.txt", self.text_hits("ptychography"))
        con = db.connect()
        st = con.execute("SELECT content_status FROM files WHERE name = 'keys.txt'").fetchone()[0]
        con.close()
        self.assertEqual(st, "skipped:private")

    def test_privacy_sweep_drops_text_stored_before(self):
        con = db.connect()
        fid = con.execute("SELECT id FROM files WHERE name = 'keys.txt'").fetchone()[0]
        con.execute("INSERT INTO text_fts(rowid, body) VALUES (?, 'old stored secret text')", (fid,))
        con.execute("UPDATE files SET content_status = 'ok' WHERE id = ?", (fid,))
        db.set_meta(con, "privacy_version", "0")
        con.commit()
        con.close()
        indexer.update(self.cfg)
        self.assertEqual(self.text_hits("stored"), [])

    def test_new_changed_renamed_deleted(self):
        new = self.root / "talks" / "fresh.md"
        new.write_text("aberration correction notes", encoding="utf-8")
        indexer.apply_changes([str(new)], self.cfg)
        self.assertIn(str(new), self.paths())
        self.assertIn("fresh.md", self.text_hits("aberration"))
        # changed text is read again
        time.sleep(0.05)
        new.write_text("spectroscopy only now", encoding="utf-8")
        os.utime(new, (time.time() + 5, time.time() + 5))
        indexer.apply_changes([str(new)], self.cfg)
        self.assertEqual(self.text_hits("aberration"), [])
        self.assertIn("fresh.md", self.text_hits("spectroscopy"))
        # a renamed folder: the old paths go, the new ones (with their text) come
        old_dir, new_dir = self.root / "talks", self.root / "lectures"
        old_dir.rename(new_dir)
        indexer.apply_changes([str(old_dir), str(new_dir)], self.cfg)
        ps = self.paths()
        self.assertFalse(any(p.startswith(str(old_dir) + os.sep) or p == str(old_dir) for p in ps))
        self.assertIn(str(new_dir / "yale talk.md"), ps)
        self.assertIn("yale talk.md", self.text_hits("ACEM"))
        # deleted
        (new_dir / "fresh.md").unlink()
        indexer.apply_changes([str(new_dir / "fresh.md")], self.cfg)
        self.assertNotIn(str(new_dir / "fresh.md"), self.paths())
        self.assertEqual(self.text_hits("spectroscopy"), [])

    def test_excluded_changes_are_ignored(self):
        for rel in ("skip/a.txt", "sub/.git/b.txt"):
            p = self.root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("x", encoding="utf-8")
            indexer.apply_changes([str(p)], self.cfg)
            self.assertNotIn(str(p), self.paths())
        outside = TMP / "elsewhere.txt"
        outside.write_text("x", encoding="utf-8")
        indexer.apply_changes([str(outside)], self.cfg)
        self.assertNotIn(str(outside), self.paths())

    def test_busy_while_a_full_update_runs(self):
        with indexer.index_lock():
            with self.assertRaises(indexer.Busy):
                indexer.apply_changes([str(self.root / "notes.txt")], self.cfg)


class WatcherLogic(unittest.TestCase):
    def cfg(self, root):
        return {"roots": [root], "exclude_names": [".git", "node_modules"], "exclude_paths": [root + r"\AppData"]}

    def test_parse_notify(self):
        def rec(nxt, action, name):
            b = name.encode("utf-16-le")
            return nxt.to_bytes(4, "little") + action.to_bytes(4, "little") + len(b).to_bytes(4, "little") + b
        first = rec(0, 1, "a.txt")
        first = rec(len(first) + (-len(first) % 4), 1, "a.txt")
        first += b"\0" * (-len(first) % 4)
        buf = first + rec(0, 4, r"dir\b.md")
        self.assertEqual(watcher.parse_notify(buf, len(buf)), [(1, "a.txt"), (4, r"dir\b.md")])

    def test_noise_and_debounce(self):
        w = watcher.Watcher(self.cfg(r"C:\Users\me"))
        w.add([r"C:\Users\me\AppData\Local\x.log", r"C:\Users\me\proj\.git\index",
               r"C:\Users\me\proj\node_modules\a.js"], now=100.0)
        self.assertFalse(w.due(now=200.0))                  # only noise: nothing queued
        w.add([r"C:\Users\me\Documents\a.docx"], now=100.0)
        self.assertFalse(w.due(now=100.5))                  # still busy
        self.assertTrue(w.due(now=100.0 + watcher.QUIET_S))
        for t in range(1, 30):                              # a steady stream is still applied after MAX_WAIT_S
            w.add([rf"C:\Users\me\Documents\f{t}.txt"], now=100.0 + t * 0.5)
        self.assertTrue(w.due(now=100.0 + watcher.MAX_WAIT_S + 0.1))
        paths, roots = w.changes()
        self.assertEqual(len(paths), 30)
        self.assertFalse(w.due(now=500.0))
        w.put_back({"x"}, set())
        self.assertEqual(w.changes()[0], {"x"})


@unittest.skipUnless(sys.platform == "win32", "Windows folder watching")
class WatcherOnWindows(unittest.TestCase):
    def test_sees_real_changes(self):
        root = Path(tempfile.mkdtemp(dir=TMP))
        w = watcher.Watcher({"roots": [str(root)], "exclude_names": [".git"], "exclude_paths": []}).start()
        try:
            time.sleep(0.3)
            (root / "sub").mkdir()
            (root / "sub" / "new.txt").write_text("hello", encoding="utf-8")
            (root / ".git").mkdir()
            (root / ".git" / "x").write_text("noise", encoding="utf-8")
            deadline = time.time() + 5
            seen = set()
            while time.time() < deadline and str(root / "sub" / "new.txt") not in seen:
                time.sleep(0.1)
                seen |= w.changes()[0]
            self.assertIn(str(root / "sub" / "new.txt"), seen)
            self.assertFalse(any(".git" in p for p in seen))
        finally:
            t0 = time.time()
            w.close()
            self.assertLess(time.time() - t0, 3)            # the blocked watch threads were woken
            self.assertFalse(any(t.is_alive() for t in w.threads))

    def test_service_applies_changes_live(self):
        data = Path(tempfile.mkdtemp(dir=TMP))
        os.environ["FILEFINDER_DATA"] = str(data)
        root = data / "files"
        root.mkdir()
        cfg = config.load()
        cfg.update(roots=[str(root)], workers=0, auto_update_minutes=60)
        stop = threading.Event()
        t = threading.Thread(target=watcher.serve, args=(cfg, stop), daemon=True)
        t.start()
        try:
            deadline = time.time() + 10
            while time.time() < deadline and not watcher.read_state().get("pid"):
                time.sleep(0.1)
            self.assertTrue(watcher.running())
            self.assertEqual(watcher.serve(cfg, threading.Event()), 3)   # a second service does not start
            (root / "live.md").write_text("cryogenic holder", encoding="utf-8")
            from filefinder import search
            found = []
            while time.time() < deadline + 10 and not found:
                time.sleep(0.3)
                con = db.connect()
                found = search.search(con, "cryogenic", "content")
                con.close()
            self.assertEqual([h.name for h in found], ["live.md"])
        finally:
            stop.set()
            t.join(timeout=10)
        self.assertFalse(watcher.running())


class McpFileTools(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = Path(tempfile.mkdtemp(dir=TMP))
        os.environ["FILEFINDER_DATA"] = str(cls.data)
        root = cls.data / "files"
        _make(root)
        (root / ".ssh").mkdir()
        (root / ".ssh" / "ptychography_config").write_text("x", encoding="utf-8")
        cfg = config.load()
        cfg.update(roots=[str(root)], workers=0)
        indexer.update(cfg)
        cls.root = root

    def setUp(self):
        os.environ["FILEFINDER_DATA"] = str(self.data)

    def test_search_hides_private_and_redacts(self):
        from personal_mcp import files, policy
        pol = policy.Policy()
        res = files.run_search("ptychography", "both", 30, pol.title_blocked)
        names = [os.path.basename(r["path"]) for r in res["results"]]
        self.assertIn("yale talk.md", names)
        self.assertIn("notes.txt", names)
        self.assertNotIn("keys.txt", names)
        self.assertNotIn("ptychography_config", names)               # in .ssh
        self.assertIn("hidden", res)
        notes = next(r for r in res["results"] if r["path"].endswith("notes.txt"))
        self.assertNotIn("hunter22", notes["found_inside"])
        self.assertIn("[hidden]", notes["found_inside"])
        blocked = files.run_search("statement", "names", 30, lambda p: "Bank of" in p)
        self.assertEqual(blocked["count"], 0)

    def test_old_index_points_to_the_bat(self):
        from personal_mcp import files
        res = files.run_search("ptychography")
        self.assertNotIn("note", res)                                  # just built
        self.assertNotEqual(res["index_built"], "never")
        old = time.time() - (files.STALE_DAYS + 1) * 86400
        with mock.patch.object(files.ff_db, "get_meta", return_value=str(old)):
            res = files.run_search("ptychography")
        self.assertIn("Build-FileIndex.bat", res["note"])
        st = files.status()
        self.assertIn("Build-FileIndex.bat", st["refresh"])
        self.assertFalse(hasattr(files, "start_update"))               # the agent can't start indexing

    def test_cache_defaults(self):
        self.assertFalse(config.DEFAULTS["watch"])                     # no live service unless the person turns it on
        self.assertEqual(watcher.ensure_service(dict(config.DEFAULTS)), "off")
        bat = (Path(__file__).resolve().parent.parent / "Build-FileIndex.bat").read_text()
        self.assertIn("-m filefinder index", bat)

    def test_index_is_opened_read_only(self):
        import sqlite3
        con = db.connect_ro()
        try:
            with self.assertRaises(sqlite3.OperationalError):
                con.execute("DELETE FROM files")
        finally:
            con.close()

    def test_no_index(self):
        from personal_mcp import files
        os.environ["FILEFINDER_DATA"] = str(Path(tempfile.mkdtemp(dir=TMP)))
        with self.assertRaises(files.NoIndex):
            files.run_search("x")

    def test_known_path(self):
        from personal_mcp import files
        p = str(self.root / "talks" / "yale talk.md")
        self.assertEqual(files.known_path(p.upper()), p)
        with self.assertRaises(ValueError):
            files.known_path(r"C:\Windows\System32\cmd.exe")

    def test_tools(self):
        from personal_mcp import server
        with mock.patch.object(server, "audit"):        # not into the audit log the other tests read
            self._tools(server)

    def _tools(self, server):
        from personal_mcp import safety
        for t in ("file_search", "file_index_status", "file_show_in_folder"):
            self.assertIn(t, server.TOOL_NAMES)
            self.assertTrue(safety.tool_level(t), t)
        out = json.loads(server.file_search("ptychography", "content"))
        self.assertTrue(all("keys.txt" not in r["path"] for r in out["results"]))
        st = json.loads(server.file_index_status())
        self.assertGreaterEqual(st["files"], 4)
        self.assertGreaterEqual(st["private_files_not_read"], 1)
        r = server.file_show_in_folder(str(self.root / "keys.txt"))
        self.assertIn("Refused", r)
        with mock.patch("subprocess.Popen") as pop, mock.patch.object(server.mode, "decide", return_value="run"):
            r = server.file_show_in_folder(str(self.root / "notes.txt"))
        self.assertIn("Explorer shows", r)
        self.assertEqual(pop.call_args[0][0][:2], ["explorer", "/select,"])


if __name__ == "__main__":
    unittest.main()
