#!/usr/bin/env python3
"""#63 dash-owner follow-ups on typed inbox items: engine close runs OUTSIDE the store lock; a failed close is queued, retried and never re-opens the
card; ids that could be flag-shaped are refused; review roots from a mapping cwd never widen to /, /tmp or $HOME; fyi sorts after reviews."""
import _bootstrap  # isolate the host profile/DB before importing the app
import json, os, sys, tempfile, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["CCT_DASH_ANSWERS"] = os.path.join(tempfile.mkdtemp(), "ans.json")
import app

bad = 0
def check(label, got, want):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:78} -> {got!r}" + ("" if ok else f"   expected {want!r}"))

NOW = time.time()
idir = tempfile.mkdtemp()
def item(i, kind="q"):
    json.dump({"v": 1, "id": i, "kind": kind, "from": "a", "identifier": "u", "fleet": "f", "host": "", "text": "t " + i, "artifacts": [], "on": "human", "status": "open",
               "answer": "", "ts": "2026-11-04T10:00:00Z", "closed_ts": ""}, open(os.path.join(idir, i + ".json"), "w"))
item("q-000001"); item("--help"); item("-x"); item("q-000002", "fyi")
ti = app.typed_items(NOW, idir)
check("flag-shaped / odd ids are never items (they reach argv of `cct inbox done`)", sorted(ti), ["item:q-000001", "item:q-000002"])

app.ITEMS_DIR = idir
DECL = {"a": {"uuid": "u", "host": "", "fleet": "f", "task": "", "badge": "", "waiting_on": "", "age_s": 1, "parsed": {}}}   # non-empty snapshot: the sync may judge
calls = []; state = {"ok": False, "locked": None}
def fake_close(i, a=""):
    state["locked"] = app._ANS_LOCK.locked()
    calls.append((i, a)); return state["ok"]
_REAL_CLOSE = app.close_engine_item
app._dash_proof = lambda: "proof"  # PINNED: the real mint (a store write) never runs here
app.close_engine_item = fake_close
app.send_message = lambda name, text, now=False, human=False, park=False, device=None: (200, {"ok": True, "rc": 0, "label": "x", "t0": time.time(), "payload": text, "sender": "user"})
app.inbox_view(DECL, time.time(), [])
c, r = app.answer_questions({"mode": "each", "items": [{"id": "item:q-000001", "answer": "eu"}]})
check("answer ok even when the engine close fails", c, 200)
check("the engine close ran with the store lock RELEASED", state["locked"], False)
check("a failed close is queued", app._CLOSE_PENDING, {"q-000001": "eu"})
app.inbox_view(DECL, time.time(), [])
st = app.load_inbox_store()
check("while the close is pending the still-open engine item does NOT re-open the card", st["item:q-000001"]["status"], "answered")
state["ok"] = True; calls.clear()
app.inbox_view(DECL, time.time(), [])
check("the next poll retries the close with the answer, and clears the queue", (calls, app._CLOSE_PENDING), ([("q-000001", "eu")], {}))
c, r = app.answer_questions({"mode": "mark", "ids": ["item:q-000002"]})
check("dismiss closes the fyi in the engine too (no answer)", (c, calls[-1]), (200, ("q-000002", "")))

# review roots from a mapping cwd
home = app.HOME
rows = [{"name": n, "cwd": c} for n, c in [("r", "/"), ("t", "/tmp"), ("h", home), ("d", os.path.join(home, "Agent", "proj")), ("s", "/srv/proj/x")]]
app.CACHE["data"] = {"rows": rows}
check("cwd roots: /, /tmp and $HOME are refused", [app._row_cwd(n) for n in ("r", "t", "h")], ["", "", ""])
check("a project dir stays a root", [app._row_cwd("d"), app._row_cwd("s")], [os.path.realpath(os.path.join(home, "Agent", "proj")), os.path.realpath("/srv/proj/x")])
check("order: fyi after review, before a failed nudge", [i["kind"] for i in sorted([{"kind": k} for k in ("nudge", "fyi", "review", "q", "hard")], key=app.inbox_order)], ["hard", "q", "review", "fyi", "nudge"])
# remote poster: host != this machine -> the card is host:name (answered over the relay), nothing is previewed locally
os.environ["CCT_HOST"] = "beefcake"
def item2(i, host, arts=()):
    json.dump({"v": 1, "id": i, "kind": "review", "from": "scout", "identifier": "u2", "fleet": "f", "host": host, "text": "t " + i, "artifacts": list(arts), "on": "human",
               "status": "open", "answer": "", "ts": "2026-11-04T10:00:00Z", "closed_ts": ""}, open(os.path.join(idir, i + ".json"), "w"))
item2("r-remote", "host-b", ["/tmp/x.md"]); item2("r-local", "beefcake"); item2("r-empty", "")
ti = app.typed_items(NOW, idir)
check("remote poster: name host:name, host set, no local cwd", (ti["item:r-remote"]["name"], ti["item:r-remote"]["host"], ti["item:r-remote"]["cwd"]), ("host-b:scout", "host-b", ""))
check("a record from THIS machine (CCT_HOST, or empty) stays a bare local name", [(ti[k]["name"], ti[k]["host"]) for k in ("item:r-local", "item:r-empty")], [("scout", ""), ("scout", "")])
app.CACHE["data"] = {"rows": []}
inb = {}
app.inbox_sync(inb, {"item:r-remote": ti["item:r-remote"]}, NOW)
check("the stored card keeps host so a review file is 'on <host>', not previewed here", app.review_file({**inb["item:r-remote"], "files": ["/tmp/x.md"]}, 0)[4].startswith("the file is on host-b"), True)

# rc 2 from `cct inbox done` = permanent: dropped from the queue, card stays OPEN (rc 3/other keeps retrying)
item("q-000003"); app.inbox_view(DECL, time.time(), [])
app.close_engine_item = lambda i, a="": "refused"
app._CLOSE_PENDING.clear()
c, r = app.answer_questions({"mode": "each", "items": [{"id": "item:q-000003", "answer": "no"}]})
check("refused close is not queued for retry", app._CLOSE_PENDING, {})
app.inbox_view(DECL, time.time(), [])
st3 = app.load_inbox_store()["item:q-000003"]
check("refused close leaves the card open and visible", st3["status"], "open")
check("the delivered answer text is kept and the label says the agent HAS it", (st3["answer"], "WAS delivered" in st3["label"], st3["close_refused"]), ("no", True, True))
class R:  # fake subprocess result: rc 2 only counts as permanent with the engine's not-configured message
    def __init__(s, rc, err): s.returncode, s.stderr, s.stdout = rc, err, ""
import subprocess as _sp
_real = _sp.run
app.close_engine_item = _REAL_CLOSE
for rc, err, want in ((2, "cct inbox done: poster host 'x' is not configured in /h/hosts; item remains open", "refused"), (2, "Traceback: broken install", False), (3, "transient", False), (0, "", True)):
    _sp.run = lambda *a, **k: R(rc, err)
    check(f"rc {rc} / {err[:20]!r}", app.close_engine_item("q-000003"), want)
_sp.run = _real

print("FAILED" if bad else "all ok", bad); sys.exit(1 if bad else 0)
