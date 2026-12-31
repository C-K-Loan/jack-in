#!/usr/bin/env python3
"""A human Stop must stick (P1): the send queue checks its target again right before each send. A message queued before the Stop is HELD (kept, shown, not sent) until the
stop mark is cleared; a name that is gone, or now belongs to another agent, is never typed into and the person's text is kept in failed-sends."""
import _bootstrap  # noqa: F401  isolate the host profile/DB before importing the app
import http.client, http.server, json, os, subprocess, sys, threading, time, types
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app

bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:92} -> {got!r}"[:230] + ("" if ok else f"   expected {want!r}"))
def wait(f, t=10):
    end = threading.Event(); deadline = time.time() + t
    while not f() and time.time() < deadline:
        end.wait(0.02)
    return f()

app.SENDQ_ON = True
ROWS = {"a": {"cct_uuid": "id-a", "mapping_uuid": "m-a"}, "b": {"mapping_uuid": "m-b"}, "h:r": {"remote": True, "state": "live"}}
LIVE = {"a": 1, "b": 1}
SENT, KILL = [], threading.Event()
app.known_rows = lambda: ROWS
app.tmux_sessions = lambda: LIVE
app.read_draft = lambda name: None
app._remote_hosts = lambda: ["h"]
DOWN = []
app.host_down = lambda name: "asleep" if DOWN else ""
def run(cmd, **k):
    if cmd[:2] == ["cct", "kill"]:
        KILL.wait(10); LIVE.pop(cmd[-1], None)
    SENT.extend([(cmd[-2], cmd[-1])] if cmd[:2] == ["cct", "send"] else [])
    return types.SimpleNamespace(returncode=0, stdout="", stderr="")
app.subprocess = types.SimpleNamespace(run=run, TimeoutExpired=subprocess.TimeoutExpired, Popen=subprocess.Popen, DEVNULL=subprocess.DEVNULL)
status = lambda sid: app.send_status(sid)[1]
def queued(name, text, **k):
    return app.send_message(name, text, human=True, asyncmode=True, **k)[1]["send_id"]
def behind_a_voice_note(name, text):
    slot = app._hold_slot(name, False, None, "user@dash", app.browser_device({}, {}))[1]["send_id"]
    return slot, queued(name, text)

# Stop while a message waits: held, shown, not sent, and the dying session does not clear the mark
slot, sid = behind_a_voice_note("a", "before the stop")
app.KILL_WAIT_S = 0.05
check("Stop answers while cct kill still runs", app.kill_session("a")[0], 202)
app._send_target("a", False, False)
check("a send while it dies does not count as running again", "a" in app._norevive_names())
app._release_slot(slot, "the voice note")
KILL.set(); wait(lambda: not app._KILLING)
check("both are held, nothing is typed", (status(slot).get("held"), status(sid).get("held"), status(sid)["state"], SENT), ("stopped", "stopped", "queued", []))
check("held jobs stay in the queue file (a restart keeps them)", [j["text"] for j in json.load(open(app.SENDQ_FILE))], ["the voice note", "before the stop"])
park = queued("a", "for later", park=True)
check("'send when it wakes' goes past the held ones", wait(lambda: status(park)["state"] == "done") and SENT == [("a", "for later")])
SENT.clear(); LIVE["a"] = 1; app.norevive("a", False)
check("the human wakes it: the held messages go, in order", wait(lambda: status(sid)["state"] == "done") and SENT == [("a", "the voice note"), ("a", "before the stop")])

# a restart: resumed jobs are checked like any other
SENT.clear(); LIVE.pop("a"); app.norevive("a", True)
def resume(name, text, **k):
    with open(app.SENDQ_FILE, "w") as fh:
        json.dump([{"id": "r-" + name, "name": name, "text": text, "human": True, "park": False, "state": "queued", "sender": "user@dash", "device": {"sender": "user@dash", "device": "dash"}, **k}], fh)
    app._sendq_resume()
    return "r-" + name
sid = resume("a", "queued before the restart")
check("a stopped target after a restart: held", (status(sid).get("held"), SENT), ("stopped", []))
check("a held message can be cancelled", app.send_cancel(sid)[0], 200)
app._REMOTE["t"] = time.time()  # the first poll of the other hosts has landed
for name, k, why in (("gone", {}, "no longer exists"), ("b", {"ident": ["", "m-old"]}, "different agent"), ("h:x", {}, "no longer a session")):
    sid = resume(name, "to " + name, **k)
    check(f"{name}: never sent, says why", wait(lambda sid=sid: status(sid)["state"] == "done") and why in status(sid)["result"]["label"])
    check(f"{name}: the text is kept in failed-sends", ["to " + name], [r["text"] for r in app.failed_sends_view(name)])
with open(app.SENDQ_FILE, "w") as fh:
    json.dump([{"id": "n1", "name": "gone", "text": "a nudge", "human": False, "state": "queued", "sender": "cct-harness-system"}], fh)
app._sendq_resume()
check("an automated job for a gone name is finished without a record", wait(lambda: status("n1")["state"] == "done") and len(app.failed_sends_view("gone")) == 1)
check("nothing was typed anywhere", SENT, [])

# the head changes between the look and the take (a cancel), and a host that wakes
real_refusal = app._queue_refusal
def cancel_then_answer(job):
    app._queue_refusal = real_refusal
    app.send_cancel(job["id"])
    return ""
app._queue_refusal = cancel_then_answer
slot, first = behind_a_voice_note("b", "after the note")
second = queued("b", "last")
app.send_cancel(slot)
check("a job cancelled while it was being checked is not sent", wait(lambda: status(second)["state"] == "done") and SENT == [("b", "last")], True)
SENT.clear(); DOWN.append(1)
with app._SEND_LOCK:
    job = {"id": "w1", "name": "h:r", "state": "waithost", "t": time.time(), "text": "when it wakes", "now": False, "human": True, "park": False, "sender": "user@dash", "device": {"sender": "user@dash", "device": "dash"}, "remote_row": ROWS["h:r"]}
    app._SENDJOBS["w1"] = job; app._SENDQ["h:r"] = [job]; app._sendq_start("h:r")
check("waits for its host", status("w1")["state"], "waiting_host")
DOWN.clear()
check("goes when the host answers", wait(lambda: status("w1")["state"] == "done") and SENT == [("h:r", "when it wakes")])

# cannot tell yet: wait, never refuse on no data
keep = dict(ROWS); ROWS.clear()
check("no rows collected: wait", app._queue_refusal({"name": "a"}), None)
ROWS.update(keep)
DOWN.append(1)
check("a remote row that is missing while its host is down: wait", app._queue_refusal({"name": "h:x"}), None)
DOWN.clear()
check("a remote session that is there: send", app._queue_refusal({"name": "h:r"}), "")
def broken(): raise OSError("collect failed")
app.known_rows = broken
check("a failing row collection: wait, and no identity rather than an error", (app._queue_refusal({"name": "a"}), app._identity("a")), (None, ["", ""]))
tries = []
def flaky():
    tries.append(1)
    return {} if len(tries) < 2 else ROWS
app.known_rows = flaky; SENT.clear()
sid = resume("b", "once the rows are there")
check("the worker waits and then sends", wait(lambda: status(sid)["state"] == "done") and SENT == [("b", "once the rows are there")])
check("same identity by the first id both know", [app._same_identity(a, b) for a, b in ((None, ["x", "y"]), (["", "y"], ["x", "y"]), (["x", "y"], ["z", "y"]), (["x", ""], ["", "y"]))], [True, True, False, True])
# a queue file the dash never writes itself (an id that is a list) must not stop the start
SENT.clear()
with open(app.SENDQ_FILE, "w") as fh:
    dev = {"sender": "user@dash", "device": "dash"}
    json.dump([{"id": "ok1", "name": "b", "text": "the good one", "human": True, "state": "queued", "sender": "user@dash", "device": dev}, {"id": ["x"], "name": "b", "text": "the odd one", "human": True, "state": "queued"}], fh)
check("resume survives it", app._sendq_resume(), 0)
kept = [f for f in os.listdir(os.path.dirname(app.SENDQ_FILE)) if f.startswith(os.path.basename(app.SENDQ_FILE) + ".unreadable.")]
with open(os.path.join(os.path.dirname(app.SENDQ_FILE), kept[-1])) as fh:
    check("the file is moved aside with both messages in it", [j["text"] for j in json.load(fh)], ["the good one", "the odd one"])
check("the job taken in before the bad one is still delivered", wait(lambda: ("b", "the good one") in SENT))

# one failed read of the stop list must not release a held message
SENT.clear(); LIVE.pop("a", None); app.norevive("a", True)
sid = resume("a", "stays held")
real_path = app.NOREVIVE_FILE
app.NOREVIVE_FILE = os.path.dirname(real_path)  # there, and not readable as a file
check("an unreadable stop list: still held, nothing woken", (app._human_stopped("a"), status(sid).get("held"), app.wakes_on_send("a", {}), SENT), (True, "stopped", False, []))
app.norevive("a", False)
check("... and nothing is cleared from it", os.path.isdir(app.NOREVIVE_FILE))
app.NOREVIVE_FILE = real_path
with open(real_path, "w") as fh:
    fh.write("torn")
app.norevive("c", True)
check("a torn list is kept aside and the Stop is recorded, with the names read before", sorted(app._norevive_names()), ["a", "c"])
# every tab sees the held message and can cancel it
check("the chat lists what is held", app.waiting_sends("a"), [{"id": sid, "text": "stays held", "held": True}])
app.send_cancel(sid); app.norevive("a", False)

# cct's own mark (a terminal `cct kill`, #1541) holds too, for the queue and for a new or retried send
import cct
from unittest import mock
MARKS = {"a": {"human": True}, "b": {"human": False}}
fake = types.SimpleNamespace(read=lambda cfg, m, name: MARKS.get(name))
patches = [mock.patch.dict(sys.modules, {"cct.stopped": fake}), mock.patch.object(cct, "stopped", fake, create=True)]
[x.start() for x in patches]
check("human mark, agent mark, unreadable mark, none", [app._human_stopped("a"), app._human_stopped("b"), MARKS.update(b={}) or app._human_stopped("b"), app._human_stopped("gone")], [True, False, True, False])
check("a send to it is refused as stopped", app._send_target("a", False, False, "x", revive=True)[1][1].get("stopped"), True)
def boom(*a): raise OSError("mark store")
fake.read = boom
check("a mark that cannot be asked: hold", app._human_stopped("a"), True)
# asking for the mark collects the rows, which can be slow: the send lock is free every time (it is not reentrant, so a caller holding it would get False here)
FREE = []
def slow_rows():
    FREE.append(app._SEND_LOCK.acquire(timeout=5)); app._SEND_LOCK.release()
    return ROWS
fake.read = lambda cfg, m, name: MARKS.get(name)
MARKS.update(a={"human": True}); LIVE["a"] = 1; SENT.clear(); app.known_rows = slow_rows
sid = resume("a", "held by cct's mark")
n = len(FREE)
check("the drain keeps asking while the message is held", wait(lambda: len(FREE) > n + 1))
check("its status and the chat's list say held", (status(sid).get("held"), [w["held"] for w in app.waiting_sends("a")], SENT), ("stopped", [True], []))
MARKS.clear()
check("the mark is cleared: it goes", wait(lambda: status(sid)["state"] == "done") and SENT == [("a", "held by cct's mark")])
check("the send lock was never held while the rows were read", all(FREE))
app.known_rows = lambda: ROWS
[x.stop() for x in patches]

# a damaged stop list holds every local agent until a person presses Repair: the file is kept, an empty list starts, held messages go
def write_list(text):
    with open(app.NOREVIVE_FILE, "w") as fh:
        fh.write(text)
def aside():
    d, base = os.path.split(app.NOREVIVE_FILE)
    return sorted(f for f in os.listdir(d) if f.startswith(base + ".unreadable"))
def post(headers):
    c = http.client.HTTPConnection("127.0.0.1", PORT, timeout=10)
    c.request("POST", "/api/stop-list-repair", "{}", {"Host": f"127.0.0.1:{PORT}", "Content-Type": "application/json", **headers})
    r = c.getresponse(); body = json.loads(r.read()); c.close()
    return r.status, body
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
PORT = srv.server_address[1]
os.environ["CCT_DASH_LOCAL_CHECK"] = "off"  # which local user owns the socket: test_local_user.py
app.own_addrs = lambda: {"127.0.0.1"}  # the real one runs `hostname`, and `run` above answers for every command
TOKEN = {"X-Dash": app.DASH_TOKEN}
PERSON = {**TOKEN, "Origin": f"http://127.0.0.1:{PORT}", "User-Agent": "Mozilla/5.0"}
for part in ("status_index", "load_status_files", "load_registry", "current_declared", "load_summaries", "summarizer_state", "_reports_with_hist", "kick_view", "fleet_subs_view", "load_orgs", "org_runners", "load_hidden_cfg", "load_hidden"):
    setattr(app, part, lambda *a, **k: {})  # the rest of the page's state reads the host's own stores
app.inbox_view = lambda *a, **k: {"items": []}
app.norevive("a", False); LIVE["b"] = 1; SENT.clear()
check("a good list: the page shows nothing", app._state_payload().get("stop_list"), None)
write_list('{"v": 1, "names": ["a"')
sid = resume("b", "held by the damaged list")
check("a damaged list holds a running agent too, and the page is told", (status(sid).get("held"), app._state_payload().get("stop_list"), SENT), ("stopped", "damaged", []))
n = len(aside())
check("a script is refused: no token, then a token without a browser", [post({})[0], post(TOKEN)], [403, (403, {"ok": False, "error": "browser only"})])
check("... and nothing was touched", (app._norevive_load(), len(aside())), ((None, "damaged"), n))
real_aside, app.move_aside = app.move_aside, lambda path: False
check("a file that cannot be moved aside is never written over", (post(PERSON)[0], app._norevive_load()), (500, (None, "damaged")))
app.move_aside = real_aside
check("a person repairs it", post(PERSON), (200, {"ok": True, "repaired": True}))
check("an empty list is on disk", json.load(open(app.NOREVIVE_FILE)), {"v": 1, "names": []})
kept = [open(os.path.join(os.path.dirname(app.NOREVIVE_FILE), f)).read() for f in aside()]
check("the damaged file is kept, byte for byte", (len(kept), '{"v": 1, "names": ["a"' in kept), (n + 1, True))
check("the held message goes, the banner is gone", (wait(lambda: status(sid)["state"] == "done"), SENT, app._state_payload().get("stop_list")), (True, [("b", "held by the damaged list")], None))
app.norevive("a", True)
check("a second press changes nothing in a good list", (post(PERSON), app._norevive_names()), ((200, {"ok": True, "repaired": False}), {"a"}))
app.NOREVIVE_FILE = os.path.dirname(real_path)
check("a list that only cannot be read now is shown, and not replaced", (app._state_payload().get("stop_list"), post(PERSON)[0], os.path.isdir(app.NOREVIVE_FILE)), ("unreadable", 409, True))
app.NOREVIVE_FILE = real_path
app.norevive("a", False); srv.shutdown()

# a retry and a resumed voice slot never type into another agent that took the name
LIVE["b"] = 1; SENT.clear()
app._FS_BOOT = "boot"
app.fs_update(add={"id": "rt", "ts": int(time.time()), "name": "b", "text": "old words", "state": "retrying", "ident": ["", "m-old"]})
app.fs_retry_loop("rt", "b", "old words", False, None, sleep=lambda d: None)
rec = next(r for r in app._fs_read() if r["id"] == "rt")
check("the retry stops and says why", (rec["state"], "different agent" in rec["label"], SENT), ("failed", True, []))
slot = app._hold_slot("b", False, None, "user@dash", app.browser_device({}, {}), ["", "m-old"])[1]
app._release_slot(slot["send_id"], "old voice")
check("a voice slot keeps the identity it was spoken to", wait(lambda: status(slot["send_id"])["state"] == "done") and SENT == [] and slot["ident"] == ["", "m-old"])
sys.exit(1 if bad else 0)
