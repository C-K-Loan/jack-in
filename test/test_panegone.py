"""An unexpected pane exit leaves a harness.jsonl row and an errors row; a deliberate one none."""

import dataclasses
import json
import os
import time
from types import SimpleNamespace

import pytest

from cct import errlog, panegone
from cct.config import Config
from cct.tmuxctl import Tmux


@pytest.fixture
def cfg(tmp_path):
    return Config.from_env({"HOME": str(tmp_path), "CCT_DIR": str(tmp_path / "cct")})


class FakeTmux:
    def __init__(self, panes):
        self.panes = dict(panes)
        self.hidden = False  # has_session lies "yes": a list call that failed

    def has_session(self, name):
        return self.hidden or name in self.panes

    def capture_pane(self, name):
        return self.panes.get(name, "")


def _rows(cfg):
    p = os.path.join(cfg.cct_dir, "harness.jsonl")
    return [json.loads(x) for x in open(p)] if os.path.exists(p) else []


def _kill_like_cct(cfg, tmux, name):
    """TmuxCtl.kill_session with the tmux call itself stubbed out: what cct's own kills drop."""
    real = Tmux(cfg)
    real.run = lambda *a, **k: SimpleNamespace(returncode=0, stdout="", stderr="")
    assert real.kill_session(name)
    tmux.panes.pop(name)


def test_pg_01_a_pane_that_vanishes_on_its_own_leaves_both_rows(cfg):
    tmux = FakeTmux({"bench-1": "line\n" * 30 + "Traceback: boom\n", "ok": "fine"})
    world = SimpleNamespace(tmux=tmux)
    assert panegone.sweep(cfg, world, ["bench-1", "ok"], now=100.0) == []  # first sight: no row
    del tmux.panes["bench-1"]
    assert panegone.sweep(cfg, world, ["ok"], now=160.0) == ["bench-1"]
    (row,) = _rows(cfg)
    assert row["event"] == "pane-gone" and row["agent"] == "bench-1" and row["ts"] == 160.0
    assert (
        row["last_seen"] == 100.0
        and len(row["tail"]) == 20
        and row["tail"][-1] == "Traceback: boom"
    )
    (err,) = errlog.read(cfg.cct_dir)
    assert err["signature"] == "pane-gone-unexpected" and err["name"] == "bench-1"
    assert "Traceback: boom" in err["detail"] and err["host"]
    assert panegone.sweep(cfg, world, ["ok"], now=220.0) == []  # said once, not every sweep
    assert len(_rows(cfg)) == 1


def test_pg_02_a_cct_kill_leaves_no_row(cfg):
    tmux = FakeTmux({"a": "x", "b": "y"})
    world = SimpleNamespace(tmux=tmux)
    panegone.sweep(cfg, world, ["a", "b"], now=1.0)
    _kill_like_cct(cfg, tmux, "a")
    assert panegone.sweep(cfg, world, ["b"], now=2.0) == []
    assert _rows(cfg) == [] and errlog.read(cfg.cct_dir) == []
    assert not os.path.exists(os.path.join(cfg.mon_dir, "expected-gone", "a"))  # marker used up


def test_pg_03_a_restart_inside_one_sweep_does_not_hide_a_later_real_death(cfg):
    tmux = FakeTmux({"a": "x"})
    world = SimpleNamespace(tmux=tmux)
    panegone.sweep(cfg, world, ["a"], now=1.0)
    _kill_like_cct(cfg, tmux, "a")
    tmux.panes["a"] = "back"  # restart: the name is live again at the next sweep
    panegone.sweep(cfg, world, ["a"], now=2.0)
    del tmux.panes["a"]
    assert panegone.sweep(cfg, world, [], now=3.0) == ["a"]


def test_pg_04_a_failed_list_call_is_not_a_death(cfg):
    tmux = FakeTmux({"a": "x"})
    world = SimpleNamespace(tmux=tmux)
    panegone.sweep(cfg, world, ["a"], now=1.0)
    tmux.hidden = True  # list-sessions returned [] but the session still answers
    assert panegone.sweep(cfg, world, [], now=2.0) == [] and _rows(cfg) == []


def test_pg_05_a_broken_state_file_is_an_errors_row_not_a_crash(cfg):
    os.makedirs(cfg.mon_dir)
    open(os.path.join(cfg.mon_dir, "panes-seen.json"), "w").write("[1, 2]")  # not an object
    world = SimpleNamespace(tmux=FakeTmux({"a": "x"}))
    assert panegone.sweep(cfg, world, ["a"], now=1.0) == []  # a list is read as "nothing seen"
    world.tmux.capture_pane = lambda n: (_ for _ in ()).throw(RuntimeError("tmux gone"))
    assert panegone.sweep(cfg, world, ["a"], now=999.0) == []
    assert errlog.read(cfg.cct_dir)[-1]["signature"] == "panegone-failed"


def test_pg_06_the_timeboxed_list_does_not_learn_the_vanished_agent(cfg):
    from cct import ttl

    tmux = FakeTmux({"a": "x"})
    world = SimpleNamespace(tmux=tmux)
    panegone.sweep(cfg, world, ["a"], now=1.0)
    del tmux.panes["a"]
    panegone.sweep(cfg, world, [], now=2.0)
    assert "a" not in ttl.timeboxed(cfg)


def test_pg_07_the_monitor_sweep_runs_it_and_preview_does_not(iso):
    from test_reaper import NOW, UUID, _Tmux, _World

    from cct import monitor as M

    name = iso.name("pgm")
    iso.write_mapping(name, uuid=UUID, engine="claude")
    tmux = _Tmux(name)
    world = _World(iso.cfg, tmux)
    M.monitor_pass(iso.cfg, world, reap="off", now=NOW, out=open(os.devnull, "w"))
    assert os.path.exists(os.path.join(iso.cfg.mon_dir, "panes-seen.json"))  # the sweep took part
    tmux.list_session_names = list  # the pane is gone, nothing of cct's behind it
    tmux.has_session = lambda n: False
    M.monitor_pass(iso.cfg, world, reap="off", now=NOW, out=open(os.devnull, "w"), preview=True)
    assert _rows(iso.cfg) == []  # --dry writes nothing
    M.monitor_pass(iso.cfg, world, reap="off", now=NOW + 1, out=open(os.devnull, "w"))
    assert [r["agent"] for r in _rows(iso.cfg)] == [name]


def test_pg_08_quiet_sweeps_touch_neither_tmux_nor_disk(cfg):
    calls = []
    tmux = FakeTmux({"a": "x"})
    real = tmux.capture_pane
    tmux.capture_pane = lambda n: (calls.append(n), real(n))[1]
    world = SimpleNamespace(tmux=tmux)
    panegone.sweep(cfg, world, ["a"], now=1.0)
    p = os.path.join(cfg.mon_dir, "panes-seen.json")
    m0 = os.stat(p).st_mtime_ns
    for i in range(2, 6):  # four more sweeps inside the refresh window
        panegone.sweep(cfg, world, ["a"], now=float(i))
    assert calls == ["a"] and os.stat(p).st_mtime_ns == m0
    panegone.sweep(cfg, world, ["a"], now=1.0 + panegone.TAIL_EVERY_S + 1)  # due: one capture
    assert calls == ["a", "a"]


# ── the pty holder records its engine's death at the source ──────────────────────────────────
TRACE = (
    'Traceback (most recent call last):\n  File "shim", line 40, in record\n'
    "FileNotFoundError: gone\n"
)


def _holder(cfg, tmp_path, session="bench-g5b"):
    from cct import ptyholder

    facts = ptyholder.HolderFacts(str(tmp_path / "pty"), cfg.cct_dir, dict(cfg.env))
    h = ptyholder.Holder(facts, "ident-1")
    h.session = session
    return h


def _pane(h, text):
    """A holder whose tmux capture-pane returns `text` (the pane still shows the traceback)."""
    h.pane_id, h.tmux_sock = "%1", "/x"
    h._tmux = lambda *a: SimpleNamespace(returncode=0, stdout=text)


def test_pg_09_an_engine_that_crashes_leaves_a_row_with_code_and_traceback(cfg, tmp_path):
    h = _holder(cfg, tmp_path)
    _pane(h, "❯ hello\n" + TRACE)
    h._engine_exited(1)
    (row,) = _rows(cfg)
    assert row["agent"] == "bench-g5b" and row["exit_code"] == 1 and row["source"] == "holder"
    assert row["tail"][-1] == "FileNotFoundError: gone" and "Traceback" in row["tail"][1]
    (err,) = errlog.read(cfg.cct_dir)
    assert err["name"] == "bench-g5b" and "exit code 1" in err["detail"]
    assert "FileNotFoundError: gone" in err["detail"]


def test_pg_10_no_pane_to_read_falls_back_to_what_the_holder_drained(cfg, tmp_path):
    h = _holder(cfg, tmp_path)
    h.buffer += TRACE.encode()  # no tmux: pane_id empty
    h._engine_exited(2)
    assert _rows(cfg)[0]["tail"][-1] == "FileNotFoundError: gone"


def test_pg_11_a_clean_exit_or_a_cct_kill_writes_nothing(cfg, tmp_path):
    h = _holder(cfg, tmp_path)
    _pane(h, TRACE)
    h._engine_exited(0)  # /exit: the agent chose it
    h2 = _holder(cfg, tmp_path, "killed-by-cct")
    _pane(h2, TRACE)
    panegone.expect(cfg, "killed-by-cct")  # kill_session ran first; the hangup killed the engine
    h2._engine_exited(-1)
    assert _rows(cfg) == [] and errlog.read(cfg.cct_dir) == []


def test_pg_12_the_sweep_after_a_holder_row_writes_no_second_one(cfg, tmp_path):
    tmux = FakeTmux({"bench-g5b": "banner"})
    world = SimpleNamespace(tmux=tmux)
    panegone.sweep(cfg, world, ["bench-g5b"], now=1.0)
    h = _holder(cfg, tmp_path)
    _pane(h, TRACE)
    h._engine_exited(1)
    del tmux.panes["bench-g5b"]
    assert panegone.sweep(cfg, world, [], now=2.0) == []  # the holder's marker covers it
    assert len(_rows(cfg)) == 1 and len(errlog.read(cfg.cct_dir)) == 1


def test_pg_13_recording_never_raises_into_the_holder(cfg, tmp_path):
    h = _holder(cfg, tmp_path)
    _pane(h, TRACE)

    def boom(*a):
        if a[0] == "capture-pane":
            raise RuntimeError("tmux exploded")

    h._tmux = boom
    h._engine_exited(1)  # must still finish the exit
    assert h.reason == "engine-exited"
    panegone.record_exit(SimpleNamespace(cct_dir="\0bad", env={}), "x", tail=[])  # no raise


# ── #1157: a shared cause is ONE errors row, and says reboot / tmux restart / mass ───────────
def _lose(cfg, tmux, names, boot=None, server=None, monkeypatch=None):
    monkeypatch.setattr(panegone, "_boot_epoch", lambda now, path="": boot)
    tmux.server_info = lambda: server
    world = SimpleNamespace(tmux=tmux)
    panegone.sweep(cfg, world, list(tmux.panes), now=100.0)
    for n in names:
        del tmux.panes[n]
    return panegone.sweep(cfg, world, list(tmux.panes), now=160.0)


def test_pg_14_a_reboot_is_one_row_with_cause_reboot(cfg, monkeypatch):
    tmux = FakeTmux({"a": "x", "b": "y", "keep": "z"})
    assert sorted(_lose(cfg, tmux, ["a", "b"], boot=120.0, monkeypatch=monkeypatch)) == ["a", "b"]
    assert [r["cause"] for r in _rows(cfg)] == ["reboot", "reboot"]
    (err,) = errlog.read(cfg.cct_dir)
    assert err["signature"] == "pane-gone-reboot" and "a, b" in err["detail"]
    assert "tmux server pid/start unknown" in err["detail"]


def test_pg_15_a_younger_tmux_server_is_a_tmux_restart(cfg, monkeypatch):
    tmux = FakeTmux({"a": "x", "b": "y"})
    _lose(cfg, tmux, ["a"], boot=10.0, server=(4242, 130.0), monkeypatch=monkeypatch)
    (err,) = errlog.read(cfg.cct_dir)
    assert err["signature"] == "pane-gone-tmux-restart" and "4242" in err["detail"]


def test_pg_16_three_in_one_sweep_without_a_cause_is_mass_and_a_lone_exit_is_not(cfg, monkeypatch):
    tmux = FakeTmux(dict.fromkeys("abcd", "x"))
    _lose(cfg, tmux, ["a", "b", "c"], boot=10.0, server=(1, 50.0), monkeypatch=monkeypatch)
    (err,) = errlog.read(cfg.cct_dir)
    assert err["signature"] == "pane-gone-mass" and len(_rows(cfg)) == 3
    tmux2 = FakeTmux({"a": "x", "b": "y"})
    _lose(cfg, tmux2, ["a"], boot=10.0, server=(1, 50.0), monkeypatch=monkeypatch)
    assert errlog.read(cfg.cct_dir)[-1]["signature"] == "pane-gone-unexpected"
    assert _rows(cfg)[-1]["cause"] == "unexpected"


def test_pg_17_boot_epoch_reads_uptime_and_survives_garbage(tmp_path):
    p = tmp_path / "up"
    p.write_text("100.5 200.0\n")
    assert panegone._boot_epoch(1000.0, str(p)) == 899.5
    p.write_text("")
    assert panegone._boot_epoch(1000.0, str(p)) is None
    assert panegone._boot_epoch(1000.0, str(tmp_path / "none")) is None
    assert panegone._ts(None) == "unknown"


def test_pg_18_server_info_parses_tmux_and_a_world_without_it_is_unknown(cfg):
    real = Tmux(cfg)
    answer = SimpleNamespace(returncode=0, stdout="4242 1700000000\n", stderr="")
    real.run = lambda *a, **k: answer
    assert real.server_info() == (4242, 1700000000.0)
    real.run = lambda *a, **k: SimpleNamespace(returncode=1, stdout="", stderr="no server")
    assert real.server_info() is None
    assert panegone._server_info(SimpleNamespace(tmux=object())) is None


def test_launch_reason_quotes_this_launch_only_and_never_a_command_line_or_token(tmp_path):
    cfg = SimpleNamespace(cct_dir=str(tmp_path))
    rows = [
        {"event": "pane-gone", "agent": "x", "ts": 50.0, "tail": ["an older death"]},
        {"event": "pane-gone", "agent": "other", "ts": 200.0, "tail": ["not ours"]},
        {"event": "pane-gone", "agent": "x", "ts": 200.0, "tail": ["\x1b[31mbad cfg\x1b[0m", ""]},
    ]
    (tmp_path / "harness.jsonl").write_text(
        'a torn line\n[1]\n{"event": "pane-gone", "agent": "x"}\n'
        '{"event": "pane-gone", "agent": "x", "ts": "late"}\n'
        + "".join(json.dumps(r) + "\n" for r in rows)
    )
    log = tmp_path / "i.holder.log"
    log.write_text(
        "10:00:00 holder pid=1 bound /p\n10:00:00 an older life\n"
        "10:01:00 holder pid=2 bound /p\n10:01:00 engine pid=3 argv=['codex', 'the brief'] cwd=/w\n"
        "10:01:01 respawned face #1: env K=v cct pty-host\n10:01:01 engine pid=3 exited code=1\n"
    )
    got = panegone.launch_reason(cfg, "x", str(log), 100.0)
    assert "bad cfg" in got and "\x1b" not in got and "exited code=1" in got and str(log) in got
    assert "argv=[not shown]" in got and "respawned face #1: [not shown]" in got
    for absent in ("older death", "not ours", "older life", "the brief", "K=v"):
        assert absent not in got, absent


def test_launch_reason_is_empty_when_nothing_speaks_and_reads_a_holder_traceback(tmp_path):
    cfg = SimpleNamespace(cct_dir=str(tmp_path))
    log = tmp_path / "i.holder.log"
    assert panegone.launch_reason(cfg, "x", str(log), 0.0) == ""
    log.write_text("Traceback (most recent call last):\nOSError: boom\n")
    assert "OSError: boom" in panegone.launch_reason(cfg, "x", str(log), 0.0)
    os.utime(log, (10, 10))  # untouched by this launch
    assert panegone.launch_reason(cfg, "x", str(log), 1000.0) == ""


def test_pg_19_a_kill_marker_ends_when_the_name_is_launched_again(cfg):
    marker = os.path.join(cfg.mon_dir, "expected-gone", "a")
    panegone.started(cfg, "a", 1000.0)  # never killed: nothing to end
    panegone.expect(cfg, "a")
    os.utime(marker, (1000, 1000))
    panegone.started(cfg, "a", 999.0)  # a kill of the NEW session, racing the launch: kept
    assert os.path.exists(marker)
    panegone.started(cfg, "a", 1001.0)
    assert not os.path.exists(marker) and not panegone.is_expected(cfg, "a")


def test_pg_20_an_old_marker_does_not_explain_a_death_seen_now(cfg):
    marker = os.path.join(cfg.mon_dir, "expected-gone", "a")
    panegone.expect(cfg, "a")
    assert panegone.is_expected(cfg, "a")
    old = time.time() - panegone.EXPECT_TTL - 5
    os.utime(marker, (old, old))
    assert not panegone.is_expected(cfg, "a")
    for value, want in (("3600", True), ("60", False), ("junk", False)):
        env = {**cfg.env, "CCT_AUTOREVIVE_MAX_AGE": value}
        assert panegone.is_expected(dataclasses.replace(cfg, env=env), "a") is want
    # the monitor's 30-minute sweep still reads it: a kill between two sweeps is no finding
    panegone.sweep(cfg, SimpleNamespace(tmux=FakeTmux({"a": "x"})), ["a"], old - 5)
    panegone.expect(cfg, "a")
    os.utime(marker, (old, old))
    assert panegone.sweep(cfg, SimpleNamespace(tmux=FakeTmux({})), [], time.time()) == []


def test_pg_21_a_recorded_death_is_not_a_kill(cfg):
    assert not panegone.recorded(cfg, "a")
    panegone.record_exit(cfg, "a", tail=[], source="holder")
    assert panegone.recorded(cfg, "a") and not panegone.is_expected(cfg, "a")
    assert panegone.recorded(cfg, "a", "holder") and not panegone.recorded(cfg, "a", "sweep")
    marker = panegone._recorded_path(cfg, "a")
    old = time.time() - panegone.EXPECT_TTL - 60
    os.utime(marker, (old, old))
    assert not panegone.recorded(cfg, "a")
    panegone.started(cfg, "a", time.time())  # launched again: that death is over
    assert not os.path.exists(marker)
