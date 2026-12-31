#!/usr/bin/env python3
"""USER hard rule: the dash never deletes what a person said or the history of it. What leaves a live file is archived, numbered or moved aside. One block per former
delete site (the send queue's in-flight text, failed sends, uploads and the send queue's restart are also in their own files)."""
import _bootstrap  # noqa: F401  isolate the host profile/DB before importing the app
import base64, glob, json, os, sys, tempfile, threading, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app
import voicesend
from srv import common, inbox, journal

bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:96} -> {got!r}"[:240] + ("" if ok else f"   expected {want!r}"))
T = tempfile.mkdtemp()
p = lambda *a: os.path.join(T, *a)
def put(path, text):
    with open(path, "w") as fh: fh.write(text)
def get(path):
    with open(path) as fh: return fh.read()
def rows(path): return [json.loads(x) for x in get(path).splitlines()]

# the helpers
common.keep_rows(p("h"), [])
check("nothing to keep writes nothing", os.path.exists(p("h.archive")), False)
common.keep_rows(p("h"), [{"a": 1}, b"raw line", b"ended\n"])
check("dicts and raw lines are appended, one per line, 0600", (get(p("h.archive")), os.stat(p("h.archive")).st_mode & 0o777), ('{"a": 1}\nraw line\nended\n', 0o600))
for gen in ("one", "two", "three", "four"):
    put(p("log"), gen); common.rotate_keep(p("log"), 1)
put(p("log"), "x"); common.rotate_keep(p("log"), 1)   # small: stays
check("every rotated generation stays; .1 is the newest of them", [get(p("log" + s)) for s in (".1", ".2", ".3", ".4", "")], ["four", "one", "two", "three", "x"])
check("a missing store reads as empty", common.read_store(p("nope")), {})
os.mkdir(p("dir"))
check("a store that cannot be read is Unread", isinstance(common.read_store(p("dir")), common.Unread))
put(p("torn"), '{"a":'); put(p("list"), "[1]")
check("a torn store and a non-object are moved aside, not overwritten", (common.read_store(p("torn")), common.read_store(p("list")), get(p("torn.unreadable.1")), get(p("list.unreadable.1"))), ({}, {}, '{"a":', "[1]"))
check("moving aside a file that is not there says so", common.move_aside(p("nope")), False)

# the Inbox store: a failed read never becomes a write, an old version is kept, old answers are archived
inbox.ANS_FILE, inbox.SAVED_FILE = p("answers.json"), p("saved.json")
put(inbox.ANS_FILE, json.dumps({"q": {"at": 1}}))
check("a v1 answers file is kept aside", (inbox.load_inbox_store(), os.path.exists(inbox.ANS_FILE + ".unreadable.1")), ({}, True))
put(inbox.SAVED_FILE, json.dumps({"v": 0}))
check("a saved file of another version is kept aside", (inbox.load_saved(), os.path.exists(inbox.SAVED_FILE + ".unreadable.1")), ({}, True))
os.mkdir(inbox.ANS_FILE)
unread = inbox.load_inbox_store(); unread["new"] = {}; inbox.save_inbox_store(unread)
check("an unreadable store is shown empty and never written back", (os.path.isdir(inbox.ANS_FILE), glob.glob(inbox.ANS_FILE + ".*")), (True, [inbox.ANS_FILE + ".unreadable.1"]))
check("... and nothing is saved from it", inbox.set_saved("save", "r1")[0], 503)
os.rmdir(inbox.ANS_FILE); os.mkdir(inbox.SAVED_FILE)
check("an unreadable saved file: nothing is changed", (inbox.set_saved("unsave", "r1")[0], isinstance(inbox.load_saved(), common.Unread)), (503, True))
os.rmdir(inbox.SAVED_FILE)
inbox.save_inbox_store({"r1": {"kind": "review", "text": "look"}})
check("save then forget a review item", (inbox.set_saved("save", "r1")[0], inbox.set_saved("unsave", "r1")[0], inbox.set_saved("unsave", "r1")[0]), (200, 200, 404))
check("the forgotten copy is in the archive", rows(inbox.SAVED_FILE + ".archive")[0]["text"], "look")
now = time.time()
old = lambda: {"q1": {"status": "answered", "answer": "no, Monday", "answered_at": now - 31 * 86400, "present": False}}
store = old(); inbox.inbox_sync(store, {}, now)
check("an answer older than 30 days leaves the live store into the archive", ("q1" in store, rows(inbox.ANS_FILE + ".archive")[0]["answer"]), (False, "no, Monday"))
os.remove(inbox.ANS_FILE + ".archive"); os.mkdir(inbox.ANS_FILE + ".archive")
store = old(); inbox.inbox_sync(store, {}, now)
check("if the archive cannot be written the answer stays in the store", "q1" in store)

# fleet-row answers: a replaced one and the ones whose row left the report are archived
app.ACT_FILE = p("acts.json")
REP = {"needs_human": [{"item": "ship?"}], "roadmap": [], "lanes": []}
app.fleet_reports = lambda now: {"f": REP}
app._row_owner = lambda *a, **k: ("agent", "")
app.send_message = lambda *a, **k: (200, {"ok": True})
put(app.ACT_FILE, json.dumps({"f": {"needs|gone": {"answer": "old row"}, "needs|ship?": {"answer": "first"}}}))
req = {"fleet": "f", "kind": "needs", "item": "ship?", "action": "reply", "answer": "second"}
app.report_item_action(req, True, None)
check("the live file holds the new answer only", [(k, v["answer"]) for k, v in app.load_acts()["f"].items()], [("needs|ship?", "second")])
check("the removed and the replaced answer are archived", sorted(r["answer"] for r in rows(app.ACT_FILE + ".archive")), ["first", "old row"])
app.report_item_action(dict(req, answer="third"), True, None)
check("a later answer archives the one before", rows(app.ACT_FILE + ".archive")[-1]["answer"], "second")
os.remove(app.ACT_FILE); os.mkdir(app.ACT_FILE)
check("an unreadable marker file is left alone", (app.report_item_action(req, True, None)[0], os.path.isdir(app.ACT_FILE)), (200, True))

# roadmap journal and report snapshots
journal.JOURNAL_MAX_LINES, journal.JOURNAL_KEEP_LINES = 4, 2
put(p("fl.jsonl"), "".join(f"{i}\n" for i in range(5)))
journal._jrotate(p("fl.jsonl"))
check("a journal past its cap: the older lines are archived", (get(p("fl.jsonl")), get(p("fl.jsonl.archive"))), ("3\n4\n", "0\n1\n2\n"))
journal.SNAP_ON, journal.SNAP_DIR, journal.SNAP_MAX_BYTES = True, p("snap"), 1
for n in range(3):
    journal.snapshot_update("zz", {"cooking": str(n), "ts": n})
check("a second snapshot rotation keeps the first generation", sorted(os.listdir(p("snap"))), ["zz.jsonl", "zz.jsonl.1", "zz.jsonl.2"])

# send log
app.SENDLOG, app.SENDLOG_MAX = p("sends.jsonl"), 1
for n in range(4):
    app._sendlog({"name": f"a{n}"})
check("every generation of the send log is there", sorted(r["name"] for f in glob.glob(p("sends.jsonl*")) for r in rows(f)), ["a0", "a1", "a2", "a3"])

# failed sends
app.FAILED_SENDS = p("failed.jsonl")
put(app.FAILED_SENDS, '{"id":"ok","ts":%d,"text":"kept"}\n\n[1]\n{"torn\n' % int(time.time()))
app.fs_update()
check("one bad line no longer empties the file: it is archived, the good record stays", ([r["id"] for r in app._fs_read()], get(app.FAILED_SENDS + ".archive")), (["ok"], '[1]\n{"torn\n'))
app.FAILED_SENDS = p("failed-dir"); os.mkdir(app.FAILED_SENDS)
check("an unreadable store: a new message still lands in the archive", (app.fs_update(add={"id": "n", "text": "new"}), app._fs_read(), rows(app.FAILED_SENDS + ".archive")[0]["text"], app.fs_update()), ([], [], "new", []))
os.remove(app.FAILED_SENDS + ".archive"); os.mkdir(app.FAILED_SENDS + ".archive")
check("... and with the archive unwritable too it does not raise", app.fs_update(add={"id": "n"}), [])

# send queue: a file this process cannot use is kept
app.SENDQ_ON, app.SENDQ_FILE = True, p("sendq.json")
check("no queue file", app._sendq_resume(), 0)
for body in ("not json", '{"a": 1}'):
    put(app.SENDQ_FILE, body); app._sendq_resume()
check("a torn or odd queue file is moved aside, never overwritten", [get(app.SENDQ_FILE + f".unreadable.{n}") for n in (1, 2)], ["not json", '{"a": 1}'])
put(app.SENDQ_FILE, json.dumps([{"name": "a", "text": "a nudge", "state": "sending", "human": False}]))
app.SENDLOG_MAX = 10**6; app._sendq_resume()
check("an automated send in flight is logged without its text", "a nudge" in get(app.SENDLOG), False)

# the send log cannot be written: the queue file holds the only copy of the message that was mid-delivery, so it is kept
logged = []
real_record, real_start = app.dasherr.record, app._sendq_start
app.dasherr.record = lambda src, msg, detail="", **k: logged.append(msg)
app._sendq_start = lambda name: None
INFLIGHT = [{"id": "i1", "name": "a", "text": "do not deploy", "human": True, "state": "sending"}, {"id": "i2", "name": "a", "text": "next", "human": True, "state": "queued"}]
def queue_file(name, jobs=INFLIGHT):
    app.SENDQ_FILE = p(name); app._SENDJOBS.clear(); app._SENDQ.clear()
    put(app.SENDQ_FILE, json.dumps(jobs))
app.SENDLOG = p("log-is-a-dir"); os.mkdir(app.SENDLOG)
queue_file("sq1")
check("unwritable send log: the waiting message is still re-queued", app._sendq_resume(), 1)
check("... and the in-flight text stays on disk, with an error line", ("do not deploy" in get(p("sq1.kept.1")), "send queue file set aside" in logged), (True, True))
real_link = os.link
def no_link(a, b): raise OSError("no hard links")
os.link = no_link
queue_file("sq2", INFLIGHT[:1]); app._sendq_resume()
os.link = real_link
check("without hard links the file is moved aside, never removed", ("do not deploy" in get(p("sq2.kept.1")), os.path.exists(p("sq2"))), (True, False))

# a failed read is tried again; only a lasting one sets the file aside, and says so
app.SENDLOG, app.SENDQ_READ_RETRY_S = p("sends2.jsonl"), (0, 0)
fails = [OSError(24, "Too many open files")]
def flaky(path, *a, **k):
    if path == app.SENDQ_FILE and fails:
        raise fails.pop()
    return open(path, *a, **k)
app.open = flaky
del logged[:]
queue_file("sq3")
check("one failed read: the waiting message is delivered, nothing set aside", (app._sendq_resume(), glob.glob(p("sq3.*")), logged), (1, [], []))
# a send that arrives while the read is being retried must not replace the file
def send_during_retry(path, *a, **k):
    if path == app.SENDQ_FILE and fails:
        raise fails.pop()
    if not sent_meanwhile:
        sent_meanwhile.append(app._enqueue_send("a", "new during the retry", False, True, False, None, "user@dash", None)[0])
    return open(path, *a, **k)
sent_meanwhile = []; fails.append(OSError(5, "Input/output error"))
queue_file("sq5", INFLIGHT[1:]); app.known_rows = lambda: {"a": {}}
app.open = send_during_retry
check("the send is accepted, the waiting message is still resumed", (app._sendq_resume(), sent_meanwhile), (1, [202]))
app.open = open
check("... and the file holds both", sorted(j["text"] for j in json.loads(get(app.SENDQ_FILE))), ["new during the retry", "next"])
app.SENDQ_FILE = p("sq4"); os.mkdir(app.SENDQ_FILE)
check("a read that keeps failing: set aside with an error line", (app._sendq_resume(), os.path.isdir(p("sq4.unreadable.1")), logged), (0, True, ["send queue file set aside"]))
app.open = open
app.SENDQ_FILE = p("gone"); del logged[:]
app._sendq_aside("nothing there")
check("a file that cannot be set aside is reported", logged, ["send queue file could NOT be set aside"])
app.dasherr.record, app._sendq_start = real_record, real_start

# voice jobs: nothing is removed
sent = []
def make(code, res, directory="voice"):
    return voicesend.VoiceSend(lambda d, m: (code, res), lambda *a: (202, {"send_id": "s1"}), lambda sid, text: sent.append(text), lambda sid, why: None, lambda sid: None, store_dir=p(directory) if directory else None)
def settle():
    [t.join(10) for t in threading.enumerate() if t.name.startswith("voicesend-")]
AUDIO = [{"seq": 0, "data": base64.b64encode(b"USER talking").decode(), "mime": "audio/webm"}]
def submit(vs, clip, **k):
    out = vs.submit({"clip": clip, "parts": AUDIO, **k}, "a", True, None); settle(); return out
vs = make(502, {"ok": False, "error": "transcriber is down"})
submit(vs, "failed-clip-1")
vs.jobs["failed-clip-1"]["t"] -= 3601
submit(vs, "other-clip-01")
check("an hour later another voice send forgets the failed job but not its audio", ("failed-clip-1" in vs.jobs, os.path.exists(p("voice", "failed-clip-1", "p0.bin"))), (False, True))
submit(vs, "failed-clip-1", text="typed")
check("the same clip posted again keeps the earlier folder aside", (os.path.exists(p("voice", "archive", "failed-clip-1", "p0.bin")), os.path.exists(p("voice", "failed-clip-1", "p0.bin"))), (True, True))
vs = make(200, {"ok": True, "text": "hello"})
submit(vs, "good-clip-001"); del vs.jobs["good-clip-001"]; submit(vs, "good-clip-001")
check("a sent job moves to the archive with its audio and text, never over an earlier one",
      [(json.loads(get(p("voice", "archive", n, "job.json")))["text"], os.path.exists(p("voice", "archive", n, "p0.bin"))) for n in ("good-clip-001", "good-clip-001.1")], [("hello", True)] * 2)
check("a restart does not send the archived ones again", make(200, {"ok": True, "text": "again"}).resume(), 0)
vs.jobs["good-clip-001"].update(state="transcribing"); vs._run(vs.jobs["good-clip-001"])   # the retry of a delivery that failed: only the send runs again
check("... its job record is archived too", os.path.exists(p("voice", "archive", "good-clip-001.2", "job.json")))
os.makedirs(p("v2")); put(p("v2", "archive"), "a file where the folder should be")
submit(make(200, {"ok": True, "text": "x"}, "v2"), "stuck-clip-01")
check("if the folder cannot move it stays, marked sent", json.loads(get(p("v2", "stuck-clip-01", "job.json")))["state"], "sent")
submit(make(200, {"ok": True, "text": "no disk"}, None), "memory-clip-1")
check("without a store dir there is nothing to move", sent[-1], "no disk")

sys.exit(1 if bad else 0)
