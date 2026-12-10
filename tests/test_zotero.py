"""Zotero client, offline (no network: requests are replaced)."""
import os as _os
import tempfile as _tempfile
# Never the real data folder (secrets, approvals): run_offline.py sets a throw-away one; a plain
# "unittest discover" run gets its own here.
_os.environ.setdefault("PERSONAL_MCP_DATA", _tempfile.mkdtemp(prefix="pmcp-test-"))
import json
import unittest
from pathlib import Path
from unittest import mock

from personal_mcp import ppms, zotero as zt
from personal_mcp.paths import secret_value

KEY = "ZKEY1234567890abcdef"


class SharedKeyFileTest(unittest.TestCase):
    """The Zotero key shares the secrets file with the PPMS key; each reader takes only its own line."""

    def setUp(self):
        tmp = _tempfile.TemporaryDirectory(prefix="pmcp-key-")
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.shared = self.dir / "personal_mcp_key.txt"
        # Both key paths point into this test's temp folder; the real secrets files are never touched.
        for p in (mock.patch.object(ppms, "key_path", return_value=self.shared),
                  mock.patch.object(zt, "key_path", return_value=self.shared),
                  mock.patch.object(zt, "sub", return_value=self.dir)):
            p.start()
            self.addCleanup(p.stop)

    def test_bare_ppms_key_plus_zotero_line(self):
        self.shared.write_text("PPMSKEY\nZOTERO_API_KEY=" + KEY + "\n", encoding="utf-8")
        self.assertEqual(ppms._key(), "PPMSKEY")
        self.assertEqual(zt._key(), KEY)

    def test_named_lines_any_order_bom_quotes(self):
        self.shared.write_text("﻿# keys\nZOTERO_API_KEY = '" + KEY + "'\nPPMS_API_KEY=PPMSKEY\n", encoding="utf-8")
        self.assertEqual(ppms._key(), "PPMSKEY")
        self.assertEqual(zt._key(), KEY)

    def test_ppms_alone_gives_no_zotero_key(self):
        self.shared.write_text("PPMSKEY\n", encoding="utf-8")
        self.assertFalse(zt.has_key())
        with self.assertRaises(zt.ZoteroRefused):
            zt._key()

    def test_zotero_line_alone_gives_no_ppms_key(self):
        self.shared.write_text("ZOTERO_API_KEY=" + KEY + "\n", encoding="utf-8")
        self.assertFalse(ppms.has_key())
        self.assertEqual(secret_value(self.shared, "PPMS_API_KEY"), "")


class WebTest(unittest.TestCase):
    def setUp(self):
        p = mock.patch.object(zt, "_key", return_value=KEY)
        p.start()
        self.addCleanup(p.stop)
        self.web = zt.Web(zt.config())

    def test_no_delete_or_put(self):
        for m in ("DELETE", "PUT"):
            with self.assertRaises(zt.ZoteroRefused):
                self.web.call(m, "/users/1/items/ABCD1234")

    def test_key_never_in_errors(self):
        with mock.patch.object(zt, "_request", return_value=(400, {}, f"bad key {KEY}".encode())):
            with self.assertRaises(RuntimeError) as cm:
                self.web.call("GET", "/keys/current")
        self.assertNotIn(KEY, str(cm.exception))
        self.assertIn("<key>", str(cm.exception))

    def test_patch_retries_on_412_and_refuses_trashed(self):
        calls = []

        def fake(url, method="GET", body=None, headers=None, timeout=30, local=False):
            calls.append(method)
            if url.endswith("/keys/current"):
                return 200, {}, json.dumps({"userID": 7, "access": {"user": {"library": True, "write": True}}}).encode()
            if method == "GET":
                return 200, {}, json.dumps({"version": 3, "data": {"key": "ABCD1234", "title": "t", "tags": []}}).encode()
            return (412, {}, b"") if calls.count("PATCH") == 1 else (204, {}, b"")
        zt._user.clear()
        with mock.patch.object(zt, "_request", side_effect=fake):
            self.web.patch("ABCD1234", {"title": "new"})
        self.assertEqual(calls.count("PATCH"), 2)

        def trashed(url, method="GET", *a, **k):
            if url.endswith("/keys/current"):
                return 200, {}, json.dumps({"userID": 7}).encode()
            return 200, {}, json.dumps({"version": 3, "data": {"key": "ABCD1234", "deleted": 1}}).encode()
        zt._user.clear()
        with mock.patch.object(zt, "_request", side_effect=trashed):
            with self.assertRaises(zt.ZoteroRefused):
                self.web.patch("ABCD1234", {"title": "new"})


class HelpersTest(unittest.TestCase):
    def test_identifiers(self):
        self.assertEqual(zt.parse_identifier("https://doi.org/10.1126/science.abg2533."),
                         ("doi", "10.1126/science.abg2533"))
        self.assertEqual(zt.parse_identifier("arXiv:2101.00465v2"), ("doi", "10.48550/arXiv.2101.00465"))
        self.assertEqual(zt.parse_identifier("2101.00465"), ("doi", "10.48550/arXiv.2101.00465"))
        self.assertEqual(zt.parse_identifier("ISBN-13: 978-0-387-76500-6"), ("isbn", "9780387765006"))
        self.assertEqual(zt.parse_identifier("0-387-76500-x"), ("isbn", "038776500X"))
        with self.assertRaises(ValueError):
            zt.parse_identifier("some title")

    def test_csl_mapping(self):
        itype, f = zt.csl_to_fields({"type": "journal-article", "title": "Electron ptychography",
                                     "container-title": ["Science"], "DOI": "10.1/x", "page": "1-5",
                                     "issued": {"date-parts": [[2021, 5, 7]]}, "abstract": "<jats:p>Hi &amp; bye</jats:p>",
                                     "author": [{"family": "Chen", "given": "Zhen"}, {"literal": "Lab team"}]})
        self.assertEqual(itype, "journalArticle")
        self.assertEqual(f["publicationTitle"], "Science")
        self.assertEqual(f["date"], "2021-05-07")
        self.assertEqual(f["abstractNote"], "Hi & bye")
        self.assertEqual(f["creators"][1], {"creatorType": "author", "name": "Lab team"})
        ptype, pf = zt.csl_to_fields({"type": "article-journal", "title": "x", "DOI": "10.48550/arXiv.2101.00465"})
        self.assertEqual((ptype, pf["repository"], pf["archiveID"]), ("preprint", "arXiv", "arXiv:2101.00465"))
        item, unknown = zt.fill_template({"itemType": "journalArticle", "title": "", "DOI": "", "creators": []}, f)
        self.assertEqual(item["DOI"], "10.1/x")
        self.assertIn("publicationTitle", unknown)

    def test_note_html(self):
        h = zt.text_to_note_html("# Summary\n\nLine **one**\nline <two>\n\n- a\n- b")
        self.assertIn("<h1>Summary</h1>", h)
        self.assertIn("<strong>one</strong>", h)
        self.assertIn("&lt;two&gt;", h)
        self.assertIn("<ul><li>a</li><li>b</li></ul>", h)
        self.assertEqual(zt.note_text(h).splitlines()[0], "Summary")

    def test_collections(self):
        colls = [{"key": "AAAA1111", "data": {"name": "Papers", "parentCollection": False}},
                 {"key": "BBBB2222", "data": {"name": "Ptycho", "parentCollection": "AAAA1111"}},
                 {"key": "CCCC3333", "data": {"name": "Ptycho", "parentCollection": False}}]
        self.assertEqual(zt.resolve_collection("papers/ptycho", colls)["key"], "BBBB2222")
        self.assertEqual(zt.resolve_collection("CCCC3333", colls)["key"], "CCCC3333")
        self.assertIsNone(zt.resolve_collection("nope", colls))
        with self.assertRaises(ValueError):
            zt.resolve_collection("Ptycho", colls)
        self.assertEqual([c["name"] for c in zt.collection_tree(colls)], ["Papers", "  Ptycho", "Ptycho"])

    def test_keys_checked(self):
        for bad in ("abcd1234", "../x", "ABCD123", ""):
            with self.assertRaises(ValueError):
                zt.check_key(bad)

    def test_attach_path_rules(self):
        with _tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "a.pdf").write_bytes(b"%PDF")
            (root / "a.exe").write_bytes(b"MZ")
            cfg = {"attach_roots": [str(root)], "attach_types": [".pdf"], "limits": {"attach_max_mb": 1}}
            self.assertEqual(zt.check_attach_path(str(root / "a.pdf"), cfg), (root / "a.pdf").resolve())
            with self.assertRaises(zt.ZoteroRefused):
                zt.check_attach_path(str(root / "a.exe"), cfg)
            with self.assertRaises(zt.ZoteroRefused):
                zt.check_attach_path(str(root / ".." / "x.pdf"), cfg)

    def test_protected_fields_cover_trash(self):
        self.assertIn("deleted", zt.config()["protected_fields"])


if __name__ == "__main__":
    unittest.main()
