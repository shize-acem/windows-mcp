"""Files that may hold secrets (keys, passwords, recovery codes, certificates, wallets).

- The indexer never reads the text inside them (status "skipped:private"), so their contents are in no index.
- The MCP's file_search also leaves them out of its results entirely, together with paths that match the MCP's
  privacy block list (registry.yaml block_titles) and folders that hold secrets. The person's own FileFinder window
  still lists them by name.
- Snippets shown to the MCP have values after "password:", "api_key=" and the like, and long key-like strings,
  replaced by [hidden].
"""
from __future__ import annotations

import os
import re

# file names (case-insensitive) whose text is never read: a word like key/secret/password in the name, secret file
# types (.env, .pem, .pfx, ...), SSH keys, password-manager databases, wallets
_WORD = r"(?:^|[^a-z0-9])"
_END = r"(?:[^a-z0-9]|$)"
SECRET_NAME = re.compile(
    _WORD + r"(?:api[-_ ]?keys?|secrets?|passwords?|passwd|credentials?|recovery[-_ ]?codes?|backup[-_ ]?codes?|"
    r"2fa|mnemonic|seed[-_ ]?phrase|private[-_ ]?keys?|wallet)" + _END
    + r"|^\.env(?:\..*)?$|\.(?:pem|key|pfx|p12|kdbx|kdb|keychain|ppk|asc|gpg|jks|keystore|ovpn)$"
    + r"|^id_(?:rsa|dsa|ecdsa|ed25519)(?:\.pub)?$|^\.(?:netrc|pgpass|git-credentials|npmrc|pypirc)$",
    re.I)
# weaker words ("Key findings.docx" is no secret) count only for plain text and data files, where keys are kept
WEAK_NAME = re.compile(_WORD + r"(?:keys?|tokens?|pwd|creds|otp)" + _END, re.I)
PLAIN_EXTS = {"", ".txt", ".md", ".json", ".yaml", ".yml", ".csv", ".tsv", ".ini", ".cfg", ".conf", ".toml",
              ".xml", ".log", ".dat", ".bak"}

# folder names anywhere in the path whose files are private (secrets, SSH, password stores, browser profiles)
SECRET_DIRS = {"secrets", ".secrets", ".ssh", ".gnupg", ".aws", ".azure", ".kube", ".docker", "personalpcmcp",
               "keepass", "1password", "bitwarden", "lastpass"}

# a value after a secret-looking word ("password: x", "API_KEY=x", "token x") or a long key-like string
_VALUE = re.compile(r"(?i)\b((?:api[-_ ]?key|secret|password|passwd|pwd|pass|token|bearer|auth|credential)s?"
                    r"\s*[:=]?\s*)([^\s,;«»]{4,})")
_LONG = re.compile(r"\b(?=[A-Za-z0-9+/_\-]*\d)(?=[A-Za-z0-9+/_\-]*[A-Za-z])[A-Za-z0-9+/_\-]{24,}={0,2}")


def secret_name(name: str) -> bool:
    name = name or ""
    if SECRET_NAME.search(name):
        return True
    stem, ext = os.path.splitext(name)
    return ext.lower() in PLAIN_EXTS and bool(WEAK_NAME.search(stem))


def secret_path(path: str) -> bool:
    """True if the file name looks secret or a folder on its path holds secrets."""
    parts = re.split(r"[\\/]+", os.path.normcase(path or ""))
    if any(p in SECRET_DIRS for p in parts[:-1]):
        return True
    return secret_name(parts[-1] if parts else "")


def redact(text: str) -> str:
    """Hide values that look like passwords or keys in a snippet."""
    text = _VALUE.sub(lambda m: m.group(1) + "[hidden]", text or "")
    return _LONG.sub("[hidden]", text)
