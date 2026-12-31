#!/usr/bin/env python3
"""Delivery verification against a synthetic transcript, nudge collapse, answer attempts. Nothing real is read or sent. Run: python3 tests/test_verify.py"""
import _bootstrap  # isolate the host profile/DB before importing the app
import os, sys, tempfile, time, json
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
d = tempfile.mkdtemp()
os.environ["CCT_DASH_ANSWERS"] = os.path.join(d, "a.json")
import app
app.ANS_FILE = os.environ["CCT_DASH_ANSWERS"]
bad = 0
def check(label, got, want):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:84} -> {got!r}" + ("" if ok else f"   expected {want!r}"))

T0 = 1_800_000_000
iso = lambda t: time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(t))
P = "YO you haven't updated state - please. (automatic nudge from cct-dash)"
def user(t, text, side=False, wrap=False):
    c = f'\n\n<pasted_content id="84bb">\n{text}\n</pasted_content id="84bb">' if wrap else text
    return {"type": "user", "isSidechain": side, "timestamp": iso(t), "message": {"role": "user", "content": c}}
def queued(t, text):
    return {"type": "attachment", "isSidechain": False, "timestamp": iso(t), "attachment": {"type": "queued_command", "prompt": text}}
tp = os.path.join(d, "u1.jsonl")
def write(rows):
    with open(tp, "w") as fh:
        for r in rows: fh.write(json.dumps(r) + "\n")
app.transcript_index_cached = lambda: {"u1": [tp]}
app.terminal = lambda u, i: (u, 0)
def V(att_t0=T0, now=T0 + 900, t_next=None, payload=P, senders=("cct-harness-system",), rc=5):
    app._VMEMO.clear()
    return app.verify_attempt({"key": "u1", "host": "", "payload": payload, "senders": list(senders), "t0": att_t0, "rc": rc}, now, t_next)["v"]

write([user(T0 + 30, f"[from cct-harness-system] {P}")])
check("exact attributed payload after the attempt -> delivered", V(), "delivered")
write([user(T0 + 30, f"[from cct-harness-system] {P}", wrap=True)])
check("same, inside the pasted_content wrapper -> delivered", V(), "delivered")
write([queued(T0 + 30, f"[from cct-harness-system] {P}")])
check("a queued_command attachment (mid-turn arrival) -> delivered", V(), "delivered")
write([user(T0 + 30, f"[from cct-harness-system] {P}", side=True)])
check("a SIDECHAIN row never confirms", V(), "not-delivered")
write([user(T0 - 600, f"[from cct-harness-system] {P}")])
check("the same text from an EARLIER attempt never confirms", V(), "not-delivered")
write([user(T0 + 30, f"[from someone-else] {P}")])
check("same text, different attribution -> not delivered", V(), "not-delivered")
write([user(T0 + 30, f"[from cct-harness-system] {P} and a lot more text that follows")])
check("payload is only a PREFIX of a longer message -> not delivered", V(), "not-delivered")
write([user(T0 + 30, f"please note: [from cct-harness-system] {P}")])
check("full match inside a longer row at a message boundary counts (merged rows)", V(), "delivered")
write([user(T0 + 30, f"[from cct-harness-system] before\n\n[from cct-harness-system] {P}")])
check("merged queued messages: ours is one segment -> delivered", V(), "delivered")
write([user(T0 + 1000, f"[from cct-harness-system] {P}")])
check("a later attempt's row does not confirm an earlier one (t_next window)", V(t_next=T0 + 600), "not-delivered")
write([user(T0 + 30, "unrelated")])
check("nothing arrived, grace passed -> not-delivered", V(), "not-delivered")
check("nothing arrived, still inside the grace -> pending", V(now=T0 + 60), "pending")
check("cct said rc3 (nothing typed): short grace -> not-delivered after 3 min", V(now=T0 + 200, rc=3), "not-delivered")
app._VMEMO.clear()
check("a remote host is UNVERIFIABLE", app.verify_attempt({"key": "u1", "host": "host-b2", "payload": P, "senders": ["x"], "t0": T0, "rc": 5}, T0 + 900)["v"], "unverifiable")
app.transcript_index_cached = lambda: {}
check("no transcript is UNVERIFIABLE", V(), "unverifiable")
app.transcript_index_cached = lambda: {"u1": [tp]}

# nudge cards: repeats collapse into one with an attempt count; a delivered newest attempt clears it
mk = lambda ep, rc, ok=False: {"name": "linux-manager", "key": "u1", "epoch": ep, "rc": rc, "ok": ok, "label": "x", "payload": P, "sender": "cct-harness-system"}
NOW = T0 + 4000
write([user(T0 + 5, "x")])
v = lambda a, now, nxt=None: app.verify_attempt(a, now, nxt)
items = app.live_items({}, [mk(T0, 3), mk(T0 + 1000, 3), mk(T0 + 2000, 3)], NOW, v)
check("three failed nudges within 33 min: no card (housekeeping, retried quietly)", len(items), 0)
items = app.live_items({}, [mk(T0, 3), mk(T0 + 4000, 3), mk(T0 + 8000, 3)], T0 + 12000, v)
check("three checked-not-delivered nudges over 2 h+ -> ONE quiet line", [(k, i["kind"], "linux-manager (3 attempts)" in i["text"]) for k, i in items.items()], [("nudge:stuck", "nudge", True)])
items = app.live_items({}, [mk(T0, 3), mk(T0 + 1000, 3), mk(T0 + 2000, 0, True)], NOW, v)
check("a delivered newest attempt clears the card", len(items), 0)
write([user(T0 + 2020, f"[from cct-harness-system] {P}")])
items = app.live_items({}, [mk(T0, 3), mk(T0 + 2000, 5, True)], NOW, v)
check("an UNCONFIRMED (rc5) nudge found in the transcript -> no card", len(items), 0)
write([user(T0 + 5, "x")])
items = app.live_items({}, [mk(T0, 3), mk(T0 + 4000, 3), mk(T0 + 8000, 5, True)], T0 + 12000, v)
check("an UNCONFIRMED (rc5) nudge NOT found, after rc3 ones, over 2 h+ -> the quiet line counts all 3 (the rc3 ones still count as a run)", ["linux-manager (3 attempts)" in list(items.values())[0]["text"]], [True])
items = app.live_items({}, [mk(T0, 3), mk(T0 + 2000, 5, True)], NOW, v)
check("... the same two attempts within 33 min: no card", len(items), 0)

# answers: a failed send keeps its attempt; the transcript later shows it landed -> item becomes answered
store = {"q:u1:h": {"name": "a", "uuid": "u1", "host": "", "kind": "q", "text": "region?", "status": "open", "present": True, "first_seen": T0,
                    "attempt": {"payload": "USER answers your question \"region?\":\neu", "sender": "user", "t0": T0, "rc": None, "label": "timed out", "raw": "eu", "verdict": "pending", "note": ""}}}
write([user(T0 + 40, "[from user] USER answers your question \"region?\": eu")])
app._VMEMO.clear()
check("timed-out answer found in the transcript -> inbox_verify reports a change", app.inbox_verify(store, T0 + 900), True)
r = store["q:u1:h"]
check("... item is answered with the raw answer", (r["status"], r["answer"], r["attempt"]["verdict"]), ("answered", "eu", "delivered"))
store["q:u1:h"] = {**r, "status": "open", "attempt": {**r["attempt"], "verdict": "pending", "payload": "never sent text"}}
app._VMEMO.clear()
app.inbox_verify(store, T0 + 900)
check("a timed-out answer NOT in the transcript stays open, verdict not-delivered", (store["q:u1:h"]["status"], store["q:u1:h"]["attempt"]["verdict"]), ("open", "not-delivered"))
# F8: a settled, old not-delivered attempt is rescanned at most once a minute
calls = []; real_va = app.verify_attempt
app.verify_attempt = lambda *a, **k: (calls.append(1), real_va(*a, **k))[1]
app._VSTALE.clear(); LATE = T0 + 7200
app.inbox_verify(store, LATE); n1 = len(calls)
app.inbox_verify(store, LATE + 5); app.inbox_verify(store, LATE + 30)
check("F8 old not-delivered attempt: scanned once, not again within 60 s", (n1, len(calls)), (1, 1))
app.inbox_verify(store, LATE + 61)
check("F8 ... scanned again after 60 s", len(calls), 2)
app.verify_attempt = real_va
print("\nall passed" if not bad else f"\n{bad} FAILED"); sys.exit(1 if bad else 0)
