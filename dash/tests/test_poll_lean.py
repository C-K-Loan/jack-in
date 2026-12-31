#!/usr/bin/env python3
"""An open IDLE chat cost 21 KB/min, 87 % of it the page-level polls, not the chat. (1) While a full-screen chat is open and no fleet list is on screen (a phone, or the sidebar hidden) /api/sessions and
/api/state poll at most once a minute; the list showing again (leave the chat, sidebar back, a wider window) refreshes at once; with the list on screen the rate is the normal 15 s / 10 s. (2) A quiet-ish
fleet's /api/sessions delta was 2.9 KB: whole rows for the few agents whose transcript grew; now a row that exists on both sides travels as a field patch (X-Delta-V: 2), a new row whole, and an old page
(no header) still gets the row-level delta."""
from _pageerr import page_errors
import _bootstrap  # isolate the host profile/DB before importing the app
import http.client, http.server, json, os, sys, threading, time
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip: playwright not installed"); sys.exit(0)
import app
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:100} -> {got!r}"[:250] + ("" if ok else f"   expected {want!r}"))
now = int(time.time())
def mk(n, i=0): return {"name": n, "engine": "claude", "cwd": "/tmp", "mapping_uuid": "", "fleet": "t", "state": "live", "flags": [], "loc": "linux/user", "ram_mb": 10, "procs": 1, "junk": False, "msg_ts": now, "tx_bytes": 1000 + i, "tx_mtime": now, "age_ts": now, "age_src": "message", "age_txt": "", "model": "m", "live_uuid": "unknown", "pad": "x" * 200}
# ---- (2) the field-level delta
A = {"map_dir": "/m", "counts": {"total": 40}, "rows": [mk(f"a{i}", i) for i in range(40)]}
B = json.loads(json.dumps(A)); B["rows"][3]["tx_bytes"] += 99; B["rows"][3]["tx_mtime"] += 1; B["rows"][7]["state"] = "idle"; del B["rows"][9]["pad"]; B["rows"].append(mk("new1"))
d1, d2 = app.sessions_delta(A, B), app.sessions_delta(A, B, True)
check("row-level delta (no X-Delta-V) is unchanged: changed rows whole", (sorted(r["name"] for r in d1["rows"]["set"]), "patch" in d1["rows"]), (["a3", "a7", "a9", "new1"], False))
check("field delta: only the NEW row whole, existing rows as patches of their changed fields", (sorted(r["name"] for r in d2["rows"]["set"]), sorted(d2["rows"]["patch"]), d2["rows"]["patch"]["a3"], d2["rows"]["patch"]["a9"]), (["new1"], ["a3", "a7", "a9"], {"s": {"tx_bytes": 1102, "tx_mtime": now + 1}, "d": []}, {"s": {}, "d": ["pad"]}))
check("field delta is much smaller than the row delta", len(json.dumps(d2)) < len(json.dumps(d1)) * 0.6, True)
cur = {"v": A}
app.data = lambda: dict(cur["v"], generated=1.0)
app.CACHE["data"] = {"generated": now, "map_dir": "x", "counts": {}, "rows": [mk("abot"), mk("bbot")]}; app.CACHE["t"] = time.time() + 10**9
app.tmux_sessions = lambda: {"abot": 1, "bbot": 1}
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
port = srv.server_address[1]; B_ = f"http://127.0.0.1:{port}"
def get(**h):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10); c.request("GET", "/api/sessions", headers=h); r = c.getresponse(); b = r.read(); return r.status, dict((k.lower(), v) for k, v in r.getheaders()), b
app._SS.clear()
_, h1, b1 = get(); cur["v"] = B
_, h2, b2 = get(**{"If-None-Match": h1["etag"], "X-Delta-Base": h1["etag"]})
_, h3, b3 = get(**{"If-None-Match": h1["etag"], "X-Delta-Base": h1["etag"], "X-Delta-V": "2"})
check("over HTTP: an old page (no header) gets whole changed rows, a v2 page gets patches", ("patch" in json.loads(b2)["rows"], "patch" in json.loads(b3)["rows"], len(b3) < len(b2)), (False, True, True))
# ---- (1) the poll rate
cur["v"] = {"map_dir": "/m", "counts": {"total": 2}, "rows": [mk("abot"), mk("bbot")]}
DV = []
with sync_playwright() as p:
    br = p.chromium.launch(); errs = []
    def run(vp, title):
        pg = br.new_page(viewport=vp); pg.on("pageerror", lambda e: errs.append(str(e))); reqs = []
        pg.on("request", lambda r: reqs.append(r.url.split("?")[0].replace(B_, "")) if r.url.split("?")[0].endswith(("/api/sessions", "/api/state")) else None)
        pg.on("request", lambda r: DV.append(r.headers.get("x-delta-v")) if r.url.split("?")[0].endswith("/api/sessions") and r.headers.get("x-delta-base") else None)
        pg.clock.install(); pg.goto(B_ + "/"); pg.wait_for_function("window.__dkReady&&rows.length>=2", timeout=30000)
        return pg, reqs
    def n(reqs, path): return sum(1 for x in reqs if x == path)
    def spin(pg, secs):
        for _ in range(secs // 5): pg.clock.run_for(5000); pg.wait_for_timeout(60)
    def aged(pg):
        # listBack() skips a poll younger than 5 s. A fixed run_for(6000) is not enough: the hidden-list 60 s poll can land inside
        # that advance and stamp LASTP just under 5 s old, so the sidebar-back refresh skipped /api/state (flake: (True, False)).
        # Wait for the real condition instead: both polls older than 5 s on the page clock, and no request still in flight.
        for _ in range(30):
            pg.clock.run_for(1000); pg.wait_for_timeout(50)
            if pg.evaluate("Date.now()-LASTP.s>=6000&&Date.now()-LASTP.t>=6000"): break
        pg.wait_for_timeout(100)
    # list on screen (desktop): the normal rate
    pg, reqs = run({"width": 1440, "height": 900}, "desk"); pg.wait_for_timeout(300); r0 = (n(reqs, "/api/sessions"), n(reqs, "/api/state")); spin(pg, 60)
    check("list visible (desktop): /api/sessions >= 3 and /api/state >= 4 polls in 60 s", (n(reqs, "/api/sessions") - r0[0] >= 3, n(reqs, "/api/state") - r0[1] >= 4), (True, True))
    check("the page asks for the field-level sessions delta (X-Delta-V: 2 on a request that carries a base)", (len(DV) >= 1, set(DV)), (True, {"2"})); pg.close()
    # phone with a full chat open: at most one each per minute
    pg, reqs = run({"width": 400, "height": 800}, "phone"); pg.evaluate("openFullChat('abot')"); pg.wait_for_function("!!FULLCTX", timeout=20000); pg.wait_for_timeout(300)
    check("the phone full chat reports the list hidden", pg.evaluate("listHidden()"), True)
    r0 = (n(reqs, "/api/sessions"), n(reqs, "/api/state")); spin(pg, 120)
    s, t = n(reqs, "/api/sessions") - r0[0], n(reqs, "/api/state") - r0[1]
    check("list hidden (phone full chat): <= 2 /api/sessions and <= 2 /api/state in 120 s (was ~8 and ~12)", (s <= 2, t <= 2, s >= 1, t >= 1), (True, True, True, True))
    aged(pg)   # the last poll must be older than the 5 s "just refreshed" guard
    r1 = (n(reqs, "/api/sessions"), n(reqs, "/api/state")); pg.evaluate("fullReturn()"); pg.wait_for_timeout(500)
    check("leaving the chat (the list is back) refreshes both at once", (n(reqs, "/api/sessions") > r1[0], n(reqs, "/api/state") > r1[1], pg.evaluate("listHidden()")), (True, True, False)); pg.close()
    # desktop with the sidebar hidden and a full chat: hidden too; the sidebar back: at once
    pg, reqs = run({"width": 1440, "height": 900}, "desk-sb"); pg.evaluate("openFullChat('abot')"); pg.wait_for_function("!!FULLCTX", timeout=20000); pg.evaluate("sbToggle(true)")
    check("desktop full chat with the list visible: not hidden; sidebar hidden: hidden", (False, pg.evaluate("listHidden()")), (False, True)); spin(pg, 60)
    r1 = (n(reqs, "/api/sessions"), n(reqs, "/api/state")); spin(pg, 60)
    check("sidebar hidden: <= 1 /api/sessions and <= 1 /api/state per minute", (n(reqs, "/api/sessions") - r1[0] <= 1, n(reqs, "/api/state") - r1[1] <= 1), (True, True))
    aged(pg)
    r1 = (n(reqs, "/api/sessions"), n(reqs, "/api/state")); pg.evaluate("sbToggle(false)"); pg.wait_for_timeout(500)
    check("the sidebar back refreshes both at once", (n(reqs, "/api/sessions") > r1[0], n(reqs, "/api/state") > r1[1]), (True, True)); pg.close()
    # page: the field patch reproduces the server's body and an unknown row throws (efetch then retries without the base)
    pg = br.new_page(); pg.goto(B_ + "/"); pg.wait_for_function("typeof applySessionsDelta==='function'", timeout=30000)
    check("page: applySessionsDelta applies the field patches to the same body the server built", pg.evaluate("([a,d])=>applySessionsDelta(a,d)", [A, d2]) == B, True)
    check("page: a patch for an unknown row throws", pg.evaluate("([a,d])=>{try{applySessionsDelta(a,{...d,rows:{...d.rows,patch:{zzz:{s:{x:1},d:[]}}}});return 'no'}catch(e){return 'threw'}}", [A, d2]), "threw")
    check("no page errors", page_errors(errs), [])
    br.close()
sys.exit(1 if bad else 0)
