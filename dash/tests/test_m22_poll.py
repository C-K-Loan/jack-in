#!/usr/bin/env python3
"""M22 (top heavy): (1) the live dash polled the other host over ssh every ~32 s, uncompressed, re-sending the same files (cct top --json 64 KB + status files 14 KB + fleet reports 144 KB,
~222 KB per poll, ~590 MB/day). Now: gzip, "=" when nothing changed, only changed files travel (token handshake), and the cadence backs off when the viewer is idle. (2) /api/state never
304'd while an agent worked: a derived start time slid by the time since the poll, and the detail text embedded a live seconds counter. Now: starts come from the poll's own timestamp,
the counter is a token the page fills in.
The ssh is a FAKE that runs the very remote command string on this machine (sh -c) against a fake HOME + fake `cct`, so the real remote helper scripts run; no network."""
from _port import free_port
from _pageerr import page_errors
import _bootstrap  # isolate the host profile/DB before importing the app
import gzip, json, os, shutil, subprocess, sys, tempfile, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app
app.srv_machines.collect = lambda h, *a, **k: None   # the Machines tab's load sample is one more command per round (tested in test_machines_view.py); these checks count the round's own ssh calls
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:92} -> {got!r}"[:230] + ("" if ok else f"   expected {want!r}"))

def ok(label, cond, info=""):
    check(label, bool(cond), True)
    if not cond: print("     info:", info)
# ---------------------------------------------------------------- fake remote host
tmp = tempfile.mkdtemp(); home = os.path.join(tmp, "home"); fb = os.path.join(tmp, "bin")
for d in ("agent-status", ):
    os.makedirs(os.path.join(home, ".claude", d))
os.makedirs(os.path.join(home, ".cct", "status")); os.makedirs(os.path.join(home, ".cct", "fleet-reports")); os.makedirs(fb)
TOP = [{"kind": "live", "name": f"agent-{i}", "engine": "claude", "cwd": "/" + os.urandom(12).hex(), "fleet": "f", "account": "a", "tags": [], "state": "idle", "age": "3h", "rss_kb": 1000 + i,
        "last_activity_epoch": 1.8e9 + i, "warnings": []} for i in range(160)]
topf = os.path.join(tmp, "top.json"); json.dump(TOP, open(topf, "w"))
open(os.path.join(fb, "cct"), "w").write(f"#!/bin/sh\n[ \"$1\" = top ] && cat {topf}\n"); os.chmod(os.path.join(fb, "cct"), 0o755)
def put(rel, obj, mt=None):
    p = os.path.join(home, rel); open(p, "w").write(json.dumps(obj))
    if mt: os.utime(p, (mt, mt))
for i in range(60): put(f".claude/agent-status/s{i}.json", {"session_name": f"agent-{i}", "state": "working", "task": os.urandom(100).hex(), "n": i})
for i in range(30): put(f".cct/fleet-reports/fleet{i}.json", {"fleet": f"fleet{i}", "roadmap": [{"item": os.urandom(150).hex(), "state": "active"} for _ in range(12)], "ts": "2026-11-22T00:00:00"})
REAL_RUN = subprocess.run
NOPY = {"on": False}
def fake_run(argv, **kw):
    if argv[0] == "ssh":
        host, cmd = argv[-2], argv[-1]
        if host == "down":
            return subprocess.CompletedProcess(argv, 255, b"", b"")
        env = {**os.environ, "HOME": home, "PATH": (os.path.join(tmp, "nopy") if NOPY["on"] else fb + ":" + os.environ["PATH"])}
        if NOPY["on"]: env["PATH"] = os.path.join(tmp, "nopy") + ":" + fb
        return REAL_RUN(["/bin/sh", "-c", cmd], input=kw.get("input"), capture_output=True, env=env, timeout=30)
    return REAL_RUN(argv, **kw)
app.subprocess.run = fake_run
os.makedirs(os.path.join(tmp, "nopy"))
for t in ("sh", "find", "cat", "head", "basename", "echo"):   # a remote with no python3: only the old helpers
    w = shutil.which(t)
    if w and not os.path.exists(os.path.join(tmp, "nopy", t)): os.symlink(w, os.path.join(tmp, "nopy", t))
app._remote_hosts = lambda: ["peer"]
app.statusdb.rows = lambda: None
def poll():
    b = dict(app.SSH_BYTES)
    st = app._remote_status_once(); rows = app._remote_rows_once()
    return st, rows, {k: app.SSH_BYTES[k] - b[k] for k in b}

# baseline = what the old command moved (plain, uncompressed)
old_top = len(REAL_RUN(["sh", "-c", f"cat {topf}"], capture_output=True).stdout)
OLD_STAT_CMD = ("find ~/.claude/agent-status ~/.cct/status -maxdepth 1 -name '*.json' -mtime -3 -exec cat {} \\; -exec echo '@@@' \\; 2>/dev/null; echo '@@@END'; "   # the plain command of before M22 (only the baseline now: D15 took it out of the app)
                'for f in ~/.cct/fleet-reports/*.json; do [ -f "$f" ] && { echo "@@@RPT $(basename "$f")"; head -c 65536 "$f"; echo; }; done 2>/dev/null; echo \'@@@RPTEND\'')
old_stat = len(REAL_RUN(["/bin/sh", "-c", OLD_STAT_CMD], capture_output=True, env={**os.environ, "HOME": home}).stdout)
old_total = old_top + old_stat

st1, rows1, b1 = poll()
check("first poll: every top row and status record arrives", (len(rows1), len(st1["hosts"]["peer"]), len(st1["reports"]["peer"]), "peer" in st1["ok"]), (160, 60, 30, True))
ok("first poll already ships gzip (less than 60 % of the old plain bytes, on incompressible test data)", b1["top"] + b1["stat"] + b1["up"] < old_total * 0.6, (b1, old_total))
st2, rows2, b2 = poll()
steady = b2["top"] + b2["stat"] + b2["up"]
check("second poll, nothing changed: top and stat are one byte each ('=')", (b2["top"], b2["stat"]), (1, 1))
check("... same rows and records as the full poll", (rows2 == rows1, st2["hosts"] == st1["hosts"], st2["reports"] == st1["reports"]), (True, True, True))
ok("steady-state bytes per poll are < 3 % of the old plain bytes", steady < old_total * 0.03, (steady, old_total))
print(f"     bytes per poll: old {old_total}, first {b1['top'] + b1['stat'] + b1['up']}, steady {steady}  (top {old_top} -> {b2['top']}, files {old_stat} -> {b2['stat']}, handshake up {b2['up']})")

# one file changes: only it travels
put(".claude/agent-status/s7.json", {"session_name": "agent-7", "state": "blocked", "task": "new", "n": 7}, time.time() + 5)
st3, rows3, b3 = poll()
ok("one changed status file: only that file travels (well under the 50 KB full set)", b3["stat"] < 1500, b3["stat"])
check("... and the new content is what the page gets", [r["state"] for r in st3["hosts"]["peer"] if r.get("n") == 7], ["blocked"])
# a changed report, a new file, a removed file
put(".cct/fleet-reports/fleet3.json", {"fleet": "fleet3", "roadmap": [], "ts": "2026-11-22T01:00:00"}, time.time() + 6)
put(".cct/fleet-reports/fleetnew.json", {"fleet": "fleetnew", "roadmap": [], "ts": "x"})
os.remove(os.path.join(home, ".claude/agent-status/s9.json"))
st4, rows4, b4 = poll()
check("a changed + a new report arrive, a removed status file is gone", (st4["reports"]["peer"]["fleet3"]["ts"], "fleetnew" in st4["reports"]["peer"], len(st4["hosts"]["peer"])), ("2026-11-22T01:00:00", True, 59))
ok("... and only those travelled", b4["stat"] < 2500, b4["stat"])
# same size, same mtime-second is not a change we can see; a different size is
st5, rows5, b5 = poll()
check("quiet again: '=' again", b5["stat"], 1)
# top changes: gzip, not '='
TOP[3]["age"] = "4h"; json.dump(TOP, open(topf, "w"))
st6, rows6, b6 = poll()
ok("a changed top body ships gzipped (not the plain 64 KB)", 1 < b6["top"] < old_top / 4, (b6["top"], old_top))
check("... and the change is visible", [r.get("age_str") for r in rows6 if r["name"] == "peer:agent-3"], ["4h"])

# D15: there is no second wire format any more. A remote where the helper cannot run (no python3: cannot happen where cct runs, cct starts through python3) is a host that did not answer
NOPY["on"] = True; app._RTOP.clear(); app._RFILES.clear()
stn, rowsn, bn = poll()
check("the helper cannot run on the remote: one 'unreachable' row, the host is not in the status round, nothing raises", ([r["name"] for r in rowsn if "(unreachable)" in r["name"]], "peer" in stn["ok"], "peer" in stn["hosts"]), (["peer: (unreachable)"], False, False))
check("a damaged or plain answer is 'did not answer' too (never parsed as data)", [app._remote_rows_host.__name__] + [(lambda o: (app.subprocess.__setattr__("run", lambda a, **k: subprocess.CompletedProcess(a, 0, o, b"")), [r["name"] for r in app._remote_rows_host("peer") if "(unreachable)" in r["name"]][0], app.subprocess.__setattr__("run", fake_run))[1])(o) for o in (b'[{"kind": "live", "name": "x"}]', b"\x1f\x8bcut", b"")], ["_remote_rows_host"] + ["peer: (unreachable)"] * 3)
NOPY["on"] = False; app._RTOP.clear(); app._RFILES.clear()
# a host that does not answer
app._remote_hosts = lambda: ["down"]
sd, rd, bd = poll()
check("a host that does not answer is still one 'unreachable' row, no records", (len(rd), "unreachable" in rd[0]["name"], sd["hosts"], sd["ok"]), (1, True, {}, set()))
app._remote_hosts = lambda: ["peer"]
# D2 (the rest): the poll loop's round asks a host ONCE for rows + status files. The REAL combined script runs here (sh -c on this machine, fake HOME and fake cct).
def round_both():
    n0 = [0]; real = app.subprocess.run
    def counting(argv, **kw):
        n0[0] += argv[0] == "ssh"; return real(argv, **kw)
    app.subprocess.run = counting; app._ROUND["both"] = True
    try: rows = app._remote_rows_once()
    finally: app._ROUND["both"] = False
    st = app._remote_status_once(); app.subprocess.run = real
    return rows, st, n0[0]
app._RTOP.clear(); app._RFILES.clear(); st_c, rows_c, _ = poll()                      # the two classic calls, cold
app._RTOP.clear(); app._RFILES.clear(); rows_b, st_b, n_b = round_both()               # the one call, cold
check("one call per host brings the same rows, records and reports as the two calls did", (n_b, rows_b == rows_c, st_b["hosts"] == st_c["hosts"], st_b["reports"] == st_c["reports"], st_b["ok"]), (1, True, True, True, {"peer"}))
b0 = dict(app.SSH_BYTES); rows_b2, st_b2, n_b2 = round_both(); d = {k: app.SSH_BYTES[k] - b0[k] for k in b0}
check("... and the unchanged round is still '=' twice (1 byte each), in one call", (n_b2, d["top"], d["stat"], rows_b2 == rows_c, st_b2["hosts"] == st_c["hosts"]), (1, 1, 1, True, True))

# ---------------------------------------------------------------- idle backoff
app._IDLE_SEEN.clear()
t0 = 1000.0
check("no report (old page, curl): full cadence", app.remote_cadence(t0), (app.REMOTE_POLL_S, app.REMOTE_WATCH_S))
app.note_viewer(5, t0)
check("a viewer 5 s idle: full cadence (30 s refresh)", app.remote_cadence(t0), (30.0, 45))
app._IDLE_SEEN.clear(); app.note_viewer(130, t0)
check("a viewer idle 2 min: refresh every 120 s", app.remote_cadence(t0), (120.0, 90.0))
check("... and the idleness keeps growing with the time since the report (no new request needed)", app.remote_cadence(t0 + 800)[0], 300.0)
app._IDLE_SEEN.clear(); app.note_viewer(2000, t0); app.note_viewer(3, t0 + 1)
check("two tabs, one in use: the active one decides", app.remote_cadence(t0 + 1), (30.0, 45))
import http.server, threading, http.client
app.state_payload = lambda: {"generated": int(time.time()), "states": {}}
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
app._IDLE_SEEN.clear()
c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1]); c.request("GET", "/api/state", headers={"X-Viewer-Idle": "500"}); c.getresponse().read()
check("... a 500 s idle report lands (cadence 120 s)", app.remote_cadence()[0], 120.0)
c.request("GET", "/api/state", headers={"X-Viewer-Idle": "junk"}); r = c.getresponse(); r.read()
check("... a junk header is ignored, the request still works", r.status, 200)
srv.shutdown()

# ---------------------------------------------------------------- /api/state stability
def entry(at0, tx_age, idle=40, tx_s=None, detail=None):
    return {"state": "working", "tx_age": tx_age, "pane_idle_s": idle, "at0": at0,
            "detail": detail or f"busy marker on screen; transcript last write {tx_age}s ago (last row: assistant)"}
now0 = 1_800_000_000
app._AT_PREV.clear()
ts = now0 - 200                     # the transcript's last write, fixed
w1 = app.timestamp_ages({"states": {"a": entry(now0, 200)}}, now0 + 1)
w2 = app.timestamp_ages({"states": {"a": entry(now0, 200)}}, now0 + 4)          # same poll, requested 3 s later: the start must not slide
w3 = app.timestamp_ages({"states": {"a": entry(now0, 200)}}, now0 + 9)
ok("same poll, requests 3 s and 8 s later: the body is IDENTICAL (start derived from the poll's stamp)", w1 == w2 == w3, (w1, w2, w3))
w4 = app.timestamp_ages({"states": {"a": entry(now0 + 10, 210, 50)}}, now0 + 11)  # the next poll: ages moved by 10, the start did not
ok("the next poll (ages +10 s): still identical", w1 == w4, (w1, w4))
check("at0 never reaches the wire", "at0" in json.dumps(w1), False)
check("the start is the transcript's last write", w1["states"]["a"]["tx_age_t"], ts)
check("the detail's seconds counter is a token on the wire", w1["states"]["a"]["detail"], "busy marker on screen; transcript last write {tx_s}s ago (last row: assistant)")
d2 = app.timestamp_ages({"states": {"a": entry(now0 + 10, 210, 50)}}, now0 + 12)["states"]["a"]["detail"]
check("... the same token at another age", d2, w1["states"]["a"]["detail"])
long_ = app.timestamp_ages({"s": {"tx_age": 1800, "pane_idle_s": 7300, "detail": "x; NO transcript write for 30 min: long tool call or stuck; prompt ready, no output for 121 min"}}, now0)["s"]["detail"]
check("minute counters too", long_, "x; NO transcript write for {tx_m} min: long tool call or stuck; prompt ready, no output for {idle_m} min")
check("a detail with no age in its entry is left alone", app.timestamp_ages({"s": {"detail": "transcript last write 7s ago"}}, now0)["s"]["detail"], "transcript last write 7s ago")
app._AT_PREV.clear()
# a real event still moves the start
e1 = app.timestamp_ages({"s": entry(now0, 300)}, now0)["s"]["tx_age_t"]; e2 = app.timestamp_ages({"s": entry(now0 + 10, 3)}, now0 + 10)["s"]["tx_age_t"]
ok("the agent writes (tx_age resets): the start moves", e2 - e1 > 250, (e1, e2))
app._AT_PREV.clear()
# the ETag really matches (server level): a poller-style payload re-measured each tick
state = {"i": 0}
def payload():
    t = now0 + state["i"]; tp = now0 + 10 * (state["i"] // 10)   # the poller measures every 10 s; the transcript's last write stays at now0 - 200
    return {"generated": t, "states": {"a": entry(tp, 200 + (tp - now0), 40 + (tp - now0))}}
bodies = []
for i in (1, 4, 7, 12, 15, 18):
    state["i"] = i; p = payload(); w = app.timestamp_ages(p, p["generated"]); w.pop("generated"); bodies.append(json.dumps(w, sort_keys=True))   # `generated` rides in a header, outside the body
check("six polls over 18 s of a working agent: one distinct body (all would 304)", len(set(bodies)), 1)

# ---------------------------------------------------------------- page
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip browser part: no playwright"); sys.exit(1 if bad else 0)
PORT = free_port()
fx = subprocess.Popen([sys.executable, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "fixture.py"), "--port", str(PORT)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
try:
    import urllib.request
    for _ in range(60):
        try: urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/sessions", timeout=1); break
        except Exception: time.sleep(0.2)
    with sync_playwright() as p:
        b = p.chromium.launch(); pg = b.new_page(viewport={"width": 1300, "height": 900}); errs = []; seen = []
        pg.on("pageerror", lambda e: errs.append(str(e)))
        pg.on("request", lambda r: seen.append(r.headers.get("x-viewer-idle")) if "/api/state" in r.url else None)
        pg.goto(f"http://127.0.0.1:{PORT}/"); pg.wait_for_function("typeof idleEvery==='function' && document.querySelectorAll('#tb tr.row').length>0", timeout=30000); pg.wait_for_timeout(1500)
        ok("page: /api/state carries X-Viewer-Idle", all(x is not None for x in seen) and len(seen) >= 1, seen[:3])
        ev = pg.evaluate
        check("page: active -> 10 s poll", ev("idleEvery(10000)"), 10000)
        ev("lastTouch=Date.now()-200000"); check("page: idle 200 s -> 30 s poll", ev("idleEvery(10000)"), 30000)
        ev("lastTouch=Date.now()-1000000"); check("page: idle 1000 s -> 60 s poll", ev("idleEvery(10000)"), 60000)
        check("page: fast mode (2 s) also backs off when idle", ev("idleEvery(2000)"), 60000)
        ev("lastTouch=Date.now()-200000"); pg.mouse.move(100, 100); pg.mouse.move(120, 130); pg.wait_for_timeout(300)
        check("page: touching the page = active again at once", ev("idleEvery(10000)"), 10000)
        r = ev("(()=>{const o={a:{tx_age_t:1000-7,pane_idle_t:1000-130,detail:'busy; transcript last write {tx_s}s ago; no output for {idle_m} min'}};rehydrateAges(o,1000);const first=o.a.detail;rehydrateAges(o,1010);return [first,o.a.detail,o.a._dt]})()")
        check("page: the detail counters are filled from the entry's own ages, and keep moving on a cached body", r, ["busy; transcript last write 7s ago; no output for 2 min", "busy; transcript last write 17s ago; no output for 2 min", "busy; transcript last write {tx_s}s ago; no output for {idle_m} min"])
        check("page: a plain detail is untouched", ev("(()=>{const o={a:{tx_age_t:1,detail:'plain text'}};rehydrateAges(o,10);return o.a.detail})()"), "plain text")
        cold = []
        pg.on("request", lambda r: cold.append(r.headers.get("x-state-cold")) if "/api/state" in r.url else None)
        ev("loadState()"); pg.wait_for_timeout(500)
        check("page: a later poll does not ask for the kept state", cold[-1:], [None])
        n = len(cold); ev("document.dispatchEvent(new Event('visibilitychange'))"); pg.wait_for_timeout(800)
        check("page: brought back to the front, the next state request does (cold)", cold[n:n + 1], ["1"])
        ok("no page errors", not page_errors(errs), page_errors(errs)[:3])
        b.close()
finally:
    fx.terminate()
sys.exit(1 if bad else 0)
