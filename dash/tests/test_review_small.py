#!/usr/bin/env python3
"""Opus dash review F1-F4: (F1) a commit subject with two #N shows its trailing (#PR) in the went-live list; (F3) a query string on / and /api/prompts does not 404;
(F4) a send whose _deliver raised leaves no duplicate mark, so the retry is accepted; (F2) the dock page drops a poll that started before a POST."""
from _page import page_source
import _bootstrap  # isolate the host profile/DB before importing the app
import os, sys, http.client, http.server, threading, types, time
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import app
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:90} -> {got!r}"[:220] + ("" if ok else f"   expected {want!r}"))
# F1
def fake_run(cmd, **kw):
    out = "abc1234\x1f2026-12-07T10:00:00+00:00\x1fsend: helper (Fable #7) (#722)\n" if "log" in cmd else "abc1234\n"
    return types.SimpleNamespace(returncode=0, stdout=out, stderr="")
real = app.subprocess.run; app.subprocess.run = fake_run
try: rows, _ = app._ops_live()
finally: app.subprocess.run = real
check("F1 the went-live PR is the trailing (#722), not the first #7", rows[0]["pr"], 722)
# F3
now = int(time.time())
app.CACHE["data"] = {"generated": now, "map_dir": "x", "counts": {}, "rows": []}; app.CACHE["t"] = time.time() + 10**9
app.note_viewer = lambda *a, **k: None
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
def get(p):
    c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=20); c.request("GET", p); r = c.getresponse(); r.read(); c.close(); return r.status
check("F3 /?x=1 is the page", get("/?x=1"), 200)
check("F3 /index.html?x=1 is the page", get("/index.html?x=1"), 200)
check("F3 /api/prompts?x=1 answers", get("/api/prompts?x=1"), 200)
check("F3 /favicon.ico?x=1 answers 204", get("/favicon.ico?x=1"), 204)
srv.shutdown()
# F4
def boom(*a, **k): raise OSError("disk full")
app._deliver = boom
app.CACHE["data"]["rows"] = [{"name": "agent-z"}]   # the drain checks its target is still there before a send
app.REMOTE_NAME_RE = app.REMOTE_NAME_RE
with app._SEND_LOCK:
    app._LAST_SENT["agent-z"] = (time.monotonic(), "hello")
    app._SENDQ["agent-z"] = [{"name": "agent-z", "state": "queued", "park": False, "text": "hello", "now": False, "human": True, "sender": "x", "device": None, "remote_row": {"state": "up"}}]
    app._SENDQ_ACTIVE.add("agent-z")
app._sendq_save = lambda: None
app._sendq_drain("agent-z")
with app._SEND_LOCK:
    check("F4 a send that raised leaves no duplicate mark", app._dup_check("agent-z", "hello"), None)
# F2
html = page_source()
check("F2 dkApply drops a poll older than the last POST", "if(DK.push>0||t0<DK.pushedAt)return;" in html)
check("F2/F13 DK.rev is gone", "DK.rev" not in html)
print("all passed" if not bad else f"{bad} FAILED"); sys.exit(1 if bad else 0)
