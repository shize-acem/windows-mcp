"""Usage statistics from PPMS sessions: booked vs used time, no-shows, cancellations and how early they came.

Definitions (one PPMS session = one booking, or one use without a booking):
  booked_h     hoursBooked of sessions that were not cancelled
  used_h       timeUsed (minutes, from the instrument tracker or reported) / 60
  unbooked     the instrument was used without a booking (PPMS "unauthorized access", hoursBooked 0). PPMS bills
               these, but GetSessionsList leaves them out; they come from GetUnauthorizedAccessList per week.
               They count in used_h, not in booked_h or used_pct.
  no-show      not cancelled, already ended, no time used and never unlocked (no RTStart)
  cancel lead  session start - cancelledDate (hours); negative = cancelled after the start
  booking lead session start - bookedDate (days)
"""
from __future__ import annotations

import csv
import statistics as st
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path

from .ppms import Client, config, parse_dt

CANCEL_BUCKETS = [("after_start", None, 0), ("lt_24h", 0, 24), ("1_3d", 24, 72), ("3_7d", 72, 168), ("gt_7d", 168, None)]
KEYS = {"instrument": "system", "month": "month", "user": "user", "group": "group", "week": "week", "weekday": "weekday"}


def _day_range(start: date, end: date):
    d = start
    while d <= end:
        yield d
        d += timedelta(days=1)


def collect(start: date, end: date, instrument: str = "", details: str = "all", client: Client | None = None,
            unbooked: bool = True, fresh: bool = False) -> list[dict]:
    """Sessions of all (or matching) instruments between start and end (inclusive), normalised.
    details: "all" (group, booking and cancellation times for every session), "cancelled" (only for cancelled
    sessions), or "none". unbooked: also include use without a booking (row["unbooked"] = True).
    fresh: fetch session details again instead of using the cache, and take time used / cancelled from them (for
    billing: price, invoice id and reported time change after a session is cached)."""
    c = client or Client()
    got: dict = {}

    def det(sid):
        if sid not in got:
            got[sid] = c.session_details(sid, refresh=True) if fresh else c.session_details(sid)
        return got[sid]
    systems = [s for s in c.systems() if not instrument or instrument.lower() in str(s["name"]).lower()
               or instrument == str(s["id"])]
    if not systems:
        raise ValueError(f"No {getattr(c, 'cfg', {}).get('core_label', 'PPMS')} instrument matches {instrument!r}.")
    now = datetime.now()
    rows = []
    for s in systems:
        for day in _day_range(start, end):
            for x in c.day_sessions(s["id"], day):
                rows.append(_normalise(x, s, now))
        if unbooked:
            seen = {r["id"] for r in rows}
            monday = start - timedelta(days=start.weekday())
            while monday <= end:
                for u in c.week_unbooked(s["id"], monday):
                    if u.get("id") in seen:
                        continue
                    seen.add(u.get("id"))
                    d = det(u["id"])
                    r = _normalise(dict(d, timeUsed=d.get("timeUsed", u.get("timeUsed")),
                                        userName=d.get("userName") or u.get("userName")), s, now)
                    if start <= r["date"] <= end:
                        r["unbooked"] = True
                        rows.append(r)
                monday += timedelta(days=7)
    for r in rows:
        if details == "all" or (details == "cancelled" and r["cancelled"]):
            d = det(r["id"])
            if fresh and "timeUsed" in d:
                r["used_h"] = round(_num(d.get("timeUsed")) / 60, 3)
                r["cancelled"] = bool(d.get("cancelled"))
            r["group"] = d.get("userGroup") or d.get("group") or ""
            r["assisted"] = bool(d.get("assisted"))
            r["booked_at"] = parse_dt(d.get("bookedDate"))
            r["cancelled_at"] = parse_dt(d.get("cancelledDate"))
            r["cancelled_by"] = d.get("cancelledByUserName") or ""
            # billing fields (GetSessionDetails; account numbers are dropped by the client)
            r["has_price"] = "price" in d
            r["price"] = _num(d.get("price"))
            r["subsidized_price"] = _num(d.get("subsidizedPrice"))
            r["prepaid_price"] = _num(d.get("prepaidPrice"))
            r["invoice_id"] = str(d.get("invoiceId") or "").strip()
            r["paid"] = d.get("paid")
            r["project"] = d.get("projectName") or ""
            r["autonomous"] = d.get("autonomous")
            r["time_used_other_h"] = round(_num(d.get("timeUsedOther")) / 60, 3)
            r["status"] = d.get("status") or r["status"]
            r["comment"] = str(d.get("comment") or "")[:200]
            st_ = parse_dt(d.get("startTime"))
            if st_:
                r["start"] = st_
            if r["cancelled_at"]:
                r["cancel_lead_h"] = round((r["start"] - r["cancelled_at"]).total_seconds() / 3600, 1)
            if r["booked_at"]:
                r["booking_lead_d"] = round((r["start"] - r["booked_at"]).total_seconds() / 86400, 1)
    rows.sort(key=lambda r: (r["start"], r["system"]))
    return rows


def _num(v) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def _normalise(x: dict, s: dict, now: datetime) -> dict:
    day = date.fromisoformat(str(x.get("date"))[:10])
    start = datetime.combine(day, datetime.min.time()) + timedelta(minutes=15 * float(x.get("hour") or 0))
    booked_h = float(x.get("hoursBooked") or 0)
    end = start + timedelta(hours=booked_h)
    used_min = float(x.get("timeUsed") or 0)
    cancelled = bool(x.get("cancelled"))
    rt = str(x.get("RTStart") or "")
    return {
        "id": x.get("id"), "system": s["name"], "system_id": s["id"], "date": day, "start": start, "end": end,
        "month": day.strftime("%Y-%m"), "week": f"{day.isocalendar()[0]}-W{day.isocalendar()[1]:02d}",
        "weekday": day.strftime("%a"), "booked_h": booked_h, "used_h": round(used_min / 60, 3),
        "rt_start": rt, "rt_stop": str(x.get("RTStop") or ""), "cancelled": cancelled,
        "status": x.get("status") or "", "user": x.get("userName") or "", "user_id": x.get("userId"),
        "group": "", "assisted": None, "booked_at": None, "cancelled_at": None, "cancelled_by": "",
        "cancel_lead_h": None, "booking_lead_d": None, "unbooked": False,
        "has_price": False, "price": 0.0, "subsidized_price": 0.0, "prepaid_price": 0.0, "invoice_id": "",
        "paid": None, "project": "", "autonomous": None, "time_used_other_h": 0.0, "comment": "",
        "upcoming": (not cancelled) and start > now,
        "no_show": (not cancelled) and end < now and used_min == 0 and not rt,
    }


def aggregate(rows: list[dict], by: str = "instrument") -> list[dict]:
    keys = [k.strip() for k in by.split(",") if k.strip()]
    bad = [k for k in keys if k not in KEYS]
    if bad:
        raise ValueError(f"by must be one or more of {', '.join(KEYS)} (comma-separated); got {bad}.")
    groups: dict[tuple, list[dict]] = defaultdict(list)
    for r in rows:
        groups[tuple(r[KEYS[k]] or "(none)" for k in keys)].append(r)
    out = []
    for g, rs in sorted(groups.items()):
        live = [r for r in rs if not r["cancelled"]]
        past = [r for r in live if not r["upcoming"]]
        canc = [r for r in rs if r["cancelled"]]
        booked_past = sum(r["booked_h"] for r in past)
        used = sum(r["used_h"] for r in past)
        used_booked = sum(r["used_h"] for r in past if not r.get("unbooked"))
        unb = [r for r in past if r.get("unbooked")]
        row = dict(zip(keys, g))
        row.update({
            "sessions": len(live), "booked_h": round(sum(r["booked_h"] for r in live), 1),
            "past_booked_h": round(booked_past, 1), "used_h": round(used, 1),
            "used_pct": round(100 * used_booked / booked_past, 1) if booked_past else None,
            "unbooked": len(unb), "unbooked_used_h": round(sum(r["used_h"] for r in unb), 1),
            "no_shows": sum(r["no_show"] for r in past), "no_show_h": round(sum(r["booked_h"] for r in past if r["no_show"]), 1),
            "upcoming": sum(r["upcoming"] for r in live),
            "cancelled": len(canc), "cancelled_h": round(sum(r["booked_h"] for r in canc), 1),
        })
        for name, lo, hi in CANCEL_BUCKETS:
            row[f"cancel_{name}"] = sum(1 for r in canc if r["cancel_lead_h"] is not None
                                        and (lo is None or r["cancel_lead_h"] >= lo) and (hi is None or r["cancel_lead_h"] < hi))
        leads = [r["cancel_lead_h"] for r in canc if r["cancel_lead_h"] is not None]
        row["median_cancel_lead_h"] = round(st.median(leads), 1) if leads else None
        bl = [r["booking_lead_d"] for r in live if r["booking_lead_d"] is not None]
        row["median_booking_lead_d"] = round(st.median(bl), 1) if bl else None
        row["assisted"] = sum(1 for r in live if r["assisted"])
        out.append(row)
    return out


def report_dir() -> Path:
    """report_dir from ppms.yaml; a relative path is taken from the repo root (default "output")."""
    d = (config().get("report_dir") or "output").strip()
    p = Path(d) if Path(d).is_absolute() else Path(__file__).resolve().parents[1] / d
    p.mkdir(parents=True, exist_ok=True)
    return p


def write_csv(rows: list[dict], path: Path) -> None:
    if not rows:
        path.write_text("", encoding="utf-8")
        return
    cols = list(rows[0].keys())
    with path.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        for r in rows:
            w.writerow({k: (v.isoformat(sep=" ", timespec="minutes") if isinstance(v, datetime) else v) for k, v in r.items()})


def markdown(rows: list[dict], cols: list[str] | None = None, limit: int = 60) -> str:
    if not rows:
        return "(no sessions)"
    cols = cols or list(rows[0].keys())
    fmt = lambda v: "" if v is None else (f"{v:g}" if isinstance(v, float) else str(v))  # noqa: E731
    lines = ["| " + " | ".join(cols) + " |", "|" + "|".join("---" for _ in cols) + "|"]
    lines += ["| " + " | ".join(fmt(r.get(c)) for c in cols) + " |" for r in rows[:limit]]
    if len(rows) > limit:
        lines.append(f"... {len(rows) - limit} more rows in the CSV")
    return "\n".join(lines)
