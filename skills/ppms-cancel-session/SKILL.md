---
name: ppms-cancel-session
description: Cancel a PPMS instrument session on the PPMS website through the personal-pc MCP - find the exact session (by user, instrument, date or session id, or from the no-start check), confirm it with the person, open it on the instrument's planning page, press Cancel Session, and verify through the PPMS API. Use when the person asks to cancel, release or remove a PPMS booking or session, to cancel a session that never started (no-show / not unlocked), or to undo a demo or test booking.
---

# ppms-cancel-session - cancel one PPMS session on the website, verified

Status: v1 (2026-11-02). Verified twice on 2026-11-02 on test sessions.
Related: `ppms-scheduling` (booking, training requests, `ppms_late_starts`).

## Rules
- The PPMS API cannot cancel (the MCP's PPMS module is read-only on purpose); cancelling is done on the website with
  the desktop tools. **The `Cancel Session` button is L3, not L4** (a fixed rule, `supervisor_fixed` in
  `config/safety_rules.yaml`; a Tester rating can't lower it): in supervisor mode it waits for the person's Approve
  (or runs if auto-approve is on). Never add a `Set...` API action to get around this.
- Cancel only a session the person named, or one the no-start check listed AND the person then confirmed.
  Never cancel other users' real sessions on your own judgement.
- **Confirm in chat before the Cancel Session click**, quoting session id, user, instrument, date and time.
  If the Tester's auto-approve switch is on (replies say `AUTO-APPROVED`), this chat confirmation is the only check.
- The session pop-up shows the user's email, phone and account number: do not save that screenshot.
- Removing the matching Outlook entry is a delete (L4, refused): ask the person to delete it by hand. Only that
  Outlook delete is L4; the PPMS cancel itself is L3.

## Steps
1. **Identify the session (read-only).**
   - `ppms_sessions(start=<day>, end=<day>, instrument=<name part>)`: start, user, booked h, used h, cancelled.
   - Or `ppms_late_starts(grace_min=15)` for sessions not unlocked after the grace time (section WOULD CANCEL; it
     gives `session_id`).
   - If the same user has two sessions that day, use the session id (and time) to pick the right one.
2. **Confirm with the person** in chat: "Cancel #<id>: <user>, <instrument>, <date> <start>-<end>?" Wait for "cancel".
3. **Open the instrument's planning page for that week.** `list_windows` -> the Chrome/Edge window
   "PPMS for the <core name> Facility" (the person is logged in; never type a password). Schedules -> `[open this system]`,
   or the URL `<your PPMS site>/planning/?item=<system id>&date=<YYYY-MM-DD>` (look up the system id with
   `ppms_status`, which lists the instruments); `[next week]` /
   `[previous week]` links (aid `dateNavNextWeek`) move between weeks.
4. **Open the session.** `find_elements(name_regex="^<User> form$")` -> `DataItem '<User> form'` with aid
   `s<session id>`; check the aid matches the id from step 1, then `click_element` on it. It works even when the
   cell is scrolled out of view. A pop-up **Session #<id>** opens with System, Period, User, status, booked by, etc.
   Read Period and User from it (`find_elements` or a screenshot you do not save) and check they match step 2.
5. **Cancel.** `find_elements(name_regex="^Cancel Session$")` -> `Button 'Cancel Session'` -> `click_element`.
   (The pop-up's other button, `Close`, leaves without changes.)
6. **Verify.**
   - `ppms_sessions` for the day: the row shows `cancelled = yes`, `cancelled_at` now, `cancelled_by` the person.
     If it is not there yet, wait a few seconds and read again (the API can lag a little behind the page).
   - On the planning page the slot is free again and the calendar's bottom **Cancelled** row shows "- <User>".
7. **Tell the person** what was cancelled (id, user, instrument, time). Whether PPMS e-mails the user about the
   cancellation depends on the core's PPMS settings; it was not checked. If the user should hear why (e.g. a
   no-start cancellation), offer to draft a message for the person to send.

## Ids and names seen on the page (2026-11-02, PPMS release 22071)
| Thing | How to find it |
|---|---|
| Session cell | `DataItem '<Last First> form'`, aid `s<session id>` |
| Pop-up | Window/Text "Session #<id>"; link "Session details page of #<id>" |
| Cancel | `Button 'Cancel Session'` |
| Week navigation | `Hyperlink '[next week]'` (aid `dateNavNextWeek`), `[previous week]`, `[current week]` |
| Cancelled list | bottom row "Cancelled" of the calendar, "- <User>" per cancelled session |

Element ids (paths like 0.1.0...) change after every page update: always `find_elements` again before clicking.
