#!/usr/bin/env python3
"""A call into a session on another computer (plugins/calls/dash.py + into.py), as far as this computer goes: the list, the refusals, one ssh per call, what is
said when the other computer is down, the hang-up. Fakes: the stand-in aiortc (tests/_fakertc), the stand-in ssh (test/calls_leg/ssh) and a far call service
in a thread. Made-up names; no network, no real ssh, no audio device."""
import _bootstrap  # noqa: F401  # isolate the host profile/DB before importing the app
import http.client, http.server, json, os, shutil, socket, stat, struct, sys, tempfile, threading, time

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
sys.path.insert(1, os.path.dirname(HERE))
WORK = tempfile.mkdtemp(prefix="into-")
LOG, FAR = os.path.join(WORK, "rtc.log"), os.path.join(WORK, "far")
os.mkfifo(LOG)
WRAP = os.path.join(WORK, "python-with-fakes")
with open(WRAP, "w") as f:  # the aiortc venv's python: the same `-I helper args` call, with the fake packages on the path and the stand-in ssh on PATH
    f.write(f"""#!/bin/sh
shift
export FAKE_PA_DIR="{WORK}" FAKE_RTC_LOG="{LOG}" FAKE_RTC_MODE=hold PATH="{WORK}:$PATH" TMPDIR="{WORK}"
echo "$@" > "{WORK}/argv"
exec {sys.executable} -I -c 'import sys, runpy; sys.path.insert(0, "{os.path.join(HERE, "tests", "_fakertc")}"); sys.argv = sys.argv[1:]; runpy.run_path(sys.argv[0], run_name="__main__")' "$@"
""")
os.chmod(WRAP, os.stat(WRAP).st_mode | stat.S_IXUSR)
shutil.copy(os.path.join(os.path.dirname(HERE), "test", "calls_leg", "ssh"), os.path.join(WORK, "ssh"))
PROFILE = os.path.join(WORK, "profile")
os.environ.update(CCT_PLUGINS="calls", CCT_PLUGIN_CALLS_PYTHON=WRAP, CCT_PROFILE=PROFILE)


def put(name, text):
    with open(os.path.join(WORK, name), "w") as f:
        f.write(text)


put("mode", "up")
put("profile", f"CCT_PLUGIN_CALLS_INTO=desk-session=deskbox:{FAR}\n")
import app
import _t
check = _t.checker("gw", width=100, cut=300)
C = app.PLUGINS.modules["calls"]
app.ts_self = lambda: {"ip4": "100.64.0.2"}
C.HOST_LIVE, C.toolsock.SOCK = os.path.join(WORK, "live"), os.path.join(WORK, "tools.sock")
C.toolsock.OFF, C.oldhost.HELD = os.path.join(WORK, "off"), os.path.join(WORK, "held")
os.makedirs(os.environ["CCT_DIR"], exist_ok=True)
VOICE = []  # whether the speech service was asked for: the session has a transcript of its own
app.voiceclient.config = lambda: VOICE.append(1)


def record(obj):
    data = json.dumps(obj).encode()
    return struct.pack(">cH", b"J", len(data)) + data


SOUND = struct.pack(">cH", b"A", 1920) + bytes(1920)  # 20 ms from the app there
END = {}  # what its last word has more
HEARD = []  # per connection: the bytes the far service got


def service():
    """The far call service: its hello, what the file `far-says` holds, then it listens until the hang-up and says the end."""
    while True:
        conn = door.accept()[0]
        got = bytearray()
        HEARD.append(got)
        conn.sendall(record({"hello": C.into.HELLO}))
        with open(os.path.join(WORK, "far-says")) as f:
            says = f.read()
        conn.sendall(b"".join(record(json.loads(ln)) for ln in says.splitlines()) + SOUND * (10 if "app" in says else 0))  # no sound before the press
        while data := conn.recv(65536):
            got += data
        try:
            conn.sendall(record({"end": "hung up", **END}))
        except OSError:  # the leg was cut
            HEARD.append("cut")
        conn.close()


door = socket.socket(socket.AF_UNIX)
door.bind(FAR)
door.listen(4)
threading.Thread(target=service, daemon=True).start()
PRESSED = '{"app": "pressed", "limit_s": 3600}\n'
put("far-says", PRESSED)
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
port = srv.server_address[1]
OFFER = {"type": "offer", "sdp": "v=0\r\nm=audio 9 UDP/TLS/RTP/SAVPF 111\r\n", "target": "desk-session"}


def post(path, body, agent="Mozilla/5.0"):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
    c.request("POST", "/api/calls/" + path, body=json.dumps(body), headers={
        "Origin": f"http://127.0.0.1:{port}", "Content-Type": "application/json", "X-Dash": app.DASH_TOKEN, "User-Agent": agent})
    r = c.getresponse()
    out = r.status, json.loads(r.read())
    c.close()
    return out


def get(path):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
    c.request("GET", "/api/calls/" + path, headers={"User-Agent": "Mozilla/5.0"})
    out = json.loads(c.getresponse().read())
    c.close()
    return out


def until(fn):
    stop, tick = time.monotonic() + 30, threading.Event()
    while not fn() and time.monotonic() < stop:
        tick.wait(0.02)


def rows():
    with open(os.path.join(os.environ["CCT_DIR"], "calls.jsonl")) as f:
        return [json.loads(ln) for ln in f]


def legs():
    """The ssh starts so far."""
    try:
        with open(os.path.join(WORK, "args")) as f:
            return [json.loads(ln) for ln in f]
    except FileNotFoundError:
        return []


def left():
    """Folders of a leg that are still there."""
    return [n for n in os.listdir(WORK) if n.startswith("cct-call-leg-")]


def call_up():
    st, ans = post("offer", OFFER)
    assert st == 200, ans
    open(LOG).read()  # media flowed both ways
    return C.current(), ans


# ---- refused before any ssh starts
check("a script that is not the page is refused", (post("offer", OFFER, agent="curl/8")[0], rows()[-1]["target"], legs()), (403, "desk-session", []))
put("off", "")
check("calls are off: refused", (post("offer", OFFER), rows()[-1]["why"], legs()), ((503, {"ok": False, "error": C.OFF_WHY, "case": "off"}), C.OFF_WHY, []))
os.unlink(C.toolsock.OFF)
real_off, C.toolsock.OFF = C.toolsock.OFF, os.path.join(WORK, "none", "off")
check("the switch's folder is missing: refused", (post("offer", OFFER)[0], legs()), (503, []))
C.toolsock.OFF = real_off
real_held, C.oldhost.HELD = C.oldhost.HELD, os.path.join(PROFILE, "off")
check("the old service's switch cannot be looked at: refused", (post("offer", OFFER)[0], legs()), (503, []))
C.oldhost.HELD = real_held
put("held", "")
C.oldhost.held = lambda: True
check("the old service holds it: refused", C._into_off(), True)
C.oldhost.held = lambda: False
check("it was left behind by a migration: calls are on", C._into_off(), False)
os.unlink(real_held)
put("profile", "CCT_PLUGIN_CALLS_INTO=desk-session\n")
check("a list that is not usable is said", (lambda r: (r[0], "is not usable" in r[1]["error"], legs()))(post("offer", OFFER)), (503, True, []))
put("profile", f"CCT_PLUGIN_CALLS_INTO=desk-session=deskbox:{FAR}\n")

# ---- a call
call, ans = call_up()
check("the answer names the session, and what became of the press there", (ans["target"], ans["app"], ans["limit_s"]), ("desk-session", "pressed", 3600))
check("one ssh, to the listed computer and socket", [(a["argv"][-1], a["argv"][-3].split(":")[1]) for a in legs()], [("deskbox", FAR)])
check("our tools, our chat and our speech service stay out of it", (call.tools, "tools_error" in ans, os.path.exists(C.toolsock.SOCK), os.path.exists(os.path.join(os.environ["CCT_DIR"], "calls-chat.jsonl")), VOICE), (None, False, False, False, []))
check("the socket of the leg is gone once it is used", [os.listdir(os.path.join(WORK, n)) for n in left()], [[]])
check("a second offer is refused and starts no second ssh", (post("offer", OFFER)[0], len(legs())), (409, 1))
until(lambda: HEARD[0])
check("the caller's sound arrives there", len(HEARD[0]) > 0, True)
check("the hang-up", (post("hangup", {"call_id": ans["call_id"]})[1], C.current(), left()), ({"ok": True, "was_active": True}, None, []))
check("the log has the start with the session, and the end the far service told", [(r["ev"], r.get("target"), r.get("why"), r.get("app_error")) for r in rows()[-2:]], [("start", "desk-session", None, None), ("end", None, "hung up", None)])

# ---- it ends from outside
call, _ans = call_up()
put("off", "")
call.closed.wait(30)
check("calls switched off in a call: it ends", (C.current(), rows()[-1]["why"], left()), (None, C.OFF_WHY, []))
os.unlink(C.toolsock.OFF)
call, ans = call_up()
put("cut", "")
call.closed.wait(30)
os.unlink(os.path.join(WORK, "cut"))
check("the other computer is gone in a call: it ends, and says that the app's call may still be on", (C.current(), rows()[-1]["why"], rows()[-1]["app_error"], left()), (None, C.into.LOST, C.into.MAYBE, []))
check("... to the page too", (lambda r: (r[0], r[1]["ended"], r[1]["app_error"], r[1]["case"], r[1]["maybe"]))(post("ping", {"call_id": ans["call_id"]})), (404, C.into.LOST, C.into.MAYBE, "lost", True))

call, ans = call_up()
put("cut", "")
call.closed.wait(30)
os.unlink(os.path.join(WORK, "cut"))
check("a hang-up after the dash has ended it says so too", (lambda r: (r[0], r[1]["was_active"], r[1]["case"], r[1]["maybe"], r[1]["app_error"]))(post("hangup", {"call_id": ans["call_id"]})), (200, False, "lost", True, C.into.MAYBE))
check("a hang-up that names no call is told nothing", post("hangup", {}), (200, {"ok": True, "was_active": False}))

call, ans = call_up()
call.proc.kill()
call.closed.wait(30)
check("the media child is killed in a call: nobody said the end, so the app's call may still be on", (rows()[-1]["why"], rows()[-1]["app_error"]), ("the call helper stopped", C.into.MAYBE))
until(lambda: not os.path.exists(f"/proc/{legs()[-1]['pid']}"))
check("... and its ssh went with it", os.path.exists(f"/proc/{legs()[-1]['pid']}"), False)
check("... a killed child leaves the leg's folder, empty", [os.listdir(os.path.join(WORK, n)) for n in left()], [[]])
for name in left():
    os.rmdir(os.path.join(WORK, name))

# ---- no call
put("mode", "refuse")
check("the other computer does not answer", (post("offer", OFFER), rows()[-1]["why"], C.current(), left()), ((503, {"ok": False, "error": C.into.AWAY, "case": "down"}), C.into.AWAY, None, []))
put("mode", "up")
put("far-says", '{"end": "somebody is using the computer"}\n')
check("the far service refuses: its own reason", post("offer", OFFER), (503, {"ok": False, "error": "somebody is using the computer", "case": "desk"}))
put("far-says", '{"app": "refused"}\n')
threading.Thread(target=lambda: open(LOG).read(), daemon=True).start()  # the stand-in aiortc waits for a reader of its log
check("no press, no call", (post("offer", OFFER), C.current()), ((503, {"ok": False, "error": "the app's call button was not pressed there", "case": "button"}), None))
END["app_error"] = "look at the app"
threading.Thread(target=lambda: open(LOG).read(), daemon=True).start()
check("... with what the far service said last, in the answer and in the log", (post("offer", OFFER)[1], rows()[-1]["app_error"]),
      ({"ok": False, "error": "the app's call button was not pressed there", "app_error": "look at the app", "case": "button", "maybe": True}, "look at the app"))
END.clear()
for what, body, want in (("dies without a word", "exit 0", f"the call helper exited without an answer; {C.into.MAYBE}"),
                         ("refuses by itself, before any leg", """echo '{"ok": false, "error": "no aiortc"}'""", "no aiortc")):
    put("child", f"#!/bin/sh\nread x\n{body}\n")
    os.chmod(os.path.join(WORK, "child"), 0o700)
    os.environ["CCT_PLUGIN_CALLS_PYTHON"] = os.path.join(WORK, "child")
    check(f"a media child that {what}", (post("offer", OFFER)[1]["error"], rows()[-1]["why"]), (want, want))
os.environ["CCT_PLUGIN_CALLS_PYTHON"] = WRAP
put("far-says", "")
said = []
t = threading.Thread(target=lambda: said.append(post("offer", OFFER)))
seen = len(HEARD)
t.start()
until(lambda: len(HEARD) > seen)
put("cut", "")
t.join(60)
os.unlink(os.path.join(WORK, "cut"))
check("it goes away during the start: the press may have been made", said, [(503, {"ok": False, "error": f"{C.into.LOST}; {C.into.MAYBE}", "case": "lost", "maybe": True})])

# ---- a page takes its call up again: the same call and the same leg, never a second press
import asyncio


def again(ans, key=None, **more):
    return post("offer", {**OFFER, "call_id": ans["call_id"], "rejoin": key or ans["rejoin"], **more})


put("far-says", PRESSED)
C.REJOIN_GAP_S, before = 0, len(HEARD)
call, ans = call_up()
check("the answer has a key and the connection's number; the state and the log have no key", (len(ans["rejoin"]), ans["n"], ans["rejoin"] in json.dumps(get("state")), ans["rejoin"] in json.dumps(rows())), (32, 1, False, False))
keys = [ans["rejoin"]]
now = ans
for n in (2, 3, 4):
    st, now = again({**now, "call_id": ans["call_id"]})
    keys.append(now["rejoin"])
    check(f"taken up again, connection {n}", (st, now["n"], now["call_id"], "m=audio" in now["sdp"]), (200, n, ans["call_id"], True))
check("over three times: one connection to the far service, so one press", (len(HEARD) - before, len(legs()) and C.current() is call, len(set(keys))), (1, True, 4))
check("a row each, without the offer", ([(r["n"], sorted(r)) for r in rows() if r["ev"] == "rejoin"][-1]), (4, ["ev", "id", "n", "peer", "ts"]))
check("an old connection is told it moved, and does not keep the call", (post("ping", {"call_id": ans["call_id"], "n": 3}), post("ping", {"call_id": ans["call_id"]})[0], post("ping", {"call_id": ans["call_id"], "n": 4})[0]),
      ((409, {"ok": False, "error": "moved to another connection", "moved": True}), 409, 200))
WRONG = (409, {"ok": False, "error": "this call cannot be taken up again"})
check("an old key, another call, no key: refused, the call goes on", (again(ans), again(now, call_id="0" * 16), again(now, key="ü"), C.current() is call), (WRONG, WRONG, WRONG, True))
call.peer, peer = "another-device", call.peer
check("another device: refused", again(now), WRONG)
call.peer, call.held = peer, "the sound system stopped or changed"
check("a held call: refused", again(now), WRONG)
call.held = ""
C.REJOIN_GAP_S = 3600
check("too soon after the last one: refused", again(now), WRONG)
C.REJOIN_GAP_S = 0
call.rejoining.acquire()
check("one at a time", again(now), WRONG)
call.rejoining.release()
check("a test call takes nothing up", post("offer", {**OFFER, "smoke": "x", "rejoin": "x"})[0], 400)
check("nor a clone or a near call", post("offer", {**OFFER, "target": "call-master", "rejoin": "x"}), (400, {"ok": False, "error": "only a call into a session can be taken up again"}))
check("a script is refused", post("offer", {**OFFER, "rejoin": "x"}, agent="curl/8")[0], 403)
put("off", "")
check("calls off: refused", post("offer", {**OFFER, "rejoin": "x"})[0], 503)
os.unlink(C.toolsock.OFF)
put("profile", "CCT_PLUGIN_CALLS_INTO=desk-session\n")
check("a list that is not usable: refused", post("offer", {**OFFER, "rejoin": "x"})[0], 503)
put("profile", f"CCT_PLUGIN_CALLS_INTO=desk-session=deskbox:{FAR}\n")
real = call.reoffer
call.reoffer = lambda _offer: {"ok": False, "error": "no luck", "n": 5}
check("the child refuses: said, the key stays", (again(now), call.n, call.rejoin), ((503, {"ok": False, "error": "no luck"}), 4, now["rejoin"]))


def cut(_offer):
    call.held = "cut"
    return {"ok": True, "sdp": "v=0"}


call.reoffer = cut
check("a hold that comes meanwhile wins", again(now), WRONG)
call.held, call.reoffer = "", real
check("hang up works from any connection", post("hangup", {"call_id": ans["call_id"]})[1]["was_active"], True)
call, ans = call_up()
call.up = True
call.hangup("the page went away")
check("a call that was up and ended without a word of its own is not one that did not start", (lambda r: (r[1]["case"], r[1]["ended"]))(post("ping", {"call_id": ans["call_id"]})), ("ended", "the page went away"))
got = get("clips")
check("the spoken texts, every one by its fixed name", (sorted(got["clips"]) == sorted(C.CLIPS), got["clips"]["ended"].startswith("data:audio/mpeg;base64,")), (True, True))
real_helper, C.HELPER = C.HELPER, os.path.join(WORK, "no", "dash.py")
check("a text that is not there is left out", get("clips")["clips"], {})
C.HELPER = real_helper

# the child's side: the reply that answers, and the connection
box = C.Call("0" * 16, type("P", (), {"stdin": type("S", (), {"write": lambda *_: None, "flush": lambda *_: None})()})(), 20.0)
box.lines.put("nonsense")
box.lines.put(json.dumps({"ok": True, "n": 9}))
box.lines.put(json.dumps({"ok": True, "n": 2}))
check("only the reply with this number counts", box.reoffer({"sdp": "v=0"}), {"ok": True, "n": 2})
box.lines.put(None)
check("the child is gone: said, and left for who waits", (box.reoffer({"sdp": "v=0"})["ok"], box.lines.get_nowait()), (False, None))
C.REJOIN_S = 0.1
check("no reply in time", box.reoffer({"sdp": "v=0"})["ok"], False)
check("only a whole line of an offer is one", [C._offer_line(ln) is not None for ln in (
    '{"op": "offer", "type": "offer", "sdp": "x", "n": 2}\n', '{"op": "offer", "type": "offer", "sdp": "x", "n": 2}', "nonsense\n", "[1]\n", '{"op": "offer", "type": "offer", "sdp": "x"}\n', "")], [True, False, False, False, False, False])

sys.path.insert(0, os.path.join(HERE, "tests", "_fakertc"))
os.environ.update(FAKE_PA_DIR=WORK, FAKE_RTC_LOG=LOG, FAKE_RTC_MODE="hold")
import aioice.ice, aiortc, av
from aiortc.mediastreams import MediaStreamError


async def child():
    lib = {k: getattr(aiortc, k) for k in ("RTCPeerConnection", "RTCSessionDescription", "RTCConfiguration", "MediaStreamTrack")}
    lib.update(av=av, ice=aioice.ice, MediaStreamError=MediaStreamError)
    aioice.ice.get_host_addresses = lambda **_k: ["127.0.0.1"]
    done, said = asyncio.Event(), []
    link = C.Link(done)
    peer = C.Peer(lib, ["127.0.0.1"], link, done, True)
    real_reply, C.reply = C.reply, said.append
    offer = {"sdp": OFFER["sdp"], "n": 2}
    await peer.again(offer)
    first = peer.pc
    link.frames.append(b"old")
    await peer.again({**offer, "n": 3})
    await first.handlers["connectionstatechange"]()  # the closed one speaks late
    check("an old connection's state says nothing", (peer.lost is None or not done.is_set(), done.is_set()), (True, False))
    check("a new offer: the old connection is closed, what waited is thrown away", (first.connectionState, list(link.frames), [r["ok"] for r in said], done.is_set()), ("closed", [], [True, True], False))
    peer.changed("failed")
    lost = peer.lost
    peer.changed("closed")
    check("far: a lost connection starts the wait, once, and does not end the call", (peer.lost is lost, lost is not None, done.is_set()), (True, True, False))
    peer.changed("connected")
    check("... and a connection that is there ends it", (peer.lost, lost.cancelled()), (None, True))
    peer.changed("connecting")
    peer.lose()
    await peer.again({"sdp": OFFER["sdp"] + "a=x\r\n", "n": 4})
    peer.pc.connectionState = "connected"
    peer.give_up(peer.pc)
    check("a connection that is there is kept", peer.pc is not None, True)
    peer.pc.connectionState = "connecting"
    pc = peer.pc
    peer.give_up(pc)
    await peer.waits[-1]
    check("one that is not is closed", (peer.pc, pc.connectionState), (None, "closed"))
    os.environ["FAKE_RTC_MODE"] = "badoffer"
    await peer.again({**offer, "n": 5})
    os.environ["FAKE_RTC_MODE"] = "assert"
    await peer.again({**offer, "n": 6})
    os.environ["FAKE_RTC_MODE"] = "two"
    await peer.again({**offer, "n": 7})
    check("a bad offer ends that connection, never the call", ([(r["ok"], r["n"]) for r in said[-3:]], peer.pc, done.is_set()), ([(False, 5), (False, 6), (False, 7)], None, False))
    os.environ["FAKE_RTC_MODE"] = "hold"
    await peer.close()
    async def dies():
        raise RuntimeError("an av error, say")

    peer.tasks = [asyncio.ensure_future(dies())]
    await asyncio.sleep(0)
    await peer.close()
    check("a play task that died of anything does not stop the closing", peer.tasks, [])

    # ... and in the whole child the app's call is ended whatever the closing does
    ended = []

    class Far(C.Link):
        async def open(self, _path, leg=None):
            self.info["app"] = "pressed"

        async def close(self):
            ended.append(True)

    async def bad_close(_self):
        raise RuntimeError("closing failed")

    real = C.load, C.Link, C.Peer.close, C.watch_stdin
    C.load, C.Link, C.Peer.close = lambda: (lib, None), Far, bad_close
    C.watch_stdin = lambda _loop, over, _offers: over.set()
    args = type("A", (), {"bind": "127.0.0.1", "host": None, "sock": "-", "tools": os.path.join(WORK, "none.sock")})()
    rc = await C.run(args, {"sdp": OFFER["sdp"]})
    C.load, C.Link, C.Peer.close, C.watch_stdin = real
    check("closing that fails does not skip the end of the app's call", (rc, ended), (0, [True]))
    near = C.Peer(lib, ["127.0.0.1"], link, done, False)
    near.changed("failed")
    check("a call here ends with its connection, as before", done.is_set(), True)
    queue_, stop = asyncio.Queue(), asyncio.Event()
    queue_.put_nowait({**offer, "n": 8})
    task = asyncio.ensure_future(C._again(peer, queue_))
    while not (said and said[-1].get("n") == 8):
        await asyncio.sleep(0.01)
    task.cancel()
    await peer.close()
    r, w = os.pipe()
    real_in, sys.stdin = sys.stdin, os.fdopen(r)
    offers = asyncio.Queue()
    C.watch_stdin(asyncio.get_running_loop(), stop, offers)
    os.write(w, b'{"op": "offer", "type": "offer", "sdp": "x", "n": 2}\n')
    got = await asyncio.wait_for(offers.get(), 30)
    check("an offer on stdin is one, not the end", (got["n"], stop.is_set()), (2, False))
    os.write(w, b"hang up\n")
    await asyncio.wait_for(stop.wait(), 30)
    os.close(w)
    sys.stdin.close()
    sys.stdin, C.reply = real_in, real_reply


asyncio.run(child())

srv.shutdown()
print("all passed" if not check.bad else f"{check.bad} FAILED")
sys.exit(1 if check.bad else 0)
