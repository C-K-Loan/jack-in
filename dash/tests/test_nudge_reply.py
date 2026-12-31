#!/usr/bin/env python3
"""An agent that had only ANSWERED a harness YO check must not be nudged again: the "Status is stale" nudge asks again only when the agent did real work since the last
ask. Its answer to a nudge, the harness's own traffic and the answers to that are not activity (the row's work_ts clock). Nudge -> answer -> nothing else: the next window sends no nudge; work after it: it does."""
import _bootstrap  # isolate the host profile/DB before importing the app
import json, os, sys, tempfile, time
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__))); sys.path.insert(0, HERE)
import app
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:100} -> {got!r}"[:260] + ("" if ok else f"   expected {want!r}"))
T = tempfile.mkdtemp(); app.NUDGE_LOG = T + "/n.jsonl"; app.REPORT_DIR = T + "/r"; os.makedirs(app.REPORT_DIR)
NOW = 1_800_000_000.0; W = app.NUDGE_WIN_S
json.dump({"v": 1, "fleet": "g", "manager": "delta-master", "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW + 10**6)), "cooking": "x", "roadmap": [], "lanes": [], "needs_human": []}, open(app.REPORT_DIR + "/g.json", "w"))
sent = []
def fake(name, text, now=False, human=False, park=False):
    sent.append((name, text)); return 200, {"ok": True, "rc": 0, "label": "delivered and verified"}
iso = lambda t: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))
st = lambda t: [{"session_name": "delta-master", "identifier": "u1", "state": "working", "reason": "x", "updated_at": iso(t)}]
def run(work, msg, t, stamp, pinned=set()):
    return app.nudge_step([{"name": "delta-master", "mapping_uuid": "u1", "fleet": "g", "state": "live", "msg_ts": msg, "work_ts": work}], st(stamp), pinned, t, fake)
# 1. real work, stale status -> the first nudge
t = NOW
for i in range(4):
    run(NOW - 3000 + i * 100, NOW - 3000 + i * 100, t, NOW - W - 600); t += 240
check("real work + stale status: one nudge", len(sent), 1)
nt = app._NLAST["u1"]
# 2. it answers the nudge (msg_ts moves, work_ts does not), the status is still old: the next windows send nothing
sent.clear(); done = NOW - 2000
for i in range(80):
    t += 240; run(done, nt + 60 + i, t, NOW - W - 600)
check("nudge -> its answer -> no other work: no nudge in the following windows (even past the repeat time)", len(sent), 0)
# 3. real work after the nudge -> the next window nudges
for i in range(6):
    t += 240; run(t - 100 + i, t - 100 + i, t, NOW - W - 600)
check("real work after the nudge: nudged again once the repeat time is over", len(sent), 1)
app._NSAMP.clear(); app._NLAST.clear(); sent.clear()
# 4. a harness YO check answered 4 min before (msg_ts moves, work_ts not): no nudge
for i in range(5):
    run(NOW - 9000, NOW - 600 + i * 50, NOW + i * 240, NOW - W - 600)
check("07:06 case: an answered harness check (msg_ts moved, no work) earns no nudge", len(sent), 0)
# 5. an old row without the field (another host) keeps the old rule
for i in range(5):
    app.nudge_step([{"name": "delta-master", "mapping_uuid": "u1", "fleet": "g", "state": "live", "msg_ts": NOW - 1000 + i}], st(NOW - W - 600), set(), NOW + 99999 + i * 240, fake)
check("a row without work_ts falls back to msg_ts", len(sent), 1)
sys.exit(1 if bad else 0)
