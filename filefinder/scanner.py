"""Walk folders and yield one row per file or folder (no file is opened here: names, sizes and dates only)."""
from __future__ import annotations

import os
import stat
import threading

# Windows attributes of OneDrive / Dropbox files that are online-only: opening them downloads them.
ONLINE_ONLY = 0x00400000 | 0x00040000 | 0x00001000   # RECALL_ON_DATA_ACCESS | RECALL_ON_OPEN | OFFLINE
_HIDDEN_SYSTEM = stat.FILE_ATTRIBUTE_HIDDEN | stat.FILE_ATTRIBUTE_SYSTEM


def ext_of(name: str) -> str:
    i = name.rfind(".")
    return name[i:].lower() if i > 0 else ""


def is_online_only(attrs: int) -> bool:
    return bool(attrs & ONLINE_ONLY)


def walk(root: str, exclude_names=(), exclude_paths=(), stop: threading.Event | None = None,
         errors: list | None = None):
    """Yield (path, name, ext, is_dir, size, mtime, attrs) for everything below root. Symlinks and junctions are
    not followed; hidden system items ($RECYCLE.BIN, pagefile.sys) and excluded folders are skipped."""
    ex_names = {n.lower() for n in exclude_names}
    ex_paths = {os.path.normcase(os.path.normpath(p)) for p in exclude_paths}
    stack = [root]
    while stack:
        if stop is not None and stop.is_set():
            return
        d = stack.pop()
        try:
            it = os.scandir(d)
        except OSError as e:
            if errors is not None and len(errors) < 1000:
                errors.append(f"{d}: {e.strerror or e}")
            continue
        with it:
            for e in it:
                try:
                    if e.is_symlink() or (hasattr(e, "is_junction") and e.is_junction()):
                        continue
                    is_dir = e.is_dir(follow_symlinks=False)
                    st = e.stat(follow_symlinks=False)
                except OSError:
                    continue
                attrs = getattr(st, "st_file_attributes", 0)
                if attrs & _HIDDEN_SYSTEM == _HIDDEN_SYSTEM:
                    continue
                name = e.name
                if is_dir:
                    if name.lower() in ex_names or os.path.normcase(e.path) in ex_paths:
                        continue
                    stack.append(e.path)
                    yield e.path, name, "", 1, 0, st.st_mtime, attrs
                else:
                    yield e.path, name, ext_of(name), 0, st.st_size, st.st_mtime, attrs
