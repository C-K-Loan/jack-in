"""`cct org egress-unit`: the managed systemd user unit of a cell's egress broker.

A FAKE systemctl (a script that logs its argv and answers per a state dir) and a tmp unit dir:
no real unit, no systemd, no network."""

import gzip
import json
import os
import socket
import subprocess
import sys
import tempfile

import pytest
from conftest import wait_for

from cct import dbcli, isolation, orgs, proxyshared, sandboxmodel
from cct import egressbroker as eb
from cct import egressunit as eu
from cct.config import Config
from cct.errors import EXIT_BLOCKED, CctError


def _cfg(tmp_path, rc=0, active=True, **env):
    """A cfg whose systemctl is the fake: argv to systemctl.log; `is-active` answers `active`."""
    log = tmp_path / "systemctl.log"
    fake = tmp_path / "fake-systemctl"
    fake.write_text(
        "#!/bin/sh\n"
        f'echo "$@" >> {log}\n'
        f'case "$*" in *is-active*) exit {0 if active else 3};; esac\n'
        f"exit {rc}\n"
    )
    fake.chmod(0o755)
    root = tempfile.mkdtemp(prefix="eu")  # a unix socket path is capped at ~100 bytes
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    cfg = Config.from_env(
        {
            "HOME": str(home),
            "PATH": "/usr/bin:/bin",
            "CCT_TEST_MODE": "1",
            "CCT_SYSTEMCTL": str(fake),
            "XDG_CONFIG_HOME": str(tmp_path / "xdg"),
            "CCT_ROOT": root,
            "CCT_DIR": root,
            "USER": "tester",
            **env,
        }
    )
    orgs.add_org_file(cfg, "acme")
    return cfg


def _calls(tmp_path):
    f = tmp_path / "systemctl.log"
    return f.read_text().splitlines() if f.exists() else []


@pytest.fixture(autouse=True)
def human(monkeypatch):
    monkeypatch.setattr(isolation, "_not_human", lambda cfg: "")


def _unit(tmp_path, name):
    return tmp_path / "xdg" / "systemd" / "user" / name


def test_egu_01_unit_text_per_cell_is_a_serve_only_unix_unit(tmp_path):
    cfg = _cfg(tmp_path)
    org_text = eu.unit_text(cfg, "acme")
    assert eu.unit_name(cfg, "acme") == "cct-egress-acme.service"
    assert '"org" "egress-serve" "acme"\n' in org_text
    fleet_text = eu.unit_text(cfg, "acme", "abl")
    assert eu.unit_name(cfg, "acme", "abl") == "cct-egress-acme--abl.service"
    assert '"org" "egress-serve" "acme" "--fleet" "abl"' in fleet_text
    long_name = eu.unit_name(cfg, "acme", "Fleet With Spaces " + "x" * 80)
    assert long_name.startswith("cct-egress-acme--") and len(long_name) < 80  # hashed, safe
    assert " " not in long_name
    for text in (org_text, fleet_text):
        for bad in ("0.0.0.0", "::", "--bind", "ListenStream", "IPAddressDeny"):  # noqa: S104
            assert bad not in text.replace("AF_INET6", "")
        for want in (
            "Restart=on-failure",
            "RestartSec=2",
            "StartLimitBurst=5",
            "StartLimitIntervalSec=60",
            "Nice=5",
            "NoNewPrivileges=yes",
            "PrivateTmp=yes",
            "ProtectSystem=strict",
            f"ReadWritePaths={cfg.cct_dir}/egress {cfg.cct_dir}/egress-sock",
            "RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6",
            "WantedBy=default.target",
        ):
            assert want in text
        execs = [ln for ln in text.splitlines() if ln.startswith("ExecStart=")]
        assert len(execs) == 1 and '"org" "egress-serve"' in execs[0]
    assert f'Environment="CCT_DIR={cfg.cct_dir}"' in org_text


def test_egu_02_print_writes_nothing_and_is_the_default(tmp_path, capsys):
    cfg = _cfg(tmp_path)
    assert eu.command(cfg, ["acme"]) == 0
    out = capsys.readouterr().out
    assert "cct-egress-acme.service" in out and "egress-unit acme install" in out
    assert eu.command(cfg, ["acme", "print"], fleet="abl") == 0
    assert "egress-unit acme --fleet abl install" in capsys.readouterr().out
    assert not os.path.exists(_unit(tmp_path, "cct-egress-acme.service"))
    assert _calls(tmp_path) == []  # no systemctl at all


def test_egu_03_install_enable_disable_rm_call_exact_argvs(tmp_path, capsys):
    cfg = _cfg(tmp_path)
    name = "cct-egress-acme--abl.service"
    assert eu.command(cfg, ["acme", "install"], fleet="abl") == 0
    assert "wrote" in capsys.readouterr().out
    assert _unit(tmp_path, name).read_text() == eu.unit_text(cfg, "acme", "abl")
    assert eu.installed(cfg, "acme", "abl") and not eu.disabled(cfg, "acme", "abl")
    assert eu.command(cfg, ["acme", "enable"], fleet="abl") == 0
    assert eu.command(cfg, ["acme", "disable"], fleet="abl") == 0
    assert eu.disabled(cfg, "acme", "abl")  # the on-purpose flag
    assert eu.command(cfg, ["acme", "enable"], fleet="abl") == 0
    assert not eu.disabled(cfg, "acme", "abl")
    assert eu.command(cfg, ["acme", "rm"], fleet="abl") == 0
    assert not _unit(tmp_path, name).exists() and not eu.installed(cfg, "acme", "abl")
    assert _calls(tmp_path) == [
        "--user daemon-reload",
        f"--user enable --now {name}",
        f"--user disable --now {name}",
        f"--user enable --now {name}",
        f"--user disable --now {name}",
        "--user daemon-reload",
    ]


def test_egu_04_install_is_idempotent(tmp_path, capsys):
    cfg = _cfg(tmp_path)
    eu.command(cfg, ["acme", "install"])
    path = _unit(tmp_path, "cct-egress-acme.service")
    os.utime(path, (1, 1))
    capsys.readouterr()
    eu.command(cfg, ["acme", "install"])
    assert "unchanged" in capsys.readouterr().out
    assert os.stat(path).st_mtime == 1  # same text: not rewritten
    path.write_text("stale")
    eu.command(cfg, ["acme", "install"])
    assert path.read_text() == eu.unit_text(cfg, "acme")


def test_egu_05_an_agent_is_refused_but_print_and_status_work(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(isolation, "_not_human", lambda c: "under an agent pane")
    for verb in ("install", "enable", "disable", "rm"):
        with pytest.raises(CctError, match="only the human") as e:
            eu.command(cfg, ["acme", verb])
        assert e.value.exit_code == EXIT_BLOCKED
    assert not _unit(tmp_path, "cct-egress-acme.service").exists() and _calls(tmp_path) == []
    assert eu.command(cfg, ["acme", "print"]) == 0
    assert eu.command(cfg, ["acme", "status"]) == 0


def test_egu_06_usage_and_unknowns_and_verbs_need_a_unit(tmp_path):
    cfg = _cfg(tmp_path)
    for bad in ([], ["acme", "frobnicate"], ["acme", "print", "x"]):
        with pytest.raises(CctError, match="egress-unit"):
            eu.command(cfg, bad)
    with pytest.raises(CctError, match="no such org"):
        eu.command(cfg, ["nope", "print"])
    for verb in ("enable", "disable", "rm"):
        with pytest.raises(CctError, match="no unit for this cell yet"):
            eu.command(cfg, ["acme", verb])
    eu.command(cfg, ["acme", "install"])
    bad = _cfg(tmp_path, rc=1)  # systemctl fails
    with pytest.raises(CctError, match="daemon-reload"):
        eu.command(bad, ["acme", "install"])
    with pytest.raises(CctError, match="failed"):
        eu.command(bad, ["acme", "enable"])


def _short_up(cfg, org="acme", fleet=""):
    """A real broker on the cell's socket (loopback unix only, nothing resolves or connects)."""
    import threading

    srv = eb.Broker(eb.sock_path(cfg, org, fleet), cfg, org, fleet=fleet)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def test_egu_07_ensure_starts_the_unit_when_installed(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    eu.command(cfg, ["acme", "install"])
    spawned = []
    import cct.lifecycle as lc

    monkeypatch.setattr(lc, "_spawn_detached", lambda *a: spawned.append(a))
    made = []

    def fake_start(argv_cfg, verb, unit, *args):
        made.append((verb, unit))
        made.append(_short_up(cfg))

    monkeypatch.setattr(eu, "_systemctl", fake_start)
    eb.ensure(cfg, "acme")
    assert made[0] == ("start", "cct-egress-acme.service")
    assert spawned == []  # the unit, not a detached process
    made[1].shutdown()
    made[1].server_close()


def test_egu_08_start_runs_systemctl_and_gives_up_when_the_socket_stays_down(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    eu.command(cfg, ["acme", "install"])
    monkeypatch.setattr(eu.time, "sleep", lambda s: None)
    with pytest.raises(CctError, match="did not come up"):
        eb.ensure(cfg, "acme")
    assert _calls(tmp_path)[-1] == "--user start cct-egress-acme.service"
    srv = _short_up(cfg)
    try:
        eu.start(cfg, "acme")  # answers at once
    finally:
        srv.shutdown()
        srv.server_close()


def test_egu_09_ensure_refuses_a_cell_disabled_on_purpose_even_with_a_live_socket(
    tmp_path, monkeypatch
):
    cfg = _cfg(tmp_path)
    eu.command(cfg, ["acme", "install"])
    eu.command(cfg, ["acme", "disable"])
    import cct.lifecycle as lc

    spawned = []
    monkeypatch.setattr(lc, "_spawn_detached", lambda *a: spawned.append(a))
    srv = _short_up(cfg)  # a hand-started broker still answers: the launch is blocked anyway
    try:
        with pytest.raises(CctError, match=r"disabled.*launch blocked"):
            eb.ensure(cfg, "acme")
    finally:
        srv.shutdown()
        srv.server_close()
    assert spawned == []
    eu.command(cfg, ["acme", "enable"])
    eu.command(cfg, ["acme", "rm"])


def test_egu_10_no_unit_keeps_the_detached_path(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    import cct.lifecycle as lc

    seen = []
    monkeypatch.setattr(
        lc, "_spawn_detached", lambda argv, env: (seen.append(argv), _short_up(cfg))
    )
    eb.ensure(cfg, "acme")
    assert seen and seen[0][-3:] == ["org", "egress-serve", "acme"]
    assert _calls(tmp_path) == []


def test_egu_11_status_combines_unit_state_socket_log_proxy_and_linger(
    tmp_path, monkeypatch, capsys
):
    cfg = _cfg(tmp_path)
    eu.command(cfg, ["acme", "install"])
    eb.command(cfg, "set-net", ["acme", "allowlist", f"allow={proxyshared.addr_of(cfg)}"], False)
    srv = _short_up(cfg)
    # `status` connects and closes to see that the socket answers; the broker drops that empty
    # request without logging it, so the last decision stays the real one on any machine
    srv.log("ALLOW", "a.io:443", "-> 1.2.3.4")
    monkeypatch.setattr(eu, "LINGER_DIR", str(tmp_path))
    (tmp_path / "tester").write_text("")  # lingering on
    holder = socket.socket()
    holder.bind(("127.0.0.1", 0))  # a loopback listener stands in for the proxy
    host, port = holder.getsockname()
    cfg2 = Config.from_env({**cfg.env, "CCT_SANDBOX_PROXY": f"{host}:{port}"})
    eb.command(cfg2, "set-net", ["acme", "allowlist", f"allow={host}:{port}"], False)
    try:
        assert eu.command(cfg2, ["acme", "status"]) == 0
    finally:
        srv.shutdown()
        srv.server_close()
        holder.close()
    out = capsys.readouterr().out
    assert "unit: unit active" in out and "socket: answers" in out
    assert "only CONNECT" not in out
    (last,) = [ln for ln in out.splitlines() if "last decision: " in ln]
    assert last.endswith("ALLOW a.io:443 -> 1.2.3.4")
    assert f"proxy: {host}:{port} is taken (answers)" in out
    assert "WARNING" not in out


def test_egu_12_status_down_inactive_disabled_noproxy_nolinger_nolog(tmp_path, monkeypatch, capsys):
    cfg = _cfg(tmp_path, active=False)
    monkeypatch.setattr(eu, "LINGER_DIR", str(tmp_path / "nolinger"))
    assert eu.state(cfg, "acme") == "down"
    eu.command(cfg, ["acme", "install"])
    assert eu.state(cfg, "acme") == "unit inactive"
    eu.command(cfg, ["acme", "disable"])
    capsys.readouterr()
    assert eu.command(cfg, ["acme", "status"]) == 0
    out = capsys.readouterr().out
    assert "disabled on purpose" in out and "socket: DOWN" in out
    assert "(no decisions logged yet)" in out and "proxy:" not in out
    assert "WARNING: lingering is off" in out
    log = eb.log_path(cfg, "acme", "")
    os.makedirs(os.path.dirname(log), exist_ok=True)
    open(log, "w").close()  # an empty log reads the same
    assert eu._last_log(cfg, "acme", "") == "(no decisions logged yet)"
    # the proxy is on the allowlist but nothing listens there: DOWN
    free = socket.socket()
    free.bind(("127.0.0.1", 0))
    addr = f"127.0.0.1:{free.getsockname()[1]}"
    free.close()
    cfg3 = Config.from_env({**cfg.env, "CCT_SANDBOX_PROXY": addr})
    eb.command(cfg3, "set-net", ["acme", "allowlist", f"allow={addr}"], False)
    assert eu._proxy_line(cfg3, "acme", "") == f"proxy: {addr} DOWN"


def test_egu_13_a_detached_broker_reads_detached_and_show_lists_unit_cells(tmp_path):
    cfg = _cfg(tmp_path)
    assert eu.lines(cfg, "acme", ["abl"]) == []  # nothing installed: silent
    srv = _short_up(cfg)
    try:
        assert eu.state(cfg, "acme") == "detached"
    finally:
        srv.shutdown()
        srv.server_close()
    eu.command(cfg, ["acme", "install"])
    eu.command(cfg, ["acme", "install"], fleet="abl")
    assert eu.lines(cfg, "acme", ["abl", "other"]) == [
        "egress: unit active",
        "egress fleet abl: unit active",
    ]


def test_egu_14_dispatch_through_org_and_show_prints_the_row(tmp_path, capsys):
    cfg = _cfg(tmp_path)
    assert dbcli.cmd_org(cfg, ["egress-unit", "acme", "print"]) == 0
    assert dbcli.cmd_org(cfg, ["egress-unit", "acme", "install", "--fleet", "abl"]) == 0
    capsys.readouterr()
    assert dbcli.cmd_org(cfg, ["show", "acme"]) == 0
    assert "egress: unit active" not in capsys.readouterr().out  # only the fleet cell has a unit
    eu.command(cfg, ["acme", "install"])
    dbcli.cmd_org(cfg, ["show", "acme"])
    assert "  egress: unit active" in capsys.readouterr().out


def test_egu_15_provision_prints_the_install_line_as_comments_only(tmp_path):
    cfg = _cfg(tmp_path)
    cfg = Config.from_env({**cfg.env, "CCT_SANDBOX_ORGS": "acme"})
    steps = sandboxmodel.provision_steps(cfg, "acme", "cct-acme")
    title, cmd = next(s for s in steps if "egress broker" in s[0])
    assert "egress broker" in title and "not run here" in title
    assert all(ln.startswith("# cct org egress-unit acme ") for ln in cmd.splitlines())
    assert [ln.split()[-1] for ln in cmd.splitlines()] == ["print", "install", "enable"]
    fleet_cmd = sandboxmodel.provision_steps(cfg, "acme", "cct-acme", "abl")
    assert any("egress-unit acme --fleet abl install" in c for _, c in fleet_cmd)


def test_egu_16_log_rotates_by_size_compressed_and_keeps_every_old_file(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    log = eb.log_path(cfg, "acme", "")
    assert proxyshared.rotate(log) == ""  # no file yet
    srv = eb.Broker(eb.sock_path(cfg, "acme"), cfg, "acme")
    try:
        monkeypatch.setattr(proxyshared, "LOG_MAX", 60)
        for i in range(6):
            srv.log("ALLOW", f"h{i}.io:443", "-> 1.2.3.4 (allowlist)")
            monkeypatch.setattr(eb.time, "strftime", lambda fmt, i=i: f"2026-12-15T10:00:0{i}")
    finally:
        srv.server_close()
    names_ = sorted(os.listdir(os.path.dirname(log)))
    gz = [n for n in names_ if n.endswith(".gz")]
    assert gz and "acme.log" in names_  # compressed old files + a live log
    assert not [n for n in names_ if n.endswith("0") and ".log." in n and not n.endswith(".gz")]
    rows = []
    for n in names_:
        p = os.path.join(os.path.dirname(log), n)
        opener = gzip.open if n.endswith(".gz") else open
        with opener(p, "rt", encoding="utf-8") as fh:
            rows += fh.read().splitlines()
    assert len(rows) == 6  # nothing lost, nothing deleted
    assert proxyshared.rotate(log, limit=10**9) == ""  # under the limit: untouched


def test_egu_17_a_lost_rotation_race_just_appends(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    log = eb.log_path(cfg, "acme", "")
    os.makedirs(os.path.dirname(log))
    with open(log, "w") as fh:
        fh.write("x" * 100)

    def lost(src, dst):
        raise OSError("another broker rotated it first")

    monkeypatch.setattr(proxyshared.os, "rename", lost)
    assert proxyshared.rotate(log, limit=10) == ""
    assert os.path.getsize(log) == 100


# ---- disable and rm end whatever serves the cell (sweep 12-26, items 3 and 11) ------------------

SERVE = """
import functools, sys
from cct import egressbroker as eb
from cct.config import Config
import os
eb.watch = functools.partial(eb.watch, every=float(sys.argv[1]))
eb.serve(Config.from_env(dict(os.environ)), "acme")
"""


@pytest.fixture
def detached():
    """Start a real broker PROCESS of the throwaway cell, as `ensure` does without a unit."""
    procs = []

    def start(cfg, every=0.05):
        repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        env = {**cfg.env, "PYTHONPATH": repo}
        proc = subprocess.Popen([sys.executable, "-c", SERVE, str(every)], env=env)
        procs.append(proc)
        path = eb.sock_path(cfg, "acme")
        wait_for(lambda: eb._alive(path), desc="the detached broker to answer")
        return proc

    yield start
    for proc in procs:
        proc.kill()  # our own child, by its handle
        proc.wait()


@pytest.mark.parametrize("verb", ["disable", "rm"])
def test_egu_18_disable_and_rm_stop_a_detached_broker_and_its_open_tunnel(
    tmp_path, capsys, detached, verb
):
    cfg = _cfg(tmp_path, active=False)
    far = socket.create_server(("127.0.0.1", 0))
    lit = f"127.0.0.1:{far.getsockname()[1]}"
    eb.command(cfg, "set-net", ["acme", "full", f"allow={lit}"], False)
    proc = detached(cfg)
    eu.command(cfg, ["acme", "install"])
    c = socket.socket(socket.AF_UNIX)
    c.settimeout(10)
    c.connect(eb.sock_path(cfg, "acme"))
    c.sendall(f"CONNECT {lit} HTTP/1.1\r\n\r\n".encode())
    assert c.recv(100).startswith(b"HTTP/1.1 200")
    capsys.readouterr()
    assert eu.command(cfg, ["acme", verb]) == 0
    assert f"also stopped a broker outside the unit (pid {proc.pid})" in capsys.readouterr().out
    assert proc.wait(timeout=5) in (0, 1)  # it ended by itself: a kill reads negative
    assert c.recv(10) == b""  # and its tunnel with it
    c.close()
    far.close()
    assert not eb._alive(eb.sock_path(cfg, "acme"))


def test_egu_19_a_broker_that_does_not_end_is_an_error_and_systemctl_failing_stops_nothing_less(
    tmp_path, monkeypatch, detached
):
    cfg = _cfg(tmp_path)
    proc = detached(cfg, every=600)  # its watch never looks; started before the unit is installed
    eu.command(cfg, ["acme", "install"])
    monkeypatch.setattr(eb, "RETIRE_S", 0.1)
    with pytest.raises(CctError, match=rf"pid {proc.pid}\) is still running"):
        eu.command(cfg, ["acme", "disable"])
    assert eu.disabled(cfg, "acme") and not eb._alive(eb.sock_path(cfg, "acme"))
    monkeypatch.undo()
    monkeypatch.setattr(isolation, "_not_human", lambda c: "")
    for verb in ("enable", "rm"):  # a disabled cell, or one with a unit, takes no hand broker
        eu.command(cfg, ["acme", verb])
    second = detached(cfg)
    eu.command(cfg, ["acme", "install"])
    bad = _cfg(tmp_path, rc=1)  # no user systemd: the broker is stopped all the same
    bad = Config.from_env({**bad.env, "CCT_ROOT": cfg.cct_dir, "CCT_DIR": cfg.cct_dir})
    with pytest.raises(CctError, match="failed"):
        eu.command(bad, ["acme", "disable"])
    assert second.wait(timeout=5) in (0, 1)


def test_egu_20_retire_when_nobody_listens_or_it_ends_in_between(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    path = eb.sock_path(cfg, "acme")
    assert eb.retire(path) is None
    srv = _short_up(cfg)
    try:
        assert eb._listener(path) == os.getpid()  # the kernel names the listener

        def gone(pid):
            raise ProcessLookupError(pid)

        monkeypatch.setattr(eb.os, "pidfd_open", gone)
        assert eb.retire(path) == os.getpid()
    finally:
        srv.shutdown()
        srv.server_close()


def test_egu_20b_a_flooded_socket_is_not_nobody(tmp_path, monkeypatch):
    """A cell that fills the backlog must not make `disable` report a stopped broker."""
    cfg = _cfg(tmp_path)
    path = eb.sock_path(cfg, "acme")
    eb._prepare_path(path)
    busy = socket.socket(socket.AF_UNIX)
    busy.bind(path)
    busy.listen(0)
    flood = [socket.socket(socket.AF_UNIX) for _ in range(3)]
    for c in flood:
        c.setblocking(False)
        c.connect_ex(path)
    monkeypatch.setattr(eb, "RETIRE_S", 0.1)
    with pytest.raises(CctError, match="NOT confirmed"):
        eb.retire(path)
    assert not os.path.exists(path)  # what ends the broker happened all the same
    for c in (busy, *flood):
        c.close()


def test_egu_21_rm_keeps_a_disabled_cell_blocked_until_enable(tmp_path, monkeypatch, capsys):
    cfg = _cfg(tmp_path)
    import cct.lifecycle as lc

    spawned = []
    monkeypatch.setattr(
        lc, "_spawn_detached", lambda *a: (spawned.append(a), made.append(_short_up(cfg)))
    )
    made = []
    for verb in ("install", "disable", "rm"):
        eu.command(cfg, ["acme", verb])
    assert "stay blocked" in capsys.readouterr().out
    with pytest.raises(CctError, match=r"acme install`, then .*acme enable`.*launch blocked"):
        eb.ensure(cfg, "acme")
    assert spawned == []
    for verb in ("install", "enable", "rm"):
        eu.command(cfg, ["acme", verb])
    assert "stay blocked" not in capsys.readouterr().out
    eb.ensure(cfg, "acme")  # never disabled since: the detached path, as before
    assert len(spawned) == 1
    made[0].shutdown()
    made[0].server_close()


def test_egu_22_an_inactive_unit_takes_over_from_a_broker_that_answers(tmp_path):
    for active, want in ((True, 0), (False, 1)):
        cfg = _cfg(tmp_path, active=active)
        eu.command(cfg, ["acme", "install"])
        srv = _short_up(cfg)
        try:
            eb.ensure(cfg, "acme")
        finally:
            srv.shutdown()
            srv.server_close()
        assert _calls(tmp_path).count("--user start cct-egress-acme.service") == want


@pytest.mark.parametrize("bad", ["x\nExecStartPre=/bin/id", "x\r", "x\x7f"])
def test_egu_23_a_control_character_never_reaches_a_unit_file(tmp_path, bad):
    cfg = _cfg(tmp_path)
    with pytest.raises(CctError, match="control character"):
        eu.command(cfg, ["acme", "install"], fleet=bad)
    assert not (tmp_path / "xdg").exists()


@pytest.fixture
def serves(monkeypatch):
    """`egress-serve` binds its socket, then returns at once instead of serving."""
    ran = []
    monkeypatch.setattr(eb.exitguard.ExitGuard, "run", lambda self, stop: None)

    def arm():
        monkeypatch.setattr(eb.Broker, "serve_forever", lambda self: ran.append(self.fleet))
        return ran

    return arm


def test_egu_18_a_second_broker_never_takes_a_served_cell_over(tmp_path, serves):
    """`CCT_SETTINGS_FILE=<net full> cct org egress-serve <org>` would replace the cell's rules."""
    cfg = _cfg(tmp_path)
    planted = tmp_path / "mine.json"
    row = {"scope_kind": "org", "scope": "acme", "key": "net", "value": {"mode": "full"}}
    planted.write_text(json.dumps({"v": 1, "settings": [row]}))
    mine = Config.from_env({**cfg.env, "CCT_SETTINGS_FILE": str(planted)})
    assert eb.effective(mine, "acme")["mode"] == "full"
    srv = _short_up(cfg)
    ran = serves()
    path = eb.sock_path(cfg, "acme")
    before = os.stat(path).st_ino
    try:
        with pytest.raises(CctError, match="cell acme: a broker already serves it") as e:
            dbcli.cmd_org(mine, ["egress-serve", "acme"])
        assert e.value.exit_code == EXIT_BLOCKED
        assert os.stat(path).st_ino == before and eb._alive(path) and ran == []
    finally:
        srv.shutdown()
        srv.server_close()
    assert eb.serve(cfg, "acme") == 0 and ran == [""]  # the socket of a dead broker is no owner


def test_egu_19_a_cell_with_a_unit_is_served_by_that_unit_only(tmp_path, monkeypatch, serves):
    cfg = _cfg(tmp_path)
    ran = serves()
    group = tmp_path / "cgroup"
    monkeypatch.setattr(eu, "OWN_CGROUP", str(group))
    group.write_text("0::/user.slice/app.slice/cct-egress-acme--abl.service\n")
    assert not eu.inside(cfg, "acme", "abl")  # the name alone, with no unit installed
    eu.command(cfg, ["acme", "install"], "abl")
    assert eu.inside(cfg, "acme", "abl")
    group.write_text("0::/user.slice/app.slice/tmux-spawn.scope\n")
    with pytest.raises(CctError, match="cell acme/abl: only its unit cct-egress-acme--abl"):
        eb.serve(cfg, "acme", "abl")
    group.unlink()  # no cgroup to read: not the unit
    with pytest.raises(CctError, match="only its unit"):
        eb.serve(cfg, "acme", "abl")
    assert ran == []


def test_egu_20_the_unit_takes_over_from_a_detached_broker(tmp_path, monkeypatch, serves):
    cfg = _cfg(tmp_path)
    old = _short_up(cfg)
    ran = serves()
    eu.command(cfg, ["acme", "install"])
    group = tmp_path / "cgroup"
    group.write_text("0::/user.slice/app.slice/cct-egress-acme.service\n")
    monkeypatch.setattr(eu, "OWN_CGROUP", str(group))
    try:
        assert eb.serve(cfg, "acme") == 0 and ran == [""]
    finally:
        old.shutdown()
        old.server_close()


def test_egu_21_a_disabled_cell_gets_no_broker_by_hand(tmp_path, serves):
    cfg = _cfg(tmp_path)
    ran = serves()
    eu.command(cfg, ["acme", "install"])
    eu.command(cfg, ["acme", "disable"])
    with pytest.raises(CctError, match=r"egress is disabled.*egress-unit acme enable"):
        eb.serve(cfg, "acme")
    assert ran == []


def test_egu_22_a_broker_too_busy_to_answer_still_holds_its_cell():
    root = tempfile.mkdtemp(prefix="eu")
    path = os.path.join(root, "s")
    assert not eb._taken(path)  # nothing there
    with socket.socket(socket.AF_UNIX) as srv, socket.socket(socket.AF_UNIX) as first:
        srv.bind(path)
        assert not eb._taken(path)  # bound, nobody listens
        srv.listen(0)
        first.connect(path)  # the queue is full now
        assert eb._taken(path)
