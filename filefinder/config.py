"""FileFinder settings: built-in defaults, overridden by config.json in the data folder.

The data folder (index database, config.json, lock file) is %LOCALAPPDATA%\\FileFinder, or FILEFINDER_DATA if set.
It is kept out of the code folder on purpose: the index holds the names and text of private files.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

APP = "FileFinder"


def data_dir() -> Path:
    env = os.environ.get("FILEFINDER_DATA")
    if env:
        p = Path(env)
    else:
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / ".local" / "share")
        p = Path(base) / APP
    p.mkdir(parents=True, exist_ok=True)
    return p


def db_path() -> Path:
    return data_dir() / "index.db"


def config_path() -> Path:
    return data_dir() / "config.json"


OFFICE_EXTS = [".docx", ".docm", ".dotx", ".pptx", ".pptm", ".ppsx", ".potx", ".xlsx", ".xlsm",
               ".odt", ".odp", ".ods"]
PDF_EXTS = [".pdf"]
TEXT_EXTS = [".txt", ".md", ".markdown", ".rst", ".csv", ".tsv", ".tex", ".bib", ".rtf", ".html", ".htm", ".xml",
             ".json", ".ipynb", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".py", ".m", ".r", ".jl", ".c", ".h",
             ".cpp", ".hpp", ".cs", ".java", ".js", ".ts", ".sh", ".bat", ".ps1", ".sql"]

DEFAULTS: dict = {
    # Folders to index. Missing ones (an unplugged drive) are skipped and keep their old entries.
    "roots": ["E:\\", str(Path.home())],
    # Folder names never entered (any depth, case-insensitive).
    "exclude_names": [".git", ".svn", ".hg", "node_modules", "__pycache__", ".venv", "venv", ".tox", ".mypy_cache",
                      ".ruff_cache", ".pytest_cache", ".ipynb_checkpoints", ".cache", "miniconda3", "anaconda3",
                      ".conda", "site-packages", "$RECYCLE.BIN", "System Volume Information"],
    # Whole folders never entered.
    "exclude_paths": [str(Path.home() / "AppData")],
    # File types whose text is indexed.
    "content_exts": OFFICE_EXTS + PDF_EXTS + TEXT_EXTS,
    "office_pdf_max_mb": 150,      # bigger Office/PDF files: name only
    "text_max_mb": 5,              # bigger plain-text files (logs, data dumps): name only
    "content_max_chars": 200000,   # text kept per file
    "pdf_max_pages": 150,
    "workers": min(6, max(1, (os.cpu_count() or 2) - 2)),   # processes reading files in parallel
    "file_timeout_s": 90,          # a file that takes longer is given up (name stays searchable)
    # The index is a cache the person builds with Build-FileIndex.bat (python -m filefinder index) and refreshes
    # when they want; nothing re-indexes on its own.
    "auto_update_minutes": 60,     # only used by the optional watch service below (full refresh when older than this)
    # Optional live updates: with "watch": true the search window starts a background service
    # (python -m filefinder watch) that applies file changes to the index within seconds.
    "watch": False,
    # Online-only OneDrive/Dropbox files are not read (reading would download them).
    "skip_online_only": True,
}


def load() -> dict:
    """Defaults, with the keys of config.json on top. Writes config.json with the defaults if there is none."""
    cfg = json.loads(json.dumps(DEFAULTS))
    p = config_path()
    if p.exists():
        user = json.loads(p.read_text(encoding="utf-8"))
        cfg.update({k: v for k, v in user.items() if k in DEFAULTS})
    else:
        p.write_text(json.dumps(DEFAULTS, indent=2), encoding="utf-8")
    return cfg
