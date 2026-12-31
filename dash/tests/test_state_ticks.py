#!/usr/bin/env python3
"""M21: /api/state got 0 of 59 304s on the live dash: besides age_s, per-agent tx_age / pane_idle_s and the summarizer / replica ages tick every second. They become epoch starts
(tx_age_t, pane_idle_t, newest_summary_age_t, replica_age_t); starts with no source stamp are held (+-AT_HOLD_S) so the int-truncated wobble does not flip the body; the page rebuilds them."""
import _bootstrap  # isolate the host profile/DB before importing the app
import json, os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:86} -> {got!r}"[:210] + ("" if ok else f"   expected {want!r}"))
def payload(now, tx=300, idle=45, rep=47.3, summ=3811430):
    return {"states": {"a": {"state": "working", "tx_age": tx, "pane_idle_s": idle, "since": 1000}}, "summarizer": {"newest_summary_age_s": summ}, "fleet_reports_db": {"replica_age_s": rep}}
app._AT_PREV.clear()
now = 1_800_000_000
o1 = app.timestamp_ages(payload(now), now)
s = o1["states"]["a"]
check("tick keys become epoch starts, the age keys are gone", (s["tx_age_t"], s["pane_idle_t"], "tx_age" in s, "pane_idle_s" in s), (now - 300, now - 45, False, False))
check("summarizer + replica ages too", (o1["summarizer"]["newest_summary_age_t"], o1["fleet_reports_db"]["replica_age_t"]), (now - 3811430, round(now - 47.3)))
# the next poll: 4 s later, ages advanced by 4 but int truncation wobbles +-1
o2 = app.timestamp_ages(payload(now + 4, tx=304, idle=48, rep=51.3, summ=3811434), now + 4)
o3 = app.timestamp_ages(payload(now + 9, tx=310, idle=55, rep=56.3, summ=3811440), now + 9)
check("polls 4 s / 9 s later (ages +4/+5, wobble within 2 s): the body is IDENTICAL", json.dumps(o1, sort_keys=True) == json.dumps(o2, sort_keys=True) == json.dumps(o3, sort_keys=True), True)
o4 = app.timestamp_ages(payload(now + 12, tx=2, idle=1), now + 12)
check("a real event (tx_age resets: the agent wrote) moves the start", o4["states"]["a"]["tx_age_t"], now + 10)
src = payload(now)
app.timestamp_ages(src, now)
check("the input (memoized) is not mutated", src["states"]["a"]["tx_age"], 300)
check("an age of ~0 -> null start (the page reads 0)", app.timestamp_ages({"tx_age": 0}, now)["tx_age_t"], None)
app._AT_PREV.clear()
# page
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip browser part: no playwright"); sys.exit(1 if bad else 0)
import threading
# The dash's own server class (QuietServer: a browser hanging up mid-response is silent, not a BrokenPipe traceback), and its handler threads are NOT daemons: server_close() below joins them. A plain
# ThreadingHTTPServer with daemon handlers let one still be printing a BrokenPipe traceback while the interpreter shut down, which aborts the process ("Fatal Python error: _enter_buffered_busy ... daemon threads", the train FAIL).
srv = app.QuietServer(("127.0.0.1", 0), app.H); srv.daemon_threads = False
serving = threading.Thread(target=srv.serve_forever); serving.start()
try:
    with sync_playwright() as p:
        b = p.chromium.launch(); pg = b.new_page()
        pg.goto(f"http://127.0.0.1:{srv.server_address[1]}/")
        pg.wait_for_function("typeof rehydrateAges==='function'", timeout=30000)
        r = pg.evaluate("(()=>{const o={states:{a:{tx_age_t:900,pane_idle_t:990,q:1}},summarizer:{newest_summary_age_t:0},fleet_reports_db:{replica_age_t:null}};rehydrateAges(o,1000);return [o.states.a.tx_age,o.states.a.pane_idle_s,o.summarizer.newest_summary_age_s,o.fleet_reports_db.replica_age_s]})()")
        check("page: every tick key rebuilt from its start (null -> 0)", r, [100, 10, 1000, 0])
        b.close()
finally:   # also after a browser error: the serving thread is no daemon, so without this the file would hang instead of failing
    srv.shutdown(); serving.join(); srv.server_close()   # every request thread has returned before the interpreter starts to shut down
sys.exit(1 if bad else 0)
