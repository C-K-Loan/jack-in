"""Safe rollout: unexpected tmux death -> paced auto revive; `cct <name>` reattaches."""

import dataclasses
import io
import json
import os
import subprocess
import time

import pytest

from cct import (
    autorevive,
    cli,
    daemon,
    items,
    lifecycle,
    panegone,
    ptyholder,
    reattach,
    recover,
    tmuxscope,
)
from cct.engines import ENGINES
from cct.errors import CctError


class _Tmux:
    base = ("tmux", "-L", "t")

    def __init__(self, names=()):
        self.up = True
        self.ident = "100:1000"
        self.names = list(names)
        self.wedged = False

    def unreadable(self):
        return ""

    def run(self, *args):
        assert args[0] == "list-sessions"
        if self.wedged:
            raise CctError("wedged", 3)
        if not self.up:
            return subprocess.CompletedProcess(args, 1, "", "no server running")
        out = "".join(f"{self.ident}\t{n}\n" for n in self.names)
        return subprocess.CompletedProcess(args, 0, out, "")

    def has_session(self, name):
        if self.wedged:
            raise CctError("wedged", 3)
        return self.up and name in self.names

    def incarnation(self, name):
        return f"${name} {self.ident}" if self.has_session(name) else ""

    def same_session(self, incarnation):
        return any(incarnation == self.incarnation(n) for n in self.names)

    def exec_attach(self, name):  # the legacy exec path
        self.execed = name


class _World:
    def __init__(self, cfg, names=()):
        self.cfg = cfg
        self.tmux = _Tmux(names)
        self.tmux.cfg = cfg

    def live_names(self):
        return list(self.tmux.names) if self.tmux.up else []


def _stamp(ago):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - ago))


def _cfg(iso, **env):
    c = iso.cfg
    return dataclasses.replace(c, env={**c.env, **{k: str(v) for k, v in env.items()}})


@pytest.fixture
def fleet(iso, monkeypatch):
    """a,b,c,d live in tmux and in the status store; e has a status but was never a tmux session;
    old is idle for days; gone has no status (cct kill dropped it)."""
    maps = {iso.name(n): {"uuid": f"u-{n}", "cwd": f"/w/{n}"} for n in "abcde"}
    maps[iso.name("old")] = {"uuid": "u-old", "cwd": "/w/o"}
    maps[iso.name("gone")] = {"uuid": "u-gone", "cwd": "/w/g"}
    recs = {f"u-{n}": {"state": "working", "updated_at": _stamp(300)} for n in "abcde"}
    recs["u-old"] = {"state": "idle", "updated_at": _stamp(3 * 86400)}
    monkeypatch.setattr(recover.fleet, "scan_mappings", lambda cfg: maps)
    monkeypatch.setattr(
        recover.status, "record", lambda cfg, name, uuid="": recs.get(uuid or name, {})
    )
    revived = []
    monkeypatch.setattr(recover, "_revive", lambda cfg, w, n, out: revived.append(n) or True)
    alerts = []
    monkeypatch.setattr(
        autorevive.items, "post", lambda cfg, w, kind, text, **kw: alerts.append((kind, text, kw))
    )
    live = [iso.name(n) for n in "abcd"] + [iso.name("old"), iso.name("gone")]
    return maps, revived, alerts, live


def _log(cfg):
    with open(os.path.join(cfg.cct_dir, "autorevive.log")) as fh:
        return fh.read()


def _die(world, cfg, t, **kw):
    """One tick with the server up (the snapshot), then the server dies and one tick finds out."""
    autorevive.tick(cfg, world, now=t, load=lambda: 0.1)
    world.tmux.up = False
    autorevive.tick(cfg, world, now=t + 1, load=lambda: 0.1, **kw)


def test_ar_01_unexpected_death_revives_only_the_live_ones_paced(iso, fleet):
    _maps, revived, alerts, live = fleet
    cfg = _cfg(iso, CCT_AUTOREVIVE_BATCH=2, CCT_AUTOREVIVE_GAP=30)
    world = _World(cfg, live)
    t = 1000.0
    _die(world, cfg, t)
    assert revived == [iso.name("a"), iso.name("b")]  # first batch of 2, right away
    autorevive.tick(cfg, world, now=t + 10, load=lambda: 0.1)
    assert len(revived) == 2  # the gap has not passed
    autorevive.tick(cfg, world, now=t + 40, load=lambda: 0.1)
    assert revived == [iso.name(n) for n in "abcd"]  # e (never in tmux), old, gone: never
    autorevive.tick(cfg, world, now=t + 90, load=lambda: 0.1)
    assert len(revived) == 4
    assert len(alerts) == 1 and alerts[0][0] == "fyi" and alerts[0][2]["high"] is True
    assert "4 agents" in alerts[0][1]
    assert "done: 4 revived, 0 refused" in _log(cfg)


def test_ar_02_load_gate_waits_then_goes(iso, fleet):
    _maps, revived, _alerts, live = fleet
    cfg = _cfg(iso, CCT_AUTOREVIVE_MAX_LOAD=4)
    world = _World(cfg, live)
    autorevive.tick(cfg, world, now=10.0, load=lambda: 0.1)
    world.tmux.up = False
    for t in (11.0, 12.0, 13.0):
        autorevive.tick(cfg, world, now=t, load=lambda: 9.5)
    assert revived == []
    assert _log(cfg).count("waiting: load1 9.5 > 4") == 1  # logged once, not every tick
    autorevive.tick(cfg, world, now=14.0, load=lambda: 1.0)
    assert len(revived) == 3  # the default batch


def test_ar_03_hold_marker_makes_the_death_deliberate(iso, fleet):
    _maps, revived, alerts, live = fleet
    cfg = iso.cfg
    world = _World(cfg, live)
    autorevive.hold(cfg)
    _die(world, cfg, time.time())
    assert revived == [] and alerts == []
    assert "deliberate (hold marker)" in _log(cfg)
    assert not os.path.exists(os.path.join(cfg.cct_dir, "autorevive.hold"))  # consumed
    world.tmux.up = True
    world.tmux.ident = "200:2000"
    autorevive.tick(cfg, world, now=time.time() + 5, load=lambda: 0.1)  # new server, normal again


def test_ar_03b_a_consumed_hold_still_marks_that_server_deliberate_for_its_holders(iso, fleet):
    _maps, _revived, _alerts, live = fleet
    cfg = iso.cfg
    world = _World(cfg, live)
    assert not panegone.deliberate_death(cfg, "100:1000")  # nothing held
    autorevive.hold(cfg)
    now = time.time() + 1
    assert panegone.deliberate_death(cfg, "999:9", now)  # a fresh, unconsumed hold: any server
    _die(world, cfg, now)  # the watcher consumes it for server 100:1000
    assert not os.path.exists(os.path.join(cfg.cct_dir, "autorevive.hold"))
    assert panegone.deliberate_death(cfg, "100:1000", now)  # its holders still read it
    assert not panegone.deliberate_death(cfg, "200:2000", now)  # a later server's death is not
    assert not panegone.deliberate_death(cfg, "", now)
    assert not panegone.deliberate_death(cfg, "100:1000", now + 2 * autorevive.HOLD_TTL)


def test_ar_04_a_stale_hold_is_ignored_and_dropped(iso, fleet):
    _maps, revived, _alerts, live = fleet
    cfg = iso.cfg
    world = _World(cfg, live)
    path = autorevive.hold(cfg)
    old = time.time() - 2 * autorevive.HOLD_TTL
    os.utime(path, (old, old))
    _die(world, cfg, time.time())
    assert len(revived) == 3 and not os.path.exists(path)


def test_ar_05_an_old_sighting_is_a_host_outage_not_a_tmux_crash(iso, fleet):
    _maps, revived, _alerts, live = fleet
    cfg = _cfg(iso, CCT_AUTOREVIVE_MAX_AGE=60)
    world = _World(cfg, live)
    autorevive.tick(cfg, world, now=1000.0, load=lambda: 0.1)
    world.tmux.up = False
    autorevive.tick(cfg, world, now=1500.0, load=lambda: 0.1)
    assert revived == [] and "last sighting is 500s old" in _log(cfg)


def test_ar_06_a_deliberately_killed_agent_is_skipped(iso, fleet):
    _maps, revived, _alerts, live = fleet
    cfg = _cfg(iso, CCT_AUTOREVIVE_BATCH=10)
    world = _World(cfg, live)
    autorevive.tick(cfg, world, now=1.0, load=lambda: 0.1)
    panegone.expect(cfg, iso.name("b"))  # `cct kill b` seconds before the crash
    world.tmux.up = False
    autorevive.tick(cfg, world, now=2.0, load=lambda: 0.1)
    assert revived == [iso.name(n) for n in "acd"]


def test_ar_07_a_death_is_handled_once_and_an_empty_fleet_raises_nothing(iso, monkeypatch):
    cfg = iso.cfg
    monkeypatch.setattr(recover.fleet, "scan_mappings", lambda c: {})
    alerts = []
    monkeypatch.setattr(autorevive.items, "post", lambda *a, **k: alerts.append(a))
    world = _World(cfg, ["x"])
    _die(world, cfg, 1.0)
    autorevive.tick(cfg, world, now=9.0, load=lambda: 0.1)  # still down: no second look
    assert alerts == [] and _log(cfg).count("no live agent to revive") == 1


def test_ar_08_a_dead_server_never_seen_up_does_nothing(iso):
    cfg = iso.cfg
    world = _World(cfg)
    world.tmux.up = False
    autorevive.tick(cfg, world, now=1.0)
    assert not os.path.exists(os.path.join(cfg.cct_dir, "autorevive.log"))


def test_ar_09_wedged_tmux_disabled_and_locked_ticks_are_noops(iso, fleet):
    _maps, revived, _alerts, live = fleet
    cfg = iso.cfg
    world = _World(cfg, live)
    world.tmux.wedged = True
    autorevive.tick(cfg, world, now=1.0)
    assert not os.path.exists(os.path.join(cfg.cct_dir, "autorevive.json"))
    world.tmux.wedged = False
    off = _cfg(iso, CCT_AUTOREVIVE="off")
    autorevive.tick(off, _World(off, live), now=1.0)
    assert not os.path.exists(os.path.join(cfg.cct_dir, "autorevive.json"))
    import fcntl

    with open(os.path.join(cfg.cct_dir, "autorevive.lock"), "a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        autorevive.tick(cfg, world, now=1.0)  # a tick in flight: skipped, not queued
    assert not os.path.exists(os.path.join(cfg.cct_dir, "autorevive.json")) and revived == []


def test_ar_10_a_refused_revive_is_counted_and_the_alert_failure_is_not_fatal(
    iso, fleet, monkeypatch
):
    _maps, _revived, _alerts, live = fleet
    cfg = _cfg(iso, CCT_AUTOREVIVE_BATCH=10, CCT_AUTOREVIVE_GAP="x")
    monkeypatch.setattr(recover, "_revive", lambda cfg, w, n, out: n.endswith("a") is False)

    def boom(*a, **k):
        raise CctError("no inbox", 3)

    monkeypatch.setattr(autorevive.items, "post", boom)
    world = _World(cfg, live)
    _die(world, cfg, 1.0)
    log = _log(cfg)
    assert f"NOT revived {iso.name('a')}" in log and "done: 3 revived, 1 refused" in log


def test_ar_11_stale_pty_debris_is_cleared_like_recover_apply(iso, fleet, monkeypatch):
    _maps, _revived, _alerts, live = fleet
    cfg = iso.cfg
    junk = os.path.join(cfg.cct_dir, "junk.sock")
    open(junk, "w").close()
    real = recover.plan
    monkeypatch.setattr(
        recover, "plan", lambda c, w, **k: {**real(c, w, **k), "debris": [junk, "/no/such/file"]}
    )
    _die(_World(cfg, live), cfg, 1.0)
    assert not os.path.exists(junk)


def test_ar_12_real_alert_item_lands_in_the_dash_inbox(iso, monkeypatch):
    cfg = iso.cfg
    monkeypatch.setattr(
        recover.fleet, "scan_mappings", lambda c: {iso.name("a"): {"uuid": "u", "cwd": "/w"}}
    )
    monkeypatch.setattr(
        recover.status, "record", lambda c, n, u="": {"state": "idle", "updated_at": _stamp(5)}
    )
    monkeypatch.setattr(recover, "_revive", lambda *a: True)
    world = _World(cfg, [iso.name("a")])
    _die(world, cfg, 1.0)
    rows = items.rows(cfg, open_only=True)
    assert len(rows) == 1 and rows[0]["kind"] == "fyi" and rows[0]["from"] == "cct-autorevive"


def test_ar_13_the_cli_verbs(iso):
    cfg = iso.cfg
    world = _World(cfg, ["x"])
    out = io.StringIO()
    assert autorevive.cmd_autorevive(cfg, world, [], out=out) == 0
    assert "tmux server seen: -" in out.getvalue() and "hold marker: no" in out.getvalue()
    out = io.StringIO()
    autorevive.cmd_autorevive(cfg, world, ["hold"], out=out)
    assert "deliberate" in out.getvalue() and os.path.exists(autorevive._hold_path(cfg))
    out = io.StringIO()
    autorevive.cmd_autorevive(cfg, world, ["tick"], out=out)
    out = io.StringIO()
    autorevive.cmd_autorevive(_cfg(iso, CCT_AUTOREVIVE="off"), world, ["status"], out=out)
    assert "OFF" in out.getvalue()
    assert "sessions: 1" in _status_text(cfg, world)
    for bad in (["nope"], ["hold", "x"]):
        with pytest.raises(CctError, match=r"usage: cct autorevive \["):
            autorevive.cmd_autorevive(cfg, world, bad)
    assert cli.cmd_autorevive(cfg, ["status"]) == 0


def _status_text(cfg, world):
    out = io.StringIO()
    autorevive.cmd_autorevive(cfg, world, ["status"], out=out)
    return out.getvalue()


def test_ar_14_sessions_parser_survives_junk(iso):
    w = _World(iso.cfg, ["a"])
    assert autorevive._sessions(w) == ("100:1000", ["a"])
    w.tmux.names = []
    assert autorevive._sessions(w) == ("", [])


def test_ar_15_num_falls_back_on_garbage(iso):
    assert autorevive._num(_cfg(iso, CCT_AUTOREVIVE_GAP="zz"), "CCT_AUTOREVIVE_GAP", 30.0) == 30.0
    assert autorevive._log(iso.cfg, "x", 1.0) is None  # the dir exists: appends


# ---- daemon wiring ----


def test_ar_20_interval_from_env():
    assert daemon.autorevive_interval({}) == 5.0
    assert daemon.autorevive_interval({"CCT_AUTOREVIVE": "off"}) == 0.0
    assert daemon.autorevive_interval({"CCT_AUTOREVIVE_INTERVAL": "2.5"}) == 2.5
    assert daemon.autorevive_interval({"CCT_AUTOREVIVE_INTERVAL": "zz"}) == 5.0


def test_ar_21_pump_forks_one_watcher_at_a_time(tmp_path, monkeypatch):
    srv = daemon.Server(str(tmp_path), autorevive=5.0)
    srv._threads = lambda: 1
    forks = []
    srv._fork = lambda: forks.append(1) or 4321
    srv.clock = lambda: 100.0
    srv._autorevive_pump()
    assert forks == [1] and srv.ar_pid == 4321 and srv.ar_next == 105.0
    monkeypatch.setattr(os, "waitpid", lambda pid, fl: (0, 0))  # still running
    srv._autorevive_pump()
    assert forks == [1]
    monkeypatch.setattr(os, "waitpid", lambda pid, fl: (pid, 0))  # done
    srv.clock = lambda: 101.0
    srv._autorevive_pump()  # reaped, but the next slot is not due
    assert srv.ar_pid == 0 and forks == [1]
    srv.clock = lambda: 106.0
    srv._threads = lambda: 2
    srv._autorevive_pump()  # a thread in the parent: never fork
    assert forks == [1]
    srv._threads = lambda: 1
    srv._autorevive_pump()
    assert forks == [1, 1]

    def gone(pid, fl):
        raise ChildProcessError

    monkeypatch.setattr(os, "waitpid", gone)
    srv.clock = lambda: 200.0
    srv._autorevive_pump()  # an already-reaped child counts as done
    assert forks == [1, 1, 1]


def test_ar_22_pump_is_off_at_zero_and_survives_a_failed_fork(tmp_path):
    srv = daemon.Server(str(tmp_path))
    srv._fork = lambda: 1 / 0
    srv._autorevive_pump()  # ar_every 0: nothing, not even the fork
    srv = daemon.Server(str(tmp_path), autorevive=1.0)
    srv._threads = lambda: 1

    def no_fork():
        raise OSError("EAGAIN")

    srv._fork = no_fork
    srv._autorevive_pump()
    assert srv.ar_pid == 0


def test_ar_23_the_forked_child_runs_the_tick_and_exits(tmp_path, monkeypatch):
    srv = daemon.Server(str(tmp_path), autorevive=1.0)
    srv._threads = lambda: 1
    srv._fork = lambda: 0  # this process "is" the child
    exits, ran = [], []
    srv._exit = exits.append
    monkeypatch.setattr(daemon, "run_autorevive", ran.append)

    class _S:
        closed = 0

        def close(self):
            _S.closed += 1

    srv.srv = _S()
    srv.conns = [type("C", (), {"sock": _S()})()]
    srv.jobs = {"k": type("J", (), {"rfd": os.open(os.devnull, os.O_RDONLY)})()}
    srv._autorevive_pump()
    assert exits == [0] and ran == [str(tmp_path)] and _S.closed == 2
    srv.srv = None
    srv.conns, srv.jobs, srv.ar_next = [], {}, 0.0
    monkeypatch.setattr(daemon, "run_autorevive", lambda d: 1 / 0)
    srv._autorevive_pump()
    assert exits == [0, 1]


def test_ar_24_run_autorevive_ticks_against_the_given_dir(iso, monkeypatch):
    seen = []
    monkeypatch.setattr(autorevive, "tick", lambda cfg, world, **k: seen.append(cfg.cct_dir))
    for key, value in iso.env.items():
        monkeypatch.setenv(key, value)
    daemon.run_autorevive(iso.cct_dir)
    assert seen == [iso.cct_dir]


def test_ar_25_main_passes_the_interval(tmp_path, monkeypatch):
    got = {}

    class _Srv:
        def __init__(self, *a, **k):
            got.update(k)

        def bind(self):
            return None

        def serve_forever(self, s):
            return 0

    monkeypatch.setattr(daemon, "Server", _Srv)
    monkeypatch.setattr(daemon, "install_streams", lambda: None)
    assert daemon.main([], {"HOME": str(tmp_path), "CCT_DIR": str(tmp_path)}) == 0
    assert got["autorevive"] == 5.0


# ---- the attach side ----


def _attach_world(iso, **env):
    return _World(_cfg(iso, **env), ["me"])


@pytest.fixture
def tty(monkeypatch):
    monkeypatch.setattr(reattach.sys.stdin, "isatty", lambda: True, raising=False)


class _Err(io.StringIO):
    def __init__(self, tty=False):
        super().__init__()
        self._tty = tty

    def isatty(self):
        return self._tty


class _Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


def test_ar_30_a_detach_returns_the_tmux_rc(iso, tty):
    w = _attach_world(iso)
    assert reattach.attach(w.tmux, "me", attach_once=lambda w, n: 0, err=_Err()) == 0


def test_ar_31_pane_gone_spinner_then_reattach_when_back(iso, tty):
    w = _attach_world(iso)
    clock, calls = _Clock(), []

    def once(world, name):
        calls.append(name)
        if len(calls) == 1:
            world.names = []  # the pane died under us
            world.up = False
            return 1
        return 0  # second attach: the user detaches

    def sleep(s):
        clock.sleep(s)
        if clock.t >= 3:  # auto revive brought it back
            w.tmux.up, w.tmux.names = True, ["me"]

    err = _Err(tty=True)
    rc = reattach.attach(w.tmux, "me", attach_once=once, sleep=sleep, clock=clock, err=err)
    assert rc == 0 and calls == ["me", "me"]
    assert "reconnecting me…" in err.getvalue() and "went away" in err.getvalue()


def test_ar_32_ctrl_c_while_waiting_exits_130(iso, tty):
    w = _attach_world(iso)

    def once(world, name):
        world.names = []
        return 1

    def sleep(s):
        raise KeyboardInterrupt

    err = _Err()
    assert (
        reattach.attach(w.tmux, "me", attach_once=once, sleep=sleep, clock=_Clock(), err=err) == 130
    )
    assert "Ctrl-C" in err.getvalue()


def test_ar_33_gives_up_after_the_bound_with_the_retry_command(iso, tty):
    w = _attach_world(iso, CCT_RECONNECT_WAIT=5)
    clock = _Clock()

    def once(world, name):
        world.names = []
        world.wedged = True  # even a wedged tmux just counts as "not yet"
        return 1

    err = _Err()
    rc = reattach.attach(w.tmux, "me", attach_once=once, sleep=clock.sleep, clock=clock, err=err)
    assert rc == 3 and "gave up waiting for 'me' after 5s; `cct me` retries" in err.getvalue()


def test_ar_34_a_deliberate_kill_waits_only_the_grace(iso, tty):
    w = _attach_world(iso)
    clock = _Clock()

    def once(world, name):
        world.names = []
        panegone.expect(world.cfg, name)  # `cct kill me`
        return 0

    err = _Err()
    rc = reattach.attach(w.tmux, "me", attach_once=once, sleep=clock.sleep, clock=clock, err=err)
    assert rc == 0 and clock.t == reattach.GRACE_S and "stopped on purpose" in err.getvalue()


def test_ar_35_wait_zero_or_no_tty_keeps_the_exec(iso, monkeypatch):
    w = _attach_world(iso, CCT_RECONNECT_WAIT=0)
    monkeypatch.setattr(reattach.sys.stdin, "isatty", lambda: True, raising=False)
    assert (
        reattach.attach(w.tmux, "me", attach_once=lambda *a: 1 / 0) == 0 and w.tmux.execed == "me"
    )
    w = _attach_world(iso)
    monkeypatch.setattr(reattach.sys.stdin, "isatty", lambda: False, raising=False)
    reattach.attach(w.tmux, "me", attach_once=lambda *a: 1 / 0)
    assert w.tmux.execed == "me"
    w = _attach_world(iso, CCT_RECONNECT_WAIT="zz")
    monkeypatch.setattr(reattach.sys.stdin, "isatty", lambda: True, raising=False)
    assert (
        reattach.attach(w.tmux, "me", attach_once=lambda *a: 0, err=_Err()) == 0
    )  # bad value: 600


def test_ar_36_attach_once_runs_tmux_as_a_child(iso, monkeypatch):
    seen = []
    monkeypatch.setattr(reattach.subprocess, "call", lambda argv: seen.append(argv) or 0)
    assert reattach._attach_once(_World(iso.cfg).tmux, "me") == 0
    # #1354 r1: attach auto-starts a server, so with the key on (base_env) the child
    # runs under the same setpriv --no-new-privs prefix as a spawn.
    assert seen == [
        [*tmuxscope.no_new_privs_prefix(iso.cfg), "tmux", "-L", "t", "attach", "-t", "=me"]
    ]


# ---- interplay with #1212 (dead cell panes kept by remain-on-exit, `cct <name>` bury+resume) ----


def test_ar_40_a_kept_dead_pane_is_buried_then_revived_once(iso, fleet, monkeypatch):
    _maps, revived, _alerts, live = fleet
    cfg = _cfg(iso, CCT_AUTOREVIVE_BATCH=10)
    world = _World(cfg, live)
    order = []
    monkeypatch.setattr(autorevive.panegone, "bury", lambda c, w, n: order.append(("bury", n)))
    monkeypatch.setattr(
        recover, "_revive", lambda c, w, n, out: order.append(("revive", n)) or True
    )
    _die(world, cfg, 1.0)
    a = iso.name("a")
    assert order[:2] == [("bury", a), ("revive", a)]  # the name is freed before the resume
    assert [k for k, _ in order].count("revive") == 4


def test_ar_41_a_name_that_came_up_meanwhile_is_not_revived_twice(iso, fleet, monkeypatch):
    _maps, revived, _alerts, live = fleet
    cfg = _cfg(iso, CCT_AUTOREVIVE_BATCH=10)
    world = _World(cfg, live)
    up = iso.name("b")
    # `cct b` buried its dead pane and resumed it: by the time the daemon looks it is live
    monkeypatch.setattr(autorevive.panegone, "bury", lambda c, w, n: None)
    real = world.tmux.has_session
    world.tmux.has_session = lambda n: n == up or real(n)
    _die(world, cfg, 1.0)
    assert up not in revived and len(revived) == 3
    assert "revived " + up in _log(cfg)  # counted as brought up, not as a failure


def test_ar_42_a_held_spawn_lock_skips_the_name(iso, fleet, monkeypatch):
    _maps, revived, _alerts, live = fleet
    cfg = _cfg(iso, CCT_AUTOREVIVE_BATCH=10)
    world = _World(cfg, live)
    busy = iso.name("c")
    import contextlib

    from cct import spawnlock

    @contextlib.contextmanager
    def locked(c, name, **kw):
        if name == busy:
            raise CctError("spawn lock held", 3)
        yield

    monkeypatch.setattr(spawnlock, "spawn_lock", locked)
    monkeypatch.setattr(autorevive.panegone, "bury", lambda c, w, n: None)
    _die(world, cfg, 1.0)
    assert busy not in revived and len(revived) == 3
    assert f"NOT revived {busy}" in _log(cfg)


# ---- coverage of the remaining attach arms ----


def test_ar_50_a_quiet_terminal_waits_without_a_spinner_and_reattaches(iso, tty):
    w = _attach_world(iso)
    clock, calls = _Clock(), []

    def once(world, name):
        calls.append(1)
        if len(calls) == 1:
            world.names = []
            return 1
        return 0

    def sleep(s):
        clock.sleep(s)
        w.tmux.names = ["me"]  # back after one poll

    err = _Err(tty=False)
    assert reattach.attach(w.tmux, "me", attach_once=once, sleep=sleep, clock=clock, err=err) == 0
    assert "\r" not in err.getvalue() and len(calls) == 2


def test_ar_51_tmux_attach_runs_the_reconnect_loop_and_exits_nonzero(iso, monkeypatch):
    from cct import tmuxctl

    rcs = iter([130, 0])
    monkeypatch.setattr(reattach, "attach", lambda tmux, name: next(rcs))
    with pytest.raises(SystemExit) as e:
        tmuxctl.Tmux(iso.cfg).attach("me")
    assert e.value.code == 130
    assert tmuxctl.Tmux(iso.cfg).attach("me") is None  # a clean detach returns


def test_ar_52_exec_attach_is_the_old_exec(iso, monkeypatch):
    from cct import tmuxctl

    seen = []
    monkeypatch.setattr(tmuxctl.os, "execvp", lambda f, argv: seen.append(argv))
    tmuxctl.Tmux(iso.cfg).exec_attach("me")
    assert seen[0][-3:] == ["attach", "-t", "=me"]


# --- P1: agents alive at the crash whose pty holder is still shutting down are not dropped ---


def _holders(monkeypatch, up):
    """`up` is the set of names whose holder/engine still runs; the test shrinks it."""
    monkeypatch.setattr(recover, "_held", lambda cfg, name, m: any(name == n for n in up))


def test_ar_60_a_master_whose_holder_is_still_up_at_the_death_is_revived_after(
    iso, fleet, monkeypatch
):
    _maps, revived, alerts, live = fleet
    cfg = _cfg(iso, CCT_AUTOREVIVE_BATCH=10)
    world = _World(cfg, live)
    master = iso.name("a")
    up = {master}
    _holders(monkeypatch, up)
    autorevive.tick(cfg, world, now=1.0, load=lambda: 0.1)
    world.tmux.up = False
    autorevive.tick(cfg, world, now=2.0, load=lambda: 0.1)
    assert revived == [iso.name(n) for n in "bcd"]  # the plan ran before its holder died
    assert master in alerts[0][1]
    autorevive.tick(cfg, world, now=5.0, load=lambda: 0.1)
    assert master not in revived  # a held agent is never revived
    up.clear()  # the holder shut the engine down
    autorevive.tick(cfg, world, now=8.0, load=lambda: 0.1)
    assert "its holder is down now" in _log(cfg) and master not in revived  # the gap holds
    autorevive.tick(cfg, world, now=33.0, load=lambda: 0.1)
    assert revived == [iso.name(n) for n in "bcda"]
    autorevive.tick(cfg, world, now=70.0, load=lambda: 0.1)
    assert len(revived) == 4  # once


def test_ar_60b_a_holder_that_orphans_after_the_death_is_revived_through_the_reattach_check(
    iso, fleet, monkeypatch
):
    _maps, revived, _alerts, live = fleet
    cfg = _cfg(iso, CCT_AUTOREVIVE_BATCH=10)
    world = _World(cfg, live)
    master = iso.name("a")
    up, orphans = {master}, set()
    _holders(monkeypatch, up)
    monkeypatch.setattr(recover, "_orphaned", lambda cfg, m, name: name in orphans)
    autorevive.tick(cfg, world, now=1.0, load=lambda: 0.1)
    world.tmux.up = False
    autorevive.tick(cfg, world, now=2.0, load=lambda: 0.1)
    assert master not in revived  # still hosted: settle waits
    orphans.add(master)  # its holder noticed the lost server and kept the engine
    autorevive.tick(cfg, world, now=33.0, load=lambda: 0.1)
    assert master in revived and "its holder is down now" in _log(cfg)


def test_ar_61_a_holder_that_survives_is_left_alone_after_the_settle_window(
    iso, fleet, monkeypatch
):
    _maps, revived, _alerts, live = fleet
    cfg = _cfg(iso, CCT_AUTOREVIVE_BATCH=10, CCT_AUTOREVIVE_SETTLE=60)
    world = _World(cfg, live)
    _holders(monkeypatch, {iso.name("a")})
    autorevive.tick(cfg, world, now=1.0, load=lambda: 0.1)
    world.tmux.up = False
    autorevive.tick(cfg, world, now=2.0, load=lambda: 0.1)
    autorevive.tick(cfg, world, now=30.0, load=lambda: 0.1)
    assert iso.name("a") not in revived and "settle" in autorevive.read_json(
        autorevive._state_path(cfg), {}
    )
    autorevive.tick(cfg, world, now=100.0, load=lambda: 0.1)
    assert iso.name("a") not in revived and "still hosted" in _log(cfg)
    assert not autorevive.read_json(autorevive._state_path(cfg), {})["settle"]


def test_ar_62_a_slept_dev_and_a_gone_master_stay_stopped_while_a_held_one_waits(
    iso, fleet, monkeypatch
):
    _maps, revived, _alerts, live = fleet
    cfg = _cfg(iso, CCT_AUTOREVIVE_BATCH=10)
    world = _World(cfg, live)
    up = {iso.name("a"), iso.name("b")}
    _holders(monkeypatch, up)
    autorevive.tick(cfg, world, now=1.0, load=lambda: 0.1)
    panegone.expect(cfg, iso.name("b"))  # `cct kill b`: slept, its holder just not gone yet
    world.tmux.up = False
    autorevive.tick(cfg, world, now=2.0, load=lambda: 0.1)
    up.clear()
    autorevive.tick(cfg, world, now=33.0, load=lambda: 0.1)
    assert sorted(revived) == sorted(iso.name(n) for n in "acd")


def test_ar_63_mixed_30_panes_exactly_the_alive_ones(iso, monkeypatch):
    n = 30
    names = [iso.name(f"p{i}") for i in range(n)]
    maps = {nm: {"uuid": f"u{i}", "cwd": "/w"} for i, nm in enumerate(names)}
    recs = {f"u{i}": {"state": "working", "updated_at": _stamp(60)} for i in range(n)}
    monkeypatch.setattr(recover.fleet, "scan_mappings", lambda cfg: maps)
    monkeypatch.setattr(recover.status, "record", lambda c, nm, uuid="": recs.get(uuid or nm, {}))
    revived: list[str] = []
    monkeypatch.setattr(recover, "_revive", lambda c, w, nm, out: revived.append(nm) or True)
    monkeypatch.setattr(autorevive.items, "post", lambda *a, **k: None)
    cfg = _cfg(iso, CCT_AUTOREVIVE_BATCH=100)
    live = names[:25]  # 25 panes alive at the last sighting; 5 slept devs were never in tmux
    world = _World(cfg, live)
    up = set(names[:18])  # 18 of them (the masters) still have a holder at the death
    _holders(monkeypatch, up)
    autorevive.tick(cfg, world, now=1.0, load=lambda: 0.1)
    panegone.expect(cfg, names[24])  # one was `cct kill`ed seconds before the crash
    world.tmux.up = False
    autorevive.tick(cfg, world, now=2.0, load=lambda: 0.1)
    up.clear()
    autorevive.tick(cfg, world, now=33.0, load=lambda: 0.1)
    assert sorted(revived) == sorted(names[:24])


def test_ar_64_a_settled_holders_debris_is_cleared_before_the_revive(iso, fleet, monkeypatch):
    _maps, revived, _alerts, live = fleet
    cfg = _cfg(iso, CCT_AUTOREVIVE_BATCH=10)
    world = _World(cfg, live)
    up = {iso.name("a")}
    _holders(monkeypatch, up)
    autorevive.tick(cfg, world, now=1.0, load=lambda: 0.1)
    world.tmux.up = False
    autorevive.tick(cfg, world, now=2.0, load=lambda: 0.1)
    junk = os.path.join(cfg.cct_dir, "dead-holder.sock")
    open(junk, "w").close()
    real = recover.plan
    monkeypatch.setattr(
        recover, "plan", lambda c, w, **k: {**real(c, w, **k), "debris": [junk, "/no/such/file"]}
    )
    up.clear()
    autorevive.tick(cfg, world, now=33.0, load=lambda: 0.1)
    assert not os.path.exists(junk) and iso.name("a") in revived


def test_ar_attach_once_carries_the_nnp_prefix(iso, monkeypatch):
    """#1354 r1: `tmux attach` auto-starts a server on a dead socket, so with the key on
    the interactive attach runs under the same setpriv --no-new-privs prefix as a spawn —
    a stray attach must not strand a non-NNP server that later spawns reuse."""
    from cct import tmuxctl, tmuxscope
    from cct.config import Config

    seen = []
    monkeypatch.setattr(reattach.subprocess, "call", lambda argv: seen.append(argv) or 0)
    sp = "/usr/bin/setpriv"
    monkeypatch.setattr(tmuxscope.shutil, "which", lambda name, path=None: sp)
    reattach._attach_once(tmuxctl.Tmux(iso.cfg), "me")  # base_env opts the suite in (P1)
    assert seen[0] == [
        sp,
        "--no-new-privs",
        "tmux",
        "-L",
        iso.env["CCT_TMUX_SOCKET"],
        "attach",
        "-t",
        "=me",
    ]
    off = tmuxctl.Tmux(Config.from_env({**iso.env, "CCT_TMUX_NO_NEW_PRIVS": "0"}))
    reattach._attach_once(off, "me")
    assert seen[1] == ["tmux", "-L", iso.env["CCT_TMUX_SOCKET"], "attach", "-t", "=me"]


# -- the daemon sweep (2026-12-24): killed-then-woken, a second death, one failed answer --------


# ── the ptyholder sweep (2026-12-24) ─────────────────────────────────────────
def test_ar_80_the_monitor_seeing_the_dead_server_first_does_not_cancel_the_revive(iso, fleet):
    _maps, revived, _alerts, live = fleet
    cfg = _cfg(iso, CCT_AUTOREVIVE_BATCH=10)
    world = _World(cfg, live)
    world.tmux.capture_pane = lambda name: ""
    panegone.sweep(cfg, world, live)
    autorevive.tick(cfg, world, load=lambda: 0.1)
    world.tmux.up = False
    assert len(panegone.sweep(cfg, world, [])) == len(live)  # the monitor's loop came first
    autorevive.tick(cfg, world, load=lambda: 0.1)
    assert revived == [iso.name(n) for n in "abcd"]


@pytest.mark.parametrize("sweep_first", [False, True])
@pytest.mark.parametrize("held", [False, True])
def test_ar_95_the_last_agent_whose_engine_crashed_by_itself_stays_a_reported_crash(
    iso, fleet, monkeypatch, sweep_first, held
):
    """Its pane was the last session, so tmux ended too: that is no server crash."""
    maps, revived, alerts, _live = fleet
    name = iso.name("a")
    cfg = _cfg(iso)
    world = _World(cfg, [name])
    world.tmux.capture_pane = lambda name: ""
    if held:  # the holder is still on its way out when the watcher looks
        found = {"was_live": [], "held": [name], "debris": []}
        monkeypatch.setattr(recover, "plan", lambda cfg, world: found)
    panegone.sweep(cfg, world, [name])
    autorevive.tick(cfg, world, load=lambda: 0.1)
    panegone.record_exit(cfg, name, tail=[], exit_code=1, source="holder")
    world.tmux.up = False
    if sweep_first:
        assert panegone.sweep(cfg, world, []) == []  # one row per death
    for _ in range(3):
        autorevive.tick(cfg, world, load=lambda: 0.1)
    assert revived == [] and alerts == [] and maps
    assert "no live agent to revive" in _log(cfg)


def test_ar_81_kept_engines_do_not_wait_for_the_load(iso, fleet, monkeypatch):
    _maps, revived, _alerts, live = fleet
    cfg = _cfg(iso, CCT_AUTOREVIVE_MAX_LOAD=4)
    world = _World(cfg, live)
    kept = {iso.name("c"), iso.name("d")}
    monkeypatch.setattr(recover, "_orphaned", lambda cfg, m, name: name in kept - set(revived))
    autorevive.tick(cfg, world, now=1.0, load=lambda: 9.0)
    world.tmux.up = False
    autorevive.tick(cfg, world, now=2.0, load=lambda: 9.0)
    assert revived == [iso.name("c"), iso.name("d")]  # a pane each, no engine started
    autorevive.tick(cfg, world, now=40.0, load=lambda: 9.0)
    assert len(revived) == 2  # the others would start one: they wait
    autorevive.tick(cfg, world, now=41.0, load=lambda: 1.0)
    assert revived[2:] == [iso.name("a"), iso.name("b")]


def test_ar_82_the_wait_for_the_load_ends_with_a_second_alert(iso, fleet, monkeypatch):
    _maps, revived, alerts, live = fleet
    cfg = _cfg(iso, CCT_AUTOREVIVE_MAX_LOAD=4, CCT_AUTOREVIVE_MAX_WAIT=100)
    world = _World(cfg, live)
    autorevive.tick(cfg, world, now=1.0, load=lambda: 9.0)
    world.tmux.up = False
    autorevive.tick(cfg, world, now=2.0, load=lambda: 9.0)
    autorevive.tick(cfg, world, now=90.0, load=lambda: 9.0)
    assert revived == [] and len(alerts) == 1
    autorevive.tick(cfg, world, now=103.0, load=lambda: 9.0)
    assert revived == [iso.name("a")]  # one at a time, not a batch of 3
    assert len(alerts) == 2 and "one at a time" in alerts[1][1] and alerts[1][2]["high"]
    for t in (140.0, 180.0, 220.0):
        autorevive.tick(cfg, world, now=t, load=lambda: 9.0)
    assert revived == [iso.name(n) for n in "abcd"] and len(alerts) == 2  # said once
    autorevive.tick(cfg, world, now=260.0, load=lambda: 9.0)
    assert not autorevive.read_json(autorevive._state_path(cfg), {})["waiting"]  # a new count


def test_ar_83_the_default_load_limit_follows_the_cpu_count(iso, monkeypatch):
    monkeypatch.setattr(recover, "waiting_for_pane", lambda cfg, names: [])
    for cpus, load1, room in ((32, 30.0, 1), (32, 33.0, 0), (2, 7.9, 1), (None, 8.1, 0)):
        monkeypatch.setattr(autorevive.os, "cpu_count", lambda n=cpus: n)
        assert autorevive._load_gate(iso.cfg, None, {}, ["a"], 5.0, load1) == (["a"], room)


def test_ar_84_a_tmux_client_of_another_version_is_not_a_dead_server(iso, monkeypatch):
    world = _World(iso.cfg)
    err = "protocol version mismatch (client 8, server 7)"
    monkeypatch.setattr(
        world.tmux, "run", lambda *a: subprocess.CompletedProcess(a, 1, "", err), raising=False
    )
    assert autorevive._sessions(world) is None


def test_ar_70_an_agent_killed_then_woken_again_is_revived_after_a_crash(iso, fleet):
    _maps, revived, _alerts, live = fleet
    cfg = _cfg(iso, CCT_AUTOREVIVE_BATCH=10)
    world = _World(cfg, live)
    panegone.expect(cfg, iso.name("a"))  # `cct kill a`; no monitor sweep before the crash
    panegone.started(cfg, iso.name("a"), time.time() + 1)  # what the launch of its wake does
    _die(world, cfg, 1.0)
    assert revived == [iso.name(n) for n in "abcd"]


def test_ar_71_a_second_death_keeps_the_agents_still_queued(iso, fleet):
    _maps, revived, _alerts, live = fleet
    cfg = _cfg(iso, CCT_AUTOREVIVE_BATCH=2, CCT_AUTOREVIVE_GAP=30)
    world = _World(cfg, live)
    t = 1000.0
    _die(world, cfg, t)
    a, b, c, d = (iso.name(n) for n in "abcd")
    assert revived == [a, b]
    # the monitor recorded the crash meanwhile, which leaves the same marker a kill leaves
    panegone.expect(cfg, c)
    world.tmux.up, world.tmux.ident, world.tmux.names = True, "200:2000", [a, b]
    autorevive.tick(cfg, world, now=t + 6, load=lambda: 0.1)
    world.tmux.up = False  # the new server dies inside the gap
    autorevive.tick(cfg, world, now=t + 11, load=lambda: 0.1)
    assert revived == [a, b]  # still paced
    for i in range(1, 5):
        autorevive.tick(cfg, world, now=t + 11 + 40 * i, load=lambda: 0.1)
    assert revived == [a, b, c, d, a, b]  # the ones never revived go first, nobody is dropped
    assert "done: 6 revived, 0 refused" in _log(cfg)


def test_ar_72_a_second_death_keeps_the_agents_still_settling(iso, fleet, monkeypatch):
    _maps, revived, _alerts, live = fleet
    cfg = _cfg(iso, CCT_AUTOREVIVE_BATCH=10)
    world = _World(cfg, live)
    a, b = iso.name("a"), iso.name("b")
    up = {a}
    _holders(monkeypatch, up)
    _die(world, cfg, 1.0)
    assert a not in revived  # its holder still runs
    world.tmux.up, world.tmux.ident, world.tmux.names = True, "200:2000", [b]
    autorevive.tick(cfg, world, now=5.0, load=lambda: 0.1)
    world.tmux.up = False
    autorevive.tick(cfg, world, now=6.0, load=lambda: 0.1)
    up.clear()
    for t in (7.0, 50.0):
        autorevive.tick(cfg, world, now=t, load=lambda: 0.1)
    assert revived.count(a) == 1 and revived.count(b) == 2


@pytest.mark.parametrize("second", ["up", "wedged"])
def test_ar_73_one_failed_answer_does_not_spend_the_death(iso, fleet, monkeypatch, second):
    _maps, revived, _alerts, live = fleet
    cfg = _cfg(iso, CCT_AUTOREVIVE_BATCH=10)
    world = _World(cfg, live)
    autorevive.tick(cfg, world, now=1.0, load=lambda: 0.1)
    real = autorevive._sessions
    answers = [("", []), None if second == "wedged" else real(world)]
    monkeypatch.setattr(autorevive, "_sessions", lambda w: answers.pop(0))
    autorevive.tick(cfg, world, now=2.0, load=lambda: 0.1)
    assert answers == [] and revived == []
    monkeypatch.setattr(autorevive, "_sessions", real)
    world.tmux.up = False  # the real crash of that same server
    autorevive.tick(cfg, world, now=3.0, load=lambda: 0.1)
    assert revived == [iso.name(n) for n in "abcd"]


@pytest.mark.parametrize("deaths", [1, 2])
def test_ar_74_a_queued_agent_the_human_stopped_stays_stopped(iso, fleet, monkeypatch, deaths):
    maps, revived, _alerts, live = fleet
    cfg = _cfg(iso, CCT_AUTOREVIVE_BATCH=2, CCT_AUTOREVIVE_GAP=30)
    world = _World(cfg, live)
    a, b, c, d = (iso.name(n) for n in "abcd")
    _die(world, cfg, 1000.0)
    assert revived == [a, b]
    # the human opens c, then `cct kill c`: marker written, status record dropped
    panegone.expect(cfg, c)
    real = recover.status.record
    monkeypatch.setattr(
        recover.status,
        "record",
        lambda cfg, name, uuid="": {} if name == c else real(cfg, name, uuid),
    )
    if deaths == 2:
        world.tmux.up, world.tmux.ident, world.tmux.names = True, "200:2000", [a, b]
        autorevive.tick(cfg, world, now=1006.0, load=lambda: 0.1)
        world.tmux.up = False
    for t in (1011.0, 1051.0, 1091.0):
        autorevive.tick(cfg, world, now=t, load=lambda: 0.1)
    assert revived == ([a, b, d] if deaths == 1 else [a, b, d, a, b])
    assert f"{c}: stopped since the crash; left alone" in _log(cfg)
    assert "0 refused" in _log(cfg)


def test_ar_75_the_gap_holds_when_holders_go_down_after_a_second_death(iso, fleet, monkeypatch):
    _maps, revived, _alerts, live = fleet
    cfg = _cfg(iso, CCT_AUTOREVIVE_BATCH=1, CCT_AUTOREVIVE_GAP=30)
    world = _World(cfg, live)
    a, b, c, d = (iso.name(n) for n in "abcd")
    up = {c, d}
    _holders(monkeypatch, up)
    at = []
    monkeypatch.setattr(recover, "_revive", lambda cfg, w, n, out: at.append((clock, n)) or True)
    clock = 0
    autorevive.tick(cfg, world, now=0, load=lambda: 0.1)
    world.tmux.up = False
    for clock in range(1, 300, 5):
        if clock == 36:  # the revived server answers one tick, then dies with a and b
            world.tmux.up, world.tmux.ident, world.tmux.names = True, "200:2000", [a, b]
        if clock == 41:
            world.tmux.up = False
            up.add(a)
        if clock == 46:
            up.discard(c)
        if clock == 51:
            up.clear()
        autorevive.tick(cfg, world, now=clock, load=lambda: 0.1)
    assert [n for _, n in at] == [a, b, b, c, a, d]
    gaps = [y[0] - x[0] for x, y in zip(at, at[1:])]
    assert min(gaps) >= 30, at


def test_ar_76_a_queued_agent_whose_holder_runs_again_is_waited_for(iso, fleet, monkeypatch):
    _maps, revived, _alerts, live = fleet
    cfg = _cfg(iso, CCT_AUTOREVIVE_BATCH=3, CCT_AUTOREVIVE_GAP=30)
    world = _World(cfg, live)
    d = iso.name("d")
    up = set()
    _holders(monkeypatch, up)
    _die(world, cfg, 0.0)
    up.add(d)  # opened by hand, its pane is gone again, its holder not yet
    autorevive.tick(cfg, world, now=40.0, load=lambda: 0.1)
    assert d not in revived and "its holder runs again" in _log(cfg)
    up.clear()
    for t in (45.0, 75.0):
        autorevive.tick(cfg, world, now=t, load=lambda: 0.1)
    assert revived.count(d) == 1


# -- the crash AND the new server both fall between two ticks: the identity tells ----------------


def _swap(world, names=()):
    """The server dies and something starts another one before the watcher looks again."""
    world.tmux.ident, world.tmux.names = "200:2000", list(names)


@pytest.fixture
def comms(monkeypatch):
    """pid -> process name, as the kernel would give it: no real process is looked at."""
    procs = {}
    monkeypatch.setattr(autorevive.lifecycle, "_proc_comm", lambda pid: procs.get(pid, ""))
    return procs


def test_ar_80_a_new_server_between_two_ticks_still_revives_paced(iso, fleet, comms):
    _maps, revived, alerts, live = fleet
    cfg = _cfg(iso, CCT_AUTOREVIVE_BATCH=2, CCT_AUTOREVIVE_GAP=30)
    world = _World(cfg, live)
    a, b, c, d = (iso.name(n) for n in "abcd")
    autorevive.tick(cfg, world, now=1000.0, load=lambda: 0.1)
    _swap(world, [b, "new"])  # a human already brought b back
    autorevive.tick(cfg, world, now=1005.0, load=lambda: 0.1)
    assert revived == [a, c]  # b is live in the new server and is left alone
    autorevive.tick(cfg, world, now=1010.0, load=lambda: 0.1)
    assert revived == [a, c]  # inside the gap
    for t in (1036.0, 1070.0):
        autorevive.tick(cfg, world, now=t, load=lambda: 0.1)
    assert revived == [a, c, d] and len(alerts) == 1  # one death, handled once
    log = _log(cfg)
    assert log.count("100:1000 was replaced by 200:2000") == 1 and "done: 3 revived" in log
    assert "tmux server seen: 200:2000  sessions: 2" in _status_text(cfg, world)
    world.tmux.up = False  # the new server is watched like any other
    autorevive.tick(cfg, world, now=1075.0, load=lambda: 0.1)
    assert revived == [a, c, d, b] and len(alerts) == 1  # a second death raises no second item


def test_ar_81_a_crash_with_no_new_server_is_handled_once_when_one_comes_later(iso, fleet, comms):
    _maps, revived, alerts, live = fleet
    cfg = _cfg(iso, CCT_AUTOREVIVE_BATCH=10)
    world = _World(cfg, live)
    _die(world, cfg, 1000.0)
    assert revived == [iso.name(n) for n in "abcd"]
    world.tmux.up = True
    _swap(world, ["new"])
    autorevive.tick(cfg, world, now=1006.0, load=lambda: 0.1)
    assert len(revived) == 4 and len(alerts) == 1 and "replaced" not in _log(cfg)


def test_ar_82_no_crash_revives_nothing(iso, fleet, comms):
    _maps, revived, alerts, live = fleet
    world = _World(iso.cfg, live)
    for t in (1000.0, 1005.0, 1010.0):
        autorevive.tick(iso.cfg, world, now=t, load=lambda: 0.1)
        world.tmux.names = world.tmux.names[1:]  # sessions come and go on the same server
    assert revived == [] and alerts == []
    assert not os.path.exists(os.path.join(iso.cfg.cct_dir, "autorevive.log"))


def test_ar_83_agents_stopped_before_the_crash_stay_stopped(iso, fleet, comms):
    _maps, revived, _alerts, live = fleet
    cfg = _cfg(iso, CCT_AUTOREVIVE_BATCH=10)
    world = _World(cfg, live)
    autorevive.tick(cfg, world, now=1000.0, load=lambda: 0.1)
    world.tmux.names.remove(iso.name("a"))  # stopped, and a tick saw it gone
    autorevive.tick(cfg, world, now=1005.0, load=lambda: 0.1)
    panegone.expect(cfg, iso.name("b"))  # stopped after the last tick before the crash
    _swap(world, ["new"])
    autorevive.tick(cfg, world, now=1010.0, load=lambda: 0.1)
    assert revived == [iso.name("c"), iso.name("d")]


def test_ar_84_a_held_restart_between_two_ticks_is_deliberate(iso, fleet, comms):
    _maps, revived, alerts, live = fleet
    world = _World(iso.cfg, live)
    t = time.time()
    autorevive.tick(iso.cfg, world, now=t, load=lambda: 0.1)
    autorevive.hold(iso.cfg)
    _swap(world, ["new"])
    autorevive.tick(iso.cfg, world, now=t + 5, load=lambda: 0.1)
    assert revived == [] and alerts == []
    assert not os.path.exists(autorevive._hold_path(iso.cfg))  # spent on this death, not the next
    assert panegone.deliberate_death(iso.cfg, "100:1000", t + 5)


def test_ar_85_an_old_server_that_still_runs_is_waited_for(iso, fleet, comms):
    _maps, revived, _alerts, live = fleet
    cfg = _cfg(iso, CCT_AUTOREVIVE_BATCH=10)
    world = _World(cfg, live)
    autorevive.tick(cfg, world, now=1000.0, load=lambda: 0.1)
    comms[100] = "tmux: server"  # dumping core, or alive on another socket
    _swap(world, ["new"])
    for t in (1005.0, 1010.0):
        autorevive.tick(cfg, world, now=t, load=lambda: 0.1)
    assert revived == [] and _log(cfg).count("100:1000 still runs") == 1
    assert "seen: 100:1000" in _status_text(cfg, world)  # its snapshot is kept
    comms.clear()
    autorevive.tick(cfg, world, now=1015.0, load=lambda: 0.1)
    assert revived == [iso.name(n) for n in "abcd"]


def test_ar_86_an_old_server_that_never_ends_is_given_up_after_the_age_limit(iso, fleet, comms):
    _maps, revived, _alerts, live = fleet
    cfg = _cfg(iso, CCT_AUTOREVIVE_MAX_AGE=60)
    world = _World(cfg, live)
    comms[100] = "tmux: server"
    autorevive.tick(cfg, world, now=1000.0, load=lambda: 0.1)
    _swap(world, ["new"])
    autorevive.tick(cfg, world, now=1100.0, load=lambda: 0.1)
    assert revived == [] and "last sighting is 100s old" in _log(cfg)
    assert "seen: 200:2000" in _status_text(cfg, world)


def test_ar_87_who_still_runs(comms):
    comms[100] = "tmux: server"
    assert autorevive._still_runs("100:1000", "200:2000")
    assert not autorevive._still_runs("100:1000", "100:2000")  # the new server got the same pid
    assert not autorevive._still_runs("junk", "200:2000")
    comms[100] = "bash"  # the pid went to something else
    assert not autorevive._still_runs("100:1000", "200:2000")


# -- a kept engine (CCT_PTY_ORPHAN_TTL) gets a pane back, never a second engine beside it --------


@pytest.fixture
def panes(iso, fleet, monkeypatch):
    """Every revive goes through the real pane launch into a fake tmux: name -> pane command."""
    maps, _revived, _alerts, _live = fleet
    for m in maps.values():
        m["pty"] = True
    cmds = {}

    class Launch(_Tmux):
        def new_session_detached(self, name, cwd, cmd, env_pass=None):
            cmds.setdefault(name, []).append(cmd)

        def set_options(self, name, opts):
            pass

    def revive(cfg, world, name, out):
        argv = ["claude", "--resume", maps[name]["uuid"]]
        eng = ENGINES["claude"]
        world.tmux.__class__ = Launch
        lifecycle._launch_pane(
            cfg, world, name, cfg.cct_dir, argv, eng, {}, {}, "", "", maps[name]["uuid"]
        )
        return True

    monkeypatch.setattr(recover, "_revive", revive)
    ptyholder.ensure_dir(iso.cfg)
    return cmds


def _record(cfg, ident, state):
    """The record a holder writes; this test process stands in for the holder and its engine."""
    me, start = os.getpid(), ptyholder._proc_start(os.getpid())
    rec = {"state": state, "launch": "tok-1", "holder_pid": me, "holder_start": start}
    with open(ptyholder.record_path(cfg, ident), "w", encoding="utf-8") as fh:
        json.dump({**rec, "engine_pid": me, "engine_start": start}, fh)
    open(ptyholder.holder_path(cfg, ident), "w").close()


def test_ar_90_a_quick_restart_reattaches_a_kept_engine_and_resumes_a_dead_one(
    iso, fleet, panes, comms
):
    live = fleet[3]
    cfg = _cfg(iso, CCT_AUTOREVIVE_BATCH=10, CCT_AUTOREVIVE_SETTLE=60)
    world = _World(cfg, live)
    a, b, c = (iso.name(n) for n in "abc")
    _record(cfg, "u-a", "orphaned")  # TTL 3600: its holder kept the engine and says so
    _record(cfg, "u-b", "attached")  # TTL 3600: its holder has not noticed the crash yet
    # c, d: TTL 0, the holder shut the engine down and is gone
    autorevive.tick(cfg, world, now=1000.0, load=lambda: 0.1)
    _swap(world, ["new"])
    autorevive.tick(cfg, world, now=1005.0, load=lambda: 0.1)
    assert b not in panes  # a live holder that waits for no pane is not touched
    assert "--reattach" in panes[a][0] and "tok-1" in panes[a][0]
    assert "--resume" not in panes[a][0]
    assert "--resume u-c" in panes[c][0] and "--reattach" not in panes[c][0]
    _record(cfg, "u-b", "orphaned")
    autorevive.tick(cfg, world, now=1010.0, load=lambda: 0.1)
    assert b not in panes  # queued, but the gap between batches holds
    autorevive.tick(cfg, world, now=1036.0, load=lambda: 0.1)
    assert "--reattach" in panes[b][0] and "--resume" not in panes[b][0]
    assert all(len(cmds) == 1 for cmds in panes.values())


def test_ar_91_a_queued_agent_that_came_back_is_not_launched_beside_its_holder(
    iso, fleet, panes, comms
):
    live = fleet[3]
    cfg = _cfg(iso, CCT_AUTOREVIVE_BATCH=3, CCT_AUTOREVIVE_GAP=5)
    world = _World(cfg, live)
    d = iso.name("d")
    autorevive.tick(cfg, world, now=1000.0, load=lambda: 0.1)
    _swap(world, ["new"])
    autorevive.tick(cfg, world, now=1005.0, load=lambda: 0.1)
    assert d not in panes  # still queued; a human brings it back, then tmux dies a second time
    _record(cfg, "u-d", "attached")
    world.tmux.ident = "300:3000"
    autorevive.tick(cfg, world, now=1011.0, load=lambda: 0.1)
    assert d not in panes  # its holder runs: waited for, not launched beside
    _record(cfg, "u-d", "orphaned")
    autorevive.tick(cfg, world, now=1017.0, load=lambda: 0.1)
    assert len(panes[d]) == 1 and "--reattach" in panes[d][0]


@pytest.mark.parametrize("ends", [True, False])
def test_ar_92_the_queue_waits_while_the_old_server_still_runs(iso, fleet, comms, ends):
    """c, queued by a first crash, is opened by hand in server B; C answers while B still runs."""
    _maps, revived, _alerts, live = fleet
    cfg = _cfg(iso, CCT_AUTOREVIVE_BATCH=2, CCT_AUTOREVIVE_GAP=30, CCT_AUTOREVIVE_MAX_AGE=120)
    world = _World(cfg, live)
    a, b, c, d = (iso.name(n) for n in "abcd")
    _die(world, cfg, 1000.0)
    assert revived == [a, b]
    world.tmux.up = True
    _swap(world, [a, b, c])  # no pty holder: only its own server knows that c is up
    autorevive.tick(cfg, world, now=1006.0, load=lambda: 0.1)
    comms[200] = "tmux: server"
    world.tmux.ident, world.tmux.names = "300:3000", ["new"]
    for t in (1011.0, 1041.0, 1071.0):  # well past the gap
        autorevive.tick(cfg, world, now=t, load=lambda: 0.1)
    assert revived == [a, b] and "200:2000 still runs" in _log(cfg)
    if ends:  # B is gone, and c with it: everybody comes back, c and d once
        comms.clear()
    for t in (1101.0, 1131.0, 1161.0, 1191.0):
        autorevive.tick(cfg, world, now=t, load=lambda: 0.1)
    # B never ends: past the age limit the queue goes on, without c, which is up in B
    assert revived == ([a, b, c, d, a, b] if ends else [a, b, d])
    assert (f"still up in tmux server 200:2000: {c}" in _log(cfg)) is not ends


@pytest.mark.parametrize("answered", [True, False])
def test_ar_93_no_answer_revives_nobody_while_the_old_server_still_runs(
    iso, fleet, comms, answered
):
    """The old server lost its socket; the one that answered instead exits (or there was none)."""
    _maps, revived, alerts, live = fleet
    cfg = _cfg(iso, CCT_AUTOREVIVE_BATCH=10)
    world = _World(cfg, live)
    comms[100] = "tmux: server"
    autorevive.tick(cfg, world, now=1000.0, load=lambda: 0.1)
    if answered:
        _swap(world, ["new"])
        for t in (1005.0, 1010.0):
            autorevive.tick(cfg, world, now=t, load=lambda: 0.1)
    world.tmux.up = False
    for t in (1015.0, 1020.0, 1060.0):
        autorevive.tick(cfg, world, now=t, load=lambda: 0.1)
    assert revived == [] and alerts == []
    assert _log(cfg).count("(none) answers but 100:1000 still runs") == 1
    comms.clear()  # now it is really dead
    autorevive.tick(cfg, world, now=1065.0, load=lambda: 0.1)
    assert revived == [iso.name(n) for n in "abcd"] and len(alerts) == 1


# -- the recovery sweep (2026-12-26): the queue survives a failed tick, and revival has a bound ----


def _state(cfg):
    return autorevive.read_json(autorevive._state_path(cfg), {})


def test_ar_80_one_failed_launch_does_not_lose_the_queue(iso, fleet, monkeypatch):
    """B1: an OSError out of one launch ended the tick before its only write: 1 of 8 came back."""
    _maps, revived, alerts, live = fleet
    cfg = iso.cfg
    world = _World(cfg, live)
    a, b, c, d = (iso.name(n) for n in "abcd")

    def launch(cfg, w, n, out):
        if n == b and "full" not in seen:
            seen.append("full")
            raise OSError(28, "No space left on device")
        w.tmux.up, w.tmux.ident = True, "200:2000"
        w.tmux.names = [*revived, n]
        revived.append(n)
        return True

    seen = []
    monkeypatch.setattr(recover, "_revive", launch)
    autorevive.tick(cfg, world, now=1000.0, load=lambda: 0.1)
    world.tmux.up, world.tmux.names = False, []
    autorevive.tick(cfg, world, now=1005.0, load=lambda: 0.1)
    assert revived == [a, c] and _state(cfg)["pending"] == [d, b]
    assert f"{b}: revive failed (OSError(28, 'No space left on device')); queued again" in _log(cfg)
    autorevive.tick(cfg, world, now=1040.0, load=lambda: 0.1)
    assert revived == [a, c, d, b] and _state(cfg)["pending"] == []
    assert "done: 4 revived, 0 refused" in _log(cfg) and len(alerts) == 1


def test_ar_81_a_tick_killed_in_its_first_batch_is_continued(iso, fleet, monkeypatch):
    """B1: a deploy stops the daemon's control group, and the tick child with it."""
    _maps, revived, _alerts, live = fleet
    cfg = iso.cfg
    world = _World(cfg, live)
    a, b, c, d = (iso.name(n) for n in "abcd")
    on_disk = []

    def launch(cfg, w, n, out):
        on_disk.append(_state(cfg)["pending"])
        w.tmux.up, w.tmux.ident = True, "200:2000"
        w.tmux.names = [*revived, n]
        revived.append(n)
        if n == b:
            raise SystemExit(143)  # what no `except Exception` sees, like the real TERM
        return True

    monkeypatch.setattr(autorevive.panegone, "bury", lambda c, w, n: None)
    monkeypatch.setattr(recover, "_revive", launch)
    autorevive.tick(cfg, world, now=1000.0, load=lambda: 0.1)
    world.tmux.up, world.tmux.names = False, []
    with pytest.raises(SystemExit):
        autorevive.tick(cfg, world, now=1005.0, load=lambda: 0.1)
    assert on_disk == [[a, b, c, d], [b, c, d]]  # before the first launch, and after each
    autorevive.tick(cfg, world, now=1010.0, load=lambda: 0.1)
    assert revived == [a, b, c, d] and _state(cfg)["pending"] == [b]  # b waits out its back-off
    autorevive.tick(cfg, world, now=1045.0, load=lambda: 0.1)
    assert revived == [a, b, c, d]  # b had come up: seen, not started twice
    assert "done: 4 revived, 0 refused" in _log(cfg)


def test_ar_82_a_death_that_cannot_be_saved_is_seen_again_with_its_hold(iso, fleet, monkeypatch):
    _maps, revived, _alerts, live = fleet
    cfg = iso.cfg
    world = _World(cfg, live)
    now = time.time()
    autorevive.tick(cfg, world, now=now, load=lambda: 0.1)
    world.tmux.up = False
    autorevive.hold(cfg)

    def full(path, obj):
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as patch:
        patch.setattr(autorevive, "write_json_atomic", full)
        for i in (1, 2):
            with pytest.raises(OSError, match="No space"):
                autorevive.tick(cfg, world, now=now + i, load=lambda: 0.1)
            assert _log(cfg).count("deliberate (hold marker)") == i
    assert "tick failed: OSError(28" in _log(cfg)
    autorevive.tick(cfg, world, now=now + 3, load=lambda: 0.1)
    assert revived == []  # still read as the deliberate end it was
    assert not os.path.exists(autorevive._hold_path(cfg))


def test_ar_83_the_same_failure_every_tick_is_one_log_line(iso, monkeypatch):
    cfg = iso.cfg

    def broken(cfg, world, *a):
        raise ValueError("bad")

    monkeypatch.setattr(autorevive, "_pass", broken)
    for t in (1.0, 6.0, 11.0):
        with pytest.raises(ValueError, match="bad"):
            autorevive.tick(cfg, _World(cfg), now=t)
    assert _log(cfg).count("tick failed: ValueError('bad')") == 1


def _loop(iso, cfg, live, monkeypatch, rounds, step=5):
    """Every revive starts a server that dies a minute later. Returns [(time, name)] revived."""
    world = _World(cfg, live)
    at, clock, dies = [], [0], [0]

    def launch(cfg, w, n, out):
        if not w.tmux.up:
            w.tmux.up, w.tmux.ident, w.tmux.names = True, f"{clock[0]}:1", []
            dies[0] = clock[0] + 60
        w.tmux.names.append(n)
        at.append((clock[0], n))
        return True

    monkeypatch.setattr(recover, "_revive", launch)
    autorevive.tick(cfg, world, now=0, load=lambda: 0.1)
    for clock[0] in range(step, rounds, step):
        if clock[0] >= dies[0]:
            world.tmux.up, world.tmux.names = False, []
        autorevive.tick(cfg, world, now=clock[0], load=lambda: 0.1)
    return at


def test_ar_84_a_pane_that_kills_tmux_again_is_left_down_with_one_item(iso, fleet, monkeypatch):
    """B2: 120 revives and 120 high inbox items in two hours."""
    _maps, _revived, alerts, live = fleet
    cfg = iso.cfg
    a = iso.name("a")
    at = _loop(iso, cfg, live, monkeypatch, 7200)
    mine = [t for t, n in at if n == a]
    assert len(mine) == 3
    assert mine[2] - mine[1] >= 120  # it backs off
    assert {n: sum(1 for _, m in at if m == n) for _, n in at} == {iso.name(n): 3 for n in "abcd"}
    assert len(alerts) == 2  # the death, once, and that it stopped, once
    assert "died unexpectedly" in alerts[0][1] and "STOPPED" in alerts[1][1]
    assert a in alerts[1][1] and alerts[1][2]["high"] is True
    assert f"{a}: revived 3 times in a row; left down (bound)" in _log(cfg)
    assert f"left down (bound): {a}" in _status_text(cfg, _World(cfg))


def test_ar_85_the_bound_is_a_setting_and_a_steady_hour_starts_it_again(iso, fleet, monkeypatch):
    _maps, revived, _alerts, live = fleet
    cfg = _cfg(iso, CCT_AUTOREVIVE_MAX_TRIES=1, CCT_AUTOREVIVE_BATCH="inf")
    world = _World(cfg, live)
    a, b, c, d = (iso.name(n) for n in "abcd")
    _die(world, cfg, 0.0)
    assert revived == [a, b, c]  # no whole number: the default batch, not a dead watcher
    autorevive.tick(cfg, world, now=40.0, load=lambda: 0.1)
    world.tmux.up, world.tmux.ident, world.tmux.names = True, "2:2", [a, b, c, d]
    for t in (*range(500, 3600, 500), 3610):
        autorevive.tick(cfg, world, now=float(t), load=lambda: 0.1)
    world.tmux.up = False
    autorevive.tick(cfg, world, now=3620.0, load=lambda: 0.1)
    assert revived == [a, b, c, d, a, b, c]  # an hour on: a new incident for a, b and c
    assert _state(cfg)["stopped"].keys() == {d}  # its last attempt was 3580 s ago
    assert autorevive._num(_cfg(iso, X="nan"), "X", 8.0) == 8.0


def test_ar_86_an_agent_that_never_starts_is_given_up_and_the_rest_is_not_held_up(
    iso, fleet, monkeypatch
):
    _maps, revived, alerts, live = fleet
    cfg = iso.cfg
    world = _World(cfg, live)
    a = iso.name("a")
    tried = []

    def launch(cfg, w, n, out):
        if n == a:
            tried.append(n)
            raise FileNotFoundError("cwd")
        revived.append(n)
        return True

    monkeypatch.setattr(recover, "_revive", launch)
    _die(world, cfg, 0.0)
    for t in range(5, 900, 5):
        autorevive.tick(cfg, world, now=float(t), load=lambda: 0.1)
    assert len(tried) == 3 and revived == [iso.name(n) for n in "bcd"]
    assert [a in text for _, text, _ in alerts] == [True, True] and "1 agents" in alerts[1][1]
    assert "done: 3 revived, 1 refused" in _log(cfg)
    # brought back by hand: no longer listed as left down
    world.tmux.up, world.tmux.ident, world.tmux.names = True, "2:2", [a]
    autorevive.tick(cfg, world, now=905.0, load=lambda: 0.1)
    assert _state(cfg)["stopped"] == {}


def test_ar_87_the_stop_item_is_asked_again_until_the_inbox_takes_it(iso, monkeypatch):
    cfg = iso.cfg
    world = _World(cfg)
    st = {"stopped": {"x": 1.0}, "tell": True}
    got = []

    def refuse(*a, **k):
        raise OSError("read-only")

    monkeypatch.setattr(autorevive.items, "post", refuse)
    autorevive._tell_stopped(cfg, world, st, 1.0)
    assert st["tell"] is True and "no inbox item: OSError('read-only')" in _log(cfg)
    monkeypatch.setattr(autorevive.items, "post", lambda c, w, k, text, **kw: got.append(text))
    for t in (2.0, 3.0):
        autorevive._tell_stopped(cfg, world, st, t)
    assert len(got) == 1 and st["tell"] is False


def test_ar_89_the_gap_counts_from_the_end_of_a_slow_batch(iso, fleet, monkeypatch):
    _maps, _revived, _alerts, live = fleet
    cfg = iso.cfg
    clock = iter([100.0, 145.5])
    monkeypatch.setattr(autorevive.time, "monotonic", lambda: next(clock, 145.5))
    monkeypatch.setattr(
        autorevive, "_revive_one", lambda cfg, w, n, out, spent: ("refused", "no uuid")
    )
    _die(_World(cfg, live), cfg, 0.0)
    assert _state(cfg)["next_at"] == 1 + 45 + 30
    assert f"NOT revived {iso.name('a')}: no uuid" in _log(cfg)


@pytest.mark.parametrize(
    ("env", "tries"),
    [
        ({"CCT_AUTOREVIVE_MAX_TRIES": 6}, 6),  # 30, 120, 480, 1920, 7680 s: past the reset hour
        ({"CCT_AUTOREVIVE_GAP": 300}, 3),
        ({"CCT_AUTOREVIVE_GAP": 300, "CCT_AUTOREVIVE_MAX_TRIES": 6}, 6),
    ],
)
@pytest.mark.parametrize("fails", [False, True])
def test_ar_91_a_long_back_off_does_not_start_the_count_again(
    iso, fleet, monkeypatch, env, tries, fails
):
    """Review of #1627: 20 fleet revives in 6 h; the wait itself outlasted the reset window."""
    _maps, _revived, alerts, live = fleet
    cfg = _cfg(iso, **env)
    a = iso.name("a")
    if fails:  # the launch raises each time, and the other agents keep a server up
        world = _World(cfg, live)
        at = []

        def launch(cfg, w, n, out):
            if n == a:
                at.append((clock, n))
                raise FileNotFoundError("cwd")
            w.tmux.up, w.tmux.ident = True, "2:2"
            w.tmux.names = [*w.tmux.names, n]
            return True

        monkeypatch.setattr(recover, "_revive", launch)
        autorevive.tick(cfg, world, now=0, load=lambda: 0.1)
        world.tmux.up, world.tmux.names = False, []
        for clock in range(30, 12 * 3600, 30):
            autorevive.tick(cfg, world, now=clock, load=lambda: 0.1)
    else:
        at = _loop(iso, cfg, live, monkeypatch, 12 * 3600, step=30)
    mine = [t for t, n in at if n == a]
    assert len(mine) == tries
    waits = [y - x for x, y in zip(mine, mine[1:])]
    assert all(w < autorevive.STEADY_S for w in waits), waits
    assert sum("STOPPED" in text for _, text, _ in alerts) == 1


@pytest.mark.parametrize("how", ["name", "restart", "recover", "an agent"])
def test_ar_92_a_start_by_a_person_clears_the_count(iso, fleet, monkeypatch, how):
    """Given up, started by hand, dead again within the hour: it was left down without an item."""
    _maps, revived, alerts, live = fleet
    cfg = iso.cfg
    a = iso.name("a")
    _loop(iso, cfg, live, monkeypatch, 1800)
    assert a in _state(cfg)["stopped"] and len(alerts) == 2
    world = _World(cfg, [a])
    lc = cli.lifecycle
    monkeypatch.setattr(lc, "self_session_name", lambda c, w: "boss" if how == "an agent" else "")
    monkeypatch.setattr(cli, "World", lambda c: world)
    if how == "recover":
        monkeypatch.setattr(recover, "_revive_all", lambda c, w, names, out: names[1:])
        world.tmux.names = []
        assert (
            recover.cmd_recover(cfg, world, [a, iso.name("b"), "--apply"], out=io.StringIO()) == 3
        )
        assert os.listdir(autorevive._fresh_dir(cfg)) == [a]  # b was refused: not started
        world.tmux.names = [a]
    elif how == "restart":
        rcs = [0, 3, 0]
        monkeypatch.setattr(cli, "_relay", lambda *x: (None, a))
        monkeypatch.setattr(lc, "restart", lambda *x, **k: rcs.pop(0))
        there = []
        for args in (["--dry-run"], [], []):  # nothing done, refused, done
            cli.cmd_restart(cfg, [a, *args])
            there.append(os.path.exists(os.path.join(autorevive._fresh_dir(cfg), a)))
        assert there == [False, False, True]
    else:
        from cct.resolve import Resolution, SpawnArgs

        world.has_live = lambda n: False
        world.mapping = lambda n: {"uuid": "u-a"}
        monkeypatch.setattr(lc, "create_session", lambda *x, **k: {})
        res = Resolution(name=a, mode="resume", uuid="u-a", cwd="/w")
        assert cli._spawn_one(cfg, world, SpawnArgs(detach=True), res) is False
        autorevive.person_started(cfg, world, iso.name("e"))  # it never had a count: no marker
    world.tmux.ident = "9:9"
    autorevive.tick(cfg, world, now=1805.0, load=lambda: 0.1)
    monkeypatch.setattr(recover, "_revive", lambda c, w, n, out: revived.append(n) or True)
    world.tmux.up = False
    autorevive.tick(cfg, world, now=1900.0, load=lambda: 0.1)
    if how == "an agent":  # a loop of agents starting each other keeps the bound
        assert revived == [] and a in _state(cfg)["stopped"]
        return
    assert revived == [a] and _state(cfg)["tries"][a] == [1, 1900.0]
    assert a not in _state(cfg)["stopped"] and "told" not in _state(cfg)  # a new item may come
    assert os.listdir(autorevive._fresh_dir(cfg)) == []
    assert f"started by a person, counted from zero again: {a}" in _log(cfg)
