"""The tmux server never starts in a service cgroup; `cct doctor tmux-cgroup` says where it is."""

from __future__ import annotations

import io
import os
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from cct import initcmd, tmuxscope
from cct.config import Config
from cct.errors import CctError
from cct.tmuxctl import Tmux


class FakeTmux:
    """Just what start_prefix / check ask of a Tmux: a `list-sessions` answer and the server pid."""

    def __init__(self, up: bool, pid: int | None = 4242):
        self.up, self.pid = up, pid

    def run(self, *args, **kw):
        assert args == ("list-sessions",)
        return SimpleNamespace(returncode=0 if self.up else 1)

    def server_info(self):
        return (self.pid, 1.0) if self.pid else None


def _fake_sdr(tmp_path, ok=True):
    f = tmp_path / "bin" / "systemd-run"
    f.parent.mkdir(exist_ok=True)
    f.write_text(f"#!/bin/sh\nexit {0 if ok else 1}\n")
    f.chmod(0o755)
    return f


def _cfg(iso, tmp_path, sdr=None, **extra):
    env = {**iso.env, "CCT_DIR": str(tmp_path / "cctdir"), **extra}
    if sdr:
        env["CCT_TEST_SYSTEMD_RUN"] = str(sdr)
    return Config.from_env(env)


def test_running_server_is_reused_unwrapped(iso, tmp_path):
    cfg = _cfg(iso, tmp_path, _fake_sdr(tmp_path))
    assert tmuxscope.start_prefix(cfg, FakeTmux(up=True)) == []


def test_first_start_goes_through_a_named_scope(iso, tmp_path):
    sdr = _fake_sdr(tmp_path)
    cfg = _cfg(iso, tmp_path, sdr, CCT_TMUX_SOCKET="my.sock")
    p = tmuxscope.start_prefix(cfg, FakeTmux(up=False))
    assert p[-1] == "--" and p[:5] == [str(sdr), "--user", "--scope", "--quiet", "--collect"]
    assert (
        p[5].startswith("--unit=cct-tmux-my_sock-")
        and p[5][len("--unit=cct-tmux-my_sock-") :].isdigit()
    )
    bare = SimpleNamespace(
        test_mode=True,
        env={"CCT_TEST_SYSTEMD_RUN": str(sdr)},
        tmux_socket="",
        tmux_bin="tmux",
        cct_dir=str(tmp_path / "cctdir"),
        child_env=cfg.child_env,
    )
    default = tmuxscope.start_prefix(bare, FakeTmux(up=False))
    assert default[5].startswith("--unit=cct-tmux-default-")


def test_test_mode_without_a_fake_never_wraps_or_warns(iso, tmp_path):
    cfg = _cfg(iso, tmp_path)
    assert tmuxscope.start_prefix(cfg, FakeTmux(up=False)) == []
    assert not os.path.exists(os.path.join(cfg.cct_dir, "errors.jsonl"))


def test_unusable_systemd_run_falls_back_and_warns_outside_test_mode(iso, tmp_path, monkeypatch):
    cfg = _cfg(iso, tmp_path, _fake_sdr(tmp_path, ok=False))
    assert tmuxscope.start_prefix(cfg, FakeTmux(up=False)) == []  # probe fails: test mode, no note
    noted = []
    monkeypatch.setattr(tmuxscope.errlog, "note", lambda *a, **k: noted.append(a[2]))
    prod = SimpleNamespace(
        test_mode=False, env={"PATH": "/nonexistent"}, tmux_socket="", tmux_bin="tmux"
    )
    assert tmuxscope.start_prefix(prod, FakeTmux(up=False)) == []
    assert noted == ["tmux server starts without its own scope"]


def test_non_test_mode_finds_systemd_run_on_path(tmp_path, monkeypatch):
    sdr = _fake_sdr(tmp_path)
    monkeypatch.setattr(tmuxscope.runner, "probe", lambda cfg, exe: exe == str(sdr))
    cfg = SimpleNamespace(
        test_mode=False, env={"PATH": str(sdr.parent)}, tmux_socket="", tmux_bin="tmux"
    )
    assert tmuxscope.start_prefix(cfg, FakeTmux(up=False))[0] == str(sdr)


def test_new_session_detached_wraps_only_the_run_that_starts_the_server(iso, tmp_path, monkeypatch):
    cfg = _cfg(iso, tmp_path)
    t = Tmux(cfg)
    seen = []

    def fake_run(*a, **k):
        seen.append((a, k.get("wrap")))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(t, "run", fake_run)
    monkeypatch.setattr(tmuxscope, "start_prefix", lambda c, tm: ["SCOPE"])
    t.new_session_detached("n", str(tmp_path), "true")
    # the scope first, then the NNP prefix (P1: base_env opts every test cfg in)
    assert seen[0][0][0] == "new-session"
    assert seen[0][1] == ["SCOPE", *tmuxscope.no_new_privs_prefix(cfg)]
    assert seen[0][1][-2:] == [shutil.which("setpriv"), "--no-new-privs"]


def test_no_new_privs_prefix_off_by_default(tmp_path):
    off = Config.from_env({"HOME": str(tmp_path), "CCT_DIR": str(tmp_path / "c")})
    assert off.tmux_no_new_privs is False
    assert tmuxscope.no_new_privs_prefix(off) == []


def test_no_new_privs_prefix_wraps_setpriv(iso, tmp_path):
    cfg = _cfg(iso, tmp_path)  # iso.env carries CCT_TMUX_NO_NEW_PRIVS=1 (the suite opts in)
    p = tmuxscope.no_new_privs_prefix(cfg)
    assert p[1:] == ["--no-new-privs"] and os.path.basename(p[0]) == "setpriv"


def test_no_new_privs_prefix_without_setpriv_is_silent_in_test_mode(iso, tmp_path, monkeypatch):
    cfg = _cfg(iso, tmp_path)
    monkeypatch.setattr(tmuxscope.shutil, "which", lambda name, path=None: None)
    assert tmuxscope.no_new_privs_prefix(cfg) == []  # a no-op, never a broken spawn
    assert not os.path.exists(os.path.join(cfg.cct_dir, "errors.jsonl"))


def test_no_new_privs_prefix_without_setpriv_warns_outside_test_mode(tmp_path, monkeypatch):
    noted = []
    monkeypatch.setattr(tmuxscope.errlog, "note", lambda *a, **k: noted.append(a[2]))
    monkeypatch.setattr(tmuxscope.shutil, "which", lambda name, path=None: None)
    prod = SimpleNamespace(test_mode=False, tmux_no_new_privs=True, env={"PATH": "/nonexistent"})
    assert tmuxscope.no_new_privs_prefix(prod) == []
    assert noted == ["CCT_TMUX_NO_NEW_PRIVS is set but setpriv is missing"]


def test_run_puts_the_wrap_in_front_of_tmux(iso, tmp_path, monkeypatch):
    t = Tmux(_cfg(iso, tmp_path))
    argv = []
    monkeypatch.setattr(
        subprocess, "run", lambda a, **k: argv.append(a) or SimpleNamespace(returncode=0)
    )
    t.run("list-sessions", wrap=["sd", "--scope"])
    t.run("list-sessions")
    assert argv[0][:3] == ["sd", "--scope", "tmux"] and argv[1][0] == "tmux"


def _proc(tmp_path, monkeypatch, line, pid=4242):
    d = tmp_path / "proc" / str(pid)
    d.mkdir(parents=True)
    if line is not None:
        (d / "cgroup").write_text(line)
    monkeypatch.setattr(tmuxscope, "PROC_ROOT", str(tmp_path / "proc"))


def _check(up=True, pid=4242):
    out = io.StringIO()
    return tmuxscope.check(FakeTmux(up, pid), out), out.getvalue()


def test_check_no_server_is_ok():
    rc, text = _check(pid=None)
    assert rc == 0 and "no tmux server" in text


def test_check_scope_is_ok(tmp_path, monkeypatch):
    _proc(
        tmp_path,
        monkeypatch,
        "0::/user.slice/user-1000.slice/user@1000.service/app.slice/cct-tmux-default-1.scope\n",
    )
    rc, text = _check()
    assert rc == 0 and "ok" in text


def test_check_inside_daemon_service_fails(tmp_path, monkeypatch):
    _proc(
        tmp_path,
        monkeypatch,
        "0::/user.slice/user-1000.slice/user@1000.service/app.slice/cct-daemon.service\n",
    )
    monkeypatch.setattr(tmuxscope, "_kill_mode", lambda u: "control-group")
    rc, text = _check()
    assert (
        rc == 1
        and "FAIL" in text
        and "cct-daemon.service" in text
        and "KillMode=control-group" in text
    )


@pytest.mark.parametrize("mode", ["process", "none"])
def test_check_service_with_safe_killmode_is_ok(tmp_path, monkeypatch, mode):
    _proc(tmp_path, monkeypatch, "0::/user.slice/cct-tmux-home.service\n")
    monkeypatch.setattr(tmuxscope, "_kill_mode", lambda u: mode)
    assert _check()[0] == 0


def test_check_unreadable_cgroup_fails_closed(tmp_path, monkeypatch):
    _proc(tmp_path, monkeypatch, None)
    rc, text = _check()
    assert rc == 1 and "cannot read" in text


def test_cgroup_path_v1_and_empty(tmp_path, monkeypatch):
    _proc(tmp_path, monkeypatch, "12:cpu:/a/b.service\n11:pids:/a/b.service\n")
    assert tmuxscope._cgroup_path(4242) == "/a/b.service"
    _proc(tmp_path, monkeypatch, "", pid=7)
    assert tmuxscope._cgroup_path(7) is None


def _fake_systemctl(monkeypatch, tmp_path, script):
    f = tmp_path / "sbin" / "systemctl"
    f.parent.mkdir(exist_ok=True)
    f.write_text("#!/bin/sh\n" + script)
    f.chmod(0o755)
    monkeypatch.setattr(tmuxscope.shutil, "which", lambda n, path=None: str(f))


def test_kill_mode_reads_the_user_manager_first(tmp_path, monkeypatch):
    _fake_systemctl(
        monkeypatch, tmp_path, 'echo "$1" | grep -q -- --user && echo process || echo none\n'
    )
    assert tmuxscope._kill_mode("x.service") == "process"


def test_kill_mode_falls_to_system_manager_then_default(tmp_path, monkeypatch):
    _fake_systemctl(monkeypatch, tmp_path, 'echo "$1" | grep -q -- --user && exit 1; echo mixed\n')
    assert tmuxscope._kill_mode("x.service") == "mixed"
    _fake_systemctl(monkeypatch, tmp_path, "exit 1\n")
    assert tmuxscope._kill_mode("x.service") == "control-group"


def test_kill_mode_without_systemctl_or_when_it_cannot_run(tmp_path, monkeypatch):
    monkeypatch.setattr(tmuxscope.shutil, "which", lambda n, path=None: None)
    assert tmuxscope._kill_mode("x.service") == "control-group"
    monkeypatch.setattr(tmuxscope.shutil, "which", lambda n, path=None: "/x/systemctl")

    def boom(*a, **k):
        raise OSError("no")

    monkeypatch.setattr(tmuxscope.subprocess, "run", boom)
    assert tmuxscope._kill_mode("x.service") == "control-group"


def test_doctor_tmux_cgroup_routes_and_other_args_are_usage(iso, tmp_path, monkeypatch):
    cfg = _cfg(iso, tmp_path)
    monkeypatch.setattr(tmuxscope, "check", lambda tmux, out: 7)
    assert initcmd.doctor(cfg, ["tmux-cgroup"], io.StringIO()) == 7
    with pytest.raises(CctError, match="tmux-cgroup"):
        initcmd.doctor(cfg, ["bogus"], io.StringIO())


def test_a_bare_fake_cfg_counts_as_test_mode_and_never_touches_tmux():
    bare = SimpleNamespace(
        env={}, tmux_socket="", tmux_bin="tmux"
    )  # what test_auth's fake Tmux is built on
    assert tmuxscope.start_prefix(bare, SimpleNamespace(run=None)) == []


def test_new_session_detached_passes_no_wrap_when_there_is_no_scope(iso, tmp_path, monkeypatch):
    # key OFF: neither the scope nor the NNP prefix -> the plain-signature call every
    # existing wrap-less fake run() still relies on
    cfg = _cfg(iso, tmp_path, CCT_TMUX_NO_NEW_PRIVS="0")
    t = Tmux(cfg)
    seen = []

    def old_style_fake(*a, check=False, stdin=None):  # the signature every existing fake has
        seen.append(a)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(t, "run", old_style_fake)
    t.new_session_detached("n", str(tmp_path), "true")
    assert seen[0][0] == "new-session"


@pytest.mark.skipif(shutil.which("setpriv") is None, reason="needs util-linux setpriv")
def test_a_harness_started_server_carries_no_new_privs(iso):
    """P1 end-to-end: the server the harness starts carries PR_SET_NO_NEW_PRIVS, so its
    setgid utempter helper cannot gain the utmp group and its panes write no utmp/wtmp
    login records (measured: a 4-pane server lifecycle wrote 8 records before, 0 after)."""
    iso.raw_session(iso.name("nnp"))
    pid = iso.tmux("display-message", "-p", "#{pid}").stdout.strip()
    with open(f"/proc/{pid}/status", encoding="utf-8") as fh:
        flags = dict(ln.split(":", 1) for ln in fh.read().splitlines() if ":" in ln)
    assert flags.get("NoNewPrivs").strip() == "1"
