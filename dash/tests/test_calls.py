#!/usr/bin/env python3
"""CALLS S2 (plugins/calls/dash.py): the WebRTC audio bridge, a plugin. Not in CCT_PLUGINS = no route; enabled = four routes behind the dash's own auth;
one call at a time; the media child gets ICE addresses from the dash's own listeners only; hang-up on page close (lease), peer end and child death.
The audio service is the real etc/calls/cct-call-host, in a thread, with its fixed places in a temp folder. Fakes: a stand-in `aiortc`/`av`/`aioice` (tests/_fakertc),
fake parec/pacat and a fake press helper; no real audio device, no network. The tool socket is the real one, with a stand-in for `cct`."""
import _bootstrap  # noqa: F401  # isolate the host profile/DB before importing the app
import argparse, asyncio, contextlib, hashlib, http.client, http.server, importlib.machinery, importlib.util, io, json, os, socket, stat, subprocess, sys, tempfile, threading, time

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
sys.path.insert(1, os.path.dirname(HERE))
FAKE = os.path.join(HERE, "tests", "_fakertc")
WORK = tempfile.mkdtemp(prefix="calls-test-")
LOG = os.path.join(WORK, "rtc.log")
os.mkfifo(LOG)
WRAP = os.path.join(WORK, "python-with-fakes")
with open(WRAP, "w") as f:  # a stand-in for the aiortc venv's python: the same `-I helper args` call, with the fake packages on the path
    f.write(f"""#!/bin/sh
shift
export FAKE_PA_DIR="{WORK}" FAKE_RTC_LOG="{LOG}" FAKE_RTC_MODE="$(cat "{WORK}/mode")"
echo "$@" > "$FAKE_PA_DIR/argv"
env > "$FAKE_PA_DIR/env"
exec {sys.executable} -I -c 'import sys, runpy; sys.path.insert(0, "{FAKE}"); sys.argv = sys.argv[1:]; runpy.run_path(sys.argv[0], run_name="__main__")' "$@"
""")
os.chmod(WRAP, os.stat(WRAP).st_mode | stat.S_IXUSR)


def script(name, body):
    p = os.path.join(WORK, name)
    with open(p, "w") as f:
        f.write("#!/bin/sh\n" + body)
    os.chmod(p, 0o700)
    return p


os.environ.update(
    CCT_PLUGINS="calls", CCT_PLUGIN_CALLS_PYTHON=WRAP, FAKE_PA_DIR=WORK,
    CCT_SECRET_TEST="must-not-reach-the-helper", PATH=os.path.join(FAKE, "bin") + os.pathsep + os.environ["PATH"],
)
import app
import _t
check = _t.checker("gw", width=100, cut=300)
C = app.PLUGINS.modules["calls"]
K = C  # the child half lives in the same file
app.ts_self = lambda: {"ip4": "100.64.0.2"}


# ---- the audio service: the real one, moved into this test's folder
loader = importlib.machinery.SourceFileLoader("cct_call_host", os.path.join(os.path.dirname(HERE), "etc", "calls", "cct-call-host"))
S = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
loader.exec_module(S)
S.SOCK, S.LIVE, S.OFF = (os.path.join(WORK, n) for n in ("audio.sock", "live", "off"))
WATCH = f"""[ "$1" = start ] || exit 0
exec /bin/bash -c 'echo pressed; while read -rN1 _; do read -r w < "{WORK}/look"; echo "$w"; done'
"""  # it stays for the call and answers each question with what look() said
S.PRESS, S.POLL_S = script("press", f'echo "$1" >> "{WORK}/pressed"\nif [ "$(cat "{WORK}/pressmode")" = "$1 refused" ]; then echo "a test" >&2; exit 1; fi\n' + WATCH), 0.02
C.HOST_SOCK, C.HOST_LIVE = S.SOCK, S.LIVE
T = C.toolsock
T.SOCK, T.OFF = os.path.join(WORK, "tools.sock"), S.OFF
C.oldhost.HELD = os.path.join(WORK, "held")  # nor what an old audio service of this computer holds
CCT = []  # what the tools ran


def fake_cct(args, _timeout):
    CCT.append(args)
    return subprocess.CompletedProcess(args, 0, '{"replies": [], "next": 4}', "")


app._cct = fake_cct


def tool(name="replies", **args):
    """One question on the tool socket, as the app's MCP server asks it. None: there is no socket."""
    with socket.socket(socket.AF_UNIX) as s:
        s.settimeout(30)
        try:
            s.connect(T.SOCK)
        except FileNotFoundError:
            return None
        live = C.current() and C.current().tools
        s.sendall(json.dumps({"tool": name, "args": args, "code": live.code if live else ""}).encode() + b"\n")
        return json.loads(s.makefile("rb").readline())


HOST = S.Host(argparse.Namespace(mic="cct-call-mic", out="cct-call-out"))
threading.Thread(target=HOST.run, daemon=True).start()


def pressmode(text):
    open(os.path.join(WORK, "pressmode"), "w").write(text)


def look(text):
    """What the press helper sees when it is asked whether the app still shows the call's chat."""
    open(os.path.join(WORK, "look"), "w").write(text + "\n")


def pressed():
    """What the press helper was asked for since the last look."""
    p = os.path.join(WORK, "pressed")
    got = open(p).read().split() if os.path.exists(p) else []
    open(p, "w").close()
    return got


def until(fn):
    """Wait for something another process does, 30 s at most; then the check that follows says what is wrong."""
    stop, tick = time.monotonic() + 30, threading.Event()
    while not fn() and time.monotonic() < stop:
        tick.wait(0.02)


def rows():
    with open(os.path.join(os.environ["CCT_DIR"], "calls.jsonl")) as f:
        return [json.loads(ln) for ln in f]


def switch_on():
    os.unlink(S.OFF)


pressmode("ok")
look("ok")
os.makedirs(os.environ["CCT_DIR"], exist_ok=True)
OFFER = {"type": "offer", "sdp": "v=0\r\nm=audio 9 UDP/TLS/RTP/SAVPF 111\r\n", "target": "call-master"}

srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
port = srv.server_address[1]


def req(method, path, body=None, token=True, **headers):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
    if method == "POST":
        headers.setdefault("Origin", f"http://127.0.0.1:{port}")
        headers["Content-Type"] = "application/json"
        if token:
            headers["X-Dash"] = app.DASH_TOKEN
    c.request(method, path, body=json.dumps(body) if body is not None else None, headers=headers)
    r = c.getresponse()
    b = r.read()
    c.close()
    return r.status, (json.loads(b) if b else None)


LAST = {}


def offer(mode="ok", media=True):
    """POST an offer; a call that got media also reads the fake's FIFO (blocks until the helper pulled frames from parec) into LAST['log']."""
    open(os.path.join(WORK, "mode"), "w").write(mode)  # the wrapper hands it to the fake aiortc (the helper's env is filtered: nothing else gets through)
    st, body = req("POST", "/api/calls/offer", OFFER)
    if st == 200 and media:
        LAST["log"] = open(LOG).read()
    return st, body


def end(call):
    """Wait for a call to end by itself (the child exited, or its lease ran out), then for the slot to be free."""
    call.closed.wait(60)
    return C.current()


# ---- OFF: the plugin is the only switch
check("the plugin loaded: six routes, nothing else added", (sorted(app.PLUGINS.get), sorted(app.PLUGINS.post), sorted(app.PLUGINS.modules)),
      (["/api/calls/clips", "/api/calls/state"], ["/api/calls/feed", "/api/calls/hangup", "/api/calls/offer", "/api/calls/on", "/api/calls/ping"], ["calls"]))
off = subprocess.run([sys.executable, "-c", "import sys; sys.path[:0] = [%r, %r]; import app; print(sorted(app.PLUGINS.get) + sorted(app.PLUGINS.post))" % (HERE, os.path.dirname(HERE))],
                     capture_output=True, check=False, text=True, env={**os.environ, "CCT_PLUGINS": ""}, timeout=120)
check("a dash without the plugin has no calls route", (off.returncode, off.stdout.strip()), (0, "[]"))

# ---- auth: the dash's own guard in front of every route
check("state with a foreign Host is refused", req("GET", "/api/calls/state", Host="evil.example")[0], 403)
check("POST without the per-boot token is refused", req("POST", "/api/calls/offer", OFFER, token=False)[0], 403)
check("a foreign Origin is refused", req("POST", "/api/calls/offer", OFFER, Origin="http://evil.example")[0], 403)
check("nothing is running after the refusals", C.current(), None)
check("state, idle", req("GET", "/api/calls/state"), (200, {"enabled": True, "active": False, "call_id": None, "age_s": None, "outside": False, "off": False}))

# ---- offer validation: an audio offer only
for label, body in (("not an object", [1]), ("wrong type", {"type": "answer", "sdp": "x"}), ("no sdp", {"type": "offer"}),
                    ("a video m-line too", {"type": "offer", "sdp": OFFER["sdp"] + "m=video 9 RTP/AVP 96\r\n"}),
                    ("a data channel", {"type": "offer", "sdp": OFFER["sdp"] + "m=application 9 UDP/DTLS/SCTP webrtc-datachannel\r\n"}),
                    # the sweep's shape: only a CR in front of the second section, which aiortc's splitlines() takes for a line end and a re.M regex does not
                    *((f"a data channel behind a bare {name}", {"type": "offer", "sdp": OFFER["sdp"] + f"a=mid:0{sep}m=application 9 UDP/DTLS/SCTP webrtc-datachannel{sep}c=IN IP4 0.0.0.0{sep}a=sctp-port:5000\r\n"})
                      for name, sep in (("CR", "\r"), ("LF", "\n"), ("VT", "\x0b"), ("NEL", "\x85"), ("U+2028", "\u2028"))),
                    ("a second audio m-line behind a bare CR", {"type": "offer", "sdp": OFFER["sdp"] + "a=mid:0\rm=audio 9 RTP/AVP 0\r\n"}),
                    ("video only", {"type": "offer", "sdp": "v=0\r\nm=video 9 RTP/AVP 96\r\n"}), ("an empty m-line", {"type": "offer", "sdp": "v=0\r\nm=\r\n"}),
                    ("no m-line", {"type": "offer", "sdp": "v=0\r\n"}),
                    ("too large", {"type": "offer", "sdp": OFFER["sdp"] + "a=" + "x" * C.SDP_MAX + "\r\n"})):
    check(f"offer refused: {label}", (req("POST", "/api/calls/offer", body)[0], C.current()), (400, None))

for label, body in (("none", {k: v for k, v in OFFER.items() if k != "target"}), ("empty", {**OFFER, "target": ""}), ("an option", {**OFFER, "target": "--all"})):
    st, err = req("POST", "/api/calls/offer", body)
    check(f"no fallback: a target that is {label} is refused", (st, "reload" in err["error"], C.current()), (400, True, None))

# ---- another local user must never get a microphone into the app: the call needs the dash's local-user check enforced
for mode in ("report", "off"):
    os.environ["CCT_DASH_LOCAL_CHECK"] = mode
    st, err = req("POST", "/api/calls/offer", OFFER)
    check(f"CCT_DASH_LOCAL_CHECK={mode}: the offer is refused, nothing started", (st, "CCT_DASH_LOCAL_CHECK=enforce" in err["error"], mode in err["error"], C.current()), (503, True, True, None))
os.environ["CCT_DASH_LOCAL_CHECK"] = "enforce"
check("enforce (explicit, like the default): the offer passes the check", (req("POST", "/api/calls/offer", {"type": "bad"})[0]), 400)
del os.environ["CCT_DASH_LOCAL_CHECK"]

check("CRLF, LF and bare CR offers with one audio m-line are all fine", [C._offer_problem({"type": "offer", "sdp": OFFER["sdp"].replace("\r\n", e)}) for e in ("\r\n", "\n", "\r")], [None] * 3)
real_available, app.peeruid.available = app.peeruid.available, lambda: False
st, err = req("POST", "/api/calls/offer", OFFER)
check("a machine that cannot tell its local users apart: refused although the mode says enforce", (st, "/proc/net/tcp" in err["error"], C.current()), (503, True, None))
app.peeruid.available = real_available

check("no call: no tool socket", tool(), None)

# ---- a call: answer, one at a time, media both ways, ends when the caller's track ends
st, ans = offer("hold")
call = C.current()
check("the app's start button was pressed and the time limit is told", (ans["app"], ans["limit_s"], pressed()), ("pressed", 3600, ["start"]))
check("the answer names whom the call is", ans["target"], "call-master")
check("the call log says who called", [(r["ev"], r["id"], r["peer"], r["app"]) for r in rows()], [("start", ans["call_id"], "127.0.0.1", "pressed")])
check("offer -> answer with a call id and the lease", (st, ans["ok"], ans["type"], len(ans["call_id"]), ans["lease_s"]), (200, True, "answer", 16, C.LEASE_S))
check("in a call the app's tools run one fixed cct command; a tool that is not in the list runs nothing", (tool(), tool("send"), CCT),
      ({"replies": [], "next": 4}, {"error": "unknown tool"}, [["calls", "tool", "replies", '{"since": 0}']]))
check("the call log has both, with the call's id", [(r["ev"], r["id"], r["tool"], r["result"]) for r in rows()[1:]],
      [("tool", ans["call_id"], "replies", "ok"), ("tool", ans["call_id"], "?", "unknown tool")])
home, os.environ["HOME"] = os.environ["HOME"], WORK  # bash reads its login files there
check("the app's shell tool runs a command as this user, in the call only", tool("shell", command="echo $((6*7)) $CCT_SEND_ORIGIN")["output"], "42 call-master\n")
os.environ["HOME"] = home
check("... and the log has the command before and after, not its output", [(r["id"], r["cmd"], r["result"], r.get("rc")) for r in rows()[3:]],
      [(ans["call_id"], "echo $((6*7)) $CCT_SEND_ORIGIN", res, rc) for res, rc in (("started", None), ("ok", 0))])
cands = [ln.split()[4] for ln in ans["sdp"].splitlines() if ln.startswith("a=candidate")]
check("the answer's candidates are the dash's own listeners (loopback + tailnet) and not the interface the library would have used", cands, ["127.0.0.1", "100.64.0.2"])
check("state, active", (req("GET", "/api/calls/state")[1]["active"], req("GET", "/api/calls/state")[1]["call_id"]), (True, ans["call_id"]))
st2, err = req("POST", "/api/calls/offer", OFFER)
check("a second offer while one is up: 409, and no second helper", (st2, "already up" in err["error"], C.current() is call), (409, True, True))
check("ping: wrong id, malformed id, no id at all (another open page must not keep this call alive): 404", (req("POST", "/api/calls/ping", {"call_id": "0" * 16})[0], req("POST", "/api/calls/ping", {"call_id": 5})[0], req("POST", "/api/calls/ping", {})[0], C.ping(None, None, [])[0]), (404, 404, 404, 404))
check("ping with the id renews the lease", (req("POST", "/api/calls/ping", {"call_id": ans["call_id"]}), call.expired()), ((200, {"ok": True}), False))
call.tick()
check("a tick on a live, leased call changes nothing", (C.current() is call, call.ended.is_set()), (True, False))
check("hangup naming another call does nothing", (req("POST", "/api/calls/hangup", {"call_id": "1" * 16}), C.current() is call), ((200, {"ok": True, "was_active": False}), True))
notes = os.path.join(os.environ["CCT_DIR"], "calls-notes.jsonl")
check("the call agent's note goes to the notes file, with the call's id, mode 0600, masked", (tool("call_note", asked=["ring Sam"], promised=["send it ghp_abcdefgh12345678"])["ok"], [(r["call"], r["asked"], r["promised"][0]["text"]) for r in map(json.loads, open(notes))], oct(os.stat(notes).st_mode & 0o777)),
      (True, [(ans["call_id"], ["ring Sam"], "send it [masked]")], "0o600"))
check("call_memory brings the user's call style too, the default here", tool("call_memory")["style"].startswith(open(os.path.join(os.path.dirname(T.__file__), "style.default.md")).read()[:40]), True)
check("call_memory gives the note back, as data", (tool("call_memory")["last_notes"][0]["note"], "data" in tool("call_memory")["about"]), ("asked: ring Sam | promised: send it [masked]", True))
check("the log has the two tools with no words", [(r["tool"], r["result"], "ring" in json.dumps(r)) for r in rows()[5:9]], [("call_note", "ok", False), ("call_memory", "ok", False), ("call_memory", "ok", False), ("call_memory", "ok", False)])
brief = {"tool": "call_brief", "args": {}}


def bare(asked_):
    with socket.socket(socket.AF_UNIX) as s:
        s.settimeout(30)
        s.connect(T.SOCK)
        s.sendall(json.dumps(asked_).encode() + b"\n")
        return json.loads(s.makefile("rb").readline())


got = bare(brief)
check("the brief: code, who, and the memory", (got["code"] == call.tools.code, "call-master" in got["who"], "last_notes" in got["data"]), (True, True, True))
check("a second conversation asks for the brief: refused, and the call bar says it",
      (bare(brief), req("POST", "/api/calls/ping", {"call_id": ans["call_id"]})[1]["tools_error"]), ({"error": T.STOP}, T.SECOND))
check("the code is in no log row and no chat row", got["code"] in json.dumps(rows()) + open(os.path.join(os.environ["CCT_DIR"], "calls-chat.jsonl")).read(), False)
until(lambda: os.path.exists(os.path.join(WORK, "pacat.argv")))
check("hangup: ends the call", (req("POST", "/api/calls/hangup", {"call_id": ans["call_id"]}), C.current(), call.proc.poll() is not None), ((200, {"ok": True, "was_active": True}), None, True))
check("... the app's end button was pressed, and the log has the end", (pressed(), [(r["ev"], r["why"]) for r in rows()[11:]]), (["end"], [("end", "hung up")]))
check("hung up: the tool socket is gone, and no note can be written", (tool(), tool("call_note", asked=["too late"]), "too late" in open(notes).read(), os.path.lexists(T.SOCK)), (None, None, False, False))
# ---- the tool lines of the call: what was asked, never what came back; still there right after the call
st, got = req("POST", "/api/calls/feed", {"call_id": ans["call_id"]})
check("one line per tool call, with its argument and state", (st, [(x["tool"], x["arg"], x["state"]) for x in got["lines"]]),
      (200, [("replies", "", "ok"), ("?", "", "failed"), ("shell", "echo $((6*7)) $CCT_SEND_ORIGIN", "ok"), ("call_note", "", "ok"), ("call_memory", "", "ok"), ("call_memory", "", "ok"), ("call_memory", "", "ok"), ("call_brief", "", "ok"), ("call_brief", "", "failed")]))
check("... never the output", "42 call-m" in json.dumps(got), False)
check("asked again from there: nothing new", req("POST", "/api/calls/feed", {"call_id": ans["call_id"], "after": got["next"]})[1], {"ok": True, "lines": [], "next": got["next"]})
check("another call's id: no lines", req("POST", "/api/calls/feed", {"call_id": "0" * 16}), (404, {"ok": False, "error": "no such call"}))
check("a request that names no call, or a wrong `after`: refused",
      [req("POST", "/api/calls/feed", b)[0] for b in ([1], {}, {"call_id": "x"}, {"call_id": ans["call_id"], "after": "1"}, {"call_id": ans["call_id"], "after": True})], [400] * 5)
real_owner, app.tailnet_owner_ok = app.tailnet_owner_ok, lambda ip: False
check("the lines need the page's token, and the owner",
      (req("POST", "/api/calls/feed", {"call_id": ans["call_id"]}, token=False)[0], req("POST", "/api/calls/feed", {"call_id": ans["call_id"]}, **{"X-Cct-Peer": "100.64.0.9"})[0]), (403, 403))
app.tailnet_owner_ok = real_owner
check("hangup again: nothing to end", req("POST", "/api/calls/hangup", {}), (200, {"ok": True, "was_active": False}))
check("ping after the call: 404 that says how it ended", req("POST", "/api/calls/ping", {"call_id": ans["call_id"]}), (404, {"ok": False, "error": "no such call", "ended": "hung up"}))
check("... but only for that call", req("POST", "/api/calls/ping", {"call_id": "0" * 16}), (404, {"ok": False, "error": "no such call"}))

parec_argv, pacat_argv = (open(os.path.join(WORK, n)).read() for n in ("parec.argv", "pacat.argv"))
check("the call host's nodes, raw 48 kHz mono s16", (parec_argv, pacat_argv),
      ("-d cct-call-out.monitor --format=s16le --rate=48000 --channels=1 --raw --latency-msec=20", "-p -d cct-call-mic --format=s16le --rate=48000 --channels=1 --raw --latency-msec=20"))
args = open(os.path.join(WORK, "argv")).read().split()
check("the helper got the dash's listeners and the audio service's socket", args[1:], ["--bind", "127.0.0.1,100.64.0.2", "--sock", S.SOCK, "--tools", T.SOCK])
env = dict(ln.split("=", 1) for ln in open(os.path.join(WORK, "env")).read().splitlines() if "=" in ln)
check("the helper's env: none of the dash's settings or secrets", [k for k in env if k.startswith("CCT_")], [])

st, ans = offer("ok")
call = C.current()
check("a second call after the first: fine", st, 200)
end(call)
check("the caller's track ended: the helper exited, the call is over, the slot is free", (call.proc.poll(), C.current()), (0, None))
check("the app's output became 20 ms frames with running timestamps", LAST["log"], "[0, 960]")
check("both audio children are gone (parec was told to stop, pacat drained)", [subprocess.run(["kill", "-0", open(os.path.join(WORK, n)).read()], capture_output=True, check=False).returncode != 0 for n in ("parec.pid", "pacat.pid")], [True, True])

check("... and the log says so", rows()[-1]["why"], "hung up")
pressed()

VOICE = b"".join(bytes([i]) * 1920 for i in (1, 2, 3))


def spoken():
    return open(os.path.join(WORK, "pacat.in"), "rb").read()


open(os.path.join(WORK, "pacat.in"), "w").close()  # not an earlier call's
offer("hold")
until(lambda: spoken() == VOICE)
check("the caller's voice reached the mic sink in order (3 x 20 ms)", spoken() == VOICE, True)

# ---- the audio service ends or refuses the call: the page is told why
pressmode("end refused")
call = C.current()
check("before the switch the tools answer", tool()["next"], 4)
open(S.OFF, "w").close()
check("`cct calls off`: no tool runs from that moment, also while the app's button is still being pressed", tool() in (None, {"error": "no call is up"}), True)
until(lambda: call.proc.poll() is not None)
call.tick()
check("`cct calls off` ends the call at once", (C.current(), rows()[-1]["why"], rows()[-1]["app_error"]), (None, "calls are switched off (cct calls on)", "a test"))
check("the page hears it on its next ping, with what the app needs by hand", req("POST", "/api/calls/ping", {"call_id": call.id})[1],
      {"ok": False, "error": "no such call", "ended": "calls are switched off (cct calls on)", "app_error": "a test"})
st, err = offer("ok", media=False)
check("switched off: no new call, and the log has the try", (st, err["error"], C.current(), rows()[-1]["ev"]), (503, "calls are switched off (cct calls on)", None, "refused"))
switch_on()
offer("hold")
check("hang up when the app's button did not work: the page is told", req("POST", "/api/calls/hangup", {}), (200, {"ok": True, "was_active": True, "app_error": "a test"}))
pressmode("start refused")
pressed()
st, err = offer("hold")
check("start refused: no call, and the bar is told why", (st, err["error"], C.current(), rows()[-1]["ev"]), (503, "the call did not start: a test", None, "refused"))
until(lambda: not os.path.exists(S.LIVE))
check("... end is pressed all the same: an older voice call may still be up", pressed(), ["start", "end"])
pressmode("ok")

# ---- somebody touches the app during a call: held, and nothing of the call goes on
st, ans = offer("hold")
call = C.current()
pressed()
HELD = "somebody clicked or typed in the Claude app. Call again for a new chat"
real_press, go = S.press, threading.Event()


def slow_end(word):
    go.wait(30)
    return real_press(word)


S.press = slow_end
look("input")
until(lambda: call.held)
check("held: the dash knows before the end press, and no tool answers", (call.held, call.over(), tool(), os.path.lexists(T.SOCK), pressed()), (HELD, True, None, False, []))
check("... the page is told on its next ping, and nothing about the tools", req("POST", "/api/calls/ping", {"call_id": call.id}), (200, {"ok": True, "held": HELD}))
go.set()
check("... and by its hang-up", req("POST", "/api/calls/hangup", {"call_id": call.id}), (200, {"ok": True, "was_active": True, "held": HELD}))
check("the log says why, and the app's end button was pressed", (rows()[-1]["why"], pressed(), C.current()), ("held: " + HELD, ["end"], None))
S.press = real_press
look("ok")

# ---- a program that goes around the dash has the audio: visible, and no second listener
other = socket.socket(socket.AF_UNIX)
other.connect(S.SOCK)
other.recv(3)
until(lambda: os.path.exists(S.LIVE))
check("somebody else holds the call audio: the state says so", req("GET", "/api/calls/state")[1], {"enabled": True, "active": False, "call_id": None, "age_s": None, "outside": True, "off": False})
st, err = offer("ok", media=False)
check("... and a call is refused", (st, err["error"], C.current()), (503, "another program holds the call audio", None))
other.close()
until(lambda: not os.path.exists(S.LIVE))

st, ans = offer("fail")
call = C.current()
end(call)
check("the peer connection failing ends the call", (st, C.current(), call.proc.poll()), (200, None, 0))

offer("hold")
call = C.current()
HOST.call.tools["parec"].kill()
until(lambda: call.proc.poll() is not None)
call.tick()
check("a sound tool ending hangs the call up, and the log names it", (C.current(), rows()[-1]["why"]), (None, "the call sound stopped (parec ended)"))

# ---- the lease: the page is gone (closed tab, crash), nobody hangs up
st, ans = offer("hold")
call = C.current()
call.lease_s = 0.4  # only now: on a loaded host it could run out before the call has sound, and offer() waits for that
end(call)
check("no ping for a lease: hung up, helper stopped", (st, ans["lease_s"], C.current(), call.proc.poll() is not None), (200, 20.0, None, True))
check("expired() is the lease and nothing else", (call.expired(now=call.last_ping + 0.39), call.expired(now=call.last_ping + 0.5)), (False, True))

# ---- the helper refuses: nothing is left running and the slot is free
for label, mode, want in (("a candidate on another address", "leak", "outside the dash's own listeners"), ("a non-host candidate", "srflx", "(srflx)"),
                          ("a malformed offer", "badoffer", "ValueError: bad sdp")):
    st, err = offer(mode)
    check(f"helper refuses: {label}", (st, want in err["error"], C.current()), (503, True, None))
os.environ["CCT_PLUGIN_CALLS_PYTHON"] = sys.executable
st, err = offer("ok")
check("no aiortc for the helper's python: 503 that names the fix", (st, "pip install aiortc" in err["error"], C.current()), (503, True, None))
os.environ["CCT_PLUGIN_CALLS_PYTHON"] = WRAP
C.HOST_SOCK = os.path.join(WORK, "nobody")
st, err = offer("ok", media=False)
check("no audio service: 503 that names it", (st, "is cct-call-host installed and running" in err["error"], C.current()), (503, True, None))
C.HOST_SOCK = S.SOCK

# ---- the helper itself is broken or silent
os.environ["CCT_PLUGIN_CALLS_PYTHON"] = "/nonexistent/python"
st, err = offer("ok")
check("a helper that cannot start: 503, slot free", (st, "cannot start the call helper" in err["error"], C.current()), (503, True, None))
for label, body, want in (("exits without an answer", "read x\nexit 0\n", "exited without an answer"), ("answers with noise", "read x\necho noise\n", "exited without an answer"),
                          ("answers with a list", "read x\necho '[1]'\n", "exited without an answer"),
                          ("answers ok but no sdp", "read x\necho '{\"ok\": true, \"type\": \"answer\"}'\n", "refused the offer"),
                          ("says no", "read x\necho '{\"ok\": false, \"error\": \"nope\"}'\n", "nope")):
    os.environ["CCT_PLUGIN_CALLS_PYTHON"] = script("fake1.sh", "shift\n" + body)
    st, err = offer("ok")
    check(f"a helper that {label}: 503, slot free", (st, want in err["error"], C.current()), (503, True, None))
C.ANSWER_S = C.STOP_S = 0.3
os.environ["CCT_PLUGIN_CALLS_PYTHON"] = script("slow.sh", "shift\nexec sleep 60\n")
st, err = offer("ok")
check("a helper that never answers: 503 after the answer window, killed", (st, "did not answer" in err["error"], C.current()), (503, True, None))
C.ANSWER_S = 20.0
os.environ["CCT_PLUGIN_CALLS_PYTHON"] = script("stubborn.sh", "shift\nread x\necho '{\"ok\": true, \"type\": \"answer\", \"sdp\": \"s\"}'\nexec sleep 60\n")
st, ans = offer("ok", media=False)
call = C.current()
check("a helper that ignores its stdin closing is killed", (st, req("POST", "/api/calls/hangup", {})[1]["was_active"], call.proc.poll(), C.current()), (200, True, -9, None))
C.STOP_S = 30.0

# ---- the tools cannot be served: the call goes on without them, and the log says why
os.environ["CCT_PLUGIN_CALLS_PYTHON"] = WRAP
taken = socket.socket(socket.AF_UNIX)
taken.bind(T.SOCK)
taken.listen(8)
st, ans = offer("hold")
check("another program has the tool socket", (st, ans["tools_error"] == T.TAKEN, "tools_error" in rows()[-1]), (200, True, True))
check("... and every ping says it again", req("POST", "/api/calls/ping", {"call_id": ans["call_id"]}), (200, {"ok": True, "tools_error": T.TAKEN}))
req("POST", "/api/calls/hangup", {})
check("... and keeps it", T.served(T.SOCK), True)
taken.close()
fake = C.Call("0" * 16, None, 20)
C.HOST_SOCK = os.path.join(WORK, "nowhere", "audio.sock")
check("no folder of the call host's user: no tools", fake.open_tools(app)["tools_error"].endswith("nowhere: No such file or directory"), True)
agent, app.CALL_AGENT = app.CALL_AGENT, ""
check("no usable name for the call agent: no tools", "CCT_CALL_NAME" in fake.open_tools(app)["tools_error"], True)
app.CALL_AGENT, fake.no_tools = agent, ""
C.HOST_SOCK = S.SOCK
os.unlink(T.SOCK)
early = C.Call("1" * 16, None, 20)
early.hold("a test")
check("held before the tools opened: they do not stay", (early.open_tools(app), os.path.lexists(T.SOCK), early.over(), early.told()), ({}, False, True, {"held": "a test"}))
fake.ended.set()
check("hung up while the socket opened: it does not stay", (fake.open_tools(app), os.path.lexists(T.SOCK), fake.over()), ({}, False, True))

# ---- the dash dies in a call: its helper removes the socket the dash left
dead = socket.socket(socket.AF_UNIX)
dead.bind(T.SOCK)
dead.close()
open(os.path.join(WORK, "mode"), "w").write("hold")
helper = C._spawn(app)
helper.stdin.write(json.dumps({"op": "offer", **OFFER}) + "\n")
helper.stdin.flush()
open(LOG).read()
check("the helper answers", json.loads(helper.stdout.readline())["ok"], True)
helper.stdin.close()  # what a killed dash does to it
helper.stdout.read()
check("a dash that crashed: the helper ends the call and the socket is gone", (helper.wait(60), os.path.lexists(T.SOCK)), (0, False))
helper.stdout.close()

# ---- Call internals the HTTP path cannot reach
class Pipe:
    def write(self, _):
        raise OSError("closed")

    def close(self):
        raise OSError("closed")


class Dead:
    stdin = Pipe()
    stdout = io.StringIO("")

    def wait(self, timeout=None):
        return 0


c = C.Call("2" * 16, Dead(), 20.0)
check("a write to a dead helper is `did not answer`", c.answer(OFFER), {"ok": False, "error": "the call helper did not answer"})
check("hanging up a call whose stdin is already broken still ends it", (c.hangup(), c.hangup()), (True, False))

with open(os.path.join(WORK, "a-file"), "w") as f:
    f.write("")
keep, os.environ["CCT_DIR"] = os.environ["CCT_DIR"], os.path.join(WORK, "a-file")
with contextlib.redirect_stderr(io.StringIO()) as o:
    C.log_call(ev="start")
os.environ["CCT_DIR"] = keep
check("a call log that cannot be written is said and stops nothing", "cannot write the call log" in o.getvalue(), True)
check("the helper's env is PATH, HOME and LANG of the dash's", sorted(C._child_env()), sorted(k for k in ("PATH", "HOME", "LANG") if k in os.environ))

# ---- the child, as a script
sdp = "a=candidate:1 1 udp 1 127.0.0.1 9 typ host\r\na=candidate:2 1 udp 1 192.0.2.5 9 typ host\r\na=candidate:3 1 udp 1 127.0.0.1 9 typ relay\r\n"
check("candidate_problem: a foreign address, a non-host type, a clean answer", (K.candidate_problem(sdp, ["127.0.0.1"]) is not None, K.candidate_problem(sdp.splitlines()[2], ["127.0.0.1"]) is not None,
      K.candidate_problem(sdp.splitlines()[0], ["127.0.0.1"]), K.candidate_problem("", [])), (True, True, None, None))
for label, line in (("garbage", "garbage\n"), ("empty", ""), ("not an offer", '{"op": "hello"}\n'), ("no sdp", '{"op": "offer"}\n')):
    r = subprocess.run([sys.executable, "-I", C.HELPER, "--bind", "127.0.0.1", "--sock", S.SOCK, "--tools", T.SOCK], input=line, capture_output=True, check=False, text=True, timeout=60)
    check(f"child stdin {label}: exit 2 and one error line", (r.returncode, json.loads(r.stdout)["ok"]), (2, False))
sys.stdin = io.StringIO("x\n")
with contextlib.redirect_stdout(io.StringIO()):
    rc = K.main(["--bind", "a", "--sock", S.SOCK, "--tools", T.SOCK])
check("main() in-process refuses the same way", rc, 2)
sys.stdout.flush()

# ---- the child half, in this process (what the subprocess runs above is not measured), with the stand-in aiortc
ARGS = argparse.Namespace(bind="127.0.0.1,100.64.0.2", sock=S.SOCK, tools=T.SOCK, host=None)
os.environ.update(FAKE_RTC_LOG=LOG)


def inproc(mode, via_main=False, offer=None):
    """Run the child's run() (or main()) on a fake offer. 'hold' = the call stays up until stdin closes (the dash's hang-up); the others end by themselves.
    -> (exit code, the one line it printed as a dict, what the fake aiortc logged from the FIFO or None)."""
    os.environ["FAKE_RTC_MODE"] = mode
    r, w = os.pipe()
    old_in, sys.stdin = sys.stdin, os.fdopen(r)
    got, out, shut = {}, io.StringIO(), threading.Lock()

    def closer():
        with shut:
            with contextlib.suppress(OSError):
                os.close(w)

    def reader():
        got["log"] = open(LOG).read()
        if mode == "hold":
            closer()  # media flowed: now the dash hangs up

    t = threading.Thread(target=reader) if mode in ("ok", "hold", "fail") else None
    if via_main:
        os.write(w, (json.dumps({"op": "offer", **OFFER}) + "\n").encode())
    sys.path.insert(0, FAKE)
    try:
        if t:
            t.start()
        with contextlib.redirect_stdout(out):
            rc = K.main(["--bind", ARGS.bind, "--sock", S.SOCK, "--tools", T.SOCK]) if via_main else asyncio.run(K.run(ARGS, offer or OFFER))
        if t:
            t.join(30)
            assert not t.is_alive(), (rc, out.getvalue())
    finally:
        sys.path.remove(FAKE)
        for m in [m for m in sys.modules if m.split(".")[0] in ("aiortc", "av", "aioice")]:
            del sys.modules[m]
        closer()  # EOF first: the child's stdin thread may still sit in readline, which would block close()
        sys.stdin.close()
        sys.stdin = old_in
    return rc, json.loads(out.getvalue().splitlines()[0]), got.get("log")


rc, line, log = inproc("ok")
check("child: offer -> answer, ends when the caller's track ends", (rc, line["ok"], line["type"], log), (0, True, "answer", "[0, 960]"))
check("child: the same through main() (reads the offer line itself)", (lambda r: (r[0], r[1]["ok"]))(inproc("ok", via_main=True)), (0, True))
rc, line, log = inproc("hold")
check("child: stdin EOF is the hang-up", (rc, line["ok"], log), (0, True, "[0, 960]"))
check("child: the connection failing ends it", inproc("fail")[0], 0)
for mode, rc_want, text in (("leak", 4, "outside the dash's own listeners"), ("srflx", 4, "(srflx)"), ("badoffer", 5, "ValueError: bad sdp"), ("assert", 5, "AssertionError: odd sdp"),
                            ("two", 4, "more than one audio stream"), ("sctp", 4, "more than one audio stream")):
    rc, line, _ = inproc(mode)
    check(f"child refuses: {mode}", (rc, line["ok"], text in line["error"]), (rc_want, False, True))
sys.modules["aiortc"] = None  # `import aiortc` raises ImportError: the venv was not made
with contextlib.redirect_stdout(io.StringIO()) as o:
    rc = asyncio.run(K.run(ARGS, OFFER))
del sys.modules["aiortc"]
check("child without aiortc: exit 3, names the fix", (rc, "pip install aiortc" in o.getvalue()), (3, True))


# ---- the link to the audio service, driven directly
async def link_alone():
    """A service that says nothing after its first word: the beat keeps the call alive, late sound is dropped, a missing last word is said."""
    got, done = [], asyncio.Event()

    async def service(reader, writer):
        writer.write(b"J\x00\x11" + b'{"app":"pressed"}')
        got.append(await reader.readexactly(K.FRAME_BYTES))
        done.set()
        await reader.read()

    path = os.path.join(WORK, "quiet.sock")
    server = await asyncio.start_unix_server(service, path)
    link = K.Link(asyncio.Event())
    link.send(b"early")  # no connection yet: nothing happens
    why = await link.open(path)
    await asyncio.wait_for(done.wait(), 30)
    for _ in range(100):
        link.send(bytes(65536))
    waiting = link.writer.transport.get_write_buffer_size()
    link.sent = time.monotonic() + 60  # the caller speaks: no beat is due
    await asyncio.sleep(3 * K.BEAT_S)
    beats = link.sent > time.monotonic() + 30
    link.writer.transport.abort()
    server.close()
    return why, link.info["app"], got, waiting, beats


K.BEAT_S = 0.05
why, state, got, waiting, beats = asyncio.run(link_alone())
check("a silent caller still sends the service something", (why, state, got), (None, "pressed", [bytes(1920)]))
check("no silence is put between the caller's words", beats, True)
check("sound the service does not take is dropped, not queued", waiting < 4 * 65536, True)
K.BEAT_S = 5.0


async def no_last_word():
    async def service(_reader, writer):
        writer.write(b"J\x00\x11" + b'{"app":"pressed"}')
        await asyncio.Event().wait()

    path = os.path.join(WORK, "mute.sock")
    server = await asyncio.start_unix_server(service, path)
    link = K.Link(asyncio.Event())
    await link.open(path)
    last = await link.close()
    server.close()
    return last


K.END_S = 0.1
check("a service that does not answer the hang-up is said", asyncio.run(no_last_word()), {"end": "the call audio service did not answer the hang-up"})
K.END_S = 26.0
check("no service there: said, and nothing to close", asyncio.run(K.Link(None).open(os.path.join(WORK, "nobody"))).startswith("the call audio service does not answer"), True)


async def held_link(first):
    """The service holds the call: what waits is dropped, the words stop, the line goes on at once."""
    go_on, heard = asyncio.Event(), []

    def word(obj):
        data = json.dumps(obj).encode()
        return b"J" + len(data).to_bytes(2, "big") + data

    async def service(_reader, writer):
        writer.write(word({"app": "pressed"}) + b"A\x00\x02ab" if first else b"")
        await go_on.wait()
        writer.write(b"A\x00\x02cd" + word({"held": "a test"}) + b"A\x00\x02ef")
        await asyncio.Event().wait()

    path = os.path.join(WORK, f"held{len(first)}.sock")
    server = await asyncio.start_unix_server(service, path)
    link = K.Link(asyncio.Event())
    link.ears = argparse.Namespace(hear=lambda _role, data: heard.append(data))
    if not first:
        go_on.set()
    with contextlib.redirect_stdout(io.StringIO()) as o:
        why = await link.open(path)
        go_on.set()
        await asyncio.wait_for(link.done.wait(), 30)
    out = why, o.getvalue(), link.ears, b"ef" in heard, b"ab" in link.frames, link.info.get("end")
    link.frames.clear()
    last = await link.frame()
    for t in link.tasks:
        t.cancel()
    server.close()
    return (*out, last)


LINE = '{"held": "a test"}\n'
check("child: held in a call", asyncio.run(held_link("app")), (None, LINE, None, False, False, None, None))
check("child: held before the call was told: refused", asyncio.run(held_link("")), ("a test", LINE, None, False, False, None, None))


def alone(fn):
    """fn(the stand-in aiortc's pieces), with nothing of it left behind."""
    sys.path.insert(0, FAKE)
    try:
        return fn(K.load()[0])
    finally:
        sys.path.remove(FAKE)
        for m in [m for m in sys.modules if m.split(".")[0] in ("aiortc", "av", "aioice")]:
            del sys.modules[m]


def ended_track(lib):
    link = K.Link(asyncio.Event())
    link.info["end"] = "hung up"
    try:
        return asyncio.run(K.make_capture(lib, link).recv())
    except lib["MediaStreamError"]:
        return "ended"


check("the service ending ends the outgoing track", alone(ended_track), "ended")
open(S.OFF, "w").close()
os.environ["FAKE_RTC_MODE"] = "quiet"
with contextlib.redirect_stdout(io.StringIO()) as o:
    rc = alone(lambda _lib: asyncio.run(K.run(ARGS, OFFER)))
switch_on()
check("child: a call the service refuses is refused with its reason", (rc, json.loads(o.getvalue().splitlines()[0])), (4, {"ok": False, "error": "calls are switched off (cct calls on)"}))


# ---- offered ICE candidates: only loopback and tailnet addresses reach the library (no .local -> no mDNS socket, no check sent to any other host)
EVIL = "".join(f"a=candidate:{i} 1 udp 2130706431 {ip} 9000 typ host\r\n" for i, ip in enumerate(
    ("127.0.0.1", "100.64.0.9", "fd7a:115c:a1e0::1", "::1", "192.0.2.7", "198.51.100.4", "abc-123.local", "100.128.0.1", "fd7a:115c:a1e1::1", "2001:db8::1")))
BAD_LINES = "a=candidate:x\r\na=candidate:y 1 udp\r\n"
dirty = OFFER["sdp"] + "a=ice-ufrag:u\r\n" + EVIL + BAD_LINES + "a=end-of-candidates\r\n"
cleaned = K.clean_offer(dirty)
check("clean_offer keeps loopback + tailnet candidates and every other line", [ln.split()[4] for ln in cleaned.splitlines() if ln.startswith("a=candidate")], ["127.0.0.1", "100.64.0.9", "fd7a:115c:a1e0::1", "::1"])
check("... and drops the rest, malformed ones too, with the other lines and the CRLFs intact", (cleaned.splitlines(keepends=True)[:3], cleaned.endswith("a=end-of-candidates\r\n"), "192.0.2.7" in cleaned, ".local" in cleaned),
      (OFFER["sdp"].splitlines(keepends=True) + ["a=ice-ufrag:u\r\n"], True, False, False))
inproc("ok", offer={"type": "offer", "sdp": dirty})
reached = open(os.path.join(WORK, "remote.sdp"), newline="").read()
check("the library got only the clean offer (no .local, no off-range address)", (reached, K.clean_offer(reached) == reached), (cleaned, True))

# ---- the spoken words: the child cuts BOTH streams, the dash has them transcribed into the chat
class Heard:
    """Stands in for ears.Ears: which streams were fed."""

    def __init__(self, _send):
        self.got = []
        Heard.last = self

    def hear(self, role, data):
        self.got.append((role, len(data) > 0))

    def idle(self):
        self.got.append(("idle", True))


real_ears, K.ears.Ears = K.ears.Ears, Heard
inproc("ok", offer={**OFFER, "ears": True})
check("child: the caller's sound is 'heard', the app's is 'said'", {role for role, some in Heard.last.got if some}, {"heard", "said"})
inproc("ok")
K.ears.Ears = real_ears


async def idle_once():
    both = Heard(None)
    task = asyncio.ensure_future(K._idle(both))
    while not both.got:
        await asyncio.sleep(0.01)
    task.cancel()
    return both.got[0]


K.ears.IDLE_S, was_idle = 0.02, K.ears.IDLE_S
check("child: a stream that stopped coming is looked for", asyncio.run(idle_once()), ("idle", True))
K.ears.IDLE_S = was_idle


class Voice:
    """The dash's speech client: says what it was told to, after `go`."""

    def __init__(self, on=True):
        self.on, self.go, self.asked = on, threading.Event(), []

    def config(self):
        return ("http://127.0.0.1:9", "t") if self.on else None

    def transcribe(self, data, mime, to=None):
        self.asked.append(mime)
        self.go.wait(30)
        return 200, {"ok": True, "text": f"word {len(self.asked)}"}


def spoken_rows():
    return [(x["role"], x["text"]) for x in C.history.items()[1] if x["role"] in ("heard", "said")]


none = C.Call("b" * 16, None, 20)
none.listen(Voice(on=False))
check("no speech service: a call asks for no words", none.stt, None)
none._utterance('{"utt": "heard", "pcm": "AAAA"}\n')

voice, b64 = Voice(), "AAAAAAAA"
call = C.Call("c" * 16, None, 20)
call.listen(voice)
call._utterance(json.dumps({"utt": "heard", "pcm": b64}) + "\n")
check("before the chat has the call's header nothing is taken", call.stt.thread, None)
C.history.add(call.id, ev="start")
call.listening = True
t0 = time.monotonic()
for role in ("heard", "said"):
    call._utterance(json.dumps({"utt": role, "pcm": b64}) + "\n")
call._utterance('{"utt": "cut off')
check("the child's lines are taken at once, the speech service still busy", time.monotonic() - t0 < 10, True)
voice.go.set()
until(lambda: len(spoken_rows()) == 2)
check("both streams are lines of the call's chat, by their roles", (spoken_rows(), voice.asked), ([("heard", "word 1"), ("said", "word 2")], ["audio/wav"] * 2))
taken = []
call.stt.put, real_put = lambda role, _pcm: taken.append(role), call.stt.put
call.proc = type("P", (), {"stdout": [json.dumps({"utt": "heard", "pcm": b64}) + "\n"]})()
call._read()
check("a spoken line of the child is never taken for the offer's answer", (taken, call.lines.get_nowait(), call.lines.empty()), (["heard"], None, True))
call.stt.put = real_put
call.stt.close()
call.stt.thread.join(30)
call._utterance(json.dumps({"utt": "heard", "pcm": b64}) + "\n")
check("after the hang-up nothing more is stored", len(spoken_rows()), 2)

real_voice = app.voiceclient.config, app.voiceclient.transcribe
app.voiceclient.config, app.voiceclient.transcribe = Voice().config, lambda _data, _mime, **_kw: (200, {"ok": True, "text": "x"})
st, ans = offer("hold")
call = C.current()
check("a real offer on a dash with a speech service listens", (st, call.stt is not None, call.listening), (200, True, True))
req("POST", "/api/calls/hangup", {})
check("... and its hang-up stops it", call.stt.closed, True)
app.voiceclient.config = lambda: ("http://192.0.2.7:9", "t")
st, ans = offer("hold")
check("a speech service outside this computer and the tailnet: no words are taken, and the page is told", (C.current().stt, "not on this computer or the tailnet" in ans["voice_error"]), (None, True))
req("POST", "/api/calls/hangup", {})
app.voiceclient.config, app.voiceclient.transcribe = real_voice

# ---- the test call of `cct calls smoke`: a real call that only root's ticket starts, that registers no agent, has only the tools its clip asks for and no line in any chat
TICKET = os.path.join(WORK, "ticket")
C.smoketicket.FILE, C.smoketicket.ROOT = TICKET, os.geteuid()
adopted = []
real_adopt, C._adopt = C._adopt, lambda *_a: adopted.append(1) or ""


def ticket():
    """What root's cct-call-smoke-ticket does."""
    proof = os.urandom(32).hex()
    with open(TICKET, "w") as f:
        f.write(hashlib.sha256(proof.encode()).hexdigest())
    os.chmod(TICKET, 0o644)
    return proof


def smoke(mode="hold", media=True, **more):
    open(os.path.join(WORK, "mode"), "w").write(mode)
    st, body = req("POST", "/api/calls/offer", {"type": "offer", "sdp": OFFER["sdp"], "smoke": ticket(), **more})
    if st == 200 and media:
        open(LOG).read()
    return st, body


def chat():
    return open(os.path.join(os.environ["CCT_DIR"], "calls-chat.jsonl")).read()


def fleets(argv, _timeout):
    """cct's answer about the calls fleet: said, or raised."""
    CCT.append(argv)
    if isinstance(said, Exception):
        raise said
    return subprocess.CompletedProcess(argv, 0 if said else 1, json.dumps(said), "")


before = chat()
pressed()
said = {"fleet": "calls", "blocked": []}
app._cct = fleets
app.voiceclient.config = lambda: None
st, err = smoke()
check("a test call on a dash without a speech service: not run, and nothing in the app was pressed", (st, err["not_run"], pressed(), C.current(), rows()[-1]["smoke"]), (503, True, [], None, True))
app.voiceclient.config = lambda: ("http://192.0.2.7:9", "t")
st, err = smoke()
check("... nor with one outside this computer and the tailnet", (st, err["not_run"], "not on this computer or the tailnet" in err["error"], pressed()), (503, True, True, []))
heard_at = []
app.voiceclient.config = lambda: ("http://127.0.0.1:9", "t")
app.voiceclient.transcribe = lambda _data, _mime, to=None: heard_at.append(to) or (200, {"ok": True, "text": "Acknowledged."})
for label, bad in (("made up", "ab" * 32), ("no text", 5), ("empty", "")):
    st, err = smoke(smoke=bad)
    check(f"a ticket that is {label}: refused, nothing started", (st, C.current(), pressed(), rows()[-1]["ev"]), (403, None, [], "refused"))
check("without the calls fleet: not run, and nothing in the app was pressed", (lambda r: (r[0], r[1]["not_run"], r[1]["error"], pressed()))(smoke()), (503, True, "CCT_PLUGIN_CALLS_FLEET is not set", []))
os.environ["CCT_PLUGIN_CALLS_FLEET"], os.environ["CCT_HOST"] = "calls", "h1"
said = {"error": "no fleet of that name on this computer", "did_you_mean": []}
st, err = smoke()
check("... with a private or an unknown one too", (st, err["not_run"], "or it is private" in err["error"], pressed(), C.current()), (503, True, True, [], None))
for label, answer in (("an error", {"error": "the fleet tools are not set up"}), ("nothing", {}), ("too late", subprocess.TimeoutExpired("cct", 9))):
    said = answer
    st, err = smoke()
    check(f"cct answers the fleet tools with {label}: that is a failure", (st, "not_run" in err, bool(err["error"]), pressed()), (503, False, True, []))
said = {"fleet": "calls", "blocked": []}
check("a test call names nobody", (smoke(target="call-master")[0], C.current()), (400, None))
st, ans = smoke()
call = C.current()
check("a test call: pressed, marked, with its own limit", (st, ans["app"], ans["smoke"], ans["limit_s"], "target" in ans, pressed()), (200, "pressed", True, C.SMOKE_S, False, ["start"]))
check("... no agent was registered, and only what the clip asks for is answered", (adopted, tool(), call.tools.memory, call.tools.style), ([], {"error": T.NOT_FOR_SMOKE}, None, None))
check("... its cct ls shows this computer's agents of the calls fleet only", call.tools.smoke, ("ls", "--plain", "--host", "h1", "--no-subfleets", "--fleet", "calls"))
check("... the refusal is in the call log and on the bar", (rows()[-1]["result"], rows()[-1]["id"], call.feed.since(0)[0][-1]["state"]), (T.NOT_FOR_SMOKE, call.id, "failed"))
st, err = req("POST", "/api/calls/offer", {"type": "offer", "sdp": OFFER["sdp"], "smoke": ticket()})
check("one while a call is up: 409, and that call goes on", (st, C.current() is call), (409, True))
for role in ("heard", "said"):
    call._utterance(json.dumps({"utt": role, "pcm": b64}) + "\n")
until(lambda: len(call.words) == 2)
check("its ping tells the app's words, heard at the address that was checked", (req("POST", "/api/calls/ping", {"call_id": ans["call_id"]}), heard_at), ((200, {"ok": True, "said": ["Acknowledged."]}), [("http://127.0.0.1:9", "t")] * 2))
call.words.append({"n": 1, "role": "call", "text": "no transcript: x", "bad": True})
check("... and why there are none", req("POST", "/api/calls/ping", {"call_id": ans["call_id"]})[1]["stt_error"], "no transcript: x")
call.t_up = time.monotonic() - C.SMOKE_S + 60
call.tick()
check("before its limit it goes on", C.current() is call, True)
call.t0 -= 1000  # the presses before the answer do not count
call.tick()
check("... whatever came before the answer", C.current() is call, True)
call.t_up = time.monotonic() - C.SMOKE_S
call.ping()
call.tick()
check("at its limit it ends, whatever pings come", (C.current(), rows()[-1]["why"], rows()[-1]["smoke"], pressed()), (None, "the 90 second limit of a test call", True, ["end"]))
st, ans = smoke()
call = C.current()
look("input")
until(lambda: call.held)
check("a held one says so", req("POST", "/api/calls/ping", {"call_id": call.id})[1]["held"], HELD)
req("POST", "/api/calls/hangup", {"call_id": call.id})
look("ok")
pressmode("start refused")
st, err = smoke()
check("a refused start", (st, err["error"], rows()[-1]["smoke"]), (503, "the call did not start: a test", True))
until(lambda: not os.path.exists(S.LIVE))
pressmode("ok")
os.environ["CCT_PLUGIN_CALLS_PYTHON"] = script("unpressed.sh", "shift\nread x\necho '{\"ok\": true, \"type\": \"answer\", \"sdp\": \"s\"}'\nread y\n")
st, err = smoke(media=False)
check("a call nobody pressed the app's button for is no test call", (st, err["error"], C.current()), (503, "test calls need the press helper", None))
os.environ["CCT_PLUGIN_CALLS_PYTHON"] = WRAP
# a sim call: a test call that may act on two dummy agents (plugins/calls/simcall.py)
n = len(rows())
for label, body in (("a mode without a ticket", {"mode": "sim"}), ("an unknown mode", {"smoke": "x", "mode": "all"}), ("a mode that is no text", {"smoke": "x", "mode": True})):
    st, err = req("POST", "/api/calls/offer", {"type": "offer", "sdp": OFFER["sdp"], **body})
    check(f"{label}: 400, nothing started", (st, err["error"], C.current(), len(rows())), (400, "unknown mode", None, n))
st, err = req("POST", "/api/calls/offer", {"type": "offer", "sdp": OFFER["sdp"], "smoke": "ab" * 32, "mode": "sim"})
check("a sim call needs root's ticket too, and its refusal says the mode", (st, C.current(), rows()[-1]["ev"], rows()[-1]["smoke"], rows()[-1]["mode"]), (403, None, "refused", True, "sim"))
pressed()
open(os.path.join(WORK, "mode"), "w").write("hold")
st, ans = req("POST", "/api/calls/offer", {"type": "offer", "sdp": OFFER["sdp"], "smoke": ticket(), "mode": "sim"})
open(LOG).read()
call = C.current()
check("a sim call: pressed, marked in the answer and in the log", (st, ans["app"], ans["smoke"], ans["mode"], rows()[-1]["ev"], rows()[-1]["mode"]), (200, "pressed", True, "sim", "start", "sim"))
check("... it speaks as the third dummy and lists only the fleet jsim", (call.tools.name, call.tools.smoke), ("jsim-caller", ("ls", "--plain", "--host", "h1", "--no-subfleets", "--fleet", "jsim")))
check("... it has the allow list, and its rows say the mode", (tool(), rows()[-1]["result"], rows()[-1]["mode"]), ({"error": T.NOT_FOR_SMOKE}, T.NOT_FOR_SMOKE, "sim"))
req("POST", "/api/calls/hangup", {"call_id": call.id})
check("... its end too", (C.current(), rows()[-1]["ev"], rows()[-1]["mode"]), (None, "end", "sim"))
check("no test call left a line in the call agent's chat", chat() == before, True)
C._adopt, app._cct = real_adopt, fake_cct
app.voiceclient.config, app.voiceclient.transcribe = real_voice

HOST.stop = True
srv.shutdown()
print("all passed" if not check.bad else f"{check.bad} FAILED")
sys.exit(1 if check.bad else 0)
