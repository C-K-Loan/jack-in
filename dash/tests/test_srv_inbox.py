#!/usr/bin/env python3
"""srv.inbox + srv.wake (dash refactor S6b): the branches the older inbox / answer / wake tests never reach. Run: python3 tests/test_srv_inbox.py"""
import _bootstrap  # noqa: F401  # isolate the host profile/DB before importing the app
import json, os, subprocess, sys, tempfile, time, types
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
tmp = tempfile.mkdtemp()
os.environ["CCT_DASH_ANSWERS"] = os.path.join(tmp, "ans.json")
os.environ["CCT_DASH_INBOX_ITEMS"] = os.path.join(tmp, "items")
os.environ["CCT_DASH_NUDGE_LOG"] = os.path.join(tmp, "nudges.jsonl")
os.environ["CCT_DASH_WAKE_LOG"] = os.path.join(tmp, "wakes.jsonl")
import app  # noqa: F401  (loads the facade the srv modules import through)
from srv import inbox, wake

bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want
    bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:80} -> {got!r}"[:220] + ("" if ok else f"   expected {want!r}"))

# ---- _row_user_texts: a list-content user row, an attachment that is not a queued command ----
check("a user row with a list of blocks gives the joined text blocks",
      inbox._row_user_texts({"type": "user", "message": {"content": [{"type": "text", "text": "a"}, {"type": "image"}, {"type": "text", "text": "b"}]}}), ["a\nb"])
check("a user row whose content is neither str nor list gives nothing", inbox._row_user_texts({"type": "user", "message": {"content": 5}}), [])
check("an assistant row gives nothing", inbox._row_user_texts({"type": "assistant"}), [])
check("an attachment that is not a queued_command gives nothing", inbox._row_user_texts({"type": "attachment", "attachment": {"type": "other"}}), [])

# ---- payload_in_transcript ----
check("a transcript that cannot be stat'ed has no hit", inbox.payload_in_transcript(os.path.join(tmp, "missing.jsonl"), "x", 0), None)
tr = os.path.join(tmp, "t.jsonl")
T0 = 1_800_000_000
def stamp(t): return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))
with open(tr, "w") as fh:
    fh.write("old partial line\n")
    fh.write(json.dumps({"timestamp": "garbage", "type": "user", "message": {"content": "[from s] nope"}}) + "\n")  # unparsable stamp: ignored
    fh.write(json.dumps({"timestamp": stamp(T0), "type": "user", "message": {"content": "hello"}}) + "\n")
    fh.write("[from s] this line is not json\n")  # carries the marker, cannot be parsed: skipped
    fh.write(json.dumps({"timestamp": stamp(T0 + 5), "type": "user", "message": {"content": "[from s] hi"}}) + "\n")
check("a row with an unparsable stamp and a non-json row are skipped; the real row is found",
      inbox.payload_in_transcript(tr, "[from s] hi", T0 - 5), T0 + 5)
big = os.path.join(tmp, "big.jsonl")
with open(big, "wb") as fh:
    fh.write((json.dumps({"timestamp": stamp(T0), "type": "user", "message": {"content": "x"}}) + "\n").encode())
    fh.truncate(17 * 1024 * 1024)  # bigger than every read window, and its first row is not older than t_from
check("a transcript larger than every window with no hit gives None", inbox.payload_in_transcript(big, "[from s] zz", T0 - 5), None)

# ---- verify_attempt: a continued session reads both transcripts; a failing read is a miss; the memo is bounded ----
real = (inbox.transcript_index_cached, inbox.terminal, inbox.payload_in_transcript)
inbox.transcript_index_cached = lambda: {"k": [os.path.join(tmp, "a.jsonl")], "k2": [os.path.join(tmp, "b.jsonl")]}
inbox.terminal = lambda key, idx: ("k2", None)
seen = []
def pit(q, exp, t_from, t_to=None):
    seen.append(os.path.basename(q))
    if q.endswith("a.jsonl"):
        raise OSError("gone")
    return None
inbox.payload_in_transcript = pit
inbox._VMEMO.clear()
inbox._VMEMO.update({i: False for i in range(600)})
att = {"key": "k", "host": "", "payload": "p", "senders": ["s"], "t0": T0, "rc": 0}
try:
    v = inbox.verify_attempt(att, T0 + 10)
    check("both transcripts of a continued session are read; an OSError is a miss", (seen, v["v"]), (["a.jsonl", "b.jsonl"], "pending"))
    check("the verify memo stays bounded", len(inbox._VMEMO) <= 600)
finally:
    inbox.transcript_index_cached, inbox.terminal, inbox.payload_in_transcript = real

# ---- close_engine_item(s) ----
real_cct, real_proof = inbox._cct, inbox._dash_proof
inbox._dash_proof = lambda: ""
def boom(args, timeout, stdin=None):
    raise OSError("no cct")
inbox._cct = boom
try:
    check("close_engine_item: an OSError is a transient failure", inbox.close_engine_item("i1"), False)
    inbox._cct = lambda args, timeout, stdin=None: types.SimpleNamespace(returncode=2, stdout="", stderr="poster host h is not configured")
    inbox.close_engine_items([("ghost", "a")])  # refused, and there is no such card to re-open
    check("a refusal for an item with no card re-opens nothing", inbox.load_inbox_store(), {})
    # only a person's close reaches the engine, with the one-time token on stdin and never in argv
    calls = []
    inbox._cct = lambda args, timeout, stdin=None: (calls.append((args, stdin)), types.SimpleNamespace(returncode=0, stdout="", stderr=""))[1]
    inbox._dash_proof = lambda: "tok"
    check("a person's close is proven to the engine", (inbox.close_engine_item("q-1", "yes"), calls), (True, [(["inbox", "done", "--dash-proof", "q-1", "--answer", "yes"], "tok")]))
    inbox._dash_proof = lambda: ""
    inbox.close_engine_item("q-2")
    check("no token to give: the engine decides on its own", calls[1:], [(["inbox", "done", "q-2"], None)])
    inbox.close_engine_items([("q-3", "forged")], human=False)
    check("a request from no browser never asks the engine to close", (len(calls), dict(inbox._CLOSE_PENDING)), (2, {}))
    inbox._cct = lambda args, timeout, stdin=None: types.SimpleNamespace(returncode=2, stdout="", stderr="cct inbox done: refused: only its poster or the human may close an item; x")
    check("the engine's owner refusal without a token is permanent", inbox.close_engine_item("q-4"), "refused")
    inbox._dash_proof = lambda: "tok"
    inbox.close_engine_items([("q-5", "yes")])
    check("with a token it is a lost token: retried, never a re-opened card", inbox._CLOSE_PENDING.pop("q-5", None), "yes")
finally:
    inbox._cct, inbox._dash_proof = real_cct, real_proof

# ---- live_items: a nudge without a key is not grouped ----
check("a nudge without a key makes no item", inbox.live_items({}, [{"epoch": 1_700_000_000, "ok": False}], 1_700_000_100), {})

# ---- inbox_sync / inbox_unpark ----
store = {"q1": {"kind": "q", "status": "open", "present": True, "name": "n"},
         "old": {"kind": "q", "status": "answered", "present": False, "resolved_at": 1}}
inbox.inbox_sync(store, {}, T0, polled_all=False)
check("a local record is left alone when not every source was polled", store["q1"]["present"], True)
check("a long-resolved record that is no longer asked is dropped", "old" in store, False)
st2 = {"p": {"parked": True, "name": "n"}}
check("unparking a record with no attempt just clears the flag", (inbox.inbox_unpark(st2, T0, lambda n: True), st2["p"]["parked"]), (True, False))

# ---- screen_content ----
txt = "\n".join([
    "plain one",
    "──────────────────────",
    "✻ Thinking… (1m 3s · ↓ 4k tokens",
    "thought for 4s)",
    "✻ Pondering… (2s)",
    "✻ Churned for 1m 37s · done",
    "jump to bottom",
    "──────────────────────",
    "❯ a draft",
    "──────────────────────",
    "a middle row",
    "❯ an echoed prompt",
    "✻ Waiting… (3s",
    "a long unrelated row that is not the tail of the spinner at all",
    "last",
])
check("screen_content drops chrome, spinner rows, the turn summary and the input box",
      inbox.screen_content(txt, "claude", 20), ["plain one", "a middle row", "❯ an echoed prompt", "a long unrelated row that is not the tail of the spinner at all", "last"])
check("an engine with no prompt marker keeps a prompt-looking row", inbox.screen_content("❯ x\nfoo", "agy", 5), ["❯ x", "foo"])

# ---- peek_text ----
app.known_rows = lambda: {"alpha": {"engine": "claude"}}
asked = []
def peek_timeout(args, timeout):
    asked.append(args)
    raise subprocess.TimeoutExpired(args, timeout)
inbox._cct = peek_timeout
try:
    check("peek_text: a peek that times out is reported", inbox.peek_text("alpha"), (200, {"ok": False, "error": "peek timed out"}))
    check("peek_text reads the screen: --full, after the line count", asked, [["peek", "alpha", "60", "--full"]])
finally:
    inbox._cct = real_cct

# ---- answers: the async job pruning, a failing worker, mark/bulk/each edge cases ----
inbox._ANSJOBS.clear()
inbox._ANSJOBS["stale"] = {"id": "stale", "state": "done", "t": time.time() - 3600}
real_aq = inbox._answer_questions
def aq_boom(req, human, device):
    raise RuntimeError("kaput")
inbox._answer_questions = aq_boom
try:
    c, r = inbox.answer_questions({"mode": "each"}, True, True)
    aid = r["answer_id"]
    for _ in range(100):
        if inbox._ANSJOBS[aid]["state"] == "done":
            break
        time.sleep(0.05)
    check("an async answer whose worker raises ends as a 500, and the stale job is pruned",
          (c, "stale" in inbox._ANSJOBS, inbox._ANSJOBS[aid]["code"]), (202, False, 500))
finally:
    inbox._answer_questions = real_aq

app.CACHE["data"] = {"rows": [{"name": n, "mapping_uuid": "u-" + n, "fleet": "f", "state": "live"} for n in "ab"]}
app.load_status_files = lambda: [{"session_name": n, "identifier": "u-" + n, "state": "working", "updated_at": stamp(time.time()),
                                  "reason": "fine | Q: q1? | Q: q2?"} for n in "ab"]
app.load_registry = lambda: None
app.tmux_sessions = lambda: {"a", "b"}
app._RSTAT["ok"] = set(); app._RSTAT["hosts"] = {}
SENT = []
def send_ok(name, text, now=False, human=False, park=False, device=None):
    SENT.append((name, text)); return 200, {"ok": True, "rc": 0, "label": "x", "payload": text, "sender": "user", "t0": time.time()}
app.send_message = send_ok
Q = lambda n, q: app.qid("q:u-" + n, q)
check("mark with no open item is a 400", inbox.answer_questions({"mode": "mark", "ids": ["nope"]})[0], 400)
check("bulk with no text is a 400", inbox.answer_questions({"mode": "bulk", "ids": [Q("a", "q1?")], "text": "  "})[0], 400)
c, r = inbox.answer_questions({"mode": "each", "items": [{"id": Q("a", "q1?"), "answer": "x"}, {"id": Q("a", "q2?"), "answer": "y"}]})
check("each: two answers to one asker go out as one message", (c, len(SENT), SENT[0][1].startswith("The human answers your open items:")), (200, 1, True))
SENT.clear()
c, r = inbox.answer_questions({"mode": "bulk", "ids": [Q("b", "q1?"), Q("b", "q2?")], "text": "same for all"})
check("bulk: one text, one message per asker", (c, [s[0] for s in SENT], r["answered"] == [Q("b", "q1?"), Q("b", "q2?")]), (200, ["b"], True))
def send_raises(*a, **k):
    raise RuntimeError("send blew up")
app.send_message = send_raises
inbox._inbox_store_update(lambda st: st[Q("a", "q1?")].update(status="open"))
c, r = inbox.answer_questions({"mode": "each", "items": [{"id": Q("a", "q1?"), "answer": "z"}]})
check("a send that raises is a 500 for that asker and the item stays open", (r["ok"], r["results"]["a"]["http"], inbox.load_inbox_store()[Q("a", "q1?")]["status"]), (False, 500, "open"))
# the item leaves the store while the send runs
def send_and_drop(name, text, now=False, human=False, park=False, device=None):
    def drop(st):
        st.pop(Q("a", "q1?"), None)
    inbox._inbox_store_update(drop)
    return 200, {"ok": True, "rc": 0, "payload": text, "sender": "user", "t0": time.time()}
app.send_message = send_and_drop
c, r = inbox.answer_questions({"mode": "each", "items": [{"id": Q("a", "q1?"), "answer": "z"}]})
check("an item that left the store during the send is not answered", (c, r["answered"]), (200, []))
# a held (parked) answer with no recorded attempt (cct was not run: no t0)
app.send_message = lambda name, text, now=False, human=False, park=False, device=None: (200, {"ok": True, "rc": 0, "parked": True})
inbox._inbox_store_update(lambda st: st[Q("a", "q2?")].update(status="open", attempt=None))
c, r = inbox.answer_questions({"mode": "each", "park": True, "items": [{"id": Q("a", "q2?"), "answer": "z"}]})
check("a parked answer with no recorded attempt is still marked parked", (r["ok"], inbox.load_inbox_store()[Q("a", "q2?")].get("parked")), (True, True))

# ---- wake ----
wake.known_rows = lambda: {"d": {}, "r": {}}
wake.tmux_sessions = lambda: {"r"}
check("wake_agent: an unknown or running session is refused", (wake.wake_agent("zz")["ok"], wake.wake_agent("r")["ok"]), (False, False))
def wake_timeout(args, timeout):
    raise subprocess.TimeoutExpired(args, timeout)
wake._cct = wake_timeout
check("wake_agent: a start that times out says to check first", "timed out" in wake.wake_agent("d")["error"])
wake._cct = lambda args, timeout: types.SimpleNamespace(returncode=1, stdout="no", stderr="")
check("wake_agent: a failed start is reported with its rc", (wake.wake_agent("d")["ok"], wake.wake_agent("d")["rc"]), (False, 1))
os.makedirs(os.path.join(tmp, "afile"), exist_ok=True)
wake.WAKE_LOG = os.path.join(tmp, "afile", "sub", "w.jsonl")
open(os.path.join(tmp, "afile", "sub"), "w").close()  # a FILE where the log's folder should be
check("wake_log: a log that cannot be written is recorded, never raised", wake.wake_log({"name": "x"}) is None)
wake._WSEEN.clear(); wake._WOKE.clear()
wake.track_wakes([{"name": "", "state": "live"}, {"name": "n1", "state": "dormant"}], time.time())
check("track_wakes: a row with no name is skipped", "" not in wake._WSEEN and wake._WSEEN.get("n1") is False)

print("FAILED" if bad else "ALL GREEN")
sys.exit(1 if bad else 0)
