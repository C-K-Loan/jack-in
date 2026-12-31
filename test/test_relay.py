"""`cct-relay` (cct/relay.py) and `cct org vpn-relay`: a fixed-target unix -> loopback relay.

A FAKE systemctl and a fake TCP server on 127.0.0.1 (an ephemeral port): no real unit, no
gluetun, no network beyond loopback."""

import os
import signal
import socket
import tempfile
import threading

import pytest

from cct import cellreport, dbcli, isolation, relay
from cct.config import Config
from cct.errors import EXIT_BLOCKED, CctError


def _cfg(tmp_path, rc=0, active=True, **env):
    log = tmp_path / "systemctl.log"
    fake = tmp_path / "fake-systemctl"
    fake.write_text(
        "#!/bin/sh\n"
        f'echo "$@" >> {log}\n'
        f'case "$*" in *is-active*) exit {0 if active else 3};; esac\n'
        f"exit {rc}\n"
    )
    fake.chmod(0o755)
    root = tempfile.mkdtemp(prefix="rl")  # a unix socket path is capped at ~100 bytes
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    return Config.from_env(
        {
            "HOME": str(home),
            "PATH": "/usr/bin:/bin",
            "CCT_TEST_MODE": "1",
            "CCT_SYSTEMCTL": str(fake),
            "XDG_CONFIG_HOME": str(tmp_path / "xdg"),
            "CCT_ROOT": root,
            "CCT_DIR": root,
            **env,
        }
    )


def _calls(tmp_path):
    f = tmp_path / "systemctl.log"
    return f.read_text().splitlines() if f.exists() else []


@pytest.fixture
def human(monkeypatch):
    monkeypatch.setattr(isolation, "_not_human", lambda cfg: "")


class Fake:
    """A TCP server on 127.0.0.1: records what it was sent, answers `reply`, then closes."""

    def __init__(self, reply=b"PONG"):
        self.srv = socket.socket()
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(8)
        self.port = self.srv.getsockname()[1]
        self.got = b""
        self.reply = reply
        self.conns = 0
        self.t = threading.Thread(target=self._run, daemon=True)
        self.t.start()

    def _run(self):
        while True:
            c, _ = self.srv.accept()  # daemon thread: dies with the process
            self.conns += 1
            with c:
                while True:
                    d = c.recv(4096)
                    if not d:
                        break
                    self.got += d
                    if self.reply and b"\n" in d:
                        c.sendall(self.reply)
                        break


def _run_relay(cfg, port, svc="vpn", host=relay.HOST):
    stop, ready = threading.Event(), threading.Event()
    out = {}
    t = threading.Thread(
        target=lambda: out.update(rc=relay.serve(cfg, svc, port, host, stop, ready)), daemon=True
    )
    t.start()
    assert ready.wait(5)
    return stop, t, out


def _client(cfg, svc="vpn"):
    s = socket.socket(socket.AF_UNIX)
    s.settimeout(5)
    s.connect(relay.sock_path(cfg, svc))
    return s


def test_rl_01_target_must_be_loopback_v4_literal(tmp_path, capsys):
    cfg = _cfg(tmp_path)
    for host, port in (
        ("0.0.0.0", 80),  # noqa: S104
        ("192.0.2.1", 80),
        ("::1", 80),
        ("localhost", 80),
        ("8.8.8.8", 53),
        ("127.0.0.1", 0),
        ("127.0.0.1", 70000),
    ):
        assert relay.check_target(host, port)
        assert relay.serve(cfg, "vpn", port, host) == 2
        assert not os.path.exists(relay.sock_path(cfg, "vpn"))  # refused BEFORE binding
    assert "refused to start" in capsys.readouterr().err
    assert relay.check_target("127.0.0.1", 8888) == ""
    assert relay.check_target("127.5.6.7", 1) == ""


def test_rl_02_bytes_both_ways_fixed_dial_clean_close(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    fake = Fake()
    dials = []
    real = socket.create_connection
    monkeypatch.setattr(
        socket,
        "create_connection",
        lambda addr, *a, **k: (dials.append(addr), real(addr, *a, **k))[1],
    )
    stop, t, out = _run_relay(cfg, fake.port)
    path = relay.sock_path(cfg, "vpn")
    assert oct(os.stat(path).st_mode & 0o777) == "0o600"
    assert oct(os.stat(os.path.dirname(path)).st_mode & 0o777) == "0o700"
    c = _client(cfg)
    # a crafted request that names another host cannot move the dial: the relay parses nothing
    c.sendall(b"CONNECT evil.example:443 HTTP/1.1\nHost: 169.254.169.254\n")
    assert c.recv(64) == b"PONG"  # server -> client
    assert c.recv(64) == b""  # the far close came back as a clean EOF
    c.close()
    assert fake.got.startswith(b"CONNECT evil.example:443")  # client -> server, verbatim
    assert dials == [("127.0.0.1", fake.port)]  # the ONLY dial of the whole run
    stop.set()
    t.join(5)
    assert out["rc"] == 0
    assert not os.path.exists(path)  # the socket is removed at shutdown


def test_rl_03_client_half_close_reaches_target_and_target_close_ends_client(tmp_path):
    cfg = _cfg(tmp_path)
    fake = Fake(reply=b"")  # never answers; closes when the client half-closes
    stop, t, _ = _run_relay(cfg, fake.port, "model")
    c = _client(cfg, "model")
    c.sendall(b"hello")
    c.shutdown(socket.SHUT_WR)  # EOF travels to the target, whose close travels back
    assert c.recv(64) == b""
    c.close()
    assert fake.got == b"hello"
    stop.set()
    t.join(5)


def test_rl_04_dead_target_closes_the_client(tmp_path):
    cfg = _cfg(tmp_path)
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    dead = s.getsockname()[1]
    s.close()  # nothing listens there now
    stop, t, _ = _run_relay(cfg, dead, "report")
    c = _client(cfg, "report")
    assert c.recv(64) == b""
    c.close()
    stop.set()
    t.join(5)


def test_rl_05_connection_cap_closes_the_extra_client(tmp_path, monkeypatch):
    monkeypatch.setattr(relay, "MAX_CONNS", 1)
    cfg = _cfg(tmp_path)
    fake = Fake(reply=b"")
    stop, t, _ = _run_relay(cfg, fake.port)
    first = _client(cfg)
    first.sendall(b"x")
    while not fake.conns:
        pass
    second = _client(cfg)
    assert second.recv(8) == b""  # over the cap: closed at once
    second.close()
    first.close()
    stop.set()
    t.join(5)


def test_rl_06_sigterm_stops_the_relay_and_stale_socket_is_replaced(tmp_path):
    cfg = _cfg(tmp_path)
    fake = Fake()
    os.makedirs(relay.relay_dir(cfg))
    open(relay.sock_path(cfg, "vpn"), "w").close()  # a stale file from a crash
    old = signal.getsignal(signal.SIGTERM)
    timer = threading.Timer(0.4, lambda: os.kill(os.getpid(), signal.SIGTERM))
    timer.start()
    try:
        assert relay.serve(cfg, "vpn", fake.port) == 0
    finally:
        signal.signal(signal.SIGTERM, old)
        timer.cancel()
    assert not os.path.exists(relay.sock_path(cfg, "vpn"))


def test_rl_07_serve_cli_validates_its_arguments(tmp_path, capsys):
    cfg = _cfg(tmp_path)
    for rest, port in (
        ([], "1"),
        (["bogus"], "1"),
        (["vpn"], ""),
        (["vpn", "x"], "1"),
        (["vpn"], "-1"),
    ):
        assert relay.serve_cli(cfg, rest, port) == 2
    assert "required" in capsys.readouterr().err
    assert relay.serve_cli(cfg, ["vpn"], "0") == 2  # port 0 is not a target
    assert dbcli.cmd_org(cfg, ["relay-serve", "vpn", "--port", "0"]) == 2


def test_rl_08_unit_text_golden(tmp_path):
    cfg = _cfg(tmp_path)
    text = relay.unit_text(cfg, "vpn", 8888)
    from cct.outboxtimer import _exe

    assert text == (
        "[Unit]\nDescription=cct fixed-target relay vpn (unix socket to 127.0.0.1:8888)\n"
        "StartLimitIntervalSec=60\nStartLimitBurst=5\n\n"
        f'[Service]\nType=simple\nEnvironment="CCT_DIR={cfg.cct_dir}"\n'
        f'ExecStart="{_exe(cfg)}" "org" "relay-serve" "vpn" "--port" "8888"\n'
        "Restart=on-failure\nRestartSec=2\nNice=5\n"
        "NoNewPrivileges=yes\nPrivateTmp=yes\nProtectSystem=strict\n"
        f"ReadWritePaths={cfg.cct_dir}/relay\n"
        "RestrictAddressFamilies=AF_UNIX AF_INET\n"
        "CapabilityBoundingSet=\nRestrictNamespaces=yes\nLockPersonality=yes\n"
        "ProtectKernelTunables=yes\nProtectKernelModules=yes\nProtectControlGroups=yes\n\n"
        "[Install]\nWantedBy=default.target\n"
    )
    for bad in ("0.0.0.0", "::", "--bind", "ListenStream", "ListenDatagram", "AF_INET6"):  # noqa: S104
        assert bad not in text
    assert relay.unit_name("vpn") == "cct-relay-vpn.service"
    pct = _cfg(tmp_path, CCT_DIR=tempfile.mkdtemp(prefix="r%"))
    doubled = pct.cct_dir.replace("%", "%%")
    assert f"\nReadWritePaths={doubled}/relay\n" in relay.unit_text(pct, "model", 1)


def test_rl_09_default_ports_per_service(tmp_path):
    cfg = _cfg(tmp_path)
    assert relay.default_port(cfg, "vpn") == 8888
    assert relay.default_port(cfg, "model") == 18793
    assert relay.default_port(cfg, "report") == cellreport.DEFAULT_PORT
    assert relay.default_port(_cfg(tmp_path, CCT_SANDBOX_PROXY="127.0.0.1:19000"), "model") == 19000


def test_rl_10_print_and_status_write_and_dial_nothing(tmp_path, capsys):
    cfg = _cfg(tmp_path)  # NOT human: print and status are open
    assert relay.command(cfg, []) == 0
    out = capsys.readouterr().out
    assert "cct-relay-vpn.service" in out and "relay-serve" in out and "127.0.0.1:8888" in out
    assert relay.command(cfg, ["print"], "report", "9000") == 0
    assert "127.0.0.1:9000" in capsys.readouterr().out
    assert relay.command(cfg, ["status"]) == 0
    out = capsys.readouterr().out
    assert "no unit" in out and "MISSING" in out and "fixed target 127.0.0.1:8888" in out
    assert _calls(tmp_path) == []
    assert not os.path.exists(relay.relay_dir(cfg))


def test_rl_11_human_only_verbs_refuse_an_agent(tmp_path, monkeypatch):
    monkeypatch.setattr(isolation, "_not_human", lambda cfg: "caller is agent x")
    cfg = _cfg(tmp_path)
    for verb in ("install", "enable", "disable", "rm"):
        with pytest.raises(CctError) as ei:
            relay.command(cfg, [verb])
        assert ei.value.exit_code == EXIT_BLOCKED
        assert "only the human" in str(ei.value)
    assert _calls(tmp_path) == []
    assert not os.path.exists(os.path.join(tmp_path, "xdg"))


def test_rl_12_install_enable_disable_rm_argvs(tmp_path, human, capsys):
    cfg = _cfg(tmp_path)
    with pytest.raises(CctError, match="no unit yet"):
        relay.command(cfg, ["enable"])
    assert relay.command(cfg, ["install"]) == 0
    unit = tmp_path / "xdg" / "systemd" / "user" / "cct-relay-vpn.service"
    assert unit.read_text() == relay.unit_text(cfg, "vpn", 8888)
    assert oct(os.stat(relay.relay_dir(cfg)).st_mode & 0o777) == "0o700"
    assert relay.command(cfg, ["enable"]) == 0
    assert relay.command(cfg, ["status"]) == 0
    assert "unit active" in capsys.readouterr().out
    assert relay.command(cfg, ["disable"]) == 0
    assert relay.command(cfg, ["rm"]) == 0
    assert not unit.exists()
    assert _calls(tmp_path) == [
        "--user daemon-reload",
        "--user enable cct-relay-vpn.service --now",
        "--user is-active --quiet cct-relay-vpn.service",
        "--user disable cct-relay-vpn.service --now",
        "--user disable cct-relay-vpn.service --now",
        "--user daemon-reload",
    ]


def test_rl_12b_install_never_takes_the_model_port_from_a_setting(tmp_path, human):
    cfg = _cfg(tmp_path, CCT_SANDBOX_PROXY="127.0.0.1:19000")
    with pytest.raises(CctError, match="--port 19000 install") as ei:
        relay.command(cfg, ["install"], "model")
    assert ei.value.exit_code == EXIT_BLOCKED
    unit = tmp_path / "xdg" / "systemd" / "user" / "cct-relay-model.service"
    assert not unit.exists() and _calls(tmp_path) == []
    assert relay.command(cfg, ["install"], "model", "19000") == 0  # the human named it
    assert "--port 19000" in unit.read_text().replace('"', "")
    assert relay.command(_cfg(tmp_path), ["install"], "model") == 0  # the shipped default


def test_rl_13_status_inactive_and_present_socket(tmp_path, human, capsys):
    cfg = _cfg(tmp_path, active=False)
    relay.command(cfg, ["install"])
    srv = socket.socket(socket.AF_UNIX)
    srv.bind(relay.sock_path(cfg, "vpn"))
    relay.command(cfg, ["status"])
    out = capsys.readouterr().out
    assert "unit inactive" in out and "socket: present" in out
    srv.close()


def test_rl_14_failing_systemctl_and_bad_arguments(tmp_path, human):
    cfg = _cfg(tmp_path, rc=1)
    with pytest.raises(CctError, match="failed"):
        relay.command(cfg, ["install"])
    for rest, svc, port in (
        (["bogus"], "", ""),
        (["print", "x"], "", ""),
        ([], "nope", ""),
        ([], "", "0"),
        ([], "", "x"),
        ([], "", "70000"),
    ):
        with pytest.raises(CctError, match="cct org"):
            relay.command(cfg, rest, svc, port)


def test_rl_15_cli_wiring(tmp_path, capsys):
    cfg = _cfg(tmp_path)
    assert dbcli.cmd_org(cfg, ["vpn-relay", "--service", "report", "--port", "9001", "print"]) == 0
    assert "127.0.0.1:9001" in capsys.readouterr().out
    assert "vpn-relay" in dbcli.ORG_USAGE
