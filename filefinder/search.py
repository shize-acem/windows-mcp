"""Search the index.

Query syntax (the same in the window and on the command line):
    yale talk          every word must appear (in the path for name search, in the text for inside-file search)
    "march yale"       an exact phrase
    -backup            leave out results containing this word
    ext:pptx,pdf       only these file types
    path:2023          the path must contain this (useful with inside-file search)
    folder: / file:    only folders / only files
"""
from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass, field

from .extract import CJK, cjk_join, cjk_split

TOKEN = re.compile(r'(-?)(?:([A-Za-z]+):)?(?:"([^"]*)"?|(\S*))')


@dataclass
class Query:
    terms: list = field(default_factory=list)
    neg: list = field(default_factory=list)
    exts: list = field(default_factory=list)
    paths: list = field(default_factory=list)
    kind: str = ""          # "", "file", "folder"


@dataclass
class Hit:
    id: int
    path: str
    name: str
    is_dir: int
    size: int
    mtime: float
    snippet: str = ""


def parse(text: str) -> Query:
    q = Query()
    for m in TOKEN.finditer(text):
        neg, key, quoted, bare = m.groups()
        val = quoted if quoted is not None else (bare or "")
        k = (key or "").lower()
        if k == "ext":
            q.exts += ["." + e.strip().lower().lstrip(".") for e in val.split(",") if e.strip()]
            continue
        if k == "path":
            if val:
                (q.neg if neg else q.paths).append(val.lower())
            continue
        if k in ("folder", "file") and not val:
            q.kind = k
            continue
        if key:
            val = f"{key}:{val}"
        val = val.strip().lower()
        if val:
            (q.neg if neg else q.terms).append(val)
    return q


def _phrase(t: str) -> str:
    return '"' + t.replace('"', '""') + '"'


def _filters(q: Query, where: list, args: list, path_terms: list) -> None:
    for t in path_terms:
        where.append("instr(lower(f.path), ?) > 0")
        args.append(t)
    if q.exts:
        where.append(f"f.ext IN ({','.join('?' * len(q.exts))})")
        args += q.exts
    if q.kind:
        where.append("f.is_dir = ?")
        args.append(1 if q.kind == "folder" else 0)


def search_names(con: sqlite3.Connection, q: Query, limit: int = 500) -> list[Hit]:
    pos = q.terms + q.paths
    where, args = [], []
    long_terms = [t for t in pos if len(t) >= 3]
    if long_terms:   # trigram index: substring match anywhere in the path
        where.append("f.id IN (SELECT rowid FROM path_fts WHERE path_fts MATCH ?)")
        args.append(" AND ".join(_phrase(t) for t in long_terms))
    _filters(q, where, args, [t for t in pos if len(t) < 3])
    for t in q.neg:
        where.append("instr(lower(f.path), ?) = 0")
        args.append(t)
    if not pos and not q.exts:
        return []
    # names that contain the words come first, then the newest
    score = " + ".join(["(instr(lower(f.name), ?) > 0)"] * len(q.terms))
    order = f"({score}) DESC, f.mtime DESC" if score else "f.mtime DESC"
    sql = (f"SELECT f.id, f.path, f.name, f.is_dir, f.size, f.mtime FROM files f WHERE {' AND '.join(where)}"
           f" ORDER BY {order} LIMIT ?")
    return [Hit(*r) for r in con.execute(sql, args + q.terms + [limit])]


def text_match(q: Query, prefix: bool = True) -> str:
    """FTS5 expression for the words; the last word of each unquoted term matches as a prefix (live typing)."""
    parts = []
    for t in q.terms:
        s = cjk_split(t)
        s = re.sub(r"[^\w\s]", " ", s).strip()
        if not s:
            continue
        p = _phrase(re.sub(r"\s+", " ", s))
        if prefix and not CJK.search(s[-1]):
            p += "*"
        parts.append(p)
    if not parts:
        return ""
    expr = " AND ".join(parts)
    for t in q.neg:
        s = re.sub(r"[^\w\s]", " ", cjk_split(t)).strip()
        if s:
            expr += " NOT " + _phrase(re.sub(r"\s+", " ", s))
    return expr


def search_content(con: sqlite3.Connection, q: Query, limit: int = 300) -> list[Hit]:
    match = text_match(q)
    if not match:
        return []
    where, args = ["text_fts MATCH ?"], [match]
    _filters(q, where, args, q.paths)
    sql = ("SELECT f.id, f.path, f.name, f.is_dir, f.size, f.mtime,"
           " snippet(text_fts, 0, '«', '»', ' … ', 14)"
           f" FROM text_fts JOIN files f ON f.id = text_fts.rowid WHERE {' AND '.join(where)}"
           " ORDER BY text_fts.rank LIMIT ?")
    try:
        rows = con.execute(sql, args + [limit]).fetchall()
    except sqlite3.OperationalError:
        return []
    return [Hit(*r[:6], snippet=cjk_join(r[6] or "")) for r in rows]


def search(con: sqlite3.Connection, text: str, mode: str = "names", limit: int = 500) -> list[Hit]:
    """mode: names / content / both (name hits first, then files whose text matches)."""
    q = parse(text)
    if mode == "names":
        return search_names(con, q, limit)
    if mode == "content":
        return search_content(con, q, limit)
    hits = search_names(con, q, limit)
    seen = {h.id for h in hits}
    hits += [h for h in search_content(con, q, limit) if h.id not in seen]
    return hits[:limit * 2]
