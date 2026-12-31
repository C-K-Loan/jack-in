#!/usr/bin/env python3
"""goose, crush, aider, vibe and opencode chats in the dashboard: engview (store -> JSONL view), engtx lookup, chat.parse_view, row facts.

fixtures/aider-history-real.md is a made-up history file in the format aider 0.86.2 writes.
The sqlite stores are built here with the table and column names and the row shapes read from REAL goose 1.60.2 and crush 0.102.0 databases
(only the columns the reader touches); the real databases were also read once by hand. Tool-call rows are not rendered: their shape was not captured.
fixtures/opencode-store-synthetic.json is a SYNTHETIC opencode 1.19.6 store: headless `opencode run` turns against the fake-model harness
reviews/ocforms-fixtures-2026-12-16/fake_openai.py (loopback 127.0.0.1, no paid model, no real agent), serialised with the paths scrubbed
to /tmp/fake-proj; the test materialises it into a sqlite db with the measured schema. It covers user/assistant text, tool calls with
results, and a tool error.
Run: python3 tests/test_engview.py"""
import _bootstrap  # isolate the host profile/DB before importing the app
import json, os, shutil, sqlite3, sys, tempfile
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import chat, engtx, engview

bad = 0
def check(label, got, want):
    global bad
    ok = got == want
    bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:90} -> {got!r}"[:230] + ("" if ok else f"   expected {want!r}"))

home = tempfile.mkdtemp(prefix="engview-home-")
os.environ["HOME"] = home
SID = "22222222-3333-4444-5555-666666666666"
T0 = 1796744926  # 2026-12-08T15:48:46Z

def goose_db(path, rows, name=SID):
    db = sqlite3.connect(path)
    db.execute("create table sessions (id text primary key, name text not null default '')")
    db.execute("create table messages (id integer primary key autoincrement, session_id text, role text, content_json text, created_timestamp integer, metadata_json text)")
    db.execute("insert into sessions values ('20261208_1', ?)", (name,))
    db.executemany("insert into messages (session_id, role, content_json, created_timestamp, metadata_json) values ('20261208_1', ?, ?, ?, ?)", rows)
    db.commit(); db.close()

TXT = lambda s: json.dumps([{"type": "text", "text": s}])
VIS = json.dumps({"userVisible": True, "agentVisible": True})
HID = json.dumps({"userVisible": False, "agentVisible": True, "turnContext": True})
ASM = json.dumps({"userVisible": True, "inference": {"provider": "openai", "requestedModel": "fake-model"}})
gp = os.path.join(home, ".local/share/goose/sessions/sessions.db")
os.makedirs(os.path.dirname(gp))
goose_db(gp, [("user", TXT("say hello please"), T0, VIS), ("user", TXT("<turn-context>x</turn-context>"), T0 + 1, HID), ("assistant", TXT("fake reply"), T0 + 4, ASM),
              ("assistant", json.dumps([{"type": "toolRequest"}]), T0 + 5, VIS), ("tool", TXT("ignored role"), T0 + 6, VIS)])
rows = engview.goose_rows(gp, SID)
check("goose: user, assistant; the hidden turn-context, a tool-only row and a foreign role are skipped", [(r["type"], r["text"]) for r in rows], [("user", "say hello please"), ("assistant", "fake reply")])
check("goose: model from the assistant row's metadata, time as UTC ISO", (rows[1]["model"], rows[0]["timestamp"]), ("fake-model", "2026-12-08T15:48:46.000Z"))
check("goose: an unknown session name -> no rows", engview.goose_rows(gp, "nope"), [])
check("goose: a missing or garbage store -> no rows", (engview.goose_rows(os.path.join(home, "none.db"), SID), engview.goose_rows(__file__, SID)), ([], []))

def crush_db(path):
    db = sqlite3.connect(path)
    db.execute("create table sessions (id text primary key, updated_at integer, created_at integer)")
    db.execute("create table messages (id text primary key, session_id text, role text, parts text, model text, created_at integer)")
    db.executemany("insert into sessions values (?, ?, ?)", [("old", 100, 100), ("new", 200, 150)])
    P = lambda s: json.dumps([{"type": "text", "data": {"text": s}}, {"type": "finish", "data": {"reason": "end_turn", "time": 1}}])
    db.executemany("insert into messages values (?, ?, ?, ?, ?, ?)", [("m0", "old", "user", P("from the old session"), None, 90), ("m1", "new", "user", P("hello"), None, T0), ("m2", "new", "assistant", P("fake reply"), "fake-model", T0 + 1),
                    ("m3", "new", "assistant", json.dumps([{"type": "finish", "data": {}}]), "fake-model", T0 + 2), ("m4", "new", "tool", P("ignored"), None, T0 + 3)])
    db.commit(); db.close()
cdir = os.path.join(home, "proj", ".crush"); os.makedirs(cdir)
cp = os.path.join(cdir, "crush.db"); crush_db(cp)
rows = engview.crush_rows(cp)
check("crush: the project's NEWEST session only; text parts only; finish-only and foreign-role rows skipped", [(r["type"], r["text"], r["model"]) for r in rows], [("user", "hello", ""), ("assistant", "fake reply", "fake-model")])
check("crush: a missing store -> no rows", engview.crush_rows(os.path.join(home, "none.db")), [])
empty = os.path.join(home, "empty.db"); sqlite3.connect(empty).executescript("create table sessions (id text, updated_at integer); create table messages (id text);")
check("crush: a store with no session -> no rows", engview.crush_rows(empty), [])

ap = os.path.join(home, ".cct/aider/" + SID + ".md"); os.makedirs(os.path.dirname(ap))
shutil.copy(os.path.join(HERE, "fixtures", "aider-history-real.md"), ap)
rows = engview.aider_rows(ap)
check("aider (sample file): the user line and the reply; '> ' notices, banners and token counts are not conversation", [(r["type"], r["text"]) for r in rows], [("user", "say hello please"), ("assistant", "fake reply from the loopback model . done")])
check("aider (sample file): the model comes from the banner, only on the reply", [r["model"] for r in rows], ["", "openai/fake-model"])
check("aider: a missing file -> no rows", engview.aider_rows(os.path.join(home, "none.md")), [])
md = "# aider chat started at nonsense\n\n#### line one\n#### line two\n\nreply a\n\nreply b\n\n#### again\n\n> Tokens: 1\n"
open(ap + "2", "w").write(md)
rows = engview.aider_rows(ap + "2")
check("aider: consecutive #### lines are one message, blank lines inside a reply stay, a bad time gives ''", [(r["type"], r["text"], r["timestamp"]) for r in rows], [("user", "line one\nline two", ""), ("assistant", "reply a\n\nreply b", ""), ("user", "again", "")])

def src_state(p): return (os.stat(p).st_size, os.stat(p).st_mtime_ns, open(p, "rb").read())
before = (src_state(gp), src_state(cp), src_state(ap))
v = engview.ensure("goose", gp, SID)
check("ensure builds a view file under the dash dir", (v.startswith(os.path.join(home, ".cct/dash-engview")), len(open(v).read().splitlines())), (True, 2))
check("the view is compact JSON that parse_view reads", [(i["role"], i["text"]) for i in chat.parse_view(open(v, "rb").read().splitlines())], [("user", "say hello please"), ("assistant", "fake reply")])
m1 = os.stat(v).st_mtime_ns
check("an unchanged source is not rebuilt", (engview.ensure("goose", gp, SID), os.stat(v).st_mtime_ns == m1), (v, True))
goose_db_rows = sqlite3.connect(gp); goose_db_rows.execute("insert into messages (session_id, role, content_json, created_timestamp, metadata_json) values ('20261208_1','user',?,?,?)", (TXT("one more"), T0 + 9, VIS)); goose_db_rows.commit(); goose_db_rows.close()
check("a changed source is rebuilt", len(open(engview.ensure("goose", gp, SID)).read().splitlines()), 3)
open(gp + "-wal", "wb").write(b"x")  # a WAL-mode db changes there first: the token covers it
tok = engview._token(gp)
open(gp + "-wal", "wb").write(b"xy")
check("the source token covers the -wal file", engview._token(gp) != tok, True)
os.unlink(gp + "-wal")
check("ensure: no source, no rows or an unknown engine -> None", (engview.ensure("goose", os.path.join(home, "none.db"), SID), engview.ensure("goose", gp, "nope"), engview.ensure("nope", gp, SID)), (None, None, None))
check("the sources are never written", (src_state(cp), src_state(ap)), before[1:])

check("engtx.find goose: by session name", engtx.find("goose", SID) is not None and engtx.find("goose", "nope") is None, True)
check("engtx.find aider: by history file; no id -> None", (engtx.find("aider", SID) is not None, engtx.find("aider", ""), engtx.find("aider", "missing")), (True, None, None))
check("engtx.find crush: by cwd, no id needed; a relative or empty cwd -> None", (engtx.find("crush", "", os.path.join(home, "proj")) is not None, engtx.find("crush", "", ""), engtx.find("crush", "", "proj"), engtx.find("crush", "", os.path.join(home, "other"))), (True, None, None, None))
p1 = engtx.path_for("goose", SID)
goose_db_rows = sqlite3.connect(gp); goose_db_rows.execute("insert into messages (session_id, role, content_json, created_timestamp, metadata_json) values ('20261208_1','user',?,?,?)", (TXT("and another"), T0 + 10, VIS)); goose_db_rows.commit(); goose_db_rows.close()
check("path_for does not serve a stale view from its cache", len(open(engtx.path_for("goose", SID)).read().splitlines()), 4)
check("last_ts_line reads a view's last spoken row", json.loads(engtx.last_ts_line("goose", p1))["text"] in ("and another", "one more"), True)

check("parse_view: [from x] prefix -> peer; garbage, id-less and wrong-type rows skipped", [(i["role"], i.get("who")) for i in chat.parse_view([json.dumps({"uuid": "a", "type": "user", "timestamp": "t", "text": "[from cct-master] do it"}).encode(), b"nope", b"[1]", json.dumps({"type": "user", "text": "x"}).encode(), json.dumps({"uuid": "b", "type": "system", "text": "x"}).encode(), json.dumps({"uuid": "c", "type": "assistant", "text": "  "}).encode()])], [("peer", "cct-master")])
check("parse_view: n keeps the newest", [i["id"] for i in chat.parse_view([json.dumps({"uuid": f"u{k}", "type": "assistant", "text": f"m{k}"}).encode() for k in range(5)], 2)], ["u3", "u4"])

import app
row = {"engine": "goose"}
app.store_facts(row, engtx.path_for("goose", SID))
check("row facts: size, last-message time and model come from the view", (row["tx_bytes"] > 0, "msg_ts" in row, row.get("model")), (True, True, "fake-model"))
check("chat path of a goose row is its view; of a crush row, found by cwd alone", (app._chat_path({"mapping_uuid": SID}, False, "goose")[0] == engtx.path_for("goose", SID), app._chat_path({"mapping_uuid": "", "cwd": os.path.join(home, "proj")}, False, "crush")[0] is not None), (True, True))

# vibe: the store is made up in the format of Vibe 3.2.3 (test/fixtures/vibe-store/<id>/); the reader needs only CURRENT's dir + chunks/
VSID = "22222222-3333-4444-5555-666666666666"
vroot = os.path.join(home, ".vibe/logs/session/unified")
shutil.copytree(os.path.join(HERE, "..", "..", "test", "fixtures", "vibe-store", VSID), os.path.join(vroot, VSID))
vcur = os.path.join(vroot, VSID, "CURRENT")
vrows = engview.vibe_rows(vcur)
check("vibe: user then assistant from the checkpointed chunks, time as UTC ISO", [(r["type"], r["text"][:16]) for r in vrows], [("user", "SLOW store probe"), ("assistant", "slow part 0 slow")])
check("vibe: the clock is createdAt (ms)", vrows[0]["timestamp"], "2026-12-11T23:10:38.000Z")
vw = engview.ensure("vibe", vcur, VSID)
check("vibe: ensure builds a view parse_view reads", [(i["role"], i["text"][:16]) for i in chat.parse_view(open(vw, "rb").read().splitlines())], [("user", "SLOW store probe"), ("assistant", "slow part 0 slow")])
check("engtx.find vibe: by pinned id; unknown id -> None", (engtx.find("vibe", VSID) is not None, engtx.find("vibe", "nope")), (True, None))
open(os.path.join(vroot, VSID, "chunks", "junk.json"), "w").write("not json")
open(os.path.join(vroot, VSID, "chunks", "obj.json"), "w").write(json.dumps({"role": "user"}))
open(os.path.join(vroot, VSID, "chunks", "mix.json"), "w").write(json.dumps([1, {"role": "tool"}, {"role": "user", "createdAt": 1, "content": []}]))
check("vibe: junk, non-list, foreign-role and empty chunks are skipped", [r["type"] for r in engview.vibe_rows(vcur)], ["user", "assistant"])
check("vibe: a missing dir -> no rows", engview.vibe_rows(os.path.join(home, "nope", "CURRENT")), [])

# opencode: the committed SYNTHETIC store (fake-model harness), materialised into a sqlite db with the measured 1.19.6 schema
def opencode_db(path, doc):
    db = sqlite3.connect(path)
    db.execute("create table session (id text primary key, directory text, title text, version text, time_created integer, time_updated integer)")
    db.execute("create table message (id text primary key, session_id text, time_created integer, time_updated integer, data text)")
    db.execute("create table part (id text primary key, message_id text, session_id text, time_created integer, time_updated integer, data text)")
    s = doc["session"]
    db.execute("insert into session values (?,?,?,?,?,?)", (s["id"], s["directory"], s["title"], s["version"], s["time_created"], s["time_updated"]))
    for m in doc["messages"]:
        db.execute("insert into message values (?,?,?,?,?)", (m["id"], m["session_id"], m["time_created"], m["time_updated"], m["data"]))
    for p in doc["parts"]:
        db.execute("insert into part values (?,?,?,?,?,?)", (p["id"], p["message_id"], p["session_id"], p["time_created"], p["time_updated"], p["data"]))
    db.commit(); db.close()

OCFX = json.load(open(os.path.join(HERE, "fixtures", "opencode-store-synthetic.json")))
OCSID = OCFX["session"]["id"]
ocdb = os.path.join(home, ".local/share/opencode/opencode.db")
os.makedirs(os.path.dirname(ocdb))
opencode_db(ocdb, OCFX)
rows = engview.opencode_rows(ocdb, OCSID)
check("opencode (synthetic fixture): 26 rows; user/assistant text, tool call + result, tool error note, API-error + retry notes; step parts skipped",
      [r["type"] for r in rows],
      ["user", "assistant"] * 5 + ["user", "tool", "result", "assistant", "user", "tool", "note", "assistant", "user", "tool", "result", "assistant", "user", "assistant", "note", "note"])
check("opencode: first row is the user prompt at its ms time as UTC ISO; assistant rows carry provider/model",
      (rows[0]["text"], rows[0]["timestamp"], rows[0]["model"], rows[1]["model"], rows[1]["text"]), ('"hello fake s2a"', "2026-12-20T22:09:32.000Z", "", "fake/m", "fake reply: done."))
toolrow = next(r for r in rows if r["type"] == "tool" and r["text"] == "bash")
check("opencode: a tool row carries the name and the input args", (toolrow["input"], next(r["text"] for r in rows if r["type"] == "result" and r["uuid"] == toolrow["uuid"] + ":r")), ({"command": "touch /tmp/fake-probe.txt", "description": "Create probe file"}, "(no output)"))
check("opencode: an error tool part is a note with the error, no result row",
      [(r["type"], r["text"]) for r in rows if r["uuid"].startswith("prt_2958159d6001")], [("tool", "read"), ("note", "read: File not found: /srv/fake-outside/notes.txt")])
check("opencode: the fixture's message-level API error {name, data:{message}} and its retry part become notes",
      [(r["type"], r["text"]) for r in rows if r["uuid"].startswith(("msg_fakeapierr0001", "prt_fakeretry0001"))], [("note", "fake upstream exploded"), ("note", "fake upstream exploded")])
check("opencode: an unknown session, a missing store, a garbage file and a foreign-schema db -> no rows",
      (engview.opencode_rows(ocdb, "ses_nope00000000aa"), engview.opencode_rows(os.path.join(home, "none.db"), OCSID), engview.opencode_rows(__file__, OCSID)), ([], [], []))
foreign = os.path.join(home, "foreign.db"); sqlite3.connect(foreign).execute("create table other (x)"); sqlite3.connect(foreign).close()
check("opencode: a db without the message table -> no rows (sqlite error swallowed)", engview.opencode_rows(foreign, OCSID), [])

# edge branches, on a hand-built copy of the fixture db
edge = os.path.join(home, "edge.db"); opencode_db(edge, OCFX)
edb = sqlite3.connect(edge)
edb.execute("insert into message values ('mBad', ?, 100, 100, 'not json')", (OCSID,))
edb.execute("insert into message values ('mNum', ?, 100, 100, '123')", (OCSID,))
edb.execute("insert into message values ('mSys', ?, 100, 100, '{\"role\":\"system\"}')", (OCSID,))
edb.execute("insert into message values ('mNoParts', ?, 100, 100, '{\"role\":\"user\"}')", (OCSID,))
edb.execute("insert into message values ('mErrD', ?, 1797804600000, 1797804600000, '{\"role\":\"assistant\",\"providerID\":\"fake\",\"modelID\":\"m\",\"error\":{\"name\":\"APIError\",\"data\":{\"message\":\"API exploded\"}}}')", (OCSID,))
edb.execute("insert into message values ('mErrS', ?, 1797804601000, 1797804601000, '{\"role\":\"assistant\",\"error\":{\"name\":\"RateLimit\",\"data\":{\"type\":\"x\"}}}')", (OCSID,))
edb.execute("insert into message values ('mErrTop', ?, 1797804601500, 1797804601500, '{\"role\":\"assistant\",\"error\":{\"message\":\"top level\"}}')", (OCSID,))
edb.execute("insert into message values ('mErrDataStr', ?, 1797804601600, 1797804601600, '{\"role\":\"assistant\",\"error\":{\"name\":\"X\",\"data\":\"plain\"}}')", (OCSID,))
edb.execute("insert into message values ('mErrEmpty', ?, 1797804601700, 1797804601700, '{\"role\":\"assistant\",\"error\":{}}')", (OCSID,))
edb.execute("insert into message values ('mErrStr', ?, 1797804601800, 1797804601800, '{\"role\":\"assistant\",\"error\":\"boom string\"}')", (OCSID,))
edb.execute("insert into message values ('mErrNull', ?, NULL, NULL, '{\"role\":\"assistant\",\"error\":{\"data\":{\"message\":\"null-time error\"},\"name\":\"X\"}}')", (OCSID,))
edb.execute("insert into message values ('mNull', ?, NULL, NULL, '{\"role\":\"user\"}')", (OCSID,))
edb.execute("insert into message values ('mMulti', ?, 1797804602000, 1797804602000, '{\"role\":\"user\"}')", (OCSID,))
for pid, mid, t, d in [
    ("pBad", "mMulti", 1797804602000, "not json"), ("pNum", "mMulti", 1797804602001, "42"),
    ("pNoText", "mMulti", 1797804602002, '{"type":"text","text":5}'), ("pEmpty", "mMulti", 1797804602003, '{"type":"text","text":"  "}'),
    ("pT1", "mMulti", 1797804602004, '{"type":"text","text":"first"}'), ("pT2", "mMulti", 1797804602005, '{"type":"text","text":"second"}'),
    ("pSnapOnly", "mNoParts", 100, '{"type":"snapshot"}'),
    ("pSnap", "mErrD", 1797804600001, '{"type":"snapshot"}'),
    ("pNullTime2", "mErrD", None, '{"type":"text","text":"part with NULL time, message has one"}'),
    ("pToolNoState", "mErrD", 1797804600002, '{"type":"tool"}'),
    ("pToolErrNoMsg", "mErrD", 1797804600003, '{"type":"tool","tool":"bash","state":{"status":"error"}}'),
    ("pToolErrShape", "mErrD", 1797804600004, '{"type":"tool","tool":"bash","state":{"status":"error","error":{"name":"E","data":{"message":"tool blew up"}}}}'),
    ("pToolOutInt", "mErrD", 1797804600005, '{"type":"tool","tool":"bash","state":{"status":"completed","output":5}}'),
    ("pToolOutEmpty", "mErrD", 1797804600006, '{"type":"tool","tool":"bash","state":{"status":"completed","output":"  "}}'),
    ("pToolLongOut", "mErrD", 1797804600007, '{"type":"tool","tool":"bash","state":{"status":"completed","output":"' + "y" * 3000 + '"}}'),
    ("pToolPending", "mErrD", 1797804600008, '{"type":"tool","tool":"bash","state":{"status":"pending","input":{"command":"ls"}}}'),
    ("pToolLongErr", "mErrD", 1797804600009, '{"type":"tool","tool":"bash","state":{"status":"error","error":"' + "x" * 400 + '"}}'),
    ("pRetryD", "mErrD", 1797804600010, '{"type":"retry","error":{"name":"APIError","data":{"message":"retry me"}}}'),
    ("pRetryNone", "mErrD", 1797804600011, '{"type":"retry"}'),
    ("pToolErrEmpty", "mErrD", 1797804600012, '{"type":"tool","tool":"bash","state":{"status":"error","error":{}}}'),
    ("pNullTime", "mNull", None, '{"type":"text","text":"null-time user"}'),
]:
    edb.execute("insert into part values (?,?,?,?,?,?)", (pid, mid, OCSID, t, t, d))
edb.commit(); edb.close()
erows = engview.opencode_rows(edge, OCSID)
byid = {r["uuid"]: (r["type"], r["text"], r["timestamp"]) for r in erows}
check("opencode edges: error shapes data.message / name-only / top-level message / non-dict data / empty dict / string / null time",
      {k: byid[k] for k in ("mErrD:e", "mErrS:e", "mErrTop:e", "mErrDataStr:e", "mErrStr:e", "mErrNull:e")},
      {"mErrD:e": ("note", "API exploded", "2026-12-20T22:10:00.000Z"), "mErrS:e": ("note", "RateLimit", "2026-12-20T22:10:01.000Z"),
       "mErrTop:e": ("note", "top level", "2026-12-20T22:10:01.000Z"), "mErrDataStr:e": ("note", "X", "2026-12-20T22:10:01.000Z"),
       "mErrStr:e": ("note", "boom string", "2026-12-20T22:10:01.000Z"), "mErrNull:e": ("note", "null-time error", "1970-01-01T00:00:00.000Z")})
check("opencode edges: multi-text user row, part with NULL time falls back to the message time, null-time user row",
      {k: byid[k] for k in ("pT1", "pNullTime2", "pNullTime")},
      {"pT1": ("user", "first\nsecond", "2026-12-20T22:10:02.000Z"),
       "pNullTime2": ("assistant", "part with NULL time, message has one", "2026-12-20T22:10:00.000Z"), "pNullTime": ("user", "null-time user", "1970-01-01T00:00:00.000Z")})
check("opencode edges: tool without state, error without message, error in {name,data} shape, long error clipped, retry with/without error",
      {k: byid[k] for k in ("pToolNoState", "pToolErrNoMsg:e", "pToolErrShape:e", "pToolErrEmpty:e", "pToolLongErr:e", "pRetryD", "pRetryNone") if k in byid},
      {"pToolNoState": ("tool", "tool", "2026-12-20T22:10:00.000Z"), "pToolErrNoMsg:e": ("note", "bash: tool error", "2026-12-20T22:10:00.000Z"),
       "pToolErrShape:e": ("note", "bash: tool blew up", "2026-12-20T22:10:00.000Z"), "pToolErrEmpty:e": ("note", "bash: {}", "2026-12-20T22:10:00.000Z"),
       "pToolLongErr:e": ("note", "bash: " + "x" * 293 + "…", "2026-12-20T22:10:00.000Z"),
       "pRetryD": ("note", "retry me", "2026-12-20T22:10:00.000Z"), "pRetryNone": ("note", "retry", "2026-12-20T22:10:00.000Z")})
check("opencode edges: a 3000-char tool output is clipped to RESULT_CAP in the view row",
      (byid["pToolLongOut:r"][0], len(byid["pToolLongOut:r"][1]), byid["pToolLongOut:r"][1][-1]), ("result", 2000, "…"))
check("opencode edges: bad json / non-dict / foreign-role / empty-error messages, bad parts, text-less user message, non-str/empty outputs add nothing",
      (sum(1 for r in erows if r["uuid"] in ("mBad", "mNum", "mSys", "mNoParts", "mErrEmpty", "pBad", "pNum", "pNoText", "pEmpty", "pSnapOnly", "pSnap")),
       [r["type"] for r in erows if r["uuid"].startswith(("pToolOutInt", "pToolOutEmpty"))], next(r for r in erows if r["uuid"] == "pToolNoState").get("input")),
      (0, ["tool", "tool"], {}))

vw = engview.ensure("opencode", ocdb, OCSID)
check("opencode: ensure builds a view under the dash dir that parse_view reads (user/assistant/tool/result/note)",
      (vw is not None and vw.startswith(os.path.join(home, ".cct/dash-engview")), [(i["role"], i["text"]) for i in chat.parse_view(open(vw, "rb").read().splitlines()) if i["role"] in ("tool", "note")]),
      (True, [("tool", "⚙ bash  touch /tmp/fake-probe.txt"), ("tool", "↳ (no output)"), ("tool", "⚙ read  /srv/fake-outside/notes.txt"),
              ("note", "read: File not found: /srv/fake-outside/notes.txt"), ("tool", "✎ write  fake-file.txt\n+hello"), ("tool", "↳ Wrote file successfully."),
              ("note", "fake upstream exploded"), ("note", "fake upstream exploded")]))
check("opencode: ensure with no source, no rows or an unknown engine -> None",
      (engview.ensure("opencode", os.path.join(home, "none.db"), OCSID), engview.ensure("opencode", ocdb, "ses_nope00000000aa"), engview.ensure("nope", ocdb, OCSID)), (None, None, None))
con = sqlite3.connect(ocdb); con.execute("insert into message values ('mNew', ?, 1797804701000, 1797804701000, '{\"role\":\"user\"}')", (OCSID,)); con.execute("insert into part values ('pNew', 'mNew', ?, 1797804701000, 1797804701000, '{\"type\":\"text\",\"text\":\"one more synthetic line\"}')", (OCSID,)); con.commit(); con.close()
check("opencode: a changed db rebuilds the view (path_for re-derives view stores every call)", len(open(engtx.path_for("opencode", OCSID, row={"fleet": "f"})).read().splitlines()), 27)

ROW = {"fleet": "f"}
check("engtx.find opencode: by session id with a row; no id -> None; unknown session -> None",
      (engtx.find("opencode", OCSID, row=ROW) is not None, engtx.find("opencode", "", row=ROW), engtx.find("opencode", "ses_nope00000000aa", row=ROW)), (True, None, None))
check("engtx: the ROW_GUARDED store (opencode, one shared db) fails CLOSED without a row and with an EMPTY one; the other wired stores resolve without one as before",
      (engtx.find("opencode", OCSID), engtx.path_for("opencode", OCSID), engtx.find("opencode", OCSID, row={}), engtx.path_for("opencode", OCSID, row={}), engtx.find("goose", SID) is not None), (None, None, None, None, True))
# a second candidate db (a fleet-key agent's XDG dir): the agent's own store
OC2 = "ses_second000000000aa"
ocdb2 = os.path.join(home, ".cct/opencode-xdg/tester/opencode/opencode.db")
os.makedirs(os.path.dirname(ocdb2))
doc2 = {**OCFX, "session": {**OCFX["session"], "id": OC2},
        "messages": [{**m, "session_id": OC2} for m in OCFX["messages"]],
        "parts": [{**p, "session_id": OC2} for p in OCFX["parts"]]}
opencode_db(ocdb2, doc2)
check("engtx.find opencode: an agent with its own xdg dir is read from that db only, never the user's; a name with a path separator never leaves the glob",
      (engtx.find("opencode", OC2, name="tester", row=ROW) is not None, engtx.find("opencode", OC2, name="../evil", row=ROW), engtx.find("opencode", OCSID, name="tester", row=ROW), engtx.find("opencode", OCSID, name="no-dir", row=ROW) is not None),
      (True, None, None, True))
os.makedirs(os.path.join(home, ".cct/opencode-xdg/fresh/opencode"))
check("engtx.find opencode: an own xdg dir without a db yet reads nothing, not the user's db", engtx.find("opencode", OCSID, name="fresh", row=ROW), None)
# the {name} guard refuses '.', '..' and '' even when the ESCAPED path exists as a db (#1335 r2 nit 1): a db is planted at each
for esc in (os.path.join(home, ".cct/opencode"), os.path.join(home, ".cct/opencode-xdg/opencode"), os.path.join(home, ".cct/opencode-xdg/a\\b/opencode")):
    os.makedirs(esc)
    opencode_db(os.path.join(esc, "opencode.db"), doc2)
check("engtx.find opencode: '.', '..' and a backslash name are refused even when the escaped path holds a db; so is an empty name",
      (engtx.find("opencode", OC2, name="..", row=ROW), engtx.find("opencode", OC2, name=".", row=ROW), engtx.find("opencode", OC2, name="a\\b", row=ROW), engtx.find("opencode", OC2, name="", row=ROW)),
      (None, None, None, None))
check("last_ts_line reads an opencode view's last spoken row", json.loads(engtx.last_ts_line("opencode", engtx.path_for("opencode", OCSID, row=ROW)))["text"], "one more synthetic line")

# the private-row guard (#1316): a private fleet's store is never resolved
MIRROR = os.path.join(home, "private-fleets.json")
open(MIRROR, "w").write(json.dumps({"v": 1, "fleets": ["privfleet"]}))
os.environ["CCT_DASH_PRIVATE"] = MIRROR
check("engtx: a private fleet's row -> find and path_for return None without touching the store (opencode AND wired goose)",
      (engtx.find("opencode", OCSID, row={"fleet": "privfleet"}), engtx.path_for("opencode", OCSID, row={"fleet": "privfleet"}), engtx.find("goose", SID, row={"fleet": "privfleet"})),
      (None, None, None))
check("engtx: a non-private row resolves; an EMPTY row {} fails CLOSED (a caller that could not hand the real row gets nothing)",
      (engtx.find("opencode", OCSID, row={"fleet": "other"}) is not None, engtx.find("opencode", OCSID, row={}), engtx.path_for("opencode", OCSID, row={})), (True, None, None))
os.unlink(MIRROR)
check("engtx: the mirror gone -> not private again", engtx.find("opencode", OCSID, row={"fleet": "privfleet"}) is not None, True)

row = {"engine": "opencode"}
app.store_facts(row, engtx.path_for("opencode", OCSID, row=ROW))
check("row facts of an opencode view come from the view: size, last-message time, model", (row["tx_bytes"] > 0, "msg_ts" in row, row.get("model")), (True, True, "fake/m"))

# a fake cell's store that a boxed agent replaced (fifo, link, folder): refused at the db and every side file, never a hang
good = os.path.join(home, "cell", "good.db"); os.makedirs(os.path.dirname(good)); opencode_db(good, OCFX)
for i, (kind, suffix) in enumerate((k, x) for k in ("fifo", "link", "folder") for x in ("", "-wal", "-shm", "-journal")):
    swapped = os.path.join(home, "cell", f"{i}.db")
    if suffix:
        opencode_db(swapped, OCFX)
    if kind == "fifo":
        os.mkfifo(swapped + suffix)
    elif kind == "link":
        os.symlink(good, swapped + suffix)
    else:
        os.mkdir(swapped + suffix)
    check(f"opencode: a {kind} at db{suffix} -> no rows, no view", (engview.opencode_rows(swapped, OCSID), engview.ensure("opencode", swapped, OCSID)), ([], None))

# a view or a generated column in place of a table: its read runs the store's own SQL, so the store is refused
for table, kind in ((t, k) for t in ("session", "message", "part") for k in ("view", "generated")):
    odd = os.path.join(home, "cell", f"{table}-{kind}.db"); opencode_db(odd, OCFX)
    con = sqlite3.connect(odd)
    con.execute(f"drop table {table}")
    con.execute(f"create view {table} as select 1 as id" if kind == "view" else f"create table {table} (id, data as (instr('a', 'b')))")
    con.commit(); con.close()
    check(f"engview: {table} as a {kind} column or view -> no rows", engview.opencode_rows(odd, OCSID), [])
# the raw schema text rewritten to hide a view from a check that reads it: sqlite still uses the view, and it is refused
for i, (column, value) in enumerate((("type", "'View'"), ("rootpage", "x'30'"))):
    odd = os.path.join(home, "cell", f"rewritten-{i}.db"); opencode_db(odd, OCFX)
    con = sqlite3.connect(odd)
    con.execute("drop table message")
    con.execute("create view message as select 1 as id")
    con.execute("pragma writable_schema=on")
    con.execute(f"update sqlite_master set {column}={value} where name='message'")
    con.commit(); con.close()
    check(f"engview: a view with a rewritten {column} -> no rows", engview.opencode_rows(odd, OCSID), [])
# a sqlite too old to list its tables: refused, never guessed from sqlite_master
import types
try:
    engview._plain_tables(types.SimpleNamespace(execute=lambda _sql: types.SimpleNamespace(fetchall=list)))
except sqlite3.OperationalError as e:
    old = str(e)
check("engview: a sqlite without table_list is refused", old, "not a plain table: this sqlite cannot tell")
# an extra virtual table: listing the tables would connect it, so the store is refused before that
virtual = os.path.join(home, "cell", "virtual.db"); opencode_db(virtual, OCFX)
con = sqlite3.connect(virtual)
con.execute("create virtual table zz using fts5(x)")
con.commit(); con.close()
check("engview: a store with a virtual table -> no rows", engview.opencode_rows(virtual, OCSID), [])
# a query that never ends is stopped by sqlite at the limit
limit = engview.READ_LIMIT_S
engview.READ_LIMIT_S = 0.2
stopped = []
with engview._ro(good) as con:
    try:
        con.execute("with recursive n(i) as (select 1 union all select i + 1 from n) select max(i) from n").fetchone()
    except sqlite3.OperationalError as e:
        stopped.append(str(e))
check("engview: an endless query is interrupted", stopped, ["interrupted"])
engview.READ_LIMIT_S = limit

# the read is a child process: its rows, and a child that hangs or fails is killed and reads as no rows
import io
sink = io.StringIO()
engview._child(["opencode", good, OCSID], sink)
check("engview: the child writes the reader's rows", json.loads(sink.getvalue()), engview.opencode_rows(good, OCSID))
script = engview.__file__
for body, seconds in (("import time; time.sleep(30)", 0.5), ("raise SystemExit(3)", limit)):
    engview.__file__ = os.path.join(home, "cell", "child.py")
    open(engview.__file__, "w").write(body)
    engview.READ_LIMIT_S = seconds
    check(f"engview: a child that runs `{body}` -> no rows", engview._bounded("opencode", good, OCSID), [])
# the child gets a small environment: no CCT_*, no secrets (python itself may set LC_CTYPE)
os.environ["CCT_FAKE_TOKEN"] = "fake"
open(engview.__file__, "w").write("import json, os; print(json.dumps(sorted(os.environ)))")
names = engview._bounded("opencode", good, OCSID)
del os.environ["CCT_FAKE_TOKEN"]
check("engview: the child's environment is PATH and LANG", ("PATH" in names, set(names) - {"PATH", "LANG", "LC_CTYPE"}), (True, set()))
engview.__file__, engview.READ_LIMIT_S = script, limit

# the answer is capped: a 1 MB model name repeated in 40 rows is a 1 MB store and a 40 MB answer
def add(path, *rows):
    con = sqlite3.connect(path)
    for table, values in rows:
        con.execute(f"insert into {table} values ({','.join('?' * len(values))})", values)
    con.commit(); con.close()

text = json.dumps({"type": "text", "text": "x"})
wide = os.path.join(home, "cell", "wide.db"); opencode_db(wide, OCFX)
add(wide, ("message", ("zz", OCSID, 1, 1, json.dumps({"role": "assistant", "modelID": "m" * 1_000_000}))), *(("part", (f"zz{i}", "zz", OCSID, 1, 1, text)) for i in range(40)))
check("engview: an answer over the cap -> no rows, no view", (engview._bounded("opencode", wide, OCSID), engview.ensure("opencode", wide, OCSID)), ([], None))
sink, refused = io.StringIO(), []
try:
    engview._child(["opencode", wide, OCSID], sink)
except SystemExit as e:
    refused.append(str(e))
check("engview: the child says it refused and writes nothing", (refused, sink.getvalue()), ([f"refused: over {engview.MAX_BYTES} bytes to show: {wide!r}"], ""))

# the child's own limits, each in a real child: memory, and an alarm that works although the caller ignored SIGALRM
import signal, subprocess
def limited(body, seconds):
    code = f"import sys; sys.path.insert(0, {os.path.dirname(script)!r}); import engview; engview._limits({seconds}); {body}"
    return subprocess.run(["sh", "-c", 'trap "" ALRM; exec "$@"', "sh", sys.executable, "-c", code], stderr=subprocess.PIPE, text=True, timeout=60, check=False)
got = limited("bytearray(2 << 30)", 30)
check("engview: a value over the memory limit fails only the child", (got.returncode, "MemoryError" in got.stderr), (1, True))
check("engview: the child ends itself by SIGALRM", limited("import time; time.sleep(30)", 1).returncode, -signal.SIGALRM)

# JSON nested too deep, in a message, in a part and just below python's own limit: that row is skipped, the others are shown
nested = os.path.join(home, "cell", "nested.db"); opencode_db(nested, OCFX)
raw = "[" * 100_000
inner = '{"type": "tool", "tool": "t", "state": {"input": {"a": ' + "[" * 900 + "]" * 900 + "}}}"
add(nested, ("message", ("n1", OCSID, 1, 1, raw)), ("message", ("n2", OCSID, 2, 2, json.dumps({"role": "user"}))),
    ("part", ("n2a", "n2", OCSID, 1, 1, raw)), ("part", ("n2b", "n2", OCSID, 2, 2, inner)), ("part", ("n2c", "n2", OCSID, 3, 3, json.dumps({"type": "text", "text": "still here"}))))
rows = engview._bounded("opencode", nested, OCSID)
check("engview: opencode rows around deeply nested ones are shown", (rows[0]["text"], rows[1:]), ("still here", engview.opencode_rows(good, OCSID)))
gdeep = os.path.join(home, "cell", "goose.db")
goose_db(gdeep, [("user", raw, T0, VIS), ("user", TXT("still here"), T0, raw), ("assistant", TXT("and here"), T0, "[1]")])
check("engview: goose rows around deeply nested ones are shown", [r["text"] for r in engview._bounded("goose", gdeep, SID)], ["still here", "and here"])
D = engview.MAX_DEPTH
check("engview: nesting is allowed up to MAX_DEPTH", (engview._loads("[" * D + "]" * D) is not None, engview._loads("[" * (D + 1) + "]" * (D + 1))), (True, None))

print("\nall passed" if not bad else f"\n{bad} FAILED")
sys.exit(1 if bad else 0)
