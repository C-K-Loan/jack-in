"""CHILDREN: `cct wait --children` blocks on spawned sessions; orphans are countable."""

from __future__ import annotations

import io
import json

import pytest

from cct import children, cli
from cct import status as status_mod
from cct.config import Config
from cct.errors import CctError


class World:
    def __init__(self, live):
        self.live = set(live)

    def has_live(self, name):
        return name in self.live


@pytest.fixture
def rig(tmp_path, monkeypatch):
    cfg = Config.from_env(
        {"HOME": str(tmp_path), "CCT_TEST_MODE": "1", "CCT_DIR": str(tmp_path / ".cct")}
    )
    r = type("R", (), {})()
    r.cfg, r.maps, r.states, r.now, r.live = cfg, {}, {}, [0.0], set()
    r.turns, r.on = {}, {}
    monkeypatch.setattr(children.mapping_mod, "load_all_listing", lambda c, **k: r.maps)
    monkeypatch.setattr(
        status_mod,
        "record",
        lambda c, n, u="": (
            {"state": r.states[n], "turn": r.turns.get(n, 0), "on": r.on.get(n, "")}
            if n in r.states
            else {}
        ),
    )
    r.world = lambda: World(r.live)

    def add(name, spawned_by="", parent_cct_uuid="", live=True):
        r.maps[name] = {
            "cct_uuid": f"id-{name}",
            "spawned_by": spawned_by,
            "parent_cct_uuid": parent_cct_uuid,
        }
        if live:
            r.live.add(name)

    r.add = add
    r.clock = lambda: r.now[0]

    def sleep(s):
        r.now[0] += s
        if r.on_tick:
            r.on_tick(r.now[0])

    r.on_tick = None
    r.sleep = sleep
    return r


def _wait(r, **kw):
    out = io.StringIO()
    kw.setdefault("timeout", 100)
    rc = children.wait(r.cfg, r.world(), "boss", clock=r.clock, sleep=r.sleep, out=out, **kw)
    return rc, out.getvalue()


def test_chl_01_children_are_spawned_and_branched_sessions(rig):
    rig.add("boss")
    rig.add("w1", spawned_by="id-boss")
    rig.add("w2", parent_cct_uuid="id-boss")
    rig.add("other", spawned_by="id-someone")
    assert [c["name"] for c in children.children_of(rig.cfg, "boss")] == ["w1", "w2"]


def test_chl_02_all_waits_for_every_child(rig):
    rig.add("boss")
    rig.add("w1", spawned_by="id-boss")
    rig.add("w2", spawned_by="id-boss")
    rig.states.update(w1="done", w2="working")
    rig.on_tick = lambda t: rig.states.update(w2="done") if t >= 20 else None
    rc, out = _wait(rig)
    assert rc == 0
    assert rig.now[0] >= 20


def test_chl_03_any_returns_on_the_first(rig):
    rig.add("boss")
    rig.add("w1", spawned_by="id-boss")
    rig.add("w2", spawned_by="id-boss")
    rig.states.update(w1="working", w2="done")
    rc, _ = _wait(rig, mode="any")
    assert rc == 0
    assert rig.now[0] == 0


def test_chl_04_timeout_is_rc_124_and_names_the_stragglers(rig):
    rig.add("boss")
    rig.add("w1", spawned_by="id-boss")
    rig.states.update(w1="working")
    rc, out = _wait(rig, timeout=30)
    assert rc == children.EXIT_TIMEOUT == 21
    assert "w1" in out


def test_chl_04b_a_blocked_child_returns_needs_answer_at_once(rig):
    rig.add("boss")
    rig.add("w1", spawned_by="id-boss")
    rig.add("w2", spawned_by="id-boss")
    rig.states.update(w1="working", w2="blocked")
    rc, out = _wait(rig)
    assert rc == children.EXIT_NEEDS_ANSWER == 20
    assert rig.now[0] == 0 and "w2" in out


def test_chl_04c_children_that_never_published_are_no_signal_not_timeout(rig):
    rig.add("boss")
    rig.add("w1", spawned_by="id-boss")  # no status record at all
    rc, out = _wait(rig, timeout=30)
    assert rc == children.EXIT_NO_SIGNAL == 23
    assert "no status" in out


def test_chl_04d_codes_clear_of_the_send_language():
    codes = {children.EXIT_NEEDS_ANSWER, children.EXIT_TIMEOUT, children.EXIT_REFUSED}
    assert codes | {children.EXIT_NO_SIGNAL} == {20, 21, 22, 23}
    assert not codes & {1, 2, 3, 4, 5, 6, 8, 9}


def test_chl_04e_help_lists_the_codes():
    out = io.StringIO()
    assert children.run(None, None, children.parse(["--help"]), out=out) == 0
    assert "20" in out.getvalue() and "23" in out.getvalue()


def test_chl_05_an_exited_child_counts_as_finished(rig):
    rig.add("boss")
    rig.add("w1", spawned_by="id-boss", live=False)
    rc, out = _wait(rig)
    assert rc == 0
    assert "exited" in out


def test_chl_06_no_children_is_rc_1(rig):
    rig.add("boss")
    rc, out = _wait(rig)
    assert rc == children.EXIT_REFUSED == 22
    assert "no children" in out


def test_chl_07_each_wait_leaves_a_latency_row(rig):
    rig.add("boss")
    rig.add("w1", spawned_by="id-boss")
    rig.states.update(w1="working")
    rig.on_tick = lambda t: rig.states.update(w1="done") if t >= 10 else None
    _wait(rig)
    row = json.loads(open(children.metrics_path(rig.cfg)).read().splitlines()[-1])
    assert row["name"] == "boss" and row["result"] == "ok" and row["children"] == 1
    assert 10 <= row["waited_s"] < 20


def test_chl_08_orphans_are_live_children_whose_spawner_is_gone(rig):
    rig.add("boss", live=False)
    rig.add("w1", spawned_by="id-boss")
    rig.add("w2", spawned_by="id-boss", live=False)
    rig.add("top")
    rig.add("w3", spawned_by="id-top")
    assert [o["name"] for o in children.orphans(rig.cfg, rig.world())] == ["w1"]


def test_chl_09_parse(rig):
    o = children.parse(["--children", "--any", "--timeout", "30"])
    assert o["mode"] == "any" and o["timeout"] == 30
    assert children.parse(["--children"])["mode"] == "all"
    assert children.parse(["--orphans"])["orphans"] is True
    for bad, why in (
        ([], "say what to wait on"),
        (["--children", "--timeout", "x"], "--timeout wants seconds, got 'x'"),
        (["--children", "--zzz"], "unknown arg '--zzz'"),
    ):
        with pytest.raises(CctError, match=why):
            children.parse(bad)


def test_chl_10_verb_is_registered():
    assert cli._DISPATCH["wait"] == "cmd_wait"


# ── report_done: a child's `agent-status done` reaches its parent (opt-in) ───
@pytest.fixture
def sent(rig, monkeypatch):
    got = []
    monkeypatch.setattr(
        children.messaging,
        "send",
        lambda cfg, world, target, msg, **kw: (got.append((target, msg, kw)), 0)[1],
    )
    rig.add("boss")
    rig.add("w1", spawned_by="id-boss")
    return got


def _rep(rig, **kw):
    kw.setdefault("env", {"CCT_CHILD_REPORT": "1"})
    kw.setdefault("prev_state", "working")
    return children.report_done(rig.cfg, rig.world(), "w1", "all green", **kw)


def test_chl_11_done_is_sent_to_the_live_parent_on_wake(rig, sent):
    assert _rep(rig) is True
    target, msg, kw = sent[0]
    assert target == "boss" and "w1" in msg and "all green" in msg
    assert kw["on_wake"] is True
    row = json.loads(open(children.reports_path(rig.cfg)).read().splitlines()[-1])
    assert row["child"] == "w1" and row["parent"] == "boss" and row["result"] == "sent"


def test_chl_12_off_by_default(rig, sent):
    assert _rep(rig, env={}) is False
    assert sent == []


def test_chl_13_only_the_transition_into_done_reports(rig, sent):
    assert _rep(rig, prev_state="done") is False
    assert sent == []


def test_chl_14_no_parent_or_dead_parent_sends_nothing(rig, sent):
    rig.live.discard("boss")
    assert _rep(rig) is False
    rig.add("lone")
    assert (
        children.report_done(
            rig.cfg, rig.world(), "lone", "x", env={"CCT_CHILD_REPORT": "1"}, prev_state=""
        )
        is False
    )
    assert sent == []


def test_chl_15_a_failing_send_never_raises(rig, sent, monkeypatch):
    def boom(*a, **k):
        raise CctError("down", 1)

    monkeypatch.setattr(children.messaging, "send", boom)
    assert _rep(rig) is False
    row = json.loads(open(children.reports_path(rig.cfg)).read().splitlines()[-1])
    assert row["result"] == "failed"


def test_chl_16_agent_status_done_calls_report(rig, monkeypatch):
    calls = []
    monkeypatch.setattr(children, "report_done", lambda *a, **k: calls.append((a[2:], k)) or False)
    monkeypatch.setattr(status_mod, "_resolve", lambda c, w, n, v: ("w1", "id-w1", {}))
    status_mod.agent_status(rig.cfg, rig.world(), "done", "fin", out=io.StringIO())
    status_mod.agent_status(rig.cfg, rig.world(), "working", "x", out=io.StringIO())
    assert len(calls) == 1 and calls[0][0] == ("w1", "fin")


def _kid(rig, name="w1"):
    rig.add("boss")
    rig.add(name, spawned_by="id-boss")


def test_chl_11_the_turn_bumps_on_every_working_to_other_edge():
    nt = status_mod.next_turn
    assert nt({"state": "working", "turn": 2}, "idle") == 3
    assert nt({"state": "working"}, "done") == 1
    assert nt({"state": "working", "turn": 2}, "working") == 2
    assert nt({"state": "idle", "turn": 2}, "done") == 2
    assert nt({}, "working") == 0


def test_chl_12_the_turn_is_an_additive_key_absent_at_zero():
    base = status_mod._compose({}, session_name="a", state="idle", turn=0)
    assert "turn" not in base
    assert status_mod._compose({}, session_name="a", state="idle", turn=3)["turn"] == 3


def test_chl_13_a_stale_done_before_the_send_does_not_end_a_fresh_wait(rig):
    _kid(rig)
    rig.states["w1"], rig.turns["w1"] = "done", 3  # the OLD turn's report
    rc, _ = _wait(rig, fresh=True, timeout=30)
    assert rc == children.EXIT_TIMEOUT  # nothing newer than turn 3 ever happened

    def tick(t):  # the send runs: working at 10, finishes (turn 4) at 20
        if t >= 20:
            rig.states["w1"], rig.turns["w1"] = "done", 4
        elif t >= 10:
            rig.states["w1"] = "working"

    rig.now[0], rig.on_tick = 0.0, tick
    rig.states["w1"], rig.turns["w1"] = "done", 3
    rc, _ = _wait(rig, fresh=True)
    assert rc == 0 and rig.now[0] >= 20


def test_chl_14_since_turn_is_the_explicit_baseline(rig):
    _kid(rig)
    rig.states["w1"], rig.turns["w1"] = "done", 5
    assert _wait(rig, since_turn=4)[0] == 0  # finished a turn after the send's
    assert _wait(rig, since_turn=5, timeout=10)[0] == children.EXIT_TIMEOUT


def test_chl_15_without_a_flag_done_still_settles_at_once(rig):
    _kid(rig)
    rig.states["w1"] = "done"
    assert _wait(rig)[0] == 0 and rig.now[0] == 0


def test_chl_16_a_fresh_idle_waits_out_the_startup_grace(rig):
    _kid(rig)
    rig.states["w1"] = "idle"  # reads idle before its agent started
    rc, _ = _wait(rig, idle_ok=True, timeout=300)
    assert rc == 0 and rig.now[0] == children.GRACE_S == 120


def test_chl_17_idle_after_working_or_a_finished_turn_settles_at_once(rig):
    _kid(rig)
    rig.states["w1"] = "working"
    rig.on_tick = lambda t: rig.states.update(w1="idle")
    rc, _ = _wait(rig, idle_ok=True)
    assert rc == 0 and rig.now[0] == children.POLL_S  # seen working, then idle
    rig.now[0], rig.on_tick = 0.0, None
    rig.states["w1"], rig.turns["w1"] = "idle", 1
    assert _wait(rig, idle_ok=True)[0] == 0 and rig.now[0] == 0


def test_chl_18_an_unreadable_engine_is_no_signal_at_once(rig):
    _kid(rig)
    rig.maps["w1"]["engine"] = "no-such-engine"
    rig.states["w1"] = "done"  # even a published word is not trusted for an engine cct cannot read
    rc, out = _wait(rig, timeout=300)
    assert rc == children.EXIT_NO_SIGNAL == 23
    assert rig.now[0] == 0


def test_chl_19_json_carries_the_turns_and_parse_takes_the_flags(rig):
    _kid(rig)
    rig.states["w1"], rig.turns["w1"] = "done", 2
    rc, out = _wait(rig, as_json=True)
    assert rc == 0 and json.loads(out)["turns"] == {"w1": 2}
    o = children.parse(["--children", "--fresh", "--since-turn", "7"])
    assert o["fresh"] is True and o["since_turn"] == 7
    assert children.parse(["--children"])["since_turn"] is None
    with pytest.raises(CctError, match="since-turn wants a number"):
        children.parse(["--children", "--since-turn", "x"])


def test_chl_20_agent_status_really_bumps_the_stored_turn(tmp_path):
    cfg = Config.from_env(
        {"HOME": str(tmp_path), "CCT_TEST_MODE": "1", "CCT_DIR": str(tmp_path / ".cct")}
    )
    sink = io.StringIO()
    for state in ("working", "done", "working", "idle"):
        status_mod.agent_status(cfg, World([]), state, name="solo", out=sink)
    assert status_mod.record(cfg, "solo", "solo").get("turn") == 2
    status_mod.agent_status(cfg, World([]), "done", name="solo", out=sink)
    assert status_mod.record(cfg, "solo", "solo").get("turn") == 2  # idle -> done is no edge


# ── the 2026-12-25 branch sweep: B5, B14, B15 ─────────────────────────────────
@pytest.mark.parametrize("fresh", [False, True])
def test_chl_21_any_ignores_a_child_that_was_down_before_the_wait(rig, fresh):
    rig.add("boss")
    rig.add("last-week", spawned_by="id-boss", live=False)  # `cct kill` keeps the mapping
    rig.add("w1", spawned_by="id-boss")
    rig.states["w1"] = "working"
    rc, out = _wait(rig, mode="any", timeout=50, fresh=fresh)
    assert rc == children.EXIT_TIMEOUT and rig.now[0] == 50 and "last-week" not in out
    world = rig.world()
    rig.world = lambda: world
    rig.on_tick = lambda _t: world.live.discard("w1")
    assert _wait(rig, mode="any")[0] == 0  # one that goes down DURING the wait still ends it
    assert _wait(rig, mode="any")[0] == 0  # nobody left to watch: all of them are finished


def test_chl_22_waiting_is_not_a_question_unless_it_names_who_must_answer(rig):
    rig.add("boss")
    rig.add("w1", spawned_by="id-boss")
    rig.states["w1"], rig.on["w1"] = "waiting", "other"  # a gate cooks
    assert _wait(rig, timeout=5)[0] == children.EXIT_TIMEOUT
    rig.on["w1"] = "human"
    assert _wait(rig, timeout=5)[0] == children.EXIT_NEEDS_ANSWER
    rig.states["w1"], rig.on["w1"] = "blocked", "machine"
    assert _wait(rig, timeout=5)[0] == children.EXIT_TIMEOUT
    rig.on["w1"] = "agent"
    assert _wait(rig, timeout=5)[0] == children.EXIT_NEEDS_ANSWER


def test_chl_23_live_means_an_engine_not_a_tmux_session(rig, monkeypatch):
    rig.add("boss")
    rig.add("cell", spawned_by="id-boss")
    rig.states["cell"] = "working"
    world = rig.world()
    world.pane_dead = lambda name: name == "cell"  # remain-on-exit kept its dead pane
    kid = children.children_of(rig.cfg, "boss")[0]
    assert children._look(rig.cfg, world, kid)[0] == "exited"
    rig.maps["cell"]["pty"] = True  # a face its holder respawns is not a death
    assert children._look(rig.cfg, world, kid)[0] == "working"
    rig.live.discard("cell")
    monkeypatch.setattr(children.ptyholder, "orphan_record", lambda *a: {"engine_pid": 7})
    assert children._look(rig.cfg, rig.world(), kid)[0] == "working"  # pane gone, engine kept
    monkeypatch.setattr(children.ptyholder, "orphan_record", lambda *a: None)
    assert children._look(rig.cfg, rig.world(), kid)[0] == "exited"


def test_chl_24_orphans_of_an_archived_a_lost_and_a_moved_parent(rig, monkeypatch):
    rig.add("w1", spawned_by="id-archived")
    rig.add("w2", spawned_by="id-never-heard-of")
    rig.add("w3", spawned_by="id-moved")
    rig.add("w4", spawned_by="id-w1")  # its parent lives
    rig.add("top")
    retired = {
        "old-boss": {"cct_uuid": "id-archived", "archive": {"state": "archived"}},
        "away": {"cct_uuid": "id-moved", "archive": {"moved_to": "host-a"}},
    }
    monkeypatch.setattr(
        children.mapping_mod,
        "load_all_listing",
        lambda c, archived=False: retired if archived else rig.maps,
    )
    assert children.orphans(rig.cfg, rig.world()) == [
        {"name": "w1", "parent": "old-boss"},
        {"name": "w2", "parent": ""},
    ]
    out = io.StringIO()
    children.run(rig.cfg, rig.world(), children.parse(["--orphans"]), out)
    assert "w2\tparent (no record) is gone" in out.getvalue()


def test_chl_25_children_on_other_hosts_are_named_not_denied(rig, monkeypatch, capsys):
    rig.add("boss")
    rows = [
        {"host": "host-a", "name": "far", "spawned_by": "id-boss"},
        {"host": "host-a", "name": "not-mine", "spawned_by": "id-x"},
    ]
    monkeypatch.setattr(children.remotels, "remote_agents", lambda cfg: rows)
    monkeypatch.setattr(children.mapping_mod, "load_listing", lambda c, n: rig.maps.get(n))
    rc, out = _wait(rig)
    assert rc == children.EXIT_REFUSED and "on this host; on others: host-a:far\n" in out
    rig.add("w1", spawned_by="id-boss")
    rig.states["w1"] = "done"
    assert _wait(rig)[0] == 0
    assert "not watched here: host-a:far" in capsys.readouterr().err


def test_chl_26_the_done_report_leaves_out_what_is_written_for_the_human(rig, sent):
    rig.add("boss")
    rig.add("w1", spawned_by="id-boss")
    why = "shipped | Q: may I deploy it? | REVIEW: look file:/x.md | tests pass"
    assert children.report_done(rig.cfg, rig.world(), "w1", why, env={"CCT_CHILD_REPORT": "1"})
    assert sent[0][1] == "[child done] w1: shipped | tests pass"
