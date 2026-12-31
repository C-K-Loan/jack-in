#!/usr/bin/env python3
"""pi sessions in the dashboard: the store lookup (engtx), the chat parser (chat.parse_pi) and the row facts.

tests/fixtures/pi-session-real.jsonl is a made-up session file in the format pi 1.6.0 writes: header, model_change, thinking_level_change, the system prompt row, one user row, one assistant row with usage.
The toolCall / toolResult / compaction / branch rows are SYNTHETIC, shaped after pi's docs (session-format.md, message-types.md).
Run: python3 tests/test_pi_store.py"""
import _bootstrap  # isolate the host profile/DB before importing the app
import json, os, shutil, sys, tempfile
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import chat, engtx

bad = 0
def check(label, got, want):
    global bad
    ok = got == want
    bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:86} -> {got!r}"[:220] + ("" if ok else f"   expected {want!r}"))

SID = "11111111-2222-3333-4444-555555555555"
SAMPLE = open(os.path.join(HERE, "fixtures", "pi-session-real.jsonl"), "rb").read().splitlines()
J = lambda d: json.dumps(d).encode()
def M(rid, parent, role, content, ts="2026-12-08T03:10:00.000Z", **kw): return J({"type": "message", "id": rid, "parentId": parent, "timestamp": ts, "message": {"role": role, "content": content, **kw}})
T = lambda s: [{"type": "text", "text": s}]

P = chat.parse_pi
shape = lambda items: [(i["role"], i["text"]) for i in items]
check("sample file: one user and one assistant item; header, model/thinking entries and the system prompt are not conversation", shape(P(SAMPLE)), [("user", "say hello please"), ("assistant", "fake reply from the loopback model . done")])
check("[from x] prefix -> peer message", [(i["role"], i.get("who")) for i in P([M("a", None, "user", T("[from cct-master] do it"))])], [("peer", "cct-master")])
check("user content as a plain string is read too", shape(P([M("a", None, "user", "plain")])), [("user", "plain")])
check("thinking blocks are never shown", P([M("a", None, "assistant", [{"type": "thinking", "thinking": "secret"}])]), [])
tool = M("b", "a", "assistant", [{"type": "text", "text": "running it"}, {"type": "toolCall", "id": "c1", "name": "bash", "arguments": {"command": "ls -la\nsecond"}}, "junk"])
res = M("c", "b", "toolResult", T("line one\nline two"), toolCallId="c1", toolName="bash", isError=False)
check("a tool call is one short line after the text, its result one dim line", shape(P([M("a", None, "user", T("go")), tool, res])), [("user", "go"), ("assistant", "running it"), ("tool", "⚙ bash  ls -la"), ("tool", "↳ line one")])
check("an empty tool result says so", shape(P([M("a", None, "toolResult", [])])), [("tool", "↳ (empty)")])
check("a compaction entry is a note", shape(P([M("a", None, "user", T("q")), J({"type": "compaction", "id": "k", "parentId": "a", "timestamp": "t", "summary": "long"})])), [("user", "q"), ("note", "context compacted")])
branch = [M("a", None, "user", T("first question")), M("b", "a", "assistant", T("old answer")), M("c", "b", "user", T("old follow-up")), M("d", "a", "assistant", T("new answer after an edit"))]
check("a tree: only the branch that ends at the newest entry is shown", shape(P(branch)), [("user", "first question"), ("assistant", "new answer after an edit")])
check("a tail read: the walk stops where the parent is outside the lines given", shape(P(branch[2:3])), [("user", "old follow-up")])
check("a parent cycle cannot loop", len(P([M("a", "b", "user", T("x")), M("b", "a", "user", T("y"))])), 2)
check("garbage, non-objects, id-less rows and a message that is not an object are skipped", shape(P([b"not json", b"[1]", J({"type": "message", "message": {"role": "user", "content": "no id"}}), J({"type": "message", "id": "z", "parentId": None, "message": "broken"}), M("y", "z", "user", T("kept"))])), [("user", "kept")])
check("unknown roles are skipped", P([M("a", None, "custom", T("x"))]), [])
check("n keeps the newest items", [i["id"] for i in P([M(f"u{k}", f"u{k-1}" if k else None, "user", T(f"m{k}")) for k in range(5)], 2)], ["u3", "u4"])

home = tempfile.mkdtemp(prefix="pi-home-")
os.environ["HOME"] = home
d = os.path.join(home, ".pi", "agent", "sessions", "--SCRATCH-ws--")
os.makedirs(d)
check("no file -> None", engtx.find("pi", SID), None)
path = os.path.join(d, f"2026-12-08T03-09-06-195Z_{SID}.jsonl")
shutil.copy(os.path.join(HERE, "fixtures", "pi-session-real.jsonl"), path)
check("the session file is found by its full id", engtx.find("pi", SID), path)
check("last message row = the assistant row (sample file)", json.loads(engtx.last_ts_line("pi", path))["message"]["role"], "assistant")

import app
row = {"engine": "pi"}
app.store_facts(row, path)
check("row facts: size, last-message time and model come from the session file (sample file)", (row["tx_bytes"] > 0, row["msg_ts"] == app.parse_ts("2026-12-08T03:09:49.366Z"), row["model"]), (True, True, "fake-model"))
check("chat path of a pi row is its session file", app._chat_path({"mapping_uuid": SID}, False, "pi"), (path, False))

print("\nall passed" if not bad else f"\n{bad} FAILED")
sys.exit(1 if bad else 0)
