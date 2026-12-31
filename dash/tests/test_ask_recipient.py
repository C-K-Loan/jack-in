#!/usr/bin/env python3
"""A stale-ask nudge goes to the ask's OWNER (`agent`), else to the manager the fleet's REPORT names, and only when that one is not live to another manager-named row of the fleet (the home-infra bug: ops-master filed
the report, mac-manager sat in the same fleet and got the nudges). Local and host:name rows. Fake clock, fake send."""
import _bootstrap  # isolate the host profile/DB before importing the app
import _t
import os, sys, tempfile
t = tempfile.mkdtemp()
os.environ["CCT_DASH_NUDGE_LOG"] = t + "/nudges.jsonl"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app
check = _t.checker("gw", width=96, cut=240)
NOW = 2e9
old = NOW - 20 * 86400
R = lambda name, fleet, state="live", **k: {"name": name, "fleet": fleet, "state": state, "mapping_uuid": "u-" + name, **k}
rep = lambda mgr, **extra: {"manager": mgr, "roadmap": [{"item": "Move claude-backup off dump", "state": "blocked", "checked": old, **extra}], "needs_human": []}
sent = []
def send(name, text, *a):
    sent.append(name); return 200, {"ok": True, "rc": 0}
def run(rows, reports):
    sent.clear(); app._ILAST.clear()
    app._ask_nudges(rows, set(), reports, NOW, send)
    return list(sent)
# the bug: the report names ops-master (remote host-b2), mac-manager (remote mac) is also manager-named in the fleet and comes first
rows = [R("mac:mac-manager", "home-infra", remote=True), R("host-b2:ops-master", "home-infra", remote=True)]
check("remote: the nudge goes to the report's manager, not the first manager-named row", run(rows, {"home-infra": rep("ops-master")}), ["host-b2:ops-master"])
rows = [R("mac-manager", "home-infra"), R("ops-master", "home-infra")]
check("local: same", run(rows, {"home-infra": rep("ops-master")}), ["ops-master"])
check("the row order does not matter", run(list(reversed(rows)), {"home-infra": rep("ops-master")}), ["ops-master"])
check("the report's manager is not manager-NAMED: still the one chosen (it files the report)", run([R("a-master", "f"), R("the-lead", "f")], {"f": rep("the-lead")}), ["the-lead"])
check("the report's manager is not live: the other manager-named row of the fleet takes it", run([R("mac-manager", "home-infra"), R("ops-master", "home-infra", state="dormant")], {"home-infra": rep("ops-master")}), ["mac-manager"])
check("an ask with its own live `agent` still goes to that agent first", run([R("mac-manager", "home-infra"), R("ops-master", "home-infra"), R("owner-x", "home-infra")], {"home-infra": rep("ops-master", agent="owner-x")}), ["owner-x"])
check("a report naming nobody keeps the old behaviour (first manager-named row)", run([R("mac-manager", "home-infra"), R("ops-master", "home-infra")], {"home-infra": rep("")}), ["mac-manager"])
check("one nudge per item, not one per manager row", len(run([R("mac-manager", "home-infra"), R("ops-master", "home-infra")], {"home-infra": rep("ops-master")})), 1)
print("all passed" if not check.bad else f"{check.bad} FAILED"); sys.exit(1 if check.bad else 0)
