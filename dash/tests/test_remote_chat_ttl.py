#!/usr/bin/env python3
"""M19 fix 1: a REMOTE agent's transcript is re-read every 1 s while a send to it is pending (it was ~5 s: the reply appeared 2.9 s late), and still cached 5 s when idle."""
import _bootstrap  # isolate the host profile/DB before importing the app
import json, os, sys, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app
bad = 0
def check(label, got, want):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:84} -> {got!r}"[:200] + ("" if ok else f"   expected {want!r}"))
body = json.dumps({"type": "user", "uuid": "u1", "timestamp": "2026-10-05T01:00:00Z", "message": {"role": "user", "content": "hi"}}).encode()
calls = []
app._ssh_out = lambda host, cmd, timeout=15: (calls.append(cmd), f"{len(body)} 1700000000\n".encode() + body)[1]
app._remote_hosts = lambda: ["host-b2"]
app._remote_meta = lambda name, host, rname: {"engine": "claude", "path": "/x/y.jsonl"}
row = {"name": "host-b2:a", "remote": True, "state": "live", "engine": "claude"}
def fetch(age):
    """Prime the cache, make it `age` seconds old, ask again: did it go over ssh?"""
    app._RCHAT.clear(); app.remote_chat_payload("host-b2:a", row, "", "", 150)
    t, p = app._RCHAT["host-b2:a"]; app._RCHAT["host-b2:a"] = (time.time() - age, p)
    n = len(calls); app.remote_chat_payload("host-b2:a", row, "", "", 150); return len(calls) > n
check("idle: a 2 s old cache is reused (no ssh)", fetch(2), False)
check("idle: a 6 s old cache is refetched", fetch(6), True)
app._SENDJOBS["j1"] = {"id": "j1", "name": "host-b2:a", "state": "sending", "t": time.time()}
check("send pending: a 2 s old cache is refetched", fetch(2), True)
check("send pending: a 0.3 s old cache is still reused (no ssh storm)", fetch(0.3), False)
app._SENDJOBS["j1"].update(state="done", t=time.time())
check("send just done (the reply lands AFTER delivered): still the 1 s refresh", fetch(2), True)
app._SENDJOBS["j1"]["t"] = time.time() - 40
check("send done 40 s ago: back to the 5 s cache", fetch(2), False)
app._SENDJOBS["j2"] = {"id": "j2", "name": "other:b", "state": "queued", "t": time.time()}
check("a pending send to ANOTHER agent does not speed this one up", fetch(2), False)
# F7: an unchanged file is not downloaded again
import re
sent = []
def ssh2(host, cmd, timeout=15):
    sent.append(cmd); m = re.search(r'\[ "\$s" = "([^"]+)" \]', cmd); head = f"{len(body)} 1700000000"
    return (head + "\n").encode() + (b"" if m and m.group(1) == head else body)
app._ssh_out = ssh2
app._RCHAT.clear(); app.remote_chat_payload("host-b2:a", row, "", "", 150)
t, p0 = app._RCHAT["host-b2:a"]; app._RCHAT["host-b2:a"] = (time.time() - 6, p0)
code, r2 = app.remote_chat_payload("host-b2:a", row, "", "", 150)
check("F7 first fetch downloads the tail, the refetch asks only if changed", ("tail -c" in sent[0] and '"$s" = ' not in sent[0], '"$s" = "%d 1700000000"' % len(body) in sent[1]), (True, True))
check("F7 unchanged: same payload served, cache time refreshed", (r2 is p0 or r2 == p0, time.time() - app._RCHAT["host-b2:a"][0] < 2), (True, True))
body = body + b"\n" + json.dumps({"type": "assistant", "uuid": "u2", "timestamp": "2026-10-05T01:00:05Z", "message": {"role": "assistant", "content": [{"type": "text", "text": "yo"}]}}).encode()
app._RCHAT["host-b2:a"] = (time.time() - 6, p0)
code, r3 = app.remote_chat_payload("host-b2:a", row, "", "", 150)
check("F7 changed file: re-downloaded and re-parsed", len(r3["items"]), 2)
sys.exit(1 if bad else 0)
