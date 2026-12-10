"""Training-slot planning and late-start checks, offline (fake PPMS client, no network, no Outlook)."""
import os as _os
import tempfile as _tempfile
# Never the real data folder (secrets, approvals): run_offline.py sets a throw-away one; a plain
# "unittest discover" run gets its own here.
_os.environ.setdefault("PERSONAL_MCP_DATA", _tempfile.mkdtemp(prefix="pmcp-test-"))
import unittest
from datetime import date, datetime, timedelta

from personal_mcp import ppms_plan as pl

DAY = date(2030, 3, 5)  # a Tuesday, safely in the future


def at(h, m=0, d=DAY):
    return datetime(d.year, d.month, d.day, h, m)


class Fake:
    """systems / day_sessions / session_details like ppms.Client; 'hour' counts 15-minute slots."""
    cfg = {"core_label": "Test Core"}

    def __init__(self, sessions, details=None):
        self.sessions, self.details = sessions, details or {}

    def systems(self):
        return [{"id": 288, "name": "Spectra Ultra"}, {"id": 289, "name": "Helios FIB"}]

    def day_sessions(self, sid, day):
        return [x for x in self.sessions if x["sys"] == sid and x["date"] == day.isoformat()]

    def session_details(self, sid):
        return self.details.get(sid, {})


def sess(i, sid, h0, hours, day=DAY, **kw):
    return dict({"id": i, "sys": sid, "date": day.isoformat(), "hour": int(h0 * 4), "hoursBooked": hours,
                 "timeUsed": 0, "RTStart": "", "cancelled": False, "userName": f"user{i}"}, **kw)


class PlanTest(unittest.TestCase):
    def test_free_slots_skip_bookings_and_cancelled(self):
        c = Fake([sess(1, 288, 10, 2), sess(2, 288, 13, 1, cancelled=True), sess(3, 289, 9, 8)])
        f = pl.free_slots(c, "spectra", DAY, DAY, "09:00", "17:00", False, 1.0)
        self.assertEqual([(x["start"], x["end"]) for x in f], [(at(9), at(10)), (at(12), at(17))])
        self.assertEqual(pl.free_slots(c, "helios", DAY, DAY), [])          # fully booked

    def test_weekends_left_out(self):
        sat = date(2030, 3, 9)
        self.assertEqual(pl.free_slots(Fake([]), "spectra", sat, sat + timedelta(days=1)), [])
        self.assertEqual(len(pl.free_slots(Fake([]), "spectra", sat, sat, weekends=True)), 1)

    def test_parse_windows(self):
        w = pl.parse_windows("2030-03-05 10:00-12:00; Thu 13:00-17:00", DAY, DAY + timedelta(days=9))
        self.assertEqual(w, [(at(10), at(12)), (at(13, d=date(2030, 3, 7)), at(17, d=date(2030, 3, 7))),
                             (at(13, d=date(2030, 3, 14)), at(17, d=date(2030, 3, 14)))])
        with self.assertRaises(ValueError):
            pl.parse_windows("next week sometime", DAY, DAY)

    def test_match_slots_intersects_all_three(self):
        free = [{"instrument": "Spectra Ultra", "system_id": 288, "start": at(9), "end": at(17)}]
        busy = [(at(9), at(11, 15))]                        # the person is busy until 11:15
        trainee = pl.parse_windows("2030-03-05 10:00-15:00", DAY, DAY)
        s = pl.match_slots(free, busy, trainee, 2.0)
        self.assertEqual([(x["start"], x["end"]) for x in s], [(at(11, 30), at(13, 30))])   # rounded to :30
        self.assertEqual(pl.match_slots(free, busy, pl.parse_windows("2030-03-05 10:00-12:00", DAY, DAY), 2.0), [])

    def test_late_starts(self):
        c = Fake([sess(1, 288, 9, 3),                                  # 9-12, not unlocked -> late at 9:30
                  sess(2, 288, 9, 3, RTStart="2030-03-05 09:05"),        # started
                  sess(3, 289, 9, 4, timeUsed=10),                       # time used -> started
                  sess(4, 289, 9.25, 2),                                 # 9:15 start, 15 min grace -> waiting at 9:20
                  sess(5, 289, 6, 2),                                    # ended
                  sess(6, 288, 9, 3, cancelled=True),                    # cancelled: ignored
                  sess(7, 288, 9, 3)],                                   # list says not started, details say started
                 details={7: {"RTStart": "2030-03-05 09:01"}})
        r = pl.late_starts(c, "", 15, now=at(9, 20))
        self.assertEqual([x["session_id"] for x in r["late"]], [1])
        self.assertEqual(r["late"][0]["minutes_late"], 20)
        self.assertEqual(sorted(x["session_id"] for x in r["started"]), [2, 3, 7])
        self.assertEqual([x["session_id"] for x in r["waiting"]], [4])
        self.assertEqual([x["session_id"] for x in r["ended"]], [5])


if __name__ == "__main__":
    unittest.main()
