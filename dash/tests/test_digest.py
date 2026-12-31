#!/usr/bin/env python3
"""Tests for the optional digest: triggers, 1/hour hard cap, off by default. send is mocked. Run: python3 tests/test_digest.py"""
import _bootstrap  # isolate the host profile/DB before importing the app
import _t
import os, sys, tempfile, json
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
d = tempfile.mkdtemp()
os.environ["CCT_DASH_DIGEST_CFG"] = os.path.join(d, "c.json"); os.environ["CCT_DASH_DIGEST_STATE"] = os.path.join(d, "s.json")
import app
app.DIGEST_CFG, app.DIGEST_STATE = os.environ["CCT_DASH_DIGEST_CFG"], os.environ["CCT_DASH_DIGEST_STATE"]
check = _t.checker("gw", width=74, want_default=False)
NOW = 1_800_000_000.0
def it(kind, age, status="open", name="a", text="t", on="human"): return {"kind": kind, "age_s": age, "status": status, "name": name, "text": text, "on": on, "first_seen": NOW - age}
V = lambda *items: {"items": list(items)}
ON = {"enabled": True, "hard_over": 3, "oldest_q_min": 120}
check("default config is OFF", app.digest_cfg()["enabled"], False)
check("off -> nothing", app.digest_text(V(*[it("hard", 1)] * 9), {**ON, "enabled": False}, NOW, None), None)
check("3 HARD is not over 3", app.digest_text(V(*[it("hard", 1)] * 3), ON, NOW, None), None)
check("4 HARD triggers", "4 HARD blockers" in (app.digest_text(V(*[it("hard", 1)] * 4), ON, NOW, None) or ""), True)
check("a 3h-old question triggers", "oldest question 3h00m" in (app.digest_text(V(it("q", 3 * 3600)), ON, NOW, None) or ""), True)
check("a 1h-old question does not", app.digest_text(V(it("q", 3600)), ON, NOW, None), None)
check("snoozed items do not count", app.digest_text(V(*[it("hard", 1, "snoozed")] * 9, it("q", 9999, "snoozed")), ON, NOW, None), None)
check("within an hour of the last one -> nothing", app.digest_text(V(*[it("hard", 1)] * 9), ON, NOW, NOW - 1800), None)
check("after an hour -> again", app.digest_text(V(*[it("hard", 1)] * 9), ON, NOW, NOW - 3700) is not None, True)
check("text names its origin", app.digest_text(V(*[it("hard", 1)] * 9), ON, NOW, None).startswith("[cct-dash digest]"), True)
json.dump(ON, open(app.DIGEST_CFG, "w"))
sent = []
import time
big = V(*[it("hard", 1)] * 9)
m1 = app.digest_step(big, time.time(), sent.append)
m2 = app.digest_step(big, time.time() + 5, sent.append)
check("digest_step sends once, second call within the hour is capped", (m1 is not None, m2, len(sent)), (True, None, 1))
def boom(m): raise RuntimeError("x")
os.remove(app.DIGEST_STATE)
app.digest_step(big, time.time(), boom)
check("a failed send still starts the hour (cap written first)", app.digest_step(big, time.time() + 5, sent.append), None)
print("FAILED" if check.bad else "all ok", check.bad)
check.finish()