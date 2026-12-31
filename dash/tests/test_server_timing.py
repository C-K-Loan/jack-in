#!/usr/bin/env python3
"""WO-2 step 1 (Fable ultra, 100x): /api/state carries a `Server-Timing` header with one entry per section of the build that produced the answer, the total, and the age of that build; the BODY is unchanged
(no timing in it, so ETags and 304s are untouched). Real handler, real _state_payload."""
import _bootstrap  # isolate the host profile/DB before importing the app
import http.client, http.server, json, os, re, sys, threading, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:96} -> {got!r}"[:230] + ("" if ok else f"   expected {want!r}"))
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
port = srv.server_address[1]
def get(path, **h):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=30); c.request("GET", path, headers=h); r = c.getresponse(); b = r.read(); return r.status, dict((k.lower(), v) for k, v in r.getheaders()), b
st, h1, b1 = get("/api/state")
st_h = h1.get("server-timing", "")
check("the header is present", bool(st_h))
ents = dict((m.group(1), float(m.group(2))) for m in re.finditer(r"([a-z_]+);dur=([0-9.]+)", st_h))
want = {"states", "status_files", "declared", "inbox", "summaries", "summarizer_states", "fleet_reports", "fleet_kicks_subs", "orgs_etc", "total", "age"}
check("every section + total + age is there and parses as milliseconds", want <= set(ents))
check("the sections add up to about the total (nothing is hiding between the laps)", abs(sum(v for k, v in ents.items() if k not in ("total", "age")) - ents["total"]) < max(5.0, ents["total"] * 0.2))
check("the body has no timing in it (ETag unaffected)", "total" not in json.loads(b1) and "server_timing" not in b1.decode())
st2, h2, b2 = get("/api/state", **{"If-None-Match": h1["etag"]})
check("a poll with the same ETag is still a 304", st2 == 304)
app.SP_MEMO_S = 0
st3, h3, b3 = get("/api/state")
check("a fresh build refreshes the timing (age near 0)", float(re.search(r"age;dur=([0-9.]+)", h3["server-timing"]).group(1)) < 1500)
sys.exit(1 if bad else 0)
