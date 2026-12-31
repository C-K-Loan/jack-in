#!/usr/bin/env python3
"""qwen sessions in the dashboard: the store lookup (engtx), the chat parser (chat.parse_qwen) and the row facts.

tests/fixtures/qwen-session-real.jsonl is a made-up session file in the format Qwen Code 0.28.4 writes: user row, ui_telemetry and snapshot system rows, one assistant row with usage. The functionCall rows are SYNTHETIC (shaped after the Gemini API parts qwen uses).
Run: python3 tests/test_qwen_store.py"""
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

SID = "4dd3d116-0000-4000-8000-000000000001"
SAMPLE = open(os.path.join(HERE, "fixtures", "qwen-session-real.jsonl"), "rb").read().splitlines()
J = lambda d: json.dumps(d).encode()
def R(rid, typ, parts, ts="2026-12-08T03:10:00.000Z", **kw): return J({"uuid": rid, "parentUuid": None, "sessionId": SID, "timestamp": ts, "type": typ, "message": {"role": "user" if typ == "user" else "model", "parts": parts}, **kw})
T = lambda s: [{"text": s}]

P = chat.parse_qwen
shape = lambda items: [(i["role"], i["text"]) for i in items]
check("sample file: one user and one assistant item; the system rows (telemetry, snapshots) are not conversation", shape(P(SAMPLE))[0], ("user", "say hello please"))
check("sample file: exactly one user and one assistant", [r for r, _ in shape(P(SAMPLE))], ["user", "assistant"])
check("[from x] prefix -> peer message", [(i["role"], i.get("who")) for i in P([R("a", "user", T("[from cct-master] do it"))])], [("peer", "cct-master")])
check("assistant text -> assistant item", shape(P([R("a", "user", T("hi")), R("b", "assistant", T("hello"))])), [("user", "hi"), ("assistant", "hello")])
check("thought parts are never shown", P([R("a", "assistant", [{"text": "secret", "thought": True}])]), [])
check("a user row with no text (a function response) is skipped", P([R("a", "user", [{"functionResponse": {"name": "x"}}])]), [])
tool = R("b", "assistant", [{"text": "running it"}, {"functionCall": {"name": "run_shell_command", "args": {"command": "ls -la\nsecond"}}}, "junk"])
check("a tool call is one short line before the answer", shape(P([tool])), [("tool", "⚙ run_shell_command  ls -la"), ("assistant", "running it")])
check("system rows, unknown types, id-less rows, non-objects and garbage are skipped", P([J({"uuid": "s", "type": "system", "subtype": "ui_telemetry"}), J({"uuid": "x", "type": "other"}), J({"type": "user", "message": {"parts": T("no id")}}), b"[1]", b"not json"]), [])
check("a message that is not an object or has no parts is skipped", P([J({"uuid": "m", "type": "assistant", "message": "broken"}), J({"uuid": "n", "type": "assistant", "message": {"role": "model"}})]), [])
check("n keeps the newest items", [i["id"] for i in P([R(f"u{k}", "user", T(f"m{k}")) for k in range(5)], 2)], ["u3", "u4"])

home = tempfile.mkdtemp(prefix="qwen-home-")
os.environ["HOME"] = home
d = os.path.join(home, ".qwen", "projects", "-SCRATCH-ws", "chats")
os.makedirs(d)
check("no file -> None", engtx.find("qwen", SID), None)
path = os.path.join(d, f"{SID}.jsonl")
shutil.copy(os.path.join(HERE, "fixtures", "qwen-session-real.jsonl"), path)
check("the session file is found by its id", engtx.find("qwen", SID), path)
check("last message row = the assistant row (sample file; telemetry rows after it are not speech)", json.loads(engtx.last_ts_line("qwen", path))["type"], "assistant")

import app
row = {"engine": "qwen"}
app.store_facts(row, path)
check("row facts: size and last-message time come from the session file (sample file)", (row["tx_bytes"] > 0, "msg_ts" in row), (True, True))
check("chat path of a qwen row is its session file", app._chat_path({"mapping_uuid": SID}, False, "qwen"), (path, False))

print("\nall passed" if not bad else f"\n{bad} FAILED")
sys.exit(1 if bad else 0)
