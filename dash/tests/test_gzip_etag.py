#!/usr/bin/env python3
"""M19 item 4: JSON/HTML responses are gzipped when the client accepts it (the page + /api/sessions + /api/state were 1.3 MB per load, uncompressed), and /api/state and
/api/sessions carry an ETag with 304 on If-None-Match (the page sends it itself; Cache-Control stays no-store). Plain clients (no Accept-Encoding) still get plain bytes."""
import _bootstrap  # isolate the host profile/DB before importing the app
import gzip, http.client, json, os, subprocess, sys, time, threading, http.server
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:84} -> {got!r}"[:210] + ("" if ok else f"   expected {want!r}"))
now = int(time.time())
rows = [{"name": f"agent-{k}", "engine": "claude", "cwd": "/tmp/" + "x" * 40, "mapping_uuid": "", "fleet": "t", "state": "live", "flags": [], "loc": "linux/user", "ram_mb": 10, "procs": 1,
         "junk": False, "msg_ts": now, "tx_bytes": 1, "tx_mtime": now, "age_ts": now, "age_src": "message", "age_txt": "", "model": "m", "live_uuid": "unknown"} for k in range(60)]
app.CACHE["data"] = {"generated": now, "map_dir": "x", "counts": {}, "rows": rows}; app.CACHE["t"] = time.time() + 10**9
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
port = srv.server_address[1]
def get(path, **h):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10); c.request("GET", path, headers=h); r = c.getresponse(); b = r.read(); return r.status, dict((k.lower(), v) for k, v in r.getheaders()), b
st, hd, b = get("/api/sessions")
check("plain client (no Accept-Encoding): plain JSON, no Content-Encoding", (st, "content-encoding" in hd, json.loads(b)["rows"][0]["name"]), (200, False, "agent-0"))
plain_len = len(b)
st, hd, b = get("/api/sessions", **{"Accept-Encoding": "gzip, deflate, br"})
check("gzip client: Content-Encoding gzip, Vary set, body decodes to the same JSON", (st, hd.get("content-encoding"), "accept-encoding" in hd.get("vary", "").lower(), len(json.loads(gzip.decompress(b))["rows"])), (200, "gzip", True, 60))
check("...and it is much smaller (>= 5x on repetitive session rows)", plain_len / len(b) >= 5, True)
check("Content-Length matches the compressed body", int(hd["content-length"]), len(b))
check("Cache-Control stays no-store (private data never lands in the HTTP cache)", hd.get("cache-control"), "no-store")
tag = hd.get("etag")
check("/api/sessions carries an ETag", bool(tag), True)
st, hd2, b2 = get("/api/sessions", **{"Accept-Encoding": "gzip", "If-None-Match": tag})
check("If-None-Match with that ETag -> 304, no body", (st, b2), (304, b""))
app.CACHE["data"] = dict(app.CACHE["data"], rows=rows[:5])
st, hd3, b3 = get("/api/sessions", **{"Accept-Encoding": "gzip", "If-None-Match": tag})
check("changed payload -> 200 and a new ETag", (st, hd3.get("etag") != tag, len(json.loads(gzip.decompress(b3))["rows"])), (200, True, 5))
st, hd, b = get("/", **{"Accept-Encoding": "gzip"})
check("the page itself (text/html, 300 KB) is gzipped", (st, hd.get("content-encoding"), b"<html" in gzip.decompress(b).lower()), (200, "gzip", True))
st, hd, b = get("/api/chat?name=nope", **{"Accept-Encoding": "gzip"})
check("a small JSON error reply is left plain (under 1 KB)", ("content-encoding" in hd, st), (False, 404))
st, hd, b = get("/", **{"Accept-Encoding": "gzip", "If-None-Match": tag})
check("the page is not ETag'd (only /api/state and /api/sessions)", (st, "etag" in hd), (200, False))
sys.exit(1 if bad else 0)
