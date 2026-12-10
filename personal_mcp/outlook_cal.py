"""The person's Outlook (classic) calendar, read-only, through Outlook's COM interface in the server process.

Only start, end, free/busy status and subject of appointments in a date range are read; nothing is created,
changed or sent. Outlook classic must be running (or startable) under the person's account; the MCP server runs
there, an outside process may be refused (MK_E_UNAVAILABLE).
"""
from __future__ import annotations

import sys
import threading
import time
from datetime import date, datetime, timedelta

BUSY_STATUS = {0: "free", 1: "tentative", 2: "busy", 3: "out of office", 4: "working elsewhere"}
BLOCKING = {1, 2, 3}   # tentative, busy and out of office block a training slot


class OutlookUnavailable(Exception):
    pass


def _calendar(tries: int = 8, wait_s: float = 1.5):
    """Outlook refuses COM calls while it is busy (syncing, a dialog open: "Call was rejected by callee"), which
    also shows up as a missing attribute such as GetNamespace; retry for a few seconds before giving up."""
    import win32com.client
    err = None
    for _ in range(tries):
        try:
            app = win32com.client.Dispatch("Outlook.Application")
            return app.GetNamespace("MAPI").GetDefaultFolder(9)      # 9 = olFolderCalendar
        except Exception as ex:  # COM errors come in several types
            err = ex
            time.sleep(wait_s)
    raise OutlookUnavailable(f"Outlook (classic) calendar could not be opened: {err}. Is Outlook classic running, "
                             "with no dialog box open?")


def _dt(v) -> datetime:
    # pywintypes datetime -> naive local datetime
    return datetime(v.year, v.month, v.day, v.hour, v.minute)


def appointments(start: date, end: date) -> list[dict]:
    """Appointments overlapping [start 00:00, end + 1 day 00:00), recurring ones expanded, sorted by start."""
    items = _calendar().Items
    items.IncludeRecurrences = True
    items.Sort("[Start]")
    s = datetime.combine(start, datetime.min.time())
    e = datetime.combine(end + timedelta(days=1), datetime.min.time())
    found = items.Restrict(f"[Start] < '{e:%m/%d/%Y %H:%M}' AND [End] > '{s:%m/%d/%Y %H:%M}'")
    out = []
    for a in found:
        a_s, a_e = _dt(a.Start), _dt(a.End)
        if a_s >= e:          # Restrict with recurrences can run past the range
            break
        status = int(a.BusyStatus)
        out.append({"start": a_s, "end": a_e, "status": BUSY_STATUS.get(status, str(status)),
                    "blocks": status in BLOCKING, "all_day": bool(a.AllDayEvent), "subject": str(a.Subject or "")[:80]})
    return out


# EventKit availability -> the Outlook names above (-1 = the calendar does not say: counts as busy)
MAC_AVAILABILITY = {-1: 2, 0: 2, 1: 0, 2: 1, 3: 3}
_EK_AUTHORIZED = 3      # EKAuthorizationStatusAuthorized / FullAccess
_EK_BIRTHDAYS = 4       # EKCalendarTypeBirthday


def busy(start: date, end: date) -> list[tuple[datetime, datetime]]:
    return [(a["start"], a["end"]) for a in appointments(start, end) if a["blocks"]]
