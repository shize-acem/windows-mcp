"""Self-test through the real MCP protocol (the server is started over stdio, as Claude Code starts it).

    .venv\\Scripts\\python.exe -m tester.selftest

It never acts on your apps: it uses a throw-away data folder (so the operating mode there is observer) and
only checks reads and refusals. Code and safety checks FAIL; things that depend on what is open only WARN or SKIP.
Last line: "N checks, M failed".
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tester.client import MCPClient  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
results: list[tuple[str, str, str]] = []


def check(name: str, ok: bool, detail: str = "", kind: str = "FAIL"):
    results.append(("PASS" if ok else kind, name, detail))
    print(f"{'PASS' if ok else kind:5} {name}" + (f"  - {detail}" if detail and not ok else ""))


def main() -> int:
    tmp = tempfile.mkdtemp(prefix="pmcp-selftest-")
    try:
        r = subprocess.run([sys.executable, str(ROOT / "tests" / "run_offline.py")], capture_output=True, text=True,
                           timeout=300)
        check("offline tests", r.returncode == 0, (r.stderr or r.stdout)[-400:])

        c = MCPClient(env={"PERSONAL_MCP_DATA": tmp})
        c.connect()
        try:
            names = [t.name for t in c.tools]
            check("server starts and lists tools", len(names) >= 20, f"{len(names)} tools")
            no_level = [t.name for t in c.tools if "Safety level: L" not in (t.description or "")
                        and "Safety level: target" not in (t.description or "")]
            check("every tool states its safety level", not no_level, str(no_level))

            om = json.loads(c.call("operating_mode").text)
            check("default mode is observer", om.get("mode") == "observer", str(om))

            apps = json.loads(c.call("list_apps").text)
            check("registry loads", len(apps["apps"]) >= 5, str(len(apps["apps"])))

            wins = json.loads(c.call("list_windows").text)
            allowed = wins["windows"]
            check("blocked windows are not listed", all(w["tier"] != "blocked" for w in allowed))

            import win32gui
            tray = win32gui.FindWindow("Shell_TrayWnd", None)
            if tray:
                res = c.call("screenshot", {"window": str(tray)})
                check("taskbar (explorer, not a folder window) is blocked", res.refused, res.text[:120])
            prog = win32gui.FindWindow("Progman", None)
            if prog:
                res = c.call("get_ui_tree", {"window": str(prog)})
                check("desktop is blocked", res.refused, res.text[:120])

            if allowed:
                w = allowed[0]
                res = c.call("screenshot", {"window": str(w["hwnd"])})
                check("screenshot of an allowed window", bool(res.images), res.text[:120], "WARN")
                res = c.call("get_ui_tree", {"window": str(w["hwnd"]), "max_depth": 3, "max_nodes": 60})
                check("UI tree of an allowed window", res.text.startswith("Window"), res.text[:120], "WARN")
                res = c.call("click_element", {"window": str(w["hwnd"]), "element_id": "0"})
                check("observer mode refuses an action", res.refused, res.text[:160])
                res = c.call("send_keys", {"window": str(w["hwnd"]), "keys": "+{DEL}"})
                check("Shift+Delete is L4 Never", res.refused and "L4" in res.text, res.text[:160])
            else:
                check("allowed window checks", False, "no allowed app is open", "SKIP")

            res = c.call("check_approval", {"token": "deadbeef", "wait_s": 0})
            check("unknown approval token is not accepted", res.text.startswith("ERROR"), res.text[:120])
        finally:
            c.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    failed = sum(1 for r in results if r[0] == "FAIL")
    print(f"{len(results)} checks, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")
    sys.exit(main())
