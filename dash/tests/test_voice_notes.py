#!/usr/bin/env python3
"""Voice notes in the chat history (USER 12-06: 'show up in the chat history like WhatsApp, with a little play button, and below it the text'). Server side, no browser:
 * voicenotes.VoiceNotes keeps a sent note's audio (0700 dir, 0600 files), survives a restart, and never deletes
 * annotate(): the chat row with the note's text gets `voice` {clip, dur, n, size}; other rows, other agents and old rows without audio stay as they are; rows are never changed in place
 * the same sentence twice = two notes, each row gets its own (nearest in time); a note is never given to two rows
 * 'review before send': the note waits without text; /api/send {"voice": [clips]} links it to the text that was really sent (edited or not); several notes in one message = one bubble
 * VoiceSend hands the audio to the keep hook BEFORE the text is released, with the service's duration; a failing hook never costs the message
 * the dash route GET /api/voice-note serves a part only with the page's token."""
import _bootstrap  # isolate the host profile/DB before importing the app
import base64, json, os, stat, sys, tempfile, threading, time, urllib.request, urllib.error
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
TMP = tempfile.mkdtemp(prefix="vn-")
os.environ["CCT_DASH_VOICE_NOTES_DIR"] = os.path.join(TMP, "app-notes")
import voicenotes, voicesend
bad = 0
def check(label, ok, extra=""):
    global bad
    ok = bool(ok); bad += not ok
    print(("ok   " if ok else "FAIL ") + label, "" if ok else repr(extra)[:400])
D = os.path.join(TMP, "notes")
N = voicenotes.VoiceNotes(D)
T0 = 1_800_000_000.0
iso = lambda t: time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(t)) + ".000Z"
def row(i, role, text, t, **k): return {"id": f"r{i}", "ts": iso(t), "role": role, "text": text, **k}

# ---- 1 keep
m = N.keep("alpha", "clipaaaa0001", [(b"AAAA" * 100, "audio/webm;codecs=opus"), (b"BB" * 50, "audio/webm")], 12.34, "Please  check the build\nand tell me.", now=T0)
d = os.path.join(D, "clipaaaa0001")
check("1 a note is stored: its files as they came, a meta row with duration and size", m and m["dur"] == 12.3 and m["size"] == 500 and [p["size"] for p in m["parts"]] == [400, 100] and m["parts"][0]["mime"] == "audio/webm"
      and open(os.path.join(d, "p0.bin"), "rb").read() == b"AAAA" * 100 and open(os.path.join(d, "p1.bin"), "rb").read() == b"BB" * 50, m)
modes = [stat.S_IMODE(os.stat(x).st_mode) for x in (D, d, os.path.join(d, "p0.bin"), os.path.join(d, "meta.json"))]
check("1 private: directories 0700, files 0600", modes == [0o700, 0o700, 0o600, 0o600], [oct(x) for x in modes])
check("1 the same clip again changes nothing (a retried send)", N.keep("alpha", "clipaaaa0001", [(b"zz", "audio/webm")], 1, "other", now=T0 + 5)["size"] == 500 and len(os.listdir(d)) == 3, os.listdir(d))
check("1 refused: a bad clip id, no audio, a part that is not audio", N.keep("alpha", "../x", [(b"a", "audio/webm")]) is None and N.keep("alpha", "clipaaaa0009", []) is None
      and N.keep("alpha", "clipaaaa0008", [(b"a", "text/html")]) is None and not os.path.exists(os.path.join(TMP, "x")), "")

# ---- 2 annotate
items = [row(1, "assistant", "Please check the build and tell me.", T0 + 1), row(2, "user", "an older message without audio", T0 - 500),
         row(3, "peer", "Please check the build and tell me.", T0 + 3, who="user", human_cli=True, human_sure=True), row(4, "peer", "Please check the build and tell me.", T0 + 4, who="beta-dev", human_cli=False)]
out = N.annotate("alpha", items)
check("2 the human row with the note's text (white space ignored) gets the bubble; the agent's own words, another agent's message and an old row do not",
      [bool(x.get("voice")) for x in out] == [False, False, True, False] and out[2]["voice"] == {"clip": "clipaaaa0001", "dur": 12.3, "n": 2, "size": 500, "sizes": [400, 100]}, out)
check("2 rows are never changed in place (the dash caches them) and untouched rows are the same objects", "voice" not in items[2] and out[0] is items[0] and out[1] is items[1], "")
check("2 another agent's chat with the same text: no bubble", not any(x.get("voice") for x in N.annotate("beta", items)), "")
check("2 a typed 'user' row matches too; a row far away in time (the same sentence next week) does not", N.annotate("alpha", [row(5, "user", "Please check the build and tell me.", T0 + 2)])[0].get("voice")
      and not N.annotate("alpha", [row(6, "user", "Please check the build and tell me.", T0 + 8 * 86400)])[0].get("voice"), "")
long = "word " * 3000
N.keep("alpha", "cliplong0001", [(b"L" * 10, "audio/mp4")], 600, long, now=T0 + 10)
check("2 a long message (the chat cuts it) still finds its note: the first 200 characters decide", N.annotate("alpha", [row(7, "user", long[:9000] + " … (cut)", T0 + 11)])[0].get("voice", {}).get("clip") == "cliplong0001", "")
N.keep("alpha", "clipyes00001", [(b"1", "audio/webm")], 1, "yes", now=T0 + 100); N.keep("alpha", "clipyes00002", [(b"22", "audio/webm")], 1, "yes", now=T0 + 200)
out = N.annotate("alpha", [row(8, "user", "yes", T0 + 101), row(9, "user", "yes", T0 + 201), row(10, "user", "yes", T0 + 202)])
check("2 the same sentence twice: each row gets ITS note (nearest in time), and a note is never given to two rows", [x.get("voice", {}).get("clip") for x in out] == ["clipyes00001", "clipyes00002", None], out)
check("2 no rows, no notes: nothing happens", N.annotate("alpha", []) == [] and voicenotes.VoiceNotes(None).annotate("alpha", items) is items and voicenotes.VoiceNotes(None).keep("a", "clipaaaa0001", [(b"a", "audio/webm")]) is None, "")

# ---- 3 review before send
N.keep("alpha", "cliprev00001", [(b"R1", "audio/webm")], 4, None, now=T0 + 300); N.keep("alpha", "cliprev00002", [(b"R2a", "audio/webm"), (b"R2b", "audio/webm")], 6, None, now=T0 + 310)
check("3 a reviewed note waits without text: no row can match it yet", not any(x.get("voice") for x in N.annotate("alpha", [row(11, "user", "", T0 + 301), row(12, "user", "None", T0 + 301)])), "")
check("3 /api/send names the notes: linked to the text that was really sent", N.sent("alpha", ["cliprev00001", "cliprev00002", "nope", "cliprev00001"], "the edited text I sent", now=T0 + 400) is True, "")
v = N.annotate("alpha", [row(13, "user", "the edited text I sent", T0 + 401)])[0].get("voice")
check("3 two notes dictated into one message play as ONE bubble: the parts in order, the durations added", v == {"clip": "cliprev00001", "dur": 10.0, "n": 3, "size": 8, "sizes": [2, 3, 3]}, v)
check("3 ... and its files are read across both notes", [N.read("cliprev00001", i) for i in range(4)] == [(b"R1", "audio/webm"), (b"R2a", "audio/webm"), (b"R2b", "audio/webm"), None], "")
check("3 refused: another agent's note, a note that already has its message, an empty text", not N.sent("beta", ["cliprev00001"], "x") and not N.sent("alpha", ["cliprev00001"], "again") and not N.sent("alpha", ["clipyes00001"], "z")
      and not N.sent("alpha", "cliprev00002", "second") and N.keep("alpha", "cliprev00003", [(b"x", "audio/webm")], 1, None) and not N.sent("alpha", ["cliprev00003"], "  "), "")
check("3 read: an unknown clip, a bad part", N.read("nope", 0) is None and N.read("clipaaaa0001", 2) is None and N.read("clipaaaa0001", -1) is None and N.read("clipaaaa0001", "0") is None and N.read("clipaaaa0001", 1) == (b"BB" * 50, "audio/webm"), "")

# ---- 4 a restart: everything is still there, nothing was deleted
N2 = voicenotes.VoiceNotes(D)
check("4 after a restart the bubbles are back (read from disk)", N2.annotate("alpha", [row(13, "user", "the edited text I sent", T0 + 401)])[0].get("voice") == v and N2.read("clipaaaa0001", 0)[0] == b"AAAA" * 100, "")
open(os.path.join(D, "clipaaaa0001", "meta.json"), "a").close(); os.makedirs(os.path.join(D, "junk")); open(os.path.join(D, "junk", "meta.json"), "w").write("{broken")
check("4 a broken or foreign directory is skipped, not fatal", len(voicenotes.VoiceNotes(D).annotate("alpha", items)) == 4, "")
check("4 the module has no way to delete a note", not any(w in open(os.path.join(HERE, "voicenotes.py")).read() for w in ("rmtree", "os.remove", "os.unlink", "rmdir")), "")

# ---- 5 VoiceSend -> the keep hook
ev = []
def stt(data, mime, chunk=False, preview=False):
    ev.append(("stt", len(data))); return 200, {"ok": True, "text": " ".join(base64.b64decode(x).decode() for x in data), "audio_s": 7.5, "pieces": 1}
def keep(name, clip, parts, dur, text): ev.append(("keep", name, clip, parts, dur, text))
def release(sid, text): ev.append(("release", sid, text))
b64 = lambda t: base64.b64encode(t.encode()).decode()
def mk(k): return voicesend.VoiceSend(stt, lambda *a: (202, {"send_id": "s1"}), release, lambda *a: ev.append(("drop",) + a), lambda sid: None, keep=k)
def run(vs, req):
    ev.clear(); code, v = vs.submit(req, "alpha", True, None); end = time.time() + 5
    while time.time() < end and vs.status(req["clip"])[1].get("state") == "transcribing": time.sleep(0.01)
    return vs.status(req["clip"])[1]
v = run(mk(keep), {"clip": "clipsend0001", "name": "alpha", "text": "typed first", "parts": [{"seq": 1, "data": b64("two"), "mime": "audio/mp4"}, {"seq": 0, "data": b64("one"), "mime": "audio/mp4"}]})
check("5 stop = send: the audio goes to the store BEFORE the text is released, with the files in order, the service's duration and exactly the text that is sent",
      v["state"] == "sent" and [e[0] for e in ev] == ["stt", "keep", "release"] and ev[1][1:] == ("alpha", "clipsend0001", [(b"one", "audio/mp4"), (b"two", "audio/mp4")], 7.5, "typed first one two") and ev[2][2] == "typed first one two", ev)
v = run(mk(keep), {"clip": "clipsend0002", "name": "alpha", "review": True, "parts": [{"seq": 0, "data": b64("hello"), "mime": "audio/webm"}]})
check("5 review before send: kept WITHOUT text (the page links it when the text is sent), nothing released", v["state"] == "done" and [e[0] for e in ev] == ["stt", "keep"] and ev[1][5] is None and ev[1][3] == [(b"hello", "audio/webm")], ev)
def boom(*a): raise OSError("disk full")
v = run(mk(boom), {"clip": "clipsend0003", "name": "alpha", "parts": [{"seq": 0, "data": b64("still sent"), "mime": "audio/webm"}]})
check("5 a store that fails never costs the message", v["state"] == "sent" and ev[-1] == ("release", "s1", "still sent"), (v, ev))
v = run(mk(None), {"clip": "clipsend0004", "name": "alpha", "parts": [{"seq": 0, "data": b64("no hook"), "mime": "audio/webm"}]})
check("5 no hook (an old wiring): as before", v["state"] == "sent" and [e[0] for e in ev] == ["stt", "release"], ev)
def stt_fail(data, mime, chunk=False, preview=False): return 502, {"ok": False, "error": "broken"}
vs = voicesend.VoiceSend(stt_fail, lambda *a: (202, {"send_id": "s1"}), release, lambda *a: None, lambda sid: None, keep=keep)
v = run(vs, {"clip": "clipsend0005", "name": "alpha", "parts": [{"seq": 0, "data": b64("x"), "mime": "audio/webm"}]})
check("5 a failed transcription keeps nothing in the chat store (the note was not sent; its audio stays with the job for a retry)", v["state"] == "failed" and not any(e[0] == "keep" for e in ev), ev)

# ---- 6 the dash: wiring and the route
os.environ["CCT_DASH_SENDQ"] = os.path.join(TMP, "sendq.json")
import app, http.server
check("6 the dash keeps notes through VoiceSend and stores them in its own private directory", app.VOICESEND.keep == app.VNOTES.keep and app.VNOTES.dir == os.environ["CCT_DASH_VOICE_NOTES_DIR"], app.VNOTES.dir)
app.VNOTES.keep("alpha", "clipdash0001", [(b"RIFFdata", "audio/wav")], 3, "spoken text", now=T0)
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start(); U = f"http://127.0.0.1:{srv.server_address[1]}"
def get(path, tok=None):
    rq = urllib.request.Request(U + path, headers={"X-Dash": tok} if tok else {})
    try:
        with urllib.request.urlopen(rq, timeout=10) as r: return r.status, r.headers.get("Content-Type"), r.read()
    except urllib.error.HTTPError as e: return e.code, e.headers.get("Content-Type"), e.read()
c, ct, body = get("/api/voice-note?clip=clipdash0001&part=0", app.DASH_TOKEN)
check("6 GET /api/voice-note with the page's token: the file, with its audio type", c == 200 and ct == "audio/wav" and body == b"RIFFdata", (c, ct, body[:40]))
check("6 without the token, or with a wrong one: refused (a bare link does not play)", get("/api/voice-note?clip=clipdash0001&part=0")[0] == 403 and get("/api/voice-note?clip=clipdash0001&part=0", "x" * 32)[0] == 403, "")
check("6 an unknown clip, a part that does not exist, a bad part: 404", [get(p, app.DASH_TOKEN)[0] for p in ("/api/voice-note?clip=nope&part=0", "/api/voice-note?clip=clipdash0001&part=1", "/api/voice-note?clip=clipdash0001&part=x", "/api/voice-note")] == [404] * 4, "")
# the chat route marks the row; /api/send links a reviewed note
ROWS = [row(1, "user", "spoken text", T0 + 2), row(2, "assistant", "ok", T0 + 3), row(3, "user", "reviewed and sent", time.time() + 2)]   # the link is stamped with the real send time
app.chat_payload = lambda name, view="", since="", anchor=None, limit=0: (200, {"name": name, "source": "transcript", "items": ROWS, "token": "t"}) if name == "alpha" else (200, {"name": name, "source": "transcript", "unchanged": True, "token": "t"})
c, ct, body = get("/api/chat?name=alpha"); got = json.loads(body)["items"] if c == 200 else []
check("6 GET /api/chat: the row of a kept note carries `voice`, the others do not, and the cached rows are untouched", c == 200 and [bool(x.get("voice")) for x in got] == [True, False, False] and got[0]["voice"]["clip"] == "clipdash0001"
      and got[0]["voice"]["dur"] == 3.0 and "voice" not in ROWS[0], got)
check("6 GET /api/chat with nothing new (no rows in the answer) passes through", json.loads(get("/api/chat?name=beta")[2]).get("unchanged") is True, "")
app.VNOTES.keep("alpha", "clipdash0002", [(b"RIFFmore", "audio/wav")], 5, None, now=T0 + 40)
SM = []
app.send_message = lambda name, text, now=False, human=False, park=False, asyncmode=False, device=None, verb=None: (SM.append((name, text)) or ((202, {"ok": True, "pending": True, "send_id": "x"}) if text != "refuse me" else (409, {"ok": False, "error": "no"})))
def post(path, obj):
    rq = urllib.request.Request(U + path, data=json.dumps(obj).encode(), method="POST", headers={"X-Dash": app.DASH_TOKEN, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(rq, timeout=10) as r: return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e: return e.code, json.loads(e.read() or b"{}")
c1, _ = post("/api/send", {"name": "alpha", "text": "refuse me", "voice": ["clipdash0002"]})
check("6 POST /api/send that is refused links nothing", c1 == 409 and not json.loads(get("/api/chat?name=alpha")[2])["items"][2].get("voice"), c1)
c2, r2 = post("/api/send", {"name": "alpha", "text": "reviewed and sent", "voice": ["clipdash0002"]})
got = json.loads(get("/api/chat?name=alpha")[2])["items"]
check("6 POST /api/send {voice: [clip]} (review before send): the message is sent as always and its chat row now has the bubble", c2 == 202 and SM[-1] == ("alpha", "reviewed and sent") and got[2].get("voice", {}).get("clip") == "clipdash0002" and got[2]["voice"]["dur"] == 5.0, (c2, r2, got[2]))
c3, _ = post("/api/send", {"name": "alpha", "text": "typed", "voice": "garbage"}); c4, _ = post("/api/send", {"name": "alpha", "text": "typed", "voice": {"a": 1}})
check("6 a send with a junk `voice` field is still sent", c3 == 202 and c4 == 202, (c3, c4))
check("6 /api/voice (the status route next to it) still answers", get("/api/voice")[0] == 200 and b"enabled" in get("/api/voice")[2], get("/api/voice"))
srv.shutdown()
print("FAILED" if bad else "all ok"); sys.exit(1 if bad else 0)
