"""Build a twin from recordings, check a new recording against it, and simulate it.

The twin (a plain dict, saved as twin.json) holds, per step: how often it occurred, its durations, the canonical
action sequence (the occurrence most similar to all others) and its variants, the programs and controls used, and
which recordings it came from; plus the process graph (step -> next step counts, START and END included) and the
parameters (typing slots: where the person types something that differs per run).
"""
from __future__ import annotations

import random
import statistics
import time
from collections import Counter, defaultdict
from difflib import SequenceMatcher

from .model import Action, Recording, norm_title

VERSION = 1


def _sim(a: list[str], b: list[str]) -> float:
    if not a and not b:
        return 1.0
    return SequenceMatcher(None, a, b, autojunk=False).ratio()


def _stats(xs: list[float]) -> dict:
    xs = [round(x, 2) for x in xs]
    if not xs:
        return {}
    return {"mean": round(statistics.fmean(xs), 2), "min": min(xs), "max": max(xs),
            "sd": round(statistics.pstdev(xs), 2) if len(xs) > 1 else 0.0, "samples": xs}


def _act_dict(a: Action, include_typed: bool) -> dict:
    d = {"kind": a.kind, "who": a.who, "app": a.app, "describe": a.describe(), "signature": a.signature()}
    if a.control:
        d["control"] = a.control
    if a.x is not None and not (a.control and a.control.get("name")):
        d["point"] = [a.x, a.y]          # only useful when no control is known
    if a.kind == "mcp":
        d["tool"] = a.tool
    if a.kind in ("shortcut", "key", "scroll"):
        d["keys"] = a.text
    if a.kind == "typing":
        d["chars"] = a.chars
        if include_typed and a.typed:
            d["typed"] = a.typed
        d["describe"] = f"Type {a.chars} characters" + (f" in {a.app}" if a.app else "") \
            if not (include_typed and a.typed) else d["describe"]
    return d


def build(recordings: list[Recording], name: str, include_typed: bool = False) -> dict:
    """The twin of one workflow from one or more recordings of it."""
    if not recordings:
        raise ValueError("no recordings")
    occ: dict[str, list[tuple[Recording, int]]] = defaultdict(list)   # norm title -> (recording, step index)
    titles: dict[str, Counter] = defaultdict(Counter)
    order: dict[str, list[int]] = defaultdict(list)
    trans: Counter = Counter()
    for r in recordings:
        prev = "START"
        for i, s in enumerate(r.steps):
            k = norm_title(s.title) or f"step {i + 1}"
            occ[k].append((r, i))
            titles[k][s.title] += 1
            order[k].append(i)
            trans[(prev, k)] += 1
            prev = k
        trans[(prev, "END")] += 1
    steps = []
    for k, items in occ.items():
        seqs = [[a.signature() for a in r.steps[i].actions] for r, i in items]
        best = max(range(len(items)), key=lambda j: sum(_sim(seqs[j], s) for s in seqs))
        r0, i0 = items[best]
        canon = r0.steps[i0]
        variants = Counter(tuple(s) for s in seqs)
        controls = Counter()
        for r, i in items:
            for a in r.steps[i].actions:
                if a.control and a.control.get("name"):
                    controls[(a.app, a.control.get("type", ""), a.control["name"])] += 1
        steps.append({
            "key": k, "title": titles[k].most_common(1)[0][0], "occurrences": len(items),
            "in_recordings": sorted({r.name for r, _ in items}),
            "position": round(statistics.fmean(order[k]), 2),
            "duration": _stats([r.steps[i].duration for r, i in items]),
            "apps": sorted({app for r, i in items for app in r.steps[i].apps}),
            "auto": canon.auto,
            "actions": [_act_dict(a, include_typed) for a in canon.actions],
            "canonical_from": {"recording": r0.name, "t": round(canon.t0, 2)},
            "variants": len(variants),
            "consistency": round(statistics.fmean(_sim(seqs[best], s) for s in seqs), 2),
            "controls": [{"app": a, "type": t, "name": n, "count": c} for (a, t, n), c in controls.most_common()],
            "parameters": [{"slot": f"{k.replace(' ', '_')}_input_{j + 1}", "app": a.app, "chars": a.chars}
                           for j, a in enumerate(x for x in canon.actions if x.kind == "typing")],
        })
    steps.sort(key=lambda s: (s["position"], -s["occurrences"]))
    return {
        "twin_version": VERSION, "name": name, "built": time.strftime("%Y-%m-%d %H:%M"),
        "recordings": [{"name": r.name, "folder": r.folder, "duration": round(r.duration, 1),
                        "started": r.meta.get("started", ""), "started_by": r.meta.get("started_by", ""),
                        "steps": len(r.steps), "video": r.video} for r in recordings],
        "duration": _stats([r.duration for r in recordings]),
        "steps": steps,
        "transitions": [{"from": a, "to": b, "count": c} for (a, b), c in sorted(trans.items(), key=lambda x: -x[1])],
        "typed_text_included": include_typed,
    }


# ------------------------------------------------------------------ conformance
def check(twin: dict, rec: Recording) -> dict:
    """How a new recording differs from the twin: missing / extra / reordered steps, slow steps, steps done
    differently, and controls the twin has never seen."""
    expected = [s["key"] for s in twin["steps"]]
    by_key = {s["key"]: s for s in twin["steps"]}
    got = [norm_title(s.title) or f"step {i + 1}" for i, s in enumerate(rec.steps)]
    issues = []
    sm = SequenceMatcher(None, expected, got, autojunk=False)
    for op, i1, i2, j1, j2 in sm.get_opcodes():
        if op == "delete":
            issues += [{"kind": "missing step", "step": by_key[k]["title"]} for k in expected[i1:i2]]
        elif op == "insert":
            issues += [{"kind": "extra step" if k not in by_key else "step out of order", "step": rec.steps[j].title}
                       for j, k in zip(range(j1, j2), got[j1:j2])]
        elif op == "replace":
            for k in expected[i1:i2]:
                if k not in got:
                    issues.append({"kind": "missing step", "step": by_key[k]["title"]})
            for j, k in zip(range(j1, j2), got[j1:j2]):
                issues.append({"kind": "step out of order" if k in by_key else "extra step", "step": rec.steps[j].title})
    known = {(c["app"], c["type"], c["name"]) for s in twin["steps"] for c in s["controls"]}
    for s, k in zip(rec.steps, got):
        ref = by_key.get(k)
        if not ref:
            continue
        d = ref["duration"]
        limit = max(d.get("max", 0) * 1.5, d.get("mean", 0) + 2 * d.get("sd", 0), d.get("mean", 0) + 10)
        if s.duration > limit:
            issues.append({"kind": "slow step", "step": s.title, "seconds": round(s.duration, 1),
                           "usual": d.get("mean")})
        sim = _sim([a["signature"] for a in ref["actions"]], [a.signature() for a in s.actions])
        if sim < 0.5 and ref["consistency"] >= 0.6:
            issues.append({"kind": "done differently", "step": s.title, "similarity": round(sim, 2)})
        for a in s.actions:
            if a.control and a.control.get("name") and (a.app, a.control.get("type", ""), a.control["name"]) not in known:
                issues.append({"kind": "new control", "step": s.title, "control": a.target, "app": a.app})
    conform = 1.0 - min(1.0, sum(1 for i in issues if i["kind"] != "new control") / max(1, len(expected)))
    return {"recording": rec.name, "twin": twin["name"], "conformance": round(conform, 2),
            "duration": round(rec.duration, 1), "usual_duration": twin["duration"].get("mean"), "issues": issues}


# ------------------------------------------------------------------ simulation
def simulate(twin: dict, runs: int = 1000, seed: int | None = None, max_steps: int = 200) -> dict:
    """Monte Carlo of the whole workflow: walk the process graph from START to END (next step drawn by the observed
    transition counts) and draw each step's duration from its observed samples (with a little jitter). Returns
    the distribution of the total time and how often each step is visited."""
    rnd = random.Random(seed)
    nxt: dict[str, list[tuple[str, int]]] = defaultdict(list)
    for t in twin["transitions"]:
        nxt[t["from"]].append((t["to"], t["count"]))
    samples = {s["key"]: s["duration"].get("samples") or [0.0] for s in twin["steps"]}
    totals, visits = [], Counter()
    for _ in range(max(1, runs)):
        cur, total = "START", 0.0
        for _n in range(max_steps):
            opts = nxt.get(cur)
            if not opts:
                break
            cur = rnd.choices([o for o, _ in opts], weights=[w for _, w in opts])[0]
            if cur == "END":
                break
            visits[cur] += 1
            total += max(0.0, rnd.choice(samples.get(cur, [0.0])) * rnd.uniform(0.9, 1.1))
        totals.append(total)
    totals.sort()

    def pct(p):
        return round(totals[min(len(totals) - 1, int(p * len(totals)))], 1)
    return {"runs": len(totals), "total_seconds": {"p10": pct(0.1), "p50": pct(0.5), "p90": pct(0.9),
                                                    "mean": round(statistics.fmean(totals), 1)},
            "visits_per_run": {k: round(v / len(totals), 2) for k, v in visits.most_common()}}
