#!/usr/bin/env python3
"""M19c leg B: a fresh live agent has no transcript file before its first message; chat_payload used the 10 s cached index and served the pane screen for up to 10 s after the
message. A live agent whose transcript is missing from the index now triggers an index rebuild on demand, at most once a second."""
import _bootstrap  # isolate the host profile/DB before importing the app
import _t
import json, os, sys, tempfile, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app
check = _t.checker("gw", width=86, cut=200)
d = tempfile.mkdtemp(); proj = os.path.join(d, "projects", "p"); os.makedirs(proj)
app.HOMES = [d]
U = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
app._IDX.update(v=None, t=0.0); app._IDX.pop("miss_t", None)
builds = [0]; real = app.transcript_index
def counted():
    builds[0] += 1; return real()
app.transcript_index = counted
check("no transcript yet (a fresh agent): None", app.transcript_path_fresh(U), None)
b1 = builds[0]
open(os.path.join(proj, U + ".jsonl"), "w").write(json.dumps({"type": "user", "timestamp": "2026-11-21T06:00:00Z", "message": {"role": "user", "content": "hi"}}) + "\n")
check("the file appears: within the 10 s cache window, but the missing uuid forces a rebuild after 1 s", (time.sleep(1.1), app.transcript_path_fresh(U))[1], os.path.join(proj, U + ".jsonl"))
check("...that took one more index build", builds[0], b1 + 1)
n = builds[0]
for _ in range(50): app.transcript_path_fresh("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")
check("a uuid that never gets a transcript: at most ONE rebuild per second (50 calls -> <= 1 build)", builds[0] - n <= 1, True)
n = builds[0]
for _ in range(50): app.transcript_path_fresh(U)
check("a known uuid never rebuilds (served from the cached index)", builds[0], n)
app.transcript_index = real
check.finish()