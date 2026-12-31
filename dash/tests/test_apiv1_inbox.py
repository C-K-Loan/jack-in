#!/usr/bin/env python3
"""/api/v1 inbox (A8): list + ETag, kind mapping, review artifacts through the media route, answer (question, prompt, 409, idempotent), done, inbox events on the stream, 401.
Dash data and the send / answer workers are stubbed. Run: python3 tests/_bootstrap.py tests/test_apiv1_inbox.py"""
import _bootstrap  # noqa: F401
import http.client, http.server, json, os, sys, tempfile, threading, time
TMP = tempfile.mkdtemp()  # every store path is set BEFORE the dash is imported: a dash test must never write into the live ~/.cct
os.makedirs(os.path.join(TMP, "up"))
os.environ.update(CCT_DASH_DEVICES=os.path.join(TMP, "dev.json"), CCT_DASH_CHAT_PREFS=os.path.join(TMP, "prefs.json"), CCT_DASH_UPLOADS=os.path.join(TMP, "up"),
                  CCT_DASH_V1_INBOX_SENDS=os.path.join(TMP, "sends.json"), CCT_DASH_FAVS=os.path.join(TMP, "favs.json"), CCT_DASH_DOCK=os.path.join(TMP, "dock.json"), CCT_DASH_STREAM_TICK_S="0.1")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app, apiv1, apiv1_inbox

NOTE = os.path.join(TMP, "up", "note.md"); open(NOTE, "w").write("# the review\nhello")
OUTSIDE = os.path.join(TMP, "outside.md"); open(OUTSIDE, "w").write("secret")
NOW = time.time()
def rec(kind, name, text, **kw): return {"kind": kind, "name": name, "fleet": "cct", "text": text, "first_seen": NOW - 60, "status": "open", **kw}
STORE = {
    "q:u1:aaaa": rec("q", "agent-a", "which branch?"),
    "hard:u2:bbbb": rec("hard", "agent-b", "need a key", on="human"),
    "review:u3:cccc": rec("review", "agent-c", "look at this", files=[NOTE, "/etc/passwd.txt"]),
    "review:u4:dddd": rec("review", "agent-d", "outside only", files=[OUTSIDE]),
    "fyi:u5:eeee": rec("fyi", "agent-e", "done with x"),
    "nudge:u6:ffff": rec("nudge", "agent-f", "nudge failed"),
    "q:u7:gggg": rec("q", "agent-g", "answered already", status="answered"),
}
PROMPTS = [{"target": "agent-p", "name": "agent-p", "tail": "Allow rm -rf?", "since": NOW - 30, "age_s": 30, "hash": "ab" * 8, "multi": False, "free_text": False, "secret": False,
            "options": [{"n": 1, "label": "Yes"}, {"n": 2, "label": "No"}]}]
app.state_payload = lambda: {"inbox": {"items": [{**r, "id": i} for i, r in STORE.items()]}}
app.prompts_view = lambda: {"ok": True, "rows": [dict(p) for p in PROMPTS]}
app.load_inbox_store = lambda: STORE
app.load_saved = lambda: {}
app.known_rows = lambda: {}
app._remote_hosts = lambda: []
app.recent_chats = lambda *a, **k: {"recent": [], "archived": []}
app._norevive_names = lambda: set()
app.get_favs = lambda: (200, {"favs": []})
app.STATE.clear()
app.own_addrs(); app.ts_self()
def boom(*a, **k): raise AssertionError("subprocess in the inbox path: %r" % (a[:1],))
app.subprocess.run = boom; app.subprocess.Popen = boom

ANS, JOBS, PRM, MARK = [], {}, [], []
RESULT = {"ok": True, "answered": [], "results": {"agent-a": {"ok": True, "rc": 0, "label": "delivered", "http": 200}}}
def answer_questions(req, human=True, asyncmode=False, device=None):
    ANS.append((req, human, asyncmode, device)); aid = f"j{len(ANS)}"; JOBS[aid] = time.time() + 0.3
    return 202, {"ok": True, "pending": True, "answer_id": aid}
def answer_status(aid):
    if aid not in JOBS: return 404, {"ok": False}
    return (200, {"state": "pending"}) if time.time() < JOBS[aid] else (200, {"state": "done", "code": 200, "result": RESULT})
PRM_CODE = [200, {"ok": True}]
def answer_prompt(req, human, device=None):
    PRM.append((req, human, device)); return PRM_CODE[0], PRM_CODE[1]
def _answer_questions(req, human=True, device=None):
    MARK.append(req)
    if req["ids"][0] in STORE and STORE[req["ids"][0]]["status"] == "open": STORE[req["ids"][0]]["status"] = "dismissed"; return 200, {"ok": True, "marked": req["ids"]}
    return 400, {"ok": False, "error": "no such open item"}
app.answer_questions, app.answer_status, app.answer_prompt, app._answer_questions = answer_questions, answer_status, answer_prompt, _answer_questions

srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
PORT = srv.server_address[1]; HOST = f"127.0.0.1:{PORT}"
def raw(method, path, body=None, headers=None):
    c = http.client.HTTPConnection("127.0.0.1", PORT, timeout=10)
    c.request(method, path, body=json.dumps(body) if body is not None else None, headers={"Host": HOST, **({"Content-Type": "application/json"} if body is not None else {}), **(headers or {})})
    r = c.getresponse(); b = r.read(); c.close()
    return r, b
def call(method, path, body=None, headers=None):
    r, b = raw(method, path, body, headers)
    try: return r.status, json.loads(b)
    except ValueError: return r.status, None
code = apiv1.new_code()["code"]
AUTH = {"Authorization": "Bearer " + call("POST", "/api/v1/pair", {"code": code, "platform": "android", "device_name": "t"})[1]["token"]}
bad = 0
def check(label, got, want):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:72} -> {got!r}" + ("" if ok else f" expected {want!r}"))

# 401
check("GET inbox without a bearer -> 401", call("GET", "/api/v1/inbox")[0], 401)
check("answer without a bearer -> 401", call("POST", "/api/v1/inbox/x/answer", {"client_id": "abcdefgh1"})[0], 401)
check("done without a bearer -> 401", call("POST", "/api/v1/inbox/x/done")[0], 401)

# list + mapping
st, j = call("GET", "/api/v1/inbox", headers=AUTH)
by = {x["id"]: x for x in j["items"]}
check("list: 200 and the answered item is not listed", (st, "q:u7:gggg" in by), (200, False))
check("list: the prompt comes first", j["items"][0]["kind"], "prompt")
check("kind q", (by["q:u1:aaaa"]["kind"], by["q:u1:aaaa"]["name"], by["q:u1:aaaa"]["text"], by["q:u1:aaaa"]["fleet"]), ("q", "agent-a", "which branch?", "cct"))
check("kind hard (+ on)", (by["hard:u2:bbbb"]["kind"], by["hard:u2:bbbb"].get("on")), ("hard", "human"))
check("kind fyi", by["fyi:u5:eeee"]["kind"], "fyi")
check("a failed nudge shows as fyi", by["nudge:u6:ffff"]["kind"], "fyi")
check("created is the first_seen time", round(by["q:u1:aaaa"]["created"]), round(NOW - 60))
pr = j["items"][0]
check("prompt: options, multi, name, text", (pr["options"], pr["multi"], pr["name"], pr["text"]), ([{"id": "1", "label": "Yes"}, {"id": "2", "label": "No"}], False, "agent-p", "Allow rm -rf?"))
rv = by["review:u3:cccc"]
check("review: artifact url is an opaque media id, mime, title", (rv["artifact"]["url"].startswith("/api/v1/media/rv-"), rv["artifact"]["mime"], rv["artifact"]["title"]), (True, "text/plain; charset=utf-8", "note.md"))
check("review: the file outside the roots is not offered", len(rv.get("artifacts") or [rv["artifact"]]), 1)
check("review: a path never appears in the answer", "/etc/passwd" in json.dumps(j) or TMP in json.dumps(j), False)
check("review with only an outside file: no artifact", "artifact" in by["review:u4:dddd"], False)
r, b = raw("GET", "/api/v1/inbox", headers=AUTH); tag = r.getheader("ETag")
check("ETag present; If-None-Match -> 304", (bool(tag), raw("GET", "/api/v1/inbox", headers={**AUTH, "If-None-Match": tag})[0].status), (True, 304))

# media
st, body = raw("GET", rv["artifact"]["url"], headers=AUTH)[0].status, raw("GET", rv["artifact"]["url"], headers=AUTH)[1]
check("review artifact served through /media", (st, body), (200, b"# the review\nhello"))
check("media: no bearer -> 401", raw("GET", rv["artifact"]["url"])[0].status, 401)
other = apiv1_inbox.review_media_id("review:u4:dddd", 0)
check("media: an item whose file is outside the roots -> 404", raw("GET", f"/api/v1/media/{other}", headers=AUTH)[0].status, 404)
check("media: index past the item's files -> 404", raw("GET", f"/api/v1/media/{apiv1_inbox.review_media_id('review:u3:cccc', 1)}", headers=AUTH)[0].status, 404)
check("media: unknown rv id -> 404", raw("GET", "/api/v1/media/rv-000000000000-0", headers=AUTH)[0].status, 404)
check("media: a client path is never read", raw("GET", "/api/v1/media/..%2F..%2Fetc%2Fpasswd", headers=AUTH)[0].status, 404)

# answer a question
st, j = call("POST", "/api/v1/inbox/q:u1:aaaa/answer", {"client_id": "cid-0001-a", "text": "use main"}, AUTH)
check("answer q -> 202 accepted", (st, j["client_id"], j["status"]), (202, "cid-0001-a", "accepted"))
req, human, asy, dev = ANS[0]
check("answer q goes through answer_questions(each, human, async, v1 device)", (req, human, asy, dev["sender"].endswith("@android-app"), dev["device"]), ({"mode": "each", "items": [{"id": "q:u1:aaaa", "answer": "use main"}]}, True, True, True, "android-app"))
time.sleep(1.2)
check("final status is delivered", apiv1_inbox.lookup("cid-0001-a")["status"], "delivered")
st, j = call("POST", "/api/v1/inbox/q:u1:aaaa/answer", {"client_id": "cid-0001-a", "text": "use main"}, AUTH)
check("same client_id again -> first result, no second send", (st, j["status"], len(ANS)), (202, "delivered", 1))
STORE["q:u1:aaaa"]["status"] = "answered"
st, j = call("POST", "/api/v1/inbox/q:u1:aaaa/answer", {"client_id": "cid-0001-a", "text": "use main"}, AUTH)
check("...even after the item left the open list", (st, len(ANS)), (202, 1))
STORE["q:u1:aaaa"]["status"] = "open"
check("answer: unknown item -> 404", call("POST", "/api/v1/inbox/q:nope/answer", {"client_id": "cid-0002-b", "text": "x"}, AUTH)[0], 404)
check("answer: empty text -> 400", call("POST", "/api/v1/inbox/q:u1:aaaa/answer", {"client_id": "cid-0003-c", "text": " "}, AUTH)[0], 400)
check("answer: missing client_id -> 400", call("POST", "/api/v1/inbox/q:u1:aaaa/answer", {"text": "x"}, AUTH)[0], 400)
RESULT = {"ok": False, "results": {"agent-a": {"ok": False, "rc": 5, "label": "unconfirmed", "http": 200}}}
call("POST", "/api/v1/inbox/q:u1:aaaa/answer", {"client_id": "cid-0004-d", "text": "again"}, AUTH); time.sleep(1.2)
check("rc 5 -> unconfirmed", apiv1_inbox.lookup("cid-0004-d")["status"], "unconfirmed")
RESULT = {"ok": True, "results": {"agent-a": {"ok": True, "rc": 0, "parked": True}}}
call("POST", "/api/v1/inbox/q:u1:aaaa/answer", {"client_id": "cid-0005-e", "text": "p"}, AUTH); time.sleep(1.2)
check("parked answer -> parked", apiv1_inbox.lookup("cid-0005-e")["status"], "parked")

# answer a prompt
pid = pr["id"]
st, j = call("POST", f"/api/v1/inbox/{pid}/answer", {"client_id": "cid-0006-f", "pick": ["1"]}, AUTH)
check("answer prompt pick -> 202 delivered", (st, j["status"]), (202, "delivered"))
check("answer_prompt got name, the row's hash, picks as ints, human", (PRM[0][0], PRM[0][1]), ({"name": "agent-p", "hash": "ab" * 8, "picks": [1]}, True))
call("POST", f"/api/v1/inbox/{pid}/answer", {"client_id": "cid-0006-f", "pick": ["1"]}, AUTH)
check("prompt answer is idempotent on client_id", len(PRM), 1)
check("prompt: pick of an option that does not exist -> 400", call("POST", f"/api/v1/inbox/{pid}/answer", {"client_id": "cid-0007-g", "pick": ["9"]}, AUTH)[0], 400)
check("prompt: two picks on a single-choice prompt -> 400", call("POST", f"/api/v1/inbox/{pid}/answer", {"client_id": "cid-0008-h", "pick": ["1", "2"]}, AUTH)[0], 400)
check("prompt: neither pick nor text -> 400", call("POST", f"/api/v1/inbox/{pid}/answer", {"client_id": "cid-0009-i"}, AUTH)[0], 400)
PRM_CODE[:] = [409, {"ok": False, "stale": True, "error": "the screen moved: read it again"}]
st, j = call("POST", f"/api/v1/inbox/{pid}/answer", {"client_id": "cid-0010-j", "pick": ["2"]}, AUTH)
check("screen moved (cct rc 3) -> 409", (st, j["error"]["code"]), (409, "prompt_moved"))
st, j = call("POST", f"/api/v1/inbox/{pid}/answer", {"client_id": "cid-0010-j", "pick": ["2"]}, AUTH)
check("...and a repeat with that client_id gives the same 409, no second press", (st, len(PRM)), (409, 2))
PRM_CODE[:] = [200, {"ok": True}]
PROMPTS[0]["hash"] = "cd" * 8
st, j = call("POST", f"/api/v1/inbox/{pid}/answer", {"client_id": "cid-0011-k", "pick": ["1"]}, AUTH)
check("the screen changed since the app read it (new hash) -> 409, nothing pressed", (st, len(PRM)), (409, 2))
check("prompt gone -> 404", (PROMPTS.clear(), call("POST", f"/api/v1/inbox/{pid}/answer", {"client_id": "cid-0012-l", "pick": ["1"]}, AUTH)[0])[1], 404)
PROMPTS.append({"target": "agent-p", "name": "agent-p", "tail": "Enter key:", "since": NOW, "age_s": 1, "hash": "ef" * 8, "multi": False, "free_text": True, "secret": True, "options": []})
pid2 = apiv1_inbox.prompt_id(PROMPTS[0])
PRM_CODE[:] = [400, {"ok": False, "secret": True, "error": "type it in the terminal: key"}]
st, j = call("POST", f"/api/v1/inbox/{pid2}/answer", {"client_id": "cid-0013-m", "text": "k"}, AUTH)
check("secret prompt text refused by cct -> 400 secret_prompt", (st, j["error"]["code"]), (400, "secret_prompt"))
PROMPTS.clear()

# restart: the client_id map is on disk (0600); an in-flight entry reports unconfirmed and is never sent again
check("sends file is 0600", oct(os.stat(os.environ["CCT_DASH_V1_INBOX_SENDS"]).st_mode & 0o777), "0o600")
with apiv1_inbox._L:  # an answer that was still in flight when the dash died
    apiv1_inbox._SENDS["cid-0020-z"] = {"t": time.time(), "item": "q:u1:aaaa", "code": 202, "body": {"client_id": "cid-0020-z", "status": "accepted"}, "status": {"client_id": "cid-0020-z", "status": "accepted"}}
    apiv1_inbox._save()
    apiv1_inbox._SENDS.clear(); apiv1_inbox._LOADED[0] = False  # "restart"
n = len(ANS)
st, j = call("POST", "/api/v1/inbox/q:u1:aaaa/answer", {"client_id": "cid-0001-a", "text": "use main"}, AUTH)
check("after a restart a finished client_id returns its first result, no send", (st, j["status"], len(ANS)), (202, "delivered", n))
st, j = call("POST", "/api/v1/inbox/q:u1:aaaa/answer", {"client_id": "cid-0020-z", "text": "use main"}, AUTH)
check("after a restart an in-flight entry reports unconfirmed, no send", (st, j["status"], len(ANS)), (202, "unconfirmed", n))
check("lookup after a restart", apiv1_inbox.lookup("cid-0006-f")["status"], "delivered")

# done
check("done: unknown -> 404", call("POST", "/api/v1/inbox/q:nope/done", None, AUTH)[0], 404)
check("done: a prompt cannot be dismissed -> 400", call("POST", f"/api/v1/inbox/{pid}/done", None, AUTH)[0], 400)
st, j = call("POST", "/api/v1/inbox/fyi:u5:eeee/done", None, AUTH)
check("done fyi -> 200, uses the web's mark mode", (st, j, MARK[-1]), (200, {"ok": True}, {"mode": "mark", "ids": ["fyi:u5:eeee"]}))
check("done twice -> 404", call("POST", "/api/v1/inbox/fyi:u5:eeee/done", None, AUTH)[0], 404)

# stream events
import socket
c = http.client.HTTPConnection("127.0.0.1", PORT, timeout=10); c.request("GET", "/api/v1/stream", headers={"Host": HOST, **AUTH}); r = c.getresponse()
EV = []
def reader():
    cur = {}
    try:
        while True:
            ln = r.fp.readline()
            if not ln: break
            ln = ln.decode().rstrip("\n")
            if ln.startswith("event: "): cur["t"] = ln[7:]
            elif ln.startswith("data: "): cur["d"] = json.loads(ln[6:])
            elif ln == "" and cur: EV.append((cur.get("t"), cur.get("d"))); cur = {}
    except Exception: pass
threading.Thread(target=reader, daemon=True).start()
def wait(pred, t=3.0):
    end = time.time() + t
    while time.time() < end:
        for e in list(EV):
            if pred(e): return e
        time.sleep(0.05)
time.sleep(0.5)
check("the first diff is a baseline: no inbox events for what already exists", [e for e in EV if e[0].startswith("inbox")], [])
STORE["q:new:hhhh"] = rec("q", "agent-n", "new question")
e = wait(lambda e: e[0] == "inbox.upsert" and e[1]["id"] == "q:new:hhhh")
check("a new item -> inbox.upsert (an InboxItem)", (e[1]["kind"], e[1]["text"]) if e else None, ("q", "new question"))
STORE["q:new:hhhh"]["text"] = "new question, edited"
check("a changed item -> inbox.upsert again", bool(wait(lambda e: e[0] == "inbox.upsert" and e[1].get("text") == "new question, edited")), True)
STORE["q:new:hhhh"]["status"] = "answered"
e = wait(lambda e: e[0] == "inbox.remove")
check("an answered item -> inbox.remove {id}", e[1] if e else None, {"id": "q:new:hhhh"})
PROMPTS.append({"target": "agent-p", "name": "agent-p", "tail": "ok?", "since": NOW, "age_s": 1, "hash": "12" * 8, "multi": True, "free_text": False, "secret": False, "options": [{"n": 1, "label": "A"}]})
e = wait(lambda e: e[0] == "inbox.upsert" and e[1]["kind"] == "prompt")
check("a prompt appearing -> inbox.upsert kind prompt, multi", (e[1]["multi"], e[1]["options"]) if e else None, (True, [{"id": "1", "label": "A"}]))
RESULT = {"ok": True, "results": {"agent-a": {"ok": True, "rc": 0, "label": "delivered"}}}
call("POST", "/api/v1/inbox/q:u1:aaaa/answer", {"client_id": "cid-0030-s", "text": "z"}, AUTH)
e = wait(lambda e: e[0] == "send.status" and e[1]["client_id"] == "cid-0030-s" and e[1]["status"] == "delivered", 4)
check("the answer outcome is emitted as send.status", bool(e), True)
PROMPTS.clear()
check("prompt answered/gone -> inbox.remove", bool(wait(lambda e: e[0] == "inbox.remove" and e[1]["id"].startswith("pr-"))), True)
try: c.sock.shutdown(socket.SHUT_RDWR)
except Exception: pass
print("\nFAILED" if bad else "\nall ok", bad)
sys.exit(1 if bad else 0)
