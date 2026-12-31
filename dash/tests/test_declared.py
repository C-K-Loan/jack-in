#!/usr/bin/env python3
"""Tests for the declared-state rules: matching, staleness, badge mapping, needs-human, disagreement. Run: python3 tests/test_declared.py"""
import _bootstrap  # isolate the host profile/DB before importing the app
import _t
import os, sys, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app

NOW = 1_800_000_000.0
def ts(ago_s):  # status-file timestamp format, UTC
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW - ago_s))
def sf(**kw):
    d = {"session_name": "a", "identifier": "u-a", "state": "working", "reason": "doing x", "updated_at": ts(60)}
    d.update(kw); return d
REG = {"name": {"regonly": ("old role text", "2026-07-01T00:00:00Z")}, "sid": {"u-sid": ("sid role", "2026-07-01T00:00:00Z")}}

check = _t.checker("gw", width=78, want_default=False)

# ---- timestamps: UTC stamps must parse as UTC in every season (mktime-based parsing is an hour off in DST) ----
for label, when in [("winter", 1_800_000_000.0), ("summer (DST in CEST)", 1_784_000_000.0), ("the real clock now", time.time())]:
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(when - 90))
    got = (app.declared_view(app.declared_for("a", "u-a", [sf(updated_at=stamp)], REG), when) or {}).get("age_s")
    check(f"a stamp written 90 s before 'now' is 90 s old, within 1 s ({label})", abs((got if got is not None else -999) - 90) <= 1.0, True)

# ---- matching ----
S = [sf(session_name="alice", identifier="u-alice", reason="alice by uuid"),
     sf(session_name="bob", identifier="bob", reason="bob identifier is the name"),
     sf(session_name="carol", identifier="u-other", reason="carol by session_name")]
g = lambda name, uuid, st=S, reg=REG: (app.declared_for(name, uuid, st, reg) or {}).get("reason")
check("identifier == mapping uuid matches", g("renamed-alice", "u-alice"), "alice by uuid")
check("a rename does not break the uuid match (name differs, uuid wins)", g("alice-new-name", "u-alice"), "alice by uuid")
check("no uuid match -> session_name matches", g("carol", "no-such-uuid"), "carol by session_name")
check("identifier that is the session name matches by name", g("bob", ""), "bob identifier is the name")
check("uuid match wins over a different file with the same name",
      app.declared_for("alice", "u-alice", S + [sf(session_name="alice", identifier="u-zzz", reason="same name other uuid", updated_at=ts(5))], REG)["reason"], "alice by uuid")
check("two files for one uuid: newest wins", app.declared_for("x", "u1", [sf(identifier="u1", reason="old", updated_at=ts(900)), sf(identifier="u1", reason="new", updated_at=ts(10))], REG)["reason"], "new")
check("no status file -> registry by name, marked registry", (app.declared_for("regonly", "", [], REG) or {}).get("src"), "registry")
check("no status file -> registry by session id", (app.declared_for("zzz", "u-sid", [], REG) or {}).get("working_on"), "sid role")
check("status file beats registry for the same session", app.declared_for("regonly", "", [sf(session_name="regonly", identifier="regonly")], REG)["src"], "status-file")
check("nothing -> None", app.declared_for("nobody", "u-nope", [], REG), None)

# ---- INTERIM: `--on <x>` recovered from the reason while prod's agent-status has no `on` field ----
O = lambda reason, **kw: app.declared_for("a", "u-a", [sf(state="blocked", reason=reason, **kw)], REG)
check("reason 'x --on human' -> waiting_on human, token stripped", (O("need the deploy approved --on human")["waiting_on"], O("need the deploy approved --on human")["reason"]), ("human", "need the deploy approved"))
check("leading token '--on agent do X' -> parsed, stripped", (O("--on agent do X")["waiting_on"], O("--on agent do X")["reason"]), ("agent", "do X"))
check("token in the middle keeps both halves", O("waiting for review --on machine until CI ends")["reason"], "waiting for review until CI ends")
check("upper case value is accepted and lowered", O("x --on HUMAN")["waiting_on"], "human")
for v in ("human", "agent", "machine", "other"):
    check(f"--on {v} is recognised", O(f"r --on {v}")["waiting_on"], v)
check("an unknown value is not parsed and the text is left alone", (O("r --on robot")["waiting_on"], O("r --on robot")["reason"]), ("", "r --on robot"))
check("'--once human' is not the --on flag", O("run it --once human")["waiting_on"], "")
check("'foo--on human' (no word boundary before) is not the flag", O("foo--on human")["waiting_on"], "")
check("a real waiting_on field wins and the reason is untouched", (O("r --on agent", waiting_on="human")["waiting_on"], O("r --on agent", waiting_on="human")["reason"]), ("human", "r --on agent"))
check("the `on` key also wins over the reason", O("r --on agent", on="machine")["waiting_on"], "machine")
check("end to end: blocked + '--on human' in the reason => needs USER", app.declared_view(O("approve deploy --on human"), NOW)["needs_human"], True)
check("end to end: blocked + '--on agent' => not needs USER", app.declared_view(O("approve deploy --on agent"), NOW)["needs_human"], False)
check("displayed text no longer shows the flag", app.declared_view(O("approve deploy --on human"), NOW)["text"], "approve deploy")
check("no flag, no waiting_on -> unchanged", (O("plain reason")["waiting_on"], O("plain reason")["reason"]), ("", "plain reason"))

# ---- view: text precedence, staleness, badges, needs_human ----
V = lambda **kw: app.declared_view(app.declared_for("a", "u-a", [sf(**kw)], REG), NOW)
check("task beats reason when present", V(task="the task", reason="the reason")["text"], "the task")
check("reason is used when there is no task", V()["text"], "doing x")
check("registry text is labeled stale, never fresh", app.declared_view(app.declared_for("regonly", "", [], REG), NOW)["stale"], "registry")
for ago, want in [(60, "fresh"), (7200, "fresh"), (7201, "old"), (86400, "old"), (86401, "stale")]:
    check(f"age {ago}s -> {want} (grey after 2h, struck after 24h; boundaries inclusive of the lower class)", V(updated_at=ts(ago))["stale"], want)
for st in ("working", "waiting", "blocked", "idle", "done", "WORKING"):
    check(f"known state {st!r} maps to a badge", V(state=st)["badge"], st.lower())
for st in ("active", "ready_for_review", ""):
    v = V(state=st)
    check(f"unknown state {st!r} gets no badge but keeps the raw text", (v["badge"], v["raw_state"]), ("", st))
check("waiting_on human is kept", V(state="blocked", waiting_on="human")["waiting_on"], "human")
check("waiting_on is also read from the key 'on'", app.declared_view(app.declared_for("a", "u-a", [{**sf(state="blocked"), "on": "human"}], REG), NOW)["waiting_on"], "human")
check("blocked on human => needs USER", V(state="blocked", waiting_on="human")["needs_human"], True)
check("blocked on agent => not needs USER", V(state="blocked", waiting_on="agent")["needs_human"], False)
check("blocked with no waiting_on => not needs USER", V(state="blocked")["needs_human"], False)
check("waiting on human is NOT the needs-human signal (only blocked is)", V(state="waiting", waiting_on="human")["needs_human"], False)

# ---- disagreement (no judgement; both directions; 30 min boundary is strict) ----
D = lambda obs, pane, **kw: app.disagreement(obs, pane, V(**kw))
check("observed working + declared idle 31 min -> marker", D("working", None, state="idle", updated_at=ts(31 * 60)) is not None, True)
check("observed working + declared idle exactly 30 min -> no marker", D("working", None, state="idle", updated_at=ts(1800)), None)
check("observed working + declared idle 5 min -> no marker (a normal lag)", D("working", None, state="idle", updated_at=ts(300)), None)
check("declared working + pane idle 31 min -> marker", D("idle", 31 * 60, state="working") is not None, True)
check("declared working + pane idle exactly 30 min -> no marker", D("idle", 1800, state="working"), None)
check("declared working + observed working -> agree, no marker", D("working", 0, state="working"), None)
check("declared working + pane unknown idle time -> no marker (never guess)", D("idle", None, state="working"), None)
check("declared working + observed input-busy -> no marker", D("input-busy", 9999, state="working"), None)
check("a STALE (>24h) working claim is not reported as a disagreement", D("idle", 9999, state="working", updated_at=ts(90000)), None)
check("registry text never produces a disagreement", app.disagreement("working", 9999, app.declared_view(app.declared_for("regonly", "", [], REG), NOW)), None)
check("marker carries both values for the hover", D("idle", 45 * 60, state="working"), {"observed": "idle, pane quiet 45 min", "declared": "working"})

# ---- mutations: each rule must be load-bearing ----
saved = app.DISAGREE_S; app.DISAGREE_S = 10 ** 9
check("mutation: raising DISAGREE_S silences the marker", D("working", None, state="idle", updated_at=ts(31 * 60)), None)
app.DISAGREE_S = saved
saved = app.GREY_AFTER_S; app.GREY_AFTER_S = 10 ** 9; app.STRIKE_AFTER_S = 10 ** 9
check("mutation: raising the staleness limits makes a 3-day-old claim 'fresh'", V(updated_at=ts(3 * 86400))["stale"], "fresh")
app.GREY_AFTER_S = saved; app.STRIKE_AFTER_S = 24 * 3600
for lbl, kw, want in [("working claim 29 min old is not overdue", dict(updated_at=ts(29*60)), False), ("working claim 31 min old is overdue", dict(updated_at=ts(31*60)), True),
                      ("idle claim 31 min old is not overdue", dict(state="idle", updated_at=ts(31*60)), False)]:
    check(lbl, app.declared_view(app.declared_for("a", "u-a", [sf(**kw)], REG), NOW)["overdue"], want)
# ---- the status index gives exactly the linear scan's answer (rows x statuses scans were half of every /api/state build) ----
import random
random.seed(7)
IDS = ["a", "b", "c", "u-a", "u-b", None, 5, ""]
SS = [{"session_name": random.choice(IDS), "identifier": random.choice(IDS), "reason": f"r{i}", "state": "working",
       "updated_at": ts(random.choice([10, 10, 20, 30]))} for i in range(40)] + [{"reason": "bare"}, {"session_name": ["x"], "identifier": True, "reason": "odd"}]
SIDX = app.status_index(SS)
same = all(app.declared_for(n, u, SS, REG) == app.declared_for(n, u, SS, REG, SIDX)
           for n in ["a", "b", "c", "zz", "", 5, None, "u-a"] for u in [None, "", "u-a", "u-b", "nope", "c"])
check("declared_for through the index == the linear scan (ties, bad types, empty names)", same, True)
check("a host's empty status list indexes to nothing", app.declared_for("a", None, [], None, app.status_index([])), None)
check("_hidx builds one host's index once", (lambda c: (app._hidx(c, "h", {"h": SS}) is app._hidx(c, "h", {"h": []})))({}), True)

# ---- a registry file with a bad row or a bad "agents" must not break the roster (other rows stay) ----
import json, tempfile
with tempfile.TemporaryDirectory() as rd:
    for i, agents in enumerate(["text", ["x"], {"junk": "text", "a": {"name": "a", "working_on": "task"}}]):
        with open(os.path.join(rd, f"{i}.json"), "w") as fh:
            json.dump({"agents": agents}, fh)
    from srv import declared
    saved_glob, app.REG_GLOB = app.REG_GLOB, os.path.join(rd, "*.json")
    saved_new, declared.REG_GLOB_NEW = declared.REG_GLOB_NEW, ""   # the new roster name too: never this machine's own files
    app._DC["reg"] = (0, None)
    check("a bad registry row or file is skipped", list(app.load_registry()["name"]), ["a"])
    app.REG_GLOB, declared.REG_GLOB_NEW = saved_glob, saved_new
    app._DC["reg"] = (0, None)

print("\nFAILED:", check.bad) if check.bad else print("\nall passed")
check.finish()