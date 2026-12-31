#!/usr/bin/env python3
"""/api/v1 send (A5): idempotent client_id, status mapping, send.status event, media lines. The dash's `_deliver` (the `cct send` call) is stubbed; the real async queue runs.
Run: python3 tests/_bootstrap.py tests/test_apiv1_send.py"""
import _bootstrap  # noqa: F401
import http.client, http.server, json, os, sys, tempfile, threading, time
TMP = tempfile.mkdtemp()  # every store path is set BEFORE the dash is imported: a dash test must never write into the live ~/.cct
UP = os.path.join(TMP, "up"); os.makedirs(UP)
os.environ.update(CCT_DASH_DEVICES=os.path.join(TMP, "dev.json"), CCT_DASH_CHAT_PREFS=os.path.join(TMP, "prefs.json"), CCT_DASH_UPLOADS=UP, CCT_DASH_V1_SENDS=os.path.join(TMP, "v1sends.json"),
                  CCT_DASH_FAVS=os.path.join(TMP, "favs.json"), CCT_DASH_DOCK=os.path.join(TMP, "dock.json"), CCT_DASH_FAILED_SENDS=os.path.join(TMP, "failed.jsonl"))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app, apiv1, apiv1_send, apiv1_stream

DELIVERED, GATE = [], threading.Event()
GATE.set()
RC = {"rcnone": None, "rc124": 124, "rc0": 0, "rc5": 5, "rc9": 9, "rc3": 3, "rc2": 2, "rc6": 6, "rc4": 4, "rc8": 8}
def deliver(name, text, now, human, park, remote_row, sender, device, verb=None):
    GATE.wait(10)
    DELIVERED.append({"name": name, "text": text, "sender": sender, "device": device})
    with app._SEND_LOCK: app._SENDING.discard(name)
    key = text.split()[0] if text.split() else ""
    rc = RC.get(key, 0)
    kind, label = app.SEND_LABELS.get(rc, ("warn", "cct send timed out: it may have been typed, check the agent"))
    return 200, {"ok": rc in (0, 5), "rc": rc if rc != 124 else 124, "kind": kind, "label": label, "parked": False}
app._deliver = deliver
app._send_target = lambda name, now, park, text="ok", revive=False: ((None, (404, {"ok": False, "error": "unknown session"})) if name == "nope" else (None, None))
app.known_rows = lambda: {"c": {"name": "c"}}
app.tmux_sessions = lambda: {"c": {}}
EMITS = []
apiv1_stream.HUB.emit = lambda typ, data, chat=None: EMITS.append((typ, data)) or len(EMITS)
VOICE = []
class VN:
    def sent(self, name, clip, text): VOICE.append((name, clip, text)); return True
    def annotate(self, n, i): return i
app.VNOTES = VN()
app.own_addrs(); app.ts_self()

srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
PORT = srv.server_address[1]; HOST = f"127.0.0.1:{PORT}"
def call(method, path, body=None, headers=None):
    c = http.client.HTTPConnection("127.0.0.1", PORT, timeout=10)
    c.request(method, path, body=json.dumps(body) if body is not None else None, headers={"Host": HOST, **({"Content-Type": "application/json"} if body is not None else {}), **(headers or {})})
    r = c.getresponse(); b = r.read(); c.close()
    try: return r.status, json.loads(b)
    except ValueError: return r.status, None
bad = 0
def check(label, got, want):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:72} -> {got!r}" + ("" if ok else f" expected {want!r}"))
code = apiv1.new_code()["code"]
B = {"Authorization": "Bearer " + call("POST", "/api/v1/pair", {"code": code, "platform": "ios", "device_name": "p"})[1]["token"]}
n = [0]
def cid(): n[0] += 1; return f"cid-test-{n[0]:04d}"
def S(text, c=None, **kw): return call("POST", "/api/v1/chats/c/send", {"client_id": c or cid(), "text": text, **kw}, B)
def wait_status(c, want, t=5):
    end = time.time() + t
    while time.time() < end:
        s, j = call("GET", f"/api/v1/sends/{c}", headers=B)
        if s == 200 and j["status"] == want: return j
        time.sleep(0.05)
    return call("GET", f"/api/v1/sends/{c}", headers=B)[1]

check("401 without bearer", call("POST", "/api/v1/chats/c/send", {"client_id": "abcdefgh", "text": "x"})[0], 401)
c1 = cid(); s, j = S("rc0 hello there", c1)
check("202 + accepted SendStatus", (s, j["client_id"], j["status"] in ("accepted", "delivered")), (202, c1, True))
j = wait_status(c1, "delivered")
check("delivered rc0 with the dash's label", (j["status"], j["rc"], j["label"]), ("delivered", 0, app.SEND_LABELS[0][1]))
check("sender is the device label from the v1 record (user@iphone-app)", (DELIVERED[0]["sender"], DELIVERED[0]["name"], DELIVERED[0]["text"]), ("user@iphone-app", "c", "rc0 hello there"))
time.sleep(0.2)
check("send.status emitted on the hub when the job finished", [(t, d["client_id"], d["status"]) for t, d in EMITS if t == "send.status"], [("send.status", c1, "delivered")])
for key, status in (("rc5", "unconfirmed"), ("rc9", "queued_host"), ("rc3", "not_delivered"), ("rc2", "blocked"), ("rc6", "contested"), ("rc4", "needs_login"), ("rc8", "held")):
    c = cid(); S(f"{key} text {c}", c); j = wait_status(c, status)
    check(f"rc {RC[key]} -> {status}", (j["status"], j["rc"], bool(j["label"])), (status, RC[key], True))

for key in ("rcnone", "rc124"):
    c = cid(); S(f"{key} text {c}", c); j = wait_status(c, "unconfirmed")
    check(f"a timed-out cct send ({key}) -> unconfirmed with its label, not failed", (j["status"], "timed out" in j["label"], j.get("rc")), ("unconfirmed", True, RC[key]))

# idempotency, also while still queued / sending
GATE.clear(); DELIVERED.clear()
c2 = cid(); s1, j1 = S("rc0 slow one", c2); s2, j2 = S("rc0 slow one", c2); s3, j3 = S("rc0 DIFFERENT text same id", c2)
check("same client_id while the first is in flight: 202 each, first result", (s1, s2, s3, j2["client_id"], j3["client_id"], j2["status"]), (202, 202, 202, c2, c2, "accepted"))
GATE.set(); wait_status(c2, "delivered"); time.sleep(0.3)
check("exactly ONE delivery for three posts", len([d for d in DELIVERED if d["text"].startswith("rc0 slow") or "DIFFERENT" in d["text"]]), 1)
s, j = S("rc0 slow one", c2); check("a repeat after delivery returns the first result, no new send", (s, j["status"], len(DELIVERED)), (202, "delivered", 1))
s, j = S("rc0 slow one", cid()); check("a NEW client_id with the identical text inside the dup window is refused (409 duplicate)", (s, j["error"]["code"]), (409, "duplicate"))

# restart persistence
saved = json.load(open(os.environ["CCT_DASH_V1_SENDS"])); check("store file has the client ids, mode 0600", (c2 in saved, oct(os.stat(os.environ["CCT_DASH_V1_SENDS"]).st_mode & 0o777)), (True, "0o600"))
apiv1_send._ST["map"] = None
with app._SEND_LOCK: app._SENDJOBS.clear()
GATE.clear(); DELIVERED.clear()
s, j = call("GET", f"/api/v1/sends/{c2}", headers=B); check("after a 'restart' the stored final status is still served", (s, j["status"]), (200, "delivered"))
s, j = S("rc0 after restart text", c2); check("and the same client_id still does not send again", (s, j["status"], len(DELIVERED)), (202, "delivered", 0))
GATE.set()
saved[c2 + "x"] = {"sid": "gone", "name": "c", "t": time.time()}; json.dump(saved, open(os.environ["CCT_DASH_V1_SENDS"], "w")); apiv1_send._ST["map"] = None
s, j = call("GET", f"/api/v1/sends/{c2}x", headers=B); check("a send lost mid-delivery by a restart reads unconfirmed (never resend)", (s, j["status"]), (200, "unconfirmed"))
check("unknown client_id -> 404", call("GET", "/api/v1/sends/nobody-knows-me", headers=B)[0], 404)

# media, voice, validation
open(os.path.join(UP, "20261208-010203-0a1b2c3d.png"), "wb").write(b"\x89PNG\r\n\x1a\n" + b"\0" * 32)
DELIVERED.clear(); s, j = S("rc0 look at this", media=["up-20261208-010203-0a1b2c3d.png"]); wait_status(j["client_id"], "delivered")
check("media ids become [screenshot: path] lines after the text", DELIVERED[0]["text"], f"rc0 look at this [screenshot: {os.path.join(os.path.realpath(UP), '20261208-010203-0a1b2c3d.png')}]")
check("an unknown media id -> 400", S("rc0 x", media=["up-20261208-010203-deadbeef.png"])[0], 400)
check("a path as a media id -> 400", S("rc0 y", media=["/etc/passwd"])[0], 400)
s, j = S("rc0 dictated text", voice_clip="clip12345"); wait_status(j["client_id"], "delivered")
check("voice_clip is linked to the sent text", VOICE, [("c", "clip12345", "rc0 dictated text")])
check("bad client_id -> 400", call("POST", "/api/v1/chats/c/send", {"client_id": "x y", "text": "t"}, B)[0], 400)
check("missing text -> 400", call("POST", "/api/v1/chats/c/send", {"client_id": cid()}, B)[0], 400)
check("unknown chat -> 404", call("POST", "/api/v1/chats/nope/send", {"client_id": cid(), "text": "rc0 z"}, B)[0], 404)
# the old route is untouched
s, _ = call("POST", "/api/send", {"name": "c", "text": "rc0 old"}, B); check("old /api/send with only a bearer is still refused", s, 403)
print("\nFAILED:", bad) if bad else print("\nall passed")
os._exit(1 if bad else 0)
