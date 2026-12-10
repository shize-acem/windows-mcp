"""Monthly billing review, offline (fake PPMS client)."""
import os as _os
import tempfile as _tempfile
# Never the real data folder (secrets, approvals): run_offline.py sets a throw-away one; a plain
# "unittest discover" run gets its own here.
_os.environ.setdefault("PERSONAL_MCP_DATA", _tempfile.mkdtemp(prefix="pmcp-test-"))
import unittest
from datetime import date, datetime

from personal_mcp import ppms_billing as pb
from personal_mcp.ppms import PPMSRefused

NOW = datetime(2026, 11, 9, 12)


def S(id_, day, hour, booked, used_min, group="G1", price=0, invoice="", cancelled=False, cdate=None, rt="x",
      prepaid=0, user="U"):
    return {"id": id_, "date": day, "hour": hour, "hoursBooked": booked, "timeUsed": used_min, "RTStart": rt,
            "cancelled": cancelled, "cancelledDate": cdate, "userName": user, "userGroup": group, "price": price,
            "prepaidPrice": prepaid, "invoiceId": invoice, "bookedDate": "2026-09-20T10:00:00"}


SESSIONS = {
    1: S(1, "2026-10-05", 36, 4, 240, price=400, invoice="INV-1"),             # fine
    2: S(2, "2026-10-06", 36, 4, 180, price=0),                                # USED_NOT_PRICED
    3: S(3, "2026-10-07", 36, 2, 120, group="", price=200),                    # NO_GROUP + NOT_INVOICED
    4: S(4, "2026-10-08", 36, 8, 0, rt="", price=0),                           # NO_SHOW
    5: S(5, "2026-10-09", 36, 4, 60, cancelled=True, cdate="2026-10-09T10:00:00"),   # cancelled after start, used
    6: S(6, "2026-10-12", 36, 2, 200, price=200, invoice="INV-1"),             # OVERRUN
    7: S(7, "2026-10-13", 36, 4, 240, group="G2", price=800, invoice="INV-2"),  # double rate
    8: S(8, "2026-10-14", 36, 4, 240, group="Staff", price=0, prepaid=0),     # staff, not priced
    9: S(9, "2026-10-15", 36, 4, 240, price=0, prepaid=400, invoice=""),       # paid from prepaid: priced
}


ORDERS = {
    "O1": {"orderref": "O1", "completedDate": "2026-10-10T12:00:00", "serviceid": 100, "unitid": 11, "quantity": 1,
           "price": 50, "completed": True, "invoiceid": ""},
    "O2": {"orderref": "O2", "completedDate": "2026-10-20T12:00:00", "serviceid": 100, "unitid": 12, "quantity": 1,
           "price": 75, "completed": True, "invoiceid": "INV-1"},
    "O3": {"orderref": "O3", "completedDate": "2026-10-05T12:00:00", "serviceid": 200, "unitid": 11, "quantity": 2,
           "price": 0, "completed": True, "invoiceid": ""},
    "O4": {"orderref": "O4", "completedDate": "2026-09-15T12:00:00", "serviceid": 100, "unitid": 11, "quantity": 1,
           "price": 50, "completed": True, "invoiceid": "INV-OLD"},
    "O5": {"orderref": "O5", "serviceid": 100, "unitid": 11, "quantity": 1, "price": 50, "completed": True,
           "invoiceid": "INV-OLD"},
    "O6": {"orderref": "O6", "serviceid": 300, "unitid": 11, "quantity": 1, "price": 100, "completed": True,
           "invoiceid": ""},
}


class Fake:
    cfg = {"core_label": "Test Core", "billing": {"staff_groups": ["Staff"]}}

    def systems(self):
        return [{"id": 288, "name": "Spectra"}, {"id": 287, "name": "Coater"}]

    def day_sessions(self, sid, day):
        return [s for s in SESSIONS.values() if sid == 288 and s["date"] == day.isoformat()]

    def week_unbooked(self, sid, monday):
        return []

    def session_details(self, sid, refresh=False):
        self.refreshed = getattr(self, "refreshed", 0) + refresh
        return SESSIONS[sid]

    def order_details(self, ref):
        return ORDERS[ref]

    def get(self, action, **kw):
        if action == "GetOrdersList":
            if kw["filter"] == "quote":
                raise RuntimeError("PPMS GetOrdersList returned HTTP 400")
            return [{"ref": r} for r in ORDERS] if kw["filter"] == "completed" else []
        if action == "GetPPMScoreservices":
            return [{"serviceid": 100, "name": "Late cancellation fee"}, {"serviceid": 200, "name": "EDX consumable"},
                    {"serviceid": 300, "name": "Training fee"}]
        if action == "GetGroupsList":
            return [{"id": 11, "headName": "G1"}, {"id": 12, "headName": "G2"}]
        if action == "GetUnreportedSessions":
            if kw.get("all") != 1:
                raise RuntimeError("PPMS GetUnreportedSessions returned HTTP 400 Bad Request: <html>x</html>")
            return [{"id": 50, "startDate": "2026-10-20T09:00:00"}, {"id": 51, "startDate": "2026-09-20T09:00:00"}]
        if action == "GetUntrackedSessionsList":
            raise PPMSRefused("not allowed")
        if action == "GetPendingSessionsList":
            return []
        if action == "GetIncidentsList":
            return [{"id": 7, "systemName": "Spectra", "startDate": "2026-10-21", "endDate": "2026-10-22"}]
        if action == "GetPPMSTrackedInvoices":
            return [{"invoiceid": "INV-1", "invoicedate": "2026-11-02", "amount": 600, "paid": False},
                    {"invoiceid": "INV-OLD", "invoicedate": "2026-03-01", "amount": 5}]
        raise PPMSRefused(action)


class BillingReviewTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fake = Fake()
        cls.res = pb.review(cls.fake, "2026-10", now=NOW)
        cls.flags = {r["id"]: set(r["flags"].split()) for r in cls.res["rows"]}

    def test_month_range(self):
        self.assertEqual(pb.month_range("2026-02"), (date(2026, 2, 1), date(2026, 2, 28)))
        with self.assertRaises(ValueError):
            pb.month_range("October")

    def test_session_flags(self):
        f = self.flags
        self.assertEqual(f[1], set())
        self.assertIn("USED_NOT_PRICED", f[2])
        self.assertEqual({"NO_GROUP", "NOT_INVOICED"}, f[3])
        self.assertEqual({"NO_SHOW", "USED_NOT_PRICED"} & f[4], {"NO_SHOW"})
        self.assertEqual({"USED_ON_CANCELLED", "LATE_CANCEL"}, f[5])
        self.assertIn("OVERRUN", f[6])
        self.assertEqual({"USED_NOT_PRICED", "STAFF_GROUP"}, f[8])
        self.assertEqual(f[9], set())          # prepaid counts as priced; nothing on the invoice to check

    def test_staff_users_any_name_order(self):
        users = {pb.name_key("Ada Lovelace"), pb.name_key("Alan Turing")}
        row = {"used_h": 1.0, "booked_h": 1.0, "cancelled": False, "has_price": True, "price": 10.0,
               "prepaid_price": 0.0, "invoice_id": "1", "group": "Lab", "rt_start": "x", "end": NOW, "no_show": False,
               "cancel_lead_h": None}
        for name in ("Lovelace Ada", "Ada Lovelace", "Turing, Alan"):
            self.assertIn("STAFF_USER", pb.session_flags(dict(row, user=name), set(), NOW, users), name)
        self.assertNotIn("STAFF_USER", pb.session_flags(dict(row, user="Ada Turing"), set(), NOW, users))
        self.assertNotIn("STAFF_USER", pb.session_flags(dict(row, user="Ada Lovelace"), set(), NOW))

    def test_rate_outlier_and_totals(self):
        g = {(t["group"]): t for t in self.res["groups"]}
        self.assertIn("rate_per_used_h", g["G2"]["flags"])
        self.assertEqual(g["G1"]["invoiced"], 600)
        s = pb.summary(self.res)
        self.assertEqual(s["amount"], 2000)
        self.assertEqual(s["not_invoiced"], 600)

    def test_core_lists_and_gaps(self):
        L = self.res["lists"]
        self.assertEqual([x["id"] for x in L["unreported"]["rows"]], [50])
        self.assertFalse(L["untracked"]["ok"])
        self.assertEqual(len(L["incidents"]["rows"]), 1)
        inv = {x["invoice_id"]: x for x in L["invoices"]["rows"]}
        self.assertEqual(set(inv), {"INV-1"})
        self.assertEqual(inv["INV-1"]["month_amount"], 600)
        self.assertEqual(L["invoices"]["session_invoice_ids_not_in_ppms_list"], ["INV-2"])
        self.assertEqual([s["name"] for s in self.res["idle_instruments"]], ["Coater"])
        md = pb.markdown_report(self.res)
        self.assertIn("Could not be read: GetUntrackedSessionsList", md)
        self.assertIn("USED_NOT_PRICED", md)
        self.assertTrue(self.res["month_complete"])
        self.assertEqual(self.res["api_forms"]["GetUnreportedSessions"], {"all": 1})   # second form accepted
        self.assertEqual(self.fake.refreshed, len(SESSIONS))   # billing never trusts cached details

    def test_orders_and_fees(self):
        fees = self.res["fees"]
        self.assertTrue(fees["ok"])
        got = {o["order"]: set(o["flags"].split()) for o in fees["orders"]}
        self.assertEqual(set(got), {"O1", "O2", "O3", "O6"})   # O4 other month, O5 on an old invoice
        self.assertEqual(got["O1"], {"FEE", "ORDER_NOT_INVOICED", "FEE_PRICE_VARIES"})
        self.assertEqual(got["O2"], {"FEE", "FEE_PRICE_VARIES", "FEE_WITHOUT_REASON"})
        self.assertEqual(got["O3"], {"ORDER_NOT_PRICED"})
        self.assertEqual(got["O6"], {"FEE", "ORDER_NOT_INVOICED"})
        pen = {p["group"]: p for p in fees["penalties"]}
        self.assertEqual((pen["G1"]["no_shows"], pen["G1"]["late_cancels"], pen["G1"]["uncharged_sessions"],
                          pen["G1"]["fee_orders"], pen["G1"]["fee_amount"]), (1, 1, 2, 1, 50))
        self.assertTrue(any("quote" in n for n in fees["notes"]))
        md = pb.markdown_report(self.res)
        self.assertIn("Late cancellation fee", md)
        self.assertIn("routine fee check", md)


if __name__ == "__main__":
    unittest.main()
