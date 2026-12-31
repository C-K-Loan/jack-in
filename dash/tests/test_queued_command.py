#!/usr/bin/env python3
"""A message that arrives while the agent is mid-turn is stored by Claude Code as {type:'attachment', attachment:{type:'queued_command', prompt:'[from oldhuman@linux] ...'}}, not as a user row: the dash chat used to
miss it. Shape copied from a real transcript row (cct-master, 2026-12-07 23:56). Rendered like a normal message from its sender (the human = a 'user' bubble, an agent = a 'peer' row, the harness = a peer row from
cct-harness-system) at the attachment's time; the queue-operation rows around it are not shown; an identical echo as a later plain user row is not shown twice; a duplicate attachment row is shown once."""
import _bootstrap  # isolate the host profile/DB before importing the app
import _oldnames  # noqa: F401  # made-up old names
import json, os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import chat
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:90} -> {got!r}"[:230] + ("" if ok else f"   expected {want!r}"))
def att(prompt, ts, uuid, delivery="d", origin=None):
    return json.dumps({"parentUuid": "p", "isSidechain": False, "attachment": {"type": "queued_command", "prompt": prompt, "source_uuid": "s", "delivery_id": delivery, "commandMode": "prompt",
                       "origin": origin or {"kind": "human"}, "timestamp": ts, "humanTurn": True}, "type": "attachment", "uuid": uuid, "timestamp": ts, "sessionId": "x", "userType": "external"})
def qop(op, text, ts): return json.dumps({"type": "queue-operation", "operation": op, "timestamp": ts, "sessionId": "x", "content": text})
def asst(text, ts, uuid): return json.dumps({"type": "assistant", "uuid": uuid, "timestamp": ts, "isSidechain": False, "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}})
def user(text, ts, uuid): return json.dumps({"type": "user", "uuid": uuid, "timestamp": ts, "isSidechain": False, "message": {"role": "user", "content": text}})
L = [asst("working on it", "2026-12-07T23:55:00.000Z", "a1"),
     qop("enqueue", "[from oldhuman@linux] coordinate with cct-master for storage etc..", "2026-12-07T23:56:16.000Z"),
     att("[from cct-harness-system] Status is stale (>30 min): refresh cct agent-status", "2026-12-07T23:55:57.575Z", "q1", "d1", {"kind": "task-notification"}),
     att("[from oldhuman@linux] coordinate with cct-master for storage etc..", "2026-12-07T23:56:16.226Z", "q2", "d2"),
     att("[from oldhuman@linux] coordinate with cct-master for storage etc..", "2026-12-07T23:56:16.226Z", "q2b", "d2"),     # the same delivery written twice
     att("[from cct-dev-lastact] can you check the build?", "2026-12-07T23:56:17.000Z", "q3", "d3", {"kind": "agent"}),
     qop("remove", "[from oldhuman@linux] coordinate with cct-master for storage etc..", "2026-12-07T23:56:16.893Z"),
     user("[from oldhuman@linux] coordinate with cct-master for storage etc..", "2026-12-07T23:56:18.000Z", "u-echo"),         # a later echo of the same message
     asst("on it", "2026-12-07T23:56:22.816Z", "a2"),
     user("[from oldhuman@linux] coordinate with cct-master for storage etc..", "2026-12-07T23:57:00.000Z", "u-real")]          # a genuine repeat AFTER the agent answered: kept
items = chat.parse_claude(L, 100)
rows = [(i["role"], i.get("who"), i["text"][:40]) for i in items]
hum = [i for i in items if i["text"].startswith("coordinate")]
check("the queued human message is the human's row (a peer row from oldhuman@linux flagged human_cli: the green bubble), once, then the genuine later repeat", [(i["role"], i["who"], bool(i.get("human_cli"))) for i in hum], [("peer", "oldhuman@linux", True)] * 2)
check("the echo (a plain user row right after, same text) and the duplicate attachment are gone: 2 rows, not 4", len(hum), 2)
check("an agent sender is a peer row with its name", ("peer", "cct-dev-lastact", "can you check the build?") in rows)
check("the harness message is a peer row from cct-harness-system", any(r[0] == "peer" and r[1] == "cct-harness-system" for r in rows))
check("the rows are at the attachment's time (not the enqueue's)", next(i for i in items if i["text"].startswith("coordinate"))["ts"] == "2026-12-07T23:56:16.226Z")
check("queue-operation rows are never shown", not any("enqueue" in json.dumps(i) or i["role"] == "queue-operation" for i in items))
check("an attachment of another kind (a hook, a file) is ignored", chat.parse_claude([json.dumps({"type": "attachment", "isSidechain": False, "uuid": "z", "timestamp": "t", "attachment": {"type": "hook_success", "content": "x"}})], 10), [])
check("a sidechain queued row is ignored", chat.parse_claude([json.dumps({"type": "attachment", "isSidechain": True, "uuid": "z", "timestamp": "t", "attachment": {"type": "queued_command", "prompt": "hi", "timestamp": "t"}})], 10), [])
print("all passed" if not bad else f"{bad} FAILED"); sys.exit(1 if bad else 0)
