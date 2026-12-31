#!/usr/bin/env python3
"""Logs tab: delivery status plus the new target_state / confirm fields (prod b49b930+). Run: python3 tests/test_logs.py"""
import _bootstrap  # isolate the host profile/DB before importing the app
import json, os, sys, tempfile
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import logs

rows = [
  {"ts": "2026-10-06T06:00:44Z", "from": "user", "to": "a", "kind": "send", "text": "new row", "target_state": "idle", "confirm": "confirmed"},
  {"ts": "2026-10-06T06:01:00Z", "from": "x", "to": "b", "kind": "send", "status": "delivered-unconfirmed", "text": "u", "target_state": "idle_bg", "confirm": "no-change-within-window"},
  {"ts": "2026-10-06T06:02:00Z", "from": "x", "to": "c", "kind": "send", "status": "delivered-queued", "text": "q", "target_state": "cooking"},
  {"ts": "2026-10-05T00:00:00Z", "from": "x", "to": "d", "kind": "send", "text": "old row has neither field"},
  {"ts": "2026-10-06T06:03:00Z", "from": "cct", "to": "e", "kind": "kill", "text": "killed"},
  {"ts": "2026-10-06T06:04:00Z", "from": "x", "to": "f", "kind": "send", "status": "held-by-inbound-gate", "text": "h", "target_state": "ipc", "confirm": "held"},
]
tmp = tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False)
tmp.write("\n".join(json.dumps(r) for r in rows) + "\n"); tmp.close()
logs.BUS = tmp.name; logs._bus.update(off=0, size=0, ev=[])
logs._read_new_bus()
ev = {e["target"]: e for e in logs._bus["ev"]}
bad = 0
def check(label, got, want):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:80} -> {got!r}" + ("" if ok else f"  expected {want!r}"))
check("new fields are carried through on a confirmed send", (ev["a"]["delivery"], ev["a"]["target_state"], ev["a"]["confirm"]), ("confirmed", "idle", "confirmed"))
check("unconfirmed keeps its own status AND both new fields", (ev["b"]["delivery"], ev["b"]["target_state"], ev["b"]["confirm"]), ("unconfirmed", "idle_bg", "no-change-within-window"))
check("queued with only target_state: confirm is blank, not 'None'", (ev["c"]["delivery"], ev["c"]["target_state"], ev["c"]["confirm"]), ("queued", "cooking", ""))
check("an older row has both fields blank", (ev["d"]["target_state"], ev["d"]["confirm"]), ("", ""))
check("non-send rows get blank fields too", (ev["e"]["kind"], ev["e"]["target_state"], ev["e"]["confirm"]), ("kill", "", ""))
check("the new fields do not change the delivery classification of old rows", ev["d"]["delivery"], "confirmed")
check("a held row (#129) is its own delivery class, never confirmed", (ev["f"]["delivery"], ev["f"]["confirm"]), ("held", "held"))
os.unlink(tmp.name)
import srv.config
check("journal dir is a sibling of ids/ under the shared session dir", (logs.JDIR, logs.IDJ), (f"{srv.config.MAP_DIR}/journal", f"{srv.config.MAP_DIR}/journal/identity.jsonl"))
jr = tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False)
for name, more in (("boss", {}), ("expert", {}), ("plain", {"spawned_by": "id-boss"}), ("fork", {"is_branch": True, "spawned_by": "id-boss", "parent_cct_uuid": "id-expert"}),
                   ("old-fork", {"is_branch": True, "parent_cct_uuid": "id-expert"})):
    jr.write(json.dumps({"op": "spawn", "post_image": {"cct_uuid": f"id-{name}", "name": name, "started_at": 1, **more}}) + "\n")
jr.close(); keep, logs.IDJ = logs.IDJ, jr.name
jev, meta = logs._journal_events()
check("a spawn's actor is its spawner; an old fork's is the agent it was forked from", {e["target"]: e["actor"] for e in jev},
      {"boss": logs.UNKNOWN, "expert": logs.UNKNOWN, "plain": "boss", "fork": "boss", "old-fork": "expert"})
check("spawn_with_actor counts ordinary spawns too", meta["spawn_with_actor"], 3)
logs.IDJ = keep; os.unlink(jr.name)
JOURNAL = [
  {"op": "spawn", "post_image": {"cct_uuid": "c1", "name": "boss", "started_at": 1790000000, "engine": "claude"}},
  {"op": "spawn", "post_image": {"cct_uuid": "c2", "name": "kid", "started_at": 1790000001, "is_branch": True, "parent_cct_uuid": "c1"}},
  {"op": "adopt", "post_image": {"cct_uuid": "c3", "name": "found", "started_at": 1790000002, "engine": "codex"}},
  {"op": "rename", "post_image": {"cct_uuid": "c3", "name": "found"}, "new_name": "kept", "old_name": "found"},
]
with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False) as jf:
    jf.write("\n".join(json.dumps(r) for r in JOURNAL) + "\n")
logs.IDJ = jf.name
jev, jmeta = logs._journal_events()
check("an adopted conversation is its own kind of row, not a spawn", [(e["target"], e["kind"]) for e in jev], [("boss", "spawn"), ("kid", "branch"), ("found", "adopt"), ("kept", "rename")])
check("and does not count as a spawn without a spawner", (jmeta["spawn_total"], jmeta["spawn_with_actor"]), (2, 1))
os.unlink(jf.name)
print("\nFAILED:", bad) if bad else print("\nall passed")
sys.exit(1 if bad else 0)
