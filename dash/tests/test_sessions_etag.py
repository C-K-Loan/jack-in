#!/usr/bin/env python3
"""M20: /api/sessions never matched its ETag (generated + per-process RAM jitter changed every poll). `generated` rides in X-Generated, RAM is quantized, so a poll with no real change
is a 304. Also: the remote ssh refresh loop stops 45 s after the last poll (was 5 min) so a hidden/closed tab does not keep pulling ~600 KB per 30 s."""
import _bootstrap  # isolate the host profile/DB before importing the app
import http.client, http.server, json, os, sys, threading, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:86} -> {got!r}"[:210] + ("" if ok else f"   expected {want!r}"))
check("ram_step: small exact, <500 to 10, >=500 to 50, non-numbers untouched", [app.ram_step(v) for v in (12, 123, 126, 1234, None)], [12, 120, 130, 1250, None])
src = {"generated": 5, "map_dir": "/x", "counts": {"total": 3, "ram_mb": 1234}, "rows": [{"name": "a", "ram_mb": 301}, {"name": "b"}, {"name": "c", "ram_mb": None}]}
out, gen = app.stable_sessions(src)
check("generated leaves the body; rows ram quantized; counts.ram_mb quantized; a None ram row is fine", (gen, "generated" in out, out["rows"][0]["ram_mb"], out["counts"]["ram_mb"], out["rows"][2]["ram_mb"]), (5, False, 300, 1250, None))
check("the input (memoized) is not mutated", (src["generated"], src["rows"][0]["ram_mb"]), (5, 301))
n = [0]
def fake():
    n[0] += 1
    return {"generated": time.time(), "map_dir": "/x", "counts": {"total": 1, "ram_mb": 0}, "rows": [{"name": "a", "ram_mb": 300 + n[0] % 3, "state": "live"}]}
app.data = fake
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
port = srv.server_address[1]
def get(**h):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10); c.request("GET", "/api/sessions", headers=h); r = c.getresponse(); b = r.read(); return r.status, dict((k.lower(), v) for k, v in r.getheaders()), b
_, h1, b1 = get(); time.sleep(1.1); _, h2, b2 = get(); _, h3, b3 = get()
check("three polls (new generated + RAM jitter each time): identical body and ETag", (b1 == b2 == b3, h1["etag"] == h2["etag"] == h3["etag"]), (True, True))
check("X-Generated carries the (changing) time", (float(h1["x-generated"]) > 1e9, h1["x-generated"] != h2["x-generated"]), (True, True))
st, h4, b4 = get(**{"If-None-Match": h1["etag"]})
check("If-None-Match -> 304, no body, X-Generated still sent", (st, b4, "x-generated" in h4), (304, b"", True))
src2 = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app.py")).read()
check("remote loop watches for REMOTE_WATCH_S = 45 (an active viewer), not 300; an idle viewer widens it (M22 IDLE_STEPS)", (app.REMOTE_WATCH_S, app.IDLE_STEPS[-1][2], "VIEW[\"t\"] < watch" in src2), (45, 45, True))
sys.exit(1 if bad else 0)
