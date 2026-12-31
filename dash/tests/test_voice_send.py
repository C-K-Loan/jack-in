#!/usr/bin/env python3
"""Fire-and-forget voice send (server side). On STOP the page hands the WHOLE recording (box text + every audio file of the recording) to /api/voice-send in one POST; from then on the SERVER owns the send:
it gives the recording to the speech service in ONE request, joins the text and sends it through the normal ordered send queue, even when the phone locks / the tab closes / the network drops right after.
 * review: true only transcribes (nothing sent, no queue place); a partial transcript is a failure that keeps the audio
 * the POST answers at once (202) while the transcriber is slow; nobody polls, the message is still delivered, exactly once
 * the same clip id again (phone retry, double tap, five at once) never sends twice
 * ORDER: a typed message sent right after the voice POST is delivered AFTER the voice message (the voice job holds its place in the agent's queue)
 * a transcriber failure: nothing sent, the audio is kept, a clear error + retry; the agent's queue is not blocked; the retry sends once, in order
 * an empty transcript is never sent; a busy transcriber is waited out; an unknown agent is refused before anything is queued
 * a dash restart resumes a job that was still transcribing (audio persisted), once.
The cct call and the transcriber are fakes (audio = the base64 of the words it 'says')."""
import _bootstrap  # isolate the host profile/DB before importing the app
import base64, json, os, subprocess, sys, tempfile, threading, time, types
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
TMP = tempfile.mkdtemp(prefix="vs-")
os.environ["CCT_DASH_SENDQ"] = os.path.join(TMP, "sendq.json")
import app, voicesend
bad = 0
def check(label, ok, extra=""):
    global bad
    ok = bool(ok); bad += not ok
    print(("ok   " if ok else "FAIL ") + label, "" if ok else repr(extra)[:300])
app.SENDQ_FILE = os.environ["CCT_DASH_SENDQ"]; app.SENDQ_ON = True
app.SENDLOG = os.path.join(TMP, "sendlog.jsonl")
app.known_rows = lambda: {"a": {}, "b": {}}
app.tmux_sessions = lambda: {"a": 1, "b": 1}
order = []; froms = []; sendrc = {"rc": 0}
def run(cmd, **k):
    if cmd[:2] == ["cct", "send"]:
        order.append((cmd[-2], cmd[-1]))
        if cmd[2:3] == ["--from"]: froms.append(cmd[3])
        return types.SimpleNamespace(returncode=sendrc["rc"], stdout="", stderr="")
    return types.SimpleNamespace(returncode=0, stdout="", stderr="")
app.subprocess = types.SimpleNamespace(run=run, TimeoutExpired=subprocess.TimeoutExpired, Popen=subprocess.Popen, DEVNULL=subprocess.DEVNULL)
b64 = lambda t: base64.b64encode(t.encode()).decode()
gate = threading.Event(); gate.set()
mode = {"m": "ok", "busy": 0}
calls = []
def stt(data, mime, chunk=False, preview=False):   # the whole recording arrives as ONE call: a list of its files, in order
    said = " ".join(base64.b64decode(d).decode() for d in (data if isinstance(data, list) else [data]))
    gate.wait(20); calls.append(said)
    if mode["m"] == "partial": return 502, {"ok": False, "partial": True, "text": said.split()[0], "error": "only the first 14 s of 90 s were transcribed (the transcriber was too slow for the rest)"}
    if mode["m"] == "down": return 502, {"ok": False, "error": "the transcriber did not answer (is cct-stt running on host-c?)"}
    if mode["busy"] > 0:
        mode["busy"] -= 1; return 503, {"ok": False, "busy": True, "retry_s": 1, "error": "busy"}
    return 200, {"ok": True, "text": said}
app.VOICESEND.transcribe = stt; app.VOICESEND.sleep = lambda s: time.sleep(0.01); app.VOICESEND.dir = None
def part(seq, words=None, text=None): return {"seq": seq, "text": text} if text is not None else {"seq": seq, "data": b64(words), "mime": "audio/webm"}
def vs(clip, parts, text="", name="a", **k):
    return app.voice_send({"clip": clip, "name": name, "text": text, "parts": parts, **k}, True, None)
def wait(f, t=10):
    end = time.time() + t
    while time.time() < end:
        if f(): return True
        time.sleep(0.02)
    return False
def state(clip): return app.VOICESEND.status(clip)[1].get("state")
def sent_texts(): return [t for _, t in order]

# 1 fast 202 while the transcriber is slow; nobody polls (= the page was closed); delivered once, whole text in order (box text + ready parts + parts that still needed the transcriber)
gate.clear(); order.clear(); t0 = time.time()
code, res = vs("clip-0001-aaaa", [part(2, "three four"), part(0, text="one"), part(1, text="two"), part(3, "five")], text="typed first")
check("1 the POST answers at once (202) while the transcriber is stuck", code == 202 and res["state"] == "transcribing" and time.time() - t0 < 1, (code, res))
check("1 ... and nothing is sent yet", order == [])
gate.set()
check("1 nobody polled: the message is delivered anyway, ONCE, in order (box text, then the parts by seq)", wait(lambda: sent_texts() == ["typed first one two three four five"]) and time.sleep(0.3) is None and len(order) == 1, order)
check("1 status: sent, with the text and a delivery state", app.VOICESEND.status("clip-0001-aaaa")[1]["state"] == "sent" and wait(lambda: app.VOICESEND.status("clip-0001-aaaa")[1].get("delivery", {}).get("state") == "done"))

# 2 idempotent per clip id: a phone retry, a double tap, five at once
order.clear(); calls.clear()
r1 = vs("clip-0002-bbbb", [part(0, "again")])
r2 = vs("clip-0002-bbbb", [part(0, "again")])
ts = [threading.Thread(target=vs, args=("clip-0002-bbbb", [part(0, "again")])) for _ in range(5)]
[t.start() for t in ts]; [t.join() for t in ts]
wait(lambda: len(order) >= 1); time.sleep(1.0)
check("2 the same clip id 7 times -> ONE send", sent_texts() == ["again"], order)
check("2 ... the repeat is answered as a duplicate (202, same clip), not as a new job", r2[0] == 202 and r2[1]["duplicate"] and r1[1]["send_id"] == r2[1]["send_id"], (r1, r2))
check("2 ... and the audio went to the transcriber once", calls == ["again"], calls)

# 3 ORDER with a typed message sent right after the voice POST
gate.clear(); order.clear()
vs("clip-0003-cccc", [part(0, "voice message")], text="")
c, typed = app.send_message("a", "typed after", False, True, False, asyncmode=True, device=None)
time.sleep(0.5)
check("3 the typed message waits behind the voice message's place (nothing delivered while it transcribes)", c == 202 and order == [], (c, order))
gate.set()
check("3 voice message first, THEN the typed one", wait(lambda: len(order) == 2) and sent_texts() == ["voice message", "typed after"], order)
# other agents are not blocked by it
gate.clear(); order.clear(); vs("clip-0003-dddd", [part(0, "for a")], name="a")
c, _ = app.send_message("b", "for b", False, True, False, asyncmode=True, device=None)
check("3 a message to ANOTHER agent is not held by it", wait(lambda: ("b", "for b") in order), order)
gate.set(); wait(lambda: ("a", "for a") in order)

# 4 transcriber down: nothing sent, audio kept, readable error, queue not blocked, retry sends once
order.clear(); mode["m"] = "down"
vs("clip-0004-eeee", [part(0, text="kept words"), part(1, "lost audio")], text="")
check("4 the job fails with the reason", wait(lambda: state("clip-0004-eeee") == "failed"), state("clip-0004-eeee"))
st = app.VOICESEND.status("clip-0004-eeee")[1]
check("4 ... a clear error, retry offered, NOTHING sent", "did not answer" in st["error"] and st["retry"] and order == [], (st, order))
check("4 ... the audio is kept (the retry has it)", any(p.get("data") for p in app.VOICESEND.jobs["clip-0004-eeee"]["parts"]))
c, _ = app.send_message("a", "typed meanwhile", False, True, False, asyncmode=True, device=None)
check("4 the agent's queue is NOT blocked by the failed job", wait(lambda: ("a", "typed meanwhile") in order), order)
mode["m"] = "ok"; order.clear()
c, rr = vs("clip-0004-eeee", [], retry=True)
check("4 retry: accepted, re-runs the kept parts, sends ONCE, in order", c == 202 and wait(lambda: sent_texts() == ["kept words lost audio"]), (c, order))
c, rr = vs("clip-0004-eeee", [], retry=True); time.sleep(0.3)
check("4 retrying a clip that already went does not send again", len(order) == 1, order)

# 5 empty transcript is never sent; box text alone is sent; a busy transcriber is waited out
order.clear()
vs("clip-0005-ffff", [part(0, "   ")], text="")
check("5 empty transcript -> failed 'no speech heard', never an empty message", wait(lambda: state("clip-0005-ffff") == "failed") and "no speech" in app.VOICESEND.status("clip-0005-ffff")[1]["error"] and order == [], order)
vs("clip-0005-gggg", [], text="only the box")
check("5 box text with no remaining part is sent as is", wait(lambda: sent_texts() == ["only the box"]), order)
order.clear(); mode["busy"] = 3
vs("clip-0005-hhhh", [part(0, "after busy")])
check("5 a busy transcriber (503) is waited out, then sent once", wait(lambda: sent_texts() == ["after busy"]), (order, mode))
code, res = vs("clip-0005-iiii", [], text="")
check("5 nothing to send -> 400", code == 400, (code, res))
code, res = vs("x", [part(0, "w")])
check("5 a bad clip id -> 400", code == 400, (code, res))

# 6 unknown agent: refused before anything is queued
order.clear(); n0 = len(app.VOICESEND.jobs)
code, res = vs("clip-0006-jjjj", [part(0, "hi")], name="nope")
check("6 unknown agent -> 404, no job, nothing queued", code == 404 and len(app.VOICESEND.jobs) == n0 and not app._SENDQ.get("nope"), (code, res))

# 7 a dash restart: a job still transcribing resumes from the persisted audio and is sent once
order.clear()
dead = threading.Event()
def stt_dead(data, mime, chunk=False):
    dead.wait(20); return 502, {"ok": False, "error": "process died"}
vdir = os.path.join(TMP, "dash-voice"); DEV = app.browser_device({}, {})
old = voicesend.VoiceSend(stt_dead, app._hold_slot, app._release_slot, app._drop_slot, lambda sid: app.send_status(sid)[1], store_dir=vdir, sleep=lambda s: time.sleep(0.01))
c, r = old.submit({"clip": "clip-0007-kkkk", "name": "a", "text": "start", "parts": [part(0, text="saved"), part(1, "spoken after restart")]}, "a", True, DEV, None, DEV["sender"])
time.sleep(0.3)
check("7 the job is on disk (meta + the audio part)", os.path.exists(os.path.join(vdir, "clip-0007-kkkk", "job.json")) and os.path.exists(os.path.join(vdir, "clip-0007-kkkk", "p1.bin")))
old.dir = None; app._drop_slot(r["send_id"], "process died")   # 'the process dies': its worker and its place in the queue are gone, the files stay
new = voicesend.VoiceSend(stt, app._hold_slot, app._release_slot, app._drop_slot, lambda sid: app.send_status(sid)[1], store_dir=vdir, sleep=lambda s: time.sleep(0.01))
check("7 the fresh process resumes exactly that job", new.resume() == 1 and "clip-0007-kkkk" in new.jobs)
check("7 it is delivered ONCE with the whole text; the persisted audio moves to the archive", wait(lambda: sent_texts() == ["start saved spoken after restart"]) and wait(lambda: os.path.exists(os.path.join(vdir, "archive", "clip-0007-kkkk", "p1.bin"))) and not os.path.exists(os.path.join(vdir, "clip-0007-kkkk")), order)
dead.set(); time.sleep(0.4)
check("7 still exactly one send after the dead worker wakes up", len(order) == 1, order)
# 8 a NON-browser caller (human=False, no device): the slot is not a human send, nothing crashes, the sender is the harness
order.clear(); froms.clear()
code, res = app.voice_send({"clip": "clip-0008-llll", "name": "a", "text": "", "parts": [part(0, "from a service")]}, False, None)
check("8 non-browser voice-send is accepted", code == 202, (code, res))
check("8 ... it is delivered once, as the harness sender, with no crash", wait(lambda: sent_texts() == ["from a service"]) and froms == ["cct-harness-system"] and wait(lambda: app.VOICESEND.status("clip-0008-llll")[1].get("delivery", {}).get("result", {}).get("ok")), (order, froms, app.VOICESEND.status("clip-0008-llll")))

# 9 the voice job's final state FOLLOWS the delivery: a failed delivery -> failed + error + retry (text kept), never 'sent'; the retry delivers once
order.clear(); sendrc["rc"] = 1
vs("clip-0009-mmmm", [part(0, "important words")])
check("9 delivery failed -> the job reads FAILED with an error and a retry", wait(lambda: state("clip-0009-mmmm") == "failed"), app.VOICESEND.status("clip-0009-mmmm"))
st = app.VOICESEND.status("clip-0009-mmmm")[1]
check("9 ... ok false, error text, retry offered, never state 'sent'", st.get("ok") is False and st.get("error") and st.get("retry") is True, st)
sendrc["rc"] = 0; n0 = len(order)
code, res = vs("clip-0009-mmmm", [], retry=True)
check("9 retry re-sends the kept text", code == 202 and wait(lambda: sent_texts()[n0:] == ["important words"]), order)
check("9 ... and the job is then sent + delivered, exactly one more send", wait(lambda: state("clip-0009-mmmm") == "sent" and app.VOICESEND.status("clip-0009-mmmm")[1].get("delivery", {}).get("result", {}).get("ok")) and len(order) == n0 + 1, order)
code, res = vs("clip-0009-mmmm", [], retry=True); time.sleep(0.3)
check("9 retry of an already delivered clip does nothing", len(order) == n0 + 1, order)

# 10 ONE request per recording: all the files of a recording go to the transcriber together, in order (the speech service joins and cuts them itself)
order.clear(); calls.clear()
vs("clip-0010-nnnn", [part(2, "c"), part(0, "a"), part(1, "b")], text="typed")
check("10 three audio files -> ONE transcriber call with all of them in recorded order, one send", wait(lambda: sent_texts() == ["typed a b c"]) and calls == ["a b c"], (order, calls))

# 11 review: true = transcribe only: nothing is sent, no place in the agent's queue is held, the job ends 'done' with the text for the message box
order.clear(); calls.clear()
code, res = vs("clip-0011-oooo", [part(0, "check me"), part(1, "first")], review=True)
check("11 review job accepted", code == 202 and res.get("review") is True and res.get("send_id") is None, (code, res))
check("11 ... it ends 'done' with the text, and NOTHING is sent", wait(lambda: state("clip-0011-oooo") == "done") and app.VOICESEND.status("clip-0011-oooo")[1].get("text") == "check me first" and time.sleep(0.3) is None and order == [], (app.VOICESEND.status("clip-0011-oooo"), order))
check("11 a review job without audio is refused", vs("clip-0011-pppp", [], text="only text", review=True)[0] == 400)

# 12 a PARTIAL transcript (the service could only do the first part) is a failure: nothing is sent, the audio is kept, what it has is shown, the retry sends the whole text once
order.clear(); mode["m"] = "partial"
vs("clip-0021-qqqq", [part(0, "begin middle end")], text="typed")
check("12 partial -> failed, nothing sent", wait(lambda: state("clip-0021-qqqq") == "failed") and order == [], (app.VOICESEND.status("clip-0021-qqqq"), order))
st = app.VOICESEND.status("clip-0021-qqqq")[1]
check("12 ... the error says how far it got and the text so far is there to show", "only the first 14 s" in (st.get("error") or "") and st.get("partial_text") == "typed begin" and st.get("retry") is True, st)
mode["m"] = "ok"
code, res = vs("clip-0021-qqqq", [], retry=True)
check("12 retry: the whole note goes out once", code == 202 and wait(lambda: sent_texts() == ["typed begin middle end"]) and time.sleep(0.3) is None and len(order) == 1, order)
# 14 transcribed once (USER 12-24): a part with its live text is not transcribed again; its audio still goes to the voice bubble, with the page's length
order.clear(); calls.clear(); kept = []
keep0 = app.VOICESEND.keep
app.VOICESEND.keep = lambda name, clip, parts, dur, text: kept.append((parts, dur, text))
both = lambda seq, heard, words: {**part(seq, words), "text": heard}
vs("clip-0014-tttt", [both(0, "live one", "aud1"), both(1, "live two", "aud2"), part(2, "tail")], dur=21.5)
check("14 only the part without text is transcribed; live text + the rest goes out once", wait(lambda: sent_texts() == ["live one live two tail"]) and calls == ["tail"], (order, calls))
check("14 ... every file of the audio is kept, with the recording's length", wait(lambda: len(kept) == 1) and [p[0] for p in kept[0][0]] == [b"aud1", b"aud2", b"tail"] and kept[0][1] == 21.5, kept)
order.clear(); calls.clear(); kept.clear()
vs("clip-0014-uuuu", [both(0, "all heard", "aud1")], dur="soon")
check("14 everything heard -> the transcriber is not called at all; a length that is no number counts as 0", wait(lambda: sent_texts() == ["all heard"]) and wait(lambda: len(kept) == 1) and calls == [] and kept[0][1] == 0.0, (order, calls, kept))
app.VOICESEND.keep = keep0
# 15 ... and after a dash restart the audio of a part with text is still there for the bubble
order.clear(); calls.clear(); kept.clear(); dead.clear()
old = voicesend.VoiceSend(stt_dead, app._hold_slot, app._release_slot, app._drop_slot, lambda sid: app.send_status(sid)[1], store_dir=vdir, sleep=lambda s: time.sleep(0.01))
c, r = old.submit({"clip": "clip-0015-vvvv", "name": "a", "text": "", "dur": 9, "parts": [both(0, "heard before", "aud1"), part(1, "tail")]}, "a", True, DEV, None, DEV["sender"])
time.sleep(0.3); old.dir = None; app._drop_slot(r["send_id"], "process died")
new = voicesend.VoiceSend(stt, app._hold_slot, app._release_slot, app._drop_slot, lambda sid: app.send_status(sid)[1], store_dir=vdir, sleep=lambda s: time.sleep(0.01), keep=lambda name, clip, parts, dur, text: kept.append((parts, dur, text)))
check("15 resumed: the live text is used, the tail is transcribed, both files are kept", new.resume() == 1 and wait(lambda: sent_texts() == ["heard before tail"]) and wait(lambda: len(kept) == 1) and calls == ["tail"] and [p[0] for p in kept[0][0]] == [b"aud1", b"tail"] and kept[0][1] == 9.0, (order, calls, kept))
dead.set(); time.sleep(0.3)

# 16 a ~150 s note whose transcription takes ~30 s (the job's clock is a fake): it is waited for and the whole text goes out
order.clear(); real_time = voicesend.time; now = [1000.0]
voicesend.time = types.SimpleNamespace(time=lambda: now[0], sleep=real_time.sleep)
def stt_slow(data, mime, chunk=False, preview=False):
    now[0] += 30
    return 200, {"ok": True, "text": "word " * 358 + "end", "audio_s": 149.3}
app.VOICESEND.transcribe = stt_slow
vs("clip-0016-wwww", [part(n, "x") for n in range(15)])
check("16 the ~1795 char text of a 150 s note arrives whole", wait(lambda: len(order) == 1) and order[0][1] == "word " * 358 + "end", [len(t) for t in sent_texts()])
app.VOICESEND.transcribe = stt; voicesend.time = real_time
max0 = voicesend.MAX_AUDIO_B64; voicesend.MAX_AUDIO_B64 = 8
check("16 over the size cap (audio counts also when a part has its text) -> 413 with a plain error, nothing cut, nothing queued", vs("clip-0016-yyyy", [{**part(0, "a long recording"), "text": "live"}])[0] == 413 and "clip-0016-yyyy" not in app.VOICESEND.jobs)
voicesend.MAX_AUDIO_B64 = max0
# 17 transcribed, then the queue place is gone: the failed job still shows the text
app.VOICESEND.release, release0 = (lambda sid, text: (_ for _ in ()).throw(RuntimeError("the queue slot is gone"))), app.VOICESEND.release
vs("clip-0017-xxxx", [part(0, "kept text")])
check("17 the job failed but carries the text", wait(lambda: state("clip-0017-xxxx") == "failed") and app.VOICESEND.status("clip-0017-xxxx")[1].get("text") == "kept text", app.VOICESEND.status("clip-0017-xxxx"))
app.VOICESEND.release = release0

sys.exit(1 if bad else 0)
