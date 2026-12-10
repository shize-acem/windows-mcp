"""Skills stored in the repo: listing, reading, safe install."""
import os as _os
import tempfile as _tempfile
# Never the real data folder (secrets, approvals): run_offline.py sets a throw-away one; a plain
# "unittest discover" run gets its own here.
_os.environ.setdefault("PERSONAL_MCP_DATA", _tempfile.mkdtemp(prefix="pmcp-test-"))
import tempfile
import unittest
from pathlib import Path

from personal_mcp import skills as sk


class SkillsTest(unittest.TestCase):
    def test_skill_listed_and_readable(self):
        names = [s["name"] for s in sk.list_skills()]
        self.assertIn("workflow-recorder", names)
        self.assertIn("recorder", sk.get_skill("workflow-recorder").lower())

    def test_bad_names_refused(self):
        for bad in ("../secrets", "MEP", "a/b", ""):
            with self.assertRaises(ValueError):
                sk.get_skill(bad)

    def test_install_keeps_old_copy(self):
        with tempfile.TemporaryDirectory() as d:
            dest = Path(d)
            (dest / "zotero").mkdir()
            (dest / "zotero" / "SKILL.md").write_text("old", encoding="utf-8")
            sk.install(dest)
            self.assertEqual((dest / "zotero" / "SKILL.md").read_text(encoding="utf-8"), sk.get_skill("zotero"))
            self.assertTrue(list((dest / "zotero").glob("SKILL.md.bak-*")))
            self.assertTrue(any("up to date" in x for x in sk.install(dest)))


if __name__ == "__main__":
    unittest.main()
