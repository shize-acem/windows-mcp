"""File search for the agent, from the FileFinder index (filefinder/): a cache the PERSON builds and refreshes by
running Build-FileIndex.bat; the agent can't start indexing. What the agent gets is deliberately limited:

- names, folders, sizes, dates and a short matching snippet; never a whole file, and no tool reads or opens files;
- the index is opened READ-ONLY (sqlite mode=ro): the MCP can't change it;
- files that may hold secrets (filefinder/privacy.py: keys, passwords, recovery codes, .env, .pem, SSH and
  password-manager folders, ...) are left out of the results, as are paths matching the privacy block list
  (registry.yaml block_titles); the text of secret files is not even in the index;
- values after "password:", "api_key=" and long key-like strings in snippets are replaced by [hidden].
"""
from __future__ import annotations

import os
import time
from pathlib import Path

from filefinder import config as ff_config
from filefinder import db as ff_db
from filefinder import privacy, search as ff_search

MAX_LIMIT = 100
SNIPPET_CHARS = 300
STALE_DAYS = 7          # older index: results say so, and that the person can refresh it with Build-FileIndex.bat
REFRESH = "the person refreshes it by running Build-FileIndex.bat (in the MCP folder)"


class NoIndex(RuntimeError):
    pass


def _cfg() -> dict:
    return ff_config.load()


def _connect():
    try:
        return ff_db.connect_ro()
    except FileNotFoundError:
        raise NoIndex("There is no file index yet. The person builds it once by running Build-FileIndex.bat (in the "
                      "MCP folder); the first run takes a while. Ask them to.") from None


def allowed(path: str, title_blocked) -> str | None:
    """None if the agent may see this path, else why not."""
    if privacy.secret_path(path):
        return "may hold secrets"
    if title_blocked and title_blocked(path):
        return "matches the privacy block list"
    return None


def run_search(query: str, mode: str = "both", limit: int = 30, title_blocked=None) -> dict:
    limit = max(1, min(int(limit), MAX_LIMIT))
    con = _connect()
    try:
        hits = ff_search.search(con, query, mode, limit=limit * 3)   # room for what is filtered out
        last = ff_db.get_meta(con, "last_update")
    finally:
        con.close()
    out, hidden = [], 0
    for h in hits:
        if allowed(h.path, title_blocked):
            hidden += 1
            continue
        d = {"path": h.path, "kind": "folder" if h.is_dir else "file", "modified": time.strftime(
            "%Y-%m-%d %H:%M", time.localtime(h.mtime))}
        if not h.is_dir:
            d["size"] = h.size
        if h.snippet:
            d["found_inside"] = privacy.redact(h.snippet)[:SNIPPET_CHARS]
        out.append(d)
        if len(out) >= limit:
            break
    res = {"query": query, "mode": mode, "count": len(out), "results": out}
    if hidden:
        res["hidden"] = f"{hidden} private result(s) left out (may hold secrets or on the privacy block list)"
    res["index_built"] = _when(last)
    from filefinder import watcher
    if not watcher.running() and (not last or time.time() - float(last) > STALE_DAYS * 86400):
        res["note"] = (f"The index was last refreshed {_when(last)}: files made or changed since then are missing. "
                       f"If that matters, {REFRESH}.")
    return res


def _when(last) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(float(last))) if last else "never"


def status() -> dict:
    from filefinder import indexer, watcher
    cfg = _cfg()
    d: dict = {"index": str(ff_config.db_path()), "settings": str(ff_config.config_path()), "roots": cfg["roots"],
               "refresh": REFRESH}
    if watcher.running():
        d["live_updates"] = "on (the optional watch service applies file changes as they happen)"
    try:
        con = _connect()
    except NoIndex as e:
        d["state"] = str(e)
        return d
    try:
        s = indexer.stats(con)
        private = con.execute("SELECT COUNT(*) FROM files WHERE content_status = 'skipped:private'").fetchone()[0]
    finally:
        con.close()
    last = s["last_update"]
    d.update(files=s["files"], folders=s["folders"], text_indexed=s["text_indexed"],
             private_files_not_read=private,
             last_full_update=_when(last),
             size_mb=s["db_mb"])
    ws = watcher.read_state()
    if ws.get("last_change"):
        d["last_live_change"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ws["last_change"]))
    if ws.get("errors"):
        d["watch_notes"] = ws["errors"][-3:]
    return d


def known_path(path: str) -> str:
    """The indexed path exactly as stored (case-insensitive match), or raise: the agent can only point at files the
    index knows, never at arbitrary paths."""
    con = _connect()
    try:
        row = con.execute("SELECT path FROM files WHERE path = ? COLLATE NOCASE", (os.path.normpath(path),)).fetchone()
    finally:
        con.close()
    if not row:
        raise ValueError(f"{path!r} is not in the file index (use a path from file_search).")
    return row[0]
