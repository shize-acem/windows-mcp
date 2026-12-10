"""Build and refresh the index: (1) scan names, sizes and dates of everything under the roots, (2) drop what is gone,
(3) read the text of new or changed files. Only files that changed since the last run are read again."""
from __future__ import annotations

import os
import re
import sqlite3
import stat
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field

from . import config, db, extract, privacy, scanner

PRIVACY_VERSION = "1"   # raise when privacy.py changes, so text already stored for newly private files is dropped


class Busy(RuntimeError):
    pass


@contextmanager
def index_lock():
    """One index update at a time (the window and the command line may both try)."""
    f = open(config.data_dir() / "index.lock", "a+")
    try:
        try:
            if os.name == "nt":
                import msvcrt
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise Busy("Another FileFinder is already updating the index.") from None
        yield
    finally:
        f.close()


@dataclass
class Status:
    phase: str = "idle"          # scanning / reading / done / stopped
    scanned: int = 0
    removed: int = 0
    content_total: int = 0
    content_done: int = 0
    content_ok: int = 0
    content_failed: int = 0
    online_only: int = 0
    current: str = ""
    errors: list = field(default_factory=list)


UPSERT = """INSERT INTO files(path, name, ext, is_dir, size, mtime, attrs, gen) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(path) DO UPDATE SET name = excluded.name, ext = excluded.ext, is_dir = excluded.is_dir,
    size = excluded.size, mtime = excluded.mtime, attrs = excluded.attrs, gen = excluded.gen"""


def _forget_failures(con) -> int:
    """Make files whose reading failed or that were too large be read again on this run (after a reader fix or a
    limit change). Binary and empty files are left alone."""
    n = con.execute("UPDATE files SET content_mtime = NULL WHERE content_status LIKE 'error:%'"
                    " OR content_status = 'skipped:too large'").rowcount
    con.commit()
    return n


def update(cfg: dict | None = None, stop: threading.Event | None = None, report=None, content: bool = True,
           retry_failed: bool = False) -> Status:
    cfg = cfg or config.load()
    stop = stop or threading.Event()
    st = Status()
    last = [0.0]

    def rep(force: bool = False):
        if report and (force or time.monotonic() - last[0] > 0.25):
            last[0] = time.monotonic()
            report(st)

    with index_lock():
        con = db.connect()
        try:
            st.phase = "scanning"
            rep(True)
            _privacy_sweep(con)
            _scan(con, cfg, stop, st, rep)
            if content and not stop.is_set():
                if retry_failed:
                    _forget_failures(con)
                st.phase = "reading"
                rep(True)
                _content(con, cfg, stop, st, rep)
            if not stop.is_set():
                db.set_meta(con, "last_update", time.time())
                con.commit()
        finally:
            con.close()
    st.phase = "stopped" if stop.is_set() else "done"
    rep(True)
    return st


def _scan(con, cfg, stop, st, rep) -> None:
    gen = int(db.get_meta(con, "gen", 0)) + 1
    done_roots = []
    for root in cfg["roots"]:
        if not os.path.isdir(root):
            st.errors.append(f"{root}: not found, its entries are kept")
            continue
        batch = []
        for row in scanner.walk(root, cfg["exclude_names"], cfg["exclude_paths"], stop, st.errors):
            batch.append((*row, gen))
            st.scanned += 1
            if len(batch) >= 5000:
                con.executemany(UPSERT, batch)
                con.commit()
                batch = []
                st.current = row[0]
                rep()
        if batch:
            con.executemany(UPSERT, batch)
            con.commit()
        if stop.is_set():
            return          # an interrupted scan deletes nothing
        done_roots.append(root)
    for root in done_roots:   # what was not seen in this scan is gone (or now excluded)
        prefix = os.path.join(root, "")
        cur = con.execute("DELETE FROM files WHERE gen < ? AND substr(path, 1, ?) = ?", (gen, len(prefix), prefix))
        st.removed += cur.rowcount
    db.set_meta(con, "gen", gen)
    con.commit()


def _privacy_sweep(con) -> int:
    """Drop text already stored for files that privacy.py now counts as private (after an update of its rules)."""
    if db.get_meta(con, "privacy_version") == PRIVACY_VERSION:
        return 0
    n = 0
    for fid, path in con.execute("SELECT id, path FROM files WHERE is_dir = 0 AND content_status IS NOT NULL"
                                 " AND content_status <> 'skipped:private'").fetchall():
        if privacy.secret_path(path):
            con.execute("DELETE FROM text_fts WHERE rowid = ?", (fid,))
            con.execute("UPDATE files SET content_status = 'skipped:private' WHERE id = ?", (fid,))
            n += 1
    db.set_meta(con, "privacy_version", PRIVACY_VERSION)
    con.commit()
    return n


def _content(con, cfg, stop, st, rep, ids: list[int] | None = None) -> None:
    exts = sorted({e.lower() for e in cfg["content_exts"]})
    only = ""
    args = list(exts)
    if ids is not None:
        if not ids:
            return
        only = f" AND id IN ({','.join('?' * len(ids))})"
        args += ids
    rows = con.execute(
        f"SELECT id, path, ext, size, mtime, attrs FROM files WHERE is_dir = 0 AND ext IN ({','.join('?' * len(exts))})"
        f" AND (content_mtime IS NULL OR content_mtime <> mtime){only} ORDER BY mtime DESC", args).fetchall()
    big_office = float(cfg["office_pdf_max_mb"]) * 1024 * 1024
    big_text = float(cfg["text_max_mb"]) * 1024 * 1024 * 4   # text files are read up to text_max_mb anyway
    todo, mtimes = [], {}
    for fid, path, ext, size, mtime, attrs in rows:
        if privacy.secret_path(path):
            _mark(con, fid, mtime, "skipped:private")   # keys, passwords, recovery codes: never read
            continue
        if cfg.get("skip_online_only", True) and scanner.is_online_only(attrs):
            st.online_only += 1     # not marked: read once it is downloaded
            continue
        limit = big_text if ext in config.TEXT_EXTS and ext != ".ipynb" else big_office
        if size > limit:
            _mark(con, fid, mtime, "skipped:too large")
            continue
        if size == 0:
            _mark(con, fid, mtime, "empty")
            continue
        todo.append((fid, path, ext))
        mtimes[fid] = mtime
    con.commit()
    st.content_total = len(todo)
    rep(True)
    limits = {k: cfg[k] for k in ("content_max_chars", "pdf_max_pages", "text_max_mb", "office_pdf_max_mb")}
    t_commit = time.monotonic()
    for (fid, path, _ext), status, text in extract.run_pool(todo, int(cfg["workers"]), float(cfg["file_timeout_s"]),
                                                            stop, limits):
        try:
            con.execute("DELETE FROM text_fts WHERE rowid = ?", (fid,))
            if text:
                con.execute("INSERT INTO text_fts(rowid, body) VALUES (?, ?)", (fid, text))
        except (sqlite3.Error, UnicodeError) as e:   # one bad file never stops the run
            status = f"error:could not store text: {e}"[:200]
        _mark(con, fid, mtimes[fid], status)
        st.content_done += 1
        if status == "ok":
            st.content_ok += 1
        elif status.startswith("error"):
            st.content_failed += 1
        st.current = path
        if time.monotonic() - t_commit > 2:
            con.commit()
            t_commit = time.monotonic()
        rep()
    con.commit()


def _mark(con, fid: int, mtime: float, status: str) -> None:
    # only if the file did not change meanwhile (else it is read again next time)
    con.execute("UPDATE files SET content_mtime = ?, content_status = ? WHERE id = ? AND mtime = ?",
                (mtime, status, fid, mtime))


def stats(con) -> dict:
    files, dirs = con.execute("SELECT COALESCE(SUM(is_dir = 0), 0), COALESCE(SUM(is_dir), 0) FROM files").fetchone()
    by_status = dict(con.execute(
        "SELECT CASE WHEN instr(content_status, ':') > 0 THEN substr(content_status, 1, instr(content_status, ':') - 1)"
        " ELSE content_status END AS s, COUNT(*) FROM files WHERE content_status IS NOT NULL GROUP BY s").fetchall())
    last = db.get_meta(con, "last_update")
    return {"files": files, "folders": dirs, "text_indexed": by_status.get("ok", 0), "content": by_status,
            "last_update": float(last) if last else None, "db": str(config.db_path()),
            "db_mb": round(os.path.getsize(config.db_path()) / 1e6, 1) if config.db_path().exists() else 0}


# ================================================================ live changes (from the watcher)
def excluded(path: str, cfg: dict) -> bool:
    """True if path is outside the roots, below an excluded folder name or inside an excluded folder."""
    norm = os.path.normcase(os.path.normpath(path))
    roots = [os.path.normcase(os.path.normpath(r)) for r in cfg["roots"]]
    if not any(norm == r or norm.startswith(os.path.join(r, "")) for r in roots):
        return True
    for ex in cfg["exclude_paths"]:
        e = os.path.normcase(os.path.normpath(ex))
        if norm == e or norm.startswith(os.path.join(e, "")):
            return True
    names = {n.lower() for n in cfg["exclude_names"]}
    root = next(r for r in roots if norm == r or norm.startswith(os.path.join(r, "")))
    rel = norm[len(root):].strip("\\/")
    return any(part in names for part in re.split(r"[\\/]+", rel)[:-1]) or (
        bool(rel) and os.path.basename(norm) in names and os.path.isdir(path))


def apply_changes(paths, cfg: dict | None = None, stop: threading.Event | None = None, content: bool = True) -> Status:
    """Bring the index up to date for these changed paths (new, changed, renamed or deleted files and folders)
    without a full scan. A path that no longer exists is removed with everything below it; a new folder is walked.
    Raises Busy if a full update holds the index."""
    cfg = cfg or config.load()
    stop = stop or threading.Event()
    st = Status(phase="changes")
    with index_lock():
        con = db.connect()
        try:
            gen = int(db.get_meta(con, "gen", 0))
            touched: list[int] = []
            for path in sorted(set(paths)):
                if stop.is_set():
                    break
                if excluded(path, cfg):
                    continue
                try:
                    s = os.lstat(path)
                except OSError:
                    s = None
                if s is None:     # gone (deleted, or the old name of a rename)
                    prefix = os.path.join(path, "")
                    cur = con.execute("DELETE FROM files WHERE path = ? OR substr(path, 1, ?) = ?",
                                      (path, len(prefix), prefix))
                    st.removed += cur.rowcount
                    continue
                attrs = getattr(s, "st_file_attributes", 0)
                if stat.S_ISLNK(s.st_mode) or attrs & 0x400 or attrs & 0x6 == 0x6:   # link/junction, hidden+system
                    continue
                name = os.path.basename(path)
                if stat.S_ISDIR(s.st_mode):
                    known = con.execute("SELECT 1 FROM files WHERE path = ?", (path,)).fetchone()
                    con.execute(UPSERT, (path, name, "", 1, 0, s.st_mtime, attrs, gen))
                    st.scanned += 1
                    if not known:     # a new or moved-in folder: everything inside is new too
                        batch = []
                        for row in scanner.walk(path, cfg["exclude_names"], cfg["exclude_paths"], stop, st.errors):
                            batch.append((*row, gen))
                        con.executemany(UPSERT, batch)
                        st.scanned += len(batch)
                        touched += [r[0] for r in con.execute(
                            "SELECT id FROM files WHERE is_dir = 0 AND substr(path, 1, ?) = ?",
                            (len(os.path.join(path, "")), os.path.join(path, "")))]
                else:
                    con.execute(UPSERT, (path, name, scanner.ext_of(name), 0, s.st_size, s.st_mtime, attrs, gen))
                    st.scanned += 1
                    row = con.execute("SELECT id FROM files WHERE path = ?", (path,)).fetchone()
                    if row:
                        touched.append(row[0])
            con.commit()
            if content and touched and not stop.is_set():
                st.phase = "reading"
                _content(con, cfg, stop, st, lambda *_a, **_k: None, ids=touched)
            con.commit()
        finally:
            con.close()
    st.phase = "stopped" if stop.is_set() else "done"
    return st
