"""FileFinder offline tests: build small files in a temp folder, index them with a temp data folder, search.
Run with the others: .venv\\Scripts\\python.exe tests\\run_offline.py"""
import os as _os
import tempfile as _tempfile
# Never the real data folders (secrets, approvals; the person's file index): run_offline.py sets throw-away ones.
_os.environ.setdefault("PERSONAL_MCP_DATA", _tempfile.mkdtemp(prefix="pmcp-test-"))
import os
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from pathlib import Path
from unittest import mock

TMP = Path(tempfile.mkdtemp(prefix="filefinder_test_"))
os.environ["FILEFINDER_DATA"] = str(TMP / "data0")   # never the real index
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from filefinder import config, db, extract, indexer, scanner, search  # noqa: E402

A = 'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"'
W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
S = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'


def make_zip(path: Path, parts: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as z:
        for k, v in parts.items():
            z.writestr(k, v)


def slide(text: str) -> str:
    return f'<p:sld xmlns:p="x" {A}><a:p><a:r><a:t>{text}</a:t></a:r></a:p></p:sld>'


def build(root: Path) -> None:
    make_zip(root / "talks" / "2023 March Yale Talk.pptx", {
        "ppt/slides/slide1.xml": slide("Electron ptychography at ACEM"),
        "ppt/slides/slide2.xml": slide("Research plan"),
        "ppt/notesSlides/notesSlide1.xml": slide("speaker note about aberration correction"),
    })
    make_zip(root / "jobs" / "letter.docx", {
        "word/document.xml": f"<w:document {W}><w:body><w:p><w:r><w:t>Dear committee, the interview "
                             "schedule</w:t></w:r></w:p></w:body></w:document>"})
    make_zip(root / "budget.xlsx", {
        "xl/sharedStrings.xml": f"<sst {S}><si><t>Spectra Ultra service contract</t></si></sst>",
        "xl/worksheets/sheet1.xml": f"<worksheet {S}><sheetData><row><c t=\"inlineStr\"><is><t>inline cell</t>"
                                    "</is></c></row></sheetData></worksheet>"})
    (root / "notes.txt").write_text("这是面试的笔记 interview notes", encoding="utf-8")
    (root / "sub" / "deep").mkdir(parents=True)
    (root / "sub" / "deep" / "readme.md").write_text("# Deep readme\nmicroscope alignment", encoding="utf-8")
    (root / "sub" / ".git").mkdir()
    (root / "sub" / ".git" / "secret.txt").write_text("should not be indexed", encoding="utf-8")
    (root / "image.bin").write_bytes(b"\x00\x01binary interview")
    (root / "page.html").write_text("<html><script>var x='hidden'</script><p>Visible&amp;text</p></html>",
                                    encoding="utf-8")


class Base(unittest.TestCase):
    data = "data"

    @classmethod
    def setUpClass(cls):
        os.environ["FILEFINDER_DATA"] = str(TMP / cls.data)
        cls.root = TMP / (cls.data + "_files")
        build(cls.root)
        cls.cfg = config.load()
        cls.cfg.update(roots=[str(cls.root)], workers=0)
        cls.st = indexer.update(cls.cfg)
        cls.con = db.connect()

    @classmethod
    def tearDownClass(cls):
        cls.con.close()

    def names(self, text, mode="names"):
        return [h.name for h in search.search(self.con, text, mode)]


class SearchTest(Base):
    data = "search"

    def test_name_words_anywhere_in_path(self):
        self.assertEqual(self.names("yale talk"), ["2023 March Yale Talk.pptx"])
        self.assertIn("letter.docx", self.names("jobs"))          # folder name matches
        self.assertEqual(self.names('"march yale"'), ["2023 March Yale Talk.pptx"])

    def test_filters(self):
        self.assertEqual(self.names("ext:md"), ["readme.md"])
        self.assertNotIn("2023 March Yale Talk.pptx", self.names("talk -yale"))
        self.assertEqual(self.names("folder: deep"), ["deep"])
        self.assertEqual(self.names("file: deep"), ["readme.md"])

    def test_excluded_folder(self):
        self.assertEqual(self.names("secret"), [])
        self.assertEqual(self.names("should", "content"), [])

    def test_content_office(self):
        self.assertEqual(self.names("ptychography", "content"), ["2023 March Yale Talk.pptx"])
        self.assertEqual(self.names("aberration", "content"), ["2023 March Yale Talk.pptx"])   # speaker notes
        self.assertEqual(self.names("ptycho", "content"), ["2023 March Yale Talk.pptx"])        # prefix
        self.assertEqual(self.names("spectra ultra", "content"), ["budget.xlsx"])
        self.assertEqual(self.names("inline", "content"), ["budget.xlsx"])
        hits = search.search(self.con, "ptychography", "content")
        self.assertIn("«ptychography»", hits[0].snippet)

    def test_content_text_chinese_html(self):
        self.assertEqual(sorted(self.names("interview", "content")), ["letter.docx", "notes.txt"])
        self.assertEqual(self.names("面试", "content"), ["notes.txt"])
        self.assertIn("面试", search.search(self.con, "面试", "content")[0].snippet)
        self.assertEqual(self.names("visible", "content"), ["page.html"])
        self.assertEqual(self.names("hidden", "content"), [])
        self.assertEqual(self.names("interview -committee", "content"), ["notes.txt"])

    def test_both_and_path_filter(self):
        both = self.names("interview", "both")
        self.assertEqual(set(both), {"letter.docx", "notes.txt"})
        self.assertEqual(self.names("interview path:jobs", "content"), ["letter.docx"])
        self.assertEqual(self.names("interview ext:txt", "content"), ["notes.txt"])

    def test_binary_not_read(self):
        row = self.con.execute("SELECT content_status FROM files WHERE name = 'image.bin'").fetchone()
        self.assertIsNone(row[0])   # not a content type

    def test_parse(self):
        q = search.parse('Yale "job talk" -backup ext:pptx,.PDF path:2023 E:\\ASU folder:')
        self.assertEqual(q.terms, ["yale", "job talk", "e:\\asu"])
        self.assertEqual(q.neg, ["backup"])
        self.assertEqual(q.exts, [".pptx", ".pdf"])
        self.assertEqual(q.paths, ["2023"])
        self.assertEqual(q.kind, "folder")
        self.assertEqual(search.search(self.con, '"unclosed', "content"), [])
        self.assertEqual(search.search(self.con, "", "both"), [])


class RescanTest(Base):
    data = "rescan"

    def test_changes_are_picked_up(self):
        (self.root / "jobs" / "letter.docx").unlink()
        p = self.root / "notes.txt"
        p.write_text("completely new words here", encoding="utf-8")
        os.utime(p, (time.time() + 5, time.time() + 5))
        (self.root / "added.md").write_text("fresh file", encoding="utf-8")
        st = indexer.update(self.cfg)
        self.assertEqual(st.removed, 1)
        self.assertEqual(st.content_done, 2)          # only the changed and the new file are read
        self.assertEqual(self.names("letter"), [])
        self.assertEqual(self.names("committee", "content"), [])
        self.assertEqual(self.names("面试", "content"), [])
        self.assertEqual(self.names("completely", "content"), ["notes.txt"])
        self.assertEqual(self.names("fresh", "content"), ["added.md"])

    def test_missing_root_keeps_entries(self):
        cfg = dict(self.cfg, roots=[str(self.root), str(TMP / "unplugged")])
        st = indexer.update(cfg)
        self.assertEqual(st.removed, 0)
        self.assertTrue(any("unplugged" in e for e in st.errors))

    def test_lock(self):
        with indexer.index_lock():
            with self.assertRaises(indexer.Busy):
                indexer.update(self.cfg)

    def test_unstorable_text_does_not_stop_the_run(self):
        p = self.root / "weird.txt"
        p.write_text("x", encoding="utf-8")
        with mock.patch.object(extract, "extract_file", return_value=("ok", "bad \udbc0 char")):
            st = indexer.update(self.cfg)
        self.assertEqual(st.phase, "done")
        row = self.con.execute("SELECT content_status FROM files WHERE name = 'weird.txt'").fetchone()
        self.assertTrue(row[0].startswith("error:could not store text"))


class ExtractTest(unittest.TestCase):
    def test_online_only(self):
        self.assertTrue(scanner.is_online_only(0x00400000))
        self.assertFalse(scanner.is_online_only(0x20))

    def test_bad_office_file(self):
        p = TMP / "broken.docx"
        p.write_bytes(b"not a zip")
        self.assertEqual(extract.extract_file(str(p), ".docx", {})[0], "error:not a valid Office file")

    def test_gbk_text(self):
        p = TMP / "gbk.txt"
        p.write_bytes("中文笔记".encode("gbk"))
        status, text = extract.extract_file(str(p), ".txt", {})
        self.assertEqual((status, extract.cjk_join(text)), ("ok", "中文笔记"))

    def test_lone_surrogate_cleaned(self):
        p = TMP / "sur.txt"
        p.write_text("x", encoding="utf-8")
        with mock.patch.object(extract, "read_text", return_value="bad \udbc0 char"):
            status, text = extract.extract_file(str(p), ".txt", {})
        self.assertEqual(status, "ok")
        text.encode("utf-8")   # storable now

    def test_big_notebook_read_whole(self):
        # a notebook bigger than text_max_mb (embedded images) must not be cut into invalid JSON
        import json
        nb = {"cells": [{"cell_type": "code", "source": ["import ptyrad\n", "run()"],
                         "outputs": [{"data": {"image/png": "A" * 3_000_000}}]},
                        {"cell_type": "markdown", "source": "## Defocus scan"}]}
        p = TMP / "big.ipynb"
        p.write_text(json.dumps(nb), encoding="utf-8")
        status, text = extract.extract_file(str(p), ".ipynb", {"text_max_mb": 1, "office_pdf_max_mb": 10})
        self.assertEqual(status, "ok")
        self.assertIn("import ptyrad", text)
        self.assertIn("Defocus scan", text)

    def test_cut_notebook_keeps_cells(self):
        p = TMP / "cut.ipynb"
        p.write_text('{"cells": [{"source": ["first cell"]}, {"source": "second cell"}, {"outputs": "AAAA',
                     encoding="utf-8")
        status, text = extract.extract_file(str(p), ".ipynb", {})
        self.assertEqual(status, "ok")
        self.assertIn("first cell", text)
        self.assertIn("second cell", text)

    def test_not_a_notebook(self):
        p = TMP / "junk.ipynb"
        p.write_text("{ broken", encoding="utf-8")
        self.assertTrue(extract.extract_file(str(p), ".ipynb", {})[0].startswith("error:"))

    def test_encrypted_pdf(self):
        # AES-encrypted PDF with an empty user password (typical journal download) needs `cryptography`
        from pypdf import PdfWriter
        w = PdfWriter()
        w.add_blank_page(200, 200)
        w.encrypt(user_password="", owner_password="owner", algorithm="AES-128")
        p = TMP / "enc.pdf"
        with open(p, "wb") as f:
            w.write(f)
        status, _ = extract.extract_file(str(p), ".pdf", {})
        self.assertFalse(status.startswith("error"), status)

    def test_pool(self):
        p = TMP / "pool.txt"
        p.write_text("pooled text", encoding="utf-8")
        out = list(extract.run_pool([(1, str(p), ".txt"), (2, str(TMP / "missing.txt"), ".txt")], 1, 60,
                                    threading.Event(), {}))
        self.assertEqual(out[0][1:], ("ok", "pooled text"))
        self.assertTrue(out[1][1].startswith("error:FileNotFoundError"))


if __name__ == "__main__":
    unittest.main()
