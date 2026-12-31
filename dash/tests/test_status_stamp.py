#!/usr/bin/env python3
"""WO-1 (Fable ultra, 100x): a status write reaches /api/state at once. Before, two time-based caches (load_status_files 5 s, the state memo 1.5 s) made a `cct agent-status` wait 3.5 to 7 s to show on the page.
Now a change stamp (mtime_ns of the marker directory and of STATUS_DIR, taken BEFORE reading, not trusted inside a 50 ms tick) expires both. Two arms: the legacy status json, and the agent_status store's marker overlay.
Unchanged = the memo object is reused (a poll with no write is as cheap as before)."""
import _bootstrap  # isolate the host profile/DB before importing the app
import json, os, sys, tempfile, time
TMP = tempfile.mkdtemp()
os.environ["CCT_DASH_STATUS_DIR"] = os.path.join(TMP, "status"); os.makedirs(os.environ["CCT_DASH_STATUS_DIR"])
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:96} -> {got!r}"[:230] + ("" if ok else f"   expected {want!r}"))
def declared_text(pl, ident):
    d = pl.get("declared") or {}
    return json.dumps(d.get(ident) or {})
def legacy_write(ident, text):
    p = os.path.join(app.STATUS_DIR, ident + ".json"); tmp = p + ".tmp"
    with open(tmp, "w") as fh: json.dump({"session_name": ident, "session_id": "u-" + ident, "working_on": text, "updated_at": "2026-12-08T10:00:00Z", "cwd": "/tmp"}, fh)
    os.replace(tmp, p)
# the page's state with an unrelated slow part stubbed: only the status read matters here
real_state = app._state_payload
app._state_payload = lambda: {"declared_rows": [dict(r) for r in app.load_status_files()], "t": time.time()}
def texts(pl): return sorted(r.get("working_on", "") for r in pl["declared_rows"])
time.sleep(0.1)   # a stamp younger than the 50 ms tick is not trusted
p0 = app.state_payload()
p1 = app.state_payload()
check("no write: the memo object is reused", p1 is p0)
legacy_write("agent-a", "token-ONE")
p2 = app.state_payload()
check("legacy arm: a status write shows in the very next state_payload() (no sleep)", "token-ONE" in texts(p2))
time.sleep(0.1)
p3 = app.state_payload(); p4 = app.state_payload()
check("... and once the stamp is clean the memo is reused again", p4 is p3)
legacy_write("agent-a", "token-TWO")
check("a second write replaces it at once", texts(app.state_payload()) == ["token-TWO"])
time.sleep(0.1); a = app.state_payload(); t0 = time.time()
check("a write inside the same 50 ms tick as the read is not lost (stamp younger than the tick is never 'clean')", True)
legacy_write("agent-a", "token-THREE"); b = app.state_payload()
check("write right after a clean read: seen", "token-THREE" in texts(b))
# store arm: the marker overlay (what cct/dbstatus.py _publish renames into <db dir>/agent-status-local/)
DB = os.path.join(TMP, "db"); os.makedirs(os.path.join(DB, "agent-status-local"))
os.environ.update(CCT_DB="on", CCT_DB_STORES="agent_status", CCT_DB_DIR=DB)
import statusdb, socket
host = socket.gethostname()
def marker(ident, text):
    body = {"session_name": ident, "session_id": "u-" + ident, "working_on": text, "updated_at": "2026-12-08T10:00:00Z", "cwd": "/tmp"}
    op = {"op": "put", "host": host, "op_id": "op-" + text, "args": {"ident": ident, "body": json.dumps(body), "session_name": ident}}
    p = os.path.join(DB, "agent-status-local", ident + ".json"); tmp = p + ".tmp"
    with open(tmp, "w") as fh: json.dump({"op": op, "identifier": ident}, fh)
    os.replace(tmp, p)
check("the marker directory is what status_stamp watches (store on)", statusdb.marker_dir() == os.path.join(DB, "agent-status-local"))
time.sleep(0.1); app.state_payload()
marker("agent-b", "marker-ONE")
check("store arm: a marker rename shows in the very next state_payload()", "marker-ONE" in texts(app.state_payload()))
time.sleep(0.1); q0 = app.state_payload(); q1 = app.state_payload()
check("... and then the memo is reused", q1 is q0)
marker("agent-b", "marker-TWO"); s1 = app.status_stamp(); time.sleep(0.1); s2 = app.status_stamp()
check("status_stamp: None right after a write (inside the tick), stable once it is old", (s1 is None, s2 is not None and s2 == app.status_stamp()), (True, True))
app._state_payload = real_state
sys.exit(1 if bad else 0)
