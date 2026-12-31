#!/usr/bin/env python3
"""Idle-tab traffic (M25: 85.7 KB/min vs 39.0): every steady poll must answer 304 when nothing REAL changed. /api/sessions: RAM on a rounding boundary does not flip the wire figure (hysteresis);
a real change still moves it. /api/prompts: age_s (ticks every second) is off the wire when `since` is there, so an unchanged list is a 304; the page counts the wait from `since`. /api/dock and /api/favs
carry an ETag (304 on a match); the page polls the dock through efetch (If-None-Match); the prompts poll is every 30 s while nothing waits and its tab is closed."""
from _page import page_source
import _bootstrap  # isolate the host profile/DB before importing the app
import http.client, http.server, json, os, sys, tempfile, threading, time
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import app
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:100} -> {got!r}"[:230] + ("" if ok else f"   expected {want!r}"))
app._RAMQ.clear()
seq = [app.ram_hold("a", v) for v in (600, 575, 612, 560, 624, 601)]
check("RAM hysteresis: a value jittering around a rounding boundary keeps ONE figure on the wire", set(seq), {600})
check("... a real change (a full step away) moves it", (app.ram_hold("a", 660), app.ram_hold("a", 661)), (650, 650))
check("... small RAM (<500): 10 MB steps, jitter under a step holds, a full step moves", (app.ram_hold("b", 123), app.ram_hold("b", 126), app.ram_hold("b", 128), app.ram_hold("b", 141)), (120, 120, 120, 140))
check("... under 50 MB or a non-number is passed through and forgotten", (app.ram_hold("c", 12), app.ram_hold("c", None), "c" in app._RAMQ), (12, None, False))
a, _ = app.stable_sessions({"generated": 1, "rows": [{"name": "x", "ram_mb": 600}], "counts": {"ram_mb": 600}})
b, _ = app.stable_sessions({"generated": 2, "rows": [{"name": "x", "ram_mb": 574}], "counts": {"ram_mb": 574}})
check("stable_sessions: two polls with only boundary jitter are byte-identical", json.dumps(a) == json.dumps(b), True)
# prompts + dock over HTTP
app.prompts_feature = lambda: True
app._PRM.update(t=time.monotonic() + 10**6, ok=True, warn=[], busy=False, rows=[{"target": "t1", "name": "t1", "host": "", "since": time.time() - 100, "age_s": 100, "tail": "x", "options": [], "hash": "h"}])
app.DOCK_FILE = os.path.join(tempfile.mkdtemp(), "dock.json"); app.known_rows = lambda: {}; app.tmux_sessions = lambda: {}; app.SENDLOG = os.path.join(tempfile.mkdtemp(), "sends.jsonl")
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
def get(path, **h):
    c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1]); c.request("GET", path, headers=h); r = c.getresponse(); return r.status, {k.lower(): v for k, v in r.getheaders()}, r.read()
st, h1, b1 = get("/api/prompts")
j = json.loads(b1)
check("/api/prompts: 200 with an ETag, age_s is NOT on the wire (since is)", (st, "etag" in h1, "age_s" in j["rows"][0], j["rows"][0]["since"] > 0), (200, True, False, True))
app._PRM["rows"][0]["age_s"] = 101
st, h2, b2 = get("/api/prompts", **{"If-None-Match": h1["etag"]})
check("/api/prompts: a second later (age_s ticked) an unchanged list is a 304 with no body", (st, b2), (304, b""))
app._PRM["rows"][0]["tail"] = "different screen"
st, h3, b3 = get("/api/prompts", **{"If-None-Match": h1["etag"]})
check("/api/prompts: a REAL change is a 200 again", (st, json.loads(b3)["rows"][0]["tail"]), (200, "different screen"))
app._PRM["rows"][0].pop("since")
st, _, b4 = get("/api/prompts")
check("/api/prompts: a row without `since` keeps its age_s (nothing else to count from)", json.loads(b4)["rows"][0]["age_s"], 101)
st, d1, _ = get("/api/dock")
st2, d2, b = get("/api/dock", **{"If-None-Match": d1["etag"]})
check("/api/dock: ETag, and 304 when nothing changed", (st, "etag" in d1, st2, b), (200, True, 304, b""))
app.dock_set({"seen": {"idle-traffic-bot": int(time.time())}})
st3, _, _ = get("/api/dock", **{"If-None-Match": d1["etag"]})
check("/api/dock: a dock change is a 200 again", st3, 200)
st, f1, _ = get("/api/favs"); st2, _, b = get("/api/favs", **{"If-None-Match": f1["etag"]})
check("/api/favs: ETag + 304", (st, st2, b), (200, 304, b""))
srv.shutdown()
html = page_source()
check("page: the dock poll goes through efetch (If-None-Match)", ('dkApply(await efetch("/api/dock"),t0)' in html, 'fetch("/api/dock",{cache:"no-store"})' in html), (True, False))
check("page: the dock poll is every 5 s in use, 30 s once untouched for 30 s (M26: was 20 requests/min idle)", ("idleS()>=30?30000:5000" in html and "setInterval(()=>{if(vis())dkPoll()},3000)" not in html), True)
check("page: the favs poll goes through efetch (304 when unchanged), not a bare fetch", ('efetch("/api/favs")' in html and 'fetch("/api/favs",{cache:"no-store"})' not in html), True)
check("page: the prompt wait is counted from `since`, the poll slows to 30 s when idle", ("prmAge" in html and "++prmTick%3===0" in html), True)
print("all passed" if not bad else f"{bad} FAILED"); sys.exit(1 if bad else 0)
