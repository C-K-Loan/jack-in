#!/usr/bin/env python3
"""NO agent without a fleet and an org (CCT_REQUIRE_FLEET): ONE digest per manager a day listing all its unlabelled live agents (never one message per agent); the manager is the nearest live
manager-named ancestor by `parent`, else the nearest live spawner, else the org's master; only a live top-level agent with no known spawner/manager is told itself; never a dormant agent or USER; a refused
send retries later; the day survives a restart; off unless the flag is on. Fake clock, fake send."""
import _bootstrap  # isolate the host profile/DB before importing the app
import os, sys, tempfile, json
t = tempfile.mkdtemp()
os.environ["CCT_DASH_REPORTS"] = t + "/r"; os.environ["CCT_DASH_NUDGE_LOG"] = t + "/nudges.jsonl"; os.makedirs(t + "/r")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:96} -> {got!r}"[:240] + ("" if ok else f"   expected {want!r}"))
R = lambda name, fleet="", src="fleet", state="live", parent="", **k: {"name": name, "fleet": fleet, "org_source": src, "state": state, "parent": parent, "mapping_uuid": "u-" + name, **k}
ROWS = [R("ok-agent", "f1"), R("loner"),                                              # top-level, nobody known -> told itself
        R("bench-1", parent="zz-master"), R("bench-2", parent="zz-master"), R("bench-3", parent="mid"),  # one digest to zz-master (bench-3 via its spawner's manager)
        R("zz-master", "f1"), R("mid", "f1", parent="zz-master"),
        R("orphan-fleet", "nofleet-org", src="default", parent="other-master"), R("other-master", "f2"),
        R("kid-of-dormant", parent="sleeper"), R("sleeper", "f1", state="dormant"), R("dormant-loner", state="dormant"), R("~tmp"), R("junky", junk=True),
        R("orgkid", src="project", org="Acme"), R("acme-master", "f3", org="Acme", org_source="fleet")]
sent = []; ok = {"v": True}
def send(name, text, *a):
    sent.append((name, text)); return 200, {"ok": ok["v"], "rc": 0 if ok["v"] else 3}
os.environ.pop("CCT_REQUIRE_FLEET", None)
check("flag off (default): nothing is sent", (app._nofleet_nudges(ROWS, 1e6, send), len(sent)), ([], 0))
os.environ["CCT_REQUIRE_FLEET"] = "1"
got = app._nofleet_nudges(ROWS, 1e6, send)
check("one message per recipient, not per agent", (sorted(got), len(sent)), (sorted(["acme-master", "loner", "other-master", "zz-master"]), 4))
tx = dict(sent)
check("zz-master gets ONE digest naming its 3 benches, with the command", all(s in tx["zz-master"] for s in ("3 agent(s)", "bench-1", "bench-2", "bench-3", "cct set-fleet <name> <fleet>")))
check("the org's master gets the org agent that has no fleet and no spawner", ("orgkid" in tx["acme-master"], "1 agent(s)" in tx["acme-master"]), (True, True))
check("a fleet no org owns goes to its spawner's manager", "orphan-fleet" in tx["other-master"])
check("a live top-level agent with nobody known is told itself", ("You have no fleet/org ('loner')" in tx["loner"], "ask your master/manager" in tx["loner"]), (True, True))
check("nothing for a registered agent, a dormant one, the kid of a dormant spawner, ~tmp or junk (nor is a dormant agent woken)", [n for n, _ in sent if n in ("ok-agent", "dormant-loner", "sleeper", "kid-of-dormant", "~tmp", "junky")], [])
check("never to USER / a human", [n for n, _ in sent if n.lower() in ("user", "human")], [])
n = len(sent)
check("an hour later and 23 h later: no second digest", (app._nofleet_nudges(ROWS, 1e6 + 3600, send), app._nofleet_nudges(ROWS, 1e6 + 82800, send), len(sent)), ([], [], n))
check("a day later: one digest each again", len(app._nofleet_nudges(ROWS, 1e6 + 86500, send)), 4)
sp = [R("old-branch-parent", "f1"), R("real-master", "f1", cct_uuid="cu-real"), R("kid", parent="old-branch-parent", spawned_by="cu-real"), R("kid2", spawned_by="cu-gone-dormant"), R("dorm", "f1", state="dormant", cct_uuid="cu-gone-dormant")]
sent.clear(); app._nofleet_nudges(sp, 4e6, send)
check("spawned_by (a cct_uuid) wins over the branch parent; a dormant spawner is never woken", (sent and sent[0][0], len(sent), "kid" in sent[0][1]), ("real-master", 1, True))
many = [R(f"w{i:02d}", parent="big-master") for i in range(25)] + [R("big-master", "f1")]
sent.clear(); app._nofleet_nudges(many, 5e6, send)
check("25 unlabelled workers: still ONE message, list capped at 20 with '+5 more'", (len(sent), "(+5 more)" in sent[0][1], "w24" in sent[0][1]), (1, True, False))
check("the agent registered: nothing left to say", app._nofleet_nudges([R("loner", "f1")], 1e6 + 300000, send), [])
sent.clear(); ok["v"] = False; r2 = [R("solo2")]
check("refused: attempted once", (app._nofleet_nudges(r2, 2e6, send), len(sent)), (["solo2"], 1))
check("refused: not again right away", (app._nofleet_nudges(r2, 2e6 + 60, send), len(sent)), ([], 1))
ok["v"] = True
check("refused: retried after the retry delay, and it delivers", (app._nofleet_nudges(r2, 2e6 + app.ASK_RETRY_S + 1, send), len(sent)), (["solo2"], 2))
check("logged as kind=nofleet with the subjects", [json.loads(l) for l in open(t + "/nudges.jsonl")][-1]["kind"], "nofleet")
app._NFLAST.clear(); app._NFTRY.clear(); app.nudge_load_last(2e6 + app.ASK_RETRY_S + 100)
check("after a restart the same day is still spent", (app._nofleet_nudges(r2, 2e6 + app.ASK_RETRY_S + 100, send), len(sent)), ([], 2))
# wired into the real pass
app._NFLAST.clear(); app._NFTRY.clear(); sent.clear()
import time
app.manager_rows = lambda rows, pinned: []; app._remote_stale_kicks = lambda *a: []; app._ask_nudges = lambda *a: []; app._reply_nudges = lambda *a: []
app.nudge_step([R("wired")], {}, set(), time.time(), send, reports={})
check("nudge_step runs it", [n for n, _ in sent], ["wired"])
print("all passed" if not bad else f"{bad} FAILED"); sys.exit(1 if bad else 0)
