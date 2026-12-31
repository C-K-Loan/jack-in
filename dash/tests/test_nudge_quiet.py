#!/usr/bin/env python3
"""A failed AUTOMATED nudge is housekeeping, not an inbox card (USER 11-24 'inbox seems to bug a bit'), and the send-time staleness of the remote poll.
 * live_items: 'host unreachable' / 'nothing sent' / unverifiable / pending never make a card; a nudge that stays NOT delivered (transcript checked) over >= 3 attempts spanning
   >= 2 h is ONE quiet line for all such agents; a delivered newest attempt clears it; old cards clear on their own (inbox_sync marks them gone).
 * host_down: a poll that is old only because nobody watches the dashboard (the poll loop pauses then: 611 s .. 3000 s in the real nudge log) is NOT 'host unreachable': the host is
   asked once, now. A stale poll while the dashboard IS watched (a real hang) still refuses."""
import _bootstrap  # isolate the host profile/DB before importing the app
import os, sys, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:96} -> {got!r}"[:200] + ("" if ok else f"   expected {want!r}"))

NOW = 1_800_000_000
P = app.NUDGE_TEXT
def mk(name, key, ep, rc=None, ok=False, label="host unreachable: the last poll of host-b is 611s old (stale). NOTHING was typed or sent. Retry when it is back"):
    return {"name": name, "key": key, "epoch": ep, "rc": rc, "ok": ok, "label": label, "payload": P, "sender": "cct-harness-system"}
VER = {"v": "not-delivered", "note": "n", "at": None}
ver = lambda v: (lambda att, now, nxt=None: {"v": v, "note": "n", "at": None})

# 1) the screenshot's cards: remote agents, host unreachable, unverifiable -> NO card at all
rem = [mk("host-a:demo-foundry-master", "host-a:demo-foundry-master", NOW - 100 - 60 * k) for k in range(6)] + [mk("host-a:chess-bot-master", "host-a:chess-bot-master", NOW - 50)]
check("remote agents, 'host unreachable' (unverifiable): no card", app.live_items({}, rem, NOW, app.verify_attempt), {})
check("... and with no verifier at all: no card", app.live_items({}, rem, NOW), {})
check("pending (transcript not checked yet): no card", app.live_items({}, [mk("a", "u1", NOW - 5000), mk("a", "u1", NOW - 100)], NOW, ver("pending")), {})
# 2) not-delivered but too few attempts / too short a time
check("2 attempts, checked not delivered: no card yet", app.live_items({}, [mk("a", "u1", NOW - 9000), mk("a", "u1", NOW - 100)], NOW, ver("not-delivered")), {})
check("3 attempts within 33 min (the old 3-card case): no card", app.live_items({}, [mk("a", "u1", NOW - 2000), mk("a", "u1", NOW - 1000), mk("a", "u1", NOW)], NOW, ver("not-delivered")), {})
check("3 attempts over 2 h but the newest is unverifiable: no card", app.live_items({}, [mk("a", "u1", NOW - 8000), mk("a", "u1", NOW - 4000), mk("a", "u1", NOW)], NOW, ver("unverifiable")), {})
# 3) stuck: 3+ attempts over >= 2 h, checked, NOT delivered -> ONE line for all agents
many = [mk("a", "u1", NOW - 8000), mk("a", "u1", NOW - 4000), mk("a", "u1", NOW - 100), mk("b", "u2", NOW - 8500), mk("b", "u2", NOW - 5000), mk("b", "u2", NOW - 200),
        mk("c", "u3", NOW - 9000), mk("c", "u3", NOW - 100)]
items = app.live_items({}, many, NOW, ver("not-delivered"))
check("two stuck agents -> ONE quiet line (not a card per agent)", (list(items), len(items)), (["nudge:stuck"], 1))
it = items["nudge:stuck"]
check("... it names both agents with their attempts, and kind nudge", (it["kind"], "a (3 attempts)" in it["text"], "b (3 attempts)" in it["text"], "c" in it["text"].replace("auto-nudges", "").split(":")[-1] and "c (" in it["text"]), ("nudge", True, True, False))
check("... aged from the oldest first attempt", it["age_s"], 8500)
check("a delivered newest attempt clears it", app.live_items({}, many[:2] + [mk("a", "u1", NOW, 0, True)], NOW, ver("not-delivered")), {})
many20 = [mk(f"n{i}", f"k{i}", NOW - 9000 + j * 4000) for i in range(10) for j in range(3)]
t = app.live_items({}, many20, NOW, ver("not-delivered"))["nudge:stuck"]["text"]
check("more than 8 stuck agents: the line lists 8 and counts the rest", "and 2 more" in t, True)
# 4) an old nudge card in the store clears itself on the next sync
store = {"nudge:u1:5": {"name": "a", "uuid": "u1", "host": "", "kind": "nudge", "text": "auto-nudge to a: UNVERIFIABLE", "status": "open", "present": True, "first_seen": NOW - 600}}
app.inbox_sync(store, app.live_items({}, rem, NOW, app.verify_attempt), NOW)
check("an existing 'nudge failed' card goes away by itself", (store["nudge:u1:5"]["status"], store["nudge:u1:5"]["present"]), ("gone", False))

# 5) host_down: stale poll + nobody watching -> ask the host once, now
probes = []
def once(only=None):
    probes.append(only); return [{"name": f"{only}:m", "remote": True, "state": "live"}] if ANSWER[0] else [{"name": f"{only}: (unreachable)", "remote": True}]
ANSWER = [True]
app._remote_rows_once = once
app._remote_hosts = lambda: ["host-b", "host-c"]
app.known_rows = lambda: {"host-b:m": {"name": "host-b:m", "remote": True, "state": "live"}}
def setup(age, watched):
    app._REMOTE.update(rows=[{"name": "host-b:m", "remote": True}, {"name": "host-c:z", "remote": True}], t=time.time() - age, host_t={}, pull_t=0.0)
    app.VIEW["t"] = time.time() if watched else 0.0
    probes.clear(); app._DOWN.clear()   # (a host found dead is remembered 60 s: every case here starts without that memory)
setup(611, False)
check("stale (611 s), nobody watching, host answers: NOT down (the old code said 'host unreachable')", (app.host_down("host-b:m"), probes), (None, ["host-b"]))
check("... only host-b's rows were replaced, host-c's stay", sorted(r["name"] for r in app._REMOTE["rows"]), ["host-b:m", "host-c:z"])
check("... and a second send right after does not probe again", (app.host_down("host-b:m"), probes), (None, ["host-b"]))
setup(611, False); ANSWER[0] = False
d = app.host_down("host-b:m")
check("stale, nobody watching, the host does NOT answer the probe: down, and says so", (bool(d), "did not answer" in (d or "")), (True, True))
ANSWER[0] = True
app._REMOTE.update(t=time.time() - 611, host_t={}); app.VIEW["t"] = time.time()   # the poll is stale again, the verdict is a few seconds old
n0 = len(probes); d2 = app.host_down("host-b:m")
check("a host just found dead is remembered for 60 s: the next send says down at once, no second ssh probe", (bool(d2), len(probes) == n0), (True, True))
app._DOWN[app._DOWN and next(iter(app._DOWN)) or "host-b"] = time.time() - app.HOST_DOWN_MEMORY_S - 1
app._REMOTE.update(t=time.time() - 611, host_t={})
d3 = app.host_down("host-b:m")
check("... and after 60 s it is asked again (it may be awake now)", (d3, len(probes) > n0), (None, True))
setup(611, True)
d = app.host_down("host-b:m")
check("stale while the dashboard IS watched (a slow poll): the host is asked now, not refused on the poll's age", (d, probes), (None, ["host-b"]))
setup(611, True); ANSWER[0] = False
d = app.host_down("host-b:m")
check("... and when it does not answer the probe it IS down", (bool(d), "did not answer" in (d or "")), (True, True))
ANSWER[0] = True
setup(30, False)
check("a fresh poll: no probe, fine", (app.host_down("host-b:m"), probes), (None, []))
setup(611, False); app._REMOTE["host_t"]["host-b"] = time.time() - 10
check("another sender probed this host 10 s ago: reuse it", (app.host_down("host-b:m"), probes), (None, []))
app._REMOTE["host_t"]["host-b"] = time.time() - 10; app._REMOTE["rows"].append({"name": "host-b: (unreachable)", "remote": True})
check("... and an unreachable verdict from that probe is kept", app._refresh_host("host-b"), False)
setup(611, False); app._remote_hosts = lambda: ["host-c"]
check("an alias that is not a configured host is not probed (no ssh to an arbitrary name)", (app._refresh_host("host-b"), probes), (True, []))
print("\nall passed" if not bad else f"\n{bad} FAILED"); sys.exit(1 if bad else 0)
