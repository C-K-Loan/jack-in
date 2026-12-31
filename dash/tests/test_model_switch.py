#!/usr/bin/env python3
"""Model switch from the dashboard, server side (no browser, nothing is typed anywhere): model_of_lines reads the model in use, /api/chat carries it, model_switch is human-only
and allowlisted, runs `cct model -- <name> <id>` through the ordered send queue (so mid-turn it waits), local and remote, and POST /api/model refuses a non-browser caller."""
import _bootstrap  # isolate the host profile/DB before importing the app
import http.server, json, os, subprocess, sys, tempfile, threading, time, types, urllib.request, urllib.error
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app
app._dash_proof = lambda: "proof"  # PINNED: the narrow dash exception's mint — the spawned argv always carries --dash-proof, and the real mint (a store write) never runs here
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:100} -> {got!r}"[:210] + ("" if ok else f"   expected {want!r}"))

A = lambda m, t="assistant": json.dumps({"type": t, "message": {"model": m, "role": t}}, separators=(",", ":")).encode()
lines = [A("claude-opus-5-5"), A("<synthetic>"), A("claude-sonnet-5-5", "user"), b'{"type":"system"}']
check("model_of_lines: newest REAL assistant model (synthetic and non-assistant rows skipped)", app.model_of_lines(lines), "claude-opus-5-5")
check("model_of_lines: nothing -> None", app.model_of_lines([b'{"type":"user"}']), None)
check("model_of_lines (codex rollout): the last model anywhere", app.model_of_lines([b'{"model":"gpt-5-codex"}', b'{"x":1}'], claude=False), "gpt-5-codex")
check("model_of_lines: only looks at the last 400 lines (cheap)", app.model_of_lines([A("claude-haiku-5-5")] + [b"{}"] * 500), None)

# /api/chat of a local agent carries the model in use, also on the cheap 'unchanged' answer
d = tempfile.mkdtemp(); tp = os.path.join(d, "u1.jsonl")
open(tp, "wb").write(b"\n".join([json.dumps({"type": "user", "uuid": "x", "timestamp": "2026-11-24T10:00:00Z", "message": {"role": "user", "content": "hi"}}).encode(), A("claude-sonnet-5-5")]) + b"\n")
now = int(time.time())
ROWS = {"cbot": {"name": "cbot", "engine": "claude", "state": "live", "live_uuid": "u1", "mapping_uuid": "u1"},
        "dbot": {"name": "dbot", "engine": "claude", "state": "dormant", "mapping_uuid": "u2"},
        "xbot": {"name": "xbot", "engine": "codex", "state": "live", "mapping_uuid": "u3", "live_uuid": "u3"},
        "host-b:rbot": {"name": "host-b:rbot", "engine": "claude", "state": "live", "remote": True},
        "host-b:rdorm": {"name": "host-b:rdorm", "engine": "claude", "state": "dormant", "remote": True}}
LIVE = {"cbot": 1, "xbot": 1}
app.known_rows = lambda: ROWS; app.tmux_sessions = lambda: LIVE
app.transcript_path_fresh = lambda u: tp; app.live_tail = lambda n, e: None
app._remote_hosts = lambda: ["host-b"]; app._REMOTE["t"] = time.time(); app._REMOTE["host_t"] = {"host-b": time.time()}; app.VIEW["t"] = time.time()
c, body = app.chat_payload("cbot")
check("/api/chat carries the model in use, read from the transcript", (c, body.get("model")), (200, "claude-sonnet-5-5"))
c, body = app.chat_payload("cbot", since=body["token"])
check("... also on the unchanged (cheap) answer", (c, body.get("unchanged"), body.get("model")), (200, True, "claude-sonnet-5-5"))

# the feature guard: `cct model` is never run on a cct that does not list the model-switch feature
_real_run = subprocess.run
calls = []
def fake_run(cmd, **kw):
    calls.append(cmd)
    return types.SimpleNamespace(stdout=OUT[0], returncode=0)
OUT = ['{"features": ["batch-recv"]}']
subprocess.run = fake_run
app._CCT_FEATS.update(t=0.0)
check("cct without the feature: 501 'not available', nothing queued", (app.model_switch("cbot", "claude-opus-5-5", True)[0], app.model_switch("cbot", "claude-opus-5-5", True)[1]["error"].startswith("not available")), (501, True))
check("... the answer is cached (one --version call, not one per click)", calls, [["cct", "--version", "--json"]])
OUT[0] = '{"features": ["batch-recv", "model-switch"]}'
app._CCT_FEATS["t"] = time.monotonic() - app.CCT_FEATS_TTL_S - 1
check("a cct that lists model-switch: the feature is on after the cache expires", app.model_feature(), True)
app._CCT_FEATS.update(t=0.0); OUT[0] = "not json"
check("an unreadable --version answer = not available", app.model_feature(), False)
subprocess.run = _real_run
app._CCT_FEATS.update(t=time.monotonic(), mtime=app._cct_mtime(), feats=["model-switch"], good=True)   # the rest of this file: the feature is present

# the guards
HUMAN = dict(device="iphone", sender="user@iphone")
check("not a browser: 403, nothing queued", app.model_switch("cbot", "claude-opus-5-5", False)[0], 403)
check("model not in the allowlist: 400", app.model_switch("cbot", "claude-opus-5-5 && rm -rf", True)[0], 400)
check("an unknown session: 404", app.model_switch("nope", "claude-opus-5-5", True)[0], 404)
check("a codex agent: 400", app.model_switch("xbot", "claude-opus-5-5", True)[0], 400)
check("a dormant local agent: 409 (wake it first, a switch needs a live session)", app.model_switch("dbot", "claude-opus-5-5", True)[0], 409)
check("a dormant remote agent: 409", app.model_switch("host-b:rdorm", "claude-opus-5-5", True)[0], 409)

# the delivery: `cct model -- <name> <id>` with the human origin, through the ordered queue
calls = []; gate = threading.Event()
def run(cmd, **k):
    calls.append((cmd, dict(k.get("env") or {})))
    if cmd[:2] == ["cct", "send"]:
        gate.wait(10)
    return types.SimpleNamespace(returncode=0, stdout="", stderr="")
app.subprocess = types.SimpleNamespace(run=run, TimeoutExpired=subprocess.TimeoutExpired, Popen=subprocess.Popen, DEVNULL=subprocess.DEVNULL)
app.DUP_WINDOW_S = 0; app.SENDQ_ON = True
c0, _ = app.send_message("cbot", "a message mid-turn", False, True, False, asyncmode=True, device=app.browser_device({"device_hint": "iPhone"}, {}))
time.sleep(0.4)
c1, r1 = app.model_switch("cbot", "claude-sonnet-5-5", True, app.browser_device({"device_hint": "iPhone"}, {}))
check("mid-turn: the switch is queued BEHIND the in-flight send (202, ahead >= 1)", (c0, c1, r1.get("queued"), r1.get("ahead", 0) >= 1), (202, 202, True, True))
check("... and nothing has been typed for it yet", [c[0][:2] for c in calls], [["cct", "send"]])
gate.set()
end = time.time() + 15
while time.time() < end and len(calls) < 2: time.sleep(0.05)
cmd, env = calls[1]
check("it runs `cct model -- cbot claude-sonnet-5-5` (NOT a plain send of '/model ...')", cmd, ["cct", "model", "--dash-proof", "--", "cbot", "claude-sonnet-5-5"])
check("... with the dashboard's human origin and device", (env.get("CCT_SEND_ORIGIN"), env.get("CCT_SEND_DEVICE"), env.get("CCT_VIA")), ("user", "iphone", "dash"))
time.sleep(0.5)
st = app._SENDJOBS[r1["send_id"]]
check("the job ends done and ok (send-status shows it)", (st["state"], st["result"]["ok"], st.get("verb")), ("done", True, "model"))
c2, r2 = app.model_switch("host-b:rbot", "claude-haiku-5-5", True, app.browser_device({"device_hint": "Mac"}, {}))
end = time.time() + 15
while time.time() < end and len(calls) < 3: time.sleep(0.05)
check("a remote live agent: `cct model -- host-b:rbot claude-haiku-5-5` (cct carries it over the relay)", (c2, calls[2][0]), (202, ["cct", "model", "--dash-proof", "--", "host-b:rbot", "claude-haiku-5-5"]))
check("the verb survives a dash restart (it is in the saved queue fields)", "verb" in app._SENDQ_FIELDS)

# HTTP: only a browser gets through
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
B = f"http://127.0.0.1:{srv.server_address[1]}"
def post(headers):
    req = urllib.request.Request(B + "/api/model", data=json.dumps({"name": "cbot", "model": "claude-opus-5-5"}).encode(), headers={"Content-Type": "application/json", "X-Dash": app.DASH_TOKEN, **headers})
    try:
        with urllib.request.urlopen(req, timeout=10) as r: return r.status
    except urllib.error.HTTPError as e: return e.code
time.sleep(0.3)
check("POST /api/model from a script (no browser Origin/UA): 403", post({}), 403)
check("POST /api/model from the dashboard's own page (Origin + Mozilla UA): 202", post({"Origin": B, "User-Agent": "Mozilla/5.0 (iPhone)"}), 202)
check("POST /api/model with a wrong dashboard token (even from a browser origin): 403", post({"X-Dash": "wrong", "Origin": B, "User-Agent": "Mozilla/5.0 (iPhone)"}), 403)
print("\nall passed" if not bad else f"\n{bad} FAILED"); sys.exit(1 if bad else 0)
