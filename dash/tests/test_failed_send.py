#!/usr/bin/env python3
"""A message USER typed in the browser must never be lost (the widget incident: rc2 'blocked', the text gone). `cct send` refusing a HUMAN send with rc 2/3/6 (nothing typed) -> the dashboard keeps the text (0600, 24 h) and
retries it (+20 s, +1, +3, +10 min); delivered = done, a manual send of the same text takes the job over (no double), any other refusal / the last retry failing = recorded as failed; a send the service makes itself leaves no record;
GET /api/failed-sends lists them. Fake `cct send`, fake clock."""
from _page import page_source
import _bootstrap  # isolate the host profile/DB before importing the app
import os, sys, json, stat, tempfile, threading, http.server, urllib.request, time, types
t = tempfile.mkdtemp()
os.environ["CCT_DASH_FAILED_SENDS"] = t + "/failed.jsonl"; os.environ["CCT_DASH_SENDLOG"] = t + "/sends.jsonl"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:96} -> {got!r}"[:240] + ("" if ok else f"   expected {want!r}"))
RC = []; CALLS = []; PERM = [False]
def fake_run(cmd, **kw):
    CALLS.append(cmd)
    rc = RC.pop(0) if RC else 0
    return types.SimpleNamespace(returncode=rc, stdout="", stderr="cct: no mapping uuid to resume from" if PERM[0] else "")
app.subprocess.run = fake_run
app._send_target = lambda name, now, park, text, revive=False: (None, None)
app.tmux_sessions = lambda: {"agent-a": {}, "agent-b": {}}
app.known_rows = lambda: {"agent-a": {}, "agent-b": {}}
app.read_draft = lambda name: None
DEFAULT_DELAYS = app.FS_RETRY_DELAYS
app.FS_RETRY_DELAYS = (0, 0, 0, 0)
DEV = {"sender": "user@windows", "device": "windows"}
TEXT = "btw the widget on gpu-host desktop kinda janked on the cct home and the rest of a long sentence that is far beyond sixty characters so it must not be cut"
started = []
real_loop = app.fs_retry_loop
app.fs_retry_loop = lambda *a, **k: started.append(a)   # scheduling only; the loop itself is tested below with a fake sleep
RC[:] = [2]
code, res = app._deliver("agent-a", TEXT, False, True, False, None, "user@windows", DEV)
rec = app.failed_sends_view("agent-a")[0]
check("human rc2: not ok, but queued for retry (warn), the label says do not resend", (res["ok"], res.get("retry_queued"), res["kind"], "Do not resend" in res["label"]), (False, True, "warn", True))
check("the FULL text is kept with rc/state, one retry job was started", (rec["text"], rec["rc"], rec["state"], len(started)), (TEXT, 2, "retrying", 1))
os.umask(0)
app.fs_update(add={"id": "umask-probe", "ts": int(time.time()), "name": "x", "text": "t", "state": "failed", "boot": app._FS_BOOT})
check("file is 0600 (also with umask 0)", stat.S_IMODE(os.stat(t + "/failed.jsonl").st_mode), 0o600)
check("the audit log (SENDLOG) still carries NO text", TEXT[:20] in open(t + "/sends.jsonl").read(), False)
# the loop: rc2 once more, then delivered
app.fs_retry_loop = real_loop
RC[:] = [2, 0]; CALLS.clear()
real_loop(rec["id"], "agent-a", TEXT, False, DEV, sleep=lambda d: None)
r2 = app.failed_sends_view("agent-a")[0]
check("retry: second round delivers -> state delivered, tries 2, typed exactly twice (once per attempt, never more)", (r2["state"], r2["tries"], len(CALLS)), ("delivered", 2, 2))
# a non-retriable refusal INSIDE the loop (the agent now needs a login) stops it after that one try
RC[:] = [2]; app.fs_retry_loop = lambda *a, **k: started.append(a)
app._deliver("agent-a", "loop stops", False, True, False, None, "user@windows", DEV)
rid_s = app.failed_sends_view("agent-a")[0]["id"]; app.fs_retry_loop = real_loop
RC[:] = [4, 0, 0]; CALLS.clear()
real_loop(rid_s, "agent-a", "loop stops", False, DEV, sleep=lambda d: None)
check("in the loop an rc4 refusal ends the retries at once (1 try, state failed)", (app.failed_sends_view("agent-a")[0]["state"], len(CALLS)), ("failed", 1))
# a permanent refusal (cct: rc 3 'no mapping uuid to resume from') ends the retries after that one try
RC[:] = [3]; app.fs_retry_loop = lambda *a, **k: started.append(a)
app._deliver("agent-a", "no uuid", False, True, False, None, "user@windows", DEV)
rid_p = app.failed_sends_view("agent-a")[0]["id"]; app.fs_retry_loop = real_loop
PERM[0] = True; RC[:] = [3, 3, 3]; CALLS.clear()
real_loop(rid_p, "agent-a", "no uuid", False, DEV, sleep=lambda d: None)
check("a refusal that waiting cannot fix ('no mapping uuid') stops after ONE try, state failed", (app.failed_sends_view("agent-a")[0]["state"], len(CALLS)), ("failed", 1))
PERM[0] = False
# a voice sender's words for an unknown name: no retry job at all
app.subprocess.run = lambda cmd, **kw: types.SimpleNamespace(returncode=3, stdout="", stderr="cct send: no such agent 'agent-a'")
started.clear(); app.fs_retry_loop = lambda *a, **k: started.append(a)
code, res = app._deliver("agent-a", "to nobody", False, True, False, None, DEV["sender"], DEV)
check("'no such agent' starts no retry job", (len(started), res.get("retry_queued"), app.failed_sends_view("agent-a")[0]["state"]), (0, None, "failed"))
app.subprocess.run = fake_run; app.fs_retry_loop = real_loop
# all retries refused
RC[:] = [3]; app.fs_retry_loop = lambda *a, **k: started.append(a)
code, res = app._deliver("agent-b", "hello b", False, True, False, None, "user@windows", DEV)
rid = app.failed_sends_view("agent-b")[0]["id"]; app.fs_retry_loop = real_loop
RC[:] = [3, 3, 6, 2]; CALLS.clear()
real_loop(rid, "agent-b", "hello b", False, DEV, sleep=lambda d: None)
r3 = app.failed_sends_view("agent-b")[0]
check("four refusals in a row: the loop stops at the end, state failed, tried 4 times, the text is still there", (r3["state"], r3["tries"], r3["text"], len(CALLS)), ("failed", 4, "hello b", 4))
# a non-retriable refusal (login) is recorded, not retried
started.clear(); app.fs_retry_loop = lambda *a, **k: started.append(a)
RC[:] = [4]
code, res = app._deliver("agent-a", "needs login", False, True, False, None, "user@windows", DEV)
rl = app.failed_sends_view("agent-a")[0]
check("rc4 (login): recorded as failed, no retry job, no retry_queued", (rl["state"], len(started), res.get("retry_queued")), ("failed", 0, None))
# the service's own send leaves no record
n0 = len(app.failed_sends_view())
RC[:] = [2]; app._deliver("agent-a", "nudge text", False, False, False, None, "cct-harness-system", None)
check("a send the service makes itself (nudge) is not recorded", len(app.failed_sends_view()), n0)
# a manual send of the same text takes the job over
RC[:] = [2]
app._deliver("agent-b", "same text", False, True, False, None, "user@windows", DEV)
rid2 = app.failed_sends_view("agent-b")[0]["id"]
RC[:] = [0]
app.send_message("agent-b", "same text", False, True, False, asyncmode=False, device=DEV)
check("the person sends it again by hand: the dashboard's retry is superseded (no double delivery)", [r["state"] for r in app.failed_sends_view("agent-b") if r["id"] == rid2], ["superseded"])
RC[:] = [0]; CALLS.clear(); app.fs_retry_loop = real_loop
real_loop(rid2, "agent-b", "same text", False, DEV, sleep=lambda d: None)
check("...and the old job then does nothing", len(CALLS), 0)
# 24 h and restart
old = {"id": "old1", "ts": int(time.time()) - 90000, "name": "agent-a", "text": "ancient", "state": "failed", "boot": app._FS_BOOT}
app.fs_update(add=old)
app.fs_update(add={"id": "orph", "ts": int(time.time()), "name": "agent-a", "text": "orphan", "state": "retrying", "boot": "other-process"})
view = app.failed_sends_view("agent-a")
check("a record past 24 h leaves the live file and is kept in its archive", ("ancient" in open(t + "/failed.jsonl").read(), "ancient" in open(t + "/failed.jsonl.archive").read()), (False, True))
check("older than 24 h is out of the view; a 'retrying' record of another dash process reads as failed (its job died)", ("ancient" in [r["text"] for r in view], [(r["state"], r.get("stale")) for r in view if r["id"] == "orph"]), (False, [("failed", True)]))
# endpoint
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
j = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{srv.server_address[1]}/api/failed-sends?name=agent-b", timeout=20).read())
check("GET /api/failed-sends?name= lists that agent's records with the text", (sorted({r["name"] for r in j["items"]}), any(r["text"] == "hello b" for r in j["items"])), (["agent-b"], True))
srv.shutdown()
html = page_source()
check("the full chat handles retry_queued and watches the outcome", ("else if(j.retry_queued){p.retry=j.fs_id;p.retryT0=Date.now();p.draft=j.draft" in html, "function fsWatch()" in html, "/api/failed-sends" in html), (True,) * 3)
check("the retry reacts within 1 s but starts only 6 cct sends in the first minute (FINDINGS-send M6: it was 60), 10 min in all", (DEFAULT_DELAYS[:6], sum(DEFAULT_DELAYS[:6]) <= 60, sum(DEFAULT_DELAYS)), ((1.0, 2.0, 4.0, 8.0, 15.0, 30.0), True, 600.0))
check("the page clears a stale refusal when the retry delivers, and its watcher polls every 1 s", ('x.p.fail="";x.p.draft=null;x.p.done=true' in html, "},1000)}\n// the visible area" in html), (True, True))
print("all passed" if not bad else f"{bad} FAILED"); sys.exit(1 if bad else 0)
