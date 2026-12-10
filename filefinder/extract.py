"""Text from inside files. Runs in worker processes (see run_pool): a file that hangs or crashes a reader only
costs that file. Office files are read as the zip of XML they are (no Office needed); PDFs with pypdf."""
from __future__ import annotations

import codecs
import html
import json
import logging
import re
import threading
import warnings
import zipfile
from collections import deque
from xml.etree.ElementTree import iterparse

WORD = {".docx", ".docm", ".dotx"}
SLIDES = {".pptx", ".pptm", ".ppsx", ".potx"}
SHEETS = {".xlsx", ".xlsm"}
ODF = {".odt", ".odp", ".ods"}
MARKUP = {".html", ".htm", ".xml"}

CJK = re.compile(r"([\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uac00-\ud7af])")
WS = re.compile(r"\s+")
MAX_UNZIPPED = 400 * 1024 * 1024   # zip-bomb guard


def cjk_split(s: str) -> str:
    """Put spaces around CJK characters, so the full-text index can find a word inside a Chinese sentence."""
    return WS.sub(" ", CJK.sub(r" \1 ", s)).strip()


def cjk_join(s: str) -> str:
    """Undo cjk_split for display."""
    return re.sub(r"(?<=[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uac00-\ud7af]) "
                  r"(?=[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uac00-\ud7af])", "", s)


def _num(name: str) -> int:
    m = re.search(r"(\d+)\.xml$", name)
    return int(m.group(1)) if m else 0


def _ooxml_part(zf: zipfile.ZipFile, member: str) -> str:
    """Text of <w:t>/<a:t>/<t> elements, with a line break after each paragraph."""
    out = []
    with zf.open(member) as f:
        for _, el in iterparse(f, events=("end",)):
            tag = el.tag.rsplit("}", 1)[-1]
            if tag == "t":
                if el.text:
                    out.append(el.text)
            elif tag in ("p", "si", "row"):
                out.append("\n")
            elif tag in ("tab", "br", "c"):
                out.append(" ")
            el.clear()
    return "".join(out)


def _odf_part(zf: zipfile.ZipFile, member: str) -> str:
    out = []
    with zf.open(member) as f:
        for _, el in iterparse(f, events=("end",)):
            if el.tag.rsplit("}", 1)[-1] in ("p", "h"):
                out.append("".join(el.itertext()))
                el.clear()
    return "\n".join(out)


def office(path: str, ext: str) -> str:
    with zipfile.ZipFile(path) as zf:
        infos = zf.infolist()
        if sum(i.file_size for i in infos) > MAX_UNZIPPED:
            raise ValueError("unpacks to more than 400 MB")
        names = {i.filename for i in infos}
        if ext in ODF:
            return _odf_part(zf, "content.xml") if "content.xml" in names else ""
        if ext in WORD:
            parts = ["word/document.xml"] + sorted(
                n for n in names if re.match(r"word/(header|footer|footnotes|endnotes|comments)\d*\.xml$", n))
        elif ext in SLIDES:
            parts = (sorted((n for n in names if re.match(r"ppt/slides/slide\d+\.xml$", n)), key=_num)
                     + sorted((n for n in names if re.match(r"ppt/notesSlides/notesSlide\d+\.xml$", n)), key=_num))
        else:
            parts = ["xl/sharedStrings.xml"] + sorted(
                (n for n in names if re.match(r"xl/worksheets/sheet\d+\.xml$", n)), key=_num)
        return "\n".join(_ooxml_part(zf, p) for p in parts if p in names)


def pdf(path: str, max_chars: int, max_pages: int) -> str:
    from pypdf import PdfReader
    logging.getLogger("pypdf").setLevel(logging.CRITICAL)
    r = PdfReader(path)
    if r.is_encrypted:
        try:
            r.decrypt("")
        except Exception:
            raise ValueError("password protected")
    out, n = [], 0
    for i, page in enumerate(r.pages):
        if i >= max_pages or n >= max_chars:
            break
        t = page.extract_text() or ""
        out.append(t)
        n += len(t)
    return "\n".join(out)


def read_text(path: str, max_bytes: int) -> str | None:
    with open(path, "rb") as f:
        b = f.read(max_bytes)
    if b.startswith(codecs.BOM_UTF8):
        return b[3:].decode("utf-8", "replace")
    if b[:2] in (codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE):
        return b.decode("utf-16", "replace")
    if b"\x00" in b[:4096]:
        return None   # binary
    try:
        return b.decode("utf-8")
    except UnicodeDecodeError as e:
        if e.start >= len(b) - 4:          # only the cut at max_bytes is broken
            return b.decode("utf-8", "ignore")
    try:
        return b.decode("gb18030")
    except UnicodeDecodeError:
        return b.decode("cp1252", "replace")


def _markup(s: str) -> str:
    s = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", s)
    return html.unescape(re.sub(r"<[^>]+>", " ", s))


def _rtf(s: str) -> str:
    s = re.sub(r"\{\\\*[^{}]*\}", " ", s)
    s = re.sub(r"\\'[0-9a-fA-F]{2}", "", s)
    s = re.sub(r"\\[a-zA-Z]+-?\d* ?", " ", s)
    return s.replace("{", "").replace("}", "")


def _src(v) -> str:
    return "".join(x for x in v if isinstance(x, str)) if isinstance(v, list) else str(v or "")


_SOURCE = re.compile(r'"source"\s*:\s*')


def _ipynb(s: str) -> str:
    """Cell sources of a notebook. A notebook that is not valid JSON (damaged, or cut off) still gives the
    sources that can be decoded one by one."""
    try:
        nb = json.loads(s)
        return "\n".join(_src(c.get("source")) for c in nb.get("cells") or [] if isinstance(c, dict))
    except (ValueError, AttributeError):
        pass
    dec, out = json.JSONDecoder(), []
    for m in _SOURCE.finditer(s):
        try:
            out.append(_src(dec.raw_decode(s, m.end())[0]))
        except ValueError:
            continue
    if not out:
        raise ValueError("not a notebook (no readable cells)")
    return "\n".join(out)


def extract_file(path: str, ext: str, limits: dict) -> tuple[str, str]:
    """(status, text). status: ok / empty / skipped:<why> / error:<why>."""
    warnings.simplefilter("ignore")
    max_chars = int(limits.get("content_max_chars", 200000))
    try:
        if ext in WORD | SLIDES | SHEETS | ODF:
            t = office(path, ext)
        elif ext == ".pdf":
            t = pdf(path, max_chars, int(limits.get("pdf_max_pages", 150)))
        else:
            # notebooks hold big embedded images, so they are read whole (up to the Office/PDF size) to stay valid JSON
            mb = limits.get("office_pdf_max_mb", 150) if ext == ".ipynb" else limits.get("text_max_mb", 5)
            t = read_text(path, int(float(mb) * 1024 * 1024))
            if t is None:
                return "skipped:binary", ""
            if ext in MARKUP:
                t = _markup(t)
            elif ext == ".rtf":
                t = _rtf(t)
            elif ext == ".ipynb":
                t = _ipynb(t)
    except zipfile.BadZipFile:
        return "error:not a valid Office file", ""
    except Exception as e:  # noqa: BLE001 - any reader failure only costs this file
        return f"error:{type(e).__name__}: {e}"[:200], ""
    # broken PDFs can yield lone surrogates, which cannot be stored as UTF-8
    t = (t or "").encode("utf-8", "replace").decode("utf-8")
    t = WS.sub(" ", t).strip()[:max_chars]
    if not t:
        return "empty", ""
    return "ok", cjk_split(t)


def run_pool(items: list, workers: int, timeout: float, stop: threading.Event, limits: dict):
    """Yield (item, status, text) for items (id, path, ext). workers <= 0 reads in this process (tests). A file that
    takes longer than timeout is given up: its worker pool is replaced and the other files go on."""
    if workers <= 0:
        for it in items:
            if stop.is_set():
                return
            yield (it, *extract_file(it[1], it[2], limits))
        return
    import multiprocessing as mp
    ctx = mp.get_context("spawn")
    pending = deque(items)
    while pending and not stop.is_set():
        pool = ctx.Pool(workers, maxtasksperchild=200)
        inflight: deque = deque()
        try:
            while (pending or inflight) and not stop.is_set():
                while pending and len(inflight) < workers * 3:
                    it = pending.popleft()
                    inflight.append((it, pool.apply_async(extract_file, (it[1], it[2], limits))))
                it, res = inflight[0]
                try:
                    status, text = res.get(timeout=timeout)
                except mp.TimeoutError:
                    inflight.popleft()
                    pending.extendleft(reversed([x[0] for x in inflight]))
                    inflight.clear()
                    yield it, "error:timed out", ""
                    break   # a worker is stuck: new pool
                except Exception as e:  # noqa: BLE001 - a worker died
                    status, text = f"error:{type(e).__name__}: {e}"[:200], ""
                inflight.popleft()
                yield it, status, text
        finally:
            pool.terminate()
            pool.join()
