#!/usr/bin/env python3
"""M21: on a busy fleet the whole /api/state body never hashes the same twice (some agent always writes), so 0 of 59 polls were 304. The page now sends X-Delta-Base (its ETag); when the
server still holds that body it answers with only the changed top-level keys / single entries of the big dicts (fleet_reports, declared...), ETag = that of the FULL new body."""
import _bootstrap  # isolate the host profile/DB before importing the app
import http.client, http.server, json, os, sys, threading
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:86} -> {got!r}"[:210] + ("" if ok else f"   expected {want!r}"))
big = lambda n, v=0: {f"e{i}": {"text": "x" * 200, "v": v if i == 3 else 0} for i in range(n)}
A = {"declared": big(40), "fleet_reports": big(30), "counts": {"live": 3}, "gone_key": 1, "small": {"a": 1}}
B = json.loads(json.dumps(A)); B["declared"]["e3"]["v"] = 9; B["declared"]["new"] = {"text": "n"}; del B["declared"]["e7"]; B["counts"]["live"] = 4; del B["gone_key"]; B["small"] = {"a": 2}
d = app.state_delta(A, B)
check("entries of a big dict: only the changed/new ones in `set`, the removed in `del`", (sorted(d["sub"]["declared"]["set"]), d["sub"]["declared"]["del"], "fleet_reports" in d["sub"]), (["e3", "new"], ["e7"], False))
check("a small dict / scalar travels whole; a removed top key is listed", (d["set"], d["gone"]), ({"counts": {"live": 4}, "small": {"a": 2}}, ["gone_key"]))
check("the delta is a tiny fraction of the body", len(json.dumps(d)) < len(json.dumps(B)) * 0.05, True)
cur = {"v": A}
app.state_payload = lambda: cur["v"]
app.timestamp_ages = lambda o, now: o
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
port = srv.server_address[1]
def get(**h):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10); c.request("GET", "/api/state", headers=h); r = c.getresponse(); b = r.read(); return r.status, dict((k.lower(), v) for k, v in r.getheaders()), b
app._SB.clear()
st, h1, b1 = get()
check("first poll: full body, no delta", (st, "x-delta" in h1, json.loads(b1) == A), (200, False, True))
cur["v"] = B
st, h2, b2 = get(**{"If-None-Match": h1["etag"], "X-Delta-Base": h1["etag"]})
dj = json.loads(b2)
check("changed body + known base: 200 with X-Delta and a delta body (not the full one)", (st, h2.get("x-delta"), dj.get("_delta"), len(b2) < len(b1) * 0.1), (200, "1", 1, True))
_, h3, b3 = get()
check("the delta's ETag is the ETag of the FULL new body (what a plain poll gets)", h2["etag"] == h3["etag"], True)
check("a client asking with the new ETag gets 304", get(**{"If-None-Match": h2["etag"], "X-Delta-Base": h2["etag"]})[0], 304)
st, h4, b4 = get(**{"X-Delta-Base": '"nope"'})
check("unknown base: the full body", (st, "x-delta" in h4, json.loads(b4) == B), (200, False, True))
cur["v"] = {"declared": {k: {"text": "y" * 200} for k in big(40)}, "fleet_reports": {k: {"text": "y" * 200} for k in big(30)}, "counts": {"live": 9}, "small": {"a": 3}}   # nearly everything changed: a delta would not be smaller
st, h5, b5 = get(**{"X-Delta-Base": h2["etag"]})
check("a delta that is not clearly smaller is not used (full body)", (st, "x-delta" in h5, "_delta" in json.loads(b5)), (200, False, False))
check("only the newest SB_KEEP bodies are held", len(app._SB) <= app.SB_KEEP, True)
# page: applyDelta reproduces the server's new body
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip browser part: no playwright"); sys.exit(1 if bad else 0)
with sync_playwright() as p:
    b = p.chromium.launch(); pg = b.new_page()
    pg.goto(f"http://127.0.0.1:{port}/")
    pg.wait_for_function("typeof applyDelta==='function'", timeout=30000)
    got = pg.evaluate("([a,d])=>applyDelta(a,d)", [A, d])
    check("page: applyDelta(old, delta) == the new body", got == B, True)
    check("...and does not mutate the cached base", pg.evaluate("([a,d])=>{const s=JSON.stringify(a);applyDelta(a,d);return JSON.stringify(a)===s}", [A, d]), True)
    b.close()
sys.exit(1 if bad else 0)
