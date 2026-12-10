"""PPMS (Stratocore) read-only client for usage statistics (config/ppms.yaml).

Safety: only the "Get..." actions listed in ppms.yaml can be called; the API key is read from the owner-only data
folder (secrets/personal_mcp_key.txt), is never returned, logged or put in an error message; personal contact fields
are dropped from every reply. Session details of past sessions are cached in the data folder (ppms_cache/).
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path


from .paths import CONFIG, key_file, load_config, secret_value, sub

CONFIG_PATH = CONFIG / "ppms.yaml"
FINAL_AFTER_DAYS = 3  # session details older than this are treated as final and cached


class PPMSRefused(Exception):
    pass


def config(core: str = "") -> dict:
    """ppms.yaml (with site.yaml) for one core: "" = the default core; another name = its entry under cores: over the defaults."""
    cfg = load_config("ppms.yaml")
    cores = cfg.pop("cores", None) or {}
    name = (core or "").strip().lower()
    if name:
        if name not in cores:
            raise PPMSRefused(f"Unknown PPMS core {core!r}; known: {', '.join(['(default)', *cores])}.")
        cfg.update(cores[name])
        cfg["core"] = name
    return cfg


def key_path() -> Path:
    return key_file()


def _key_name(cfg: dict | None) -> str:
    return (cfg or {}).get("key_name") or "PPMS_API_KEY"


def _key(cfg: dict | None = None) -> str:
    """The core's KEY_NAME=... line (PPMS_API_KEY for the default core, which may also be the key alone on a line;
    other keys, e.g. ZOTERO_API_KEY=..., may share the file)."""
    name = _key_name(cfg)
    k = secret_value(key_path(), name, bare_ok=name == "PPMS_API_KEY")
    if not k:
        raise PPMSRefused(f"No {(cfg or {}).get('core_label', 'default')} PPMS key yet. The person adds the line "
                          f"{name}=<key> to {key_path()}.")
    return k


def has_key(cfg: dict | None = None) -> bool:
    name = _key_name(cfg)
    return bool(secret_value(key_path(), name, bare_ok=name == "PPMS_API_KEY"))


def _scrub(obj, drop: set[str]):
    if isinstance(obj, dict):
        return {k: _scrub(v, drop) for k, v in obj.items() if k not in drop}
    if isinstance(obj, list):
        return [_scrub(v, drop) for v in obj]
    return obj


class Client:
    """One client per tool call: counts calls against max_calls_per_tool."""

    def __init__(self, cfg: dict | None = None):
        self.cfg = cfg or config()
        self.calls = 0
        self.allowed = set(self.cfg.get("allowed_actions") or [])
        self.drop = set(self.cfg.get("drop_fields") or [])
        core = self.cfg.get("core")
        self.cache = f"ppms_cache/{core}" if core else "ppms_cache"   # cores never share cached sessions

    def get(self, action: str, **params):
        if action not in self.allowed or not action.startswith("Get"):
            raise PPMSRefused(f"PPMS action {action!r} is not on the read-only allow list in config/ppms.yaml.")
        if self.calls >= int(self.cfg.get("max_calls_per_tool", 3000)):
            raise PPMSRefused("Call limit for one request reached (max_calls_per_tool); ask for a shorter period.")
        core_id = self.cfg.get("core_id")
        if core_id is None and action != "GetCoresList":
            raise PPMSRefused(f"No core_id set for {self.cfg.get('core_label')} in config/ppms.yaml yet; "
                              "ppms_status for this core lists the cores its key sees.")
        key = _key(self.cfg)
        q = {"action": action, "apikey": key, **{k: v for k, v in params.items() if v is not None}}
        if core_id is not None:
            q["coreid"] = core_id
        url = self.cfg["base_url"] + "?" + urllib.parse.urlencode(q)
        self.calls += 1
        time.sleep(float(self.cfg.get("pause_s", 0.05)))
        try:
            with urllib.request.urlopen(url, timeout=float(self.cfg.get("timeout_s", 30))) as r:
                body = r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as ex:
            try:
                why = ex.read().decode("utf-8", "replace").replace(key, "<key>").strip()[:200]
            except Exception:
                why = ""
            raise RuntimeError(f"PPMS {action} returned HTTP {ex.code} {ex.reason}" + (f": {why}" if why else "")) from None
        except urllib.error.URLError as ex:
            raise RuntimeError(f"PPMS {action} could not be reached: {ex.reason}") from None
        body = body.replace(key, "<key>")
        if not body.strip():
            return []
        try:
            data = json.loads(body)
        except json.JSONDecodeError:
            raise RuntimeError(f"PPMS {action} did not return JSON: {body[:200]!r}") from None
        return _scrub(data, self.drop)

    # ---- helpers
    def systems(self) -> list[dict]:
        raw = self.get("GetSystemsList")
        out = []
        for s in raw if isinstance(raw, list) else []:
            sid = s.get("id") or s.get("SystemID") or s.get("systemid")
            out.append({"id": sid, "name": s.get("name") or s.get("SystemName"),
                        "type": s.get("type") or s.get("SystemType") or s.get("Type"),
                        "active": s.get("active", s.get("IsActive"))})
        return out

    def session_details(self, sid, refresh: bool = False) -> dict:
        """GetSessionDetails (one-item list in practice), cached once the session is final. refresh: ignore the
        cache and fetch again (billing: price, invoiceId and reported time change after the session ends)."""
        cdir = sub(f"{self.cache}/sessions")
        f = cdir / f"{int(sid)}.json"
        if f.exists() and not refresh:
            return json.loads(f.read_text(encoding="utf-8"))
        d = self.get("GetSessionDetails", sessionid=int(sid))
        if isinstance(d, list):
            d = d[0] if d else {}
        if _final(d.get("date")):
            f.write_text(json.dumps(d), encoding="utf-8")
        return d

    def order_details(self, ref) -> dict:
        """GetOrderDetails for one service order (fees, consumables, services). Cached only once the order can no
        longer change: invoiced, or cancelled."""
        safe = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in str(ref))[:80]
        f = sub(f"{self.cache}/orders") / f"{safe}.json"
        if f.exists():
            return json.loads(f.read_text(encoding="utf-8"))
        d = self.get("GetOrderDetails", orderref=ref)
        if isinstance(d, list):
            d = d[0] if d else {}
        if d.get("invoiceid") or d.get("cancelled"):
            f.write_text(json.dumps(d), encoding="utf-8")
        return d

    def day_sessions(self, system_id, day: date) -> list[dict]:
        """GetSessionsList for one instrument and day (cancelled ones included), cached once the day is final."""
        cdir = sub(f"{self.cache}/days")
        f = cdir / f"{int(system_id)}_{day.isoformat()}.json"
        if f.exists():
            return json.loads(f.read_text(encoding="utf-8"))
        r = self.get("GetSessionsList", date=day.isoformat(), systemid=int(system_id))
        r = r if isinstance(r, list) else []
        if _final(day.isoformat()):
            f.write_text(json.dumps(r), encoding="utf-8")
        return r


    def week_unbooked(self, system_id, monday: date) -> list[dict]:
        """GetUnauthorizedAccessList for one instrument and the week starting monday: usage WITHOUT a booking
        (hoursBooked 0). GetSessionsList leaves these out, but PPMS bills them. Items: id, RTStart, RTEnd,
        timeUsed, userName. Cached once the whole week is final."""
        cdir = sub(f"{self.cache}/unbooked")
        f = cdir / f"{int(system_id)}_{monday.isoformat()}.json"
        if f.exists():
            return json.loads(f.read_text(encoding="utf-8"))
        r = self.get("GetUnauthorizedAccessList", filter="week", date=monday.isoformat(), systemid=int(system_id))
        r = r if isinstance(r, list) else []
        if _final((monday + timedelta(days=6)).isoformat()):
            f.write_text(json.dumps(r), encoding="utf-8")
        return r


def _final(day) -> bool:
    try:
        return date.fromisoformat(str(day or "")[:10]) < date.today() - timedelta(days=FINAL_AFTER_DAYS)
    except ValueError:
        return False


def parse_dt(s) -> datetime | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return None
