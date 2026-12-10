# PersonalPCMCP for Windows

An MCP server that lets an AI agent (Claude Code, Claude Desktop, Codex) see and operate desktop apps on a Windows PC
when an app has no direct connection to the agent: Word, Excel, PowerPoint, Outlook, Edge/Chrome and File Explorer.
It is built for **data safety first**.
(This is the Windows edition; the macOS edition is a separate project.)

## Start (one double-click)

`Start-PersonalPC.bat` starts everything: the shared MCP server (in its own minimized window) and the Tester (the
control panel). If the server is already running, only the Tester opens. Closing the server window stops the server.
First-time setup: see *Use* and *Several clients at once* below.

## Safety levels

| Level | Name | What | Runs |
|---|---|---|---|
| L0 | Observer | list windows, UI tree, screenshot of one allowed window, read text | always |
| L1 | Viewer | open/close menus and drop-downs, switch tabs, arrange windows | always |
| L2 | User | everyday edits you can undo: ordinary buttons, typing, selecting | user and supervisor mode |
| L3 | Supervisor | save, send, move/rename, settings, downloads, dialog OK | supervisor mode, **each one approved by you in the Tester** |
| L4 | Never | delete, discard / don't save, overwrite, empty bin, uninstall, payments, passwords | never: you do these by hand |

A control's level (first match wins): L4 `never` rule -> the level **you** set (Tester) -> L3 `supervisor`
rule -> its control type -> not rated yet = L3. Rules: `config/safety_rules.yaml`; your levels:
`config/control_levels.yaml`; tool levels: `config/tool_safety.yaml`.

**Rating many controls at once (control catalogue, `personal_mcp/catalog.py`):** every control nobody has rated
needs your approval each time. To grow the rated set faster, the MCP collects the commands it meets (buttons, menu
items, check boxes... from every UI tree it reads, `scan_controls` (L0: a whole window in one fast UI Automation
call), the Tester's **Scan open windows** button, and the controls you click while the Workflow Recorder runs are
named in its timeline) and counts how often the agent *wanted* an unrated one. The Tester's **Controls** tab lists
them under *Discovered*, most wanted first, with a suggested level (L1 for view-only commands like Zoom or a
top-level menu, L2 for undoable edits like Bold or Undo, or the level you gave the same control in another app).
Select several and **Accept suggestions** or **Set L1/L2/L3**. Only you set levels; the agent can't. L4 rules still
win. Only command names are stored (no list items, document text, file names, e-mail addresses, window titles or
values), in `%LOCALAPPDATA%\PersonalPCMCP\catalog\controls.json`.

## Operating mode (only you set it, in the Tester; it ends by itself, max 8 h for user, 48 h for supervisor)

- **observer** (default): look only (L0-L1)
- **user**: L2 runs; L3 is refused
- **supervisor**: L2 runs; each L3 action waits for your Approve in the Tester
- **STOP all actions** button: Claude can only look at once, waiting requests are withdrawn and auto-approve goes
  off. The same button then reads **Allow actions again** (the mode stays look-only until you pick one)
- **Mode** list with an **hours** box next to it: pick a mode to switch for that many hours (Enter in the box re-applies)
- **Restart MCP** button: ends the running MCP server(s) (after a code change); then `/mcp` > Reconnect in Claude
  Code starts it again. Edits to `config/registry.yaml` need no restart: they count from the next tool call
- **One server at a time**: in the default stdio mode each client starts its own server, so a second Claude Code
  window gets "already running" (its /mcp shows the server as failed); a server whose Claude Code has closed is
  replaced automatically. To use **several clients at once** (Claude Code CLI and desktop, Claude Desktop,
  ChatGPT/Codex), run the shared server instead (below); it takes the same one-server lock, so stdio and shared
  never run together

## Data safety

- Only programs in `config/registry.yaml` can be seen at all. Explorer: folder windows only (not the desktop,
  taskbar, or its delete/replace dialogs). Windows whose title matches `block_titles` (banking, password
  managers, InPrivate/incognito, health portals) are blocked in every app.
- No file reading or writing: the agent works only through app windows; it can't read, write or delete files
  directly. It can *find* files (`file_search`, below): names, dates and short snippets from the FileFinder index,
  opened read-only, with files that may hold secrets left out.
- Sending (e-mail, chat, web forms in Chrome/Edge, posts, bookings) is always L3 and never auto-approved, and a
  loop guard refuses more than 3 sends in 10 minutes or 20 a day, two sends less than 30 s apart, the same send
  twice within an hour, and any L3 action repeated more than 3 times in 10 minutes (`outbound` in
  `config/safety_rules.yaml`). Past a limit the person sends by hand.
- Password fields are never read or typed into. `set_text` won't replace documents or long existing text.
- Screenshots are of one allowed window only (never the whole screen). The live mirror keeps pictures in memory.
- Everything the MCP writes (mode, approvals, audit log) is in `%LOCALAPPDATA%\PersonalPCMCP`, outside this repo,
  readable only by your Windows account. The audit log records actions, not content (typed text = its length).
- The MCP can never see or click the Tester (its own process), so the agent can't approve its own requests.

**Limit:** these rules protect against mistakes made *through this MCP*. An agent that also has shell or file
tools on this PC can go around any MCP. For agents connected to this MCP, don't also give them shell/file-write
access to your data (in Claude Code: deny rules, or use Claude Desktop with only this MCP).

## Use

```
Start-Tester.bat                                   the control panel (keep it open while an agent works)
.venv\Scripts\python.exe -m tester.selftest       self-test through the real MCP protocol
.venv\Scripts\python.exe tests\run_offline.py     offline tests
Build-FileIndex.bat                                build / refresh the file-search index (run once, again when you like)
Start-FileFinder.bat                               file search window
```

Register with Claude Code (all projects):

```
claude mcp add personal-pc --scope user -e PYTHONPATH="<repo folder>" -- "<repo folder>\.venv\Scripts\python.exe" -m personal_mcp.server
```

### Several clients at once (shared server, localhost only)

`Start-SharedMCP.bat` (= `.venv\Scripts\python.exe -m personal_mcp.server --http [--port 8765]`) runs ONE server on
`http://127.0.0.1:8765/mcp` that all clients share. It listens on 127.0.0.1 only (there is no option for other
addresses), refuses requests whose Host/Origin is not localhost, and needs a token on every request
(`Authorization: Bearer <token>`, wrong or missing = HTTP 401). Keep its window open; closing it stops the server.
While it runs, stdio servers can't start (and the other way round).

1. **Create the token once** (PowerShell; nobody else, agents included, needs to see it):

   ```
   New-Item -ItemType Directory -Force "$env:LOCALAPPDATA\PersonalPCMCP\secrets" | Out-Null; $b = New-Object byte[] 32; [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($b); -join ($b | ForEach-Object { $_.ToString('x2') }) | Set-Content -Encoding ascii "$env:LOCALAPPDATA\PersonalPCMCP\secrets\mcp_http_token.txt"
   ```

   Without this file the shared server refuses to start and prints the file path and this line. After replacing
   the token, restart the shared server and update the clients that hold a copy (Claude Code CLI below).
2. **Start** `Start-SharedMCP.bat`.
3. **Connect the clients** (remove an old stdio registration first: `claude mcp remove personal-pc --scope user`):
   - **Claude Code CLI / desktop app, over HTTP** (you paste the token yourself; Claude Code keeps it in its config):

     ```
     claude mcp add --transport http personal-pc http://127.0.0.1:8765/mcp --header "Authorization: Bearer <token>" --scope user
     ```

     Show the token to copy it: `Get-Content "$env:LOCALAPPDATA\PersonalPCMCP\secrets\mcp_http_token.txt"`.
     Or use the bridge (below) so the token never leaves the secrets file:
     `claude mcp add personal-pc --scope user -e PYTHONPATH="<repo folder>" -- "<repo folder>\.venv\Scripts\python.exe" -m personal_mcp.bridge`
   - **Claude Desktop** (`%APPDATA%\Claude\claude_desktop_config.json`), through the stdio bridge, which reads the
     token from the secrets file itself:

     ```json
     {
       "mcpServers": {
         "personal-pc": {
           "command": "<repo folder>\\.venv\\Scripts\\python.exe",
           "args": ["-m", "personal_mcp.bridge"],
           "env": {"PYTHONPATH": "<repo folder>"}
         }
       }
     }
     ```
   - **ChatGPT / Codex** (desktop app or CLI, `%USERPROFILE%\.codex\config.toml`), the same bridge:

     ```toml
     [mcp_servers.personal-pc]
     command = '<repo folder>\.venv\Scripts\python.exe'
     args = ["-m", "personal_mcp.bridge"]
     env = { PYTHONPATH = '<repo folder>' }
     ```

     ChatGPT's own app connectors (chatgpt.com, "Developer mode") need a public HTTPS address; that is out of scope
     here (localhost only).

The bridge (`python -m personal_mcp.bridge [--port 8765]`) never starts the server: if the shared server is not
running it says so and exits, and the client shows the server as failed; start `Start-SharedMCP.bat` and reconnect.

**Who did what:** the audit log names the client of every call (its MCP name and version and the first characters of
its session id), and each approval request in the Tester starts with it, e.g. "Claude Code 2.1.3 [3f9a01bc] asked:
Press Button 'Send' ...". A request can be checked or withdrawn only by the client that made it.

**One client controls the desktop:** clicks, typing, keys, menus and window layout (`click_element`, `set_toggle`,
`select_item`, `set_text`, `type_text`, `send_keys`, `click_at`, `reveal`, `hide_popups`, `arrange_window`) belong to
the first client that uses one; the others are told "desktop control is in use by ..." until that client has not
acted for 5 minutes (`LEASE_IDLE_S` in `personal_mcp/caller.py`) or disconnects. Reading windows (list, screenshot, UI
tree, text), Zotero, PPMS and the cluster are shared (cluster commands already run one at a time).

Set up the environment: `uv venv --python 3.12 .venv` then `uv pip install --python .venv -r requirements.txt`.

### Your site settings (site.yaml, outside the repo)

Everything specific to your site (PPMS address and core ids, your cluster's Bitvise profile and folders, Zotero
folders) is in your own file `%LOCALAPPDATA%\PersonalPCMCP\secrets\site.yaml`, never in git. Copy
`config/site.example.yaml` there and fill in what you use. Its `ppms:`, `cluster:` and `zotero:` sections are merged
over `config/ppms.yaml`, `cluster.yaml` and `zotero.yaml`; changes count from the next tool call. Safety settings
(`registry.yaml`, `safety_rules.yaml`, `tool_safety.yaml`) can't be changed from it. Keys never go in it: they stay in
`secrets\personal_mcp_key.txt`.

### Skills (kept in this repo, so they move to another computer with git)

`skills/<name>/SKILL.md` is the master copy of each agent skill (e.g. `zotero`, working in the Zotero library
together with the person; the `ppms-*` skills). The MCP serves them (`list_skills`, `get_skill`, and one MCP prompt per skill). On a new
computer, after cloning: `.venv\Scripts\python.exe -m personal_mcp.skills --install` copies them to
`%USERPROFILE%\.claude\skills\` so Claude Code offers them as `/<name>` (a different existing copy is kept as `.bak-<time>`).
Edit the repo copy, then run the install again.

### PPMS statistics (Stratocore PPMS, read-only)

`ppms_status`, `ppms_sessions`, `ppms_stats` (L0) read the PPMS API2 of the site in `site.yaml`
(`ppms: base_url`, `core_id`) with your core's API key. The key is one line in `%LOCALAPPDATA%\PersonalPCMCP\secrets\personal_mcp_key.txt`
(`PPMS_API_KEY=...` as in the .env file also works); it is never shown or logged. Only the `Get...` actions listed
in `config/ppms.yaml` can be called, so booking, cancelling or editing sessions is impossible. Contact and account
fields are dropped. Sessions come from `GetSessionsList` (per instrument and day, cancelled ones included) and
`GetSessionDetails` (booked/cancelled dates, group); days and sessions older than 3 days are cached in
`%LOCALAPPDATA%\PersonalPCMCP\ppms_cache`. CSV tables (with user names) go to `output\` in the repo
(`report_dir` in `config/ppms.yaml`; the folder is git-ignored).

Other cores (`ppms: cores:` in `site.yaml`, e.g. `second`): every tool takes `core="second"` (empty = the default
core). Each core has its own line in the same secrets file (its `key_name`, e.g. `PPMS_API_KEY_SECOND=...`), is sent
only with its own `core_id`, and has its own cache (`ppms_cache\second`). While a core's `core_id` is `null`, only `GetCoresList` is called for it
(`ppms_status(core=...)` lists the cores its key sees, to find the id).

Training planning and late starts (L0, `personal_mcp/ppms_plan.py`, `outlook_cal.py`; local only, separate from the
website's PPMS app): `ppms_training_requests` (open requests; the form answers are not in the API),
`ppms_free_slots` (open instrument time in working hours), `outlook_busy` (the person's Outlook classic calendar via
COM, read-only), `training_slots` (instrument free + Outlook free + the trainee's windows such as
`"Tue 13:00-17:00; 2026-11-05 10:00-15:00"`), and `ppms_late_starts` (today's bookings not unlocked `grace_min`
after their start: a dry run, logged to `output\late_starts_log.csv`). None of them books or cancels: the API has no
session cancel, so booking and cancelling are done on the PPMS website (desktop tools, L3, approved by the person).

Monthly billing review (L0, `personal_mcp/ppms_billing.py`, skill `ppms-monthly-review`): `ppms_billing_review(month)`
checks every session of a month for billing gaps (used but not priced, no group, not invoiced, time used on cancelled
sessions, unlocked without time, overruns, charged cancellations, no-shows / late cancellations, staff groups from
`ppms: billing: staff_groups` in `site.yaml`), compares hourly rates between groups, lists unreported / untracked /
pending sessions, incidents, idle instruments and invoices (`GetPPMSTrackedInvoices`) against the month's session
prices, and service orders / fees (`GetOrdersList`, `GetOrderDetails`, `GetPPMScoreservices`: fee items, orders not
priced or not invoiced, no-shows and late cancellations per group against the fees charged). Session details are
always fetched fresh for billing (prices and invoice ids change after a session is cached). Lists PPMS refuses are
reported as "could not check". Report (Markdown) and CSVs go to `output\`.

### Workflow Recorder (training videos; run by the person, not an MCP tool)

`Start-WorkflowRecorder.bat` opens a small top-most window: **Select region** (drag; Esc cancels; default = main
screen), **Start**, **Pause/Resume**, **Mark step**, **Stop**, a **Name** for the recording, an optional **Next step**
label and **Folder...**. ffmpeg (on PATH) records the area with gdigrab at 15 fps; pauses split the recording into pieces
that Stop joins into one H.264 MP4 (PowerPoint and YouTube play it). Hotkeys while recording: **Ctrl+Alt+P**
pause/resume, **Ctrl+Alt+M** mark a step, **Ctrl+Alt+S** stop and save (caught by the recorder only while recording).

Besides the picture it records a timeline, and each session gets its own folder `<date>_<time>_<name>\`:
`<name>.mp4`, `<name>.srt` (captions for VLC / YouTube), `<name>.timeline.md` (readable table with the MCP mode and
a summary), `<name>.events.jsonl` (for tools) and `<name>.chapters.txt` (YouTube chapters, when steps were marked).
- **Your input:** mouse clicks, double-clicks, drags (from -> to) and wheel scrolls (direction, notches), with the
  point and program, and keys: shortcuts (Ctrl/Alt/Win + key) and named keys (Enter, Esc, Tab, arrows, F-keys).
  Typed text is only counted ("typed N characters") unless you tick **Log typed text** (off by default; an agent
  asking for it with `recorder_start(log_text=True)` needs your approval, L3). Even then nothing is kept in a
  password field. In windows whose title is on
  `block_titles` (registry.yaml) nothing is recorded. The input hooks exist only while a recording runs.
- **The MCP agent:** new lines of the server's audit log (tool calls, refusals, approvals, mode changes) and the operating
  mode. Clicks the MCP sends itself are marked "agent" (via `state\mcp_input.json`). The recorder only READS the data
  folder; it never writes there.
- **Overlays in the video** (checkboxes): a ring where a click lands (red you, blue agent) and a caption bar with the
  latest key, agent action and step. The red frame and dark veil outside the area, the countdown and the recorder
  window itself are not in the video.

**Viewer** (button, or `recorder_open(show_viewer=True)`): a live view of exactly what is recorded and playback of
the recording so far *while it keeps recording* (Play / Pause, -10 s / +10 s, a scrubber, Live), with the captions of
the moment and the event list (double-click an event to jump there). After Stop it plays the saved video; **Open...**
plays an earlier one with its timeline. The viewer is hidden from the video. Pieces are MPEG-TS while recording
(playable as they grow); Stop joins them into the MP4.

**For AI agents (MCP tools; skill `workflow-recorder`):** the recorder listens on 127.0.0.1 with a token in
`%LOCALAPPDATA%\WorkflowRecorder\control.json`. `recorder_open` (L2) starts it; `recorder_area` chooses the area and
returns a preview picture: `window:<hwnd>` (L2), `window:<hwnd>:x,y,w,h` in window pixels (L2), `element:<hwnd>:<id>`
(L2), `screen[:n|:all]` or `rect:x,y,w,h` (L3, the person approves: they can show blocked windows); `recorder_start`
(L2; L3 if no area was chosen), `recorder_mark` / `recorder_pause` (L1), `recorder_stop` (L2, returns the files),
`recorder_view` (L0: live, the frame at t s also during recording, or `sheet=N` frames over the whole recording),
`recorder_events` and `recorder_status` (L0). The recorder's own tool calls are not repeated in its captions.

Clicks also name the control under the pointer when it is a command (e.g. "Left click on Button 'Submit'"; only
its type for list items, documents and fields, nothing for password fields), and the agent's actions carry the
control they targeted: the digital twin (below) builds on this.

Default folder: `Videos\Workflow_recordings`. Everything visible inside the area is recorded: keep account numbers and personal details
out of it.

### FileFinder (file search for you and the agent)

`Start-FileFinder.bat` opens the search window: file and folder names (instant substring search) and the text inside
Word, PowerPoint, Excel, PDF, text, code and notebook files. Syntax: `yale talk` (all words), `"exact phrase"`,
`-word`, `ext:pptx,pdf`, `path:2023`, `folder:` / `file:`. Code: `filefinder\`; command line:
`.venv\Scripts\python.exe -m filefinder search|index|stats|watch`.

The index is a **cache you build**: run `Build-FileIndex.bat` once (the first run reads every indexed folder and
takes a while), and again whenever you want new files to be findable; a refresh reads only new or changed files.
Nothing re-indexes on its own: the search window and the agent only read the cache, and the agent can't start
indexing (when its results are more than a week old it tells you to run the bat).

- **Index and settings** live in `%LOCALAPPDATA%\FileFinder\` (`index.db`, `config.json`: `roots` = indexed folders,
  exclusions, size limits), outside the repo because the index holds names and text of your files.
- **Optional live updates:** `"watch": true` in `config.json` makes the search window start a background service
  (`python -m filefinder watch`, one at a time) that applies new, changed, renamed and deleted files within seconds
  and fully refreshes the index when it is older than `auto_update_minutes`. Off by default.
- **Privacy:** the text inside files that may hold secrets is never read (names with password, secret, credentials,
  recovery/backup codes, API key, private key, wallet...; plain-text files named key/token/pwd; `.env`, `.pem`,
  `.pfx`, `.kdbx`, SSH keys; anything in `secrets`, `.ssh`, `.gnupg`, `.aws` or `PersonalPCMCP` folders; rules in
  `filefinder/privacy.py`). Text stored for such files before is dropped at the next refresh.

For the agent (L0 unless noted): `file_search(query, mode=both|names|content, limit)` returns paths, dates, sizes
and short snippets; secret-looking files and paths matching `block_titles` are left out, and values after
"password:", "api_key=" and long key-like strings in snippets read `[hidden]`. `file_index_status` (size, when
it was built); `file_show_in_folder(path)` (L2, an Explorer window with an indexed
file selected; then the usual window tools). No tool opens, reads or changes a file.

### Digital twins of workflows (`twin/`, from the recordings)

A twin is a model of one workflow built from one or more recordings of it (more recordings = better twin):
its steps (your step marks; without marks, cut at program changes and pauses), each step's typical action sequence
and its variants, timings (mean / min / max), the process graph (which step follows which, how often), the
programs and controls used, and *parameters* (where something is typed that differs per run; typed text itself is
only included if it was logged and you approve). Each build is a new version in
`Videos\Workflow_recordings\_twins\<name>\vNNN\`:

- `twin.json` the model; `sop.md` a procedure with a picture of each step (from the video); `process.mmd` the
  process graph (Mermaid);
- `plan.json` a replay plan for this MCP: each action as a tool call (`click_element` with the control to find,
  `send_keys`, `type_text`...) with the level it has *now*, and a list of what needs you (L3 approvals, drags,
  clicks without a known control, L4);
- `SKILL.draft.md` a draft agent skill for the workflow (review it, then copy it to `skills/<name>/SKILL.md`).

Uses: write SOPs and training material; turn a demonstrated workflow into an agent skill; **check** a new run
(yours or the agent's) against the twin (missing / extra / reordered / slow steps, steps done differently, new
controls, a conformance score); **simulate** the workflow (expected total time p10 / p50 / p90). MCP tools:
`twin_list`, `twin_show`, `twin_check`, `twin_simulate` (L0), `twin_build` (L2; L3 with typed text). They only
read recordings in the recorder's folders (by name) and only write new twin folders. Command line:
`.venv\Scripts\python.exe -m twin build|check|simulate|list`.

### Zotero (the person's library, shared with the agent)

Reads (`zotero_search`, `zotero_item`, `zotero_collections`, `zotero_fulltext`, `zotero_cite`, L0) use Zotero's local
API on this PC: Zotero must be running with Settings > Advanced > "Allow other applications on this computer to
communicate with Zotero" on. Full text comes from Zotero's own index (`storage\<key>\.zotero-ft-cache`). Writes use
the zotero.org web API with a key (personal library: library, notes, write access) on the line `ZOTERO_API_KEY=<key>`
in `%LOCALAPPDATA%\PersonalPCMCP\secrets\personal_mcp_key.txt` (shared with the PPMS key; each reader takes only its own
line, a bare line is the PPMS key). Adds are L2 (`zotero_add` by DOI/arXiv/ISBN, `zotero_add_item`, `zotero_add_note`,
`zotero_add_tags`, `zotero_create_collection`); changing existing items is L3 (`zotero_file_items`,
`zotero_update_item`, `zotero_attach_file`); `zotero_open` (L1) shows an item in the Zotero window. Nothing can be
deleted or trashed (no DELETE request; `deleted` is a protected field). Everything the agent adds is tagged
`mcp-added` and, without a collection, goes to `MCP inbox` for the person to review. Settings: `config/zotero.yaml` (your folders: `zotero:` in `site.yaml`).

## Roadmap

1. **Core (done):** levels, modes, approvals, read/view/act tools, Tester with live mirror, tests.
2. **Recording and learning:** usage recorder in its own process (done: Workflow Recorder, typed text only when
   you switch it on), learned control catalogue with suggested levels to review in the Controls tab (done),
   digital twins of recorded workflows (done: model, SOP, replay plan, draft skill, conformance, simulation).
   Still open: twins that merge recordings without step marks by aligning their actions.
3. **Network and extras:** shared localhost HTTP server with token, client names in log and approvals, and one
   desktop controller at a time (done); still open: access from other machines (HTTPS, client allow-list), dialog
   watcher, patch system.
