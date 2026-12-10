"""Digital twins (twin/) from synthetic Workflow Recorder sessions in a temp folder."""
import os as _os
import tempfile as _tempfile
# Never the real data folder (secrets, approvals): run_offline.py sets a throw-away one; a plain
# "unittest discover" run gets its own here.
_os.environ.setdefault("PERSONAL_MCP_DATA", _tempfile.mkdtemp(prefix="pmcp-test-"))
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from twin import build, export, model  # noqa: E402

SUBMIT = {"type": "Button", "name": "Submit"}


def ev(t, kind, who="you", **kw):
    return {"t": t, "who": who, "kind": kind, "text": kw.pop("text", kind), **kw}


def write_rec(root: Path, name: str, events: list[dict], duration: float) -> Path:
    f = root / name
    f.mkdir(parents=True)
    meta = {"title": name, "started": "2026-12-09 10:00", "duration": duration, "area": "a", "video": f"{name}.mp4",
            "started_by": "person", "mode": "", "clients": []}
    with open(f / f"{name}.events.jsonl", "w", encoding="utf-8") as fh:
        fh.write(json.dumps({"meta": meta}) + "\n")
        for e in events:
            fh.write(json.dumps(e) + "\n")
    return f


def order_events(slow: float = 0.0, skip_review: bool = False, extra: bool = False):
    e = [ev(0.5, "click", app="chrome.exe", x=10, y=10, text="Left click"),     # before the first mark
         ev(1.0, "step", who="step", text="Open the order form"),
         ev(2.0, "click", app="chrome.exe", control={"type": "Hyperlink", "name": "New order"}, x=5, y=5),
         ev(3.0, "step", who="step", text="Fill in the items"),
         ev(4.0, "click", app="chrome.exe", control={"type": "Edit"}, x=50, y=60),
         ev(4.5, "typing", app="chrome.exe", chars=12, text="typed 12 characters"),
         ev(6.0, "shortcut", app="chrome.exe", text="Ctrl+S")]
    t = 8.0 + slow
    if extra:
        e += [ev(t, "step", who="step", text="Chat with a colleague"),
              ev(t + 1, "click", app="Teams.exe", control={"type": "Button", "name": "Reply"})]
        t += 3
    if not skip_review:
        e += [ev(t, "step", who="step", text="Review"),
              ev(t + 1, "scroll", app="chrome.exe", text="Scroll down (3 notches)"),
              ev(t + 2, "drag", app="chrome.exe", x=1, y=1, x2=100, y2=1, text="Left drag")]
        t += 4
    e += [ev(t, "step", who="step", text="3. Submit"),
          ev(t + 1, "click", app="chrome.exe", control=SUBMIT, x=9, y=9),
          ev(t + 2, "mcp", who="agent", text="click_element Button 'Close'", tool="click_element", result="ok",
             control={"type": "Button", "name": "Close"}),
          ev(t + 2.5, "mcp", who="agent", text="refused", tool="click_element", result="refused")]
    return e, t + 4


class TwinTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(tempfile.mkdtemp())
        cls.p = mock.patch.dict(os.environ, {"WORKFLOW_RECORDER_DIR": str(cls.root)})
        cls.p.start()
        for i, kw in enumerate(({}, {"slow": 1.0}, {"skip_review": False})):
            events, dur = order_events(**kw)
            write_rec(cls.root, f"rec{i}", events, dur)

    @classmethod
    def tearDownClass(cls):
        cls.p.stop()

    def recs(self, *names):
        return [model.load_recording(self.root / n) for n in names]

    def test_load_and_segment(self):
        (r,) = self.recs("rec0")
        self.assertEqual([s.title for s in r.steps], ["Start", "Open the order form", "Fill in the items", "Review",
                                                       "3. Submit"])
        submit = r.steps[-1]
        self.assertEqual([a.kind for a in submit.actions], ["click", "mcp"])          # refused call left out
        self.assertEqual(submit.actions[0].describe(), "Click Button 'Submit' in chrome.exe")
        self.assertEqual(model.norm_title("3. Submit"), "submit")
        self.assertEqual(model.norm_title("Step 2) Fill-in the items"), "fill in the items")

    def test_auto_steps_without_marks(self):
        events = [ev(1, "click", app="EXCEL.EXE", control={"type": "Button", "name": "Bold"}),
                  ev(2, "typing", app="EXCEL.EXE", chars=3),
                  ev(3, "click", app="chrome.exe", control={"type": "Button", "name": "Search"}),
                  ev(20, "click", app="chrome.exe", x=1, y=2)]                           # after a long pause
        f = write_rec(Path(tempfile.mkdtemp()), "auto", events, 25)
        r = model.load_recording(f)
        self.assertEqual([s.title for s in r.steps], ["EXCEL.EXE: Button 'Bold'", "chrome.exe: Button 'Search'",
                                                       "chrome.exe"])
        self.assertTrue(all(s.auto for s in r.steps))

    def test_build(self):
        t = build.build(self.recs("rec0", "rec1", "rec2"), "Order chips")
        keys = [s["key"] for s in t["steps"]]
        self.assertEqual(keys, ["start", "open the order form", "fill in the items", "review", "submit"])
        fill = t["steps"][2]
        self.assertEqual(fill["occurrences"], 3)
        self.assertEqual(fill["consistency"], 1.0)
        self.assertEqual(fill["parameters"][0]["chars"], 12)
        self.assertNotIn('"typed":', json.dumps(t))                                      # no typed text by default
        submit = t["steps"][-1]
        self.assertIn({"app": "chrome.exe", "type": "Button", "name": "Submit", "count": 3}, submit["controls"])
        self.assertEqual(t["steps"][3]["duration"]["max"], 4.0)
        self.assertIn({"from": "START", "to": "start", "count": 3}, t["transitions"])
        self.assertIn({"from": "submit", "to": "END", "count": 3}, t["transitions"])

    def test_check(self):
        t = build.build(self.recs("rec0", "rec1", "rec2"), "Order chips")
        same = build.check(t, self.recs("rec0")[0])
        self.assertEqual((same["conformance"], same["issues"]), (1.0, []))
        events, dur = order_events(slow=60, skip_review=True, extra=True)
        events.insert(8, ev(7, "click", app="chrome.exe", control={"type": "Button", "name": "Clear form"}))
        f = write_rec(Path(tempfile.mkdtemp()), "odd", events, dur)
        res = build.check(t, model.load_recording(f))
        kinds = {(i["kind"], i.get("step") or "") for i in res["issues"]}
        self.assertIn(("missing step", "Review"), kinds)
        self.assertIn(("extra step", "Chat with a colleague"), kinds)
        self.assertIn(("new control", "Fill in the items"), kinds)
        self.assertLess(res["conformance"], 1.0)

    def test_simulate(self):
        t = build.build(self.recs("rec0", "rec1", "rec2"), "Order chips")
        a = build.simulate(t, runs=300, seed=1)
        b = build.simulate(t, runs=300, seed=1)
        self.assertEqual(a, b)
        self.assertEqual(a["visits_per_run"]["submit"], 1.0)
        self.assertTrue(a["total_seconds"]["p10"] <= a["total_seconds"]["p50"] <= a["total_seconds"]["p90"])

    def test_plan_and_documents(self):
        t = build.build(self.recs("rec0", "rec1"), "Order chips")
        p = export.plan(t, rate=lambda app, ctype, name: ("L3", "not rated yet") if name == "Submit"
                        else ("L2", "test"))
        calls = {c["do"]: c for s in p["steps"] for c in s["calls"]}
        sub = calls["Click Button 'Submit' in chrome.exe"]
        self.assertEqual((sub["tool"], sub["find"]["name_regex"], sub["level"]), ("click_element", "^Submit$", "L3"))
        self.assertEqual(calls["Press Ctrl+S in chrome.exe"]["keys"], "^s")
        self.assertTrue(calls["Drag from (1, 1) to (100, 1) in chrome.exe"]["manual"])
        self.assertEqual(calls["Click at (10, 10) in chrome.exe"]["tool"], "click_at")
        whys = [n["do"] for n in p["needs_person"]]
        self.assertIn("Click Button 'Submit' in chrome.exe", whys)
        self.assertEqual(export.to_pywinauto("Ctrl+Shift+F4"), "^+{F4}")
        self.assertEqual(export.to_pywinauto("Enter"), "{ENTER}")
        self.assertIsNone(export.to_pywinauto("Win+D"))
        md = export.sop(t)
        self.assertIn("## 5. 3. Submit", md)
        self.assertIn("flowchart TD", md)
        self.assertIn("name: order-chips", export.skill_draft(t, p))

    def test_save_versions_and_load(self):
        twins = Path(tempfile.mkdtemp())
        t = build.build(self.recs("rec0"), "Order chips")
        f1 = export.save(t, twins, frames=False)
        f2 = export.save(t, twins, frames=False)
        self.assertEqual((f1.name, f2.name), ("v001", "v002"))
        self.assertEqual(export.latest(twins, "Order chips"), f2)
        self.assertEqual({x.name for x in f2.iterdir()}, {"twin.json", "sop.md", "process.mmd", "plan.json",
                                                          "SKILL.draft.md"})
        self.assertEqual(export.load_twin(twins, "Order chips")["name"], "Order chips")

    def test_mcp_tools(self):
        from personal_mcp import safety, server
        for n in ("twin_list", "twin_build", "twin_show", "twin_check", "twin_simulate"):
            self.assertIn(n, server.TOOL_NAMES)
            self.assertTrue(safety.tool_level(n), n)
        with mock.patch.object(server.recorder_link, "call", side_effect=RuntimeError("not running")), \
                mock.patch.object(server, "audit"):
            lst = json.loads(server.twin_list())
            self.assertEqual({r["recording"] for r in lst["recordings"]}, {"rec0", "rec1", "rec2"})
            for bad in (r"..\rec0", r"C:\Windows", "rec0/x", "nope"):
                self.assertIn("rror", server.twin_build("x", [bad]))       # refused as an error text
            levels = []
            with mock.patch.object(server, "_act", side_effect=lambda *a, **k: levels.append(a[3].level) or a[4]()):
                out = json.loads(server.twin_build("Order chips", ["rec0", "rec1"]))
                server.twin_build("Order chips", ["rec0"], include_typed=True)
            self.assertEqual(levels, ["L2", "L3"])
            self.assertEqual(len(out["steps"]), 5)
            self.assertIn("Submit", server.twin_show("Order chips", "skill"))
            chk = json.loads(server.twin_check("Order chips", "rec2"))
            self.assertIn("conformance", chk)
            sim = json.loads(server.twin_simulate("Order chips", 50))
            self.assertEqual(sim["runs"], 50)


if __name__ == "__main__":
    unittest.main()
