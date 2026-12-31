"""Remote attach runs ssh as a child: terminal reset on every exit, reconnect on a dropped link."""

import json
import os
import re
import shlex
import subprocess
import sys

import pytest

from cct import cli, lifecycle, mapping, reattach, remote, version
from cct.config import Config
from cct.errors import EXIT_BLOCKED, EXIT_USAGE, CctError

pytestmark = pytest.mark.integration

RESET = (
    "\x1b[?1000l\x1b[?1001l\x1b[?1002l\x1b[?1003l\x1b[?1005l\x1b[?1006l\x1b[?1015l"
    "\x1b[?1004l\x1b[?2004l\x1b[?1l\x1b[?1049l\x1b>\x1b[?25h\x1b[0m"
)


@pytest.fixture
def rig(iso, monkeypatch, tmp_path):
    """A fake ssh child that returns scripted codes; the tty is a file; naps and drops recorded."""
    r = type("R", (), {})()
    r.codes, r.argvs, r.naps, r.drops = [], [], [], []
    r.tty = tmp_path / "tty"
    r.tty.write_bytes(b"")
    monkeypatch.setattr(remote, "TTY_PATH", str(r.tty))

    def child(argv):
        r.argvs.append(argv)
        return r.codes.pop(0)

    monkeypatch.setattr(remote, "_ssh_child", child)
    monkeypatch.setattr(remote, "_nap", r.naps.append)
    monkeypatch.setattr(remote, "drop_master", lambda cfg, host: r.drops.append(host))
    monkeypatch.setattr(remote, "ensure_master", lambda cfg, host: None)
    r.hopeless = ""  # what the one captured probe after a failed first try found
    monkeypatch.setattr(remote, "_attach_hopeless", lambda cfg, host: r.hopeless)
    r.cfg, r.name = iso.cfg, iso.name("rc")
    return r


def test_rc_01_a_normal_exit_returns_its_code_without_retry_and_resets_the_tty(rig, capsys):
    rig.codes = [0]
    assert remote.attach(rig.cfg, "host-b", rig.name) == 0
    assert len(rig.argvs) == 1 and rig.naps == [] and rig.drops == []
    assert rig.tty.read_text() == RESET
    assert "reconnecting" not in capsys.readouterr().err


def test_rc_02_a_detach_or_remote_failure_is_not_retried(rig):
    rig.codes = [7]
    assert remote.attach(rig.cfg, "host-b", rig.name) == 7
    assert len(rig.argvs) == 1


def test_rc_03_rc255_reconnects_once_to_the_same_session(rig, capsys):
    rig.codes = [255, 0]
    assert remote.attach(rig.cfg, "host-b", rig.name) == 0
    first, again = (a[-1] for a in rig.argvs)
    assert rig.argvs[0][:-1] == rig.argvs[1][:-1]  # the same host and ssh options
    attach_id = re.match(r"CCT_ATTACH_ID=([0-9a-f]{32}) CCT_ROUTED=1 cct ", first)[1]
    assert f"then CCT_ATTACH_ID={attach_id} CCT_ATTACH_ONLY=1 CCT_ROUTED=1 cct {rig.name};" in again
    assert rig.naps == [1.0] and rig.drops == ["host-b"]  # master dropped before the retry
    assert rig.tty.read_text() == RESET * 2  # reset after BOTH ssh exits
    assert "reconnecting to host-b (try 1, next in 1s, Ctrl-C to quit)" in capsys.readouterr().err


def _held_first(monkeypatch):
    """A clock where the FIRST ssh run lived 100 s (the link held), later runs take no time."""
    seq = iter([0.0, 100.0])
    monkeypatch.setattr(remote, "_clock", lambda: next(seq, 100.0))


def test_rc_04_retries_until_the_host_is_back_with_a_capped_backoff(rig, monkeypatch, capsys):
    _held_first(monkeypatch)
    # a link that held, then ~20 min offline at the 30 s cap: never gives up on its own
    rig.codes = [255] * 41 + [0]
    assert remote.attach(rig.cfg, "host-b", rig.name) == 0
    assert len(rig.argvs) == 42
    assert rig.naps[:7] == [1.0, 2.0, 3.0, 5.0, 10.0, 15.0, 30.0] and set(rig.naps[7:]) == {30.0}
    err = capsys.readouterr().err
    assert "giving up" not in err and "(try 40, next in 30s, Ctrl-C to quit)" in err


def test_rc_04f_a_link_that_held_stops_after_its_own_cap(rig, monkeypatch, capsys):
    _held_first(monkeypatch)
    monkeypatch.setattr(remote, "ATTACH_HELD_TRIES", 12)
    rig.codes = [255] * 13
    assert remote.attach(rig.cfg, "hostb", rig.name) == 255
    assert (
        len(rig.argvs) == 13 and "still down after 12 tries; giving up" in capsys.readouterr().err
    )


def test_rc_04e_a_link_that_never_held_gives_up_so_a_typo_is_not_retried_forever(rig, capsys):
    rig.codes = [255] * 11  # refused key / bad host / down at the start: instant 255s
    assert remote.attach(rig.cfg, "host-b", rig.name) == 255
    assert len(rig.argvs) == 11 and len(rig.naps) == 10
    assert (
        f"still down after {remote.ATTACH_FIRST_TRIES} tries; giving up" in capsys.readouterr().err
    )


def test_rc_04b_an_explicit_cap_still_gives_up_returning_255(rig, monkeypatch, capsys):
    monkeypatch.setattr(remote, "ATTACH_TRIES", 3)
    rig.codes = [255] * 4
    assert remote.attach(rig.cfg, "host-b", rig.name) == 255
    assert len(rig.argvs) == 4 and len(rig.naps) == 3
    assert "giving up" in capsys.readouterr().err


def test_rc_04c_a_long_lived_link_that_drops_starts_the_backoff_afresh(rig, monkeypatch):
    ticks = iter([0, 1, 1, 2, 2, 500, 500, 501])  # (began, ended) per ssh run
    monkeypatch.setattr(remote, "_clock", lambda: next(ticks))
    rig.codes = [255, 255, 255, 0]  # fail, fail, a session that lived 498 s then dropped, ok
    assert remote.attach(rig.cfg, "host-b", rig.name) == 0
    assert rig.naps == [1.0, 2.0, 1.0]


def test_rc_04d_ctrl_c_during_the_ssh_child_resets_the_tty_and_returns_130(rig, monkeypatch):
    def interrupted(argv):
        raise KeyboardInterrupt

    monkeypatch.setattr(remote, "_ssh_child", interrupted)
    assert remote.attach(rig.cfg, "host-b", rig.name) == 130
    assert rig.tty.read_text().startswith(RESET)


def test_rc_05_ctrl_c_while_waiting_exits_130(rig, monkeypatch):
    rig.codes = [255]

    def interrupted(seconds):
        raise KeyboardInterrupt

    monkeypatch.setattr(remote, "_nap", interrupted)
    assert remote.attach(rig.cfg, "host-b", rig.name) == 130
    assert len(rig.argvs) == 1 and rig.tty.read_text() == RESET * 2


def test_rc_06_the_attach_keeps_tty_and_uses_the_interactive_keepalive(rig):
    rig.codes = [0]
    remote.attach(rig.cfg, "host-b", rig.name)
    argv = rig.argvs[0]
    assert "-t" in argv
    assert "ServerAliveInterval=5" in argv and "ServerAliveCountMax=3" in argv
    assert "ServerAliveInterval=15" not in argv and "ServerAliveCountMax=2" not in argv
    rig.codes = [0, 0]
    remote.attach(rig.cfg, "host-b", rig.name, pty=True)
    remote.attach(rig.cfg, "host-b", rig.name, pty=False)
    assert rig.argvs[1][-1].endswith("--pty") and rig.argvs[2][-1].endswith("--no-pty")


def test_rc_07_reset_without_a_tty_is_silent(iso, monkeypatch, tmp_path):
    monkeypatch.setattr(remote, "TTY_PATH", str(tmp_path / "missing" / "tty"))
    remote._term_reset()  # no controlling terminal: nothing to reset, nothing raised


def test_rc_08_reset_runs_stty_sane_on_a_real_terminal(iso, monkeypatch, tmp_path):
    tty = tmp_path / "tty"
    tty.write_bytes(b"")
    monkeypatch.setattr(remote, "TTY_PATH", str(tty))
    ran = []
    with monkeypatch.context() as m:  # only around the call: fixtures also use these
        m.setattr(os, "isatty", lambda fd: True)
        m.setattr(subprocess, "run", lambda argv, **k: ran.append(argv))
        remote._term_reset()
    assert ran == [["stty", "sane"]] and tty.read_text() == RESET


def test_rc_09_a_failing_tty_write_is_swallowed(iso, monkeypatch):
    def boom(fd, data):
        raise OSError("tty gone")

    with monkeypatch.context() as m:
        m.setattr(os, "write", boom)
        remote._term_reset()


def test_rc_10_the_real_child_returns_the_ssh_exit_code(monkeypatch):
    seen = []
    monkeypatch.setattr(subprocess, "call", lambda argv: seen.append(argv) or 3)
    assert remote._ssh_child(["ssh", "x"]) == 3 and seen == [["ssh", "x"]]
    slept = []
    monkeypatch.setattr(remote.time, "sleep", slept.append)
    remote._nap(3.0)
    assert slept == [3.0]


def test_rc_11_cmd_spawn_returns_the_remote_attach_exit_code(iso, monkeypatch):
    seen = []
    monkeypatch.setattr(
        remote, "attach", lambda cfg, host, name, **k: seen.append((host, name, k)) or 9
    )
    assert cli.cmd_spawn(iso.cfg, ["somehost:sess"]) == 9
    assert cli.cmd_spawn(iso.cfg, ["somehost:sess", "--pty"]) == 9
    assert seen == [("somehost", "sess", {}), ("somehost", "sess", {"pty": True})]


# ---- the far side of a reconnect: that exact session, or a clear reason; never a spawn ----


class _FarTmux:
    """The far host's tmux: a set of live names, and the attaches it served."""

    def __init__(self, cfg, far):
        self.cfg, self.far = cfg, far

    def has_session(self, name):
        return name in self.far.live

    def attach(self, name):
        self.far.attached.append(name)


@pytest.fixture
def far(rig, iso, monkeypatch):
    """`rig` whose ssh child RUNS the command line on a fake far cct, then exits as scripted.

    `far.offline` runs while the link is down. Only the tmux, the resolver and the session
    creation are fakes; the attach record and the mappings are the real ones, in iso's folder.
    """
    f = type("F", (), {})()
    f.live, f.attached, f.spawned, f.lines = {rig.name}, [], [], []
    f.features, f.offline, f.cfg, f.name = (
        version.version_info()["features"],
        None,
        rig.cfg,
        rig.name,
    )

    class World:
        def __init__(self, cfg):
            self.tmux = _FarTmux(cfg, f)

    def resolve(cfg, world, sa):
        mode = "attach" if sa.positionals[0] in f.live else "resume"
        return type("Res", (), {"mode": mode, "name": sa.positionals[0], "notes": []})()

    def spawn(cfg, world, sa, res):
        f.spawned.append(res.name)
        f.live.add(res.name)
        return False

    monkeypatch.setattr(cli, "World", World)
    monkeypatch.setattr(cli, "_spawn_on_peer", lambda cfg, world, sa: None)
    monkeypatch.setattr(cli, "_resolve_burying_dead", resolve)
    monkeypatch.setattr(cli, "_preflight_or_route", lambda cfg, world, sa, res: None)
    monkeypatch.setattr(cli, "_route_default_host", lambda *a: None)
    monkeypatch.setattr(cli, "_spawn_one", spawn)
    monkeypatch.setattr(lifecycle, "_spawn_detached", lambda *a, **k: f.spawned.append("detached"))
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(reattach, "GRACE_S", 0.0)

    def child(argv):
        line = argv[-1]
        f.lines.append(line)
        guarded = re.fullmatch(
            r"if .* grep -q '\"([a-z-]+)\"'; then (.*); else echo '(.*)' .*", line
        )
        if guarded and guarded[1] not in f.features:
            print(guarded[3], file=sys.stderr)
            return 1
        words = shlex.split(guarded[2] if guarded else line)
        at = words.index("cct")
        env = dict(w.split("=", 1) for w in words[:at])
        rc = cli.cmd_spawn(Config.from_env({**iso.env, **env}), words[at + 1 :])
        return rig.codes.pop(0) or rc

    def nap(seconds):
        rig.naps.append(seconds)
        if f.offline:
            f.offline()

    monkeypatch.setattr(remote, "_ssh_child", child)
    monkeypatch.setattr(remote, "_nap", nap)
    mapping.upsert(rig.cfg, rig.name, cwd=iso.state_dir, uuid="1" * 36)
    return f


def _records(cfg):
    folder = os.path.join(cfg.cct_dir, "attached")
    return sorted(os.listdir(folder)) if os.path.isdir(folder) else []


def test_rc_20_a_session_that_is_still_live_is_re_attached(rig, far, capsys):
    rig.codes = [255, 255, 0]
    assert remote.attach(rig.cfg, "hostb", rig.name) == 0
    assert far.attached == [rig.name] * 3 and far.spawned == []
    assert "not re-attached" not in capsys.readouterr().err
    assert len(_records(far.cfg)) == 1  # one record for the whole attach


def test_rc_21_an_agent_killed_while_offline_is_not_resumed(rig, far, capsys):
    rig.codes = [255, 0]
    far.offline = far.live.clear
    assert remote.attach(rig.cfg, "hostb", rig.name) == EXIT_BLOCKED
    assert far.spawned == [] and far.attached == [rig.name] and len(far.lines) == 2
    err = capsys.readouterr().err
    assert f"cct: '{rig.name}' ended while the link was down\n" in err
    assert f"nothing was started. To open it again: cct hostb:{rig.name}" in err


def test_rc_22_a_renamed_agent_gives_no_blank_spawn_and_its_new_name(rig, far, iso, capsys):
    new = iso.name("rc-new")

    def rename():
        mapping.rename_mapping(far.cfg, rig.name, new)
        far.live = {new}

    rig.codes, far.offline = [255, 0], rename
    assert remote.attach(rig.cfg, "hostb", rig.name) == EXIT_BLOCKED
    assert far.spawned == [] and far.attached == [rig.name]
    assert f"'{rig.name}' was renamed to '{new}' while the link was down" in capsys.readouterr().err


def test_rc_23_the_name_now_held_by_another_live_agent_is_not_attached(rig, far, iso, capsys):
    def replace():
        os.unlink(mapping.path(far.cfg, rig.name))
        mapping.rename_mapping(far.cfg, rig.name, iso.name("aside"))
        mapping.upsert(far.cfg, rig.name, cwd=iso.state_dir, uuid="2" * 36)

    before = mapping.session_ident(mapping.load(far.cfg, rig.name))
    rig.codes, far.offline = [255, 0], replace
    assert remote.attach(rig.cfg, "hostb", rig.name) == EXIT_BLOCKED
    assert mapping.session_ident(mapping.load(far.cfg, rig.name)) != before
    assert rig.name in far.live and far.attached == [rig.name] and far.spawned == []
    assert "while the link was down" in capsys.readouterr().err


def test_rc_24_a_retired_name_is_not_created_blank(rig, far, monkeypatch, capsys):
    rig.codes = [255, 0]
    far.offline = lambda: monkeypatch.setattr(mapping, "load_listing", lambda *a, **k: None)
    monkeypatch.setattr(mapping, "load_all_listing", lambda cfg: {})
    assert remote.attach(rig.cfg, "hostb", rig.name) == EXIT_BLOCKED
    assert far.spawned == [] and "and its name was given up" in capsys.readouterr().err


def test_rc_25_the_first_attach_may_start_the_agent_and_is_recorded(rig, far):
    far.live.clear()
    rig.codes = [255, 0]
    assert remote.attach(rig.cfg, "hostb", rig.name) == 0
    assert far.spawned == [rig.name] and far.attached == [rig.name] * 2


def test_rc_26_a_peer_without_the_feature_is_never_sent_the_name(rig, far, capsys):
    far.features = ["set-fleet"]
    rig.codes = [255]
    assert remote.attach(rig.cfg, "hostb", rig.name) == EXIT_USAGE
    assert far.attached == [rig.name] and far.spawned == []
    err = capsys.readouterr().err
    assert "too old to check" in err and "nothing was started" in err


def test_rc_27_without_a_record_the_reconnect_is_refused(rig, far, capsys):
    for bad in ({}, {"CCT_ATTACH_ID": "../../x"}, {"CCT_ATTACH_ID": "b" * 32}):
        cfg = Config.from_env({**rig.cfg.env, **bad, "CCT_ATTACH_ONLY": "1"})
        assert cli.cmd_spawn(cfg, [rig.name]) == EXIT_BLOCKED
        assert "has no record of which" in capsys.readouterr().err
    with pytest.raises(CctError, match="exactly one session name"):
        cli.cmd_spawn(cfg, [])
    assert far.attached == [] and far.spawned == []


def test_rc_28_a_local_attach_writes_no_record_and_old_records_go(rig, far):
    assert cli.cmd_spawn(rig.cfg, [rig.name]) == 0
    assert _records(rig.cfg) == []
    ids = ("a" * 32, "b" * 32)
    for one in ids:
        reattach.remember(Config.from_env({**rig.cfg.env, "CCT_ATTACH_ID": one}), rig.name)
    folder = os.path.join(rig.cfg.cct_dir, "attached")
    with open(os.path.join(folder, ids[0] + ".json")) as fh:
        assert json.load(fh) == {"ident": mapping.session_ident(mapping.load(rig.cfg, rig.name))}
    os.utime(os.path.join(folder, ids[0] + ".json"), (1, 1))
    reattach.remember(Config.from_env({**rig.cfg.env, "CCT_ATTACH_ID": "c" * 32}), rig.name)
    assert _records(rig.cfg) == ["b" * 32 + ".json", "c" * 32 + ".json"]


def test_rc_29_a_restart_under_way_gets_a_moment(rig, far, monkeypatch):
    cfg = Config.from_env({**rig.cfg.env, "CCT_ATTACH_ID": "d" * 32})
    reattach.remember(cfg, rig.name)
    monkeypatch.setattr(reattach, "GRACE_S", 5.0)
    far.live.clear()
    why = reattach.gone_reason(
        _FarTmux(cfg, far), rig.name, sleep=lambda s: far.live.add(rig.name), clock=lambda: 0.0
    )
    assert why == ""
