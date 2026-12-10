"""The index: one SQLite file with a table of files, a trigram index of their paths (substring search on names and
folders) and a full-text index of what is inside them."""
from __future__ import annotations

import sqlite3
from pathlib import Path

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS files(
    id INTEGER PRIMARY KEY,
    path TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    ext TEXT NOT NULL,
    is_dir INTEGER NOT NULL,
    size INTEGER NOT NULL,
    mtime REAL NOT NULL,
    attrs INTEGER NOT NULL DEFAULT 0,
    gen INTEGER NOT NULL,
    content_mtime REAL,          -- mtime of the version whose text is indexed; NULL = not read yet
    content_status TEXT          -- ok / empty / skipped:<why> / error:<why>
);
CREATE VIRTUAL TABLE IF NOT EXISTS path_fts USING fts5(path, content='files', content_rowid='id',
                                                       tokenize='trigram');
-- rowid = files.id. CJK characters are stored space-separated (extract.cjk_split) so words inside Chinese text
-- are found as phrases of single characters.
CREATE VIRTUAL TABLE IF NOT EXISTS text_fts USING fts5(body, tokenize='unicode61 remove_diacritics 2');
CREATE TRIGGER IF NOT EXISTS files_ai AFTER INSERT ON files BEGIN
    INSERT INTO path_fts(rowid, path) VALUES (new.id, new.path);
END;
CREATE TRIGGER IF NOT EXISTS files_ad AFTER DELETE ON files BEGIN
    INSERT INTO path_fts(path_fts, rowid, path) VALUES ('delete', old.id, old.path);
    DELETE FROM text_fts WHERE rowid = old.id;
END;
CREATE TRIGGER IF NOT EXISTS files_au AFTER UPDATE OF path ON files BEGIN
    INSERT INTO path_fts(path_fts, rowid, path) VALUES ('delete', old.id, old.path);
    INSERT INTO path_fts(rowid, path) VALUES (new.id, new.path);
END;
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
"""


def connect(path: str | Path | None = None) -> sqlite3.Connection:
    con = sqlite3.connect(str(path or config.db_path()), timeout=60, check_same_thread=False)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    con.executescript(SCHEMA)
    return con


def get_meta(con: sqlite3.Connection, key: str, default=None):
    row = con.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row[0] if row else default


def set_meta(con: sqlite3.Connection, key: str, value) -> None:
    con.execute("INSERT INTO meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, str(value)))


def connect_ro(path: str | Path | None = None) -> sqlite3.Connection:
    """Read-only connection (the MCP's searches): can never change the index. Raises FileNotFoundError if there is
    no index yet."""
    p = Path(path or config.db_path())
    if not p.exists():
        raise FileNotFoundError(f"no index at {p}")
    con = sqlite3.connect(f"{p.resolve().as_uri()}?mode=ro", uri=True, timeout=30, check_same_thread=False)
    con.execute("PRAGMA query_only=1")
    return con
