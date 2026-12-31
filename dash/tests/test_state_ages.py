#!/usr/bin/env python3
"""/api/state stops ticking: every `age_s` becomes `age_t` (epoch start) so the body is identical between polls and the ETag matches (idle tab = 304 with no body, M20 bandwidth);
the page rebuilds age_s from age_t with its own clock corrected by the X-Server-Time header. Unit (transform), HTTP (ETag stable across seconds, 304, header) and page (rehydrate)."""
import _bootstrap  # isolate the host profile/DB before importing the app
import http.client, http.server, json, os, sys, threading, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:86} -> {got!r}"[:210] + ("" if ok else f"   expected {want!r}"))
src = {"inbox": {"items": [{"id": "a", "age_s": 125.4}, {"id": "b", "age_s": 0}]}, "fleet_reports": {"f": {"age_s": 3600, "stale": False}}, "other_age_s": 5, "x": [{"age_s": 0.5}], "flag": {"age_s": True}}
out = app.timestamp_ages(src, 10000)
check("age_s > 1 -> age_t (epoch start), age_s gone", (out["inbox"]["items"][0], out["fleet_reports"]["f"]), ({"id": "a", "age_t": 9875}, {"age_t": 6400, "stale": False}))
check("an age of ~0 -> age_t null (stable), the page reads it as 0", (out["inbox"]["items"][1]["age_t"], out["x"][0]["age_t"]), (None, None))
check("other keys (other_age_s) and a bool age_s are left alone", (out["other_age_s"], out["flag"]), (5, {"age_s": True}))
check("the input is NOT mutated (the memoized payload still serves nudge/digest code)", src["inbox"]["items"][0]["age_s"], 125.4)
check("same start, later 'now' -> same age_t (stable between polls)", app.timestamp_ages({"age_s": 100}, 5000)["age_t"] == app.timestamp_ages({"age_s": 102}, 5002)["age_t"], True)
# HTTP: two polls two seconds apart on the real handler
S1, S2 = float(int(time.time()) - 1000) + 0.1, float(int(time.time()) - 7200) + 0.2   # fixed start times; the ages tick
app.state_payload = lambda: {"inbox": {"items": [{"id": "a", "age_s": time.time() - S1}]}, "fleet_reports": {"f": {"age_s": time.time() - S2}}, "state_t": int(time.time()), "generated": time.time(), "pad": "x" * 2000}
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
port = srv.server_address[1]
def get(path, **h):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10); c.request("GET", path, headers=h); r = c.getresponse(); b = r.read(); return r.status, dict((k.lower(), v) for k, v in r.getheaders()), b
st, h1, b1 = get("/api/state"); time.sleep(2.1); st, h2, b2 = get("/api/state")
check("two polls 2 s apart: identical body, identical ETag", (b1 == b2, h1["etag"] == h2["etag"]), (True, True))
st, h3, b3 = get("/api/state", **{"If-None-Match": h1["etag"]})
check("state_t (the poller tick) is not in the body but in X-State-T, so it never breaks the ETag", ("state_t" not in json.loads(b1), int(h1["x-state-t"]) > 1e9, int(h2["x-state-t"]) >= int(h1["x-state-t"])), (True, True, True))
check("generated rides in X-Generated too (it changed on every poll)", ("generated" not in json.loads(b1), float(h1["x-generated"]) > 1e9), (True, True))
check("If-None-Match -> 304, no body, with X-Server-Time (clock correction rides outside the body)", (st, b3, abs(float(h3["x-server-time"]) - time.time()) < 5, "x-state-t" in h3), (304, b"", True, True))
body = json.loads(b1)
check("the payload has age_t and no ticking age_s", ("age_s" not in body["inbox"]["items"][0], body["inbox"]["items"][0]["age_t"] == round(S1)), (True, True))
# page
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip browser part: no playwright"); sys.exit(1 if bad else 0)
with sync_playwright() as p:
    b = p.chromium.launch(); pg = b.new_page()
    pg.goto(f"http://127.0.0.1:{port}/")
    pg.wait_for_function("typeof rehydrateAges==='function'", timeout=30000)
    r = pg.evaluate("(()=>{const o={items:[{age_t:1000},{age_t:null},{x:{age_t:1090}}]};rehydrateAges(o,1100);return [o.items[0].age_s,o.items[1].age_s,o.items[2].x.age_s]})()")
    check("page: age_s = now - age_t (never negative), null -> 0, nested objects too", r, [100, 0, 10])
    pg.evaluate("SKEW=0"); 
    r = pg.evaluate("(()=>{const o={age_t:Date.now()/1000+50};rehydrateAges(o,Date.now()/1000);return o.age_s})()")
    check("an age_t in the future (clock skew) clamps to 0", r, 0)
    b.close()
sys.exit(1 if bad else 0)
