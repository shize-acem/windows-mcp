"""PPMS client and statistics, offline (no network: urlopen is replaced)."""
import os as _os
import tempfile as _tempfile
# Never the real data folder (secrets, approvals): run_offline.py sets a throw-away one; a plain
# "unittest discover" run gets its own here.
_os.environ.setdefault("PERSONAL_MCP_DATA", _tempfile.mkdtemp(prefix="pmcp-test-"))
import io
import json
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest import mock

from personal_mcp import paths, ppms, ppms_stats as ps

KEY = "SECRETKEY123"


class FakeResp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def fake_urlopen(payload):
    seen = []

    def _open(url, timeout=0):
        seen.append(url)
        return FakeResp(json.dumps(payload(url)).encode())
    return _open, seen


class PPMSClientTest(unittest.TestCase):
    def setUp(self):
        # The fake key goes to a temp file of this test only; ppms.key_path() (the real secrets file) is never written.
        tmp = _tempfile.TemporaryDirectory(prefix="pmcp-key-")
        self.addCleanup(tmp.cleanup)
        fake = Path(tmp.name) / "ppms_api_key.txt"
        fake.write_text("PPMS_API_KEY=" + KEY, encoding="utf-8")
        patcher = mock.patch.object(ppms, "key_path", return_value=fake)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.cfg = dict(ppms.config(), pause_s=0)

    def test_only_allowed_get_actions(self):
        c = ppms.Client(self.cfg)
        for bad in ("SetSessionStatus", "SetSessionTimeUsed", "SetAdminCreate", "GetSomethingNotListed"):
            with self.assertRaises(ppms.PPMSRefused):
                c.get(bad)

    def test_key_never_in_reply_and_contacts_dropped(self):
        op, seen = fake_urlopen(lambda u: [{"id": 1, "note": f"echo {KEY}", "userEmail": "a@b", "userPhone": "1",
                                            "accountNumber": "CO01-X"}])
        with mock.patch("urllib.request.urlopen", op):
            r = ppms.Client(self.cfg).get("GetSystemsList")
        self.assertIn("apikey=" + KEY, seen[0])          # the key is sent to PPMS (prefix from the .env line removed)
        self.assertNotIn(KEY, json.dumps(r))             # ... but never comes back to the agent
        self.assertEqual(set(r[0]), {"id", "note"})

    def test_call_limit(self):
        op, _ = fake_urlopen(lambda u: [])
        c = ppms.Client(dict(self.cfg, max_calls_per_tool=2))
        with mock.patch("urllib.request.urlopen", op):
            c.get("GetSystemsList"); c.get("GetSystemsList")
            with self.assertRaises(ppms.PPMSRefused):
                c.get("GetSystemsList")


class PPMSCoresTest(unittest.TestCase):
    """A second core from the person's site.yaml: its own key line, only sent with its own core id; the default
    core unchanged."""

    def setUp(self):
        tmp = _tempfile.TemporaryDirectory(prefix="pmcp-key-")
        self.addCleanup(tmp.cleanup)
        self.fake = Path(tmp.name) / "personal_mcp_key.txt"
        site = Path(tmp.name) / "site.yaml"
        site.write_text("ppms:\n  base_url: 'https://ppms.example/site/API2/'\n  cores:\n    second:\n"
                        "      core_label: Second core\n      core_id: 0\n      key_name: PPMS_API_KEY_SECOND\n",
                        encoding="utf-8")
        for patcher in (mock.patch.object(ppms, "key_path", return_value=self.fake),
                        mock.patch.object(paths, "site_file", return_value=site)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_site_yaml_is_merged(self):
        self.assertEqual(ppms.config()["base_url"], "https://ppms.example/site/API2/")
        self.assertIn("allowed_actions", ppms.config())          # the repo file is still there underneath
        self.assertEqual(ppms.config("second")["core_label"], "Second core")

    def test_default_core(self):
        cfg = ppms.config()
        self.assertIsInstance(cfg["core_id"], int)   # the repo ships a placeholder core id
        self.assertNotIn("cores", cfg)
        self.assertNotIn("core", cfg)

    def test_unknown_core_refused(self):
        with self.assertRaises(ppms.PPMSRefused):
            ppms.config("nosuchcore")

    def test_second_core_uses_its_own_key_line(self):
        self.fake.write_text(KEY + "\n", encoding="utf-8")        # bare line = default core key only
        y = ppms.config("SECOND")
        self.assertTrue(ppms.has_key())
        self.assertFalse(ppms.has_key(y))
        self.fake.write_text(f"PPMS_API_KEY={KEY}\nPPMS_API_KEY_SECOND=YKEY456\n", encoding="utf-8")
        self.assertTrue(ppms.has_key(y))
        self.assertEqual(ppms._key(y), "YKEY456")
        self.assertEqual(ppms._key(ppms.config()), KEY)

    def test_second_key_never_sent_without_its_core_id(self):
        self.fake.write_text("PPMS_API_KEY_SECOND=YKEY456\n", encoding="utf-8")
        y = dict(ppms.config("second"), core_id=None, pause_s=0)
        op, seen = fake_urlopen(lambda u: [])
        with mock.patch("urllib.request.urlopen", op):
            c = ppms.Client(y)
            with self.assertRaises(ppms.PPMSRefused):
                c.get("GetSystemsList")
            self.assertEqual(seen, [])
            c.get("GetCoresList")
            self.assertNotIn("coreid", seen[0])
            ppms.Client(dict(y, core_id=77)).get("GetSystemsList")
        self.assertIn("apikey=YKEY456", seen[1])
        self.assertIn("coreid=77", seen[1])
        self.assertNotIn("coreid=42", seen[1])

    def test_caches_are_separate(self):
        self.assertEqual(ppms.Client(dict(ppms.config(), pause_s=0)).cache, "ppms_cache")
        self.assertEqual(ppms.Client(ppms.config("second")).cache, "ppms_cache/second")


class PPMSStatsTest(unittest.TestCase):
    def _row(self, **kw):
        base = {"id": 1, "system": "Spectra", "date": date(2026, 9, 1), "start": datetime(2026, 9, 1, 9),
                "month": "2026-09", "week": "2026-W36", "weekday": "Tue", "booked_h": 4.0, "used_h": 3.0,
                "cancelled": False, "upcoming": False, "no_show": False, "user": "A", "group": "G",
                "cancel_lead_h": None, "booking_lead_d": 2.0, "assisted": False}
        base.update(kw)
        return base

    def test_aggregate(self):
        rows = [self._row(), self._row(id=2, used_h=0, no_show=True),
                self._row(id=3, cancelled=True, cancel_lead_h=5.0),
                self._row(id=4, cancelled=True, cancel_lead_h=-1.0),
                self._row(id=5, cancelled=True, cancel_lead_h=200.0),
                self._row(id=6, upcoming=True, used_h=0)]
        a = ps.aggregate(rows, "instrument")[0]
        self.assertEqual(a["sessions"], 3)
        self.assertEqual(a["past_booked_h"], 8.0)
        self.assertEqual(a["used_h"], 3.0)
        self.assertEqual(a["used_pct"], 37.5)
        self.assertEqual(a["no_shows"], 1)
        self.assertEqual(a["upcoming"], 1)
        self.assertEqual((a["cancelled"], a["cancel_lt_24h"], a["cancel_after_start"], a["cancel_gt_7d"]), (3, 1, 1, 1))

    def test_collect_adds_unbooked_use(self):
        """Use without a booking (GetUnauthorizedAccessList) is added once, inside the dates only, and kept out of
        used_pct; a booking also listed there is not doubled."""
        details = {
            1: {"id": 1, "date": "2026-09-10", "hour": 36, "hoursBooked": 2, "timeUsed": 120, "RTStart": "x",
                "userName": "A", "userGroup": "G"},
            2: {"id": 2, "date": "2026-09-10", "hour": 80, "hoursBooked": 0, "timeUsed": 240, "RTStart": "y",
                "userName": "B", "userGroup": "G"},
            3: {"id": 3, "date": "2026-09-07", "hour": 40, "hoursBooked": 0, "timeUsed": 30, "RTStart": "z",
                "userName": "C", "userGroup": "G"},  # same week, before the start date
        }

        class Fake:
            def systems(self):
                return [{"id": 288, "name": "Spectra"}]

            def day_sessions(self, sid, day):
                return [details[1]] if day == date(2026, 9, 10) else []

            def week_unbooked(self, sid, monday):
                self.monday = monday
                return [{"id": 1}, {"id": 2, "timeUsed": 240}, {"id": 3}]

            def session_details(self, sid):
                return details[sid]

        f = Fake()
        rows = ps.collect(date(2026, 9, 9), date(2026, 9, 11), client=f)
        self.assertEqual(f.monday, date(2026, 9, 7))
        self.assertEqual([(r["id"], r["unbooked"]) for r in rows], [(1, False), (2, True)])
        self.assertEqual(rows[1]["start"], datetime(2026, 9, 10, 20, 0))
        self.assertFalse(rows[1]["no_show"])
        a = ps.aggregate(rows, "instrument")[0]
        self.assertEqual((a["used_h"], a["used_pct"], a["unbooked"], a["unbooked_used_h"]), (6.0, 100.0, 1, 4.0))
        self.assertEqual(len(ps.collect(date(2026, 9, 9), date(2026, 9, 11), client=Fake(), unbooked=False)), 1)

    def test_bad_group_key(self):
        with self.assertRaises(ValueError):
            ps.aggregate([self._row()], "colour")

    def test_normalise_slot_hour(self):
        r = ps._normalise({"id": 9, "date": "2026-10-14", "hour": 36, "hoursBooked": 8, "timeUsed": 0,
                           "RTStart": "", "cancelled": False}, {"name": "Spectra", "id": 288}, datetime(2026, 10, 20))
        self.assertEqual(r["start"], datetime(2026, 10, 14, 9, 0))
        self.assertEqual(r["end"], datetime(2026, 10, 14, 17, 0))
        self.assertTrue(r["no_show"])


if __name__ == "__main__":
    unittest.main()
