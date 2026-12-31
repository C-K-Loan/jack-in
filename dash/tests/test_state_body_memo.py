#!/usr/bin/env python3
"""Dash review D9: state_payload() is memoised for 1.5 s, but every /api/state request still walked the whole payload (timestamp_ages), serialised it (json.dumps) and hashed the body three
times (_maybe_delta, _emit, _gz), so N viewers and tabs paid N times for the same bytes; a poll that ends in a 304 paid all of it too. Now the served form (object, header values, body,
ETag) is kept for exactly that payload object, and the ETag is handed on instead of hashed again:
 * the same payload object: one walk, one dumps, one hash, however many requests; a NEW payload object: built again (never a stale body)
 * the responses are byte for byte what they were: 200 plain, 200 gzip, 304, delta (X-Delta) with the ETag of the full body, the two header values
 * /api/sessions (not memoised) hashes its body once instead of twice or three times.
The numbers printed are per request on a 300-row payload. Run with DASH_DIR=<another checkout>/dash to print them for other code (the 'before')."""
import _bootstrap  # isolate the host profile/DB before importing the app
import gzip, hashlib, http.client, http.server, json, os, sys, threading, time
sys.path.insert(0, os.environ.get("DASH_DIR") or os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app
NEW = hasattr(app, "_state_body")
bad = 0
def check(label, ok, extra=""):
    global bad
    if not NEW: return
    ok = bool(ok); bad += not ok
    print(("ok   " if ok else "FAIL ") + label, "" if ok else repr(extra)[:400])
now = int(time.time())
def payload(n=300, mark="a"):
    return {"generated": now, "state_t": now, "states": {f"agent-{k}": {"state": "working", "detail": mark + "x" * 120, "tx_age": 40 + k, "pane_idle_s": 3 + k, "tail": ["line " * 12] * 4} for k in range(n)},
            "inbox": {"items": [{"id": f"i{k}", "age_s": 100.0 + k * 10, "text": "t" * 200} for k in range(40)]}, "fleet_reports": {f"f{k}": {"age_s": 50.0 + k, "roadmap": [{"item": "r" * 80}] * 10} for k in range(20)}}
cur = {"v": payload()}
app.state_payload = lambda: cur["v"]
app.note_viewer = lambda *a, **k: None
N = {"ages": 0, "dumps": 0, "sha1": 0}
real_ages, real_dumps, real_sha1 = app.timestamp_ages, json.dumps, hashlib.sha1
def ages(obj, nw, _path="", _cur=None):
    if _cur is None: N["ages"] += 1
    return real_ages(obj, nw, _path, _cur)
class J:   # the app's own json / hashlib names, counted (the real modules stay untouched for the server thread's other users)
    def __getattr__(self, k): return getattr(json, k)
    def dumps(self, o, *a, **k):
        if isinstance(o, dict) and "states" in o: N["dumps"] += 1
        return real_dumps(o, *a, **k)
class Hh:
    def __getattr__(self, k): return getattr(hashlib, k)
    def sha1(self, b=b"", *a, **k):
        if len(b) > 50_000: N["sha1"] += 1
        return real_sha1(b, *a, **k)
app.timestamp_ages = ages; app.json = J(); app.hashlib = Hh()
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
port = srv.server_address[1]
def get(path="/api/state", **h):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10); c.request("GET", path, headers=h); r = c.getresponse(); b = r.read(); c.close(); return r.status, dict((k.lower(), v) for k, v in r.getheaders()), b
def zero(): N.update(ages=0, dumps=0, sha1=0)
st, hd, plain = get(); tag = hd["etag"]
want = real_dumps({k: v for k, v in real_ages(cur["v"], now).items() if k not in ("state_t", "generated")}).encode()
check("the plain body is the payload with its ages as start times, without the two header fields; the ETag is over it", st == 200 and plain == want and tag == '"' + real_sha1(plain).hexdigest()[:20] + '"', (st, len(plain), len(want)))
check("the poller tick and the generation time ride in headers", hd.get("x-state-t") == str(now) and hd.get("x-generated") == str(now), hd)
def bench(n, **h):
    zero(); t = time.perf_counter()
    for _ in range(n): get(**h)
    return (time.perf_counter() - t) / n * 1000, {k: v / n for k, v in N.items()}
tag_name = "after" if NEW else "BEFORE (other code)"
print(f"     {tag_name}: per /api/state request, one memoised payload of {len(plain) // 1024} KB (300 agents)")
res = {}
for label, h in (("304 (nothing changed, the usual poll)", {"Accept-Encoding": "gzip", "If-None-Match": tag}), ("200 gzip", {"Accept-Encoding": "gzip"}), ("200 plain", {})):
    ms, c = res[label] = bench(40, **h)
    print(f"       {label:40} {ms:6.2f} ms   payload walks {c['ages']:.2f}  json.dumps {c['dumps']:.2f}  sha1 of the body {c['sha1']:.2f}")
check("the same payload object, 120 requests of all three kinds: not walked, serialised or hashed again", all(c == {"ages": 0, "dumps": 0, "sha1": 0} for _, c in res.values()), res)
st, hd, b = get(**{"Accept-Encoding": "gzip"})
check("gzip: decodes to the same bytes, the same ETag, Content-Length right", st == 200 and gzip.decompress(b) == plain and hd["etag"] == tag and int(hd["content-length"]) == len(b) and hd.get("content-encoding") == "gzip", hd)
st, hd, b = get(**{"If-None-Match": tag})
check("304 on the ETag: no body, the header values still there", st == 304 and b == b"" and hd.get("x-generated") == str(now) and hd["etag"] == tag, (st, hd))
# a new payload object
old = cur["v"]; cur["v"] = payload(mark="b"); cur["v"]["states"]["agent-7"]["state"] = "idle"; zero()
st, hd2, b2 = get(**{"If-None-Match": tag})
check("a NEW payload object: built again (one walk, one dumps, one hash), 200 with a new ETag and the new content", st == 200 and hd2["etag"] != tag and json.loads(b2)["states"]["agent-7"]["state"] == "idle" and (not NEW or N == {"ages": 1, "dumps": 1, "sha1": 1}), (st, N))
cur["v"] = dict(cur["v"]); cur["v"]["states"] = dict(cur["v"]["states"], **{"agent-8": {**cur["v"]["states"]["agent-8"], "state": "blocked"}}); zero()
st, hd3, b3 = get(**{"Accept-Encoding": "gzip", "X-Delta-Base": hd2["etag"]})
d = json.loads(gzip.decompress(b3)) if hd3.get("content-encoding") == "gzip" else json.loads(b3)
full = get()[2]
check("a small change with X-Delta-Base: a delta body (X-Delta: 1), much smaller, and its ETag is the FULL body's", st == 200 and hd3.get("x-delta") == "1" and len(b3) < len(full) / 5 and hd3["etag"] == '"' + real_sha1(full).hexdigest()[:20] + '"' and "agent-8" in json.dumps(d), (hd3, len(b3)))
st, hd4, b4 = get(**{"If-None-Match": hd3["etag"], "X-Delta-Base": hd3["etag"]})
check("... and the next poll with that ETag is a 304", st == 304, st)
cur["v"] = old; st, hd5, b5 = get()
check("the earlier payload object comes back (a test fake): its own body again, never the other one's", st == 200 and b5 == plain and hd5["etag"] == tag, hd5.get("etag"))
# a write: every POST resets the payload memo (_SP), the next state_payload() is a NEW object, and the body must be that object's, at once
if NEW:
    real_inner = app._state_payload; K = {"n": 0}
    def inner(): K["n"] += 1; return payload(n=20, mark=f"gen{K['n']}-")
    app._state_payload = inner; app._SP["v"], app._SP["t"] = None, 0.0
    def sp_real():   # the app's own memoised state_payload, as it is in app.py
        nw = time.time()
        if app._SP["v"] is not None and nw - app._SP["t"] <= app.SP_MEMO_S: return app._SP["v"]
        with app._SP_LOCK:
            if app._SP["v"] is None or time.time() - app._SP["t"] > app.SP_MEMO_S: app._SP["v"], app._SP["t"] = app._state_payload(), time.time()
            return app._SP["v"]
    app.state_payload = sp_real
    b1 = get()[2]; t1 = get()[1]["etag"]; app._SP["t"] = 0.0; s2, h2, b2 = get(**{"If-None-Match": t1})
    check("after a write reset the payload memo: the very next poll with the old ETag is a 200 with the new state, never a 304", s2 == 200 and h2["etag"] != t1 and b"gen2-" in b2 and b"gen1-" in b1, (s2, K))
    # the swap is one step: many threads asking for two alternating payload objects never get the other one's body
    import threading as _th
    A, B = payload(n=30, mark="AAAA"), payload(n=30, mark="BBBB"); wrong = []; stop = [False]
    def hammer(obj, mark):
        while not stop[0]:
            body = app._state_body(obj)[2][0]
            if mark not in body: wrong.append(mark)
    ths = [_th.Thread(target=hammer, args=(o, m)) for o, m in ((A, b"AAAA"), (B, b"BBBB")) * 4]
    [x.start() for x in ths]; time.sleep(1.5); stop[0] = True; [x.join() for x in ths]
    check("8 threads asking for two different payload objects for 1.5 s: nobody ever gets the other payload's body", wrong == [], len(wrong))
    app._state_payload = real_inner
# /api/sessions: not memoised, but hashed once
rows = [{"name": f"agent-{k}", "engine": "claude", "cwd": "/tmp/" + "x" * 300, "mapping_uuid": "", "fleet": "t", "state": "live", "flags": [], "loc": "linux/host-c", "ram_mb": 10, "procs": 1, "junk": False, "msg_ts": now,
         "tx_bytes": 1, "tx_mtime": now, "age_ts": now, "age_src": "message", "age_txt": "", "model": "m", "live_uuid": "unknown"} for k in range(200)]
app.CACHE["data"] = {"generated": now, "map_dir": "x", "counts": {}, "rows": rows}; app.CACHE["t"] = time.time() + 10**9
get("/api/sessions", **{"Accept-Encoding": "gzip"}); zero(); st, hs, bs = get("/api/sessions", **{"Accept-Encoding": "gzip"}); n_s = N["sha1"]
print(f"       /api/sessions 200 gzip: sha1 of the body {n_s} per request")
check("/api/sessions: the body is hashed once per request (was three times), same ETag as the plain body's hash", n_s == 1 and hs["etag"] == '"' + real_sha1(gzip.decompress(bs)).hexdigest()[:20] + '"' and len(json.loads(gzip.decompress(bs))["rows"]) == 200, (n_s, hs.get("etag")))
st, _, b = get("/api/sessions", **{"Accept-Encoding": "gzip", "If-None-Match": hs["etag"]})
check("/api/sessions 304 still works", st == 304 and b == b"", st)
print(("FAILED" if bad else "all ok") if NEW else "(no checks: other code)"); sys.exit(1 if bad else 0)
