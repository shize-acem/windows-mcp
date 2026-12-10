---
name: ppms-monthly-review
description: Monthly business-activity and billing review of a PPMS core (the default core, or another from site.yaml) through the personal-pc MCP - usage per instrument, group and user, booked vs used time, no-shows, late cancellations, use without a booking, and a gap check of every session for billing problems (used but not priced, no group, not invoiced, time used on cancelled sessions, overruns, rate outliers), plus unreported / untracked / pending sessions, incidents, idle instruments and invoices vs session prices. Use when the person asks for the monthly review, monthly billing check, business activity of a month, "what happened in PPMS in <month>", billing gaps, or uninvoiced / unbilled time.
---

# ppms-monthly-review - monthly business activity and billing gaps (PPMS, read-only)

Status: v1.1 (2026-11-09; fee / service-order check added, billing always reads fresh session details). Built on October 2026. Code: `personal_mcp/ppms_billing.py` (checks),
`personal_mcp/ppms_stats.py` (sessions, usage statistics), tool `ppms_billing_review` in `server.py`.
Everything here is L0 (read-only); nothing in PPMS is changed. Fixes (pricing a session, reporting time,
invoicing) are done by the person on the PPMS website.

## Inputs
- **month** `YYYY-MM`. Default: the previous calendar month. Best run after the month's invoices are made (around
  the 10th of the next month); before that NOT_INVOICED is expected for everything.
- **core**: empty = the default core; otherwise a name from `cores:` in site.yaml.

## Steps
1. `ppms_status(core)` - key in place, list of instruments. Stop and tell the person if the key is missing.
2. `ppms_billing_review(month, core)` - the main check. It saves `billing_review_<core>_<month>_<time>.md` and
   three CSVs (sessions with flags, findings, per group) in the report folder (`output\` of the MCP repo).
3. Usage context with `ppms_stats(start, end, by=...)` for the same month:
   - `by="instrument"` and `by="group"` (booked vs used, no-shows, cancellations by lead time, unbooked use);
   - trend: `by="instrument,month"` for the last 3-6 months (start = first day 5 months back).
4. Write the summary for the person (below). Do not paste the full tables; point to the report file.

## Reading the findings
| Check | Severity | What to do |
|---|---|---|
| NO_PRICE_DATA | high | PPMS gave no price through the API: prices could not be checked at all. Say so first. |
| USED_NOT_PRICED | high | Time used, price 0, nothing prepaid. Unbilled unless the group is free (staff, training, collaboration). List per group with hours. |
| NO_GROUP | high | Used/booked with no group (e.g. "Training" bookings): nobody can be billed. |
| NOT_INVOICED | check | Priced, no invoice id. Normal before invoicing; after it, these are missed invoices. |
| USED_ON_CANCELLED | check | Time used on a cancelled session (usually cancelled after the start by staff). Is the used time billed? |
| UNLOCKED_NO_TIME | check | Unlocked but 0 time recorded - tracker or reporting problem. |
| OVERRUN | check | Used > booked + 30 min: check the extra time is billed. |
| CANCELLED_CHARGED | check | Cancellation fee charged - confirm it matches policy. |
| NO_SHOW / LATE_CANCEL | policy | Booked time lost; whether to charge depends on the core's rules. Show hours and price. |
| STAFF_GROUP | info | Staff / maintenance time (groups in `billing.staff_groups`, site.yaml). Report separately so it does not look like lost revenue. |
| STAFF_USER | info | Session of an internal staff member (`billing.staff_users`, site.yaml). Report with STAFF_GROUP as internal time. |
| ORDER_NOT_PRICED | high | Completed service order with price 0. |
| ORDER_NOT_INVOICED | check | Completed, priced order with no invoice. |
| ORDER_CANCELLED_PRICED | check | Cancelled order that still carries a price. |
| FEE | info | Every fee item (service orders whose service name matches `billing.fee_keywords`). |
| FEE_PRICE_VARIES | check | The same fee item charged at different unit prices this month. |
| FEE_WITHOUT_REASON | check | A cancellation / no-show fee for a group with no no-show or late cancellation this month. |
| rate flags (per group table) | check | A group's price per hour differs >20% from the instrument's usual rate: wrong price rule (internal vs external) or a special rate. |

**Fees as a routine.** Fees are charged as service orders, not as sessions. The table "No-shows and late
cancellations: what was charged" shows per group the no-shows and late cancellations (count, hours), what was charged
in the sessions, how many were not charged, and the cancellation / no-show fee orders. Read it against the core's fee
policy: groups with uncharged no-shows and no fee order are the routine gap; a fee order with no matching no-show or
late cancel is the opposite. Order dates: when GetOrderDetails gives no date, orders are assigned to the month by
invoice (open orders are always shown); the report says how many.

Core-wide sections: **unreported** sessions (time never reported), **untracked** use (tracker login not matched to a
user - unbillable until matched), **pending** bookings, **incidents** (downtime: explains low use, and sessions hit by
an incident may need a credit), **instruments with no sessions** (not booked in PPMS or not used), and **invoices**
(invoice amount vs this month's session prices; invoice ids on sessions that are missing from the PPMS invoice list).
A section PPMS refused is listed under "What this review could not check" - always pass that on.

## Summary for the person
1. Headline numbers: sessions, booked h, used h, amount, invoiced / not invoiced, vs the previous month.
2. **Billing gaps** (high, then check), grouped by group with hours and amount; the session list is in the CSV.
3. **Fees**: fee items of the month (total), order gaps, and the routine table - no-shows / late cancellations by
   group against what was charged (session price or fee order).
4. Usage notes: utilisation per instrument, idle instruments, incidents, unbooked use.
5. What could not be checked.
Use group (PI) names as PPMS gives them; do not add e-mail addresses or account numbers (they are hidden on purpose).

## Notes
- `staff_groups` in `config/ppms.yaml` starts empty: ask the person which groups are staff/maintenance time and
  add them there (the server reads the file on every call).
- Months are calendar months; sessions are dated by their start. Data older than 3 days is cached in the data folder.
- First run (usage only) done in October 2026; keep the month's figures in the report, not in this skill.
