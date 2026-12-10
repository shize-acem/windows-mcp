"""Human approval of L3 (Supervisor) actions.

The server writes a request to approvals/pending/<token>.json in the data folder; the Tester shows it and the
person clicks Approve or Reject, which writes approvals/decided/<token>.json. The server runs the action only
for an approval of exactly that request (same token, same action fingerprint), within its time limit, once.
The agent cannot approve: the approval comes from the Tester window, which the MCP is not allowed to touch.
"""
from __future__ import annotations

import hashlib
import json
import secrets
import time

from .paths import sub
from .policy import audit

TTL_S = 300  # a request must be decided and run within 5 minutes


def _dirs():
    return sub("approvals/pending"), sub("approvals/decided")


def fingerprint(tool: str, kwargs: dict) -> str:
    return hashlib.sha256(json.dumps([tool, kwargs], sort_keys=True, default=str).encode()).hexdigest()


def request(tool: str, kwargs: dict, desc: str, level: str, control: dict | None = None, client: str = "") -> str:
    """client: who asked (e.g. "Claude Code 2.1"), shown in the Tester; desc already starts with it."""
    pend, _ = _dirs()
    tok = secrets.token_hex(4)
    now = time.time()
    rec = {"token": tok, "tool": tool, "kwargs": kwargs, "fingerprint": fingerprint(tool, kwargs), "desc": desc,
           "level": level, "control": control or {}, "client": client, "created": now, "expires": now + TTL_S}
    (pend / f"{tok}.json").write_text(json.dumps(rec, ensure_ascii=False, default=str), encoding="utf-8")
    audit("approval_requested", {"tool": tool}, "pending", token=tok, level=level)
    return tok


def pending() -> list[dict]:
    pend, _ = _dirs()
    out, now = [], time.time()
    for f in sorted(pend.glob("*.json"), key=lambda p: p.stat().st_mtime):
        try:
            r = json.loads(f.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        if r.get("expires", 0) < now:
            f.unlink(missing_ok=True)
            continue
        out.append(r)
    return out


def get_request(tok: str) -> dict | None:
    pend, _ = _dirs()
    try:
        return json.loads((pend / f"{_safe(tok)}.json").read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None


def decide(tok: str, approve: bool, by: str, note: str = "") -> dict:
    """Tester only: record the person's decision."""
    pend, dec = _dirs()
    r = get_request(tok)
    if r is None:
        raise ValueError("No such pending request (it may have expired).")
    d = {"token": tok, "fingerprint": r["fingerprint"], "approved": bool(approve), "by": by, "note": note,
         "at": time.time(), "expires": r["expires"]}
    (dec / f"{tok}.json").write_text(json.dumps(d), encoding="utf-8")
    (pend / f"{tok}.json").unlink(missing_ok=True)
    audit("approval_decided", {"tool": r["tool"]}, "approved" if approve else "rejected", token=tok, by=by)
    return d


def cancel(tok: str = "") -> int:
    pend, _ = _dirs()
    files = [pend / f"{_safe(tok)}.json"] if tok else list(pend.glob("*.json"))
    n = 0
    for f in files:
        if f.exists():
            f.unlink()
            n += 1
    return n


def wait(tok: str, timeout_s: float) -> dict | None:
    """The decision for a token, waiting up to timeout_s; None if still undecided."""
    _, dec = _dirs()
    f = dec / f"{_safe(tok)}.json"
    t_end = time.time() + max(0.0, timeout_s)
    while True:
        if f.exists():
            try:
                return json.loads(f.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001  (being written)
                pass
        if time.time() >= t_end:
            return None
        time.sleep(0.3)


def consume(tok: str) -> None:
    """An approval is used once."""
    _, dec = _dirs()
    (dec / f"{_safe(tok)}.json").unlink(missing_ok=True)


def _safe(tok: str) -> str:
    if not tok or not all(c in "0123456789abcdef" for c in tok):
        raise ValueError("Bad token.")
    return tok
