#!/usr/bin/env python3
"""A human message may be up to SEND_MAX (200 000) chars, not 4000, and it reaches `cct send` whole: a short body rides argv as before, a long one rides `cct send --file <temp file>` (argv cannot carry it), the temp file is removed afterwards, and the request-size cap of /api/send is 1 MB. No browser."""
import _bootstrap  # isolate the host profile/DB before importing the app
import http.server, json, os, subprocess, sys, threading, time, types, urllib.request, urllib.error
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app, voiceclient
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:100} -> {got!r}"[:230] + ("" if ok else f"   expected {want!r}"))
seen = []
def run(cmd, **kw):
    rec = {"cmd": list(cmd)}
    if "--file" in cmd[: cmd.index("--") if "--" in cmd else len(cmd)]:
        f = cmd[cmd.index("--file") + 1]; rec["file"] = f; rec["body"] = open(f, encoding="utf-8").read(); rec["mode"] = oct(os.stat(f).st_mode & 0o777)
    seen.append(rec)
    return types.SimpleNamespace(returncode=0, stdout="", stderr="")
app.subprocess = types.SimpleNamespace(run=run, TimeoutExpired=subprocess.TimeoutExpired, Popen=subprocess.Popen, DEVNULL=subprocess.DEVNULL)
os.environ["CCT_HOST"] = "host-a"
now = int(time.time())
row = {"name": "benchbot", "engine": "claude", "cwd": "/tmp", "mapping_uuid": "", "fleet": "t", "state": "live", "flags": [], "loc": "linux/user", "ram_mb": 10,
       "procs": 1, "junk": False, "msg_ts": now, "tx_bytes": 1, "tx_mtime": now, "age_ts": now, "age_src": "message", "age_txt": "", "model": "m", "live_uuid": "unknown"}
app.CACHE["data"] = {"generated": now, "map_dir": "x", "counts": {}, "rows": [row]}; app.CACHE["t"] = time.time() + 10**9
app.tmux_sessions = lambda: {"benchbot": 1}; app._capture = lambda n: "screen"; app.live_tail = lambda n, e: None
app.DUP_WINDOW_S = 0; app.RECONCILE_POLL_S = 0.5
app.known_rows = lambda: {"benchbot": {"name": "benchbot", "engine": "claude", "mapping_uuid": "u-b"}, "otherhost:far": {"name": "otherhost:far", "engine": "claude", "remote": True, "state": "live", "remote_state": "idle"}}
app.host_down = lambda n: ""
app.verify_attempt = lambda att, now, t_next=None: {"v": "pending", "note": "", "at": None}
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
B = f"http://127.0.0.1:{srv.server_address[1]}"
def post(text, name="benchbot"):
    req = urllib.request.Request(B + "/api/send", data=json.dumps({"name": name, "text": text}).encode(), headers={"Content-Type": "application/json", "X-Dash": app.DASH_TOKEN})
    try:
        r = urllib.request.urlopen(req, timeout=60); j = json.loads(r.read()); st = r.status
    except urllib.error.HTTPError as e:
        st, j = e.code, json.loads(e.read() or b"{}")
    except (urllib.error.URLError, ConnectionError, OSError):
        # the server refuses an over-limit body without reading it and closes: the client may see the 413 or its own broken pipe / reset (timing, tmux/kernel buffers). Both are the refusal.
        if len(text) <= app.SEND_BODY_MAX:
            raise
        st, j = 413, {}
    if st == 202 and j.get("send_id"):
        for _ in range(100):
            q = json.loads(urllib.request.urlopen(B + "/api/send-status?id=" + j["send_id"], timeout=30).read())
            if q.get("state") == "done": return st, q.get("result") or {}
            time.sleep(0.2)
    return st, j
check("the limits are raised: 200 000 chars, a 1 MB request", (app.SEND_MAX, app.SEND_BODY_MAX, voiceclient.VOICE_TEXT_MAX), (200000, 1048576, 200000))
for n, label in ((4001, "4001"), (20000, "20 000"), (150000, "150 000")):
    seen.clear(); text = ("héllo wörld\nline " * n)[:n]
    st, j = post(text)
    sends = [s for s in seen if "send" in s["cmd"][:3]]
    check(f"{label} chars: accepted and sent", (st in (200, 202), bool(j.get("ok")), len(sends)), (True, True, 1))
    s = sends[0] if sends else {}
    if len(text.encode()) <= app.ARGV_BODY_MAX:
        check(f"{label}: a short enough body still rides argv, exactly as before", s["cmd"][-1] == text and "--file" not in s["cmd"], True)
    else:
        check(f"{label}: a long body rides --file, whole and in order, in a 0600 file", (s.get("body") == text, s.get("mode"), s["cmd"][-3:-1] == ["--", "benchbot"] or s["cmd"][-2:] == ["--", "benchbot"]), (True, "0o600", True))
        check(f"{label}: the temp file is gone after the send", os.path.exists(s["file"]), False)
        check(f"{label}: nothing in argv is longer than the cap", max(len(a.encode()) for a in s["cmd"]) <= app.ARGV_BODY_MAX, True)
seen.clear(); st, j = post("x" * 200001)
check("200 001 chars is refused with the new limit in the message", (st, "200000" in json.dumps(j), len(seen)), (400, True, 0))
seen.clear(); st, j = post("x" * (app.SEND_BODY_MAX + 10))
check("a request over 1 MB is refused (413), not read", st, 413)
seen.clear(); st, j = post("é" * 100000, "otherhost:far")
check("to an agent on ANOTHER host a long body is accepted too (200 000 bytes: the relay streams it over stdin)", (st in (200, 202), bool(j.get("ok"))), (True, True))
s_ = [x for x in seen if "--file" in x["cmd"][: x["cmd"].index("--") if "--" in x["cmd"] else len(x["cmd"])]]
check("... and rides `cct send --file` like a local one", (len(s_), s_[0]["cmd"][-1] if s_ else None), (1, "otherhost:far"))
# the --file body goes through the park and --fast variants too
seen.clear(); text = "p" * 100000
app._SENDING.discard("benchbot")
r = app._deliver("benchbot", text, True, True, False, None, "me", {"device": "t"})[1]
s = [x for x in seen if "--file" in x["cmd"]]
check("send now (--fast) with a long body: --fast kept, body via --file", (len(s), "--fast" in s[0]["cmd"] if s else None, s[0]["body"] == text if s else None), (1, True, True))
seen.clear(); app._SENDING.discard("benchbot")
app._run_park("benchbot", text, True, {"device": "t"}, {}, 30)
check("on-wake park with a long body: --on-wake kept, body via --file, file removed", (len(seen), "--on-wake" in seen[0]["cmd"], seen[0]["body"] == text, os.path.exists(seen[0]["file"])), (1, True, True, False))
seen.clear()
try:
    app._run_park("benchbot", "--file", True, {"device": "t"}, {}, 30); parked = seen[-1]["cmd"][-2:]
except Exception as e:  # noqa: BLE001
    parked = repr(e)
check("on-wake park of a message that is literally '--file': no IndexError", parked, ["benchbot", "--file"])
sys.exit(1 if bad else 0)
