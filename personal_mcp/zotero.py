r"""Zotero: the person's library, worked on together by the person (Zotero window) and the agent (config/zotero.yaml).

Reads go to Zotero's local API on this PC (no key, Zotero must be running with the local API switched on) and to
the full-text caches in Zotero's data folder. Writes go to the zotero.org web API with the person's key from the
owner-only data folder (secrets/zotero_api_key.txt); the key is never returned, logged or put in an error message.
Nothing here can delete or trash anything: there is no DELETE request and the `deleted` field is protected.
Everything the agent adds is tagged (added_tag) so the person can review it.
"""
from __future__ import annotations

import hashlib
import html
import json
import mimetypes
import os
import sys
import re
import secrets as _secrets
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path


from .paths import CONFIG, key_file, load_config, secret_value, sub

CONFIG_PATH = CONFIG / "zotero.yaml"
KEY_RE = re.compile(r"^[A-Z0-9]{8}$")
_NO_PROXY = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_user: dict = {}  # cached /keys/current reply (userID, username, access) for the key in the file


class ZoteroRefused(Exception):
    pass


def config() -> dict:
    return load_config("zotero.yaml")


def _lim(cfg: dict, name: str, default: int) -> int:
    return int((cfg.get("limits") or {}).get(name, default))


def key_path() -> Path:
    """Where the person puts the key: a ZOTERO_API_KEY=... line in the shared secrets file (with the PPMS key)."""
    return key_file()


def _read_key() -> str:
    own = sub("secrets") / "zotero_api_key.txt"  # a file of its own (key alone) also works
    return secret_value(own, "ZOTERO_API_KEY") or secret_value(key_path(), "ZOTERO_API_KEY", bare_ok=False)


def has_key() -> bool:
    return bool(_read_key())


def _key() -> str:
    k = _read_key()
    if not k:
        raise ZoteroRefused(f"No Zotero API key yet. The person makes one at https://www.zotero.org/settings/keys/new "
                            f"(personal library: library, notes and write access) and adds the line "
                            f"ZOTERO_API_KEY=<key> to {key_path()}.")
    return k


def check_key(k: str) -> str:
    if not KEY_RE.match(k or ""):
        raise ValueError(f"{k!r} is not a Zotero key (8 capital letters or digits, e.g. 'AB12CD34').")
    return k


# ============================================================ HTTP
def _request(url: str, method: str = "GET", body: bytes | None = None, headers: dict | None = None,
             timeout: float = 30, local: bool = False) -> tuple[int, dict, bytes]:
    req = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    try:
        with (_NO_PROXY.open(req, timeout=timeout) if local else urllib.request.urlopen(req, timeout=timeout)) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as ex:
        return ex.code, dict(ex.headers or {}), ex.read() or b""
    except urllib.error.URLError as ex:
        if local:
            raise RuntimeError("Zotero is not reachable on this PC (is it running?): " + str(ex.reason)) from None
        raise RuntimeError(f"{urllib.parse.urlsplit(url).netloc} could not be reached: {ex.reason}") from None


def local_get(path: str, params: dict | None = None, cfg: dict | None = None, raw: bool = False):
    """GET from the local API, e.g. local_get('/items/top', {'q': 'ptychography'})."""
    cfg = cfg or config()
    q = {k: v for k, v in (params or {}).items() if v not in (None, "")}
    url = cfg["local_api"].rstrip("/") + path + ("?" + urllib.parse.urlencode(q) if q else "")
    for _ in range(2):  # one retry: Zotero sometimes answers 500 while it loads a citation style
        code, hdr, body = _request(url, headers={"Zotero-API-Version": "3"}, timeout=float(cfg.get("timeout_s", 30)),
                                   local=True)
        if code < 500:
            break
    text = body.decode("utf-8", "replace")
    if code == 403 and "not enabled" in text.lower():
        raise ZoteroRefused("Zotero's local API is off. The person turns it on in Zotero: Edit > Settings > Advanced > "
                            "'Allow other applications on this computer to communicate with Zotero'.")
    if code == 404:
        raise ValueError(f"Not found in the Zotero library: {path}")
    if code >= 400:
        raise RuntimeError(f"Zotero local API {path} returned HTTP {code}: {text[:200]}")
    if raw:
        return text, hdr
    return json.loads(text) if text.strip() else None


def local_status(cfg: dict | None = None) -> str:
    cfg = cfg or config()
    try:
        local_get("/items/top", {"limit": 1}, cfg)
        return "on"
    except ZoteroRefused:
        return "off (Settings > Advanced > Allow other applications ...)"
    except Exception as ex:  # noqa: BLE001
        return f"not reachable ({ex})"


class Web:
    """The zotero.org web API for the person's own library, with the key from the secrets folder."""

    def __init__(self, cfg: dict | None = None):
        self.cfg = cfg or config()
        self.key = _key()
        self.base = self.cfg.get("web_api", "https://api.zotero.org").rstrip("/")

    def _scrub(self, text: str) -> str:
        return text.replace(self.key, "<key>")

    def call(self, method: str, path: str, data=None, headers: dict | None = None, ok=(200,), form: dict | None = None):
        if method not in ("GET", "POST", "PATCH"):
            raise ZoteroRefused(f"{method} requests are not possible through the MCP (nothing can be deleted).")
        h = {"Zotero-API-Version": "3", "Zotero-API-Key": self.key, **(headers or {})}
        body = None
        if form is not None:
            body = urllib.parse.urlencode(form).encode()
            h["Content-Type"] = "application/x-www-form-urlencoded"
        elif data is not None:
            body = json.dumps(data).encode()
            h["Content-Type"] = "application/json"
        code, hdr, raw = _request(self.base + path, method, body, h, float(self.cfg.get("timeout_s", 30)))
        text = self._scrub(raw.decode("utf-8", "replace"))
        if code not in ok:
            msg = {403: "the key does not allow this (it needs library, notes and write access)",
                   412: "the item changed in the meantime", 413: "the Zotero storage quota is full",
                   429: "too many requests; wait a minute"}.get(code, "")
            raise RuntimeError(f"Zotero web API {method} {path.split('?')[0]} returned HTTP {code} {msg}: {text[:300]}")
        return (json.loads(text) if text.strip() else None), hdr

    def user(self) -> dict:
        global _user
        if _user.get("_for") != hashlib.sha256(self.key.encode()).hexdigest():
            d, _ = self.call("GET", "/keys/current")
            _user = {"userID": d.get("userID"), "username": d.get("username"), "access": d.get("access"),
                     "_for": hashlib.sha256(self.key.encode()).hexdigest()}
        return _user

    @property
    def lib(self) -> str:
        return f"/users/{self.user()['userID']}"

    def can_write(self) -> bool:
        a = (self.user().get("access") or {}).get("user") or {}
        return bool(a.get("library") and a.get("write"))

    def item(self, key: str) -> dict:
        d, _ = self.call("GET", f"{self.lib}/items/{check_key(key)}")
        return d

    def template(self, item_type: str, link_mode: str = "") -> dict:
        q = {"itemType": item_type, **({"linkMode": link_mode} if link_mode else {})}
        d, _ = self.call("GET", "/items/new?" + urllib.parse.urlencode(q))
        return d

    def create(self, objs: list[dict], kind: str = "items") -> list[str]:
        """POST new items or collections; returns their keys. A write token makes a retried request a no-op."""
        if not objs:
            return []
        if len(objs) > _lim(self.cfg, "items_per_write", 50):
            raise ZoteroRefused(f"At most {_lim(self.cfg, 'items_per_write', 50)} per request.")
        d, _ = self.call("POST", f"{self.lib}/{kind}", objs, {"Zotero-Write-Token": _secrets.token_hex(16)})
        failed = d.get("failed") or {}
        if failed:
            raise RuntimeError("Zotero refused: " + "; ".join(f"#{i}: {f.get('message')}" for i, f in failed.items()))
        ok = d.get("successful") or {}
        return [ok[str(i)]["key"] for i in range(len(objs)) if str(i) in ok]

    def patch(self, key: str, change, tries: int = 2) -> dict:
        """change: dict of fields, or a function(current data) -> dict. Retries once if the item changed meanwhile."""
        for n in range(tries):
            cur = self.item(key)
            data = cur["data"]
            if data.get("deleted"):
                raise ZoteroRefused(f"Item {key} is in the trash; the person restores it in Zotero first.")
            body = change(data) if callable(change) else change
            if not body:
                return data
            try:
                self.call("PATCH", f"{self.lib}/items/{key}", body,
                          {"If-Unmodified-Since-Version": str(cur["version"])}, ok=(204,))
                return {**data, **body}
            except RuntimeError as ex:
                if "HTTP 412" not in str(ex) or n == tries - 1:
                    raise
        return {}

    def collections(self) -> list[dict]:
        out, start = [], 0
        while True:
            d, hdr = self.call("GET", f"{self.lib}/collections?limit=100&start={start}")
            out += d or []
            start += 100
            if start >= int(hdr.get("Total-Results", 0) or 0):
                return out


# ============================================================ collections
def resolve_collection(name_or_key: str, colls: list[dict]) -> dict | None:
    """A collection by key, by name (case-insensitive) or by path 'Parent/Child'. None if there is none; error if
    the name is ambiguous."""
    s = (name_or_key or "").strip()
    if not s:
        return None
    by_key = {c["key"]: c for c in colls}
    if s in by_key:
        return by_key[s]

    def path(c):
        parts, seen = [], set()
        while c and c["key"] not in seen:
            seen.add(c["key"])
            parts.append(c["data"]["name"])
            c = by_key.get(c["data"].get("parentCollection") or "")
        return "/".join(reversed(parts))
    hits = [c for c in colls if (path(c).lower() == s.lower() if "/" in s else c["data"]["name"].lower() == s.lower())]
    if len(hits) > 1:
        raise ValueError(f"{len(hits)} collections are named {s!r}: " + ", ".join(f"{path(c)} ({c['key']})" for c in hits)
                         + ". Use the key or the full path.")
    return hits[0] if hits else None


def collection_tree(colls: list[dict]) -> list[dict]:
    by_parent: dict[str, list] = {}
    for c in colls:
        by_parent.setdefault(c["data"].get("parentCollection") or "", []).append(c)
    out = []

    def walk(parent, depth):
        for c in sorted(by_parent.get(parent, []), key=lambda c: c["data"]["name"].lower()):
            out.append({"key": c["key"], "name": "  " * depth + c["data"]["name"],
                        "items": (c.get("meta") or {}).get("numItems")})
            walk(c["key"], depth + 1)
    walk("", 0)
    return out


# ============================================================ reading
def brief(it: dict) -> dict:
    d, m = it.get("data") or {}, it.get("meta") or {}
    out = {"key": d.get("key") or it.get("key"), "type": d.get("itemType"), "title": d.get("title") or d.get("note", "")[:80],
           "creators": m.get("creatorSummary") or "", "year": (m.get("parsedDate") or d.get("date") or "")[:4]}
    for f in ("publicationTitle", "bookTitle", "proceedingsTitle", "publisher", "DOI", "ISBN", "url"):
        if d.get(f):
            out[f] = d[f]
    if d.get("tags"):
        out["tags"] = [t["tag"] for t in d["tags"]]
    if d.get("collections"):
        out["collections"] = d["collections"]
    if m.get("numChildren"):
        out["children"] = m["numChildren"]
    return out


def note_text(note_html: str) -> str:
    t = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</h\d>|</li>", "\n", note_html or "")
    t = re.sub(r"<[^>]+>", "", t)
    return re.sub(r"\n{3,}", "\n\n", html.unescape(t)).strip()


def text_to_note_html(text: str) -> str:
    """Plain text or simple Markdown to note HTML; text that already starts with a tag is kept as HTML."""
    if text.lstrip().startswith("<"):
        return text
    out = []
    for block in re.split(r"\n\s*\n", text.strip()):
        lines = block.splitlines()
        if all(re.match(r"\s*[-*] ", ln) for ln in lines):
            out.append("<ul>" + "".join(f"<li>{_inline(re.sub(r'^\s*[-*] ', '', ln))}</li>" for ln in lines) + "</ul>")
        elif re.match(r"#{1,3} ", lines[0]) and len(lines) == 1:
            n = len(lines[0]) - len(lines[0].lstrip("#"))
            out.append(f"<h{n}>{_inline(lines[0][n:].strip())}</h{n}>")
        else:
            out.append("<p>" + "<br/>".join(_inline(ln) for ln in lines) + "</p>")
    return "\n".join(out)


def _inline(s: str) -> str:
    s = html.escape(s)
    s = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", s)
    return re.sub(r"(?<!\*)\*(?!\*)(.+?)\*", r"<em>\1</em>", s)


def storage_dir(cfg: dict | None = None) -> Path:
    return Path((cfg or config()).get("data_dir") or Path.home() / "Zotero").expanduser() / "storage"


def attachment_info(att: dict, cfg: dict | None = None) -> dict:
    d = att.get("data") or {}
    info = {"key": d.get("key"), "title": d.get("title"), "linkMode": d.get("linkMode"),
            "contentType": d.get("contentType")}
    folder = storage_dir(cfg) / (d.get("key") or "")
    if d.get("linkMode") in ("imported_file", "imported_url") and d.get("filename"):
        f = folder / d["filename"]
        info["file"] = str(f) if f.exists() else f"{f} (not on this PC yet: not synced or not downloaded)"
    elif d.get("linkMode") == "linked_file" and d.get("path"):
        info["file"] = d["path"]
    elif d.get("url"):
        info["url"] = d["url"]
    info["fulltext_indexed"] = (folder / ".zotero-ft-cache").exists()
    return info


def fulltext(att_key: str, cfg: dict | None = None) -> str | None:
    """The text Zotero extracted from an attachment (its .zotero-ft-cache), or the local API's full text."""
    f = storage_dir(cfg) / check_key(att_key) / ".zotero-ft-cache"
    if f.is_file():
        return f.read_text(encoding="utf-8", errors="replace")
    try:
        d = local_get(f"/items/{att_key}/fulltext", cfg=cfg)
        return (d or {}).get("content")
    except (ValueError, RuntimeError):
        return None


# ============================================================ adding by identifier (DOI, arXiv, ISBN)
CSL_TYPES = {"article-journal": "journalArticle", "journal-article": "journalArticle", "book": "book",
             "chapter": "bookSection", "book-chapter": "bookSection", "paper-conference": "conferencePaper",
             "proceedings-article": "conferencePaper", "report": "report", "thesis": "thesis",
             "dissertation": "thesis", "dataset": "dataset", "posted-content": "preprint", "article": "preprint",
             "webpage": "webpage", "patent": "patent", "standard": "standard"}
CONTAINER = {"journalArticle": "publicationTitle", "conferencePaper": "proceedingsTitle", "bookSection": "bookTitle",
             "preprint": "repository", "report": "institution"}


def parse_identifier(s: str) -> tuple[str, str]:
    s = (s or "").strip()
    m = re.search(r"(10\.\d{4,9}/\S+)", s)
    if m:
        return "doi", m.group(1).rstrip(".,;)")
    m = re.search(r"(?:arxiv[:/]|arxiv\.org/(?:abs|pdf)/)(\d{4}\.\d{4,5})(v\d+)?", s, re.I) or \
        re.fullmatch(r"(\d{4}\.\d{4,5})(v\d+)?", s)
    if m:
        return "doi", f"10.48550/arXiv.{m.group(1)}"
    isbn = re.sub(r"[-\s]", "", re.sub(r"(?i)^isbn[-:\s]*(1[03])?:?", "", s))
    if re.fullmatch(r"\d{9}[\dXx]|\d{13}", isbn):
        return "isbn", isbn.upper()
    raise ValueError(f"{s!r} is not a DOI, arXiv id or ISBN. Other items: use zotero_add_item with the fields.")


def csl_lookup(doi: str, timeout: float = 30) -> dict:
    code, _, body = _request("https://doi.org/" + urllib.parse.quote(doi, safe="/:.()-_;"),
                             headers={"Accept": "application/vnd.citationstyles.csl+json"}, timeout=timeout)
    if code != 200:
        raise ValueError(f"doi.org has no metadata for {doi} (HTTP {code}).")
    return json.loads(body.decode("utf-8", "replace"))


def isbn_lookup(isbn: str, timeout: float = 30) -> dict:
    url = f"https://openlibrary.org/api/books?bibkeys=ISBN:{isbn}&format=json&jscmd=data"
    code, _, body = _request(url, timeout=timeout)
    d = json.loads(body.decode("utf-8", "replace")) if code == 200 else {}
    b = d.get(f"ISBN:{isbn}")
    if not b:
        raise ValueError(f"Open Library has no book with ISBN {isbn}; add it with zotero_add_item instead.")
    return b


def _date(parts) -> str:
    try:
        p = (parts or {}).get("date-parts", [[]])[0]
        return "-".join(f"{int(x):02d}" if i else str(int(x)) for i, x in enumerate(p) if x)
    except (TypeError, ValueError, IndexError):
        return ""


def csl_to_fields(c: dict) -> tuple[str, dict]:
    itype = CSL_TYPES.get(c.get("type", ""), "document")
    f = {"title": c.get("title") if isinstance(c.get("title"), str) else (c.get("title") or [""])[0],
         "DOI": c.get("DOI", ""), "url": c.get("URL", ""), "volume": c.get("volume", ""), "issue": c.get("issue", ""),
         "pages": c.get("page", ""), "publisher": c.get("publisher", ""), "place": c.get("publisher-place", ""),
         "ISSN": (c.get("ISSN") or [""])[0] if isinstance(c.get("ISSN"), list) else c.get("ISSN", ""),
         "ISBN": (c.get("ISBN") or [""])[0] if isinstance(c.get("ISBN"), list) else c.get("ISBN", ""),
         "abstractNote": note_text(c.get("abstract", "")), "language": c.get("language", ""),
         "date": _date(c.get("issued") or c.get("published-print") or c.get("published-online")),
         "journalAbbreviation": c.get("container-title-short", "")}
    cont = c.get("container-title")
    cont = cont[0] if isinstance(cont, list) and cont else cont if isinstance(cont, str) else ""
    if f["DOI"].lower().startswith("10.48550/arxiv."):
        itype, cont = "preprint", "arXiv"
        f["archiveID"] = "arXiv:" + f["DOI"].split(".", 2)[2]
        f["url"] = f["url"] or "https://arxiv.org/abs/" + f["DOI"].split(".", 2)[2]
    if cont and itype in CONTAINER:
        f[CONTAINER[itype]] = cont
    creators = []
    for role, ctype in (("author", "author"), ("editor", "editor")):
        for a in c.get(role) or []:
            if a.get("family"):
                creators.append({"creatorType": ctype, "lastName": a["family"], "firstName": a.get("given", "")})
            elif a.get("literal") or a.get("name"):
                creators.append({"creatorType": ctype, "name": a.get("literal") or a.get("name")})
    f["creators"] = creators
    return itype, f


def openlibrary_to_fields(b: dict, isbn: str) -> tuple[str, dict]:
    creators = []
    for a in b.get("authors") or []:
        n = a.get("name", "").strip()
        if n:
            first, _, last = n.rpartition(" ")
            creators.append({"creatorType": "author", "lastName": last, "firstName": first} if first
                            else {"creatorType": "author", "name": n})
    return "book", {"title": b.get("title", "") + (f": {b['subtitle']}" if b.get("subtitle") else ""),
                    "creators": creators, "publisher": ", ".join(p.get("name", "") for p in b.get("publishers") or []),
                    "place": ", ".join(p.get("name", "") for p in b.get("publish_places") or []),
                    "date": b.get("publish_date", ""), "ISBN": isbn, "numPages": str(b.get("number_of_pages") or ""),
                    "url": b.get("url", "")}


def fill_template(template: dict, fields: dict) -> tuple[dict, list[str]]:
    """Put fields into a web-API item template; returns (item, fields that this item type does not have)."""
    item, unknown = dict(template), []
    for k, v in fields.items():
        if v in ("", None, []):
            continue
        if k in item:
            item[k] = v
        else:
            unknown.append(k)
    return item, unknown


# ============================================================ files
def check_attach_path(path: str, cfg: dict) -> Path:
    p = Path(path).expanduser().resolve()
    roots = [Path(r).expanduser().resolve() for r in cfg.get("attach_roots") or []]
    if not any(p == r or r in p.parents for r in roots):
        raise ZoteroRefused(f"{p} is outside the folders files may be attached from (attach_roots in config/zotero.yaml: "
                            + ", ".join(map(str, roots)) + ").")
    if p.suffix.lower() not in {t.lower() for t in cfg.get("attach_types") or []}:
        raise ZoteroRefused(f"{p.suffix or 'files without a type'} can't be attached (attach_types in config/zotero.yaml).")
    if not p.is_file():
        raise ValueError(f"{p} is not a file.")
    if p.stat().st_size > _lim(cfg, "attach_max_mb", 200) * 1024 * 1024:
        raise ZoteroRefused(f"{p.name} is over the attach size limit ({_lim(cfg, 'attach_max_mb', 200)} MB).")
    return p


def upload_file(web: Web, att_key: str, p: Path) -> str:
    """Zotero web API file upload: authorise, send to storage, register."""
    data = p.read_bytes()
    form = {"md5": hashlib.md5(data).hexdigest(), "filename": p.name, "filesize": str(len(data)),
            "mtime": str(int(p.stat().st_mtime * 1000))}
    auth, _ = web.call("POST", f"{web.lib}/items/{att_key}/file", headers={"If-None-Match": "*"}, form=form)
    if (auth or {}).get("exists"):
        return "file already in Zotero storage"
    body = auth["prefix"].encode() + data + auth["suffix"].encode()
    code, _, raw = _request(auth["url"], "POST", body, {"Content-Type": auth["contentType"]},
                            timeout=max(120, len(data) / 2e5))
    if code not in (200, 201):
        raise RuntimeError(f"Storage upload failed: HTTP {code} {raw[:200]!r}")
    web.call("POST", f"{web.lib}/items/{att_key}/file", headers={"If-None-Match": "*"},
             form={"upload": auth["uploadKey"]}, ok=(204,))
    return f"uploaded {len(data) / 1e6:.1f} MB"


def content_type(p: Path) -> str:
    return mimetypes.guess_type(p.name)[0] or "application/octet-stream"


def startfile(uri: str) -> None:
    os.startfile(uri)  # noqa: S606  (zotero:// links open in the Zotero window)
