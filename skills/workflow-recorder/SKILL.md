---
name: workflow-recorder
description: Record a training video of a desktop workflow with the Workflow Recorder through the personal-pc MCP - choose the area (an allowed window, part of it, one control, or a screen with the person's approval), check the preview, start, mark each step, watch live or play back while recording, stop, and hand over the video with captions, timeline and YouTube chapters. Use when the person asks to record, film or make a training/demo video or tutorial of a workflow, to record what the agent does, or to review a recording.
---

# workflow-recorder - training videos recorded by the agent

The Workflow Recorder (`recorder/workflow_recorder.py`, window "Workflow Recorder") records a screen area plus a
timeline: the person's clicks, double-clicks, drags, scrolls and shortcuts (typed text only as "typed N characters"
unless `log_text=True`, which the person must approve), the agent's MCP actions,
approvals and step marks. Saved per session in `<date>_<time>_<name>\`: `.mp4`, `.srt` captions, `.timeline.md`,
`.events.jsonl`, `.chapters.txt`. Default folder: `Videos\Workflow_recordings` in the user's profile.

## Steps
1. `operating_mode` (needs user or supervisor mode), then `recorder_open` (starts the window if needed;
   `show_viewer=True` also opens the live view / playback window for the person).
2. Find the window: `list_windows` (hwnd), and `get_ui_tree` if only a part should be recorded.
3. `recorder_area(area=...)` and LOOK at the preview it returns. Pick the smallest area that shows the workflow:
   - `window:<hwnd>`: the whole app window (most tutorials). L2.
   - `window:<hwnd>:x,y,w,h`: a part, in the same window pixels `get_ui_tree` / `screenshot` print. L2.
   - `element:<hwnd>:<id>`: one pane or dialog with what is inside it. L2.
   - `screen`, `screen:1`, `screen:all`, `rect:x,y,w,h`: only when the workflow spans several windows. L3: the
     person approves (it can show blocked windows); say why you need it.
   Add `margin=8` for breathing room. `front=True` (default) brings the window forward, because the video shows
   whatever is on top. If the window must not move during the recording, place it first with `arrange_window`.
4. `recorder_start(name="<short title>")`. Defaults suit agent runs: no countdown, no dimming, click rings and the
   caption bar on, input and MCP logging on.
5. Do the workflow. Call `recorder_mark(label="<step title>")` at the START of each step; the labels become the
   YouTube chapters and the bold rows of the timeline, so write them as the viewer should read them. Leave about a
   second between actions so the viewer can follow.
6. Check while recording: `recorder_view()` (live), `recorder_view(t=12.5)` (that moment, also while still
   recording), `recorder_events(since=<i>)` for the timeline. `recorder_pause()` / `recorder_pause(resume=True)` to
   leave out waiting or private moments.
7. `recorder_stop()` returns the file paths. Review with `recorder_view(sheet=9)` (9 frames over the whole video)
   and tell the person the folder, the length and the steps.

## Digital twin (after recording)
- Mark steps with clear, repeatable titles (the same title for the same step in every recording): twins match
  steps across recordings by title.
- `twin_list` -> `twin_build(name, recordings=[...])` (L2) with every recording of the same workflow ->
  `twin_show(name)` (summary), `twin_show(name, "sop")`, `twin_show(name, "plan")` (levels, what needs the person),
  `twin_show(name, "skill")` (draft skill: the person reviews it before it becomes a skill).
- After the agent performs the workflow while recording, `twin_check(name, recording)` shows the deviations;
  `twin_simulate(name)` gives the expected time.

## Rules
- Areas follow the MCP privacy rules: windows must be allowed (registry.yaml); screens and free rectangles need the
  person's approval. Never record banking, password or private windows; pause if one would come into view.
- The recorder does not record typed text unless the person approves `recorder_start(log_text=True)`; ask for it
  only when the typed words matter to the tutorial. Never in password fields, and nothing in windows on the
  privacy block list.
- One recording at a time; the person can also use the window's buttons and hotkeys (Ctrl+Alt+P pause/resume,
  Ctrl+Alt+M mark, Ctrl+Alt+S stop). If `recorder_status` shows the person started it, do not stop it unasked.
- The recorder is Windows-only.
