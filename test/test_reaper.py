"""REAPER — the polite reaper: ask "can I reap you?", honour KEEP, never reap a guarded session."""

import dataclasses
import io
import json
import os
import time

import pytest

from cct import errlog, legacy, provenance
from cct import messaging as MSG
from cct import monitor as M
from cct import reaper as R
from cct.errors import CctError

pytestmark = pytest.mark.integration

UUID = "22222222-2222-4222-8222-222222222222"
NOW = 1_000_000.0
IDLE_FOR = 3 * 86400  # three days
WINDOW = 600.0


class _Tmux:
    """An idle claude pane, idle for IDLE_FOR before NOW (or for `act` when given)."""

    def __init__(self, name, *, attached=False, pane="❯", act=None):
        self._name, self.attached, self.pane = name, attached, pane
        self.act = NOW - IDLE_FOR if act is None else act
        self.killed = []

    def pane_dead(self, name):
        return False

    def capture_pane_esc(self, name):
        return ""

    def cursor(self, name):
        return None

    def list_session_names(self):
        return [self._name]

    def capture_pane(self, name, *a, **k):
        return self.pane

    def window_activity(self, name):
        return self.act

    def is_attached(self, name):
        return self.attached

    def kill_session(self, name):
        self.killed.append(name)
        return True


class _World:
    known = True

    def __init__(self, cfg, tmux):
        self.cfg, self.tmux = cfg, tmux

    def mapping(self, name):
        return {"name": name} if self.known else None


@pytest.fixture
def sent(monkeypatch):
    calls = []

    def fake_send(cfg, world, target, msg, **kw):
        calls.append((target, msg, kw))
        return 0

    monkeypatch.setattr(MSG, "send", fake_send)
    return calls


def sweep(iso, tmux, *, reap="on", now=NOW, window=WINDOW, ask_max=5, **kw):
    out = io.StringIO()
    res = M.monitor_pass(
        iso.cfg,
        _World(iso.cfg, tmux),
        reap=reap,
        after=3600,
        now=now,
        out=out,
        ask_window=window,
        ask_max=ask_max,
        **kw,
    )
    return res, out.getvalue()


def make(iso, suffix="r", **mapping):
    name = iso.name(suffix)
    iso.write_mapping(name, **({"uuid": UUID, "engine": "claude"} | mapping))
    return name, _Tmux(name)


def with_env(iso, **env):
    return dataclasses.replace(iso.cfg, env={**iso.cfg.env, **env})


def reaped(res):
    return {k for k, v in res.items() if v == "reaped"}


def asked_state(iso, name):
    return R.load(iso.cfg, name)["asked"]


# ── the conversation ────────────────────────────────────────────────────────
def test_rpl_01_due_session_is_asked_not_reaped(iso, sent):
    name, tmux = make(iso)
    res, out = sweep(iso, tmux)
    assert not reaped(res) and tmux.killed == []
    [(target, msg, kw)] = sent
    assert target == name and kw["from_override"] == "cct-reaper"
    assert "idle 3d" in msg and "Reply KEEP within 10m" in msg and "resumable" in msg
    assert asked_state(iso, name) == NOW
    assert f"ASKED '{name}'" in out


def test_rpl_02_window_open_waits_then_expiry_reaps(iso, sent):
    name, tmux = make(iso)
    sweep(iso, tmux)
    # the ask touched the pane: activity restarted, so the idle gate alone would say "not due"
    tmux.act = NOW + 5
    res, _ = sweep(iso, tmux, now=NOW + WINDOW - 1)
    assert not reaped(res) and tmux.killed == [] and len(sent) == 1  # waiting, not re-asked
    res, out = sweep(iso, tmux, now=NOW + WINDOW + 1)
    assert reaped(res) == {name} and tmux.killed == [name]
    assert f"REAPED '{name}'" in out
    rows = [json.loads(line) for line in iso.bus_lines() if '"kind": "reap"' in line]
    assert rows and rows[-1]["to"] == name  # the bus row
    assert os.path.exists(iso.mapping_path(name))  # resumable: mapping kept


def test_rpl_03_keep_defers_the_reap(iso, sent):
    name, tmux = make(iso)
    sweep(iso, tmux)
    until = R.record_keep(iso.cfg, name, now=NOW + 60)
    assert until == NOW + 60 + R.DEFAULT_KEEP_DEFER
    res, _ = sweep(iso, tmux, now=NOW + WINDOW + 1)
    assert not reaped(res) and tmux.killed == []
    res, out = sweep(iso, tmux, reap="dry", now=NOW + 120)
    assert "KEEP deferral active" in out
    # deferral over, still idle for days: asked afresh, not reaped unasked
    sweep(iso, tmux, now=until + 1)
    assert len(sent) == 2 and tmux.killed == []


def test_rpl_03b_a_keep_that_lands_while_the_ask_goes_out_is_not_overwritten(iso):
    """W2: the monitor loads, sends the ask, and only then saves; the KEEP in between must win."""
    name, tmux = make(iso)
    until = R.record_keep(iso.cfg, name, now=NOW + 5)  # the agent answered KEEP at once
    R.mark_asked(iso.cfg, name, NOW, IDLE_FOR)  # ... and the monitor's late write for NOW
    st = R.load(iso.cfg, name)
    assert st["asked"] is None and st["keep_until"] == until
    # an ask older than a finished KEEP deferral is void: asked afresh, never reaped unasked
    R.mark_asked(iso.cfg, name, until + 1, IDLE_FOR)
    R.record_keep(iso.cfg, name, now=until + 2)
    later = until + 2 + R.DEFAULT_KEEP_DEFER + 1
    R._save(iso.cfg, name, {"asked": NOW, "idle": 0, "keep_until": NOW + 10})  # stale ask
    assert R.decide(iso.cfg, name, NOW, later, due=True, window=900.0) == "ask"
    assert R.decide(iso.cfg, name, NOW, later, due=False, window=900.0) == "skip"


def test_rpl_04_keep_period_is_configurable(iso):
    cfg = with_env(iso, CCT_REAP_KEEP_DEFER="100")
    assert R.record_keep(cfg, "x", now=50.0) == 150.0


def test_rpl_05_activity_after_the_window_cancels_the_reap(iso, sent):
    name, tmux = make(iso)
    sweep(iso, tmux)
    tmux.act = NOW + WINDOW + 30  # a human / a job woke the pane after the window
    res, _ = sweep(iso, tmux, now=NOW + WINDOW + 60)
    assert not reaped(res) and tmux.killed == [] and asked_state(iso, name) is None


def test_rpl_06_no_activity_data_after_expiry_never_reaps(iso, sent):
    name, tmux = make(iso)
    sweep(iso, tmux)
    tmux.act = None
    res, _ = sweep(iso, tmux, now=NOW + WINDOW + 1)
    assert not reaped(res) and asked_state(iso, name) is None


def test_rpl_07_failed_ask_is_retried_not_reaped(iso, monkeypatch):
    name, tmux = make(iso)

    def boom(*a, **k):
        raise CctError("pane gone")

    monkeypatch.setattr(MSG, "send", boom)
    res, out = sweep(iso, tmux)
    assert not reaped(res) and "ask FAILED" in out and asked_state(iso, name) is None
    assert [r["signature"] for r in errlog.read(iso.cfg.cct_dir)] == ["reaper ask not delivered"]


@pytest.mark.parametrize("rc", [8, 5, 3])
def test_rpl_07b_an_ask_the_session_did_not_provably_see_does_not_start_the_window(
    iso, monkeypatch, rc
):
    """cct-28: `send` returns rc 8 (held by the harness) and rc 5 (unproven); it does not raise.

    The ask was marked delivered whatever the rc, so a session whose harness held the line
    was reaped after a question Claude never saw.
    """
    name, tmux = make(iso)
    monkeypatch.setattr(MSG, "send", lambda *a, **k: rc)
    res, out = sweep(iso, tmux)
    assert not reaped(res) and asked_state(iso, name) is None
    assert f"ask NOT CONFIRMED '{name}' (send rc {rc})" in out and "ASKED" not in out
    res, out = sweep(iso, tmux, now=NOW + WINDOW + 1)  # the window never started: no reap
    assert not reaped(res) and tmux.killed == []


def test_rpl_08_not_yet_idle_long_enough_is_left_alone(iso, sent):
    name, tmux = make(iso)
    tmux.act = NOW - 60
    res, out = sweep(iso, tmux)
    assert not reaped(res) and sent == [] and "ASKED" not in out


# ── dry run ─────────────────────────────────────────────────────────────────
def test_rpl_09_dry_lists_who_would_be_asked_and_changes_nothing(iso, sent):
    name, tmux = make(iso)
    res, out = sweep(iso, tmux, reap="dry")
    assert not reaped(res) and sent == [] and tmux.killed == []
    assert f"would-ask '{name}' (idle 3d, KEEP window 10m)" in out
    assert asked_state(iso, name) is None  # dry writes no state


def test_rpl_10_dry_shows_an_outstanding_ask_and_a_pending_reap(iso, sent):
    name, tmux = make(iso)
    sweep(iso, tmux)
    _, out = sweep(iso, tmux, reap="dry", now=NOW + 10)
    assert f"asked '{name}': awaiting KEEP" in out
    tmux.act = NOW + 5
    _, out = sweep(iso, tmux, reap="dry", now=NOW + WINDOW + 1)
    assert f"would-reap '{name}'" in out and tmux.killed == []


# ── guards: each one, asked about and reaped never ──────────────────────────
def _assert_spared(iso, sent, name, tmux, why, **kw):
    _, out = sweep(iso, tmux, reap="dry", **kw)
    assert f"spared '{name}'" in out and why in out
    res, _ = sweep(iso, tmux, **kw)
    assert not reaped(res) and sent == [] and tmux.killed == []
    assert asked_state(iso, name) is None


def test_rpl_11_guard_attached(iso, sent):
    name, tmux = make(iso)
    tmux.attached = True
    _assert_spared(iso, sent, name, tmux, "attached")


def test_rpl_12_guard_protect_list(iso, sent):
    name, tmux = make(iso)
    _assert_spared(iso, sent, name, tmux, "protect list", protect=(name,))


def test_rpl_13_guard_non_claude_engine(iso, sent):
    name, tmux = make(iso, engine="codex")
    _assert_spared(iso, sent, name, tmux, "not a claude")


def test_rpl_14_guard_no_uuid(iso, sent):
    name, tmux = make(iso, uuid="")
    _assert_spared(iso, sent, name, tmux, "no uuid")


def test_rpl_15_guard_live_heartbeat(iso, sent):
    name, tmux = make(iso)
    os.makedirs(iso.cfg.hb_dir, exist_ok=True)
    with open(os.path.join(iso.cfg.hb_dir, name + ".json"), "w") as fh:
        json.dump({"pid": os.getpid()}, fh)
    _assert_spared(iso, sent, name, tmux, "heartbeat")


def test_rpl_16_guard_background_shells_never_asked(iso, sent):
    name, tmux = make(iso)
    tmux.pane = "done\n ❯ \n  ⏵⏵ bypass permissions on · 1 shell · esc to interrupt · ← for agents"
    res, out = sweep(iso, tmux)
    assert res.get(name) == "idle_bg"
    assert sent == [] and tmux.killed == [] and "ASKED" not in out


def _report(iso, fleet, **rep):
    os.makedirs(iso.cfg.fleet_report_dir, exist_ok=True)
    body = {"fleet": fleet, "manager": "someone", "needs_human": []} | rep
    with open(os.path.join(iso.cfg.fleet_report_dir, fleet + ".json"), "w") as fh:
        json.dump(body, fh)


def test_rpl_17_guard_manager_with_open_needs_human(iso, sent):
    name, tmux = make(iso)
    _report(iso, "f1", manager=name, needs_human=[{"item": "pick a db"}])
    _assert_spared(iso, sent, name, tmux, "manager of open needs-human item 'pick a db'")


def test_rpl_18_guard_owner_of_open_needs_human(iso, sent):
    name, tmux = make(iso)
    _report(iso, "f1", needs_human=[{"item": "x"}, {"item": "sign off", "agent": name}])
    _assert_spared(iso, sent, name, tmux, "owns open needs-human item 'sign off'")


def test_rpl_19_needs_human_guard_ignores_unrelated_and_broken_reports(iso, sent):
    name, tmux = make(iso)
    os.makedirs(iso.cfg.fleet_report_dir, exist_ok=True)
    with open(os.path.join(iso.cfg.fleet_report_dir, "a.json"), "w") as fh:
        fh.write("[1]")  # not an object
    _report(iso, "b", manager=name, needs_human=[])  # nothing open
    _report(iso, "c", manager="other", needs_human=["junk", {"item": "i", "agent": "other"}])
    assert R.needs_human_block(iso.cfg, name) is None
    sweep(iso, tmux)
    assert len(sent) == 1  # not guarded, so asked


def test_rpl_20_needs_human_guard_without_a_report_dir(iso):
    cfg = dataclasses.replace(
        iso.cfg, fleet_report_dir=os.path.join(iso.cfg.fleet_report_dir, "absent")
    )
    assert R.needs_human_block(cfg, "n") is None


def test_rpl_20_a_question_under_its_new_name_guards_too(iso, old_names, monkeypatch):
    _report(iso, "f1", manager="boss", needs_human=[{"item": "pick a db", "agent": "dev"}])
    assert "'pick a db'" in R.needs_human_block(iso.cfg, "boss")
    assert "'pick a db'" in R.needs_human_block(iso.cfg, "dev")

    def broken(rep):
        raise legacy.LegacyError("cct: the names are broken")

    monkeypatch.setattr(legacy, "read_report", broken)
    assert R.needs_human_block(iso.cfg, "anyone") == "cct: the names are broken"  # never a guess


def test_rpl_21_guard_holds_at_reap_time_too(iso, sent):
    name, tmux = make(iso)
    sweep(iso, tmux)
    tmux.act = NOW + 5
    _report(iso, "f1", manager=name, needs_human=[{"item": "late"}])  # appeared during the window
    res, _ = sweep(iso, tmux, now=NOW + WINDOW + 1)
    assert not reaped(res) and tmux.killed == []


# ── legacy / switches ───────────────────────────────────────────────────────
def test_rpl_22_no_ask_window_keeps_the_immediate_reap(iso, sent):
    name, tmux = make(iso)
    res, _ = sweep(iso, tmux, window=None)
    assert reaped(res) == {name} and sent == []


def test_rpl_23_run_wires_the_window_from_env(iso, monkeypatch):
    seen = []
    monkeypatch.setattr(M, "monitor_pass", lambda *a, **k: seen.append(k["ask_window"]) or {})
    world = _World(iso.cfg, _Tmux("x"))
    M.run(iso.cfg, world, once=True)
    M.run(with_env(iso, CCT_REAP_ASK_WINDOW="30"), world, once=True)
    M.run(with_env(iso, CCT_REAP_ASK="off"), world, once=True)
    assert seen == [R.DEFAULT_ASK_WINDOW, 30.0, None]


# ── the KEEP reply ──────────────────────────────────────────────────────────
def test_rpl_24_send_keep_to_cct_reaper(iso, monkeypatch, capsys):
    monkeypatch.setattr(provenance, "tree_name", lambda *_a: "")  # the fake world has no tmux
    monkeypatch.setattr(MSG, "resolved_sender", lambda *a, **k: "some-agent")
    assert MSG.send(iso.cfg, _World(iso.cfg, None), "cct-reaper", "keep — running a gate") == 0
    st = R.load(iso.cfg, "some-agent")
    assert st["keep_until"] > 0 and "KEEP noted" in capsys.readouterr().err
    rows = [json.loads(line) for line in iso.bus_lines() if '"to": "cct-reaper"' in line]
    assert rows and rows[-1]["from"] == "some-agent"


def test_rpl_33_keep_from_an_unidentifiable_sender_is_refused_not_recorded(iso, monkeypatch):
    """cct-36 (O10): a helper process that resolves to a non-session label gets a LOUD refusal,
    never rc 0 plus a KEEP filed under the wrong name."""
    monkeypatch.setattr(MSG, "resolved_sender", lambda *a, **k: "unknown-agent")
    world = _World(iso.cfg, None)
    world.known = False
    with pytest.raises(CctError, match="KEEP NOT recorded"):
        MSG.send(iso.cfg, world, "cct-reaper", "KEEP")
    assert R.load(iso.cfg, "unknown-agent")["keep_until"] == 0


def test_rpl_34_work_that_starts_and_ends_inside_the_window_cancels_the_reap(iso, sent):
    """cct-36 (O10): activity after the ask's own reply turn (ASK_REPLY_GRACE) is real work,
    even when it ENDED before the window did. Old test: act > asked + window only."""
    name, tmux = make(iso)
    sweep(iso, tmux)
    tmux.act = NOW + R.ASK_REPLY_GRACE + 30  # a job ran mid-window and finished
    res, _ = sweep(iso, tmux, now=NOW + WINDOW + 1)
    assert not reaped(res) and tmux.killed == [] and asked_state(iso, name) is None


def test_rpl_25_anything_but_keep_is_refused(iso, monkeypatch):
    monkeypatch.setattr(MSG, "resolved_sender", lambda *a, **k: "some-agent")
    with pytest.raises(CctError, match="only reply"):
        MSG.send(iso.cfg, _World(iso.cfg, None), "cct-reaper", "hello")
    assert R.load(iso.cfg, "some-agent")["keep_until"] == 0


def test_rpl_26_state_file_corruption_reads_as_never_asked(iso):
    path = R._path(iso.cfg, "zz")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    for body in ("not json", "[1]", '{"asked": "x"}'):
        with open(path, "w") as fh:
            fh.write(body)
        assert R.load(iso.cfg, "zz") == {"asked": None, "idle": 0, "keep_until": 0.0}


def test_rpl_27_human_age_units():
    assert [R.human_age(s) for s in (90, 7200, 2 * 86400)] == ["1m", "2h", "2d"]


def test_rpl_28_legacy_mode_leaves_a_recently_active_session_alone(iso, sent):
    name, tmux = make(iso)
    tmux.act = NOW - 60
    res, _ = sweep(iso, tmux, window=None)
    assert not reaped(res) and sent == [] and tmux.killed == []


# ── review round: does the ask's own turn defeat the reap? ──────────────────
def test_rpl_29_prose_reply_without_keep_is_still_reaped(iso, sent):
    """(a) The ask wakes the session; it answers in prose ("fine to reap"), no KEEP."""
    name, tmux = make(iso)
    sweep(iso, tmux)
    tmux.pane = "● thinking… (esc to interrupt)"  # the reply turn, mid-window
    tmux.act = NOW + 20
    res, _ = sweep(iso, tmux, now=NOW + 25)
    assert not reaped(res) and tmux.killed == []  # not idle yet, never touched
    tmux.pane, tmux.act = "❯", NOW + 40  # reply finished inside the window
    res, _ = sweep(iso, tmux, now=NOW + WINDOW + 1)
    assert reaped(res) == {name} and tmux.killed == [name]


def test_rpl_30_keep_sent_through_the_real_send_defers(iso, sent, monkeypatch):
    """(b) The session answers with the literal command."""
    name, tmux = make(iso)
    sweep(iso, tmux)
    monkeypatch.undo()  # the real messaging.send, with the sender resolved to the session
    monkeypatch.setattr(provenance, "tree_name", lambda *_a: "")  # the fake world has no tmux
    monkeypatch.setattr(MSG, "resolved_sender", lambda *a, **k: name)
    assert MSG.send(iso.cfg, _World(iso.cfg, None), "cct-reaper", "KEEP") == 0
    tmux.act = NOW + 30
    res, _ = sweep(iso, tmux, now=NOW + WINDOW + 1)
    assert not reaped(res) and tmux.killed == []


def test_rpl_31_a_human_looking_in_during_the_window_spares_the_session(iso, sent):
    """(c) A person attaches (and types) during the window, then leaves before it ends."""
    name, tmux = make(iso)
    sweep(iso, tmux)
    tmux.attached = True
    sweep(iso, tmux, now=NOW + 60)  # sampled by the sweep: the ask is cancelled
    assert asked_state(iso, name) is None
    tmux.attached, tmux.act = False, NOW + 90  # they typed, then detached
    res, _ = sweep(iso, tmux, now=NOW + WINDOW + 1)
    assert not reaped(res) and tmux.killed == [] and len(sent) == 1


def test_rpl_32_note_human_ignores_sessions_with_no_ask(iso):
    name, tmux = make(iso)
    tmux.attached = True
    R.note_human(iso.cfg, _World(iso.cfg, tmux), name)
    assert asked_state(iso, name) is None


def test_rpl_33_a_sweep_asks_at_most_the_cap(iso, sent):
    tmux = None
    names = []
    for i in range(7):
        n, t = make(iso, f"c{i}")
        names.append(n)
        tmux = tmux or t
    tmux.list_session_names = lambda: names
    _, out = sweep(iso, tmux, ask_max=5)
    assert len(sent) == 5 and out.count("postponed") == 2
    _, dry = sweep(iso, tmux, reap="dry", ask_max=1, now=NOW + 1)
    assert dry.count("would-ask") == 1 and dry.count("postponed") == 1
    assert dry.count("awaiting KEEP") == 5
    sweep(iso, tmux, now=NOW + 2, ask_max=5)  # next sweep reaches the remaining two
    assert {t for t, *_ in sent} == set(names)


def test_rpl_34_run_wires_the_ask_cap_from_env(iso, monkeypatch):
    seen = []
    monkeypatch.setattr(M, "monitor_pass", lambda *a, **k: seen.append(k["ask_max"]) or {})
    world = _World(iso.cfg, _Tmux("x"))
    M.run(iso.cfg, world, once=True)
    M.run(with_env(iso, CCT_REAP_ASK_MAX="2"), world, once=True)
    assert seen == [R.DEFAULT_ASK_MAX, 2]


# ── cct-43: the multi-day idle list ─────────────────────────────────────────
def test_rpl_40_idle_report_states(iso):
    name, tmux = make(iso)
    [row] = M.idle_report(iso.cfg, _World(iso.cfg, tmux), 2, now=NOW)
    assert row == {"name": name, "idle": IDLE_FOR, "state": "would-ask", "why": ""}
    R.mark_asked(iso.cfg, name, NOW - 7200, IDLE_FOR)
    [row] = M.idle_report(iso.cfg, _World(iso.cfg, tmux), 2, now=NOW)
    assert (row["state"], row["why"]) == ("asked", "asked 2h ago")
    R.record_keep(iso.cfg, name, NOW)
    [row] = M.idle_report(iso.cfg, _World(iso.cfg, tmux), 2, now=NOW)
    assert (row["state"], row["why"]) == ("kept", "KEEP holds for 1d")
    [row] = M.idle_report(iso.cfg, _World(iso.cfg, tmux), 2, protect=[name], now=NOW)
    assert (row["state"], row["why"]) == ("spared", "on the protect list")


def test_rpl_41_idle_report_threshold_grid_and_unknown_activity(iso):
    name, tmux = make(iso)
    world = _World(iso.cfg, tmux)
    assert M.idle_report(iso.cfg, world, 4, now=NOW) == []  # idle 3d < 4d
    tmux.act = None
    assert M.idle_report(iso.cfg, world, 0, now=NOW) == []  # no activity data
    tmux.act = NOW - IDLE_FOR
    tmux.list_session_names = lambda: [name + "-grid"]
    assert M.idle_report(iso.cfg, world, 0, now=NOW) == []  # grid viewers excluded


def test_rpl_42_idle_report_oldest_first(iso):
    a, ta = make(iso, "a")
    b, tb = make(iso, "b")
    tb.act = NOW - 5 * 86400

    class Both(_Tmux):
        def list_session_names(self):
            return [a, b]

        def window_activity(self, name):
            return ta.act if name == a else tb.act

    world = _World(iso.cfg, Both(a))
    assert [r["name"] for r in M.idle_report(iso.cfg, world, 2, now=NOW)] == [b, a]


def test_rpl_43_cmd_idle_prints_and_json(iso, monkeypatch, capsys):
    from cct import cli

    name, tmux = make(iso)
    monkeypatch.setattr(cli, "World", lambda cfg: _World(cfg, tmux))
    monkeypatch.setattr(M.time, "time", lambda: NOW)
    assert cli.cmd_idle(iso.cfg, []) == 0
    out = capsys.readouterr().out
    assert name in out and "idle 3d" in out and "would-ask" in out
    assert cli.cmd_idle(with_env(iso, CCT_REAP_PROTECT=name), ["--json"]) == 0
    [row] = json.loads(capsys.readouterr().out)
    assert row["state"] == "spared" and row["why"] == "on the protect list"
    assert cli.cmd_idle(iso.cfg, ["--days", "9"]) == 0
    assert "no session idle for 9+ days" in capsys.readouterr().out


def test_rpl_44_cmd_idle_refuses_bad_args(iso):
    from cct import cli

    with pytest.raises(CctError, match="unknown arg 'x'"):
        cli.cmd_idle(iso.cfg, ["x"])
    with pytest.raises(CctError, match="--days needs a number, got 'many'"):
        cli.cmd_idle(iso.cfg, ["--days", "many"])


def test_rpl_30_a_pane_that_moved_while_the_reap_was_deciding_is_spared(iso):
    """B10: window_activity is read first, then reap_block's reads, then the kill. A send that
    typed in that window moved the stamp; the kill must re-read it under the injection lock."""
    name, tmux = make(iso)
    stamps = iter([NOW - IDLE_FOR, NOW - 1])  # idle for the gate, busy again at the kill

    tmux.window_activity = lambda n: next(stamps)
    res, _ = sweep(iso, tmux, window=None)
    assert tmux.killed == [] and not reaped(res)
    # and an unmoved pane is still reaped (the re-read returns the same stamp)
    name2, tmux2 = make(iso, "r2")
    res, _ = sweep(iso, tmux2, window=None)
    assert tmux2.killed == [name2] and reaped(res) == {name2}


def test_rpl_31_a_slow_sweep_does_not_eat_the_reply_grace(iso, monkeypatch):
    """The ask is stamped when it was sent: its own reply, 130 s after the sweep began, is no
    real work, so the session is reaped instead of asked again forever."""
    name, tmux = make(iso)
    real, skew = time.time, [0.0]
    start = real()
    monkeypatch.setattr(time, "time", lambda: real() + skew[0])

    def slow_send(*a, **k):
        skew[0] += 100.0
        return 0

    monkeypatch.setattr(MSG, "send", slow_send)
    tmux.act = start - IDLE_FOR
    sweep(iso, tmux, now=None)
    assert asked_state(iso, name) >= start + 100
    tmux.act = start + 130  # "nothing running", without KEEP
    res, _ = sweep(iso, tmux, now=start + 1800)
    assert reaped(res) == {name} and tmux.killed == [name]
