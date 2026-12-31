#!/usr/bin/env python3
"""M19r: under load an ssh resolution of a remote agent's transcript path failed (b""), and that empty result was cached for 10 min like an answer: the page showed the host's pane
peek (refilled every 5 s) instead of the transcript, so replies that existed never showed (12 of 20 in the cross-host big-box cell). A miss is retried after REMOTE_META_MISS_S;
a resolved path is re-resolved every 10 s while a send is pending."""
import _bootstrap  # isolate the host profile/DB before importing the app
import json, os, sys, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:86} -> {got!r}"[:200] + ("" if ok else f"   expected {want!r}"))
U = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
state = {"up": False, "calls": 0, "uuid": U}
def fake(host, cmd, timeout=15):
    state["calls"] += 1
    if not state["up"]: return b""
    if "sessions/" in cmd: return json.dumps({"uuid": state["uuid"], "engine": "claude"}).encode()
    return f"/home/x/.claude/projects/p/{state['uuid']}.jsonl\n".encode()
app._ssh_out = fake
app._RMETA.clear()
m = app._remote_meta("h:a", "h", "a")
check("ssh down: resolution has no path", m["path"], "")
c = state["calls"]; app._remote_meta("h:a", "h", "a")
check("...and is not retried inside the miss window (no ssh storm)", state["calls"], c)
state["up"] = True
app._RMETA["h:a"] = (time.time() - app.REMOTE_META_MISS_S - 0.1, app._RMETA["h:a"][1])
check("ssh back: after the miss window the path is resolved (was: stuck 10 min)", app._remote_meta("h:a", "h", "a")["path"].endswith(U + ".jsonl"), True)
c = state["calls"]; app._remote_meta("h:a", "h", "a")
check("a resolved path is cached (no new ssh)", state["calls"], c)
U2 = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"; state["uuid"] = U2
app.send_pending = lambda n: False
app._RMETA["h:a"] = (time.time() - 30, app._RMETA["h:a"][1])
check("idle: a 30 s old path is still served from the cache", app._remote_meta("h:a", "h", "a")["path"].endswith(U + ".jsonl"), True)
app.send_pending = lambda n: True
check("send pending: the same 30 s old path is re-resolved (uuid rolled -> new file)", app._remote_meta("h:a", "h", "a")["path"].endswith(U2 + ".jsonl"), True)
# F9: no path resolution for an engine without a parser; a codex miss waits 10 s
eng = {"v": "opencode"}; seen = []
def fake2(host, cmd, timeout=15):
    seen.append(cmd)
    return json.dumps({"uuid": U, "engine": eng["v"]}).encode() if "sessions/" in cmd else b""
app._ssh_out = fake2; app.send_pending = lambda n: False
app._RMETA.clear(); m = app._remote_meta("h:o", "h", "o")
check("F9 opencode: one ssh (the mapping), no find/ls, no path", (len(seen), m["path"]), (1, ""))
app._RMETA["h:o"] = (time.time() - 5, app._RMETA["h:o"][1]); app._remote_meta("h:o", "h", "o")
check("F9 opencode: a miss 5 s old is not retried", len(seen), 1)
eng["v"] = "codex"; seen.clear(); app._RMETA.clear(); app._remote_meta("h:c", "h", "c")
check("F9 codex: first miss resolves with the find", any("find" in c for c in seen), True)
n = len(seen); app._RMETA["h:c"] = (time.time() - 5, app._RMETA["h:c"][1]); app._remote_meta("h:c", "h", "c")
check("F9 codex: a miss 5 s old is not retried", len(seen), n)
app._RMETA["h:c"] = (time.time() - 11, app._RMETA["h:c"][1]); app._remote_meta("h:c", "h", "c")
check("F9 codex: a miss 11 s old is retried", len(seen) > n, True)
sys.exit(1 if bad else 0)
