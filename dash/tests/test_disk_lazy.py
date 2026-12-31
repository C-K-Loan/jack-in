#!/usr/bin/env python3
"""First-load weight: /api/disk was fetched 2.5 s after EVERY page load (38 KB gz) for one 'Disk:' line of the Org panel, and had no ETag so its 5-minute refresh re-sent it whole. Now (server) /api/disk?part=orgs
is a slim body (folder, org, bytes, hosts, at; nothing that ticks) that carries an ETag and answers 304 when the disk figures have not changed, and the full /api/disk is unchanged for /state; (page) the
disk is fetched only when an org panel is first drawn (diskLine), never at load, and the refresh asks with If-None-Match."""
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
app._DISK["hosts"] = {"here": {"orgs": {"alpha": {"bytes": 6000, "at": now - 100, "projects": {"p1": 4000, "p2": 2000}}}, "pass": {}}}
def mk(n): return {"name": n, "engine": "claude", "cwd": "/tmp", "mapping_uuid": "", "fleet": "t", "state": "live", "flags": [], "loc": "linux/user", "ram_mb": 10, "procs": 1, "junk": False, "msg_ts": now, "tx_bytes": 1, "tx_mtime": now, "age_ts": now, "age_src": "message", "age_txt": "", "model": "m", "live_uuid": "unknown"}
app.CACHE["data"] = {"generated": now, "map_dir": "x", "counts": {}, "rows": [mk("abot")]}; app.CACHE["t"] = time.time() + 10**9
app.tmux_sessions = lambda: {"abot": 1}
app.known_rows = lambda: {"abot": {"name": "abot", "engine": "claude", "mapping_uuid": "u-abot"}}
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
port = srv.server_address[1]; B = f"http://127.0.0.1:{port}"
def get(path, inm=None):
    c = http.client.HTTPConnection("127.0.0.1", port); c.request("GET", path, headers={"If-None-Match": inm} if inm else {}); r = c.getresponse(); b = r.read()
    h = {k.lower(): v for k, v in r.getheaders()}; c.close(); return r.status, h, b
# ---- server
st, h, b = get("/api/disk?part=orgs"); j = json.loads(b)
check("slim body: just orgs, each folder/org/bytes/hosts/at (no age_s, projects, junk, proc)", (sorted(j), sorted(j["orgs"][0])), (["orgs"], ["at", "bytes", "folder", "hosts", "org"]))
check("slim body has an ETag", bool(h.get("etag")), True)
time.sleep(1.2)
st2, h2, b2 = get("/api/disk?part=orgs")
check("nothing in it ticks: a second request a second later has the SAME ETag and body", (h2.get("etag") == h.get("etag"), b2 == b), (True, True))
st3, h3, b3 = get("/api/disk?part=orgs", inm=h["etag"])
check("If-None-Match with that ETag answers 304 and no body", (st3, len(b3)), (304, 0))
app._DISK["hosts"]["here"]["orgs"]["alpha"]["bytes"] = 7000
st4, h4, b4 = get("/api/disk?part=orgs", inm=h["etag"])
check("a changed figure answers 200 with the new body (new ETag)", (st4, json.loads(b4)["orgs"][0]["bytes"], h4.get("etag") != h.get("etag")), (200, 7000, True))
st5, h5, b5 = get("/api/disk"); full = json.loads(b5)
check("the full /api/disk (the /state page) is unchanged: orgs with age_s + projects, fleets, proc", (st5, "proc" in full, "fleets" in full, "age_s" in full["orgs"][0], "projects" in full["orgs"][0]), (200, True, True, True, True))
# ---- page
with sync_playwright() as p:
    br = p.chromium.launch(); pg = br.new_page(viewport={"width": 1440, "height": 900}); errs = []; pg.on("pageerror", lambda e: errs.append(str(e)))
    reqs = []; stat = []
    pg.on("request", lambda r: reqs.append(r.url.replace(B, "")) if "/api/disk" in r.url else None)
    pg.on("response", lambda r: stat.append(r.status) if "/api/disk" in r.url else None)
    pg.goto(B + "/"); pg.wait_for_function("window.__dkReady", timeout=30000); pg.wait_for_timeout(4500)
    check("page load: NO /api/disk request (it used to fire 2.5 s after load)", reqs, [])
    pg.evaluate("diskLine('alpha')"); pg.wait_for_function("DISKV&&DISKV.orgs.length===1", timeout=15000)
    check("drawing an org panel fetches it, once, the slim form", reqs, ["/api/disk?part=orgs"])
    line = pg.evaluate("diskLine('alpha')")
    check("the Disk line is drawn from it: size, folder and 'measured <age> ago' worked out from `at`", ("7 kB" in line, "~/Agent/alpha" in line, bool(__import__("re").search(r"measured (1m|2m|\d+s) ago", line)), "/state#disk-h" in line), (True, True, True, True))
    pg.evaluate("loadDisk()"); pg.wait_for_function("DISKV", timeout=5000); pg.wait_for_timeout(500)
    check("the refresh asks with If-None-Match and an unchanged disk answers 304", stat[-1], 304)
    check("no page errors", page_errors(errs), [])
    br.close()
sys.exit(1 if bad else 0)
