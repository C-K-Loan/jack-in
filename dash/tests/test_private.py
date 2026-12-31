#!/usr/bin/env python3
"""Private fleets (dash side): a private agent's chat serves no transcript turns or screen text, is not probed, not searched, and its chats-list row says private with no agent-written text.
A normal fleet is served as before. The flag is the mirror file `cct org set-private` writes (the dash imports nothing from cct)."""
import _bootstrap  # noqa: F401 -- isolates the host profile/DB before the app is imported
import json, os, sys, tempfile, types
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
TMP = tempfile.mkdtemp()
MIRROR = os.path.join(TMP, "private-fleets.json")
os.environ["CCT_DASH_PRIVATE"] = MIRROR
import app, apiv1_chats, private
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:96} -> {got!r}"[:230] + ("" if ok else f"   expected {want!r}"))
def mirror(fleets):
    with open(MIRROR, "w") as fh: json.dump({"v": 1, "fleets": fleets}, fh)
    os.utime(MIRROR, ns=(os.stat(MIRROR).st_atime_ns, os.stat(MIRROR).st_mtime_ns + 1_000_000_000 * private._C.setdefault("n", 0)))
    private._C["n"] += 1
PRIV = {"name": "dsp", "engine": "claude", "fleet": "private-fleet", "state": "live", "mapping_uuid": "u1"}
NORM = {"name": "plain", "engine": "claude", "fleet": "ordinary", "state": "live", "mapping_uuid": "u2"}
# 1. the flag file: missing / broken / valid
check("no mirror file: nobody is private", (private.fleets(), private.is_private_row(PRIV)), (frozenset(), False))
open(MIRROR, "w").write("{broken"); check("a broken mirror: every fleet's text is hidden", (private.is_private_row(PRIV), private.is_private_row(NORM), private.is_private_row(None)), (True, True, False))
for doc in ("{}", '{"fleets": null}', '{"fleets": "f1"}', "[]"):
    open(MIRROR, "w").write(doc); check("a mirror without a list hides every fleet: " + doc, (private.is_private_row(NORM), bool(private.fleets()), None in private.fleets()), (True, True, True))
os.unlink(MIRROR); os.symlink(MIRROR, MIRROR); check("a mirror that cannot be opened hides every fleet's text too", private.is_private_row(NORM), True); os.unlink(MIRROR)
mirror(["private-fleet"])
check("a valid mirror: the fleet is private, the other is not", (private.is_private_row(PRIV), private.is_private_row(NORM), private.is_private_row(None)), (True, False, False))
check("the mirror is cached by mtime (same answer without a re-read)", private.fleets(), frozenset({"private-fleet"}))
os.unlink(MIRROR); check("the mirror removed: not private again", private.is_private_row(PRIV), False)
os.environ.pop("CCT_DASH_PRIVATE"); check("default path is under ~/.cct", private.path().endswith("/.cct/private-fleets.json"), True)
os.environ["CCT_DASH_PRIVATE"] = MIRROR; mirror(["private-fleet"])
# 2. the chat view
SCREEN = {"n": 0}
app.known_rows = lambda: {"dsp": PRIV, "plain": NORM}
app.tmux_sessions_recent = lambda max_age=None: {"dsp": {"wactivity": 0}, "plain": {"wactivity": 0}}
app.tmux_sessions = lambda: {"dsp": {"wactivity": 0}, "plain": {"wactivity": 0}}
app._chat_path = lambda r, live, eng: (None, False)
def cap(n, *a, **k): SCREEN["n"] += 1; return "SCREEN-OF-" + n + "\n"
app._capture = cap; app._capture_quiet = lambda n, tm: cap(n)
app.send_queue_depth = lambda n: 0; app.agent_queued = lambda n: 0
c, r = app.chat_payload("dsp")
check("private chat: 200, source private, the stub, no items, sending allowed", (c, r.get("source"), r.get("note"), r.get("items"), r.get("private"), r.get("can_send")), (200, "private", private.STUB, [], True, True))
check("private chat: no text of any kind and no screen read", ("SCREEN-OF" in json.dumps(r), SCREEN["n"]), (False, 0))
c, r = app.chat_payload("plain")
check("a normal chat still serves its screen", (c, r.get("source"), r.get("text")), (200, "pane", "SCREEN-OF-plain"))
check("the probe skips a private chat (no transcript stat) and still probes a normal one", (app._chat_probe("dsp", 40), app._chat_probe("plain", 40) is None), (None, True))
c, r = app.chat_payload_wait("dsp", since="x", wait=5, sleep=lambda s: (_ for _ in ()).throw(AssertionError("held a private chat")))
check("a long-poll on a private chat answers at once (nothing to hold)", (c, r.get("source")), (200, "private"))
# 3. search
FILES = {}
app.transcript_index_cached = lambda: {"u1": [os.path.join(TMP, "t1.jsonl")], "u2": [os.path.join(TMP, "t2.jsonl")]}
for u in ("t1", "t2"):
    with open(os.path.join(TMP, u + ".jsonl"), "w") as fh:
        fh.write(json.dumps({"type": "user", "timestamp": "2026-12-19T10:00:00Z", "message": {"content": "the needle word"}}) + "\n")
res = app.chat_search("needle")[1]["results"]
check("search finds the normal agent and never the private one", [x["name"] for x in res], ["plain"])
# 4. the chats list
A = types.SimpleNamespace(known_rows=lambda: {"dsp": PRIV, "plain": NORM}, state_payload=lambda: {"declared": {"dsp": {"state": "waiting", "reason": "SECRET-REASON", "task": "SECRET-TASK", "needs_human": True, "parsed": {"qs": ["SECRET-Q"]}}, "plain": {"state": "working", "reason": "ordinary reason", "task": "ordinary task"}}},
    recent_chats=lambda: {"recent": [{"name": n, "ts": 5, "last": {"who": "them", "text": "SECRET-LAST " + n, "ts": 5}} for n in ("dsp", "plain")], "archived": []},
    get_favs=lambda: (200, {"favs": []}), _human_stopped=lambda name, rows: False, fleet_icon_names=lambda: [], STATE={"dsp": {"state": "working"}, "plain": {"state": "working"}})
apiv1_chats.hosts = lambda A, rows=None: []; apiv1_chats._prefs = lambda: {}
chats = {c["name"]: c for c in apiv1_chats.build(A)[0]}
d = chats["dsp"]
check("chats list: the private row says private, state only, no agent-written text", (d["private"], d["state"], d["state_text"], d["task"], "last" in d, "ask" in d, "SECRET" in json.dumps(d)), (True, "working", "", "", False, False, False))
n = chats["plain"]
check("chats list: a normal row keeps its text", (n.get("private"), n["state_text"], n["task"], n["last"]["text"]), (None, "ordinary reason", "ordinary task", "SECRET-LAST plain"))
# 5. the prompts view: `cct prompts` rows. A cct that blanks its row, and one (an older host) that does not
import time
os.environ["CCT_HOST"] = "host-a"
app.HOST_NAME_ALIAS["host-b2"] = "host-b"
app.known_rows = lambda: {"dsp": PRIV, "plain": NORM, "host-b:far": {**PRIV, "name": "host-b:far", "remote": True}}
def prow(name, host): return {"name": name, "host": host, "engine": "claude", "kind": "permission", "since": 5, "age_s": 9, "tail": "SECRET-TAIL", "question": "SECRET-Q", "options": [{"n": 1, "label": "SECRET-OPT", "selected": True}],
    "multi": True, "free_text": True, "secret": True, "form": "permission", "tabs": ["SECRET-TAB"], "tab": "SECRET-TAB", "screen_hash": "a" * 16, "held_since": 3, "held_sends": 2}
OUT = {"rows": [prow("dsp", "host-a"), prow("plain", "host-a"), prow("far", "host-b"), prow("far", "host-b2")]}
app.prompts_feature = lambda: True
app.subprocess = types.SimpleNamespace(run=lambda cmd, **kw: types.SimpleNamespace(returncode=0, stdout=json.dumps(OUT["rows"]), stderr=""), SubprocessError=RuntimeError)
app._prm_refresh(); app._PRM["t"] = time.monotonic() + 10**6
v = {r["target"]: r for r in app.prompts_view()["rows"]}
check("prompts: a private agent's row (local, remote, remote by its alias) has no text", ["SECRET" in json.dumps(v[t]) for t in ("dsp", "host-b:far", "host-b2:far", "plain")], [False, False, False, True])
check("prompts: ... it says name, host, engine, kind, age and the stub, and nothing else", {k: x for k, x in v["host-b:far"].items() if x}, {"target": "host-b:far", "name": "far", "host": "host-b", "engine": "claude", "kind": "permission", "since": 5, "age_s": 9, "tail": private.STUB})
check("prompts: ... with the same keys as any row", set(v["dsp"]), set(v["plain"]))
os.unlink(MIRROR)
check("prompts: no private fleet, every row as cct gave it", ["SECRET" in json.dumps(r) for r in app.prompts_view()["rows"]], [True] * 4)
mirror(["private-fleet"])
check("prompts: a fleet made private blanks the rows already cached, without a new scan", [r["tail"] for r in app.prompts_view()["rows"]], [private.STUB, "SECRET-TAIL", private.STUB, private.STUB])
import apiv1_inbox
app.state_payload = lambda: {"inbox": {"items": []}}
check("the app's inbox (v1) gets the same rows", [("SECRET" in json.dumps(i), i["text"]) for i in apiv1_inbox.items(app)], [(False, private.STUB), (True, "SECRET-TAIL"), (False, private.STUB), (False, private.STUB)])
OUT["rows"] = [{**prow("dsp", "host-a"), "tail": private.STUB, "question": "", "options": [], "tabs": [], "tab": None, "screen_hash": ""}]
app._prm_refresh(); app._PRM["t"] = time.monotonic() + 10**6
check("prompts: the row an up-to-date cct already blanked stays the stub", (app.prompts_view()["rows"][0]["tail"], app.prompts_view()["rows"][0]["hash"]), (private.STUB, ""))
sys.exit(1 if bad else 0)
