#!/usr/bin/env python3
"""Dash review D8: every page load encoded the 400+ KB page string, hashed it and (the 8-entry gzip cache is shared with the polled JSON bodies, so the page was soon pushed out of it)
compressed it again at level 5. Now the page's bytes and its gzip (level 9) are made once per boot and served as they are.
 * same page as before, plain and gzip; the gzip is not larger than the level-5 one
 * a page load after 8 other bodies went through the gzip cache does NOT compress the page again
 * NO ETag on the page and Cache-Control no-store: the page carries the per-boot token and must not sit in a browser cache (cct-master's decision, 2026-12-06)
 * the precompressed body never leaks into another response on the same connection; SPA paths get the same page.
The numbers printed: ms per page load and compressions per load. Run with DASH_DIR=<another checkout>/dash for the 'before'."""
import _bootstrap  # isolate the host profile/DB before importing the app
import gzip, http.client, http.server, json, os, sys, threading, time
sys.path.insert(0, os.environ.get("DASH_DIR") or os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app
NEW = hasattr(app, "page_bytes")
bad = 0
def check(label, ok, extra=""):
    global bad
    if not NEW: return
    ok = bool(ok); bad += not ok
    print(("ok   " if ok else "FAIL ") + label, "" if ok else repr(extra)[:300])
C = {"n": 0}; real_compress = gzip.compress
class G:
    def __getattr__(self, k): return getattr(gzip, k)
    def compress(self, data, *a, **k):
        if len(data) > 100_000: C["n"] += 1
        return real_compress(data, *a, **k)
app.gzip = G()
now = int(time.time()); cur = {"k": 0}
app.state_payload = lambda: {"generated": now, "states": {f"a{i}": {"state": "idle", "detail": f"{cur['k']}" + "x" * 80} for i in range(40)}}
app.note_viewer = lambda *a, **k: None
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
port = srv.server_address[1]
def get(path="/", conn=None, **h):
    c = conn or http.client.HTTPConnection("127.0.0.1", port, timeout=10); c.request("GET", path, headers=h); r = c.getresponse(); b = r.read()
    if conn is None: c.close()
    return r.status, dict((k.lower(), v) for k, v in r.getheaders()), b
GZ = {"Accept-Encoding": "gzip"}
st, hd, plain = get("/"); st2, hd2, gz = get("/", **GZ)
check("plain page: the page itself, with the token, no Content-Encoding", st == 200 and plain == app._SPLIT[0].encode() and app.DASH_TOKEN.encode() in plain and "content-encoding" not in hd, (st, len(plain)))
check("gzip page: decodes to the same bytes, Content-Length right, Vary set", st2 == 200 and hd2.get("content-encoding") == "gzip" and gzip.decompress(gz) == plain and int(hd2["content-length"]) == len(gz) and "accept-encoding" in hd2.get("vary", "").lower(), hd2)
l5 = len(real_compress(plain, 5, mtime=0))
check(f"level 9, made once: {len(gz)} bytes, not larger than the level-5 body ({l5})", len(gz) <= l5, (len(gz), l5))
check("NO ETag on the page, Cache-Control no-store (the token must not sit in a browser cache); an If-None-Match gets the full page, never a 304", "etag" not in hd2 and hd2.get("cache-control") == "no-store" and get("/", **GZ, **{"If-None-Match": '"' + app.BUILD + '"'})[0] == 200, hd2)
def loads(n):
    """n page loads; between two loads 9 different state bodies go through the gzip cache (what a watched dash does within seconds)."""
    C["n"] = 0; tt = 0.0
    for _ in range(n):
        for _ in range(9):
            cur["k"] += 1; get("/api/state", **GZ)
        c0 = C["n"]; t = time.perf_counter(); get("/", **GZ); tt += time.perf_counter() - t; loads.page_c = getattr(loads, "page_c", 0) + (C["n"] - c0)
    return tt / n * 1000
loads.page_c = 0; ms = loads(15)
print(f"     {'after' if NEW else 'BEFORE (other code)'}: page load ({len(plain) // 1024} KB, gzip {len(gz) // 1024} KB) on a dash whose state is polled: {ms:.2f} ms per load, {loads.page_c / 15:.2f} compressions of the page per load")
check("a page load never compresses the page again, whatever went through the gzip cache in between", loads.page_c == 0, loads.page_c)
if NEW:
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    a = get("/", c, **GZ); b = get("/api/state", c, **GZ); d = get("/agent/some-name", c, **GZ); e = get("/api/chat?name=nope", c, **GZ)
    check("one connection, page then /api/state then an SPA path then an error: each gets its OWN body", gzip.decompress(a[2]) == plain and "states" in json.loads(gzip.decompress(b[2])) and gzip.decompress(d[2]) == plain and e[0] == 404 and b"nope" in e[2], (a[0], b[0], d[0], e[0]))
    old = app.HTML; app.HTML = old.replace("<title>", "<title>X-", 1); r = get("/", **GZ)
    check("a replaced HTML string is served (rebuilt once), not the old bytes", b"<title>X-" in gzip.decompress(r[2]), "")
    app.HTML = old
print(("FAILED" if bad else "all ok") if NEW else "(no checks: other code)"); sys.exit(1 if bad else 0)
