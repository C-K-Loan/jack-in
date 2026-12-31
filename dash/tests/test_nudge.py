#!/usr/bin/env python3
"""Tests for the manager auto-nudge rule and its dedup/log. send is always mocked. Run: python3 tests/test_nudge.py"""
import _bootstrap  # isolate the host profile/DB before importing the app
import os, sys, tempfile, time, json
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
d = tempfile.mkdtemp()
os.environ["CCT_DASH_NUDGE_LOG"] = os.path.join(d, "n.jsonl")
import app
app.NUDGE_LOG = os.environ["CCT_DASH_NUDGE_LOG"]
app.REPORT_DIR = os.path.join(d, "reports"); os.makedirs(app.REPORT_DIR)   # hermetic: never read the real report dir

bad = 0
def check(label, got, want):
    global bad
    ok = got == want
    bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:78} -> {got!r}" + ("" if ok else f"   expected {want!r}"))

NOW = 1_800_000_000.0
W = app.NUDGE_WIN_S
R = app.NUDGE_REPEAT_S
B = NOW - 1000   # every msg_ts below is B + n: later than a status stamp of W + 60 s ago? NO: NOW-1860 < B+100, so activity counts as 'since the stamp'
def S(*moves):  # samples every 4 min ending at NOW; msg_ts values given oldest first
    n = len(moves); return [(NOW - (n - 1 - i) * 240, None if m is None else B + m) for i, m in enumerate(moves)]   # (msg_ts as real epochs: B + the small number)
due = app.nudge_due
check("2 advances + stale stamp -> due", due(S(100, 200, 300), W + 60, None, NOW), True)
check("1 advance + stale stamp -> due (USER rule: ANY activity earns the kick)", due(S(100, 100, 300), W + 60, None, NOW), True)
check("no advance (stalled) -> not due", due(S(100, 100, 100, 100), W + 60, None, NOW), False)
check("status stamp updated inside the window -> not due", due(S(100, 200, 300), W - 60, None, NOW), False)
check("no status file at all counts as no change -> due", due(S(100, 200, 300), None, None, NOW), True)
check("nudged 10 min ago -> not due (hard dedup)", due(S(100, 200, 300), W + 60, NOW - 600, NOW), False)
check("nudged 31 min ago -> still not due (max 1 per 2 h)", due(S(100, 200, 300), W + 60, NOW - W - 60, NOW), False)
check("nudged 2 h + 1 min ago, new activity after it -> due", due(S(100, 200, 300), R + 60, NOW - R - 60, NOW), True)
check("status stamp OLD but the agent has done nothing since it (it moved, but its newest message is older than the stamp) -> not due", due([(NOW - 240, NOW - W - 700), (NOW, NOW - W - 600)], W + 60, None, NOW), False)
check("... and one new message after the stamp -> due", due([(NOW - 240, NOW - W - 600), (NOW, NOW - W - 30)], W + 60, None, NOW), True)
check("activity INSIDE the 120s settle after our own nudge is not evidence", due([(NOW - R - 5 + 30, B + 1), (NOW - R - 5 + 90, B + 2), (NOW - 300, B + 2)], W + 60, NOW - R - 5, NOW), False)
check("activity well after the settle IS evidence (1 move suffices)", due([(NOW - 700, B + 1), (NOW - 600, B + 2), (NOW - 300, B + 2)], W + 60, NOW - R - 5, NOW), True)
check("None msg_ts samples ignored", due(S(None, None, None), W + 60, None, NOW), False)
check("old samples outside the window ignored", due([(NOW - W - 400, B + 1), (NOW - W - 300, B + 2), (NOW - W - 200, B + 3), (NOW, B + 3)], W + 60, None, NOW), False)

json.dump({"v": 1, "fleet": "g", "manager": "delta-master", "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW + 90000)), "cooking": "x", "roadmap": [], "lanes": [], "needs_human": []}, open(app.REPORT_DIR + "/g.json", "w"))   # a fresh report for fleet g: the activity arms below must not be pre-empted by the stale kick
rows = [{"name": "delta-master", "mapping_uuid": "u1", "fleet": "g", "state": "live", "msg_ts": 1},
        {"name": "worker", "mapping_uuid": "u2", "fleet": "g", "state": "live", "msg_ts": 1},
        {"name": "pin-me", "mapping_uuid": "u3", "fleet": "h", "state": "live", "msg_ts": 1},
        {"name": "other-pinned", "mapping_uuid": "u4", "fleet": "g", "state": "live"},
        {"name": "dorm-manager", "mapping_uuid": "u5", "fleet": "i", "state": "dormant"},
        {"name": "far-manager", "mapping_uuid": "u6", "fleet": "j", "state": "live", "remote": True}]
check("managers: -master, pinned member of a manager-less fleet; not workers/dormant/remote/pinned-in-fleet-with-manager",
      sorted(r["name"] for r in app.manager_rows(rows, {"u3", "u4"})), ["delta-master", "pin-me"])

sent = []
def fake(name, text, now=False, human=False, park=False):
    sent.append((name, text, now, human, park)); return 200, {"ok": True, "rc": 0, "label": "delivered and verified"}
mgr = [{"name": "delta-master", "mapping_uuid": "u1", "fleet": "g", "state": "live", "msg_ts": 0}]
out = []
for i in range(5):  # one sample per 4 min, activity moves every time, status stamp 2 h old
    mgr[0]["msg_ts"] = NOW - 1000 + i
    st = [{"session_name": "delta-master", "identifier": "u1", "state": "working", "reason": "x", "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW - 7200))}]
    out += app.nudge_step(mgr, st, set(), NOW + i * 240, fake)
check("nudged exactly once over 5 samples", (out, len(sent)), (["delta-master"], 1))
check("plain send: never --fast/--high, not human, not parked", sent[0][2:], (False, False, False))
check("text asks for cct agent-status", sent[0][1] == app.NUDGE_TEXT == "Status is stale (>2 h): refresh cct agent-status + cct fleet-report set." and "\n" not in sent[0][1] and len(sent[0][1]) < 100, True)
rec = [json.loads(x) for x in open(app.NUDGE_LOG)]
check("logged with name, rc, stamp age, moves", (rec[0]["name"], rec[0]["rc"], rec[0]["stamp_age_s"] >= 7000, rec[0]["moves"] >= 1), ("delta-master", 0, True, True))
app._NLAST.clear(); app.nudge_load_last()
check("dedup survives a restart (re-read from the log)", "u1" in app._NLAST, True)

# rc3 still counts as the attempt: no retry inside the window
app._NSAMP.clear(); app._NLAST.clear(); sent.clear()
def refused(name, text, now=False, human=False, park=False):
    sent.append(name); return 200, {"ok": False, "rc": 3, "label": "refused"}
for i in range(8):
    mgr[0]["msg_ts"] = NOW - 1000 + 200 + i
    app.nudge_step(mgr, st, set(), NOW + 10000 + i * 240, refused)
check("rc3: one attempt per window, no retry", len(sent), 1)
# a nudge that could NOT be typed (host unreachable / still loading) is retried quietly after NUDGE_RETRY_S, not after the whole window
app._NSAMP.clear(); app._NLAST.clear(); sent.clear()
def unreach(name, text, now=False, human=False, park=False):
    sent.append(name); return 409, {"ok": False, "unreachable": True, "error": "host unreachable: x. NOTHING was typed or sent. Retry when it is back"}
for i in range(8):
    mgr[0]["msg_ts"] = NOW - 1000 + 300 + i
    app.nudge_step(mgr, st, set(), NOW + 20000 + i * 240, unreach)
check("unreachable host: retried after ~5 min (not one per 30 min window), not every pass", 2 <= len(sent) <= 4, True)
app._NSAMP.clear(); app._NLAST.clear(); sent.clear()
def loading(name, text, now=False, human=False, park=False):
    sent.append(name); return 503, {"ok": False, "loading": True, "error": "still loading"}
for i in range(8):
    mgr[0]["msg_ts"] = NOW - 1000 + 400 + i
    app.nudge_step(mgr, st, set(), NOW + 30000 + i * 240, loading)
check("503 still-loading is retried the same way", 2 <= len(sent) <= 4, True)
check("send exception is contained and logged", app.nudge_step(mgr, st, set(), NOW + 99999, lambda *a: (_ for _ in ()).throw(RuntimeError("boom"))) in ([], ["delta-master"]), True)

# ---- stale-report kick (#90): a LIVE manager whose report is missing/stale/incomplete gets ONE targeted nudge, daily, on top of the 30-min cap
app._NSAMP.clear(); app._NLAST.clear(); app._SLAST.clear(); sent.clear()
open(app.NUDGE_LOG, "w").close()
mg = [{"name": "sc-manager", "mapping_uuid": "u9", "fleet": "sc", "state": "live", "msg_ts": NOW + 200000 - 3600}]   # a (constant) message an hour before T0: real activity after any report older than that
def ok_send(name, text, now=False, human=False, park=False):
    sent.append((name, text)); return 200, {"ok": True, "rc": 0}
T0 = NOW + 200000
fresh = {"ts": T0 - 600, "cooking": "x"}
check("fresh complete report: no kick", (app.nudge_step(mg, [], set(), T0, ok_send, {"sc": fresh}), len(sent)), ([], 0))
check("text: stale names the age, missing names the absence, no cooking names the field",
      [w in (app.stale_kick_text(r, T0) or "") for r, w in (({"ts": T0 - 3 * 86400, "cooking": "x"}, "72h old"), (None, "NO fleet report"), ({"ts": T0, "cooking": ""}, "no `cooking` line"))], [True, True, True])
_n0 = len(sent)
check("a daily publisher's report 24h30m old (just before its next run) is NOT stale: no kick", (app.nudge_step(mg, [], set(), T0, ok_send, {"sc": {"ts": T0 - 24 * 3600 - 1800, "cooking": "x"}}), len(sent) - _n0), ([], 0))
check("the threshold is 25 h", app.STALE_KICK_S, 25 * 3600)
app._NLAST.clear(); app._SLAST.clear(); app._KICKED.clear()
r = app.nudge_step(mg, [], set(), T0, ok_send, {"sc": {"ts": T0 - 3 * 86400, "cooking": "x"}})
check("a 3-day-stale report kicks its live manager once, naming the age and the verb", (r, len(sent), "72h old" in sent[-1][1] and "cct fleet-report set" in sent[-1][1]), (["sc-manager"], 1, True))
check("logged as kind=stale", [json.loads(x).get("kind") for x in open(app.NUDGE_LOG)][-1], "stale")
for i in range(1, 30):   # every 4 minutes for 2 h: nothing more (daily repeat + 30-min cap)
    app.nudge_step(mg, [], set(), T0 + i * 240, ok_send, {"sc": {"ts": T0 - 3 * 86400, "cooking": "x"}})
check("no repeat inside a day", len(sent), 1)
mg[0]["msg_ts"] = T0 + 7200   # real activity after the kick (the kick and its reply are not)
check("a day later it repeats", app.nudge_step(mg, [], set(), T0 + 86400 + 60, ok_send, {"sc": {"ts": T0 - 3 * 86400, "cooking": "x"}}), ["sc-manager"])
app._NLAST.clear(); app._SLAST.clear(); app.nudge_load_last()
check("the daily repeat survives a restart (re-read from the log)", "u9" in app._SLAST, True)
app._NLAST.clear(); app._SLAST.clear(); n0 = len(sent)
check("a manager with no fleet is never stale-kicked", app.nudge_step([{**mg[0], "fleet": ""}], [], set(), T0 + 9e5, ok_send, {}), [])
check("the kick is remembered per fleet for the card (and re-read from the log)", (app._KICKED.get("sc") is not None, (app._KICKED.clear(), app.nudge_load_last(), "sc" in app._KICKED)[2]), (True, True))
check("a missing report: no kick while the fleet is new (15 min grace)", app.nudge_step(mg, [], set(), T0 + 9e5 - 1000, ok_send, {}), [])
check("a missing report kicks a live manager once the grace is over", app.nudge_step(mg, [], set(), T0 + 9e5, ok_send, {}), ["sc-manager"])

# ---- #105: remote managers (host:name) get the stale kick through the relay; activity nudge stays local-only
app._NSAMP.clear(); app._NLAST.clear(); app._SLAST.clear(); app._KICKED.clear(); sent.clear(); open(app.NUDGE_LOG, "w").close()
rmr = [{"name": "host-b:web2-master", "fleet": "web2", "state": "live", "remote": True, "msg_ts": 1},
       {"name": "host-b:soc-worker", "fleet": "web2", "state": "live", "remote": True},
       {"name": "host-b:dorm-master", "fleet": "dm", "state": "dormant", "remote": True},
       {"name": "host-b:nof-master", "fleet": "", "state": "live", "remote": True}]
T1 = NOW + 400000
rmr[0]["msg_ts"] = T1 - 3600   # a message in the fleet after the 5-day-old report
stale = {"ts": T1 - 5 * 86400, "cooking": "x", "manager": "web2-master"}
check("a stale report kicks the REMOTE manager by its host:name, once", (app.nudge_step(rmr, [], set(), T1, ok_send, {"web2": stale, "dm": None, "": None}), [s[0] for s in sent]), (["host-b:web2-master"], ["host-b:web2-master"]))
check("not workers, dormant, or fleet-less rows; logged remote+stale", (len(sent), [(json.loads(x)["kind"], json.loads(x).get("remote")) for x in open(app.NUDGE_LOG)]), (1, [("stale", True)]))
app.nudge_step(rmr, [], set(), T1 + 3600, ok_send, {"web2": stale})
check("no repeat inside a day", len(sent), 1)
check("fresh report: no kick", app.nudge_step(rmr, [], set(), T1 + 2 * 86400, ok_send, {"web2": {"ts": T1 + 2 * 86400 - 60, "cooking": "x", "manager": "web2-master"}}), [])
app._SLAST.clear(); app._NLAST.clear()
check("a report that names ANOTHER manager is not chased through this row", app.nudge_step(rmr, [], set(), T1 + 9e5, ok_send, {"web2": {**stale, "manager": "other-master"}}), [])
app._SLAST.clear(); app._NLAST.clear()
app.nudge_step(rmr, [], set(), T1 + 9e5 - 1000, ok_send, {})   # the fleet is new: the grace clock starts here
check("a missing report kicks the remote manager of that fleet (after the grace)", app.nudge_step(rmr, [], set(), T1 + 9e5, ok_send, {}), ["host-b:web2-master"])
# ---- stale-ask nudge (USER 2026-11-21): one per item per day, live managers only
app._NSAMP.clear(); app._NLAST.clear(); app._SLAST.clear(); app._ILAST.clear(); sent.clear(); open(app.NUDGE_LOG, "w").close()
A0 = T1 + 5e6
mg[0]["msg_ts"] = A0 - 3600   # real activity after every item was last confirmed
ra = {"ts": A0 - 60, "cooking": "x", "manager": "sc-manager",
      "needs_human": [{"item": "old ask", "checked": A0 - 4 * 86400}, {"item": "fresh ask", "checked": A0 - 3600}, {"item": "legacy", "checked": None, "since": A0 - 9 * 86400}],
      "roadmap": [{"item": "blocked old", "state": "blocked", "checked": A0 - 5 * 86400}, {"item": "active old", "state": "active", "checked": A0 - 9 * 86400}]}
check("stale_asks: only needs + BLOCKED roadmap rows over 3d", [(k, i) for k, i, c, _r in app.stale_asks(ra, A0)], [("needs", "old ask"), ("needs", "legacy"), ("road", "blocked old")])
r = app.nudge_step(mg, [], set(), A0, ok_send, {"sc": ra})
check("ONE message per manager per pass: the first pass sends a single ask", (r, len(sent)), (["sc-manager"], 1))
for k in (1, 2): app.nudge_step(mg, [], set(), A0 + 240 * k, ok_send, {"sc": ra})
check("one nudge per stale item to the live manager (drained over three passes)", len(sent), 3)
check("text names the item, the re-confirm verb and the drop verb", ("'old ask'" in sent[0][1] and "--needs-check 'old ask'" in sent[0][1] and "--needs-human" not in sent[0][1] and "--needs-done 'old ask'" in sent[0][1], "--roadmap-check 'blocked old'" in sent[2][1] and "--roadmap-drop" in sent[2][1]), (True, True))
check("logged as kind=ask with the item", [(json.loads(x)["kind"], json.loads(x)["item"]) for x in open(app.NUDGE_LOG)][:1], [("ask", "old ask")])
# an item longer than the parser's cap is shortened on read: the nudge must name it by `#id`
# (the id of the UNSHORTENED text, same hash as cct/fleetreport.py item_id), never quote the cut text
long_item = "Pick orgs for the new supabase-security-review project " + "x" * 150
cl = app.clean_report({"v": 1, "needs_human": [{"item": long_item, "since": "2026-11-01T00:00:00Z"}, {"item": "short one"}], "roadmap": [{"item": long_item, "state": "blocked"}]}, "sc", "")
check("clean_report: a cut row is referenced by #id, a whole row by its text", ([x["ref"] for x in cl["needs_human"]], cl["roadmap"][0]["ref"]), (["#" + app._item_id(long_item), "short one"], "#" + app._item_id(long_item)))
check("the id is sha1[:8] of the full text (pinned with test_frp: abc -> a9993e36)", app._item_id("abc"), "a9993e36")
txt = app.stale_ask_text("needs", cl["needs_human"][0]["item"], 0, A0, cl["needs_human"][0]["ref"])
check("the nudge carries the #id, not the shortened text", ("--needs-check '#" + app._item_id(long_item) + "'" in txt, "--needs-done '#" + app._item_id(long_item) + "'" in txt, "--needs-check 'Pick orgs" in txt), (True, True, False))
check("stale_asks hands the ref through", [r for k, i, c, r in app.stale_asks({"needs_human": cl["needs_human"]}, A0 + 9e9)][0], "#" + app._item_id(long_item))
n = len(sent)
app.nudge_step(mg, [], set(), A0 + 4 * 3600, ok_send, {"sc": ra})
check("no repeat inside a day", len(sent), n)
app._ILAST.clear(); app.nudge_load_last()
check("the daily cap survives a restart", len(app._ILAST), 3)
app.nudge_step(mg, [], set(), A0 + 4 * 3600, ok_send, {"sc": ra})
check("...still no repeat after the restart", len(sent), n)
mg[0]["msg_ts"] = A0 + 86000   # and more activity after the three asks went out
check("a day later it asks again (one per pass: three passes)", sum(len(app.nudge_step(mg, [], set(), A0 + 86400 + 60 + 240 * k, ok_send, {"sc": {**ra, "ts": A0 + 86000}})) for k in range(3)), 3)
# the ask goes to its OWNER (the row's agent = its writer unless --needs-agent), the fleet manager only when the owner is not live
app._ILAST.clear(); open(app.NUDGE_LOG, "w").close(); sent.clear()
own = {**ra, "needs_human": [{"item": "mail-hub send: yes or no?", "checked": A0 - 4 * 86400, "agent": "infra-master"},
                           {"item": "gone owner", "checked": A0 - 4 * 86400, "agent": "ex-dev"},
                           {"item": "no agent field", "checked": A0 - 4 * 86400},
                           {"item": "remote owner", "checked": A0 - 4 * 86400, "agent": "rdev"}], "roadmap": []}
rows_o = mg + [{"name": "infra-master", "fleet": "infra", "state": "live", "mapping_uuid": "u-im"}, {"name": "ex-dev", "fleet": "sc", "state": "dormant"},
               {"name": "host-b:rdev", "fleet": "sc", "state": "live", "remote": True}]
app.nudge_step(rows_o, [], set(), A0, ok_send, {"sc": own})
check("ask routing: owner live -> owner; dormant owner / no agent field -> fleet manager; remote owner by bare name",
      [(d["item"][:12], d["name"]) for d in map(json.loads, open(app.NUDGE_LOG)) if d.get("kind") == "ask"][:3],
      [("mail-hub sen", "infra-master"), ("gone owner", "sc-manager"), ("remote owner", "host-b:rdev")])   # 'no agent field' also goes to sc-manager: one message per manager per pass, so it waits for the next pass
app._ILAST.clear(); open(app.NUDGE_LOG, "w").close()
app.nudge_step(rows_o, [], set(), A0 + 9e5, ok_send, {"sc": {**own, "needs_human": [own["needs_human"][3]]}})
check("a remote owner is addressed as host:name", [d["name"] for d in map(json.loads, open(app.NUDGE_LOG)) if d.get("kind") == "ask"], ["host-b:rdev"])
app._ILAST.clear(); open(app.NUDGE_LOG, "w").close(); sent.clear()
# a REFUSED send (429: the manager's dash queue is full) does not spend the day: it retries after ASK_RETRY_S, and a restart does not count it either
app._ILAST.clear(); open(app.NUDGE_LOG, "w").close(); sent.clear()
one = {**ra, "needs_human": [{"item": "a=b 5%", "checked": A0 - 4 * 86400}], "roadmap": []}
def refuse(name, text, now=False, human=False, park=False):
    sent.append((name, text)); return 429, {"ok": False, "error": "queue full"}
app.nudge_step(mg, [], set(), A0, refuse, {"sc": one})
check("refused send: sent once", len(sent), 1)
app.nudge_step(mg, [], set(), A0 + 60, refuse, {"sc": one})
check("refused send: not retried inside ASK_RETRY_S", len(sent), 1)
app.nudge_step(mg, [], set(), A0 + app.ASK_RETRY_S + 60, ok_send, {"sc": one})
check("refused send: retried after ASK_RETRY_S, and the item with '=' is quoted whole", (len(sent), "--needs-check 'a=b 5%'" in sent[-1][1]), (2, True))
app._ILAST.clear(); app.nudge_load_last()
check("restart: the refused attempt did not spend the day, the delivered one did", [k for k in app._ILAST], [("sc", "needs", "a=b 5%")])
dorm = [{**mg[0], "state": "dormant"}]
app._ILAST.clear(); n = len(sent)
check("a dormant manager is never asked", (app.nudge_step(dorm, [], set(), A0 + 9e5, ok_send, {"sc": ra}), len(sent) - n), ([], 0))
app._ILAST.clear()
many = {**ra, "ts": A0 + 2e6, "needs_human": [{"item": f"i{i}", "checked": 1.0} for i in range(7)], "roadmap": []}
n = len(sent); app.nudge_step(mg, [], set(), A0 + 2e6, ok_send, {"sc": many})
check("ONE message per manager per pass (was 3 items): the rest follow on the next passes", (len(sent) - n, (app.nudge_step(mg, [], set(), A0 + 2e6 + 240, ok_send, {"sc": many}), len(sent) - n)[1]), (1, 2))
check("clean_report: checked falls back to since, roadmap too", (app.clean_report({"v": 1, "needs_human": [{"item": "a", "since": "2026-11-01T00:00:00Z"}, {"item": "b", "checked": "2026-11-02T00:00:00Z", "since": "2026-11-01"}]}, "f", "")["needs_human"][0]["checked"] == app._iso("2026-11-01T00:00:00Z"), app.clean_report({"v": 1, "needs_human": [{"item": "b", "checked": "2026-11-02T00:00:00Z"}]}, "f", "")["needs_human"][0]["checked"] == app._iso("2026-11-02")), (True, True))
os.environ.pop("CCT_DASH_NUDGE", None)
check("test instance (port != 8765) never nudges by default", (app.PORT != 8765) and app.nudge_enabled() is False or app.PORT == 8765, True)
print("FAILED" if bad else "all ok", bad)
sys.exit(1 if bad else 0)
