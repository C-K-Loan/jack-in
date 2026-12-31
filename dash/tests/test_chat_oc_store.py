#!/usr/bin/env python3
"""opencode chats in the dashboard (S2b): the chat route renders an opencode agent's transcript VIEW like a claude/codex one,
through the same engtx.STORES call sites the other stores use - live AND dormant (a dormant opencode used to show an empty
'no transcript view' pane). The #1316 guard holds on every path that opens the store: the chat route serves the stub, the
long-poll probe skips the row, and engtx.find/path_for resolve nothing for a private fleet - and, for the shared opencode db,
without a real non-empty row at all. A live agent whose session is not in the db falls back to the pane scrape, as before.

The store is the committed SYNTHETIC opencode 1.19.6 session (dash/tests/fixtures/opencode-store-synthetic.json, fake-model
harness; see test_engview.py), materialised here into a sqlite db under a throwaway HOME. NEVER a real opencode.db.
Run: python3 tests/test_chat_oc_store.py"""
import _bootstrap  # noqa: F401 -- isolate the host profile/DB before the app is imported
import json, os, sqlite3, sys, tempfile
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
home = tempfile.mkdtemp(prefix="oc-chat-home-")
os.environ["HOME"] = home
MIRROR = os.path.join(home, "private-fleets.json")
os.environ["CCT_DASH_PRIVATE"] = MIRROR
with open(MIRROR, "w") as fh:  # priv-fleet is private from the first lookup on
    json.dump({"v": 1, "fleets": ["priv-fleet"]}, fh)
import app, engtx, private

bad = 0
def check(label, got, want):
    global bad
    ok = got == want
    bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:96} -> {got!r}"[:230] + ("" if ok else f"   expected {want!r}"))

def opencode_db(path, doc):  # the measured 1.19.6 schema, as in test_engview.py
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

LIVE = {"name": "oclive", "engine": "opencode", "mapping_uuid": OCSID, "fleet": "ordinary", "cwd": "/tmp/fake-proj", "state": "live"}
DORM = {"name": "ocdorm", "engine": "opencode", "mapping_uuid": OCSID, "fleet": "ordinary", "cwd": "/tmp/fake-proj", "state": "dormant"}
MISS = {"name": "ocmiss", "engine": "opencode", "mapping_uuid": "ses_nope00000000aa", "fleet": "ordinary", "cwd": "/tmp/fake-proj", "state": "live"}
GONE = {"name": "ocgone", "engine": "opencode", "mapping_uuid": "ses_nope00000000bb", "fleet": "ordinary", "cwd": "/tmp/fake-proj", "state": "dormant"}
PRIV = {"name": "ocpriv", "engine": "opencode", "mapping_uuid": OCSID, "fleet": "priv-fleet", "state": "live"}
app.known_rows = lambda: {r["name"]: r for r in (LIVE, DORM, MISS, GONE, PRIV)}
tm = {"oclive": {"wactivity": 0}, "ocmiss": {"wactivity": 0}, "ocpriv": {"wactivity": 0}}  # dormant rows are absent
app.tmux_sessions_recent = lambda max_age=None: tm
app.tmux_sessions = lambda: tm
SCREEN = {"n": 0}
def cap(n, *a, **k):
    SCREEN["n"] += 1
    return "SCREEN-OF-" + n + "\n"
app._capture = cap
app._capture_quiet = lambda n, tmx=None: cap(n)
app.send_queue_depth = lambda n: 0
app.agent_queued = lambda n: 0

# the chat route
c, p = app.chat_payload("ocdorm")
items = [(i["role"], i["text"]) for i in p["items"]]
check("dormant opencode renders its transcript view (was: an empty 'no transcript view' answer)",
      (c, p["source"], p.get("model"), len(items) > 0), (200, "transcript", "fake/m", True))
check("the view rows arrive as chat items: user text, assistant reply, a bash tool line, error notes",
      (items[0][0], items[0][1], any(r == "assistant" and t.startswith("fake reply") for r, t in items),
       any(r == "tool" and t.startswith("⚙ bash") for r, t in items), any(r == "note" for r, t in items)),
      ("user", '"hello fake s2a"', True, True, True))
c, p = app.chat_payload("oclive")
check("a live opencode also shows the transcript (the pane scrape is only the fallback)",
      (c, p["source"], any(i["role"] == "user" for i in p["items"])), (200, "transcript", True))
c, p = app.chat_payload("ocmiss")
check("a live opencode with no session in the db falls back to the pane scrape",
      (c, p["source"], p.get("note"), p.get("text")), (200, "pane", "no transcript found; showing the screen", "SCREEN-OF-ocmiss"))
c, p = app.chat_payload("ocgone")
check("a dormant opencode with no session says so instead of an empty pane", (c, p["source"], "dormant" in (p.get("note") or "")), (200, "none", True))
path, rolled = app._chat_path(DORM, False, "opencode")
check("_chat_path resolves the opencode view through the shared STORES branch (the mapping uuid names the session)",
      (path is not None, rolled, open(path).read().endswith("\n")), (True, False, True))
check("the probe sees the view change (a held poll answers when the db moves)", app._chat_probe("ocdorm", 40) is not None, True)

# the private fleet (#1316): the store is never opened on any path
SCREEN["n"] = 0
c, p = app.chat_payload("ocpriv")
check("private opencode: the chat serves the stub, no items, and reads no screen",
      (c, p.get("source"), p.get("note"), p.get("items"), SCREEN["n"]), (200, "private", private.STUB, [], 0))
check("the guard holds under the lookup itself: find, path_for and the probe resolve nothing for a private row",
      (engtx.find("opencode", OCSID, name="ocpriv", row=PRIV), engtx.path_for("opencode", OCSID, name="ocpriv", row=PRIV), app._chat_probe("ocpriv", 40)), (None, None, None))
check("and the store fails closed without a row or with an empty one (the shared db is row-guarded)",
      (engtx.find("opencode", OCSID, name="ocpriv"), engtx.path_for("opencode", OCSID, name="ocpriv"), engtx.find("opencode", OCSID, row={}), engtx.path_for("opencode", OCSID, row={})), (None, None, None, None))
os.unlink(MIRROR)
check("the mirror gone: the store resolves again (the fleet is not private any more)", engtx.find("opencode", OCSID, row=PRIV) is not None, True)

# the table row: collect() fills an opencode row's cells from the view through the same store_facts call site
mapdir = os.path.join(os.environ["CCT_DIR"], "sessions")  # MAP_DIR: the _bootstrap sandbox, never the live mappings
os.makedirs(mapdir)
open(os.path.join(mapdir, "oc-fake.json"), "w").write(json.dumps({"engine": "opencode", "uuid": OCSID, "cwd": "/tmp/fake-proj", "fleet": "ordinary", "started_at": 1797804572}))
open(os.path.join(mapdir, "oc-nofile.json"), "w").write(json.dumps({"engine": "opencode", "uuid": "ses_nope00000000cc", "cwd": "/tmp/fake-proj", "fleet": "ordinary", "started_at": 1797804572}))
rows = {r["name"]: r for r in app.collect()["rows"]}
f, nf = rows.get("oc-fake"), rows.get("oc-nofile")
check("collect: an opencode row's cells fill from the view (size, last message, model)",
      (f is not None, bool(f.get("tx_bytes")), "msg_ts" in f, f.get("model")), (True, True, True, "fake/m"))
check("collect: a row whose session is missing says 'no session file' (the old 'n/a (opencode)' label is gone)",
      (nf is not None, (nf.get("why") or {}).get("tok", [None])[0]), (True, "no session file"))
open(os.path.join(mapdir, "oc-priv.json"), "w").write(json.dumps({"engine": "opencode", "uuid": OCSID, "cwd": "/tmp/fake-proj", "fleet": "priv-fleet", "started_at": 1797804572}))
with open(MIRROR, "w") as fh:
    json.dump({"v": 1, "fleets": ["priv-fleet"]}, fh)
private._C["key"] = None  # drop the mirror cache: the fleet is private again
rows = {r["name"]: r for r in app.collect()["rows"]}
check("collect: a private opencode row never opens the store (no facts, the reason says so)",
      (bool(rows["oc-priv"].get("tx_bytes")), (rows["oc-priv"].get("why") or {}).get("tok", [None])[0]), (False, "no session file"))

print("\nall passed" if not bad else f"\n{bad} FAILED")
sys.exit(1 if bad else 0)
