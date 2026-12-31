#!/usr/bin/env python3
"""A message from the dashboard to a SLEEPING agent wakes it (USER 11-23). `cct send` already resumes a dormant target (cct/messaging.py send -> _revive_dormant, after
refuse_archived); the dash used to refuse with 409 'not running'. Now a human send to a dormant LOCAL session is accepted, goes through the same ordered queue (so two quick
sends cannot start two resumes), shows 'waking', delivers text and screenshot paths exactly as for a live agent, and when the resume fails the message is PARKED (cct --on-wake)
and the failure is said out loud. 'send when it wakes' (park) stays the explicit opt-in; a session USER stopped from the dash, an unlisted (archived) one and any non-human
caller (nudges) are never woken. The cct call is a fake that models live/dormant."""
import _bootstrap  # isolate the host profile/DB before importing the app
import base64, json, os, subprocess, sys, tempfile, threading, time, types
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
TMP = tempfile.mkdtemp()
os.environ["CCT_DASH_SENDQ"] = os.path.join(TMP, "sendq.json"); os.environ["CCT_DASH_NOREVIVE"] = os.path.join(TMP, "norevive.json")
import app
bad = 0
def check(label, ok, extra=""):
    global bad
    ok = bool(ok); bad += not ok
    print(("ok   " if ok else "FAIL ") + label, "" if ok else repr(extra)[:300])
app.SENDQ_FILE = os.environ["CCT_DASH_SENDQ"]; app.SENDQ_ON = True; app.NOREVIVE_FILE = os.environ["CCT_DASH_NOREVIVE"]
app.SENDLOG = os.path.join(TMP, "sendlog.jsonl")
LIVE = {"live1"}
RROWS = {"host-c:rdorm": "dormant", "host-c:rdorm2": "dormant", "host-c:rdorm3": "dormant", "host-c:rdorm4": "dormant", "host-c:rpark": "dormant", "host-c:rsvc": "dormant", "host-c:rlive": "live"}
app.known_rows = lambda: {**{n: {} for n in ("live1", "dorm", "dorm2", "dormb", "dormc", "dormd", "svc", "stopped")}, **{n: {"name": n, "remote": True, "state": st, "remote_state": "idle" if st == "live" else ""} for n, st in RROWS.items()}}
app._remote_hosts = lambda: ["host-c"]; app.host_down = lambda name: None
RLIVE = {"host-c:rlive"}; rrc = {}
app.tmux_sessions = lambda: {n: 1 for n in LIVE}
ev = []; gate = threading.Event(); gate.set(); fail = {"revive": set(), "park": set()}
def run(cmd, **k):
    assert cmd[0] != "ssh", "the dash must not ssh to park: `cct send --on-wake host:name` rides the relay now"
    if cmd[:2] == ["cct", "send"] and cmd[-2].startswith("host-c:"):   # cross-host send: the far side's send resumes a dormant target
        name, text = cmd[-2], cmd[-1]; gate.wait(10)
        if "--on-wake" in cmd:   # relay: the far side parks, never revives
            ev.append(("rpark", name, text, k.get("env", {}).get("CCT_SEND_ORIGIN"), "--from" in cmd)); return types.SimpleNamespace(returncode=0, stdout="", stderr="parked on host")
        if name not in RLIVE:
            time.sleep(0.15)
            if rrc.get(name): return types.SimpleNamespace(returncode=rrc[name], stdout="", stderr="cct send: could not resume on the far host" if rrc[name] == 1 else "")
            ev.append(("revive", name)); RLIVE.add(name)
        ev.append(("send", name, text)); return types.SimpleNamespace(returncode=0, stdout="", stderr="")
    if cmd[:2] != ["cct", "send"]:
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")
    name, text = cmd[-2], cmd[-1]; gate.wait(10)
    if "--on-wake" in cmd:
        if name in fail["park"]: return types.SimpleNamespace(returncode=1, stdout="", stderr="cannot park")
        ev.append(("park", name, text)); return types.SimpleNamespace(returncode=0, stdout="", stderr="parked")
    if name not in LIVE:   # the real cct: refuse_archived, then _revive_dormant, then deliver
        time.sleep(0.15)   # a resume takes a while: a second send racing it must queue behind, not start another resume
        if name in fail["revive"]: return types.SimpleNamespace(returncode=1, stdout="", stderr=f"cct send: '{name}' is not live and has no mapping uuid to resume from")
        ev.append(("revive", name)); LIVE.add(name)
    ev.append(("send", name, text)); return types.SimpleNamespace(returncode=0, stdout="", stderr="")
app.subprocess = types.SimpleNamespace(run=run, TimeoutExpired=subprocess.TimeoutExpired, Popen=subprocess.Popen, DEVNULL=subprocess.DEVNULL)
def done(sid, t=10):
    end = time.time() + t
    while time.time() < end:
        s = app.send_status(sid)[1]
        if s["state"] == "done": return s
        time.sleep(0.02)
    return None
def snd(name, text, **k):
    c, r = app.send_message(name, text, human=k.pop("human", True), asyncmode=True, **k); return c, r
kinds = lambda n: [e for e in ev if e[1] == n]

# 1 asleep -> wake + deliver, 'waking' is visible while it resumes
gate.clear(); c, r = snd("dorm", "hello sleeper"); time.sleep(0.3)
st = app.send_status(r["send_id"])[1]
check("1 the send is accepted (202) for a dormant agent", c == 202, (c, r))
check("1 while cct resumes it the status says waking", st["state"] == "sending" and st.get("waking") is True, st)
gate.set(); s = done(r["send_id"])
check("1 revived ONCE, then delivered", [e[0] for e in kinds("dorm")] == ["revive", "send"], ev)
check("1 result ok, says it woke it", s and s["result"]["ok"] and s["result"].get("woke") and "woke it" in s["result"]["label"], s)

# 2 two quick sends -> ONE revive, both delivered, in order
ev.clear(); LIVE.discard("dorm2")
c1, r1 = snd("dorm2", "first"); c2, r2 = snd("dorm2", "second")
s1, s2 = done(r1["send_id"]), done(r2["send_id"])
check("2 two quick sends to a sleeping agent: ONE revive", [e for e in ev if e[0] == "revive"] == [("revive", "dorm2")], ev)
check("2 both delivered, in order", [e[2] for e in ev if e[0] == "send"] == ["first", "second"], ev)
check("2 only the first one woke it", s1["result"].get("woke") and not s2["result"].get("woke"), (s1["result"], s2["result"]))

# 3 a screenshot path arrives exactly as for a live agent
ev.clear(); LIVE.discard("dormb")
txt = "see this [screenshot: /home/x/.cct/dash-uploads/20261123-231950-cbf9cb71.png]"
c, r = snd("dormb", txt); s = done(r["send_id"])
check("3 image send to a dormant agent: the path is in the delivered text, byte for byte", ("send", "dormb", txt) in ev, ev)
ev.clear(); c, r = snd("live1", txt); done(r["send_id"])
check("3 ... identical to the text a live agent gets, and no revive for a live one", ev == [("send", "live1", txt)], ev)

# 4 park (the explicit opt-in) still parks and never wakes
ev.clear(); LIVE.discard("dormc")
c, r = snd("dormc", "later please", park=True); s = done(r["send_id"])
check("4 park -> --on-wake, no revive, result parked", ev == [("park", "dormc", "later please")] and s["result"]["parked"] and "dormc" not in LIVE, (ev, s))

# 5 revive failure -> parked + visible error; park failing too -> a plain failure
ev.clear(); LIVE.discard("dormd"); fail["revive"].add("dormd")
c, r = snd("dormd", "important"); s = done(r["send_id"])
res = s["result"]
check("5 resume failed: the message is PARKED (kept), not lost", ("park", "dormd", "important") in ev and res["ok"] and res["parked"], (ev, res))
check("5 ... and the failure is visible: warn label with the reason", res["kind"] == "warn" and "could NOT wake it" in res["label"] and "no mapping uuid" in res.get("wake_failed", ""), res)
ev.clear(); fail["park"].add("dormd"); c, r = snd("dormd", "important2"); s = done(r["send_id"])
check("5 resume AND park failed: an error result, never 'delivered'", s["result"]["ok"] is False and "could NOT wake it" in s["result"]["label"], s)
fail["revive"].clear(); fail["park"].clear()

# 6 a non-human caller (a nudge) is never allowed to wake anything
ev.clear(); LIVE.discard("svc")
c, r = app.send_message("svc", "nudge", human=False, asyncmode=True)
check("6 non-human send to a dormant agent: refused, no revive", c == 409 and not ev and "svc" not in LIVE, (c, r, ev))

# 7 stopped by USER from the dash: not woken by a plain send; waking it on purpose clears that
ev.clear(); LIVE.add("stopped")
app._cct = lambda args, t=60: types.SimpleNamespace(returncode=0, stdout="", stderr="")
code, res = app.kill_session("stopped"); LIVE.discard("stopped")
check("7 kill from the dash marks the session stopped", "stopped" in app._norevive_names(), app._norevive_names())
c, r = snd("stopped", "are you there")
check("7 a send to a session USER stopped is refused (409, stopped), not woken", c == 409 and r.get("stopped") and not ev, (c, r, ev))
c, r = snd("stopped", "later", park=True); s = done(r["send_id"])
check("7 ... but 'send when it wakes' (park) still works for it", ("park", "stopped", "later") in ev, ev)
check("7 chat payload: asleep + stopped -> wakes_on_send False; asleep + normal -> True", (app.wakes_on_send("stopped"), app.wakes_on_send("dormb") or app.wakes_on_send("dormc")), (False, True))
app.wake_agent("stopped")
check("7 waking it on purpose clears the stop mark", "stopped" not in app._norevive_names())

# 8 unlisted (archived/unknown) names are never reached
c, r = snd("archived-ghost", "hi")
check("8 an archived / unknown session is 404, nothing runs", c == 404, (c, r))

# 9 voice send to a dormant agent (human) goes through the same door
ev.clear(); LIVE.discard("dormc")
code, rr = app._voice_target("dormc", False, True)
check("9 voice-send target check accepts a sleeping agent for a human", code == 200, (code, rr))
code, rr = app._voice_target("dormc", False, False)
check("9 ... and refuses it for a non-human", code == 409, (code, rr))
# 10 a dormant REMOTE agent (host:name): the far side's `cct send` resumes it; same queue, ONE revive for two quick sends
ev.clear()
gate.clear(); c, r = snd("host-c:rdorm", "hello far sleeper"); time.sleep(0.3)
check("10 remote dormant: accepted (was 409) and the status says waking", c == 202 and app.send_status(r["send_id"])[1].get("waking") is True, (c, r))
gate.set(); c2, r2 = snd("host-c:rdorm", "second"); s1, s2 = done(r["send_id"]), done(r2["send_id"])
check("10 two quick sends: ONE revive on the far side, both delivered in order, through `cct send host:name`", [e for e in ev if e[0] == "revive"] == [("revive", "host-c:rdorm")] and [e[2] for e in ev if e[0] == "send"] == ["hello far sleeper", "second"], ev)
check("10 the first says it woke it", s1["result"]["ok"] and s1["result"].get("woke"), s1)
ev.clear(); c, r = snd("host-c:rlive", "to a live one"); s = done(r["send_id"])
check("10 a live remote agent is unchanged (no waking, no revive)", ev == [("send", "host-c:rlive", "to a live one")] and not s["result"].get("woke"), (ev, s))

# 11 remote resume fails -> parked ON THE HOST over ssh (cct refuses --on-wake across a hop), visible
ev.clear(); rrc["host-c:rdorm2"] = 1
c, r = snd("host-c:rdorm2", "keep me"); s = done(r["send_id"]); res = s["result"]
check("11 remote resume failed: parked with plain `cct send --on-wake host:name` (relay), human env, no ssh", any(e[0] == "rpark" and e[1] == "host-c:rdorm2" and e[2] == "keep me" and e[3] == app.HUMAN_LABEL and e[4] is False for e in ev), ev)
check("11 ... ok + warn + parked + the reason is visible", res["ok"] and res["parked"] and res["kind"] == "warn" and "could NOT wake it" in res["label"], res)
ev.clear(); rrc["host-c:rdorm3"] = 3
c, r = snd("host-c:rdorm3", "busy one"); s = done(r["send_id"])
check("11 remote answered rc3 (busy): an ordinary failure, nothing parked", s["result"]["ok"] is False and not any(e[0] == "rpark" for e in ev), (s, ev))

# 12 explicit park for a remote agent: plain `cct send --on-wake host:name` (relay), human env like any dash send
ev.clear(); c, r = snd("host-c:rpark", "later", park=True); s = done(r["send_id"])
check("12 remote park opt-in: `cct send --on-wake host:name`, result parked, no revive", [e[0] for e in ev] == ["rpark"] and ev[0][1] == "host-c:rpark" and s["result"]["parked"], (ev, s))
check("12 ... with the human env (CCT_SEND_ORIGIN), not --from", ev[0][3] == app.HUMAN_LABEL and ev[0][4] is False, ev)
ev.clear(); c, r = app.send_message("host-c:rpark", "svc later", human=False, park=True, asyncmode=True); done(r["send_id"])
check("12 a non-human park carries --from cct-harness-system", ev and ev[0][4] is True, ev)

# 13 a non-human caller never wakes a remote agent either
ev.clear(); c, r = app.send_message("host-c:rsvc", "nudge", human=False, asyncmode=True)
check("13 non-human send to a dormant remote: refused, nothing run", c == 409 and not ev, (c, r, ev))

# 14 the remote chat says a send will wake it
app._remote_meta = lambda *a, **k: {"path": ""}; app._ssh_out = lambda *a, **k: b""
try:
    code, pl = app.chat_payload("host-c:rdorm4")
    check("14 remote dormant chat payload: wakes_on_send", pl.get("wakes_on_send") is True and pl.get("can_send") is False, pl)
    code, pl = app.chat_payload("host-c:rlive")
    check("14 remote live chat payload: no wakes_on_send", not pl.get("wakes_on_send"), pl)
except Exception as e:
    check("14 remote chat payload runs", False, repr(e))
# 15 after a dash restart the other hosts' rows are not there yet: an unknown host:name is "loading" (503), not "no such session" (404)
saved_t = app._REMOTE["t"]
app._REMOTE["t"] = 0.0
c, r = snd("host-c:not-polled-yet", "hi")
check("15 remote name unknown while the first remote poll has not landed -> 503 loading", c == 503 and r.get("loading") and "still loading" in r["error"], (c, r))
code, pl = app.chat_payload("host-c:not-polled-yet")
check("15 ... the chat says loading too (503), not 404", code == 503 and pl.get("loading"), (code, pl))
c, r = snd("archived-ghost", "hi")
check("15 a LOCAL unknown name is still 404 while loading", c == 404, (c, r))
c, r = snd("host-c:rdorm", "known while loading"); done(r["send_id"])
check("15 a remote name that IS known is sent normally while loading", c == 202, (c, r))
app._REMOTE["t"] = time.time()
c, r = snd("host-c:not-polled-yet", "hi")
check("15 once the poll landed, an unknown remote name is a plain 404", c == 404, (c, r))
app._REMOTE["t"] = saved_t
sys.exit(1 if bad else 0)
