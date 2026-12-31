#!/usr/bin/env python3
"""Fleet-report table ages: roadmap `since` from the journal (state start), lane `since` = last change of its doing-line (survives restart), report's own since wins."""
import _bootstrap  # isolate the host profile/DB before importing the app
import os, sys, tempfile, json, time
t = tempfile.mkdtemp()
os.environ["CCT_DASH_REPORTS"] = t + "/r"; os.environ["CCT_DASH_JOURNAL"] = t + "/j"; os.makedirs(t + "/r")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app
bad = 0
def check(label, got, want):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:70} -> {got!r}" + ("" if ok else f"   expected {want!r}"))
iso = lambda x: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(x))
now = 1_792_000_000
def put(ts, doing, state, extra=None):
    d = {"v": 1, "fleet": "zz", "ts": iso(ts), "roadmap": [{"item": "ship", "state": state, **(extra or {})}], "lanes": [{"lane": "core", "agents": ["a"], "doing": doing}], "needs_human": [{"item": "ask", "why": "w", "blocks": "the release", "task": "approve it"}]}
    json.dump(d, open(t + "/r/zz.json", "w"))
    return app._reports_with_hist(now)["zz"]
r = put(now - 5000, "parser", "active")
check("first sight seeds lane and item since with the report ts", (r["lanes"][0]["since"], r["roadmap"][0]["since"]), (now - 5000, now - 5000))
check("needs_human keeps the additive blocks/task fields", (r["needs_human"][0]["blocks"], r["needs_human"][0]["task"]), ("the release", "approve it"))
r = put(now - 3000, "parser", "active")
check("same doing-line + same state: ages keep running from the first sight", (r["lanes"][0]["since"], r["roadmap"][0]["since"]), (now - 5000, now - 5000))
r = put(now - 1000, "tests", "blocked")
check("a changed doing-line / state restarts its clock", (r["lanes"][0]["since"], r["roadmap"][0]["since"]), (now - 1000, now - 1000))
app._JD.clear(); app._JSEEN.clear()   # a restart: the clocks come back from disk
r = put(now - 500, "tests", "blocked")
check("after a restart the clocks are intact", (r["lanes"][0]["since"], r["roadmap"][0]["since"]), (now - 1000, now - 1000))
r = put(now - 400, "tests", "blocked", {"since": iso(now - 99999)})
check("the report's own since wins", r["roadmap"][0]["since"], now - 99999)
sys.exit(1 if bad else 0)
