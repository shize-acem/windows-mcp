r"""Where things live. Code and configuration are in the project folder (git); everything the MCP writes
while running (mode, approvals, audit log, recordings) is in the data folder, outside the repo, so personal
data can never be committed.

Data folder: %LOCALAPPDATA%\PersonalPCMCP (override with PERSONAL_MCP_DATA, e.g. for tests). On first use it is
restricted to the current user (icacls), so other accounts on this computer can't read it.

Configuration: config/<name> holds the general settings and safety rules (in git). Everything specific to one site
(PPMS address and core ids, cluster profile and folders, Zotero folders, ...) is in the person's own file
secrets/site.yaml in the data folder, never in git: its section `ppms:`, `cluster:` or `zotero:` is merged over
config/ppms.yaml, cluster.yaml or zotero.yaml (merge_config). The template is config/site.example.yaml.
The safety files (registry, safety rules, tool levels) are never taken from site.yaml.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

PROJECT = Path(__file__).resolve().parent.parent
CONFIG = PROJECT / "config"
SITE_SECTIONS = {"ppms.yaml": "ppms", "cluster.yaml": "cluster", "zotero.yaml": "zotero"}


def site_file() -> Path:
    """The person's site settings (secrets/site.yaml in the data folder; nothing here creates it)."""
    return data_base() / "secrets" / "site.yaml"


def config_files(name: str) -> list[Path]:
    """The files that make up config <name>: config/<name>, and site.yaml for the site sections."""
    return [CONFIG / name] + ([site_file()] if name in SITE_SECTIONS else [])


def config_mtime(name: str) -> float:
    return max((p.stat().st_mtime for p in config_files(name) if p.exists()), default=0.0)


def merge_config(base: dict, over: dict) -> dict:
    """site.yaml over the repo file: mappings merge key by key, any other value (a list included) replaces
    the repo's one, and a key ending in '+' appends its list to the shared list of that name (never: + [...])."""
    out = dict(base)
    for k, v in (over or {}).items():
        if isinstance(k, str) and k.endswith("+"):
            out[k[:-1]] = list(out.get(k[:-1]) or []) + list(v or [])
        elif isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = merge_config(out[k], v)
        else:
            out[k] = v
    return out


def load_config(name: str) -> dict:
    """config/<name> as a dict, with its section of the person's site.yaml merged over it (merge_config)."""
    import yaml
    try:
        data = yaml.safe_load((CONFIG / name).read_text(encoding="utf-8")) or {}
    except FileNotFoundError:
        data = {}
    section = SITE_SECTIONS.get(name)
    if section and site_file().exists():
        site = yaml.safe_load(site_file().read_text(encoding="utf-8-sig")) or {}
        if not isinstance(site, dict):
            raise ValueError(f"{site_file()} must be a YAML mapping (sections ppms:, cluster:, zotero:).")
        data = merge_config(data, site.get(section) or {})
    return data


def data_base() -> Path:
    """Where the data folder is (not created here)."""
    if os.environ.get("PERSONAL_MCP_DATA"):
        return Path(os.environ["PERSONAL_MCP_DATA"])
    return Path(os.path.join(os.environ.get("LOCALAPPDATA", str(Path.home())), "PersonalPCMCP"))


def data_dir() -> Path:
    p = data_base()
    if not p.exists():
        p.mkdir(parents=True)
        _restrict(p)
    return p


def sub(name: str) -> Path:
    p = data_dir() / name
    p.mkdir(parents=True, exist_ok=True)
    return p


def key_file() -> Path:
    """The person's shared key file (PPMS_API_KEY=..., ZOTERO_API_KEY=... lines); the old name if only it exists."""
    p, old = sub("secrets") / "personal_mcp_key.txt", sub("secrets") / "ppms_api_key.txt"
    return old if not p.exists() and old.exists() else p


def http_token_file() -> Path:
    """The token every client of the shared HTTP server sends (one line). Only the person writes it; nothing here
    creates the file or its folder (the bridge reads it from outside the server)."""
    return data_base() / "secrets" / "mcp_http_token.txt"


def secret_value(path: Path, name: str, bare_ok: bool = True) -> str:
    """One key from a secrets file: the line NAME=value (name case-insensitive, quotes stripped), or, if bare_ok,
    the first line without '=' (a file holding just the key). '' if there is none. Blank and # lines are skipped."""
    if not path.exists():
        return ""
    bare = ""
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" in line:
            k, v = line.split("=", 1)
            if k.strip().upper() == name.upper():
                return v.strip().strip("'\"")
        elif bare_ok and not bare:
            bare = line.strip("'\"")
    return bare


def _restrict(p: Path) -> None:
    """Owner-only access: drop inherited permissions, grant full control to this user and SYSTEM only (Windows);
    mode 700 elsewhere."""
    if os.name != "nt":
        try:
            os.chmod(p, 0o700)
        except OSError:
            pass
        return
    user = os.environ.get("USERNAME")
    if not user:
        return
    try:
        subprocess.run(["icacls", str(p), "/inheritance:r", "/grant:r", f"{user}:(OI)(CI)F",
                        "/grant:r", "SYSTEM:(OI)(CI)F"], capture_output=True, timeout=20,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception:  # noqa: BLE001
        pass
