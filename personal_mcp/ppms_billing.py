"""Monthly business and billing review of a PPMS core: every session of the month checked for billing gaps, plus the
core-wide lists that can hide billable time (unreported, untracked, pending), incidents and invoices.

Read-only like the rest of the PPMS module. Session prices and invoice ids come from GetSessionDetails (already
fetched and cached by ppms_stats.collect); each core-wide list is optional: if PPMS refuses it, the review says so
(a gap in what could be checked) instead of failing.

Checks per session (code, severity: high = money is probably missing or wrong, check = look at it, policy = depends
on the core's rules, info = context):
  NO_PRICE_DATA     high    the session details carry no price field at all (prices cannot be checked)
  USED_NOT_PRICED   high    time used (not cancelled) but price 0 and nothing paid from a prepaid account
  NO_GROUP          high    used or booked time but no group (cannot be billed to anyone)
  NOT_INVOICED      check   priced but no invoice id (normal until the month's invoices are made)
  USED_ON_CANCELLED check   cancelled, yet time was used on it
  UNLOCKED_NO_TIME  check   unlocked (real-time start) but no time used recorded
  OVERRUN           check   used more than booked + 30 min (check that the extra time is billed)
  CANCELLED_CHARGED check   cancelled and priced (cancellation fee?)
  NO_SHOW           policy  booked, never unlocked, no time used; price shown in the row
  LATE_CANCEL       policy  cancelled less than 24 h before the start or after it; price shown in the row
  STAFF_GROUP       info    group listed under billing.staff_groups (site.yaml; internal / maintenance time)
  STAFF_USER        info    user listed under billing.staff_users (site.yaml; internal staff, any name order)
"""
from __future__ import annotations

import calendar
import re
import statistics as st
from collections import defaultdict
from datetime import date, datetime, timedelta

from . import ppms_stats as ps
from .ppms import FINAL_AFTER_DAYS, Client, PPMSRefused, parse_dt

SEVERITY = {"NO_PRICE_DATA": "high", "USED_NOT_PRICED": "high", "NO_GROUP": "high", "NOT_INVOICED": "check",
            "USED_ON_CANCELLED": "check", "UNLOCKED_NO_TIME": "check", "OVERRUN": "check",
            "CANCELLED_CHARGED": "check", "NO_SHOW": "policy", "LATE_CANCEL": "policy", "STAFF_GROUP": "info", "STAFF_USER": "info"}
ORDER = ["high", "check", "policy", "info"]
RATE_TOLERANCE = 0.2   # a group's hourly rate this far from the instrument's usual rate is flagged


def month_range(month: str) -> tuple[date, date]:
    try:
        y, m = (int(x) for x in month.strip().split("-")[:2])
        return date(y, m, 1), date(y, m, calendar.monthrange(y, m)[1])
    except (ValueError, TypeError):
        raise ValueError("month is like 2026-10.") from None


def _billable(r: dict) -> float:
    return round(r["price"] + r["prepaid_price"], 2)


def name_key(name: str) -> frozenset[str]:
    """A person's name as a set of lower-case words, so "Ada Lovelace", "Lovelace Ada" and "Lovelace, Ada" match."""
    return frozenset(w for w in str(name or "").replace(",", " ").lower().split() if w)


def session_flags(r: dict, staff_groups: set[str], now: datetime,
                  staff_users: set[frozenset[str]] | None = None) -> list[str]:
    f = []
    used, booked, canc = r["used_h"] > 0, r["booked_h"] > 0, r["cancelled"]
    price = _billable(r)
    if not r.get("has_price"):
        f.append("NO_PRICE_DATA")
    if used and not canc and price == 0 and r.get("has_price"):
        f.append("USED_NOT_PRICED")
    if (used or (booked and not canc)) and not r["group"]:
        f.append("NO_GROUP")
    if r["price"] > 0 and not r["invoice_id"]:
        f.append("NOT_INVOICED")
    if canc and used:
        f.append("USED_ON_CANCELLED")
    if not canc and r.get("rt_start") and not used and r["end"] < now:
        f.append("UNLOCKED_NO_TIME")
    if not canc and booked and r["used_h"] > r["booked_h"] + 0.5:
        f.append("OVERRUN")
    if canc and price > 0:
        f.append("CANCELLED_CHARGED")
    if r["no_show"]:
        f.append("NO_SHOW")
    if canc and r["cancel_lead_h"] is not None and r["cancel_lead_h"] < 24:
        f.append("LATE_CANCEL")
    if r["group"] and r["group"].lower() in staff_groups:
        f.append("STAFF_GROUP")
    if staff_users and r.get("user") and name_key(r["user"]) in staff_users:
        f.append("STAFF_USER")
    return f


def _in(d, start: date, end: date) -> bool:
    dt = d if isinstance(d, datetime) else parse_dt(d)
    return bool(dt) and start <= dt.date() <= end


def _short(ex) -> str:
    """An error message without the HTML page PPMS sometimes sends with it."""
    return re.sub(r"\s+", " ", re.sub(r"<[^>]*>", " ", str(ex))).strip()[:160]


def _first_ok(call, variants: list[dict], label: str, used: dict):
    """Try the parameter forms in turn (the API document is vague about some of them); remember the one that worked
    in used[label]. Raises RuntimeError listing every refusal if none works."""
    errors = []
    for v in variants:
        try:
            r = call(**v)
            used[label] = v
            return r
        except (RuntimeError, ValueError) as ex:
            errors.append(f"{v}: {_short(ex)}")
    raise RuntimeError(" | ".join(errors))


def _optional(fn, label: str) -> dict:
    """One core-wide list; a refusal or error becomes a reported gap, not a failure."""
    try:
        rows = fn()
        return {"ok": True, "rows": rows if isinstance(rows, list) else [], "error": ""}
    except (PPMSRefused, RuntimeError, ValueError) as ex:
        return {"ok": False, "rows": [], "error": f"{label}: {_short(ex) if not isinstance(ex, RuntimeError) else str(ex)[:600]}"}


def group_table(rows: list[dict]) -> list[dict]:
    """Per instrument and group: hours, amount, invoiced / not invoiced, hourly rates, rate outliers."""
    g: dict[tuple, list[dict]] = defaultdict(list)
    for r in rows:
        g[(r["system"], r["group"] or "(none)")].append(r)
    out = []
    for (system, group), rs in sorted(g.items()):
        live = [r for r in rs if not r["cancelled"]]
        amount = sum(_billable(r) for r in rs)
        priced_used = [r for r in rs if r["price"] > 0 and r["used_h"] > 0]
        priced_booked = [r for r in rs if r["price"] > 0 and r["booked_h"] > 0]
        out.append({
            "instrument": system, "group": group, "sessions": len(live),
            "cancelled": len(rs) - len(live), "booked_h": round(sum(r["booked_h"] for r in live), 2),
            "used_h": round(sum(r["used_h"] for r in rs), 2), "amount": round(amount, 2),
            "invoiced": round(sum(_billable(r) for r in rs if r["invoice_id"]), 2),
            "not_invoiced": round(sum(_billable(r) for r in rs if not r["invoice_id"]), 2),
            "prepaid": round(sum(r["prepaid_price"] for r in rs), 2),
            "rate_per_used_h": round(st.median(r["price"] / r["used_h"] for r in priced_used), 2) if priced_used else None,
            "rate_per_booked_h": round(st.median(r["price"] / r["booked_h"] for r in priced_booked), 2) if priced_booked else None,
            "flags": "",
        })
    # rate outliers against the instrument's usual (median) rate, per used and per booked hour
    for key in ("rate_per_used_h", "rate_per_booked_h"):
        by_sys: dict[str, list[float]] = defaultdict(list)
        for t in out:
            if t[key]:
                by_sys[t["instrument"]].append(t[key])
        for t in out:
            vals = by_sys.get(t["instrument"]) or []
            if t[key] and len(vals) >= 2:
                usual = st.median(vals)
                if usual and abs(t[key] - usual) / usual > RATE_TOLERANCE:
                    t["flags"] = (t["flags"] + f" {key}!=usual {usual:g}").strip()
    return out


def review(client: Client, month: str, now: datetime | None = None) -> dict:
    start, end = month_range(month)
    now = now or datetime.now()
    cfg = getattr(client, "cfg", {}) or {}
    bcfg = cfg.get("billing") or {}
    staff = {str(x).strip().lower() for x in (bcfg.get("staff_groups") or [])}
    staff_users = {name_key(x) for x in (bcfg.get("staff_users") or []) if name_key(x)}

    rows = ps.collect(start, end, "", "all", client=client, fresh=True)
    for r in rows:
        r["flags"] = " ".join(session_flags(r, staff, now, staff_users))
    systems = client.systems()
    active = {r["system"] for r in rows}
    idle = [s for s in systems if s["name"] not in active]
    used: dict = {}   # parameter forms PPMS accepted, shown in the report

    lists = {}
    lists["unreported"] = _optional(lambda: [x for x in _first_ok(
        lambda **v: client.get("GetUnreportedSessions", **v),
        [{"all": "true"}, {"all": 1}, {"all": "True"}, {}], "GetUnreportedSessions", used) or []
        if _in(x.get("startDate"), start, end)], "GetUnreportedSessions")
    lists["untracked"] = _optional(lambda: [x for x in client.get("GetUntrackedSessionsList") or []
                                            if _in(x.get("RTStart"), start, end)], "GetUntrackedSessionsList")
    lists["pending"] = _optional(lambda: [x for x in client.get("GetPendingSessionsList") or []
                                          if _in(x.get("startDate"), start, end)], "GetPendingSessionsList")

    mondays = []
    m = start - timedelta(days=start.weekday())
    while m <= end:
        mondays.append(m)
        m += timedelta(days=7)

    def incidents():
        # find a form PPMS accepts on the first week, then use it for every week (and every instrument if needed)
        sid0 = systems[0]["id"] if systems else None
        d0 = mondays[0].isoformat()
        form = _first_ok(lambda **v: (v, client.get("GetIncidentsList", **v)), [
            {"filter": "week", "date": d0}, {"filter": "week", "date": d0, "systemid": sid0},
            {"filter": "week", "date": d0 + "T00:00:00", "systemid": sid0},
            {"filter": "schedules", "date": d0, "systemid": sid0}], "GetIncidentsList", used)[0]
        per_system = "systemid" in form
        suffix = form["date"][10:]
        calls = [dict(form, date=mo.isoformat() + suffix, **({"systemid": sy["id"]} if per_system else {}))
                 for mo in mondays for sy in (systems if per_system else [None])]
        if form["filter"] == "schedules":   # one day per call
            calls = [dict(form, date=(start + timedelta(days=i)).isoformat() + suffix, systemid=sy["id"])
                     for i in range((end - start).days + 1) for sy in systems]
        seen, out = set(), []
        for kw in calls:
            for x in client.get("GetIncidentsList", **kw) or []:
                k = x.get("id")
                s_, e_ = parse_dt(x.get("startDate")), parse_dt(x.get("endDate")) or parse_dt(x.get("startDate"))
                if k in seen or not s_ or s_.date() > end or (e_ and e_.date() < start):
                    continue
                seen.add(k)
                out.append({k2: x.get(k2) for k2 in ("id", "systemName", "severity", "status", "startDate",
                                                     "endDate", "intervention", "descr")})
        return out
    lists["incidents"] = _optional(incidents, "GetIncidentsList")

    # invoices: amounts per invoice id (GetPPMSTrackedInvoices); fall back to the id list only
    inv = _optional(lambda: _first_ok(lambda **v: client.get("GetPPMSTrackedInvoices", **v), [
        {"filter": "all", "start": 0, "end": 2000, "pretty": 0, "searchString": ""},
        {"filter": "all", "start": 0, "end": 2000, "pretty": "false", "searchString": " "},
        {"filter": "all", "start": 1, "end": 2000, "pretty": "false", "searchString": bcfg.get("invoice_search") or " "},
        {"filter": "all"}], "GetPPMSTrackedInvoices", used), "GetPPMSTrackedInvoices")
    if not inv["ok"]:
        ids = _optional(lambda: client.get("GetInvoicesList"), "GetInvoicesList")
        inv = {"ok": ids["ok"], "rows": [{"invoiceid": x.get("id") or x.get("label")} for x in ids["rows"]],
               "error": inv["error"] + ("" if ids["ok"] else "; " + ids["error"]), "ids_only": True}
    known = {str(x.get("invoiceid") or "").strip() for x in inv["rows"]}
    by_inv: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        if r["invoice_id"]:
            by_inv[r["invoice_id"]].append(r)
    invoices = []
    for x in inv["rows"]:
        iid = str(x.get("invoiceid") or "").strip()
        if iid in by_inv or _in(x.get("invoicedate"), start, end + timedelta(days=45)):
            ss = by_inv.get(iid, [])
            invoices.append({"invoice_id": iid, "invoice_date": str(x.get("invoicedate") or "")[:10],
                             "groups": x.get("groups", ""), "amount": x.get("amount"), "paid": x.get("paid"),
                             "sent": x.get("sent"), "month_sessions": len(ss),
                             "month_amount": round(sum(_billable(r) for r in ss), 2)})
    missing_inv = sorted(i for i in by_inv if inv["ok"] and i not in known)
    lists["invoices"] = {"ok": inv["ok"], "rows": invoices, "error": inv["error"], "ids_only": inv.get("ids_only", False),
                         "session_invoice_ids_not_in_ppms_list": missing_inv}

    month_invoices = set(by_inv) | {x["invoice_id"] for x in invoices}
    fees = review_orders(client, bcfg, start, end, rows, month_invoices, used)

    flags = [dict(code=c, severity=SEVERITY[c], **{k: r[k] for k in ("id", "start", "system", "user", "group")},
                  booked_h=r["booked_h"], used_h=r["used_h"], price=_billable(r), invoice_id=r["invoice_id"],
                  cancel_lead_h=r["cancel_lead_h"], cancelled_by=r["cancelled_by"])
             for r in rows for c in r["flags"].split()]
    flags.sort(key=lambda f: (ORDER.index(f["severity"]), f["code"], f["start"]))
    return {"month": month, "start": start, "end": end, "checked_at": now, "core": cfg.get("core_label"),
            "rows": rows, "flags": flags, "groups": group_table(rows), "idle_instruments": idle,
            "lists": lists, "month_complete": now.date() > end + timedelta(days=FINAL_AFTER_DAYS),
            "staff_groups": sorted(staff), "staff_users": sorted(bcfg.get("staff_users") or []), "api_forms": used, "fees": fees}


# ---------------------------------------------------------------- service orders and fees
# Fees (late-cancellation / no-show fees, training or user fees, surcharges) are charged in PPMS as service orders on
# a "core service", not as sessions. Order checks (severity as above):
#   ORDER_NOT_PRICED       high    completed, not cancelled, price 0
#   ORDER_NOT_INVOICED     check   completed and priced, no invoice id
#   ORDER_CANCELLED_PRICED check   cancelled but priced
#   FEE_PRICE_VARIES       check   the same fee item charged at different unit prices this month
#   FEE_WITHOUT_REASON     check   a cancellation / no-show fee for a group with no late cancellation or no-show
#   FEE                    info    every fee item, so the month's fees can be read as one list
# Plus a per-group table: no-shows and late cancellations against what was charged for them (in the session, or as
# a fee order) - the routine "were fees charged" check.
ORDER_SEVERITY = {"ORDER_NOT_PRICED": "high", "ORDER_NOT_INVOICED": "check", "ORDER_CANCELLED_PRICED": "check",
                  "FEE_PRICE_VARIES": "check", "FEE_WITHOUT_REASON": "check", "FEE": "info"}
ORDER_DATE_KEYS = ("completedDate", "completeddate", "dateCompleted", "orderDate", "orderdate", "createdDate",
                   "createddate", "dateCreated", "date")
PENALTY_WORDS = ("cancel", "no-show", "no show", "noshow", "late")


def _order_date(d: dict):
    for k in ORDER_DATE_KEYS:
        if parse_dt(d.get(k)):
            return parse_dt(d.get(k)), k
    for k, v in d.items():
        if "date" in k.lower() and isinstance(v, str) and parse_dt(v):
            return parse_dt(v), k
    return None, ""


def review_orders(client, bcfg: dict, start: date, end: date, rows: list[dict], month_invoices: set,
                  used: dict) -> dict:
    """Service orders of the month, fee items among them, their checks, and the no-show / late-cancel charge table.
    A month is assigned by the order's date when PPMS gives one; otherwise by invoice (on one of the month's
    invoices), and orders not invoiced yet are shown as open."""
    out = {"ok": True, "error": "", "orders": [], "flags": [], "penalties": [], "notes": []}
    words = [str(w).lower() for w in (bcfg.get("fee_keywords") or ["fee"])]
    cap = int(bcfg.get("max_order_details") or 1500)

    services = {}
    sv = _optional(lambda: client.get("GetPPMScoreservices") or [], "GetPPMScoreservices")
    for x in sv["rows"]:
        services[str(x.get("serviceid"))] = {"name": x.get("name") or "", "group": x.get("SGroup") or ""}
    if not sv["ok"]:
        out["notes"].append(sv["error"] + " (fee items recognised from the order only)")

    groups = {}
    gl = _optional(lambda: _first_ok(lambda **v: client.get("GetGroupsList", **v), [
        {"addPriceRuleOptions": "false", "filter": "", "orderBy": ""},
        {"addPriceRuleOptions": 0, "filter": "active", "orderBy": "name"}, {}], "GetGroupsList", used) or [],
        "GetGroupsList")
    for x in gl["rows"]:
        groups[str(x.get("id"))] = x.get("headName") or x.get("label") or x.get("name") or ""
    if not gl["ok"]:
        out["notes"].append(gl["error"] + " (orders shown with group id)")

    refs, errs = [], []
    for state in ("new", "accepted", "completed", "quote"):
        try:
            for x in client.get("GetOrdersList", filter=state) or []:
                ref = x.get("ref") or x.get("orderref")
                if ref and ref not in refs:
                    refs.append(ref)
        except (RuntimeError, ValueError, PPMSRefused) as ex:
            errs.append(f"GetOrdersList {state}: {_short(ex)}")
    if errs and not refs:
        out.update(ok=False, error="; ".join(errs))
        return out
    out["notes"] += errs
    if len(refs) > cap:
        out["notes"].append(f"{len(refs)} orders in PPMS; only the last {cap} were read (billing.max_order_details).")
        refs = refs[-cap:]

    no_date = 0
    for ref in refs:
        try:
            d = client.order_details(ref)
        except (RuntimeError, ValueError, PPMSRefused) as ex:
            out["notes"].append(f"GetOrderDetails {ref}: {_short(ex)}")
            continue
        when, _ = _order_date(d)
        inv = str(d.get("invoiceid") or "").strip()
        if when:
            if not start <= when.date() <= end:
                continue
        else:
            no_date += 1
            if inv and inv not in month_invoices:
                continue
        svc = services.get(str(d.get("serviceid")), {})
        name = svc.get("name") or str(d.get("serviceName") or d.get("service") or "")
        text = f"{name} {svc.get('group', '')}".lower()
        qty = ps._num(d.get("quantity"))
        price = ps._num(d.get("price"))
        o = {"order": ref, "date": when.strftime("%Y-%m-%d") if when else "", "service": name,
             "service_group": svc.get("group", ""),
             "group": groups.get(str(d.get("unitid")), str(d.get("unitid") or "")),
             "user_id": d.get("userid"), "quantity": qty, "price": round(price, 2),
             "unit_price": round(price / qty, 2) if qty else None, "invoice_id": inv,
             "completed": bool(d.get("completed")), "cancelled": bool(d.get("cancelled")), "paid": d.get("paid"),
             "is_fee": any(w in text for w in words), "penalty_fee": any(w in text for w in PENALTY_WORDS),
             "flags": ""}
        f = []
        if o["completed"] and not o["cancelled"] and price == 0:
            f.append("ORDER_NOT_PRICED")
        if o["completed"] and not o["cancelled"] and price > 0 and not inv:
            f.append("ORDER_NOT_INVOICED")
        if o["cancelled"] and price > 0:
            f.append("ORDER_CANCELLED_PRICED")
        if o["is_fee"]:
            f.append("FEE")
        o["flags"] = " ".join(f)
        out["orders"].append(o)
    if no_date:
        out["notes"].append(f"{no_date} order(s) had no date in GetOrderDetails: assigned to the month by invoice "
                            "(or shown while not invoiced).")

    # the same fee item charged at different unit prices
    by_item: dict = defaultdict(set)
    for o in out["orders"]:
        if o["is_fee"] and not o["cancelled"] and o["unit_price"]:
            by_item[o["service"]].add(o["unit_price"])
    for o in out["orders"]:
        if o["is_fee"] and len(by_item.get(o["service"], ())) > 1:
            o["flags"] = (o["flags"] + " FEE_PRICE_VARIES").strip()

    # routine: no-shows and late cancellations per group against what was charged for them
    def blank():
        return {"no_shows": 0, "no_show_h": 0.0, "late_cancels": 0, "late_cancel_h": 0.0,
                "charged_in_sessions": 0.0, "uncharged_sessions": 0, "fee_orders": 0, "fee_amount": 0.0}
    pen: dict = defaultdict(blank)
    for r in rows:
        fl = (r.get("flags") or "").split()
        if "NO_SHOW" in fl or "LATE_CANCEL" in fl:
            p = pen[r["group"] or "(none)"]
            if "NO_SHOW" in fl:
                p["no_shows"] += 1
                p["no_show_h"] += r["booked_h"]
            else:
                p["late_cancels"] += 1
                p["late_cancel_h"] += r["booked_h"]
            p["charged_in_sessions"] += _billable(r)
            p["uncharged_sessions"] += _billable(r) == 0
    for o in out["orders"]:
        if o["penalty_fee"] and not o["cancelled"]:
            p = pen[o["group"] or "(none)"]
            p["fee_orders"] += 1
            p["fee_amount"] += o["price"]
    for g, p in sorted(pen.items()):
        if p["fee_orders"] and not (p["no_shows"] or p["late_cancels"]):
            for o in out["orders"]:
                if o["penalty_fee"] and (o["group"] or "(none)") == g:
                    o["flags"] = (o["flags"] + " FEE_WITHOUT_REASON").strip()
        out["penalties"].append({"group": g, **{k: round(v, 2) if isinstance(v, float) else v for k, v in p.items()}})

    out["flags"] = [dict(code=c, severity=ORDER_SEVERITY[c], **{k: o[k] for k in
                         ("order", "date", "service", "group", "quantity", "price", "unit_price", "invoice_id")})
                    for o in out["orders"] for c in o["flags"].split()]
    out["flags"].sort(key=lambda x: (ORDER.index(x["severity"]), x["code"], x["order"]))
    return out


def summary(res: dict) -> dict:
    rows = res["rows"]
    live = [r for r in rows if not r["cancelled"]]
    return {
        "sessions": len(rows), "not_cancelled": len(live), "cancelled": len(rows) - len(live),
        "unbooked_use": sum(1 for r in rows if r["unbooked"]),
        "booked_h": round(sum(r["booked_h"] for r in live), 1), "used_h": round(sum(r["used_h"] for r in rows), 1),
        "amount": round(sum(_billable(r) for r in rows), 2),
        "invoiced": round(sum(_billable(r) for r in rows if r["invoice_id"]), 2),
        "not_invoiced": round(sum(_billable(r) for r in rows if not r["invoice_id"]), 2),
        "sessions_with_price_data": sum(1 for r in rows if r.get("has_price")),
    }


def markdown_report(res: dict, limit: int = 80) -> str:
    md = ps.markdown
    s = summary(res)
    out = [f"# PPMS monthly review - {res['core']} - {res['month']}",
           f"Checked {res['checked_at']:%Y-%m-%d %H:%M}; period {res['start']} to {res['end']}."
           + ("" if res["month_complete"] else " **The month is not final yet** (sessions can still change)."),
           "", "## Totals", md([s], limit=1)]
    counts: dict[tuple, int] = defaultdict(int)
    for f in res["flags"]:
        counts[(f["severity"], f["code"])] += 1
    out += ["", "## Findings by check",
            md([{"severity": k[0], "check": k[1], "sessions": v} for k, v in
                sorted(counts.items(), key=lambda kv: (ORDER.index(kv[0][0]), kv[0][1]))]) if counts else "No findings."]
    if s["sessions"] and s["sessions_with_price_data"] == 0:
        out.append("\n**No session carried price data**: PPMS did not return prices through GetSessionDetails, so "
                   "USED_NOT_PRICED / NOT_INVOICED could not be checked.")
    out += ["", "## Per instrument and group", md(res["groups"], limit=200)]
    for sev in ORDER:
        fs = [dict(f, start=f["start"].strftime("%Y-%m-%d %H:%M")) for f in res["flags"] if f["severity"] == sev
              and f["code"] != "NO_PRICE_DATA"]
        if fs:
            out += ["", f"## {sev.upper()} findings ({len(fs)})", md(fs, limit=limit)]
    fees = res.get("fees") or {}
    out += ["", "## Service orders and fees"]
    if not fees.get("ok", False):
        out.append(f"Could not be read: {fees.get('error', '')}")
    else:
        fee_rows = [o for o in fees["orders"] if o["is_fee"]]
        out.append(f"{len(fees['orders'])} service orders this month, {len(fee_rows)} fee items "
                   f"(${sum(o['price'] for o in fee_rows if not o['cancelled']):,.2f}); all orders "
                   f"${sum(o['price'] for o in fees['orders'] if not o['cancelled']):,.2f}.")
        if fees["flags"]:
            out += ["", "### Order and fee findings", md(fees["flags"], limit=limit)]
        if fee_rows:
            out += ["", "### Fee items", md(fee_rows, limit=limit)]
        if fees["penalties"]:
            out += ["", "### No-shows and late cancellations: what was charged (routine fee check)",
                    md(fees["penalties"], limit=200),
                    "uncharged_sessions = no-show / late-cancelled sessions with no price; fee_orders = cancellation "
                    "or no-show fee orders for the group this month. Compare with the core's fee policy."]
    for n in fees.get("notes", []):
        out.append(f"- {n}")
    out += ["", "## Instruments with no sessions this month",
            ", ".join(f"{s_['name']} ({s_['id']})" for s_ in res["idle_instruments"]) or "none"]
    titles = {"unreported": "Unreported sessions (time not reported yet)",
              "untracked": "Untracked use (tracker login not matched to a user)",
              "pending": "Pending (unconfirmed) bookings", "incidents": "Incidents / interventions",
              "invoices": "Invoices (with this month's sessions, or dated up to 45 days after the month)"}
    gaps = []
    for k, title in titles.items():
        x = res["lists"][k]
        out += ["", f"## {title}"]
        if not x["ok"]:
            gaps.append(x["error"])
            out.append(f"Could not be read: {x['error']}")
            continue
        out.append(md(x["rows"], limit=limit) if x["rows"] else "none")
        if k == "invoices":
            if x.get("ids_only"):
                out.append("(only invoice ids were readable: amounts not compared)")
                gaps.append(x["error"])
            if x["session_invoice_ids_not_in_ppms_list"]:
                out.append("Session invoice ids missing from the PPMS invoice list: "
                           + ", ".join(x["session_invoice_ids_not_in_ppms_list"]))
    out += ["", "## What this review could not check"]
    if not fees.get("ok", False):
        gaps.append("Service orders and fees: " + str(fees.get("error", "")))
    gaps += ["Whether prices match the price rules (rates are compared between groups instead; see the rate flags).",
             "Account numbers / PO / payment references (hidden on purpose)."]
    out += [f"- {g}" for g in gaps]
    if res.get("api_forms"):
        out += ["", "API parameter forms PPMS accepted: " + "; ".join(f"{k} {v}" for k, v in res["api_forms"].items())]
    return "\n".join(out)
