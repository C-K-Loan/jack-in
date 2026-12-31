#!/usr/bin/env python3
"""Tests for the blocker/question convention in agent-status reasons and USER's answer queue. Run: python3 tests/test_inbox.py"""
import _bootstrap  # isolate the host profile/DB before importing the app
import os, sys, tempfile, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_H = tempfile.mkdtemp()   # hermetic: never read the machine's real typed-item store / nudge log (a live open item changed the counts)
os.environ["CCT_DASH_ANSWERS"] = os.path.join(_H, "ans.json")
os.environ["CCT_DASH_INBOX_ITEMS"] = os.path.join(_H, "items")
os.environ["CCT_DASH_NUDGE_LOG"] = os.path.join(_H, "nudges.jsonl")
os.environ["CCT_DASH_INBOX"] = os.path.join(_H, "inbox.json")
import app

bad = 0
def check(label, got, want):
    global bad
    ok = got == want
    bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:70} -> {got!r}" + ("" if ok else f"   expected {want!r}"))

P = app.parse_reason
check("plain reason: no kind, no questions", (P("doing x")["kind"], P("doing x")["qs"]), ("", []))
check("HARD prefix", (P("HARD: need the key")["kind"], P("HARD: need the key")["blocker"]), ("hard", "need the key"))
check("hard is case-insensitive", P("hard: x")["kind"], "hard")
s = P("SOFT: CI red | continuing: writing docs")
check("SOFT splits blocker and continuing", (s["kind"], s["blocker"], s["continuing"]), ("soft", "CI red", "writing docs"))
q = P("HARD: need key | Q: which region? | Q: delete X?")
check("repeatable Q segments", q["qs"], ["which region?", "delete X?"])
check("Q segments leave the blocker clean", q["blocker"], "need key")
check("Q works without a blocker prefix, anywhere", P("working on y | Q: ok to merge?")["qs"], ["ok to merge?"])
check("duplicate Q collapsed", P("a | Q: z? | Q: z?")["qs"], ["z?"])
check("empty Q segment ignored", P("a | Q:  | Q: real?")["qs"], ["real?"])
check("a later 'HARD:' is not the kind", P("x | HARD: y")["kind"], "")
check("empty/None reason", (P("")["qs"], P(None)["kind"]), ([], ""))

NOW = 1_800_000_000.0
def ts(ago): return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW - ago))
def dv(name, state, reason, on="", ago=60, uuid=None, host="", fleet="f", task=""):
    d = app.declared_view(app.declared_for(name, "u-" + name, [{"session_name": name, "identifier": "u-" + name, "state": state, "reason": reason, "task": task,
                                                                   "updated_at": ts(ago), **({"waiting_on": on} if on else {})}], None), NOW)
    return {**d, "uuid": uuid or "u-" + name, "host": host, "fleet": fleet}
check("HARD on human needs USER", dv("a", "blocked", "HARD: x", "human")["needs_human"], True)
check("SOFT on human does NOT sort as needs-human by itself", dv("b", "blocked", "SOFT: x | continuing: y", "human")["needs_human"], False)
check("task line beats reason; reason shown without Q segments", dv("c", "working", "doing z | Q: why?")["text"], "doing z")

D = {"a": dv("a", "blocked", "HARD: need key | Q: region?", "human", task="deploy"), "b": dv("b", "blocked", "SOFT: CI | continuing: docs | Q: merge?", "agent"),
     "c": dv("c", "working", "fine")}
live = app.live_items(D, [], NOW)
check("items: a HARD blocker and two questions, SOFT is not an item", sorted((v["kind"], v["name"]) for v in live.values()), [("hard", "a"), ("q", "a"), ("q", "b")])
check("item carries its context (task, fleet, on)", [(v["task"], v["fleet"], v["on"]) for v in live.values() if v["kind"] == "hard"][0], ("deploy", "f", "human"))
check("question id is stable", app.qid("u-a", "region?"), app.qid("u-a", " region? "))

store = {}
app.inbox_sync(store, live, NOW)
check("new items open, first_seen backdated by the status age", sorted(r["status"] for r in store.values()), ["open"] * 3)
view = sorted(store.values(), key=app.inbox_order)
check("triage order: HARD --on human first, then questions oldest-first", [(r["kind"], r["name"]) for r in view], [("hard", "a"), ("q", "a"), ("q", "b")])
qa = app.qid("q:u-a", "region?")
store[qa].update(status="answered", answer="eu", answered_at=NOW, resolved_at=NOW)
app.inbox_sync(store, live, NOW + 10)
check("answered stays answered while the asker still carries it", store[qa]["status"], "answered")
# the asker drops the Q: answered stays history, an open one becomes "gone" (no longer asked), distinct from answered
D2 = dict(D); D2["a"] = dv("a", "blocked", "HARD: need key", "human"); D2["b"] = dv("b", "done", "all done")
app.inbox_sync(store, app.live_items(D2, [], NOW + 20), NOW + 20)
qb = app.qid("q:u-b", "merge?")
check("an open question the asker dropped resolves as 'gone'", (store[qb]["status"], store[qb]["how"]), ("gone", "gone"))
check("an answered question stays answered after it vanishes", store[qa]["status"], "answered")
# the same text asked again re-opens it and keeps the old outcome
app.inbox_sync(store, app.live_items(D, [], NOW + 30), NOW + 30)
check("re-asked same text re-opens", (store[qa]["status"], store[qa].get("reopened")), ("open", True))
check("re-open keeps the earlier answer in hist", [h["answer"] for h in store[qa]["hist"]], ["eu"])
check("the gone one re-opens too", store[qb]["status"], "open")
# an unreachable host never makes its items gone
store["q:far:1"] = {"name": "far:x", "host": "far", "kind": "q", "text": "t", "status": "open", "present": True, "first_seen": NOW, "hist": []}
app.inbox_sync(store, app.live_items(D, [], NOW + 40), NOW + 40, True, polled_hosts=())
check("remote item stays open when its host did not answer", store["q:far:1"]["status"], "open")
app.inbox_sync(store, app.live_items(D, [], NOW + 50), NOW + 50, True, polled_hosts={"far"})
check("remote item goes gone once its host answered without it", store["q:far:1"]["status"], "gone")
# snooze: hidden from the badge until its time, then back
store[qb].update(status="snoozed", snooze_until=NOW + 100)
app.inbox_sync(store, app.live_items(D, [], NOW + 60), NOW + 60)
check("snoozed stays snoozed before its time", store[qb]["status"], "snoozed")
app.inbox_sync(store, app.live_items(D, [], NOW + 200), NOW + 200)
check("snooze expires back to open", store[qb]["status"], "open")
# failed nudges are items; successful ones are not
nl = [{"ok": False, "name": "m-manager", "key": "u-m", "epoch": NOW - 100, "rc": 3, "label": "refused"}, {"ok": True, "name": "z", "key": "u-z", "epoch": NOW - 100}]
check("a single failed auto-nudge is housekeeping: no card (test_nudge_quiet has the stuck case)", [v["kind"] for v in app.live_items({}, nl, NOW).values()], [])

# view + answer_questions against a scratch store; send_message is mocked (nothing reaches a real agent)
app.ANS_FILE = os.environ["CCT_DASH_ANSWERS"]
if os.path.exists(app.ANS_FILE): os.remove(app.ANS_FILE)
app.CACHE["data"] = {"rows": [{"name": n, "mapping_uuid": "u-" + n, "fleet": "f", "state": "live"} for n in "abc"]}
app.load_status_files = lambda: [{"session_name": n, "identifier": "u-" + n, "state": "blocked", "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                                  "reason": r} for n, r in (("a", "HARD: k | Q: region? | Q: delete X?"), ("b", "SOFT: CI | continuing: docs | Q: merge?"))]
app.load_registry = lambda: None
app.tmux_sessions = lambda: {"a", "b", "c"}
sent = []
def fake_send(name, text, now=False, human=False, park=False, device=None):
    sent.append((name, text, now, park)); return 200, {"ok": name != "b", "rc": 0 if name != "b" else 3, "label": "x"}
app.send_message = fake_send
app._RSTAT["ok"] = set(); app._RSTAT["hosts"] = {}
v = app.inbox_view(app.current_declared(time.time()), time.time(), [])
check("view: 4 open (hard + 2 q for a, 1 q for b), hard first", (v["open"], v["items"][0]["kind"], v["hard_open"]), (4, "hard", 1))
Q = lambda n, q: app.qid("q:u-" + n, q)
c, r = app.answer_questions({"mode": "each", "items": [{"id": Q("a", "region?"), "answer": "eu-west"}, {"id": "a:forged", "answer": "x"}, {"id": Q("b", "merge?"), "answer": "yes"}]})
check("each: one send per asker, forged id ignored", sorted(x[0] for x in sent), ["a", "b"])
check("each: single answer quotes the question", [x[1] for x in sent if x[0] == "a"][0], 'The human answers your question "region?":\neu-west')
check("each: plain send, never --fast, never parked while running", {(x[2], x[3]) for x in sent}, {(False, False)})
check("each: only the delivered one is answered", r["answered"], [Q("a", "region?")])
st = app.load_inbox_store()
check("answered record keeps answer text, rc and label", (st[Q("a", "region?")]["answer"], st[Q("a", "region?")]["rc"]), ("eu-west", 0))
check("the refused one (rc3) stays open", st[Q("b", "merge?")]["status"], "open")
sent.clear()
c, r = app.answer_questions({"mode": "compose", "groups": [{"ids": [Q("a", "delete X?")], "text": "edited: no, keep it"}]})
check("compose: sends exactly the edited text", (sent[0][0], sent[0][1]), ("a", "edited: no, keep it"))
check("compose: marks answered with that text", app.load_inbox_store()[Q("a", "delete X?")]["answer"], "edited: no, keep it")
sent.clear()
app._inbox_store_update(lambda st: st[Q("a", "region?")].update(status="open"))
c, r = app.answer_questions({"mode": "compose", "groups": [{"ids": [Q("a", "region?"), Q("b", "merge?")], "text": "mixed askers"}]})
check("compose refuses ids from different askers", (c, sent), (400, []))
c, r = app.answer_questions({"mode": "snooze", "ids": [Q("b", "merge?")], "until": time.time() + 3600})
check("snooze: item moves out of the open count", app.inbox_view(app.current_declared(time.time()), time.time(), [])["snoozed"], 1)
c, r = app.answer_questions({"mode": "snooze", "ids": [Q("b", "merge?")], "until": time.time() - 5})
check("snooze in the past is a 400", c, 400)
c, r = app.answer_questions({"mode": "mark", "ids": [Q("b", "merge?")]})
check("mark: dismisses without sending", (c, app.load_inbox_store()[Q("b", "merge?")]["status"]), (200, "dismissed"))
h = app.inbox_history(time.time())["history"]
check("history lists answered and dismissed", sorted(x["status"] for x in h), ["answered", "dismissed"])
check("answering nothing is a 400", app.answer_questions({"mode": "each", "items": []})[0], 400)
check("unknown mode is a 400", app.answer_questions({"mode": "zap"})[0], 400)
# an answer to a DORMANT agent is parked: it stays on the card as PARKED (not "answered and processed") with a wake action
app.send_message = lambda name, text, now=False, human=False, park=False, device=None: (200, {"ok": True, "rc": 0, "label": "held", "parked": park, "payload": text, "sender": "user", "t0": time.time()})
app.tmux_sessions = lambda: {"b", "c"}
app.known_rows = lambda: {"a": {}, "b": {}, "c": {}}
app._inbox_store_update(lambda st: st[Q("a", "delete X?")].update(status="open", parked=False))
c, r = app.answer_questions({"mode": "each", "items": [{"id": Q("a", "delete X?"), "answer": "no"}]})
rec = app.load_inbox_store()[Q("a", "delete X?")]
check("answer to a dormant agent WAKES it by default (sent plain, not parked)", (r["ok"], rec["status"], rec.get("parked"), rec["attempt"]["verdict"]), (True, "answered", False, "delivered"))
app._inbox_store_update(lambda st: st[Q("a", "delete X?")].update(status="open", parked=False))
c, r = app.answer_questions({"mode": "each", "park": True, "items": [{"id": Q("a", "delete X?"), "answer": "no"}]})
rec = app.load_inbox_store()[Q("a", "delete X?")]
check("answer to a dormant agent is sent parked and flagged when USER ticked 'don't wake'", (r["ok"], rec["status"], rec.get("parked"), rec["attempt"]["verdict"]), (True, "answered", True, "parked"))
vv = app.inbox_view(app.current_declared(time.time()), time.time(), [])
check("the parked answer stays in the Inbox view, not counted as open", (Q("a", "delete X?") in [x["id"] for x in vv["items"]], vv["parked"]), (True, 1))
woke = []
app.wake_agent = lambda nm: woke.append(nm) or {"ok": True, "rc": 0}
c, r = app.answer_questions({"mode": "wake", "ids": [Q("a", "delete X?")]})
check("wake resumes the asker once", (c, woke), (200, ["a"]))
check("wake refuses a non-parked id", app.answer_questions({"mode": "wake", "ids": [Q("b", "merge?")]})[0], 400)
st = app.load_inbox_store()
check("still parked while the agent is asleep", app.inbox_unpark(st, time.time(), lambda n: False), False)
check("parked clears once the agent is running, verification starts after the wake", (app.inbox_unpark(st, time.time(), lambda n: True), st[Q("a", "delete X?")]["parked"], st[Q("a", "delete X?")]["attempt"].get("woke_at") is not None), (True, False, True))
check("dismissing a parked card clears it", app.answer_questions({"mode": "unpark", "ids": [Q("a", "delete X?")]})[0], 200)
check("unpark of a non-parked id is a 400", app.answer_questions({"mode": "unpark", "ids": [Q("a", "delete X?")]})[0], 400)

# ── #61 typed items: the engine's inbox-items/ records ride the same lifecycle and close back through `cct inbox done`
import json as _json
idir = tempfile.mkdtemp()
def _item(i, kind, status="open", **kw):
    rec = {"v": 1, "id": i, "kind": kind, "from": "a", "identifier": "u-a", "fleet": "f", "host": "", "text": "t " + i, "artifacts": [], "on": "human",
           "status": status, "answer": "", "ts": ts(120), "closed_ts": "", **kw}
    with open(os.path.join(idir, i + ".json"), "w") as fh: _json.dump(rec, fh)
_item("q-000001", "q"); _item("review-000002", "review", artifacts=["/tmp/x.png"]); _item("hard-000003", "hard"); _item("fyi-000004", "fyi")
_item("q-000005", "q", status="answered")
with open(os.path.join(idir, "junk.json"), "w") as fh: fh.write("{nope")
ti = app.typed_items(NOW, idir)
check("typed items: every OPEN record is an item keyed item:<id>, closed and corrupt ones skipped", sorted(ti), ["item:fyi-000004", "item:hard-000003", "item:q-000001", "item:review-000002"])
check("a typed item carries poster, fleet, age from ts, artifacts as files, and its engine id", (ti["item:review-000002"]["name"], ti["item:review-000002"]["fleet"], ti["item:review-000002"]["age_s"], ti["item:review-000002"]["files"], ti["item:review-000002"]["item_id"]), ("a", "f", 120, ["/tmp/x.png"], "review-000002"))
check("a hard item shows as blocked --on human", (ti["item:hard-000003"]["state"], ti["item:hard-000003"]["on"]), ("blocked", "human"))
check("no items dir: nothing, no error", app.typed_items(NOW, os.path.join(idir, "none")), {})
st2 = {}
app.inbox_sync(st2, ti, NOW)
check("typed items open in the store, hard first in triage order", [r["kind"] for r in sorted(st2.values(), key=app.inbox_order)][:2], ["hard", "q"])
closed = []
app.close_engine_item = lambda i, a="": closed.append((i, a)) or True
app.ITEMS_DIR = idir
app.send_message = lambda name, text, now=False, human=False, park=False, device=None: (200, {"ok": True, "rc": 0, "label": "x", "t0": time.time(), "payload": text, "sender": "user"})
app.inbox_view(app.current_declared(time.time()), time.time(), [])
c, r = app.answer_questions({"mode": "each", "items": [{"id": "item:q-000001", "answer": "eu"}]})
check("answering a typed item sends to the poster and closes it in the engine with the answer", (c, closed), (200, [("q-000001", "eu")]))
c, r = app.answer_questions({"mode": "mark", "ids": ["item:fyi-000004"]})
check("dismissing a typed item closes it in the engine without an answer", (c, closed[-1]), (200, ("fyi-000004", "")))
os.remove(os.path.join(idir, "hard-000003.json"))
app.inbox_view(app.current_declared(time.time()), time.time(), [])
check("an item the engine closed goes 'gone' on the next poll", app.load_inbox_store()["item:hard-000003"]["status"], "gone")
app.ITEMS_DIR = os.path.join(idir, "none")
print("FAILED" if bad else "all ok", bad)
sys.exit(1 if bad else 0)
