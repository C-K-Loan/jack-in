#!/usr/bin/env python3
"""/api/sessions delta (M21 follow-up): on a busy fleet some rows change every poll (a transcript grows), so the body never matches its ETag. The page sends X-Delta-Base; the server
answers only the changed rows (by name), the vanished names and, only when the sequence differs, the order; ETag = the full body's."""
import _bootstrap  # isolate the host profile/DB before importing the app
import http.client, http.server, json, os, sys, threading
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:86} -> {got!r}"[:210] + ("" if ok else f"   expected {want!r}"))
rows = lambda n: [{"name": f"a{i}", "state": "live", "tx_bytes": 1000 + i, "pad": "x" * 150} for i in range(n)]
A = {"map_dir": "/m", "counts": {"total": 60, "live": 5}, "rows": rows(60)}
B = json.loads(json.dumps(A)); B["rows"][3]["tx_bytes"] = 5; B["counts"]["live"] = 6
d = app.sessions_delta(A, B)
check("one changed row + counts: only those; no order, nothing removed", (d["rows"]["set"][0]["name"], len(d["rows"]["set"]), d["rows"]["del"], "order" in d["rows"], d["set"]), ("a3", 1, [], False, {"counts": B["counts"]}))
C = json.loads(json.dumps(B)); C["rows"].append({"name": "new", "state": "live"}); del C["rows"][10]
d2 = app.sessions_delta(B, C)
check("a new row + a vanished one: set has the new, del the name, the order is sent", ([r["name"] for r in d2["rows"]["set"]], d2["rows"]["del"], d2["rows"]["order"] == [r["name"] for r in C["rows"]]), (["new"], ["a10"], True))
cur = {"v": A}
app.data = lambda: dict(cur["v"], generated=1.0)
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
port = srv.server_address[1]
def get(**h):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10); c.request("GET", "/api/sessions", headers=h); r = c.getresponse(); b = r.read(); return r.status, dict((k.lower(), v) for k, v in r.getheaders()), b
app._SS.clear()
_, h1, b1 = get()
cur["v"] = B
st, h2, b2 = get(**{"If-None-Match": h1["etag"], "X-Delta-Base": h1["etag"]})
check("changed + known base: X-Delta and a delta body far smaller than the full one", (st, h2.get("x-delta"), json.loads(b2).get("_delta"), len(b2) < len(b1) * 0.1), (200, "1", 1, True))
_, h3, _b = get()
check("its ETag is the full new body's", h2["etag"] == h3["etag"], True)
check("unchanged + same base: 304", get(**{"If-None-Match": h2["etag"], "X-Delta-Base": h2["etag"]})[0], 304)
check("unknown base: full body", ("x-delta" in get(**{"X-Delta-Base": '"zz"'})[1]), False)
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip browser part: no playwright"); sys.exit(1 if bad else 0)
with sync_playwright() as p:
    b = p.chromium.launch(); pg = b.new_page()
    pg.goto(f"http://127.0.0.1:{port}/")
    pg.wait_for_function("typeof applySessionsDelta==='function'", timeout=30000)
    for old, new, dd, lab in ((A, B, d, "changed row"), (B, C, d2, "new + vanished + order")):
        check(f"page: applySessionsDelta reproduces the server's new body ({lab})", pg.evaluate("([a,d])=>applySessionsDelta(a,d)", [old, dd]) == new, True)
    b.close()
sys.exit(1 if bad else 0)
