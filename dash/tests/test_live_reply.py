#!/usr/bin/env python3
"""The reply AS IT IS GENERATED on /agent/<name> (flag CCT_DASH_LIVE_REPLY, default ON since 12-09; =0 turns it off): /api/chat/live streams the in-progress assistant block from the pane over SSE, only while a spinner is on the screen;
changed frames only; `idle` ~5 s after the turn ends; heartbeat; capped at 3 remote streams; a gone client ends it; 404 flag off / unknown; the page opens it only for a working agent and keeps its 1 s poll. Fake clock + fake pane."""
from _page import page_source
import _bootstrap  # isolate the host profile/DB before importing the app
import os, sys, json, threading, http.server, urllib.request, urllib.error
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app
import tempfile
PRIV = os.path.join(tempfile.mkdtemp(), "private-fleets.json")   # the private-fleet mirror of THIS test: never the real ~/.cct file
os.environ["CCT_DASH_PRIVATE"] = PRIV
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:96} -> {got!r}"[:240] + ("" if ok else f"   expected {want!r}"))
SCREEN = lambda reply, spin=True: ("● earlier answer\n\n● Checking the tests now.\n" + reply + ("\n\n✻ Unraveling… (12s · ↓ 1.2k tokens)\n" if spin else "\n") + "╭──────────╮\n│ ❯        │\n╰──────────╯\n  ⏵⏵ bypass permissions on\n")
v = app.live_reply_extract(SCREEN("  line one\n  line two"), "claude", "agent-x")
check("extract: working, spinner row, only the block in progress (from the last ●), no box/footer/prompt/earlier answer", (v["working"], v["spinner"].startswith("✻ Unraveling"), v["reply"]), (True, True, "Checking the tests now.\nline one\nline two"))
v2 = app.live_reply_extract(SCREEN("  done", spin=False), "claude")
check("extract: no spinner = not working", (v2["working"], v2["spinner"]), (False, None))
big = app.live_reply_extract(SCREEN("\n".join(f"  row {i}" for i in range(300))), "claude")
check("extract: capped to 80 lines and 8000 chars, newest kept", (len(big["reply"].splitlines()) <= 80, len(big["reply"]) <= 8000, "row 299" in big["reply"]), (True, True, True))
# prose only (claude, codex): tool rows never stream, a failing filter gives nothing (never the raw rows), another engine keeps the raw block
TOOL = "\u25cf Bash(cat notes)\n  \u23bf  SECRET\n\n\u273b Unraveling\u2026 (1s)\n"
check("extract: a tool block is no reply for claude, an unknown name and no name", [app.live_reply_extract(TOOL, e)["reply"] for e in ("claude", "claude-next", "")], ["", "", ""])
check("extract: says it is prose for claude/codex, not for another engine, whose raw block is as before", (app.live_reply_extract(TOOL, "claude")["prose"], app.live_reply_extract(TOOL, "gemini")["prose"], "SECRET" in app.live_reply_extract(TOOL, "gemini")["reply"]), (True, False, True))
_po = app.prose.prose_of
def broken(*a): raise ValueError("x")
app.prose.prose_of = broken
check("extract: a failing filter gives an empty reply, not the raw rows", app.live_reply_extract(SCREEN("  SECRET"), "claude")["reply"], "")
app.prose.prose_of = _po
check("extract: a spinner frame left far above in the history is not a running turn", app.live_reply_extract("\u273b Unraveling\u2026 (1s)\n" + "  x\n" * 60, "claude")["working"], False)
# the driver, fake clock
T = {"t": 1000.0}; frames = []; seq = []
def smp():
    return seq.pop(0) if seq else SCREEN("  final", spin=False)
def sleep(d): T["t"] += d
now = lambda: T["t"]
write = lambda b: frames.append(b.decode())
seq[:] = [SCREEN("  a"), SCREEN("  a"), SCREEN("  a b"), SCREEN("  a b c")]
why = app.live_reply_events("x", write, now=now, sleep=sleep, source=("local", "claude", smp, 0.6))
live = [f for f in frames if f.startswith("event: live")]
check("only CHANGED frames are sent (a, a b, a b c, then the finished text; the repeated sample is skipped), then `idle` after the turn ends", (len(live), frames[-1].startswith("event: idle"), why), (4, True, "idle"))
def decode(fr):   # what the page holds after each frame: the first frame is whole, the next ones carry the appended suffix + the total length
    txt, out = None, []
    for f in fr:
        d = json.loads(f.split("data: ", 1)[1])
        txt = d["reply"] if "reply" in d else (txt or "") + d["a"]
        if "a" in d: assert len(txt) == d["n"], (txt, d)
        out.append(txt)
    return out
held = decode(live)
check("the frames carry the growing reply (the page rebuilds it), the last one the finished text", ["a b c" in held[-2], "a b c" in held[0], "final" in held[-1]], [True, False, True])
check("after the first frame only the APPENDED text travels (delta frames: no whole reply again)", ["reply" in json.loads(f.split("data: ", 1)[1]) for f in live], [True, False, False, True])   # (the finished text is not an extension of the last partial block: the whole text, once)
idle_at = T["t"] - 1000
check("idle comes ~5 s after the spinner went (not at once, not a minute later)", 5 <= idle_at - 4 * 0.6 <= 8, True)
T["t"] = 0.0; frames.clear(); seq[:] = [SCREEN("  a")] * 100
app.live_reply_events("x", write, now=now, sleep=sleep, source=("remote", "claude", smp, 2.0), max_s=40)
check("heartbeat comments keep a quiet stream alive; max_s ends it with idle", (any(f.startswith(": hb") for f in frames), frames[-1].startswith("event: idle")), (True, True))
T["t"] = 0.0; frames.clear(); seq[:] = [SCREEN("  ok \U0001F600"), SCREEN("  ok \U0001F600 more")]
app.live_reply_events("x", write, now=now, sleep=sleep, source=("local", "claude", smp, 0.6))
d2 = [json.loads(f.split("data: ", 1)[1]) for f in frames if f.startswith("event: live")][1]
check("an emoji: the total is counted in UTF-16 units, as the page counts", (d2["n"], d2["prose"]), (len("Checking the tests now.\nok \U0001F600 more") + 1, True))
T["t"] = 0.0; frames.clear()
def boom(b): raise BrokenPipeError()
seq[:] = [SCREEN("  a")] * 5
try:
    app.live_reply_events("x", boom, now=now, sleep=sleep, source=("local", "claude", smp, 0.6)); raised = False
except BrokenPipeError:
    raised = True
check("a gone client ends it (the write error reaches the handler)", raised)
check("an unknown agent: nothing to stream", app.live_reply_events("nope-zz", write, now=now, sleep=sleep, source=None) if False else app.live_reply_source("nope-zz"), None)
# over HTTP
ROWS = {"loc": {"name": "loc", "state": "live", "engine": "claude"}, "h:rem": {"name": "h:rem", "state": "live", "engine": "claude", "remote": True}, "h:sleepy": {"name": "h:sleepy", "state": "dormant", "remote": True}}
app.known_rows = lambda: ROWS; app.tmux_sessions = lambda: {"loc": {}}
app._capture = lambda name, ansi=False, back=0: SCREEN("  hi", spin=False)
class P: returncode = 0; stdout = SCREEN("  remote hi", spin=False); stderr = ""
ASKED = []
app._cct = lambda args, timeout: ASKED.append(args) or P()
app.LIVE_REPLY_IDLE_S = 0.2; app.LIVE_REPLY_LOCAL_S = 0.05; app.LIVE_REPLY_REMOTE_S = 0.05
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
B = f"http://127.0.0.1:{srv.server_address[1]}"
HDRS = {}
def get(path):
    try:
        r = urllib.request.urlopen(B + path, timeout=6); HDRS.update({k.lower(): v for k, v in r.headers.items()}); return r.status, r.headers.get("Content-Type"), r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, "", e.read().decode()
    except OSError as e:  # a stream that never ends (no idle) is a clean FAIL, not a crash
        return 0, "", f"timeout {e!r}"
os.environ["CCT_DASH_LIVE_REPLY"] = "0"
check("flag explicitly 0: 404, nothing streams", get("/api/chat/live?name=loc")[0], 404)
for v in ("off", "false", "No"):
    os.environ["CCT_DASH_LIVE_REPLY"] = v
    check(f"flag {v!r}: off too", app.live_reply_on(), False)
os.environ.pop("CCT_DASH_LIVE_REPLY", None)
check("flag UNSET = ON (default since 12-09)", (app.live_reply_on(), get("/api/chat/live?name=zzz")[0]), (True, 404))   # on: the stream answers, an unknown agent is a 404 for its own reason
os.environ["CCT_DASH_LIVE_REPLY"] = "1"
check("unknown agent and a dormant remote one: 404", (get("/api/chat/live?name=zzz")[0], get("/api/chat/live?name=h:sleepy")[0]), (404, 404))
c, ct, body = get("/api/chat/live?name=loc")
check("local agent: text/event-stream, a live frame, then idle (the turn is not running) and the stream ends", (c, ct, "event: live" in body, body.rstrip().endswith("data: {}")), (200, "text/event-stream", True, True))
c, ct, body = get("/api/chat/live?name=h:rem")
check("SSE headers pinned for the nginx proxy: X-Accel-Buffering no + Cache-Control no-cache", (HDRS.get("x-accel-buffering"), "no-cache" in HDRS.get("cache-control", "")), ("no", True))
check("remote agent streams through `cct peek` (the same ssh path as peek, mux when on)", (c, "remote hi" in body), (200, True))
check("the remote sampler reads the screen (--full)", ASKED[0][2:], ["80", "--full"])
for _ in range(3): app._LR_REMOTE.acquire()
check("4th remote stream: 429, the page keeps polling", get("/api/chat/live?name=h:rem")[0], 429)
for _ in range(3): app._LR_REMOTE.release()
check("the cap frees up again", get("/api/chat/live?name=h:rem")[0], 200)
check("a local stream is not subject to the remote cap", (lambda: [app._LR_REMOTE.acquire() for _ in range(3)] and get("/api/chat/live?name=loc")[0])(), 200)
for _ in range(3): app._LR_REMOTE.release()
# ---- private fleets: no pane text on /api/chat/live (a leak until 12-26: only chat_payload checked the flag)
def set_private(fleets):
    with open(PRIV, "w") as fh:
        json.dump({"v": 1, "fleets": fleets}, fh)
ROWS["priv"] = {"name": "priv", "state": "live", "engine": "claude", "fleet": "pf"}
ROWS["h:priv"] = {"name": "h:priv", "state": "live", "engine": "claude", "remote": True, "fleet": "pf"}
ROWS["pub"] = {"name": "pub", "state": "live", "engine": "claude", "fleet": "open"}
app.tmux_sessions = lambda: {"loc": {}, "priv": {}, "pub": {}}
app._capture = lambda name, ansi=False, back=0: SCREEN("  secret words", spin=False)
set_private(["pf"])
res = {n: get("/api/chat/live?name=" + n) for n in ("priv", "h:priv", "pub")}
check("private at open: local and remote private agents are 404 and no pane text leaves", (res["priv"][0], res["h:priv"][0], "secret" in res["priv"][2] + res["h:priv"][2]), (404, 404, False))
check("a public agent beside a private fleet streams as before", (res["pub"][0], "secret words" in res["pub"][2]), (200, True))
set_private([])
check("no private fleet: the same agent streams again", get("/api/chat/live?name=priv")[0], 200)
# mid-stream: the fleet flips private after the second sample
T["t"] = 0.0; frames.clear(); calls = []
def flip_smp():
    calls.append(1)
    if len(calls) == 3:
        set_private(["pf"])
    return SCREEN("  secret " + "x" * len(calls))
why = app.live_reply_events("priv", write, now=now, sleep=sleep, source=("local", "claude", flip_smp, 0.6))
check("private mid-stream: idle and close at the next sample, nothing after the flip is sampled or sent", (why, len(calls), frames[-1].startswith("event: idle"), len([f for f in frames if f.startswith("event: live")])), ("private", 3, True, 2))
# a row that vanishes mid-stream: private fleet = idle and end, no private fleet = streams as before
set_private(["pf"]); T["t"] = 0.0; frames.clear(); calls.clear()
def vanish_smp():
    calls.append(1)
    if len(calls) == 2:
        ROWS.pop("gone", None)
    return SCREEN("  words")
ROWS["gone"] = {"name": "gone", "state": "live", "engine": "claude", "fleet": "open"}
why = app.live_reply_events("gone", write, now=now, sleep=sleep, source=("local", "claude", vanish_smp, 0.6))
check("a row gone mid-stream while a private fleet exists: idle and end", (why, frames[-1].startswith("event: idle")), ("private", True))
set_private([]); T["t"] = 0.0; frames.clear(); calls.clear(); ROWS["gone"] = {"name": "gone", "state": "live", "engine": "claude", "fleet": "open"}
why = app.live_reply_events("gone", write, now=now, sleep=sleep, source=("local", "claude", vanish_smp, 0.6), max_s=3)
check("the same vanished row with NO private fleet streams as before", why, "max")
set_private([])
set_private([])
T["t"] = 0.0; frames.clear(); calls.clear()
why = app.live_reply_events("pub", write, now=now, sleep=sleep, source=("local", "claude", flip_smp, 0.6), max_s=3)
check("a public row is not touched by another fleet turning private", (why, len(calls) > 3), ("max", True))
srv.shutdown()
src = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app.py")).read()
html = page_source()
check("/api/chat tells the page the feature is on (local and remote payloads)", src.count('"live_reply": live_reply_on()'), 2)
check("page: opens the stream only for a working agent, refused stream = poll goes on, 1 s poll tick kept (WO-A3: gated by chatDue, a back-off only when nothing new and not working), closed with the card", ("new EventSource(\"/api/chat/live" in html, "if(!((j.live_now&&j.live_now.spinner)||(j.state&&j.state.state===\"working\")))return" in html, "c.esRetry=Date.now()+30000" in html, "if(!c.busy&&chatDue(c)&&!(WSN.size>1&&WSN.has(n)))loadChat(n)})},1000)" in html, "if(c.es){try{c.es.close()}" in html, "function closeChat(name){const c=CH.get(name);" in html), (True,) * 6)
print("all passed" if not bad else f"{bad} FAILED"); sys.exit(1 if bad else 0)
