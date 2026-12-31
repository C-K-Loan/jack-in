#!/usr/bin/env python3
"""Test/bench agents live in a SUB-fleet owned by a parent fleet (orgs.json `fleet_parents`, flag CCT_REQUIRE_FLEET): the parent's manager files the ONE report; a sub-fleet gets no no-report card and no
report nudge (local or remote manager); the parent's card and profile list the sub-fleet's agents in one section; the no-fleet digest goes to the parent fleet's manager. Off by default. Fake clock/send."""
from _page import page_source
import _bootstrap  # isolate the host profile/DB before importing the app
import os, sys, tempfile, json
t = tempfile.mkdtemp()
os.environ["CCT_DASH_REPORTS"] = t + "/r"; os.environ["CCT_DASH_NUDGE_LOG"] = t + "/nudges.jsonl"; os.environ["CCT_DASH_ORGS"] = t + "/orgs.json"; os.makedirs(t + "/r")
json.dump({"v": 1, "orgs": [{"org": "Gamma", "mission": "m", "fleets": ["gamma-benching", "gamma-bench-runs", "gamma-x", "gamma-y"],
                              "fleet_parents": {"gamma-bench-runs": "gamma-benching", "gamma-x": "gamma-bench-runs", "gamma-y": "nope", "gamma-benching": "gamma-benching", "zz": "gamma-benching"}},
                             {"org": "CCT", "mission": "m", "fleets": ["cct-experiments", "cct-bench-runs"], "fleet_parents": {"cct-bench-runs": "gamma-benching"}}]}, open(t + "/orgs.json", "w"))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app
ORIG_NF = app._nofleet_nudges
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:96} -> {got!r}"[:240] + ("" if ok else f"   expected {want!r}"))
os.environ.pop("CCT_REQUIRE_FLEET", None)
check("flag off: no fleet has a parent", app.fleet_parent("gamma-bench-runs"), "")
os.environ["CCT_REQUIRE_FLEET"] = "1"
check("flag on: the sub-fleet's parent", app.fleet_parent("gamma-bench-runs"), "gamma-benching")
check("a parent, a parent that is unknown to the org, a self-parent and a cross-org parent are NOT sub-fleets (one hop: a parent that is itself a sub-fleet is not followed)", [app.fleet_parent(f) for f in ("gamma-benching", "gamma-x", "gamma-y", "zz", "cct-bench-runs")], ["", "", "", "", ""])
R = lambda name, fleet, state="live", **k: {"name": name, "fleet": fleet, "state": state, "mapping_uuid": "u-" + name, **k}
ROWS = [R("gb-master", "gamma-benching"), R("qa-bench-1", "gamma-bench-runs"), R("qa-bench-2", "gamma-bench-runs", "dormant"), R("plain-agent", "plain-fleet"), R("plain-master", "plain-fleet")]
cards = app.unreported_fleets(ROWS, {})
check("no 'no report' card for a sub-fleet; the others still get one", sorted(c["fleet"] for c in cards), ["gamma-benching", "plain-fleet"])
subs = app.fleet_subs_view(ROWS)
check("sub-fleet members are grouped under the parent (live first, dormant marked)", [(u["fleet"], u["live"], u["dormant"], [m["name"] for m in u["members"]]) for u in subs["gamma-benching"]], [("gamma-bench-runs", 1, 1, ["qa-bench-1", "qa-bench-2"])])
ms = app.master_state(1e9, ROWS)
check("the parent's card carries `subs`, an unrelated card does not", ([c["fleet"] for c in ms["fleets"] if c.get("subs")], "subs" in next(c for c in ms["fleets"] if c["fleet"] == "plain-fleet")), (["gamma-benching"], False))
check("the sub-fleet has no card of its own", "gamma-bench-runs" in [c["fleet"] for c in ms["fleets"]], False)
# report nudges: a sub-fleet manager is never kicked, a normal one is
sent = []
send = lambda name, text, *a: (sent.append(name), (200, {"ok": True, "rc": 0}))[1]
app.stale_kick_text = lambda rep, now, active=True: "kick"; app.kick_grace_ok = lambda *a: True
mk = lambda name, fleet: R(name, fleet, remote=False)
app._ask_nudges = lambda *a: []; app._reply_nudges = lambda *a: []; app._nofleet_nudges = lambda *a: []
rows = [mk("bench-master", "gamma-bench-runs"), mk("plain-master", "plain-fleet")]
app.nudge_step(rows, {}, set(), 1e9, send, reports={})
check("stale/new-fleet kick: only the normal fleet's manager", sent, ["plain-master"])
sent.clear(); app._remote_stale_kicks.__globals__["_NLAST"].clear()
rr = [{"name": "farhost:bench-master", "fleet": "gamma-bench-runs", "state": "live", "remote": True}, {"name": "farhost:plain-master", "fleet": "plain-fleet", "state": "live", "remote": True}]
app._remote_stale_kicks(rr, {}, 1e9, send)
check("remote managers: same", sent, ["farhost:plain-master"])
# the no-fleet digest: the spawner is a sub-fleet agent -> the parent fleet's manager gets it instead
app._nofleet_nudges = ORIG_NF; sent2 = []
send2 = lambda name, text, *a: (sent2.append((name, text)), (200, {"ok": True, "rc": 0}))[1]
nf = [R("gb-master", "gamma-benching", org_source="fleet"), R("qa-bench-1", "gamma-bench-runs", org_source="fleet"), {**R("stray", ""), "org_source": "default", "parent": "qa-bench-1"}]
check("the no-fleet digest for a child of a bench agent goes to the parent fleet's manager", ([n for n, _ in (app._nofleet_nudges(nf, 1e6, send2), sent2)[1]], "stray" in sent2[0][1]), (["gb-master"], True))
os.environ.pop("CCT_REQUIRE_FLEET")
sent.clear(); app.nudge_step = app.nudge_step
check("flag off: no sub-fleet behaviour at all (card, kick path)", (app.fleet_subs_view(ROWS), len(app.unreported_fleets(ROWS, {}))), ({}, 3))
html = page_source()
check("the fleet profile draws the sub-fleet section (reported and no-report branches)", (html.count("${subsHtml}") + html.count("+subsHtml"), "FSUBS=j.fleet_subs" in html), (2, True))
check("the /state card draws its subs", "f.subs||[]" in app.STATE_PAGE)
print("all passed" if not bad else f"{bad} FAILED"); sys.exit(1 if bad else 0)
