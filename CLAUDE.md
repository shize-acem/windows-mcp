# Rules for agents working in this repo

## The person's real data folder is off limits
`%LOCALAPPDATA%\PersonalPCMCP\` holds the person's real secrets (`secrets\`, e.g. the PPMS API key), operating
mode and auto-approve switch (`state\`), approvals and logs. Only the running MCP server and the Tester write there.
- Never run code that can write to that folder from outside the server: no ad-hoc scripts, test runs, or one-off
  imports of `personal_mcp` that save state, keys, approvals or logs.
- Never read, print, copy or restore anything in `secrets\` (keys, the shared-server token, and the person's
  `site.yaml` with their site settings; the repo has only the blank template `config/site.example.yaml`). If a secret is missing or wrong, tell the person the
  file path and let them paste it.
- Never change the operating mode or the auto-approve switch; those are the person's, set in the Tester.

## Tests
- Run tests ONLY with `.venv\Scripts\python.exe tests\run_offline.py` (it uses a throw-away data folder).
  Not `python -m unittest ...`, not pytest, not single test files run another way.
- Every `tests/test_*.py` starts with the guard that sets `PERSONAL_MCP_DATA` to a temp folder before importing
  `personal_mcp`; new test files must copy it. Tests that need a file at a real-looking path (e.g. the key file)
  patch the path function to a temp file; they never write to it.

Why: on 2026-10-17 a plain `unittest discover` run wrote the test's fake PPMS key over the real key file and
reset the person's operating mode and auto-approve switch.

## Before running anything that touches real data
Read how the project says to do it (README, the script's docstring) before improvising a command. If the
documented way does not work (missing tool, error), stop and ask instead of inventing an alternative.

## Other standing rules
- `config/registry.yaml` is edited only when the person asks for that specific change.
- Site-specific values (URLs, hosts, core ids, folders, names) never go into the repo: they belong in the person's
  `site.yaml` (add a blank field to `config/site.example.yaml` if a new one is needed).
- Commit only when the person asks.
- Skills: edit the master copy in `skills/<name>/SKILL.md`, then run `python -m personal_mcp.skills --install`.
