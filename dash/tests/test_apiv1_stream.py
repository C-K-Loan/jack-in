#!/usr/bin/env python3
"""/api/v1/stream (A4): hub thread, SSE framing, resume, watch filter, caps. Dash data stubbed. Run: python3 tests/_bootstrap.py tests/test_apiv1_stream.py"""
import _bootstrap  # noqa: F401
import http.client, http.server, json, os, socket, sys, tempfile, threading, time
from collections import deque
TMP = tempfile.mkdtemp()  # every store path is set BEFORE the dash is imported: a dash test must never write into the live ~/.cct
os.environ.update(CCT_DASH_DEVICES=os.path.join(TMP, "dev.json"), CCT_DASH_CHAT_PREFS=os.path.join(TMP, "prefs.json"), CCT_DASH_UPLOADS=os.path.join(TMP, "up"),
                  CCT_DASH_FAVS=os.path.join(TMP, "favs.json"), CCT_DASH_DOCK=os.path.join(TMP, "dock.json"), CCT_DASH_STREAM_TICK_S="0.1")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app, apiv1, apiv1_stream, subprocess

def it(i, role, text, **kw): return {"id": f"m{i:03d}", "ts": f"2026-12-08T01:00:{i % 60:02d}.000Z", "role": role, "text": text, **kw}
ITEMS = {"c": [it(0, "user", "hi"), it(1, "assistant", "hello")], "d": [it(0, "user", "other")]}
VER = {"c": 1, "d": 1}
LIVE = {"c": None}
CALLS = []
def chat_payload(name, view="", since="", anchor=None, limit=150):
    CALLS.append(name)
    if name not in ITEMS: return 404, {"error": "unknown"}
    tok = f"v{VER[name]}:{limit}"
    base = {"name": name, "live_now": LIVE.get(name), "state": {"state": "working"} if LIVE.get(name) else None, "queued": 0}
    if since == tok: return 200, {**base, "unchanged": True, "token": tok}
    return 200, {**base, "items": list(ITEMS[name]), "more": False, "token": tok}
app.chat_payload = chat_payload
def row(n, **kw): return {"name": n, "engine": "claude", "fleet": "cct", "org": "Org-A", "model": "m", "state": "live", "age_ts": 1, **kw}
ROWS = {"c": row("c"), "d": row("d"), "host-a-os:far": row("host-a-os:far", remote=True)}
ACT = {"c": 100}
app.known_rows = lambda: ROWS
app._remote_hosts = lambda: ["host-a-os"]
app.state_payload = lambda: {"declared": {}}
app.recent_chats = lambda *a, **k: {"recent": [{"name": n, "ts": ACT.get(n, 1), "last": None, "unread": 0, "sendq": 0, "queued": 0} for n in ("c", "d")], "archived": []}
app._norevive_names = lambda: set()
app.get_favs = lambda: (200, {"favs": []})
app.STATE.clear()
class VN:
    def annotate(self, name, items): return items
app.VNOTES = VN()
app.own_addrs(); app.ts_self()
def boom(*a, **k): raise AssertionError("subprocess in the stream path: %r" % (a[:1],))
app.subprocess.run = boom; app.subprocess.Popen = boom

srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
PORT = srv.server_address[1]; HOST = f"127.0.0.1:{PORT}"
def call(method, path, body=None, headers=None):
    c = http.client.HTTPConnection("127.0.0.1", PORT, timeout=10)
    c.request(method, path, body=json.dumps(body) if body is not None else None, headers={"Host": HOST, **({"Content-Type": "application/json"} if body is not None else {}), **(headers or {})})
    r = c.getresponse(); b = r.read(); c.close()
    try: return r.status, json.loads(b)
    except ValueError: return r.status, None
def pair(n):
    code = apiv1.new_code()["code"]
    return {"Authorization": "Bearer " + call("POST", "/api/v1/pair", {"code": code, "platform": "ios" if n % 2 else "android", "device_name": f"d{n}"})[1]["token"]}
DEV = [pair(i) for i in range(5)]

class SSE:
    """A raw SSE client: a reader thread parses frames into self.ev ([(id, type, data)]) and counts heartbeats."""
    def __init__(self, dev, q="", last=None):
        self.ev, self.hb, self.eof = [], 0, False
        self.c = http.client.HTTPConnection("127.0.0.1", PORT, timeout=10)
        self.c.request("GET", "/api/v1/stream" + q, headers={"Host": HOST, **DEV[dev], **({"Last-Event-ID": last} if last else {})})
        self.r = self.c.getresponse()
        self.status = self.r.status
        threading.Thread(target=self._read, daemon=True).start()
    def _read(self):
        cur = {}
        try:
            while True:
                ln = self.r.fp.readline()
                if not ln: break
                ln = ln.decode().rstrip("\n")
                if ln.startswith(": hb"): self.hb += 1
                elif ln.startswith("id: "): cur["id"] = ln[4:]
                elif ln.startswith("event: "): cur["t"] = ln[7:]
                elif ln.startswith("data: "): cur["d"] = json.loads(ln[6:])
                elif ln == "" and cur:
                    self.ev.append((cur.get("id"), cur.get("t"), cur.get("d"))); cur = {}
        except Exception:
            pass
        self.eof = True
    def wait(self, pred, t=3.0):
        end = time.time() + t
        while time.time() < end:
            for e in list(self.ev):
                if pred(e): return e
            time.sleep(0.02)
        return None
    def types(self): return [e[1] for e in self.ev]
    def close(self):
        try: self.c.sock.shutdown(socket.SHUT_RDWR)  # a real FIN: the response's file object keeps the socket open after HTTPConnection.close()
        except Exception: pass
        try: self.r.close(); self.c.close()
        except Exception: pass
bad = 0
def check(label, got, want):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:72} -> {got!r}" + ("" if ok else f" expected {want!r}"))
H = apiv1_stream.HUB
apiv1_stream.HB_S = 0.6

check("stream without a bearer -> 401", call("GET", "/api/v1/stream")[0], 401)
s1 = SSE(0, "?watch=c")
check("200 event-stream", s1.status, 200)
e = s1.wait(lambda e: e[1] == "hello")
check("first event is hello with stream_id, cursor, server_time", (s1.ev[0][1], sorted(e[2]), e[2]["cursor"] == e[0]), ("hello", ["cursor", "server_time", "stream_id"], True))
check("heartbeat comment arrives", bool(s1.wait(lambda e: s1.hb >= 1, 3)) or s1.hb >= 1, True)
time.sleep(0.4)
check("a quiet stream gets no message events", [t for t in s1.types() if t.startswith("message")], [])

# append / update / live / list events
ITEMS["c"].append(it(2, "assistant", "new reply")); VER["c"] += 1
e = s1.wait(lambda e: e[1] == "message.append")
check("transcript append -> message.append within ~2 s", (e[2]["name"], e[2]["message"]["id"], e[2]["message"]["role"]), ("c", "m002", "agent"))
ITEMS["c"][2] = it(2, "assistant", "new reply, edited"); VER["c"] += 1
e = s1.wait(lambda e: e[1] == "message.update")
check("same id, new text -> message.update with a higher/other rev", (e[2]["message"]["id"], e[2]["message"]["text"]), ("m002", "new reply, edited"))
# regression (#860): an edit of the NEWEST known message (the last id) is an update, not silence
n_upd = len([e for e in s1.ev if e[1] == "message.update"])
ITEMS["c"][-1] = it(2, "assistant", "new reply, edited again"); VER["c"] += 1
e = s1.wait(lambda e: e[1] == "message.update" and e[2]["message"]["text"] == "new reply, edited again")
check("edit of the newest message (rev change on the last id) -> message.update", bool(e), True)
check("exactly one more update, and no append for it", (len([e for e in s1.ev if e[1] == "message.update"]) - n_upd, [x[2]["message"]["id"] for x in s1.ev if x[1] == "message.append"]), (1, ["m002"]))
check("no duplicate append for that id", [x[2]["message"]["id"] for x in s1.ev if x[1] == "message.append"], ["m002"])
LIVE["c"] = {"spinner": "Reading (2s)", "tail": ["x"]}
e = s1.wait(lambda e: e[1] == "chat.live")
check("live strip -> chat.live", (e[2]["name"], e[2]["live"]["working"], e[2]["live"]["spinner"]), ("c", True, "Reading (2s)"))
ACT["c"] = 200
e = s1.wait(lambda e: e[1] == "chat.upsert" and e[2]["name"] == "c" and e[2]["activity"] == 200)
check("a list change -> chat.upsert", bool(e), True)

# watch filter: s2 watches nothing
s2 = SSE(1, "")
s2.wait(lambda e: e[1] == "hello")
ITEMS["d"].append(it(1, "assistant", "d reply")); VER["d"] += 1; ACT["d"] = 300
e2 = s2.wait(lambda e: e[1] == "chat.upsert" and e[2]["name"] == "d")
check("unwatched chat: its chat.upsert is sent", bool(e2), True)
time.sleep(0.5)
check("unwatched chat: no message events at all", [t for t in s2.types() if t.startswith("message") or t == "chat.live"], [])
check("the hub never read the transcript of an unwatched remote chat", "host-a-os:far" in CALLS, False)
# watch POST swaps the set without reconnecting
sid = s2.ev[0][2]["stream_id"]
st, j = call("POST", f"/api/v1/stream/{sid}/watch", {"names": ["d"]}, DEV[1]); check("watch POST ok", (st, j), (200, {"ok": True}))
ITEMS["d"].append(it(2, "assistant", "d reply 2")); VER["d"] += 1
e = s2.wait(lambda e: e[1] == "message.append" and e[2]["message"]["id"] == "m002")
check("after the POST the chat's messages flow, no reconnect", bool(e), True)
call("POST", f"/api/v1/stream/{sid}/watch", {"names": []}, DEV[1]); time.sleep(0.4)
n = len([x for x in s2.ev if x[1] == "message.append"]); ITEMS["d"].append(it(3, "assistant", "x")); VER["d"] += 1; time.sleep(0.5)
check("replaced with an empty set: messages stop", len([x for x in s2.ev if x[1] == "message.append"]), n)
check("watch: too many names -> 400", call("POST", f"/api/v1/stream/{sid}/watch", {"names": [f"n{i}" for i in range(9)]}, DEV[1])[0], 400)
check("watch: another device's stream -> 404", call("POST", f"/api/v1/stream/{sid}/watch", {"names": ["c"]}, DEV[2])[0], 404)
check("watch: unknown stream -> 404", call("POST", "/api/v1/stream/st_00000000/watch", {"names": ["c"]}, DEV[1])[0], 404)

# resume: s1 stays open as the keeper; s3 sees events, drops, reconnects
s3 = SSE(2, "?watch=c"); s3.wait(lambda e: e[1] == "hello")
last = s3.ev[0][0]; s3.close(); time.sleep(0.3)
for i in (3, 4):
    ITEMS["c"].append(it(i, "assistant", f"missed {i}")); VER["c"] += 1; time.sleep(0.3)
s3b = SSE(2, "?watch=c", last=last); s3b.wait(lambda e: e[1] == "hello"); time.sleep(0.5)
got = [e[2]["message"]["id"] for e in s3b.ev if e[1] == "message.append"]
check("resume replays exactly the missed message events (no reset)", (got, "reset" in s3b.types()), (["m003", "m004"], False))
ids = [int(e[0][1:]) for e in s3b.ev if e[0] and e[1] != "hello"]
check("replayed ids are increasing and after the cursor", (ids == sorted(set(ids)), all(i > int(last[1:]) for i in ids)), (True, True))
# cursor outside the ring
H.ring = deque(H.ring, maxlen=3)
for i in range(6): H.emit("fyi", {"i": i})
s4 = SSE(3, "", last="c1"); s4.wait(lambda e: e[1] == "reset")
check("a cursor older than the ring -> hello then reset(all)", (s4.types()[:2], s4.ev[1][2]), (["hello", "reset"], {"scope": "all"}))
s5 = SSE(3, "", last="c999999"); s5.wait(lambda e: e[1] == "reset"); check("a cursor from the future -> reset", "reset" in s5.types(), True)
H.ring = deque(H.ring, maxlen=apiv1_stream.RING_N)
s6 = SSE(3, "", last=s5.ev[0][0]); s6.wait(lambda e: e[1] == "hello"); time.sleep(0.3)
check("a cursor at the head -> hello only", s6.types(), ["hello"])
for s in (s4, s5, s6): s.close()

# a client that stops reading (half-open phone): the write times out, the thread and the stream are freed
import socket
apiv1_stream.WRITE_TIMEOUT_S = 1.0
dead = socket.create_connection(("127.0.0.1", PORT)); dead.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
dead.sendall(f"GET /api/v1/stream HTTP/1.1\r\nHost: {HOST}\r\nAuthorization: {DEV[4]['Authorization']}\r\n\r\n".encode())
time.sleep(0.5)
before = len(H.streams)
big = "x" * (1 << 20)
for i in range(60): H.emit("fyi", {"pad": big})  # tens of MB toward a socket nobody reads
t0 = time.time()
while time.time() - t0 < 25 and len(H.streams) >= before: time.sleep(0.2)
check("a client that stops reading is dropped by the write timeout (within ~25 s)", (len(H.streams) < before, round(time.time() - t0) <= 25), (True, True))
dead.close(); H.ring.clear()  # the 60 MB of padding events go
apiv1_stream.WRITE_TIMEOUT_S = 20.0

# caps
a = SSE(4, ""); a.wait(lambda e: e[1] == "hello"); b = SSE(4, ""); b.wait(lambda e: e[1] == "hello"); c3 = SSE(4, ""); c3.wait(lambda e: e[1] == "hello")
time.sleep(0.8)
check("a 3rd stream from one device closes that device's oldest", (a.eof, b.eof, c3.eof), (True, False, False))
with H.lock: per = [s.device for s in H.streams.values() if not s.closed.is_set()]
check("at most 2 per device are live", max(per.count(d) for d in set(per)) <= 2, True)
extra = [SSE(i, "") for i in (0, 1, 2, 3)]
time.sleep(0.8)
with H.lock: live = [s for s in H.streams.values() if not s.closed.is_set()]
check("at most 6 streams in total", len(live) <= apiv1_stream.MAX_STREAMS, True)
for s in extra + [a, b, c3, s1, s2, s3b]: s.close()
end = time.time() + 5
while time.time() < end and H.streams: time.sleep(0.1)
end = time.time() + 3
while time.time() < end and H.thread is not None and H.thread.is_alive(): time.sleep(0.05)  # the hub notices the empty set at its next tick
check("client disconnects free every stream (and the hub thread stops)", (len(H.streams), H.thread is None or not H.thread.is_alive()), (0, True))
print("\nFAILED:", bad) if bad else print("\nall passed")
os._exit(1 if bad else 0)
