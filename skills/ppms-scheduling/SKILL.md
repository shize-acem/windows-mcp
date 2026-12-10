---
name: ppms-scheduling
description: Plan and book PPMS training sessions and watch for sessions that never start, through the personal-pc MCP - read open training requests, find a slot where the instrument, the person's Outlook calendar and the trainee are all free, book it on the PPMS website, add it to Outlook, and run a dry-run no-start check (sessions not unlocked N minutes after their start) with cancellation on the website after the person's OK. Use when the person asks to schedule or book a training, find a training slot, handle a training request, check late or no-show sessions, cancel sessions that did not start, or run/record the PPMS scheduling demo.
---

# ppms-scheduling - training slots and no-start checks (PPMS + Outlook)

Status: v1.3 (2026-11-02; reading training requests added). Demo 1 run end to end on 2026-11-02: a training slot booked for a trainee
and entered in Outlook (after two cancelled tries: one booked under the person's name because "Book a session for"
was skipped, one that clashed with an event the unsynced calendar had not shown). Website cancel and the
Outlook entry are verified. Code: `personal_mcp/ppms_plan.py`, `personal_mcp/outlook_cal.py`, tools in `server.py`.
Local MCP only - separate from any PPMS app on the core's website.

## What does what
| Step | How | Level |
|---|---|---|
| Open training requests | `ppms_training_requests` (API, `mine=false`) | L0 |
| Student's needs and preferred times | read the request form on the PPMS website (see "Read the training request") | L0/L2 |
| Instrument free time | `ppms_free_slots` | L0 |
| Person's calendar | `outlook_busy` (Outlook classic, default calendar, COM) | L0 |
| Combine and rank | `training_slots` | L0 |
| Book | PPMS website in Chrome/Edge via desktop tools | L3 |
| Calendar entry | Outlook window via desktop tools | L3 |
| No-start check | `ppms_late_starts` (dry run, logs to `output\late_starts_log.csv`) | L0 |
| Cancel | PPMS website via desktop tools (the API has no session cancel) | L3 |

The PPMS module is read-only by design (only `Get...` actions); never add `Set...` actions to get around the website.

## Before starting
1. `operating_mode`: booking and cancelling need **supervisor**.
2. **If the Tester's auto-approve switch is on** (replies say `AUTO-APPROVED`), L3 clicks run without asking.
   Then ask the person in chat and wait for an explicit "book" / "cancel" before the final Book / Complete Booking /
   Cancel click. Never treat earlier approvals as covering a new booking or cancel.
3. The person is logged in to PPMS in the browser (`list_windows` shows "PPMS for the <core name> Facility"). Never type
   a password or do the Duo step; ask the person.
4. Outlook classic open on the work profile (its default calendar is the one checked). **Before proposing slots, run `outlook_busy`
   for the period**: 0 appointments for a working week means the calendar is not synced - do NOT propose slots.
   2026-11-02: proposals made while a new profile was still empty picked Thu Nov 5, which clashed with an exam;
   the booking had to be cancelled and moved to Nov 12.

## Read the training request first (what the student needs)
The API (`ppms_training_requests`) gives only id, date, user, form name and type of OPEN requests; the answers are on
the website. Read them before proposing anything (all L0/L2 reading; verified 2026-11-02 on request #6510).
1. Request list: Training (top menu, `trainings/?dat=lm&pf=42`) -> `Button 'View all the training requests'` ->
   `proctrain/?pf=42`: table ID, Date, User, Group, Status (Planned / Successful / Rejected / new), Training type,
   Form title (Spectra Ultra TEM, Helios G4 UX DualBeam System). The ID is the API's `reqId`.
2. One request: the ID link (`proctrain/?pf=42&trainreq=<id>`). Header: made by (user, PI), date, request status
   (Validated by ...), training type, training status (Planned (#<session>)), account number. Then the
   **Form - <instrument>** panel with the questions and answers, and `See <user>'s rights and experience`.
   Read with `find_elements(name_regex=...)` / `read_text`, or a screenshot.
3. Spectra Ultra TEM form questions (2026-11): 1 TEM experience; 2 what they want to do; 3 additional devices
   (special holders, baking, plasma cleaning); 4 how often they will use it; 5 preferred dates/times. Other forms
   (Helios) have their own questions - read whatever is there, do not assume.
4. Summarise for the person in a short table: who (user, PI/group), instrument, experience level -> suggested
   training type (novice / autonomous) and length, purpose -> what to cover (e.g. EDX, EELS, tomography,
   in-situ holder), devices/accessories to prepare (also tick them on the PPMS reservation form), expected use
   frequency, and the time windows. Also check `See <user>'s rights and experience` for rights they already hold on
   other instruments.
5. **Question 5 ("What dates or time do you prefer to do the training?") is the time source** - it is the only
   input for `trainee_windows`; never guess windows from the other answers. Turn it into `trainee_windows`,
   including exclusions: "week of Oct 19-23, anytime except
   Thursday morning (until noon) or Friday afternoon (after 1 pm)" ->
   `"2026-10-19 09:00-17:00; 2026-10-20 09:00-17:00; 2026-10-21 09:00-17:00; 2026-10-22 12:00-17:00;
   2026-10-23 09:00-13:00"`. If a window has passed or is vague, say so and ask the person (not the student).
6. Do not act on the page: `Reject request`, the comment box (`Post comment`, visible to the student, optional
   e-mail) and the training-type edit pencil change the request - only on the person's explicit instruction.
   Do not save screenshots of this page (account number); quote the answers in text instead.

## Demo 1 - training slot
1. `ppms_training_requests`, then read the request as above, or take the windows from the person
   ("Mon, Tue, Thu 9-12").
2. `training_slots(instrument="spectra", start, end, hours=2, trainee_windows="Mon 09:00-12:00; Tue 09:00-12:00;
   Thu 09:00-12:00")` - windows also take dates (`2026-11-05 10:00-15:00`) and `weekdays HH:MM-HH:MM`. Explain why
   other days fell out (`ppms_free_slots` with day_start/day_end of the trainee window shows the instrument side).
3. The person picks a slot.
4. Book on the website:
   - Schedules page -> `[open this system]` link for the instrument (`<your PPMS site>/planning/?item=<system id>&date=YYYY-MM-DD`;
     look up the system id with `ppms_status`, which lists the instruments).
   - Other weeks: `Hyperlink '[next week]'` (aid `dateNavNextWeek`) or open `planning/?item=<system id>&date=YYYY-MM-DD`.
   - Tick the half-hour boxes: CheckBox automation id `check-<D>-<S>`, D = day of the shown week (0 = Monday),
     S = start in 15-minute units (9:00 = 36, 9:30 = 38, ...). Find each with `find_elements(automation_id=
     "check-3-36")` (exact id, no regex). In a narrow window the boxes are also named "9:00am - 9:30am"; in a wide
     window they have no name, so use the id.
   - **Check the boxes in a screenshot, not in the tool's reply.** `set_toggle`'s "is on/off" readback is unreliable
     on this page (2026-11-02: once all four said "off" but were ticked; once 9:00 said "on" but was not). If a box
     stays unticked after a second try, ask the person to tick it by hand.
   - **Choose who the session is for - every time, before Book.** Scroll down to the bar under the calendar (above
     `Book the selected sessions`): radio **Book a session for:** + a user combo box (default = the logged-in person,
     so skipping this books it under the person's own name; it RESETS to the person on every new page/week),
     radio **Organize training**, and **Assisted by:**.
     The combo is a select2 search list: `select_item(<ComboBox>, "<Last First>")` fails but OPENS the list; then
     `find_elements(name_regex="<Last First>")` finds a `ListItem '<Last First>'` (aid `select2-select-user-result-...`)
     -> `click_element` on it. PPMS names are "Last First". `find_elements(name_regex="Book a session for")` must then
     show `DataItem 'Book a session for: <name> ...'`. For a real training choose **Organize training** so PPMS
     records trainer and trainee. Screenshot the bar to confirm the name before booking.
   - Confirm in chat (see auto-approve), then `Book the selected sessions` (aid `planning-book`). Spectra then shows a
     **Reservation form** (accessories: none for a basic training) -> `Complete Booking`.
   - Verify with `ppms_sessions(start=end=<day>, instrument=...)`: the booking must be there, not cancelled.
5. Outlook entry (verified 2026-11-02): the Outlook main window must be open (`list_windows` shows
   "Inbox - ... - Outlook"; a running Outlook with no window cannot be reached - ask the person to open it).
   `send_keys ^+a` -> window "Untitled - Appointment". `set_text` on Edits `Title`, `Start date, combo`
   ("Thu 11/12/2026"), `Start time, combo` ("9:00 AM"), `End date, combo`, `End time, combo` ("11:00 AM"), `Location`.
   - Element ids SHIFT when Outlook shows or hides its info bar ("conflicts with another one on your calendar"):
     re-run `find_elements(control_type="Edit")` after every field.
   - Outlook keeps the old duration when the start changes: set the end time AFTER the start, then read both back.
   - **An info bar "conflicts with another one" means the slot is not free** - stop, check `outlook_busy` for that
     day, and tell the person before saving.
   - Then `Button 'Save && Close'` (name has a doubled &). Re-run `outlook_busy` for the day to confirm.

## Demo 2 - no-start check and cancel
1. The person books a short test session on their own account (or picks a real one with the person's OK).
2. `ppms_late_starts(grace_min=15)` (instrument optional). Sections: WOULD CANCEL, within grace, started, ended.
   Late = start + grace passed, not ended, never unlocked (no real-time start, no time used); late ones are re-read
   with `GetSessionDetails` so a fresh unlock counts. Real example: a 9:00 booking unlocked at 9:42.
3. Repeat every few minutes during the demo (a loop or the person asking); each check is logged.
4. Cancel: follow the **`ppms-cancel-session`** skill (only sessions listed under WOULD CANCEL, only after the
   person says "cancel" in chat; session cell `DataItem '<User> form'` -> `Cancel Session` -> verify).

## Recording for slides
Save a screenshot after each step into a new folder under
`<your report folder>` (site.yaml or ask the person)
(e.g. `Demo_training_slot_<date>\01_...jpg`; the screenshot tool's file is in the tool-results folder; copy with
`cp -n`). Keep the **financial account number** (top of the planning page) and the Session #<id> details out of
saved images. Large windows: `screenshot(window, region="x,y,w,h")` (window pixels, as get_ui_tree prints them) or
`region="element:<id>"` (one control + 12 px margin) crops the picture - e.g. the calendar rows around the slot, or
the "Book a session for" bar. Scroll first (`send_keys {PGUP}/{PGDN}`); a region outside the visible window is
refused. Saved full frames can also be cropped afterwards with PIL into `slide_<name>.jpg`. For video, the person
records with Win+Alt+R (Game Bar) or Win+Shift+R (Snipping Tool); the desktop tools only take stills.

## Afterwards
A demo booking holds real instrument time: ask the person whether to cancel it, and do it on the website.
