#!/usr/bin/env python3
"""Reload weight: the page's ETag cache (ETC) lived in JS memory only (the HTTP cache is no-store), so every reload re-downloaded /api/state + /api/sessions (~200 KB gz). Now both bodies are kept in
sessionStorage when the page is left/hidden and offered back ONCE on the next load as the If-None-Match / X-Delta-Base base: an unchanged server answers 304 (0 B). Hard rule: ANY doubt = a plain full
fetch. One check per fallback: another build, another format version, too old, not JSON, wrong shape; and a stored base the delta cannot be applied to is retried once without it."""
from _pageerr import page_errors
import _bootstrap  # isolate the host profile/DB before importing the app
import http.server, json, os, sys, threading, time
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
def mk(n): return {"name": n, "engine": "claude", "cwd": "/tmp", "mapping_uuid": "", "fleet": "t", "state": "live", "flags": [], "loc": "linux/user", "ram_mb": 10, "procs": 1, "junk": False, "msg_ts": now, "tx_bytes": 1, "tx_mtime": now, "age_ts": now, "age_src": "message", "age_txt": "", "model": "m", "live_uuid": "unknown"}
app.CACHE["data"] = {"generated": now, "map_dir": "x", "counts": {}, "rows": [mk("abot"), mk("bbot")]}; app.CACHE["t"] = time.time() + 10**9
app.tmux_sessions = lambda: {"abot": 1, "bbot": 1}
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
B = f"http://127.0.0.1:{srv.server_address[1]}"
with sync_playwright() as p:
    br = p.chromium.launch(); pg = br.new_page(viewport={"width": 1440, "height": 900}); errs = []; pg.on("pageerror", lambda e: errs.append(str(e)))
    log = []   # (path, if-none-match header, status)
    pend = {}
    def on_req(r):
        if r.url.split("?")[0].endswith(("/api/state", "/api/sessions")) and "?" not in r.url: pend[r] = (r.url.replace(B, ""), r.headers.get("if-none-match"))
    def on_resp(r):
        k = r.request
        if k in pend: log.append((*pend.pop(k), r.status))
    pg.on("request", on_req); pg.on("response", on_resp)
    def boot():
        log.clear(); pg.goto(B + "/"); pg.wait_for_function("window.__dkReady&&rows.length>=2", timeout=30000); pg.wait_for_timeout(800)
    def first(path): return next((x for x in log if x[0] == path), None)
    def store_and_leave(mutate=None):   # leave the page (pagehide saves), optionally damage what was stored, come back
        pg.goto(B + "/fonts/OFL.txt")
        if mutate: pg.evaluate(mutate)
    boot()
    check("first ever load: no stored base, both full 200s without If-None-Match", (first("/api/state")[1:], first("/api/sessions")[1:]), ((None, 200), (None, 200)))
    store_and_leave(); stored = pg.evaluate("[sessionStorage.getItem('etc:/api/state')!==null, sessionStorage.getItem('etc:/api/sessions')!==null]")
    check("leaving the page stored both bodies", stored, [True, True])
    boot()
    check("after a reload the first polls carry the stored ETag and an unchanged server answers 304 (0 B)", ((first("/api/state")[1] is not None, first("/api/state")[2]), (first("/api/sessions")[1] is not None, first("/api/sessions")[2])), ((True, 304), (True, 304)))
    check("the page is fully drawn from the stored bodies (rows there)", pg.evaluate("rows.length"), 2)
    # the answer to a stored-base request (a 304 comes back FAST) must not be drawn before the page has loaded: drawing 1 MB of rows before DOMContentLoaded/load moved warm-reload p90 200 -> 680 ms
    pg.add_init_script("window.__r={};addEventListener('DOMContentLoaded',()=>{window.__r.dcl=typeof rows!=='undefined'?rows.length:0});addEventListener('load',()=>{window.__r.load=typeof rows!=='undefined'?rows.length:0})")
    store_and_leave(); boot()
    check("the stored-base answer is drawn only AFTER the load event (no rows at DOMContentLoaded/load), then the page fills", (pg.evaluate("window.__r.dcl"), pg.evaluate("window.__r.load"), pg.evaluate("rows.length")), (0, 0, 2))
    check("a stored base is read ONCE (storage emptied until the page is left again)", pg.evaluate("[sessionStorage.getItem('etc:/api/state'),sessionStorage.getItem('etc:/api/sessions')]"), [None, None])
    cases = {
        "another build (a deploy/restart)": "(()=>{for(const k of ['etc:/api/state','etc:/api/sessions']){const o=JSON.parse(sessionStorage.getItem(k));o.build='other';sessionStorage.setItem(k,JSON.stringify(o))}})()",
        "another format version": "(()=>{for(const k of ['etc:/api/state','etc:/api/sessions']){const o=JSON.parse(sessionStorage.getItem(k));o.v=99;sessionStorage.setItem(k,JSON.stringify(o))}})()",
        "older than 10 minutes": "(()=>{for(const k of ['etc:/api/state','etc:/api/sessions']){const o=JSON.parse(sessionStorage.getItem(k));o.t=Date.now()-11*60000;sessionStorage.setItem(k,JSON.stringify(o))}})()",
        "not valid JSON": "(()=>{for(const k of ['etc:/api/state','etc:/api/sessions'])sessionStorage.setItem(k,'{not json')})()",
        "wrong shape (sessions without rows, state an array)": "(()=>{const a=JSON.parse(sessionStorage.getItem('etc:/api/sessions'));a.j={};sessionStorage.setItem('etc:/api/sessions',JSON.stringify(a));const b=JSON.parse(sessionStorage.getItem('etc:/api/state'));b.j=[1];sessionStorage.setItem('etc:/api/state',JSON.stringify(b))})()",
        "no ETag": "(()=>{for(const k of ['etc:/api/state','etc:/api/sessions']){const o=JSON.parse(sessionStorage.getItem(k));o.etag='';sessionStorage.setItem(k,JSON.stringify(o))}})()",
    }
    for name, js in cases.items():
        store_and_leave(js); boot()
        st, se = first("/api/state"), first("/api/sessions")
        check(f"doubt: {name} -> a plain full fetch (no If-None-Match, 200) and the page still works", (st[1:], se[1:], pg.evaluate("rows.length")), ((None, 200), (None, 200), 2))
    # a stored base the delta cannot be applied to: the answer claims to be a delta that breaks applyDelta -> one retry WITHOUT the base
    store_and_leave(); boot(); store_and_leave()
    state = {"n": 0}
    def bad_delta(route):
        state["n"] += 1
        if state["n"] == 1: route.fulfill(status=200, content_type="application/json", headers={"ETag": '"zz"'}, body=json.dumps({"_delta": 1, "gone": 5}))
        else: route.continue_()
    pg.route("**/api/state", bad_delta)
    boot()
    for _ in range(40):
        if len([x for x in log if x[0] == "/api/state"]) >= 2: break
        pg.wait_for_timeout(250)
    sts = [x for x in log if x[0] == "/api/state"]
    print("  state requests:", sts)
    check("a stored base whose delta cannot be applied: retried once WITHOUT it (second request has no If-None-Match) and the page works", (sts[0][1] is not None, sts[1][1], pg.evaluate("rows.length")), (True, None, 2))
    check("no page errors", page_errors(errs), [])
    br.close()
sys.exit(1 if bad else 0)
