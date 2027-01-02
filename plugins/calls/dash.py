"""The `calls` plugin's dash side: CALLS S2, the WebRTC audio bridge between the dash and the call host's PipeWire pair (docs/CALLS-BRIDGE.md).

Enabled by `calls` in CCT_PLUGINS (default: not). Without it no route exists, nothing new listens and the dash shows nothing. With it six routes join
the dash's own, behind its auth (local-user check, tailnet-owner check, Host check; a POST also needs the per-boot X-Dash token) and on the dash's
own listeners (loopback + this node's tailnet address):

  GET  /api/calls/state                 -> {enabled, active, call_id, age_s, outside, off}  (off: the kill switch is on)
  GET  /api/calls/clips                 -> {ok, clips: {name: data URL}}   the page's spoken texts
  POST /api/calls/offer  {type, sdp, target, call_id, rejoin}  a page takes its call into a session up again (docs/CALLS-BRIDGE.md)
  POST /api/calls/offer  {type, sdp}    -> {ok, call_id, type, sdp, lease_s}   (the answer; 409 while a call is up)
  POST /api/calls/offer  {type, sdp, smoke}  the test call of `cct calls smoke`: `smoke` is a ticket only root gives out, and the call registers no agent, has only
                                           the tools its clip asks for (toolsock.py) and no chat lines, ends after SMOKE_S, and its ping also answers {said: [the app's words]}
  POST /api/calls/ping   {call_id}      -> {ok, tools_error?}   the page sends one every few seconds; no ping for LEASE_S = hang up
  POST /api/calls/hangup {call_id?}     -> {ok, was_active}
  POST /api/calls/on     {}              -> {ok}   undoes `cct calls off` (docs/CALLS-BRIDGE.md, "Turning calls on")
  POST /api/calls/feed   {call_id, after?} -> {ok, lines, next}   the call's tool calls, one line each (feed.py)

The sound is not the dash's: `cct-call-host` (etc/calls/, root-installed) runs beside the dash, as the same user, owns the sound tools and the press of the app's
call button, and serves ONE client at a time on HOST_SOCK. It also holds the time limit and the kill switch (`cct calls off`). The offer's answer has
`app` ("pressed") and `limit_s`; the hangup's has `app_error` when the app's end button was not pressed. The service HOLDS a call when the app may show another
chat than the one the call began in: from that word on no tool runs and nothing is written down, the page is told (`held` in the ping's and the hangup's answer), and the call ends.

WebRTC (ICE, DTLS, SRTP, Opus) cannot be done with the stdlib, so each call runs ONE CHILD: this same file started as a script with `aiortc` from the venv
named by `CCT_PLUGIN_CALLS_PYTHON` (default: the dash's python). The dash and the child talk JSON lines over the child's stdin/stdout. The dash side
imports nothing outside the stdlib; the child imports aiortc lazily and answers 503-able errors that name the fix when it is missing.

Child protocol. stdin: one {"op": "offer", "type": "offer", "sdp": ...}, then EOF = hang up. In a call into a session a later whole line of that shape with a number `n` is a new connection for the same call (the reply has `n`); anything else still ends it. stdout: one {"ok": true, "type": "answer", "sdp": ..., "app": ...}
or {"ok": false, "error": ...}, and after an answer one {"end": why, "app_error"?} when the call is over. It exits when stdin closes, the peer connection
fails or closes, or the audio service ends the call. Media: the caller's voice (Opus in, decoded to 48 kHz mono s16) goes to the audio service, and the
app's sound comes back from it (its protocol: etc/calls/cct-call-host). Last, it removes a tool socket (--tools) that a crashed dash left. Network: ICE gathers on the --bind addresses ONLY (the dash's own listeners) with no
STUN/TURN server, and the answer is refused if a candidate is not a host candidate on one of them.
"""

import argparse
import asyncio
import base64
import collections
import contextlib
import hmac
import importlib.util
import ipaddress
import json
import os
import queue
import re
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.parse
from fractions import Fraction

# ======================= the dash side =======================
HOST_SOCK = "/run/cct-call/host/audio.sock"  # the audio service, etc/calls/cct-call-host
HOST_LIVE = "/run/cct-call/host/live"  # it exists while the service has a client, whoever that is
LEASE_S = 20.0  # no ping this long = the page is gone (closed, crashed, off the tailnet): hang up
ANSWER_S = 45.0  # how long the child may take to answer an offer: a refused start is a start and an end press, 20 s each
END_S = 42.0  # how long the audio service may take to end a call: at most two presses of the app's button, 20 s each
STOP_S = 46.0  # how long a child gets to exit after its stdin closed before it is killed
SMOKE_S = 90.0  # how long a test call may last after its answer, whatever pings come; looked at every LEASE_S / 4
NO_PRESS = "the press helper is not installed"  # cct-call-host's words: then nothing was ever clicked in the app
REJOIN_GAP_S = 2.0  # at least this long between two times a page takes its call up again
REJOIN_S = 6.0  # how long the child may take to answer that: less than the page waits for the dash
LOSS_S = 30.0  # the child keeps a call into a session this long without a connection to the page (the lease is shorter)
CONNECT_S = 10.0  # a connection taken up again that is not there by then is closed
CLIPS = ("down", "lost", "off", "busy", "desk", "locked", "notready", "session", "button", "open", "held", "net", "failed", "ended", "maybe")  # clips/<name>.mp3
SDP_MAX = 12 * 1024  # an audio-only offer is 1-4 KB; the dash's own body limit for these routes is 16 KB
HELPER = os.path.abspath(__file__)  # this file is also the helper: `python -I dash.py --bind ...` runs main() below
_NETS = tuple(ipaddress.ip_network(n) for n in ("127.0.0.0/8", "::1/128", "100.64.0.0/10", "fd7a:115c:a1e0::/48"))  # loopback + the tailnet
_ID_RE = re.compile(r"[0-9a-f]{16}")
_TARGET_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}")  # an agent's name, never an option


def _sibling(name):
    """A module of this plugin. The dash and the helper load THIS file by its path, so there is no package to import from."""
    spec = importlib.util.spec_from_file_location("cct_calls_" + name, os.path.join(os.path.dirname(HELPER), name + ".py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


toolsock = _sibling("toolsock")  # the socket the app asks its fleet tools on, only while a call is up
memory_mod = _sibling("memory")  # the call agent's notes of its calls, and what it is told when a call starts
native = _sibling("native")  # the commands the app may run there, as a cct agent of this user
style = _sibling("style")  # the user's call style file, which the call agent reads and adds to
clonefile = _sibling("clonefile")  # the one writer of a voice clone's folder
feed = _sibling("feed")  # one line per tool call, for the call bar and the call agent's chat
ears = _sibling("ears")  # the call's spoken words, by our own speech-to-text
smoketicket = _sibling("smoketicket")  # who may start a test call
simcall = _sibling("simcall")  # a test call that may act on two dummy agents
into = _sibling("into")  # a call into a desktop session on another computer
oldhost = _sibling("oldhost")  # a call host that was not migrated: the audio service holds the kill switch too


def _child_env():
    """The helper's env: PATH, HOME and LANG as they are, none of the dash's settings."""
    return {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "LANG")}


def _state(name):
    """A file of the call's state, next to the call log."""
    return os.path.join(os.environ.get("CCT_DIR") or os.path.expanduser("~/.cct"), name)


def _call_log():
    return _state("calls.jsonl")


history = feed.History(lambda: os.path.join(os.path.dirname(_call_log()), "calls-chat.jsonl"))  # the call agent's chat: stored for good


def _clone_history(clone):
    """The chat lines of a voice clone's call, into its folder: each row with the fleet and the master's session, which the private-fleet purge needs."""
    path = os.path.join(clone["folder"], "lines.jsonl")

    def write(row):
        clonefile.append(path, {**row, "fleet": clone["fleet"], "master": clone["id"]}, stamp=True)

    return feed.History(lambda: path, write)


def chat_items(name):
    """(token, items) of the chat the plugin keeps for `name`, or None: the dash's chat of that name is as ever. The dash asks only for the call agent (app.CALL_AGENT)."""
    token, items = history.items()
    return (token, items) if items else None


def log_call(**row):
    """One line in the call log, which only grows: the app's commands, but never sound, an agent's words or a command's output. -> whether it was written; a log that cannot be
    written does not stop a call, only the commands (toolsock.py)."""
    try:
        fd = os.open(_call_log(), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(json.dumps({"ts": int(time.time()), **row}) + "\n")
    except OSError as e:
        print(f"calls: cannot write the call log: {e}", file=sys.stderr, flush=True)
        return False
    return True


def _m_kinds(sdp):
    """The media kind of every m-line, split into lines exactly as aiortc does (`str.splitlines`: a bare CR, VT, FF, NEL, U+2028 ... ends a line too).
    A regex with re.M sees only LF, so a second section behind a bare CR would reach the library uncounted."""
    return [(ln[2:].split() or [""])[0] for ln in sdp.splitlines() if ln.startswith("m=")]


def _offer_problem(body):
    """Why this offer is refused (None = fine): a plain audio offer only. A video, data-channel or other m-line is attack surface the call does not need."""
    if not isinstance(body, dict) or body.get("type") != "offer" or not isinstance(body.get("sdp"), str):
        return 'send {"type": "offer", "sdp": "<the page\'s offer>"}'
    sdp = body["sdp"]
    if len(sdp) > SDP_MAX:
        return "offer too large"
    if _m_kinds(sdp) != ["audio"]:
        return "the offer must carry exactly one audio m-line (no video, no data channel)"
    return None


class Call:
    """One call: the helper child, its lease, and the reader thread that watches it."""

    def __init__(self, call_id, proc, lease_s, smoke=False, sim=False):
        self.id, self.proc, self.lease_s = call_id, proc, lease_s
        self.smoke, self.words, self.t_up = smoke, [], None  # a test call: its transcript stays in `words`; when it was answered
        self.sim = sim  # a test call that may act on two dummy agents: fixed here, for the whole call
        self.smoke_ls = ()  # what `cct ls` runs in a test call
        self.t0 = self.last_ping = time.monotonic()
        self.lines = queue.Queue()
        self.ended = threading.Event()  # hang-up has begun
        self.closed = threading.Event()  # hang-up is complete: the helper is gone and the slot is free
        self.lock = threading.Lock()
        self.held = ""  # why the audio service holds the call: from then on it is over for the app
        self.up = False  # it was answered: its end belongs in the call log
        self.last = {}  # the helper's last line: {"end": why, "app_error"?: why the app's end button was not pressed}
        self.read = threading.Event()  # the helper's output was read to its end
        self.tools, self.no_tools = None, ""  # the tool socket, or why the app's fleet questions do not reach it
        self.clone = None  # a voice clone's call: {name, master, id, fleet, folder}
        self.into = ""  # the session on another computer that is called: it has its own tools and its own transcript
        self.said_no = False  # the helper itself refused the offer: what it knows of the app is in its last line
        self.history = history
        self.peer, self.rejoin, self.n, self.rejoined = "", "", 1, 0.0  # a call into a session: who may take it up again, with which key, which connection counts
        self.tries, self.before = 1, ""  # numbers given to new connections, none twice; the key before the last one, until the new one was heard of
        self.rejoining = threading.Lock()
        self.feed = feed.Feed(None if smoke else lambda line: self.history.tool(self.id, line))
        self.stt = None  # ears.Transcriber, when the dash has a speech service
        self.listening = False  # the chat has the call's header: spoken lines may follow
        self.voice_error = ""  # why this call gets no words, though the dash has a speech service

    def start(self):
        threading.Thread(target=self._read, daemon=True, name=f"call-read-{self.id}").start()
        threading.Thread(target=self._watch, daemon=True, name=f"call-lease-{self.id}").start()

    def _read(self):
        for ln in self.proc.stdout:  # EOF = the child exited
            if ln.startswith('{"end"'):
                self.last = json.loads(ln)
            elif ln.startswith('{"held"'):
                self.hold(json.loads(ln)["held"])
            elif ln.startswith('{"utt"'):  # never into `lines`: that holds the offer's answer
                self._utterance(ln)
            else:
                self.lines.put(ln)
        self.lines.put(None)
        self.read.set()

    def hold(self, why):
        """The app's voice may be in another chat: no tool, no answer to one that runs, no more words. The helper ends the call."""
        self.held = why
        if self.tools:
            self.tools.close()

    def _utterance(self, ln):
        if self.stt and self.listening:
            try:
                got = json.loads(ln)
                self.stt.put(got.get("utt"), got.get("pcm"))
            except ValueError:  # a line cut off by the child's end
                pass

    def listen(self, voice):
        """Ask for the call's words when the dash has a speech service (`voice`: its client)."""
        got = voice.config()
        where, why = _checked(got[0]) if got else ("", None)
        if why:
            self.voice_error = "no transcript: the speech service " + why
            print("calls: " + self.voice_error, file=sys.stderr, flush=True)
        elif got:
            self.stt = ears.Transcriber(lambda b64: voice.transcribe(b64, "audio/wav", to=(where, got[1])), self._keep, self.over)

    def _keep(self, **row):
        """A transcribed line: into the chat, a test call's only into memory."""
        if self.smoke:
            self.words.append(row)
        else:
            self.history.add(self.id, **row)

    def said(self):
        """What a test call's ping tells besides: the app's words so far, and why there are none."""
        if not self.smoke:
            return {}
        bad = [w["text"] for w in self.words if w.get("bad")]
        return {"said": [w["text"] for w in self.words if w["role"] == "said"], **({"stt_error": bad[0]} if bad else {})}

    def _watch(self):
        """Checks the call every quarter lease (each second when nothing here holds the sound) until it ends (`ended` is what stops the wait, so a hang-up wakes it at once)."""
        while not self.ended.wait(1 if self.into else self.lease_s / 4):
            self.tick()

    def tick(self):
        """Hangs up when the lease or a test call's time ran out, or the child is gone (it exits when the peer connection closes)."""
        if self.expired():
            self.hangup("the page went away")
        elif self.smoke and self.t_up is not None and time.monotonic() - self.t_up >= SMOKE_S:
            self.hangup(f"the {SMOKE_S:.0f} second limit of a test call")
        elif self.into and _into_off():  # a call here is ended by the audio service
            self.hangup(OFF_WHY)
        elif self.proc.poll() is not None:
            self.hangup()

    def expired(self, now=None):
        return (time.monotonic() if now is None else now) - self.last_ping >= self.lease_s

    def ping(self):
        self.last_ping = time.monotonic()

    def send(self, obj):
        self.proc.stdin.write(json.dumps(obj) + "\n")
        self.proc.stdin.flush()

    def answer(self, offer):
        """-> the child's reply dict for this offer; {'ok': False, ...} when it fails, dies or is too slow."""
        try:
            self.send({"op": "offer", "type": offer["type"], "sdp": offer["sdp"], "ears": self.stt is not None})
            line = self.lines.get(timeout=ANSWER_S + (into.LEG_S if self.into else 0))
        except (OSError, ValueError, queue.Empty):
            return {"ok": False, "error": "the call helper did not answer"}
        try:
            out = json.loads(line) if line else None
        except ValueError:
            out = None
        if not isinstance(out, dict):
            return {"ok": False, "error": "the call helper exited without an answer"}
        self.said_no = out.get("ok") is not True
        return out

    def reoffer(self, offer):
        """A new connection for the same call -> the child's reply to it, or {'ok': False}. Never what answer() keeps: the app's call is as it was."""
        stop = time.monotonic() + REJOIN_S
        self.tries += 1  # a late reply to an earlier try is never taken for this one
        num = self.tries
        try:
            self.send({"op": "offer", "type": "offer", "sdp": offer["sdp"], "n": num})
            while True:
                line = self.lines.get(timeout=max(0.0, stop - time.monotonic()))
                if line is None:  # the child is gone: left for whoever else waits for it
                    self.lines.put(None)
                    break
                with contextlib.suppress(ValueError):
                    out = json.loads(line)
                    if isinstance(out, dict) and out.get("n") == num:
                        return out
        except (OSError, ValueError, queue.Empty):
            pass
        return {"ok": False, "error": "the call helper did not answer"}

    def over(self):
        """No tool runs any more: hung up, held, the helper is gone, or calls were switched off (its end press may still take seconds)."""
        return self.ended.is_set() or bool(self.held) or self.read.is_set() or _off()

    def halted(self):
        """A send that already runs must stop too: the audio service holds the call, so the order may not be the human's, or calls were switched off. A plain
        hang-up lets it end: cut off, it could leave half a message in the agent's prompt."""
        return bool(self.held) or _off()

    def open_tools(self, app):
        """Serve the app's fleet tools until the hang-up. -> tools_error(); the call goes on without them."""
        if not app.CALL_AGENT and not self.clone:
            self.no_tools = "no fleet tools in this call: CCT_CALL_NAME cannot be the call agent's name"
            return self.tools_error()
        try:
            app_uid = os.stat(os.path.dirname(HOST_SOCK)).st_uid  # the user the calls run as: root made this folder for it
        except OSError as e:
            self.no_tools = f"no fleet tools in this call: {e.filename}: {e.strerror}"
            return self.tools_error()
        if self.smoke:  # no notes and no style: nothing is read from an earlier call or written for a later one
            runs = native.Native(app.AGENT_ROOT, simcall.CALLER if self.sim else app.CALL_AGENT, extra={"CCT_CALL_TEST": "1"})
            acts = simcall.Acts(runs, app._cct) if self.sim else None
            tools = toolsock.ToolServer(app_uid, app._cct, self.over, self.log_tool, runs, smoke=self.smoke_ls, sim=acts)
            return self._serve(tools)
        styler = style.Style(os.path.dirname(_call_log()), feed.mask)
        name = self.clone["name"] if self.clone else app.CALL_AGENT
        more = {"clone": self.clone["master"], "call": self.id} if self.clone else {}
        sender = native.Native(app.AGENT_ROOT, name, self.clone["id"] if self.clone else "")
        tools = toolsock.ToolServer(app_uid, app._cct, self.over, self.log_tool, sender, style=styler, memory=self._memory(styler), halted=self.halted, **more)
        return self._serve(tools)

    def _serve(self, tools):
        """Open the socket. -> tools_error()"""
        self.no_tools = tools.open() or ""
        if self.no_tools:
            return self.tools_error()
        self.tools = tools
        if self.ended.is_set() or self.held:  # meanwhile, and that may have seen no tools to close
            tools.close()
        return {}

    def _memory(self, styler):
        """The notes of this call's agent. A clone's are only written here: cct reads them, and says what is private."""
        style_of = lambda: styler.run("call_style", {})  # noqa: E731
        if not self.clone:
            return memory_mod.Memory(self.id, lambda: _state("calls-notes.jsonl"), lambda: _state("call-profile.md"), lambda: _state("calls-chat.jsonl"), feed.mask, style_of)
        notes, lines = (os.path.join(self.clone["folder"], n) for n in ("notes.jsonl", "lines.jsonl"))
        who = {"fleet": self.clone["fleet"], "master": self.clone["id"]}

        def mine(path, limit):  # to count this call's notes and find a call without one: nothing read here reaches the app
            return [r for r in clonefile.rows(path, limit) if r.get("master") == who["master"]]

        return memory_mod.Memory(self.id, lambda: notes, lambda: _state("call-profile.md"), lambda: lines, feed.mask, style_of, rows=mine, write=lambda row: clonefile.append(notes, {**row, **who}, stamp=True))

    def log_tool(self, **row):
        """A row of the tool socket: into the call log, and its line into the feed. -> log_call's answer."""
        written = log_call(id=self.id, **row, **_marked(False, self.sim))
        if written or row.get("result") != "started":  # unwritten = the command will not run
            self.feed.add(row)
        return written

    def tools_error(self):
        """{"tools_error": why} for the call bar when the app's questions do not reach this dash. Once taken over it stays said, also when the file is put back."""
        if not self.no_tools and self.tools and self.tools.taken():
            self.no_tools = toolsock.TAKEN
            log_call(ev="tool", id=self.id, tool="", target="", result=self.no_tools, **_marked(False, self.sim))
        why = self.no_tools or (toolsock.SECOND if self.tools and self.tools.second else "")
        return {"tools_error": why} if why else {}

    def hangup(self, why=None):
        """Idempotent. Closes the helper's stdin (its own hang-up signal), then stops it; only the process this module started. The helper going away is
        also what makes the audio service end the call. `why`: who ended it here; None = the helper says."""
        with self.lock:
            if self.ended.is_set():
                return False
            self.ended.set()
        if self.stt:
            self.stt.close()
        if self.tools:
            self.tools.close()
        try:
            self.proc.stdin.close()
        except OSError:
            pass
        try:
            self.proc.wait(timeout=STOP_S)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
        self.read.wait(2)
        self.why = why or self.last.get("end") or "the call helper stopped"
        if self.up:
            secs = round(time.monotonic() - self.t0)
            log_call(ev="end", id=self.id, secs=secs, why=self.why, **self.mark(), **self.app_error())
            if not self.smoke and not self.into:
                self.history.add(self.id, ev="end", secs=secs)
        self.words.clear()
        _drop(self)
        self.closed.set()
        if self.last.get("app_error", NO_PRESS) != NO_PRESS:  # it is always about the end press
            _tell_still_on()
        return True

    def mark(self):
        """What the call log has more about a test call."""
        return _marked(self.smoke, self.sim)

    def app_error(self):
        """{"app_error": why} when the app's own call may still be running. On another computer that is so until its service has said the end: a helper that was
        killed, or never answered, may have had the button pressed there."""
        if self.last.get("app_error"):
            return {"app_error": self.last["app_error"]}
        unknown = self.into and "end" not in self.last and (not self.said_no or (self.proc.returncode or 0) < 0)
        return {"app_error": into.MAYBE} if unknown else {}

    def told(self):
        """What a hang-up's answer says: why the call was held, and app_error()."""
        err = self.app_error()
        return {**({"held": self.held} if self.held else {}), **err, **({"maybe": True} if self.into and err else {})}


CCT = "cct"
ADOPT_S = 60
_ADOPT = threading.Lock()  # two presses at once register once


def _adopt(app, h):
    """The human's press registers the pane-less identity the fleet tools speak as (`cct calls adopt`). -> "", what it just registered, or why it did not. Only a press from the
    dashboard's own page asks: the proof is the dash's one-time token, so a script, a tool call or a timer registers nothing."""
    if not app.browser_like(h.headers):
        return ""
    env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE")}  # it must never target the dash's own pane
    with _ADOPT:
        proof = app._dash_proof()
        argv = [CCT, "calls", "adopt", *(["--dash-proof"] if proof else [])]
        try:
            r = subprocess.run(argv, input=proof, capture_output=True, text=True, timeout=ADOPT_S, env=env, check=False)  # noqa: S603  argv vector, never a shell
        except (OSError, subprocess.TimeoutExpired) as e:
            return f"the fleet tools are not set up: {type(e).__name__}"
    if r.returncode == 0:  # it says something only on the press that registered
        said = [ln for ln in r.stdout.splitlines() if ln.startswith("cct calls: ")]
        return said[-1].removeprefix("cct calls: ")[:300] if said else ""
    lines = r.stderr.strip().splitlines()
    return lines[-1][:300] if lines else f"the fleet tools are not set up: cct calls adopt exited {r.returncode}"


CLONES_OFF = "voice clones are off here: the Claude app has a shell of its own, which a clone's limits do not reach"


def _app_is_ours():
    """Whether the app runs as the dash's user, with that user's shell. A clone may use no shell, and only our tool socket can refuse one."""
    try:
        return os.stat(os.path.dirname(HOST_SOCK)).st_uid == os.getuid()
    except OSError:  # nothing is installed: the call itself says so
        return False


def _clone_of(app, h, master):
    """The voice clone of `master`, registered or found by the human's press. -> (the clone, "") or (None, why not). No proof of the press: no clone."""
    if not app.browser_like(h.headers):
        return None, "only the dashboard's own page may call an agent's voice clone"
    if _app_is_ours():
        return None, CLONES_OFF
    env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE")}
    name = master + "-voice"
    try:
        with _ADOPT:
            proof = app._dash_proof()
            if not proof:
                return None, "the dashboard cannot prove the press, so no voice clone is called"
            argv = [CCT, "calls", "adopt", "--of", master, "--dash-proof"]
            r = subprocess.run(argv, input=proof, capture_output=True, text=True, timeout=ADOPT_S, env=env, check=False)  # noqa: S603  argv vector, never a shell
        if r.returncode:
            lines = r.stderr.strip().splitlines()
            return None, lines[-1][:300] if lines else f"cct calls adopt exited {r.returncode}"
        r = app._cct(["calls", "tool", "--as", name, "check", "{}"], ADOPT_S)
        got = json.loads(r.stdout) if r.returncode == 0 else {}
    except (OSError, ValueError, subprocess.TimeoutExpired) as e:
        return None, f"the voice clone cannot be checked: {type(e).__name__}"
    if not isinstance(got, dict) or got.get("master") != master or not all(isinstance(got.get(k), str) and got[k] for k in ("id", "folder")) or not isinstance(got.get("fleet"), str):
        return None, str(got.get("error") if isinstance(got, dict) and got.get("error") else "the voice clone cannot be checked")[:300]
    return {"name": name, **{k: got[k] for k in ("master", "id", "fleet", "folder")}}, ""


def _marked(smoke, sim):
    """What every row of the call log says about a test call."""
    return {**({"smoke": True} if smoke else {}), **({"mode": simcall.MODE} if sim else {})}


def _smoke_ls(app, sim=False):
    """What `cct ls` runs in a test call: this computer's agents of the calls fleet and nobody else's, since the whole list names private agents.
    -> (the arguments, "", False) or ((), why not, whether that says nothing about the calls)."""
    if sim:  # who may be acted on is asked before each command; here only names are shown
        return simcall.ls(app._profile_value("CCT_HOST").strip() or socket.gethostname()), "", False
    fleet = app._profile_value("CCT_PLUGIN_CALLS_FLEET").strip()
    if not fleet:
        return (), "CCT_PLUGIN_CALLS_FLEET is not set", True
    try:
        r = app._cct(["calls", "tool", "fleet_counts", json.dumps({"fleet": fleet})], toolsock.RUN_S)  # it knows no private fleet
        got = json.loads(r.stdout) if r.returncode == 0 else {}
    except (OSError, ValueError, subprocess.TimeoutExpired):
        got = {}
    if "did_you_mean" in got:
        return (), "the fleet of CCT_PLUGIN_CALLS_FLEET has no agent, or it is private", True
    if not got.get("fleet"):
        return (), str(got.get("error") or "cct does not answer the fleet tools")[:300], False
    host = app._profile_value("CCT_HOST").strip() or socket.gethostname()
    return ("ls", "--plain", "--host", host, "--no-subfleets", "--fleet", fleet), "", False


_LOCK = threading.Lock()
_CUR = {"call": None, "last": None}  # last: the call that ended most recently, for the page that still asks about it


def _drop(call):
    with _LOCK:
        if _CUR["call"] is call:
            _CUR.update(call=None, last=call)


def _bind_addrs(A):
    """The only addresses the child's ICE sockets may use: loopback and this node's tailnet address, the dash's own two listeners."""
    ip = ((A.ts_self() or {}).get("ip4") or "").strip()
    return ["127.0.0.1"] + ([ip] if ip else [])


def _spawn(A, place=None):
    """The media child. `place`: (ssh host, socket there) of a session on another computer."""
    py = A._profile_value("CCT_PLUGIN_CALLS_PYTHON") or sys.executable
    argv = [py, "-I", HELPER, "--bind", ",".join(_bind_addrs(A)), "--sock", place[1] if place else HOST_SOCK, "--tools", toolsock.SOCK]
    if place:
        argv += ["--host", place[0]]
    return subprocess.Popen(  # noqa: S603  argv vector, never a shell
        argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, env=_child_env(), bufsize=1
    )


def _not_owner(app, h):
    """Why this peer may not touch a call (None = it may). The dash's guard runs first; it only LOGS a bad X-Cct-Peer by default, a call refuses it."""
    hdr = h.headers.get("X-Cct-Peer", "") if h is not None else ""
    if hdr and h.client_address[0] in app.LOOPBACK_ADDRS:  # the header is only meaningful from the local proxy
        return app.peer_header_verdict(hdr, app.own_addrs())[0] or None
    return None


def _owner_only(fn):
    def route(app, h, *body):
        why = _not_owner(app, h)
        return (403, {"ok": False, "error": f"calls are for the owner only ({why})"}) if why else fn(app, h, *body)

    return route


def _tell_still_on():
    """One Inbox note: the page that made the call may be gone, and the app may still listen. Fixed text; a note that fails never fails the hang-up."""
    try:
        root = os.path.dirname(os.path.dirname(os.path.dirname(HELPER)))
        if root not in sys.path:
            sys.path.insert(0, root)
        from cct import items
        from cct.config import Config
        from cct.resolve import World
        cfg = Config.from_env(dict(os.environ))
        text = "A voice call ended, but the Claude app's own call may still be on: it could not be ended. Look at the app on the call computer and end the call there by hand."
        items.post(cfg, World(cfg), "fyi", text, sender="cct calls", high=True, clip=True)
    except Exception as e:  # noqa: BLE001 -- the call is over either way, and its log row has the reason
        print(f"cct calls: no Inbox note that the app's call may still be on: {type(e).__name__}", file=sys.stderr)


def _off():
    """Whether the kill switch is on."""
    return os.path.lexists(toolsock.OFF) or oldhost.held()


OFF_WHY = "calls are switched off (cct calls on)"


def _into_off():
    """The kill switch for a call into another computer, where no audio service of ours looks at it: unreadable means off."""
    if into.there(toolsock.OFF) or not os.path.isdir(os.path.dirname(toolsock.OFF)):
        return True
    return into.there(oldhost.HELD) and (oldhost.held() or not os.path.lexists(oldhost.HELD))


def current():
    with _LOCK:
        return _CUR["call"]


def _profile():
    return os.environ.get("CCT_PROFILE") or os.path.expanduser("~/.cct/config")


# why a call into a session did not start or ended, as one of the page's fixed words: the first mark found in the reason
_CASES = (
    ("down", (into.AWAY, into.SILENT)),
    ("lost", (into.LOST,)),
    ("off", ("switched off",)),
    ("busy", ("another call is on", "a call is already up")),
    ("open", ("the last call may still be on",)),
    ("desk", ("somebody is using",)),
    ("locked", ("is locked",)),
    ("session", ("another session",)),
    ("notready", ("the Claude app is", "the Claude app was", "sound devices")),
    ("button", ("press helper", "was not pressed")),
)


def _case(why):
    return next((word for word, marks in _CASES if any(m in why for m in marks)), "failed")


def _sessions(app):
    """What the state tells of the sessions on other computers: their names, never where they are."""
    try:
        names = [n for n in into.listed(_profile()) if n != app.CALL_AGENT]  # the call agent keeps its own button
    except ValueError:
        return {"into_bad": True}
    return {"into": names} if names else {}


def clips(_app, _h):
    """The page's spoken texts, all of them, by their fixed names: the request names nothing."""
    out = {}
    for name in CLIPS:
        with contextlib.suppress(OSError), open(os.path.join(os.path.dirname(HELPER), "clips", name + ".mp3"), "rb") as f:
            out[name] = "data:audio/mpeg;base64," + base64.b64encode(f.read()).decode()
    return 200, {"ok": True, "clips": out}


def state(app, _h):
    c = current()
    return 200, {**_sessions(app), "enabled": True, "active": c is not None, "call_id": c.id if c else None, "age_s": round(time.monotonic() - c.t0, 1) if c else None,
                 "outside": c is None and os.path.exists(HOST_LIVE),  # outside: something that is not this dash holds the call audio
                 "off": _off()}  # the kill switch: the page's Call button says that calls are off


def offer(app, h, body):
    if app.local_check_mode() != "enforce":  # another local user (the call host's, a cell's) must never get a microphone into the app
        return 503, {"ok": False, "error": "calls need CCT_DASH_LOCAL_CHECK=enforce (it is " + app.local_check_mode() + ")"}
    if not app.peeruid.available():  # "enforce" checks nothing where the kernel cannot be asked who owns a socket (macOS, BSD)
        return 503, {"ok": False, "error": "calls need /proc/net/tcp: this machine cannot tell its local users apart"}
    bad = _offer_problem(body)
    if bad:
        return 400, {"ok": False, "error": bad}
    smoke, sim = "smoke" in body, "mode" in body
    if sim and not (smoke and body["mode"] == simcall.MODE):  # only a test call has a mode, and there is one
        return 400, {"ok": False, "error": "unknown mode"}
    if smoke and "target" in body:
        return 400, {"ok": False, "error": "a test call calls nobody: no target"}
    target = body.get("target")  # whom the page's button calls: no fallback
    named = isinstance(target, str) and _TARGET_RE.fullmatch(target)  # it goes onto a command line
    if not smoke and target != app.CALL_AGENT and not named:
        return 400, {"ok": False, "error": "this page is out of date: reload it"}
    if "rejoin" in body:  # before the 409 below: the call that is up is the one it means
        return _rejoin(app, h, body, smoke)
    if current() is not None:  # before the adopt: a refused press registers nothing
        return 409, {"ok": False, "error": "a call is already up (hang it up first)"}
    clone, setup, place = None, "", None  # before the call: its fleet tools speak as that identity
    if smoke:
        pass  # no agent: nothing is registered
    elif target == app.CALL_AGENT:
        setup = _adopt(app, h)
    else:
        try:
            place = into.listed(_profile()).get(target)
        except ValueError as e:
            return 503, {"ok": False, "error": str(e)}
    if place:
        why = "" if app.browser_like(h.headers) else "only the dashboard's own page may call a session"
        if why or _into_off():
            log_call(ev="refused", peer=_peer(h), target=target, why=why or OFF_WHY)
            return (403 if why else 503), {"ok": False, "error": why or OFF_WHY, **({} if why else {"case": "off"})}
    elif not smoke and target != app.CALL_AGENT:
        clone, why = _clone_of(app, h, target)
        if not clone:
            log_call(ev="refused", peer=_peer(h), why=why)  # no name: it may be of a private fleet, whose purge does not clean this log
            return 403, {"ok": False, "error": why}
    with _LOCK:  # one call at a time: the slot is taken BEFORE the child starts, so two offers cannot both get through
        if _CUR["call"] is not None:
            return 409, {"ok": False, "error": "a call is already up (hang it up first)"}
        why = smoketicket.take(body["smoke"]) if smoke else ""
        if why:
            log_call(ev="refused", peer=_peer(h), why="test call: " + why, **_marked(smoke, sim))
            return 403, {"ok": False, "error": why}
        try:
            proc = _spawn(app, place)
        except OSError as e:
            return 503, {"ok": False, "error": f"cannot start the call helper: {e.strerror or e}"}
        call = Call(os.urandom(8).hex(), proc, LEASE_S, smoke, sim)
        if clone:
            call.clone, call.history = clone, _clone_history(clone)
        if place:
            call.into = target
        _CUR["call"] = call
    if not place:
        call.listen(app.voiceclient)
    call.start()
    if smoke and not call.stt:  # before the offer reaches the helper: nothing in the app was pressed
        call.hangup("no transcript")
        why = call.voice_error or "no transcript: the dash has no speech service"
        log_call(ev="refused", id=call.id, peer=_peer(h), why=why, **call.mark())
        return 503, {"ok": False, "error": why, "not_run": True}
    if smoke:
        call.smoke_ls, why, not_run = _smoke_ls(app, sim)
        if why:
            call.hangup("no fleet tools")
            log_call(ev="refused", id=call.id, peer=_peer(h), why=why, **call.mark())
            return 503, {"ok": False, "error": why, **({"not_run": True} if not_run else {})}
    res = call.answer({"type": body["type"], "sdp": body["sdp"]})
    if res.get("ok") is not True or res.get("type") != "answer" or not isinstance(res.get("sdp"), str):
        call.hangup("no answer")
        why = str(res.get("error") or "the call helper refused the offer")[:300]
        left = call.app_error().get("app_error", "") if place else ""
        if left and left not in why:
            why += "; " + left
        log_call(ev="refused", id=call.id, peer=_peer(h), why=why, **call.mark())
        return 503, {"ok": False, "error": why, **({"case": _case(why), **({"maybe": True} if left else {})} if place else {})}
    if (clone or smoke or place) and res.get("app") != "pressed":  # by hand the app stays in an old chat: a clone or a test never goes there
        why = "the app's call button was not pressed there" if place else f"{'test' if smoke else 'clone'} calls need the press helper"
        call.hangup(why)
        end = call.told() if place else {}  # the far service's last word
        log_call(ev="refused", id=call.id, peer=_peer(h), target=target, why=call.why or "no press", **call.mark(), **end)
        if place:
            end.update(case=_case(f"{end.get('held', '')} {end.get('app_error', '')} {why}"), **({"maybe": True} if "app_error" in end else {}))
        return 503, {"ok": False, "error": why, **end}
    call.up = True
    if place:
        call.peer, call.rejoin = _peer(h), os.urandom(16).hex()
    more = {k: res[k] for k in ("app", "app_error", "limit_s") if k in res}
    if smoke:
        call.t_up = time.monotonic()
        call.listening = True  # its lines go to call.words, never to a chat
        more.update(limit_s=SMOKE_S, **call.mark(), **call.open_tools(app))
    elif place:  # the session has tools and a transcript of its own: ours stay out of it
        more = {"target": target, **more}
    else:
        call.history.add(call.id, ev="start")  # before the tools open: the header stands above the call's lines
        call.listening = True
        more = {"target": target, **more, **call.open_tools(app)}
    if call.voice_error:
        more["voice_error"] = call.voice_error
    if setup:
        more["tools_error"] = "; ".join(x for x in (more.get("tools_error"), setup) if x)
    log_call(ev="start", id=call.id, peer=_peer(h), **more)
    call.ping()  # the page has no call_id to ping with until this answer
    back = {"rejoin": call.rejoin, "n": call.n} if place else {}  # the key is in this answer only: not in the state, the log or a ping
    return 200, {"ok": True, "call_id": call.id, "type": "answer", "sdp": res["sdp"], "lease_s": call.lease_s, **more, **back}


def _rejoin(app, h, body, smoke):
    """A page whose connection was lost takes its call up again: the same call, a new connection. Nothing here opens a leg or presses a button.
    Only the device that started it, with the key of the last answer."""
    target = body.get("target")
    try:
        far = not smoke and target in into.listed(_profile())
    except ValueError as e:
        return 503, {"ok": False, "error": str(e)}
    if not far:
        return 400, {"ok": False, "error": "only a call into a session can be taken up again"}
    why = "" if app.browser_like(h.headers) else "only the dashboard's own page may call a session"
    if why or _into_off():
        log_call(ev="refused", peer=_peer(h), target=target, why=why or OFF_WHY)
        return (403 if why else 503), {"ok": False, "error": why or OFF_WHY}
    c, key = current(), body.get("rejoin")
    wrong = 409, {"ok": False, "error": "this call cannot be taken up again"}
    mine = c and c.into == target and body.get("call_id") == c.id and _peer(h) == c.peer and isinstance(key, str) and key.isascii()
    if not (mine and any(k and hmac.compare_digest(key, k) for k in (c.rejoin, c.before))) or c.held or c.ended.is_set() or not c.rejoining.acquire(blocking=False):
        return wrong
    try:
        if time.monotonic() - c.rejoined < REJOIN_GAP_S:
            return wrong
        c.rejoined = time.monotonic()
        res = c.reoffer(body)
        if c.ended.is_set() or c.held:  # a hang-up that came meanwhile wins
            return wrong
        if res.get("ok") is not True or not isinstance(res.get("sdp"), str):
            why = str(res.get("error") or "the call helper refused the offer")[:300]
            log_call(ev="refused", id=c.id, peer=_peer(h), why=why)
            return 503, {"ok": False, "error": why}
        c.n, c.before, c.rejoin = res["n"], key, os.urandom(16).hex()  # the answer may get lost: the key the page holds stays good
        c.ping()
        log_call(ev="rejoin", id=c.id, n=c.n, peer=_peer(h))
        return 200, {"ok": True, "call_id": c.id, "type": "answer", "sdp": res["sdp"], "lease_s": c.lease_s, "target": target, "rejoin": c.rejoin, "n": c.n}
    finally:
        c.rejoining.release()


def _peer(h):
    """The device that asked, for the call log."""
    return h.headers.get("X-Cct-Peer") or h.client_address[0]


def _mine(body, need_id=False):
    """The live call this request names (call_id must match when given; `need_id` = it must be given), else None."""
    c = current()
    cid = body.get("call_id") if isinstance(body, dict) else None
    if c is None or (cid is None and need_id) or (cid is not None and not (isinstance(cid, str) and _ID_RE.fullmatch(cid) and cid == c.id)):
        return None
    return c


def _ended(body):
    """What the page is told of the call it names, when that was the one that ended last."""
    old = _CUR["last"]
    if not (old and isinstance(body, dict) and body.get("call_id") == old.id):
        return {}
    ended = {"ended": old.why, **old.app_error()}
    if old.into:
        case = _case(old.why)
        ended.update(case="ended" if case == "failed" and old.up else case, **({"maybe": True} if "app_error" in ended else {}))  # it was up: it did start
    return ended


def ping(_app, _h, body):
    c = _mine(body, need_id=True)  # else any open page would keep a call alive whose own tab is gone
    if c is None:
        return 404, {"ok": False, "error": "no such call", **_ended(body)}
    if c.into and body.get("n", 1) != c.n:  # an older connection neither keeps the call alive nor goes on
        return 409, {"ok": False, "error": "moved to another connection", "moved": True}
    c.before = ""  # the page has the new key
    c.ping()
    return 200, {"ok": True, **c.said(), **({"held": c.held} if c.held else c.tools_error())}


def hangup(_app, _h, body):
    c = _mine(body)
    was = bool(c and c.hangup(None if c.held else "hung up"))
    old = _CUR["last"]
    late = {} if was or not (old and old.into) else _ended(body)  # ended here already: the page has not pinged since
    return 200, {"ok": True, "was_active": was, **(c.told() if was else late)}


def ask_on(app, h, _body):
    """The human's "turn on": remove the file of the kill switch."""
    if app.local_check_mode() != "enforce":
        return 503, {"ok": False, "error": "calls need CCT_DASH_LOCAL_CHECK=enforce (it is " + app.local_check_mode() + ")"}
    if not app.browser_like(h.headers):
        return 403, {"ok": False, "error": "only the dashboard's own page turns calls on"}
    if not log_call(ev="on", peer=_peer(h)):  # no record, no change
        return 503, {"ok": False, "error": "cannot write the call log"}
    try:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(toolsock.OFF)
    except OSError as e:
        return 503, {"ok": False, "error": f"cannot remove {toolsock.OFF}: {e.strerror}"}
    if oldhost.held():
        return 503, {"ok": False, "error": "one step is left, as root on the call computer: " + oldhost.RELEASE}
    return 200, {"ok": True}


def tool_lines(_app, _h, body):
    """The tool lines of the call the page names: the live one, or the one that ended last (until the next ends)."""
    cid = body.get("call_id") if isinstance(body, dict) else None
    after = body.get("after", 0) if isinstance(body, dict) else 0
    if not (isinstance(cid, str) and _ID_RE.fullmatch(cid)) or type(after) is not int:
        return 400, {"ok": False, "error": 'send {"call_id": "...", "after": 0}'}
    call = next((c for c in (_CUR["call"], _CUR["last"]) if c and c.id == cid), None)
    if call is None:
        return 404, {"ok": False, "error": "no such call"}
    lines, upto = call.feed.since(after)
    return 200, {"ok": True, "lines": lines, "next": upto}


# ======================= the child (python -I dash.py --bind ...) =======================
RATE = 48000
FRAME = 960  # 20 ms of mono audio
FRAME_BYTES = FRAME * 2  # s16
_CAND = re.compile(r"^a=candidate:\S+ \d+ \S+ \d+ (\S+) \d+ typ (\S+)", re.M)
BEAT_S = 5.0  # with no sound from the caller this long, send the audio service a little silence: it drops a client that sends nothing


_OUT = threading.Lock()  # the loop and the ears' thread both write


def reply(obj):
    with _OUT:
        sys.stdout.write(json.dumps(obj) + "\n")
        sys.stdout.flush()


def _tailnet_or_loopback(addr):
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:  # a host name, `abc.local` (mDNS) included
        return False
    return any(ip in net for net in _NETS)


def _checked(url):
    """(the url with its address as a number, None), or ("", why a call's sound may not go there). It goes as plain HTTP, so only to this computer or the
    tailnet: a host name counts when every address it stands for does. The whole call uses the number: a name could stand for another address later."""
    try:
        at = urllib.parse.urlsplit(url)
        port = at.port or 80
        found = [str(a[4][0]).split("%")[0] for a in socket.getaddrinfo(at.hostname, None, type=socket.SOCK_STREAM)] if at.hostname else []
    except (OSError, ValueError):
        found = []
    if not found:
        return "", "has an address that cannot be resolved"
    if not all(map(_tailnet_or_loopback, found)):
        return "", "is not on this computer or the tailnet"
    host = f"[{found[0]}]" if ":" in found[0] else found[0]
    return f"http://{host}:{port}{at.path}", None


def clean_offer(sdp):
    """The offer with every ICE candidate line dropped unless its address is loopback or a tailnet address. aioice sends connectivity checks to every
    remote candidate it is given (so an offer could aim our UDP at any host) and opens an mDNS socket on all interfaces to resolve a `.local` one.
    The call still connects: the browser checks our host candidate, and our side learns its address from that check (peer-reflexive)."""
    keep = []
    for ln in sdp.splitlines(keepends=True):
        parts = ln.split()
        if ln.startswith("a=candidate:") and not (len(parts) > 4 and _tailnet_or_loopback(parts[4])):
            continue
        keep.append(ln)
    return "".join(keep)


def candidate_problem(sdp, allowed):
    """Why this answer may not go out (None = fine): every ICE candidate is a host candidate on an allowed address."""
    for ip, kind in _CAND.findall(sdp):
        if kind != "host" or ip not in allowed:
            return f"ICE candidate {ip} ({kind}) is outside the dash's own listeners"
    return None


class Link:
    """The connection to the audio service (the protocol is in etc/calls/cct-call-host)."""

    def __init__(self, done):
        self.done, self.frames, self.info = done, collections.deque(maxlen=10), {}  # at most 200 ms waits; then the oldest goes
        self.more, self.known = asyncio.Event(), asyncio.Event()
        self.writer, self.tasks, self.sent = None, [], 0.0
        self.ears = None  # ears.Ears, when the dash wants the call's words
        self.far = False  # the service is on another computer

    async def open(self, path, leg=None):
        """Take the call, over `leg` when the app is on another computer. -> why not, or None; then `info` says what became of the app's start button."""
        self.far = leg is not None
        try:
            reader, self.writer = await (leg.open() if leg else asyncio.open_unix_connection(path))
        except into.DownError as e:
            return str(e)
        except OSError as e:
            return f"the call audio service does not answer ({e.strerror}): is cct-call-host installed and running on the call computer?"
        self.tasks = [asyncio.ensure_future(self._read(reader)), asyncio.ensure_future(self._beat())]
        await self.known.wait()
        why = self.info.get("held") or self.info.get("end")
        return f"{why}; {into.MAYBE}" if why == into.LOST else why

    async def _read(self, reader):
        try:
            while True:
                kind, size = struct.unpack(">cH", await reader.readexactly(3))
                data = await reader.readexactly(size)
                if kind == b"A":
                    self.frames.append(data)
                    self.more.set()
                    if self.ears:
                        self.ears.hear("said", data)
                else:
                    word = json.loads(data)
                    self.info.update(word)
                    self.known.set()
                    if "held" in word:  # the app may show another chat: nothing more goes to the caller or to the transcript
                        self.ears = None
                        self.frames.clear()
                        reply(word)
                        self.more.set()
                        self.done.set()
        except (asyncio.IncompleteReadError, OSError):
            if self.far and "end" not in self.info:  # what happens there now, nobody here knows
                self.info.update(end=into.LOST, app_error=into.MAYBE)
            self.info.setdefault("end", "the call audio service stopped")
        for ev in (self.known, self.more, self.done):
            ev.set()

    async def _beat(self):
        while True:
            await asyncio.sleep(BEAT_S)
            if time.monotonic() - self.sent >= BEAT_S:
                self.send(bytes(FRAME_BYTES))

    def send(self, data):
        """The caller's sound. A service that does not take it loses it: late sound is worse than none."""
        if self.writer and self.writer.transport.get_write_buffer_size() < 10 * FRAME_BYTES:
            self.writer.write(data)
            self.sent = time.monotonic()

    async def frame(self):
        """The next 20 ms from the app, or None when there will be no more."""
        while not self.frames:
            if "end" in self.info or "held" in self.info:
                return None
            self.more.clear()
            await self.more.wait()
        return self.frames.popleft()

    async def close(self):
        """Hang up and wait for the service's last word -> {"end": why, "app_error"?: ...}, or None when there was no call."""
        if not self.tasks:
            return None
        reading, beat = self.tasks
        beat.cancel()
        with contextlib.suppress(OSError):
            self.writer.write_eof()
        await asyncio.wait([reading], timeout=END_S)
        if self.far and "end" not in self.info:
            self.info["app_error"] = into.MAYBE
        reading.cancel()
        self.writer.close()
        return {"end": self.info.get("end", "the call audio service did not answer the hang-up"), **{k: v for k, v in self.info.items() if k == "app_error"}}


def make_capture(lib, link):
    """The outgoing audio track: 20 ms frames from the audio service, which delivers in real time."""
    av, track_base, stream_error = lib["av"], lib["MediaStreamTrack"], lib["MediaStreamError"]

    class Capture(track_base):
        kind = "audio"

        def __init__(self):
            super().__init__()
            self.pts = 0

        async def recv(self):
            data = await link.frame()
            if data is None:
                self.stop()
                raise stream_error
            frame = av.AudioFrame(format="s16", layout="mono", samples=FRAME)
            frame.planes[0].update(data)
            frame.sample_rate = RATE
            frame.pts = self.pts
            frame.time_base = Fraction(1, RATE)
            self.pts += FRAME
            return frame

    return Capture()


async def play(lib, track, link, done):
    """The caller's audio: decoded frames resampled to 48 kHz mono s16, to the audio service. The end of the track hangs the call up."""
    resampler = lib["av"].AudioResampler(format="s16", layout="mono", rate=RATE)
    await link.known.wait()  # the audio service has the call: nothing said before that is worth keeping
    try:
        while True:
            frame = await track.recv()
            for part in resampler.resample(frame):
                data = bytes(part.planes[0])[: part.samples * 2]
                link.send(data)
                if link.ears:
                    link.ears.hear("heard", data)
    except (lib["MediaStreamError"], OSError, ValueError):
        done.set()


def load():
    """The aiortc pieces, or an error text naming the fix."""
    try:
        import aioice.ice as ice
        import av
        import aiortc
        from aiortc.mediastreams import MediaStreamError
    except ImportError as e:
        return None, f"aiortc is not installed for this python ({e.name}): pip install aiortc into the venv named by CCT_PLUGIN_CALLS_PYTHON"
    lib = {k: getattr(aiortc, k) for k in ("RTCPeerConnection", "RTCSessionDescription", "RTCConfiguration", "MediaStreamTrack")}
    lib.update(av=av, ice=ice, MediaStreamError=MediaStreamError)
    return lib, None


def _offer_line(line):
    """The offer of a whole line of the known shape (a connection taken up again), else None."""
    if not line.endswith("\n"):
        return None
    try:
        got = json.loads(line)
    except ValueError:
        return None
    if isinstance(got, dict) and got.get("op") == "offer" and got.get("type") == "offer" and isinstance(got.get("sdp"), str) and type(got.get("n")) is int:
        return got
    return None


def watch_stdin(loop, done, offers=None):
    """EOF on stdin (the dash hung up) ends the call. With `offers` (a call into a session) a line that is an offer goes there instead; anything else still ends
    it. A daemon thread, not the loop's executor: asyncio.run would wait for that one to finish."""

    def wait():
        with contextlib.suppress(RuntimeError):  # the loop is already closed
            while True:
                line = sys.stdin.readline()
                offer = _offer_line(line) if offers is not None else None
                if offer is None:
                    break
                loop.call_soon_threadsafe(offers.put_nowait, offer)
            loop.call_soon_threadsafe(done.set)

    threading.Thread(target=wait, daemon=True).start()


class Peer:
    """The connection to the page. A call into a session outlives it: a new offer takes its place, and only the loss of all of them for LOSS_S ends the call."""

    def __init__(self, lib, allowed, link, done, far):
        self.lib, self.allowed, self.link, self.done, self.far = lib, allowed, link, done, far
        self.pc, self.tasks, self.lost, self.waits = None, [], None, []

    async def answer(self, offer):
        """-> (the answer's sdp, None) or (None, why not). The old connection is gone, and its sound with it, before the new one exists."""
        await self.drop()
        pc = self.pc = self.lib["RTCPeerConnection"](self.lib["RTCConfiguration"](iceServers=[]))  # no STUN/TURN: aiortc's default would ask a public STUN server
        over = asyncio.Event() if self.far else self.done  # a call here ends with the caller's track

        @pc.on("connectionstatechange")
        async def _state():
            if pc is self.pc:
                self.changed(pc.connectionState)

        @pc.on("track")
        def _track(track):
            if track.kind == "audio" and pc is self.pc and not self.tasks:
                self.tasks.append(asyncio.ensure_future(play(self.lib, track, self.link, over)))

        await pc.setRemoteDescription(self.lib["RTCSessionDescription"](sdp=clean_offer(offer["sdp"]), type="offer"))
        if [t.kind for t in pc.getTransceivers()] != ["audio"] or pc.sctp:  # what the library itself understood, whatever our own line count said
            return None, "the offer holds more than one audio stream"
        pc.addTrack(make_capture(self.lib, self.link))
        await pc.setLocalDescription(await pc.createAnswer())
        sdp = pc.localDescription.sdp
        bad = candidate_problem(sdp, self.allowed)
        return (None, bad) if bad else (sdp, None)

    def changed(self, state):
        if state == "connected" and self.lost:
            self.lost.cancel()
            self.lost = None
        elif state in ("failed", "closed"):
            if self.far:
                self.lose()
            else:
                self.done.set()

    def lose(self):
        """From the loss on, not from the last try."""
        self.lost = self.lost or asyncio.get_running_loop().call_later(LOSS_S, self.done.set)

    async def again(self, offer):
        """A page takes the call up: the answer goes to the dash. A bad offer ends this connection, never the call."""
        self.lose()
        try:
            sdp, why = await self.answer(offer)
        except Exception as e:  # as in run()
            sdp, why = None, f"{type(e).__name__}: {e}"[:300]
        if why:
            await self.drop()
            return reply({"ok": False, "error": why, "n": offer["n"]})
        reply({"ok": True, "type": "answer", "sdp": sdp, "n": offer["n"]})
        self.waits.append(asyncio.get_running_loop().call_later(CONNECT_S, self.give_up, self.pc))

    def give_up(self, pc):
        if pc is self.pc and pc.connectionState != "connected":
            self.waits.append(asyncio.ensure_future(self.drop()))

    async def drop(self):
        """Close the connection: its play task is over first, and the app's sound that waited is thrown away."""
        pc, self.pc = self.pc, None
        for t in self.tasks:
            t.cancel()
        for t in self.tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):  # one that died of anything must not stop what follows: the call's end
                await t
        self.tasks = []
        if pc:
            await pc.close()
        self.link.frames.clear()

    async def close(self):
        for w in [*self.waits, *([self.lost] if self.lost else [])]:
            w.cancel()
        await self.drop()


async def run(args, offer):
    lib, why = load()
    if why:
        return reply({"ok": False, "error": why}) or 3
    allowed = [a for a in args.bind.split(",") if a]
    lib["ice"].get_host_addresses = lambda *_a, **_k: list(allowed)  # aioice binds one socket per address this returns, nothing else
    done = asyncio.Event()
    link = Link(done)
    leg = into.Leg(args.host, args.sock) if args.host else None
    if offer.get("ears"):
        link.ears = ears.Ears(reply)
    peer = Peer(lib, allowed, link, done, bool(leg))
    tasks = []

    try:
        sdp, bad = await peer.answer(offer)
        if bad:
            return reply({"ok": False, "error": bad}) or 4
        bad = await link.open(args.sock, leg)  # last: from here on the app is in a call
        if bad:
            return reply({"ok": False, "error": bad}) or 4
        reply({"ok": True, "type": "answer", "sdp": sdp, **link.info})
        offers = asyncio.Queue() if leg else None
        watch_stdin(asyncio.get_running_loop(), done, offers)
        if link.ears:
            tasks.append(asyncio.ensure_future(_idle(link.ears)))
        if offers:
            tasks.append(asyncio.ensure_future(_again(peer, offers)))
        await done.wait()
        return 0
    except Exception as e:  # a malformed offer (aiortc also raises AssertionError, KeyError, its own types), a closed connection
        return reply({"ok": False, "error": f"{type(e).__name__}: {e}"[:300]}) or 5
    finally:
        for t in tasks:
            t.cancel()
        with contextlib.suppress(Exception):  # whatever it does, the app's call is ended below
            await peer.close()
        with contextlib.suppress(OSError):
            toolsock.remove_dead(args.tools)  # before the audio is free for a next call. A dash that hung up has removed it itself
        last = await link.close()
        if leg:
            leg.close()
        if last:
            reply(last)


async def _again(peer, offers):
    while True:
        await peer.again(await offers.get())


async def _idle(both):
    while True:
        await asyncio.sleep(ears.IDLE_S / 2)
        both.idle()


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--bind", required=True, help="comma list of the addresses ICE may use")
    ap.add_argument("--sock", required=True, help="the audio service's socket")
    ap.add_argument("--host", help="the ssh host --sock is on; default: this computer")
    ap.add_argument("--tools", required=True, help="the dash's tool socket")
    args = ap.parse_args(argv)
    try:
        offer = json.loads(sys.stdin.readline() or "null")
    except ValueError:
        offer = None
    if not (isinstance(offer, dict) and offer.get("op") == "offer" and isinstance(offer.get("sdp"), str)):
        reply({"ok": False, "error": "expected one offer line on stdin"})
        return 2
    return asyncio.run(run(args, offer))

GET_ROUTES = {"/api/calls/state": _owner_only(state), "/api/calls/clips": _owner_only(clips)}
POST_ROUTES = {path: _owner_only(fn) for path, fn in (("/api/calls/offer", offer), ("/api/calls/ping", ping), ("/api/calls/hangup", hangup), ("/api/calls/on", ask_on), ("/api/calls/feed", tool_lines))}
get_routes = GET_ROUTES  # the plugin loader's names
post_routes = POST_ROUTES

if __name__ == "__main__":
    sys.exit(main())
