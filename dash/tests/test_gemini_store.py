#!/usr/bin/env python3
"""Gemini CLI sessions in the dashboard: the store lookup (engtx), the chat parser (chat.parse_gemini) and the row facts.

Row shapes: the header, user, error, $set and $rewindTo rows are copied from a REAL session file written by Gemini CLI 0.70.0 on
host-b2 (2026-12-08, loopback fake model). The `gemini` (assistant) rows are SYNTHETIC: they follow the CLI's message record
(type gemini, content, toolCalls, model) because the capture run never got a model answer. Run: python3 tests/test_gemini_store.py"""
import _bootstrap  # isolate the host profile/DB before importing the app
import json, os, sys, tempfile
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import chat, engtx

bad = 0
def check(label, got, want):
    global bad
    ok = got == want
    bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:86} -> {got!r}"[:220] + ("" if ok else f"   expected {want!r}"))

SID = "11111111-2222-3333-4444-666666666666"
J = lambda d: json.dumps(d).encode()
HEAD = J({"sessionId": SID, "projectHash": "e3d8", "startTime": "2026-12-08T03:09:11.985Z", "lastUpdated": "2026-12-08T03:09:11.985Z", "kind": "main"})
CTX = J({"id": "ctx", "timestamp": "2026-12-08T03:09:11.986Z", "type": "user", "content": [{"text": "<session_context>\nThis is the Gemini CLI. We are setting up the context for our chat.\n</session_context>"}]})
SET = J({"$set": {"lastUpdated": "2026-12-08T03:09:11.987Z"}})
ERR = J({"id": "err1", "timestamp": "2026-12-08T03:09:13.935Z", "type": "error", "content": "Automatic update failed. Please try updating manually:\n\nnpm install -g @google/gemini-cli@0.72.1"})
def U(rid, text, ts="2026-12-08T03:09:24.834Z"): return J({"id": rid, "timestamp": ts, "type": "user", "content": [{"text": text}]})
def G(rid, text, ts="2026-12-08T03:09:30.000Z", **kw): return J({"id": rid, "timestamp": ts, "type": "gemini", "content": text, "model": "gemini-3-pro", "tokens": {"input": 100, "output": 9, "cached": 0, "thoughts": 0, "tool": 0, "total": 109}, **kw})

P = chat.parse_gemini
shape = lambda items: [(i["role"], i["text"]) for i in items]
check("header, $set and the CLI's own session_context are not conversation", shape(P([HEAD, CTX, SET])), [])
check("user text -> user item", shape(P([HEAD, U("u1", "say hello please")])), [("user", "say hello please")])
check("[from x] prefix -> peer message", [(i["role"], i.get("who")) for i in P([U("u1", "[from cct-master] do it")])], [("peer", "cct-master")])
check("gemini text -> assistant item", shape(P([U("u1", "hi"), G("g1", "hello")])), [("user", "hi"), ("assistant", "hello")])
check("content as a parts list is read too", shape(P([G("g1", [{"text": "part one"}, {"functionCall": {"name": "x"}}, {"text": "part two"}])])), [("assistant", "part one\npart two")])
check("an error row is a note, first line kept short", [(i["role"], i["text"].splitlines()[0]) for i in P([ERR])], [("note", "Automatic update failed. Please try updating manually:")])
check("$rewindTo drops every row after the named one (REAL sequence: the failed turn's user message goes)", shape(P([HEAD, CTX, ERR, U("u1", "say hello please"), SET, J({"$rewindTo": "err1"})]))[-1][0], "note")
check("$rewindTo drops the user row itself", [i["id"] for i in P([ERR, U("u1", "say hello please"), J({"$rewindTo": "err1"})])], ["err1"])
check("$rewindTo to an unknown id changes nothing", [i["id"] for i in P([U("u1", "a"), J({"$rewindTo": "nope"})])], ["u1"])
check("a row re-written under the same id replaces the earlier one, in place", shape(P([U("u1", "q"), G("g1", "partial"), U("u2", "next"), G("g1", "partial and the rest")])), [("user", "q"), ("assistant", "partial and the rest"), ("user", "next")])
tool = G("g1", "done", toolCalls=[{"id": "t", "name": "run_shell_command", "args": {"command": "ls -la\nsecond"}, "status": "success"}, "junk"])
check("a tool call is one short line before the answer", shape(P([tool])), [("tool", "⚙ run_shell_command  ls -la"), ("assistant", "done")])
check("a gemini row with tools and no text shows only the tool line", shape(P([G("g1", "", toolCalls=[{"name": "read_file", "displayName": "ReadFile", "args": {"file_path": "/a/b.py"}}])])), [("tool", "⚙ ReadFile  /a/b.py")])
check("garbage, non-objects, unknown types and id-less rows are skipped", shape(P([b"not json", b"[1]", J({"id": "x", "type": "telemetry", "content": "no"}), J({"type": "user", "content": "no id"}), U("u1", "kept")])), [("user", "kept")])
check("an empty info row is skipped", P([J({"id": "i1", "type": "info", "timestamp": "t", "content": ""})]), [])
check("n keeps the newest items", [i["id"] for i in P([U(f"u{k}", f"m{k}") for k in range(5)], 2)], ["u3", "u4"])

# the store: ~/.gemini/tmp/<slug>/chats/session-<time>-<id8>.jsonl, id confirmed on the first row
home = tempfile.mkdtemp(prefix="gem-home-")
os.environ["HOME"] = home
d = os.path.join(home, ".gemini", "tmp", "ws", "chats")
os.makedirs(d)
check("no file -> None", engtx.find("gemini", SID), None)
check("an engine without a store, or no id -> None", (engtx.find("agy", SID), engtx.find("gemini", "")), (None, None))
twin = SID[:8] + "-aaaa-bbbb-cccc-dddddddddddd"
with open(os.path.join(d, f"session-2026-12-08T03-00-{SID[:8]}.jsonl"), "wb") as fh:
    fh.write(J({"sessionId": twin}) + b"\n")
os.makedirs(os.path.join(d, f"session-dir-{SID[:8]}.jsonl"))  # unreadable match: skipped, not fatal
check("a file of another session sharing the first 8 chars is not this session", engtx.find("gemini", SID), None)
check("path_for caches the miss", engtx.path_for("gemini", SID, now=1000.0), None)
path = os.path.join(d, f"session-2026-12-08T03-09-{SID[:8]}.jsonl")
with open(path, "wb") as fh:
    fh.write(b"\n".join([HEAD, CTX, U("u1", "say hello please"), SET, G("g1", "hello", ts="2026-12-08T03:09:49.000Z"), SET]) + b"\n")
check("the session file is found by id", engtx.find("gemini", SID), path)
check("a cached miss is served until its TTL", engtx.path_for("gemini", SID, now=1001.0), None)
check("and looked up again after it", engtx.path_for("gemini", SID, now=1000.0 + engtx.MISS_TTL + 1), path)
check("a cached hit is served", engtx.path_for("gemini", SID, now=1010.0), path)
os.rename(path, path + ".moved")
check("a cached hit whose file is gone is looked up again", engtx.path_for("gemini", SID, now=1011.0), None)
os.rename(path + ".moved", path)
engtx._PATHS.update({("x", str(k)): (0, None) for k in range(2001)})
check("the cache is bounded", (engtx.path_for("gemini", SID, now=2000.0), len(engtx._PATHS)), (path, 1))
full = dict(engtx.STORES)
engtx.STORES["fullid"] = {"glob": "store/{id}.jsonl", "speaks": ()}
os.makedirs(os.path.join(home, "store"))
check("a glob carrying the full id: no file -> None", engtx.find("fullid", SID), None)
open(os.path.join(home, "store", SID + ".jsonl"), "w").close()
check("a glob carrying the full id needs no first-row check", engtx.find("fullid", SID), os.path.join(home, "store", SID + ".jsonl"))
del engtx.STORES["fullid"]

line = engtx.last_ts_line("gemini", path)
check("last message row = the newest user/gemini row, not a $set row", json.loads(line)["id"], "g1")
check("unknown engine / unreadable file -> None", (engtx.last_ts_line("agy", path), engtx.last_ts_line("gemini", path + ".nope")), (None, None))
with open(path, "ab") as fh:
    fh.write(b"x" * 300000 + b"\n" + U("u2", "later", ts="2026-12-08T04:00:00.000Z") + b"\n")
check("a tail read still finds the newest speaking row", json.loads(engtx.last_ts_line("gemini", path))["id"], "u2")
empty = os.path.join(d, "empty.jsonl")
open(empty, "wb").write(HEAD + b"\n")
check("a file with no speaking row -> None", engtx.last_ts_line("gemini", empty), None)

import app
row = {"engine": "gemini"}
app.store_facts(row, path)
check("row facts: size, last-message time and model come from the session file", (row["tx_bytes"] > 300000, row["msg_ts"] == app.parse_ts("2026-12-08T04:00:00.000Z"), row["model"]), (True, True, "gemini-3-pro"))
row = {"engine": "gemini"}
app.store_facts(row, None); app.store_facts(row, path + ".nope")
check("row facts: no file changes nothing", row, {"engine": "gemini"})
row = {"engine": "gemini"}
app.store_facts(row, empty)
check("row facts: a header-only file gives a size and nothing else", sorted(row), ["engine", "tx_bytes"])
bad_ts = os.path.join(d, "badts.jsonl")
open(bad_ts, "wb").write(J({"id": "u", "type": "user", "timestamp": None, "content": "x"}) + b"\n")
row = {"engine": "gemini"}
app.store_facts(row, bad_ts)
check("row facts: an unparseable timestamp is not a message time", "msg_ts" in row, False)
r = {"mapping_uuid": SID}
check("chat path of a gemini row is its session file, live or dormant", (app._chat_path(r, True, "gemini"), app._chat_path(r, False, "gemini")), ((engtx.path_for("gemini", SID), False),) * 2)

print("\nall passed" if not bad else f"\n{bad} FAILED")
sys.exit(1 if bad else 0)
