"""Training-slot planning and late-start checks on top of the read-only PPMS client (nothing here books or cancels).

- free_slots: open time on an instrument (no live booking) inside working hours, from GetSessionsList per day.
- parse_windows / match_slots: intersect instrument free time, the person's free time (Outlook) and the trainee's
  preferred windows, and rank the candidate slots.
- late_starts: today's bookings that should have started (start + grace) but were never unlocked: the sessions a
  no-start rule would cancel. A dry run; cancelling is done by the person on the PPMS website.
"""
from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta

from .ppms import Client
from .ppms_stats import _day_range, _normalise

WEEKDAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
Interval = tuple[datetime, datetime]


def _hm(s: str) -> time:
    try:
        return datetime.strptime(s.strip(), "%H:%M").time()
    except ValueError:
        raise ValueError(f"times are HH:MM (24 h), got {s!r}") from None


def _systems(c: Client, instrument: str) -> list[dict]:
    systems = [s for s in c.systems() if not instrument or instrument.lower() in str(s["name"]).lower()
               or instrument == str(s["id"])]
    if not systems:
        raise ValueError(f"No {c.cfg.get('core_label', 'PPMS')} instrument matches {instrument!r}.")
    return systems


def merge(iv: list[Interval]) -> list[Interval]:
    out: list[Interval] = []
    for a, b in sorted(iv):
        if out and a <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


def subtract(free: list[Interval], busy: list[Interval]) -> list[Interval]:
    """free minus busy (both lists of [start, end) intervals)."""
    out = []
    busy = merge(busy)
    for a, b in free:
        cur = a
        for x, y in busy:
            if y <= cur or x >= b:
                continue
            if x > cur:
                out.append((cur, x))
            cur = max(cur, y)
        if cur < b:
            out.append((cur, b))
    return out


def intersect(p: list[Interval], q: list[Interval]) -> list[Interval]:
    out = []
    for a, b in merge(p):
        for x, y in merge(q):
            s, e = max(a, x), min(b, y)
            if s < e:
                out.append((s, e))
    return merge(out)


def working_hours(start: date, end: date, day_start: str, day_end: str, weekends: bool) -> list[Interval]:
    t0, t1 = _hm(day_start), _hm(day_end)
    return [(datetime.combine(d, t0), datetime.combine(d, t1)) for d in _day_range(start, end)
            if weekends or d.weekday() < 5]


def booked(c: Client, system: dict, start: date, end: date) -> list[Interval]:
    """Live (not cancelled) bookings of one instrument, per GetSessionsList."""
    now = datetime.now()
    out = []
    for d in _day_range(start, end):
        for x in c.day_sessions(system["id"], d):
            r = _normalise(x, system, now)
            if not r["cancelled"] and r["booked_h"] > 0:
                out.append((r["start"], r["end"]))
    return merge(out)


def free_slots(c: Client, instrument: str, start: date, end: date, day_start="09:00", day_end="17:00",
               weekends=False, min_hours=1.0) -> list[dict]:
    """Open stretches (no live booking, not in the past) of at least min_hours inside working hours."""
    hours = working_hours(start, end, day_start, day_end, weekends)
    now = datetime.now()
    out = []
    for s in _systems(c, instrument):
        for a, b in subtract(hours, booked(c, s, start, end) + [(datetime.min, now)]):
            if (b - a).total_seconds() >= min_hours * 3600 - 1:
                out.append({"instrument": s["name"], "system_id": s["id"], "start": a, "end": b})
    return out


def parse_windows(text: str, start: date, end: date) -> list[Interval]:
    """Trainee windows, separated by ';' or new lines. Each is a date or weekday with a time range:
    "2026-11-05 10:00-15:00", "Tue 13:00-17:00" (every Tuesday in the period), "weekdays 09:00-12:00".
    Empty text = no restriction (None is returned as an empty list and the caller skips the step)."""
    out = []
    for part in re.split(r"[;\n]+", text or ""):
        part = part.strip()
        if not part:
            continue
        m = re.fullmatch(r"(\S+)\s+(\d{1,2}:\d{2})\s*-\s*(\d{1,2}:\d{2})", part)
        if not m:
            raise ValueError(f"window {part!r} is not like '2026-11-05 10:00-15:00' or 'Tue 13:00-17:00'")
        when, t0, t1 = m.group(1).lower(), _hm(m.group(2)), _hm(m.group(3))
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", when):
            days = [date.fromisoformat(when)]
        elif when[:3] in WEEKDAYS:
            days = [d for d in _day_range(start, end) if d.weekday() == WEEKDAYS.index(when[:3])]
        elif when in ("weekdays", "weekday", "any"):
            days = [d for d in _day_range(start, end) if when == "any" or d.weekday() < 5]
        else:
            raise ValueError(f"window day {m.group(1)!r} is not a date, a weekday name, 'weekdays' or 'any'")
        out += [(datetime.combine(d, t0), datetime.combine(d, t1)) for d in days]
    return merge(out)


def match_slots(instrument_free: list[dict], person_busy: list[Interval], trainee: list[Interval] | None,
                hours: float, max_slots=5, step_min=30) -> list[dict]:
    """Candidate training slots of exactly `hours`, where the instrument is free, the person is free and (if given)
    the trainee is available. Earliest first; at most one slot per instrument per day so the list stays varied."""
    need = timedelta(hours=hours)
    out, seen = [], set()
    for f in sorted(instrument_free, key=lambda f: f["start"]):
        iv = subtract([(f["start"], f["end"])], person_busy)
        if trainee is not None:
            iv = intersect(iv, trainee)
        for a, b in iv:
            # start on a step boundary (:00 / :30)
            m = (a.minute % step_min)
            a = a + timedelta(minutes=(step_min - m) % step_min) if m else a
            if b - a >= need and (f["instrument"], a.date()) not in seen:
                seen.add((f["instrument"], a.date()))
                out.append({"instrument": f["instrument"], "system_id": f["system_id"], "start": a, "end": a + need})
                break
    out.sort(key=lambda s: s["start"])
    return out[:max_slots]


def late_starts(c: Client, instrument: str, grace_min: int, now: datetime | None = None) -> dict:
    """Today's live bookings: 'late' = start + grace has passed, the session has not ended and it was never unlocked
    (no real-time start, no time used); 'started' / 'waiting' (grace not over) / 'ended' for the rest.
    Each late session's details are read again (GetSessionDetails, not cached for today) so a fresh unlock counts."""
    now = now or datetime.now()
    today = now.date()
    res = {"checked_at": now, "grace_min": grace_min, "late": [], "waiting": [], "started": [], "ended": []}
    for s in _systems(c, instrument):
        for x in c.day_sessions(s["id"], today):
            r = _normalise(x, s, now)
            if r["cancelled"] or r["booked_h"] <= 0:
                continue
            row = {"session_id": r["id"], "instrument": r["system"], "user": r["user"], "start": r["start"],
                   "end": r["end"], "booked_h": r["booked_h"]}
            started = bool(r["rt_start"]) or r["used_h"] > 0
            if r["end"] <= now:
                res["ended"].append(dict(row, started=started))
            elif r["start"] > now:
                continue                                            # later today: nothing to check yet
            elif started:
                res["started"].append(dict(row, unlocked_at=r["rt_start"]))
            elif now < r["start"] + timedelta(minutes=grace_min):
                res["waiting"].append(dict(row, deadline=r["start"] + timedelta(minutes=grace_min)))
            else:
                d = c.session_details(r["id"])
                if d.get("RTStart") or float(d.get("timeUsed") or 0) > 0:
                    res["started"].append(dict(row, unlocked_at=d.get("RTStart") or ""))
                else:
                    res["late"].append(dict(row, minutes_late=int((now - r["start"]).total_seconds() // 60)))
    return res
