#!/usr/bin/env python3
"""cct-8: a REMOTE agent's chat in the dash pages older history like a local one: `limit` grows the tail fetched over ssh, `more` says whether older exists,
the token carries the limit (so the poll never mistakes a 150-row view for a 350-row one)."""
import _bootstrap  # isolate the host profile/DB before importing the app
import json, os, sys, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app
bad = 0
def check(label, got, want):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:78} -> {got!r}"[:200] + ("" if ok else f"   expected {want!r}"))
N = 400
body = b"\n".join(json.dumps({"type": "user", "uuid": f"u{k}", "timestamp": "2026-10-05T01:00:00Z", "message": {"role": "user", "content": f"m{k}"}}).encode() for k in range(N))
calls = []
def fake_ssh(host, cmd, timeout=15):
    calls.append(cmd)
    return f"{len(body)} 1700000000\n".encode() + body
app._ssh_out = fake_ssh
app._remote_hosts = lambda: ["host-b"]
app._remote_meta = lambda name, host, rname: {"engine": "claude", "path": "/x/y.jsonl"}
row = {"name": "host-b:a", "remote": True, "state": "live", "engine": "claude"}
def get(limit, since=""):
    app._RCHAT.clear()
    return app.remote_chat_payload("host-b:a", row, "", since, limit)[1]
p = get(150)
check("default view: newest 150, more=True", (len(p["items"]), p["more"], p["limit"], p["items"][-1]["text"]), (150, True, 150, "m399"))
p = get(350)
check("load older: limit 350 returns 350 rows, still more", (len(p["items"]), p["more"]), (350, True))
p = get(900)
check("everything fits: more=False", (len(p["items"]), p["more"]), (N, False))
check("the bigger limit fetches a bigger tail over ssh", ("tail -c 2000000" in calls[0], "tail -c 16000000" in calls[-1]), (True, True))
t150 = get(150)["token"]
check("token differs per limit", t150 != get(350)["token"], True)
big = b"\n".join([b'{"half a line'] + body.split(b"\n"))
app._ssh_out = lambda host, cmd, timeout=15: f"{20_000_000} 1700000000\n".encode() + big
p = get(900)
check("past the 16 MB cap with everything fetched shown: no 'load older' (it would return the same rows), capped=True", (len(p["items"]), p["more"], p["capped"]), (N, False, True))
p = get(350)
check("a file bigger than the fetched tail but more rows than shown: more=True, not capped", (len(p["items"]), p["more"], p["capped"]), (350, True, False))
p = get(150)
check("first view of a big file: more=True so the click can fetch the 16 MB tail", (p["more"], p["capped"]), (True, False))
ran = []
app._ssh_out = lambda host, cmd, timeout=15: ran.append(cmd) or b"a screen line"
app._RPEEK.clear(); app._RCHAT.clear()
p = app.remote_chat_payload(row["name"], row, "pane", "", 150)[1]
check("the remote pane view reads that host's screen (--full after the line count)", (p["text"], ran[-1:]), ("a screen line", ["cct peek a 40 --full"]))
# the dash's own state: ready never waits for the first remote ssh cycle
app._REMOTE["t"] = 0
app._remote_hosts = lambda: ["host-b"]
st = app._state_payload()
check("state is ready at once (local data) while remote rows are still pending", (st["ready"], st["remote_ready"]), (True, False))
app._REMOTE["t"] = time.time()
check("remote_ready flips when the first remote cycle lands", app._state_payload()["remote_ready"], True)
sys.exit(1 if bad else 0)
