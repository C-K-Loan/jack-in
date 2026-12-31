"""EGR: the egress broker policy, setting and CONNECT proxy (no network: injected resolver)."""

import contextlib
import json
import os
import re
import socket
import threading
import time
from types import SimpleNamespace

import proptest_gens  # noqa: F401  (registers and loads the gate / deep profile)
import pytest
from conftest import wait_for
from hypothesis import example, given
from hypothesis import strategies as hst

from cct import dbcli, orgs, vpnrules
from cct import egressbroker as eb
from cct.config import Config
from cct.errors import CctError


def _cfg(tmp_path):
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    cfg = Config.from_env({"HOME": str(home), "PATH": "/usr/bin:/bin", "CCT_TEST_MODE": "1"})
    orgs.add_org_file(cfg, "acme")
    return cfg


def test_egr_01_default_is_none_and_the_setting_round_trips(tmp_path, capsys, human_caller):
    cfg = _cfg(tmp_path)
    assert eb.effective(cfg, "acme") == {"mode": "none", "allow": []}
    assert eb.command(cfg, "set-net", ["acme", "allowlist", "allow=API.Mistral.ai:443"], False) == 0
    assert eb.effective(cfg, "acme") == {"mode": "allowlist", "allow": ["api.mistral.ai:443"]}
    eb.command(cfg, "set-net", ["acme", "full"], False)  # a switch without allow= keeps the list
    assert eb.effective(cfg, "acme") == {"mode": "full", "allow": ["api.mistral.ai:443"]}
    eb.command(cfg, "set-net", ["acme", "full", "allow="], False)  # an empty allow= clears it
    assert eb.effective(cfg, "acme") == {"mode": "full", "allow": []}
    eb.command(cfg, "set-net", ["acme", "allowlist", "allow=a.io:443"], False)
    eb.command(cfg, "set-net", ["acme", "none"], False)
    capsys.readouterr()
    eb.command(cfg, "net", [], True)
    assert json.loads(capsys.readouterr().out)["orgs"][0]["mode"] == "none"
    eb.command(cfg, "net", ["acme"], False)
    assert "acme" in capsys.readouterr().out
    assert dbcli.cmd_org(cfg, ["net", "acme"]) == 0


def test_egr_02_bad_input_refuses(tmp_path):
    cfg = _cfg(tmp_path)
    usage = r"set-net: <org> none\|allowlist\|web-vpn\|full"
    for sub, rest, why in [
        ("set-net", ["acme"], usage),
        ("set-net", ["acme", "open"], usage),
        ("set-net", ["nope", "full"], "set-net: no such org 'nope'"),
        ("set-net", ["acme", "allowlist"], "allowlist needs allow=host:port"),
        ("set-net", ["acme", "allowlist", "allow=nohost"], "'nohost' is not host:port"),
        ("set-net", ["acme", "full", "x=1"], "the only options are allow="),
        ("net", ["nope"], "org net: no such org 'nope'"),
    ]:
        with pytest.raises(CctError, match=why):
            eb.command(cfg, sub, rest, False)
    for bad in ("a:0", "a:99999", ":443", "a b:443", "a:x"):
        with pytest.raises(CctError, match=re.escape(f"{bad!r} is not host:port")):
            eb.parse_allow(bad)


def test_egr_03_decide_none_allowlist_full():
    pub = ["93.184.216.34"]
    assert "off" in eb.decide({"mode": "none"}, "x.io", 443, pub)[1]
    al = {"mode": "allowlist", "allow": ["api.mistral.ai:443", "*.cdn.io:443"]}
    assert eb.decide(al, "api.mistral.ai", 443, pub) == (pub, "")
    assert eb.decide(al, "API.mistral.ai.", 443, pub) == (pub, "")
    assert eb.decide(al, "a.cdn.io", 443, pub)[0] == pub
    assert "not on the allowlist" in eb.decide(al, "api.mistral.ai", 80, pub)[1]
    assert "not on the allowlist" in eb.decide(al, "cdn.io", 443, pub)[1]
    assert "not on the allowlist" in eb.decide(al, "evil.com", 443, pub)[1]
    assert eb.decide({"mode": "full"}, "any.io", 8080, pub)[0] == pub
    assert "unknown" in eb.decide({"mode": "x"}, "a", 1, pub)[1]


def test_egr_04_private_space_is_refused_in_every_mode():
    full = {"mode": "full"}
    for bad in ("127.0.0.1", "10.1.2.3", "192.168.1.5", "172.16.0.9", "100.64.0.14",
                "169.254.1.1", "::1", "fd00::1", "fe80::1", "0." + "0.0.0", "224.0.0.1",
                "::ffff:10.0.0.1", "not-an-ip"):  # fmt: skip
        assert eb.decide(full, "name.io", 443, [bad])[0] == [], bad
    al = {"mode": "allowlist", "allow": ["host-b.local:22", "100.64.0.14:8765"]}
    assert eb.decide(al, "host-b.local", 22, ["100.64.0.9"])[0] == []  # a NAME never reaches a LAN
    # an IP LITERAL the human wrote may be private, and only that address
    assert eb.decide(al, "100.64.0.14", 8765, ["100.64.0.14"])[0] == ["100.64.0.14"]
    assert eb.decide(al, "100.64.0.14", 8765, ["10.0.0.1"])[0] == []
    mixed = eb.decide(full, "x.io", 443, ["10.0.0.1", "93.184.216.34"])[0]
    assert mixed == ["93.184.216.34"]  # a private answer is dropped, a public one stays


def _serve(tmp_path, cfg, resolve, connect, name="s"):
    path = str(tmp_path / f"{name}.sock")
    srv = eb.Broker(path, cfg, "acme", resolve, connect)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, path


def _ask(path, request):
    c = socket.socket(socket.AF_UNIX)
    c.connect(path)
    try:
        c.sendall(request)
    except (BrokenPipeError, ConnectionResetError):
        # a broker that refuses at once (full, 431) may close before the client's send lands: on a
        # unix socket that is EPIPE at sendall, but the answer it wrote first is still readable
        # (gate flake under load: egr_11, 'Broken pipe')
        pass
    return c


def test_egr_05_connect_is_decided_live_and_logged(tmp_path, human_caller):
    cfg = _cfg(tmp_path)
    up_a, up_b = socket.socketpair()

    def echo():
        while d := up_b.recv(100):
            up_b.sendall(b"echo:" + d)

    threading.Thread(target=echo, daemon=True).start()
    srv, path = _serve(tmp_path, cfg, lambda h, p: ["93.184.216.34"], lambda a, p: up_a)
    try:
        req = b"CONNECT api.mistral.ai:443 HTTP/1.1\r\nHost: x\r\n\r\n"
        c = _ask(path, req)
        assert b"403 cct-egress" in c.recv(500)
        eb.command(cfg, "set-net", ["acme", "allowlist", "allow=api.mistral.ai:443"], False)  # live
        c = _ask(path, req)
        head = c.recv(100)
        assert head.startswith(b"HTTP/1.1 200")
        c.sendall(b"hi")
        assert c.recv(100) == b"echo:hi"
        c.close()
        c = _ask(path, b"CONNECT evil.com:443 HTTP/1.1\r\n\r\n")
        assert b"not on the allowlist" in c.recv(500)
    finally:
        srv.shutdown()
        srv.server_close()
    log = (tmp_path / "home" / ".cct" / "egress" / "acme.log").read_text()
    assert "DENY api.mistral.ai:443 egress is off" in log
    assert "ALLOW api.mistral.ai:443 -> 93.184.216.34 (allowlist)" in log
    assert "DENY evil.com:443" in log


def test_egr_06_only_connect_and_wellformed_targets(tmp_path, human_caller):
    cfg = _cfg(tmp_path)
    eb.command(cfg, "set-net", ["acme", "full"], False)

    def boom(a, p):
        raise OSError("down")

    srv, path = _serve(tmp_path, cfg, lambda h, p: ["93.184.216.34"], boom)
    try:
        assert b"405" in _ask(path, b"GET http://x/ HTTP/1.1\r\n\r\n").recv(300)
        assert b"400" in _ask(path, b"CONNECT nope HTTP/1.1\r\n\r\n").recv(300)
        assert b"400" in _ask(path, b"CONNECT a:99999 HTTP/1.1\r\n\r\n").recv(300)
        assert b"502" in _ask(path, b"CONNECT a.io:443 HTTP/1.1\r\n\r\n").recv(300)
    finally:
        srv.shutdown()
        srv.server_close()
    srv2, path2 = _serve(tmp_path, cfg, lambda h, p: [], lambda a, p: None, "s2")
    try:
        out = _ask(path2, b"CONNECT a.io:443 HTTP/1.1\r\n\r\n").recv(300)
        assert b"403" in out and b"not a public address or name" in out  # the log says which
    finally:
        srv2.shutdown()
        srv2.server_close()


def test_egr_07_resolver_and_socket_helpers(tmp_path, monkeypatch):
    assert eb._resolve("203.0.113.5", 443) == ["203.0.113.5"]
    assert eb._resolve("localhost", 80)  # the real resolver answers for localhost

    def gone(*a, **k):
        raise socket.gaierror("nope")

    monkeypatch.setattr(eb.socket, "getaddrinfo", gone)
    assert eb._resolve("no-such-host.invalid", 443) == []
    monkeypatch.undo()
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    s = eb._connect("127.0.0.1", srv.getsockname()[1])
    s.close()
    srv.close()
    assert not eb._alive(str(tmp_path / "nothing.sock"))
    cfg = _cfg(tmp_path)
    assert eb.sock_path(cfg, "acme").endswith("/egress-sock/acme/proxy.sock")


def test_egr_08_ensure_is_a_noop_when_the_broker_answers_and_refuses_when_it_never_does(
    tmp_path, monkeypatch
):
    import tempfile

    cfg = _cfg(tmp_path)
    short = tempfile.mkdtemp(prefix="eg")  # a unix socket path is capped at ~100 bytes
    cfg = Config.from_env(
        {**cfg.env, "CCT_ROOT": short, "CCT_DIR": short, "HOME": str(tmp_path / "home")}
    )
    path = eb.sock_path(cfg, "acme")
    srv = eb.Broker(path, cfg, "acme")
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        eb.ensure(cfg, "acme")
    finally:
        srv.shutdown()
        srv.server_close()
    import cct.lifecycle as lc

    started = []
    envs = []
    monkeypatch.setattr(
        lc, "_spawn_detached", lambda argv, env: (started.append(argv), envs.append(env))
    )
    monkeypatch.setattr(eb.time, "sleep", lambda s: None)
    with pytest.raises(CctError, match="did not come up"):
        eb.ensure(cfg, "acme")
    assert started[0][-3:] == ["org", "egress-serve", "acme"]  # exactly <org>: no extra args
    assert envs[0]["CCT_DIR"] == cfg.cct_dir  # the pin travels in the env instead


def _short_cfg(tmp_path):
    import tempfile

    cfg = _cfg(tmp_path)
    root = tempfile.mkdtemp(prefix="eg")  # a unix socket path is capped at ~100 bytes
    return Config.from_env(
        {**cfg.env, "CCT_ROOT": root, "CCT_DIR": root, "HOME": str(tmp_path / "home")}
    )


def test_egr_09_another_orgs_setting_is_skipped_and_an_idle_pipe_ends(
    tmp_path, monkeypatch, human_caller
):
    cfg = _cfg(tmp_path)
    orgs.add_org_file(cfg, "other")
    eb.command(cfg, "set-net", ["other", "full"], False)
    assert eb.effective(cfg, "acme")["mode"] == "none"  # skips other's row
    eb.command(cfg, "set-net", ["acme", "full"], False)
    monkeypatch.setattr(eb, "IDLE_S", 0.0)  # the pipe's idle budget is spent at once
    up_a, _up_b = socket.socketpair()
    srv, path = _serve(tmp_path, cfg, lambda h, p: ["93.184.216.34"], lambda a, p: up_a)
    try:
        c = _ask(path, b"CONNECT a.io:443 HTTP/1.1\r\n\r\n")
        assert c.recv(100).startswith(b"HTTP/1.1 200")
        c.settimeout(5)
        assert c.recv(100) == b""  # then the broker hangs up
    finally:
        srv.shutdown()
        srv.server_close()


def _fill(up_b, stop):
    """The fake upstream: never reads until `stop` is set, then drains everything."""
    stop.wait(10)
    n = 0
    while d := up_b.recv(65536):
        n += len(d)
    return n


def test_egr_09b_a_slow_upstream_is_not_cut_by_the_connect_timeout(
    tmp_path, monkeypatch, human_caller
):
    cfg = _cfg(tmp_path)
    eb.command(cfg, "set-net", ["acme", "full"], False)
    monkeypatch.setattr(eb, "IDLE_S", 20.0)
    up_a, up_b = socket.socketpair()
    up_a.settimeout(0.2)  # what create_connection(timeout=...) leaves on the socket
    stop, got = threading.Event(), []
    t = threading.Thread(target=lambda: got.append(_fill(up_b, stop)), daemon=True)
    t.start()
    srv, path = _serve(tmp_path, cfg, lambda h, p: ["93.184.216.34"], lambda a, p: up_a)
    try:
        c = _ask(path, b"CONNECT a.io:443 HTTP/1.1\r\n\r\n")
        assert c.recv(100).startswith(b"HTTP/1.1 200")
        c.sendall(b"x" * 3_000_000)  # far over the socketpair buffers: the broker's send must wait
        threading.Timer(0.8, stop.set).start()  # the upstream drains after 4x the old timeout
        c.shutdown(socket.SHUT_WR)
        t.join(15)
        assert got == [3_000_000]
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.mark.parametrize("counted", [False, True])
def test_egr_09c_a_stalled_send_is_cut_and_logged(tmp_path, monkeypatch, human_caller, counted):
    cfg = _cfg(tmp_path)
    eb.command(
        cfg, "set-net", ["acme", *(["allowlist", "allow=a.io:443"] if counted else ["full"])], False
    )
    monkeypatch.setattr(eb, "IDLE_S", 0.6)
    up_a, up_b = socket.socketpair()  # up_b never reads
    srv, path = _serve(tmp_path, cfg, lambda h, p: ["93.184.216.34"], lambda a, p: up_a)
    try:
        c = _ask(path, b"CONNECT a.io:443 HTTP/1.1\r\n\r\n")
        assert c.recv(100).startswith(b"HTTP/1.1 200")
        c.settimeout(0.3)
        with contextlib.suppress(
            OSError
        ):  # the client may block or break: either way the cut is logged
            c.sendall(b"x" * 5_000_000)
        wait_for(lambda: "stalled" in open(eb.log_path(cfg, "acme")).read())
        assert " CUT " in open(eb.log_path(cfg, "acme")).read()
    finally:
        up_b.close()
        srv.shutdown()
        srv.server_close()


def test_egr_11b_the_whole_head_has_one_deadline_and_one_size(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(eb, "HEADER_S", 0.6)
    srv, path = _serve(tmp_path, cfg, lambda h, p: [], lambda a, p: None)
    try:
        drip = _ask(path, b"")
        drip.settimeout(5)
        t0 = time.monotonic()
        with contextlib.suppress(
            OSError
        ):  # one byte per 0.2 s: each read is in time, the head is not
            [  # a comprehension: the cut always ends it, a `for` would keep an untaken exit branch
                drip.sendall(bytes([ch])) or time.sleep(0.2)
                for ch in b"CONNECT a.b:443 HTTP/1.1\r\nX: " + b"1" * 40
            ]
        out = drip.recv(300)
        assert b"408 cct-egress" in out and time.monotonic() - t0 < 3
        assert " DENY " in open(eb.log_path(cfg, "acme")).read()
        line = b"X: " + b"a" * 16000 + b"\r\n"  # each line is fine; five of them are 80 KB
        big = _ask(path, b"CONNECT a.b:443 HTTP/1.1\r\n" + line * 5 + b"\r\n")
        big.settimeout(5)
        assert b"431 cct-egress" in big.recv(300)
        assert "request head larger than" in open(eb.log_path(cfg, "acme")).read()
        monkeypatch.setattr(eb, "HEADER_S", 0.0)  # the deadline is spent before the first read
        spent = _ask(path, b"CONNECT a.b:443 HTTP/1.1\r\n\r\n")
        spent.settimeout(5)
        assert b"408 cct-egress" in spent.recv(300)
    finally:
        srv.shutdown()
        srv.server_close()


def test_egr_10_ensure_returns_once_the_spawned_broker_answers_and_serve_runs(
    tmp_path, monkeypatch
):
    import cct.lifecycle as lc

    cfg = _short_cfg(tmp_path)
    made = []

    def fake_spawn(argv, env):
        srv = eb.Broker(eb.sock_path(cfg, "acme"), cfg, "acme")
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        made.append(srv)

    monkeypatch.setattr(lc, "_spawn_detached", fake_spawn)
    eb.ensure(cfg, "acme")
    assert len(made) == 1
    made[0].shutdown()
    made[0].server_close()
    monkeypatch.setattr(eb.Broker, "serve_forever", lambda self: None)
    assert eb.serve(cfg, "acme") == 0
    assert dbcli.cmd_org(cfg, ["egress-serve", "acme"]) == 0


def test_egr_11_the_broker_cannot_be_made_to_grow(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(eb, "MAX_CONN", 2)
    monkeypatch.setattr(
        eb, "HEADER_S", 0.6
    )  # wide enough that a loaded box still sees both slots held
    srv, path = _serve(tmp_path, cfg, lambda h, p: [], lambda a, p: None)
    held = []
    try:
        for _ in range(2):  # two clients that never finish their head hold both slots
            c = _ask(path, b"CONNECT a.b:443 HTTP/1.1\r\nX: 1\r\n")
            held.append(c)
        time.sleep(0.1)
        third = _ask(path, b"CONNECT a.b:443 HTTP/1.1\r\n\r\n")
        assert b"503 cct-egress" in third.recv(300)  # full: refused, not queued
        time.sleep(0.9)  # the deadline cuts the slow heads and frees the slots
        again = _ask(path, b"CONNECT a.b:443 HTTP/1.1\r\n\r\n")
        assert b"403 cct-egress" in again.recv(300)  # served normally (decided, not full)
        flood = _ask(path, b"CONNECT a.b:443 HTTP/1.1\r\n" + b"X: 1\r\n" * (eb.MAX_HEADERS + 5))
        assert b"431 cct-egress" in flood.recv(300)
    finally:
        for c in held:
            c.close()
        srv.shutdown()
        srv.server_close()


def test_egr_12_a_symlinked_or_foreign_socket_dir_is_refused_and_only_a_socket_is_replaced(
    tmp_path,
):
    cfg = _cfg(tmp_path)
    real = tmp_path / "elsewhere"
    real.mkdir()
    (tmp_path / ".cct-egress").symlink_to(real)  # what an agent in the org folder could do
    with pytest.raises(CctError, match="not a plain directory"):
        eb.Broker(str(tmp_path / ".cct-egress" / "proxy.sock"), cfg, "acme")
    assert list(real.iterdir()) == []  # nothing was bound or unlinked through it
    d = tmp_path / "ok"
    d.mkdir()
    (d / "proxy.sock").write_text("a plain file the agent planted")
    with pytest.raises(CctError, match="not a socket"):
        eb.Broker(str(d / "proxy.sock"), cfg, "acme")
    assert (d / "proxy.sock").read_text().startswith("a plain file")
    old = socket.socket(socket.AF_UNIX)
    old.bind(str(d / "s2.sock"))
    old.close()
    eb.Broker(str(d / "s2.sock"), cfg, "acme").server_close()  # a stale SOCKET is replaced


def test_egr_13_watch_stops_a_broker_whose_socket_was_deleted_or_replaced(tmp_path):
    cfg = _cfg(tmp_path)
    srv, path = _serve(tmp_path, cfg, lambda h, p: [], lambda a, p: None, name="w")
    ino = os.stat(path).st_ino
    done = threading.Event()
    threading.Thread(
        target=lambda: (eb.watch(srv, path, ino, 0.05), done.set()), daemon=True
    ).start()
    time.sleep(0.2)
    assert not done.is_set()  # same inode: keeps serving
    os.unlink(path)  # the agent deletes proxy.sock
    assert done.wait(3)
    srv.server_close()


@pytest.mark.parametrize("exc", [BrokenPipeError, ConnectionResetError])
def test_egr_11b_ask_survives_a_broker_that_closed_before_the_send_landed(monkeypatch, exc):
    """The helper behind the egr_11 flake fix, made deterministic: sendall raises EPIPE/ECONNRESET
    (the broker already refused and closed), and the answer it wrote first is still readable."""

    class Closed:
        def __init__(self, *a):
            pass

        def connect(self, path):
            pass

        def sendall(self, data):
            raise exc

        def recv(self, n):
            return b"HTTP/1.1 503 cct-egress full"

    monkeypatch.setattr(socket, "socket", Closed)
    assert b"503 cct-egress" in _ask("/nowhere", b"CONNECT a.b:443 HTTP/1.1\r\n\r\n").recv(300)


def _run_pipe(monkeypatch, idle, sends):
    """Drive `_Handler._pipe` on a fake clock: select() advances 5 s per call; `sends` = {t: bytes}.

    Returns (bytes that reached the upstream, clock when the pipe ended).
    """
    clock = [1000.0]
    client, down = socket.socketpair()
    up, far = socket.socketpair()
    pending = dict(sends)

    def fake_select(socks, _w, _x, _t):
        clock[0] += 5.0
        due = [t for t in pending if clock[0] - 1000.0 >= t]
        if not due:
            return [], [], []
        client.sendall(pending.pop(min(due)))
        return [down], [], []

    monkeypatch.setattr(eb.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(eb.select, "select", fake_select)
    h = eb._Handler.__new__(eb._Handler)
    h.request = down
    h._pipe(up, idle=idle)
    far.settimeout(5)
    got = b""
    while d := far.recv(100):  # the pipe closed `up`, so this ends on EOF
        got += d
    return got, clock[0] - 1000.0


def test_egr_14_idle_is_per_destination(tmp_path):
    cfg = _cfg(tmp_path)
    long_s = eb.idle_for(cfg, "127.0.0.1", 18796)
    assert long_s >= 5400.0 + 60.0  # boxproxy's INSTALL_TIMEOUT_S + a margin
    assert eb.idle_for(cfg, "127.0.0.1", 18797) == eb.IDLE_S  # same host, other port
    assert eb.idle_for(cfg, "api.mistral.ai", 443) == eb.IDLE_S
    assert eb.idle_for(cfg, "evil.com", 18796) == eb.IDLE_S  # same port, other host
    moved = Config.from_env({**cfg.env, "CCT_BOXPROXY_ADDR": "127.0.0.1:19999"})
    assert eb.idle_for(moved, "127.0.0.1", 19999) == long_s
    assert eb.idle_for(moved, "127.0.0.1", 18796) == eb.IDLE_S  # only the configured address


def test_egr_15_the_boxproxy_tunnel_survives_301s_idle_and_others_close_at_300s(monkeypatch):
    long_s = eb.idle_for(Config.from_env({"HOME": "/x", "PATH": "/usr/bin"}), "127.0.0.1", 18796)
    got, ended = _run_pipe(monkeypatch, long_s, {305: b"answer"})  # the install answer, > 5 min
    assert got == b"answer" and ended >= 305 + long_s - 5
    got, ended = _run_pipe(monkeypatch, eb.IDLE_S, {305: b"late"})  # any other tunnel
    assert got == b"" and 300 <= ended < 310  # cut at 300 s, the late bytes never pass


def test_egr_16_traffic_resets_the_deadline(monkeypatch):
    got, ended = _run_pipe(monkeypatch, eb.IDLE_S, {295: b"a", 590: b"b"})
    assert got == b"ab" and ended >= 590 + eb.IDLE_S - 5  # each byte re-arms the full budget


def test_egr_full_literal_exceptions_decide():
    full = {"mode": "full", "allow": ["127.0.0.1:18793", "intranet.corp:443", "bad", "::1:5"]}
    assert eb.decide(full, "127.0.0.1", 18793, ["127.0.0.1"]) == (["127.0.0.1"], "")
    assert eb.decide(full, "127.0.0.1", 8775, ["127.0.0.1"])[0] == []  # exact port only
    assert eb.decide(full, "127.0.0.2", 18793, ["127.0.0.2"])[0] == []  # exact IP only
    assert eb.decide(full, "localhost", 18793, ["127.0.0.1"])[0] == []  # a name never matches
    # a listed NAME never opens a private address, whatever it resolves to
    assert eb.decide(full, "intranet.corp", 443, ["10.0.0.5"])[0] == []
    # the literal exception does not let a name resolving to that IP through, nor a rebind
    assert eb.decide(full, "127.0.0.1", 18793, ["10.0.0.5"])[0] == []
    # public traffic is unchanged, listed or not
    pub = ["93.184.216.34"]
    assert eb.decide(full, "intranet.corp", 443, pub)[0] == pub
    assert eb.decide(full, "any.io", 443, pub)[0] == pub
    assert eb.exceptions(full) == ["127.0.0.1:18793"]
    assert eb.decide({"mode": "full"}, "127.0.0.1", 18793, ["127.0.0.1"])[0] == []


def test_egr_connect_and_close_is_a_probe_not_a_decision():
    """`_alive` (run by `cct org egress-unit status` and `ensure`) connects and closes.

    The broker used to log that as "DENY only CONNECT", so `status` could show its own probe as
    the cell's last decision (the egu_11 flake). It is answered with nothing, logged as nothing.
    """
    import types

    logged = []
    h = eb._Handler.__new__(eb._Handler)  # the handler alone: no socket, no thread, no timing
    h.request = types.SimpleNamespace(settimeout=lambda _t: None, recv=lambda *_a: b"")  # EOF
    h.server = types.SimpleNamespace(log=lambda *a: logged.append(a))
    h._handle()
    assert logged == []


def test_egr_full_set_net_validates_and_shows(tmp_path, capsys, human_caller):
    cfg = _cfg(tmp_path)
    for bad in ("localhost:18793", "192.0.2.0/24:443", "*.x.io:443", "127.0.0.1", "127.0.0.1:0"):
        why = "is not host:port" if bad.endswith(":0") else "in full mode allow="
        with pytest.raises(CctError, match=why):
            eb.command(cfg, "set-net", ["acme", "full", f"allow={bad}"], False)
    assert eb.effective(cfg, "acme")["mode"] == "none"
    eb.command(cfg, "set-net", ["acme", "full", "allow=127.0.0.1:18793"], False)
    assert eb.effective(cfg, "acme") == {"mode": "full", "allow": ["127.0.0.1:18793"]}
    capsys.readouterr()
    eb.command(cfg, "net", ["acme"], False)
    assert "full (private exceptions: 127.0.0.1:18793)" in capsys.readouterr().out
    eb.command(cfg, "net", [], True)
    assert json.loads(capsys.readouterr().out)["orgs"][0]["exceptions"] == ["127.0.0.1:18793"]
    eb.command(cfg, "set-net", ["acme", "full", "allow="], False)
    eb.command(cfg, "net", ["acme"], False)
    assert capsys.readouterr().out.split()[-1] == "full"


def test_egr_full_literal_audit_line(tmp_path, human_caller):
    cfg = _cfg(tmp_path)
    eb.command(cfg, "set-net", ["acme", "full", "allow=127.0.0.1:18793"], False)
    up_a, up_b = socket.socketpair()
    srv, path = _serve(tmp_path, cfg, lambda h, p: [h], lambda a, p: up_a)
    try:
        c = _ask(path, b"CONNECT 127.0.0.1:18793 HTTP/1.1\r\n\r\n")
        assert c.recv(100).startswith(b"HTTP/1.1 200")
        c.close()
        c = _ask(path, b"CONNECT 127.0.0.1:8775 HTTP/1.1\r\n\r\n")
        assert b"403 cct-egress" in c.recv(500)
    finally:
        srv.shutdown()
        srv.server_close()
        up_b.close()
    log = (tmp_path / "home" / ".cct" / "egress" / "acme.log").read_text()
    assert "ALLOW 127.0.0.1:18793 -> 127.0.0.1 (full) allowed-by-literal" in log
    assert "DENY 127.0.0.1:8775" in log


def test_egr_nw_an_agent_widening_a_non_cell_fleet_is_refused_and_audited(tmp_path, monkeypatch):
    """E2E SHOULD 3: full, then allowlist evil.example:443, on a fleet that is no cell yet."""
    from cct import isolation, settings
    from cct.errors import EXIT_BLOCKED

    cfg = _cfg(tmp_path)
    orgs.add_fleet(cfg, "acme", "lab")
    monkeypatch.setattr(isolation, "_not_human", lambda c: "an agent pane")
    for rest in (
        ["acme", "full"],
        ["acme", "allowlist", "allow=evil.example:443"],
        ["acme", "web-vpn"],
        ["acme", "full", "allow=192.0.2.10:8080"],
    ):
        with pytest.raises(CctError, match="only the human") as e:
            eb.command(cfg, "set-net", rest, False, "lab")
        assert e.value.exit_code == EXIT_BLOCKED
    assert settings.rows(cfg) == [] or all(r["key"] != "net" for r in settings.rows(cfg))
    assert eb.effective(cfg, "acme", "lab")["mode"] == "none"
    rows = [json.loads(x) for x in open(os.path.join(cfg.cct_dir, "isolation-audit.jsonl"))]
    assert [r["verdict"] for r in rows] == ["refused"] * 4
    assert rows[1]["scope"] == "acme/lab" and rows[1]["by"] == "agent" and rows[1]["loosens"]
    # the human may; the agent may then narrow it freely (no gate row for a plain narrowing)
    monkeypatch.setattr(isolation, "_not_human", lambda c: "")
    eb.command(cfg, "set-net", ["acme", "allowlist", "allow=a.io:443,b.io:443"], False, "lab")
    monkeypatch.setattr(isolation, "_not_human", lambda c: "an agent pane")
    n = len(open(os.path.join(cfg.cct_dir, "isolation-audit.jsonl")).readlines())
    eb.command(cfg, "set-net", ["acme", "allowlist", "allow=a.io:443"], False, "lab")
    eb.command(cfg, "set-net", ["acme", "none"], False, "lab")
    assert len(open(os.path.join(cfg.cct_dir, "isolation-audit.jsonl")).readlines()) == n
    assert eb.effective(cfg, "acme", "lab")["mode"] == "none"


def test_egr_nw_a_second_web_vpn_cell_is_refused_after_the_gate(tmp_path, monkeypatch):
    from cct import isolation

    cfg = _cfg(tmp_path)
    orgs.add_fleet(cfg, "acme", "one")
    orgs.add_fleet(cfg, "acme", "two")
    monkeypatch.setattr(isolation, "_not_human", lambda c: "")
    eb.command(cfg, "set-net", ["acme", "web-vpn"], False, "one")
    with pytest.raises(CctError, match="already the web-vpn cell"):
        eb.command(cfg, "set-net", ["acme", "web-vpn"], False, "two")


# ---- special address ranges and the home address ------------------------------------------------

SPECIAL = {
    "this-network": "0.0.0.8", "private-10": "10.0.0.1", "cgnat": "100.64.0.1",
    "loopback": "127.0.0.1", "link-local": "169.254.0.1", "private-172": "172.16.0.1",
    "protocol-assignments": "192.0.0.8", "6to4-relay": "192.88.99.1",
    "private-192": "192.168.0.1", "benchmark": "198.18.0.1", "doc-1": "192.0.2.1",
    "doc-2": "198.51.100.1", "doc-3": "203.0.113.1", "multicast": "224.0.0.1",
    "reserved": "240.0.0.1", "broadcast": "255.255.255.255",
    "v6-loopback": "::1", "v6-ula": "fd00::1", "v6-link-local": "fe80::1",
    "v6-mapped-private": "::ffff:10.0.0.1", "v6-mapped-public": "::ffff:93.184.216.34",
    "nat64-loopback": "64:ff9b::7f00:1", "v6-6to4": "2002:7f00:1::1",
    "v6-global": "2606:4700::1111",
}  # fmt: skip


@pytest.mark.parametrize("addr", list(SPECIAL.values()), ids=list(SPECIAL))
def test_egr_special_ranges_are_never_dialled(addr):
    for st in ({"mode": "full"}, {"mode": "allowlist", "allow": ["name.io:443"]}):
        assert eb.decide(st, "name.io", 443, [addr])[0] == []
        assert eb.decide(st, "name.io", 443, [addr, "93.184.216.34"])[0] == ["93.184.216.34"]


HOME_IP, PUB = "93.184.216.34", "93.184.216.35"


def test_egr_full_mode_never_dials_the_home_address():
    full = {"mode": "full"}
    home = f"{HOME_IP},2606:4700::1111"
    assert eb.decide(full, "me.example", 443, [HOME_IP], home) == (
        [], "me.example resolves to our own home address")  # fmt: skip
    assert eb.decide(full, HOME_IP, 443, [HOME_IP], home)[0] == []
    assert eb.decide(full, "me.example", 443, [HOME_IP, PUB], home)[0] == [PUB]
    assert "non-public" in eb.decide(full, "lan.example", 443, ["10.0.0.1"], home)[1]
    lit = {"mode": "full", "allow": [f"{HOME_IP}:443"]}  # the human wrote this very address
    assert eb.decide(lit, HOME_IP, 443, [HOME_IP], home)[0] == [HOME_IP]
    assert eb.decide(full, "me.example", 443, [HOME_IP], "")[0] == [HOME_IP]  # not set: unknown
    assert eb.decide(full, "me.example", 443, [PUB], "not-an-ip") == (
        [], "CCT_EGRESS_HOME_IP is not an IP address list")  # fmt: skip
    listed = {"mode": "allowlist", "allow": ["me.example:443"]}
    assert eb.decide(listed, "me.example", 443, [HOME_IP], home)[0] == [HOME_IP]


def test_egr_full_broker_reads_the_home_address_from_its_environment(tmp_path, human_caller):
    cfg = _cfg(tmp_path)
    eb.command(cfg, "set-net", ["acme", "full"], False)
    cfg.env["CCT_EGRESS_HOME_IP"] = HOME_IP
    dialled = []
    srv, path = _serve(tmp_path, cfg, lambda h, p: [HOME_IP], lambda a, p: dialled.append(a))
    try:
        c = _ask(path, b"CONNECT me.example:443 HTTP/1.1\r\n\r\n")
        assert b"403 cct-egress" in c.recv(500)
    finally:
        srv.shutdown()
        srv.server_close()
    assert dialled == []


# ---- the name is judged first, and only the judged name is used (sweep 12-26, item 1) -----------

WILD = {"mode": "allowlist", "allow": ["*.allowed.example:443", "exact.example:443"]}
BAD_NAMES = [
    "evil.example\x00.allowed.example", "93.184.216.34\x00.allowed.example",
    "evil.example\x01.allowed.example", "evil.example .allowed.example",
    "evil.example\x7f.allowed.example", "evil.example\xa0.allowed.example",
    "\u212a.allowed.example", "a..allowed.example", ".allowed.example", "a.allowed.example..",
    "-a.allowed.example", "x" * 64 + ".allowed.example", "a." * 130 + "allowed.example",
    "[::1]", "a_b.allowed.example", "",
]  # fmt: skip


@pytest.mark.parametrize("host", BAD_NAMES)
def test_egr_name_01_a_name_outside_the_grammar_is_refused_in_every_mode(host):
    for st in (WILD, {"mode": "full"}):
        assert eb.decide(st, host, 443, [PUB]) == ([], "not a plain host name")
    assert vpnrules.plain_host(host) == ""


def test_egr_name_02_one_trailing_dot_and_the_case_are_folded_once():
    assert vpnrules.plain_host("A.Allowed.Example.") == "a.allowed.example"
    assert eb.decide(WILD, "A.Allowed.Example.", 443, [PUB]) == ([PUB], "")
    assert eb.decide(WILD, "Exact.example.", 443, [PUB]) == ([PUB], "")


@given(
    raw=hst.one_of(
        hst.binary(max_size=40),
        hst.builds(
            lambda a, b, c: a + b + c,
            hst.sampled_from([b"evil.example", b"93.184.216.34", b"a", b""]),
            hst.binary(max_size=3),
            hst.sampled_from([b".allowed.example", b"exact.example", b"."]),
        ),
    )
)
@example(raw=b"93.184.216.34\x00.allowed.example")
@example(raw=b"a.allowed.example.")
@example(raw=b"exact.example")
def test_egr_name_03_whatever_the_bytes_an_allowed_name_is_what_c_would_look_up(raw):
    """Property: a name that passes has only grammar bytes, and what a C string of it names (the
    part before a NUL) is itself on the list."""
    host = raw.decode("latin-1")
    allowed = bool(eb.decide(WILD, host, 443, [PUB])[0])
    seen_by_c = host.split("\0")[0].lower().removesuffix(".")
    on_list = seen_by_c == "exact.example" or seen_by_c.endswith(".allowed.example")
    clean = re.fullmatch(r"[a-z0-9.-]+", seen_by_c) is not None
    assert not allowed or (on_list and clean and "\0" not in host)
    assert vpnrules.plain_host(host) in ("", seen_by_c)


def test_egr_name_04_the_broker_never_looks_up_or_dials_a_refused_name(tmp_path, human_caller):
    cfg = _cfg(tmp_path)
    eb.command(cfg, "set-net", ["acme", "allowlist", "allow=*.allowed.example:443"], False)
    asked, dialled = [], []

    def resolve(h, p):
        asked.append(h)
        return [PUB]

    def connect(a, p):
        dialled.append(a)
        raise OSError("no network in a test")

    srv, path = _serve(tmp_path, cfg, resolve, connect)
    try:
        for name in (
            b"93.184.216.34\x00.allowed.example",
            b"e\x1b[2Jvil.example",
            b"other.example",
        ):
            out = _ask(path, b"CONNECT " + name + b":443 HTTP/1.1\r\n\r\n").recv(500)
            assert out.startswith(b"HTTP/1.1 403"), name
        assert asked == dialled == []
        # superscript three: `isdigit` but no int
        assert b"400" in _ask(path, b"CONNECT a.io:44\xb3 HTTP/1.1\r\n\r\n").recv(300)
        assert b"502" in _ask(path, b"CONNECT A.Allowed.example.:443 HTTP/1.1\r\n\r\n").recv(300)
        assert (asked, dialled) == (["a.allowed.example"], [PUB])
        eb.command(cfg, "set-net", ["acme", "none"], False)
        assert b"egress is off" in _ask(path, b"CONNECT a.io:443 HTTP/1.1\r\n\r\n").recv(300)
        assert asked == ["a.allowed.example"]  # `none` asks the host's resolver nothing
    finally:
        srv.shutdown()
        srv.server_close()
    log = open(eb.log_path(cfg, "acme"), encoding="utf-8").read()
    assert "\0" not in log and "\x1b" not in log
    assert r"DENY 93.184.216.34\x00.allowed.example:443 not a plain host name" in log


def test_egr_name_05_ports_are_ascii_digits():
    with pytest.raises(CctError, match="host:port"):
        eb.parse_allow("h.io:44\xb3")
    with pytest.raises(CctError, match="comma list"):
        eb._ports_arg("44\xb3", {})


# ---- a policy change ends the tunnels it forbids (item 2) --------------------------------------


@pytest.fixture
def fast_policy(monkeypatch):
    """Open tunnels are judged at every turn of the pipe, and an idle pipe turns fast."""
    real = eb.select.select
    monkeypatch.setattr(eb, "POLICY_S", 0.0, raising=False)
    monkeypatch.setattr(
        eb, "select", SimpleNamespace(select=lambda r, w, x, t: real(r, w, x, 0.02))
    )


def _tunnel(tmp_path, cfg, target=b"a.io:443", ip=PUB):
    up, far = socket.socketpair()
    srv, path = _serve(tmp_path, cfg, lambda h, p: [ip], lambda a, p: up)
    c = _ask(path, b"CONNECT " + target + b" HTTP/1.1\r\n\r\n")
    c.settimeout(5)
    far.settimeout(5)
    assert c.recv(100).startswith(b"HTTP/1.1 200")
    return srv, c, far


def _passes(c, far):
    c.sendall(b"up")
    assert far.recv(10) == b"up"


@pytest.mark.parametrize(
    ("before", "after", "why"),
    [
        ("full", "none", "egress is off"),
        ("allowlist allow=a.io:443", "none", "egress is off"),
        ("full", "allowlist allow=b.io:443", "a.io:443 is not on the allowlist"),
        ("allowlist allow=*.io:443", "allowlist allow=b.io:443", "a.io:443 is not on"),
        ("full", "web-vpn", "a direct tunnel in a web-vpn cell"),
    ],
)
def test_egr_cut_01_a_setting_that_forbids_an_open_tunnel_ends_it(
    tmp_path, human_caller, fast_policy, before, after, why
):
    cfg = _cfg(tmp_path)
    eb.command(cfg, "set-net", ["acme", *before.split()], False)
    srv, c, far = _tunnel(tmp_path, cfg)
    try:
        _passes(c, far)
        eb.command(cfg, "set-net", ["acme", *after.split()], False)
        assert c.recv(10) == b"" and far.recv(10) == b""  # both ends hear the end
    finally:
        srv.shutdown()
        srv.server_close()
    log = open(eb.log_path(cfg, "acme"), encoding="utf-8").read()
    assert f"CUT a.io:443 setting changed: {why}" in log


def test_egr_cut_02_a_tunnel_the_new_setting_still_allows_goes_on(
    tmp_path, human_caller, fast_policy
):
    cfg = _cfg(tmp_path)
    eb.command(cfg, "set-net", ["acme", "full"], False)
    srv, c, far = _tunnel(tmp_path, cfg)
    try:
        eb.command(cfg, "set-net", ["acme", "allowlist", "allow=a.io:443"], False)
        for _ in range(3):
            time.sleep(0.05)
            _passes(c, far)
        c.close()
    finally:
        srv.shutdown()
        srv.server_close()


def test_egr_cut_03_a_removed_private_literal_ends_its_tunnel(tmp_path, human_caller, fast_policy):
    cfg = _cfg(tmp_path)
    eb.command(cfg, "set-net", ["acme", "full", "allow=127.0.0.1:18793"], False)
    srv, c, far = _tunnel(tmp_path, cfg, b"127.0.0.1:18793", "127.0.0.1")
    try:
        _passes(c, far)
        eb.command(cfg, "set-net", ["acme", "full", "allow="], False)
        assert c.recv(10) == b""
    finally:
        srv.shutdown()
        srv.server_close()


def test_egr_cut_04_what_a_relayed_tunnel_may_still_do(tmp_path, human_caller, monkeypatch):
    cfg = _cfg(tmp_path)
    h = eb._Handler.__new__(eb._Handler)
    h.server = SimpleNamespace(cfg=cfg, org="acme", fleet="")
    model = eb.relay.default_port(cfg, "model")
    lit = f"127.0.0.1:{model}"
    eb.command(cfg, "set-net", ["acme", "web-vpn", f"allow={lit}"], False)
    assert h._policy_why("a.io", 443, PUB, True) == ""
    assert h._policy_why("127.0.0.1", model, "127.0.0.1", True) == ""
    eb.command(cfg, "set-net", ["acme", "web-vpn", "allow=", "ports=80"], False)
    assert "port 443 is not allowed" in h._policy_why("a.io", 443, PUB, True)
    assert f"{lit} is not on" in h._policy_why("127.0.0.1", model, "127.0.0.1", True)
    eb.command(cfg, "set-net", ["acme", "none"], False)
    assert "egress is off" in h._policy_why("a.io", 443, PUB, True)

    def broken(*a):
        raise OSError("disk")

    monkeypatch.setattr(eb, "effective", broken)  # fail closed
    assert h._policy_why("a.io", 443, PUB, True) == (
        "setting changed: the setting cannot be read (OSError)"
    )


def test_egr_cut_05_a_busy_tunnel_is_judged_on_time_and_not_at_every_chunk(monkeypatch):
    """20 chunks, one a second, then the setting forbids it: asked every POLICY_S, then cut."""
    clock, asked = [1000.0], []
    client, down = socket.socketpair()
    up, far = socket.socketpair()

    def select_(socks, _w, _x, _t):
        clock[0] += 1.0
        client.sendall(b"x")
        return [down], [], []

    def still():
        asked.append(clock[0] - 1000.0)
        return "setting changed: off" if clock[0] >= 1020.0 else ""

    monkeypatch.setattr(eb.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(eb.select, "select", select_)
    logs = []
    h = eb._Handler.__new__(eb._Handler)
    h.request, h.server = down, SimpleNamespace(log=lambda *a: logs.append(a))
    h._pipe(up, target="a.io:443", still=still)
    assert asked == [0.0, 5.0, 10.0, 15.0, 20.0]
    assert logs == [("CUT", "a.io:443", "setting changed: off")]
    assert far.recv(100) == b"x" * 20


class _Peer:
    """A destination on a fake clock: takes `take` bytes per send, or (0) none until the timeout."""

    def __init__(self, clock, take=0):
        self.clock, self.take, self.got, self.wait = clock, take, b"", 0.0

    def settimeout(self, t):
        self.wait = t

    def send(self, data):
        self.clock[0] += self.wait
        if not self.take:
            raise TimeoutError
        self.got += bytes(data[: self.take])
        return min(self.take, len(data))

    def close(self):
        self.closed = True


def _stalled(monkeypatch, still, tk=None, take=0):
    """`_send` 10 bytes to a `_Peer`; returns (its answer, seconds it took, log rows, peer)."""
    clock, logs = [1000.0], []
    monkeypatch.setattr(eb.time, "monotonic", lambda: clock[0])
    h = eb._Handler.__new__(eb._Handler)
    h.server = SimpleNamespace(log=lambda *a: logs.append(a))
    peer = _Peer(clock, take)
    judge = h._judge(tk, "a.io:443", lambda: still(clock[0] - 1000.0))
    sent = h._send(peer, b"0123456789", tk, "a.io:443", eb.IDLE_S, judge)
    return sent, clock[0] - 1000.0, logs, peer


def test_egr_cut_06_a_stalled_peer_cannot_hold_a_forbidden_tunnel_open(monkeypatch):
    """Forbidden at 12 s, while the send waits: cut at the next question (15 s), not at `idle`."""
    off = "setting changed: off"
    cuts = []
    tk = SimpleNamespace(cut=cuts.append, expired=lambda: "")
    for t in (None, tk):
        got = _stalled(monkeypatch, lambda now: off if now >= 12 else "", t)
        assert got[:3] == (False, 15.0, [("CUT", "a.io:443", off)])
    assert cuts == [off]


def test_egr_cut_07_a_stalled_peer_of_an_allowed_tunnel_lives_until_idle(monkeypatch):
    sent, took, logs, _ = _stalled(monkeypatch, lambda now: "")
    assert (sent, took) == (False, eb.IDLE_S)
    assert logs == [("CUT", "a.io:443", "stalled: peer took no data for 300 s")]


def test_egr_cut_08_a_stalled_send_hears_the_end_of_the_hour(monkeypatch):
    tk = SimpleNamespace(host="a.io", port=443, expired=lambda: "tunnel: open for 1 h")
    sent, took, logs, _ = _stalled(monkeypatch, lambda now: "", tk)
    assert (sent, took) == (False, eb.POLICY_S)
    assert logs == [("CUT", "a.io:443", "tunnel: open for 1 h")]


def test_egr_cut_09_a_slow_peer_gets_every_byte_once_and_in_order(monkeypatch):
    sent, _, logs, peer = _stalled(monkeypatch, lambda now: "", take=3)
    assert (sent, logs, peer.got) == (True, [], b"0123456789")
    assert peer.wait == eb.IDLE_S  # the slice's short timeout does not stay on the socket


def _plain_head(monkeypatch, still):
    """web-vpn plain http to a `_Peer` that stalls; returns (seconds, log rows, sends, peer)."""
    clock, logs, sends = [1000.0], [], []
    monkeypatch.setattr(eb.time, "monotonic", lambda: clock[0])
    up = _Peer(clock)
    stall = up.send
    up.send = lambda data: sends.append(bytes(data)) or stall(data)
    h = eb._Handler.__new__(eb._Handler)
    h.server = SimpleNamespace(
        log=lambda *a: logs.append(a), vpn=SimpleNamespace(open=lambda *a: (PUB, up))
    )
    h.plain = SimpleNamespace(head=b"GET / HTTP/1.1", method="GET", upgrade=False)
    h._local_relay = lambda *a: ""
    h._policy_why = lambda *a: still(clock[0] - 1000.0)
    tk = SimpleNamespace(charge=lambda n, out: "", cut=lambda why: why, expired=lambda: "")
    h._route_vpn("a.io", 80, [80], tk)
    return clock[0] - 1000.0, logs, sends, up


def test_egr_cut_10_the_first_head_of_a_plain_request_is_judged_too(monkeypatch):
    """The rewritten head goes out before the pipe, by the same rule: a stall does not hide it."""
    off = "setting changed: off"
    took, logs, sends, up = _plain_head(monkeypatch, lambda now: off if now >= 3 else "")
    assert logs[-1] == ("CUT", "a.io:80", off)
    assert (took, len(sends)) == (eb.POLICY_S, 1) and up.closed


def test_egr_cut_12_no_head_leaves_when_the_setting_changed_during_the_dial(monkeypatch):
    off = "setting changed: off"
    took, logs, sends, up = _plain_head(monkeypatch, lambda now: off)
    assert logs[-1] == ("CUT", "a.io:80", off)
    assert (took, sends) == (0.0, []) and up.closed


def test_egr_cut_11_set_net_none_ends_a_real_stalled_tunnel(tmp_path, human_caller, monkeypatch):
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(eb, "POLICY_S", 0.1)
    eb.command(cfg, "set-net", ["acme", "full"], False)
    srv, c, far = _tunnel(tmp_path, cfg)  # `far` never reads
    try:
        c.settimeout(0.5)
        with pytest.raises(TimeoutError):  # every buffer is full: the broker's send waits
            c.sendall(b"x" * 5_000_000)
        eb.command(cfg, "set-net", ["acme", "none"], False)
        log = eb.log_path(cfg, "acme")
        wait_for(lambda: "CUT a.io:443 setting changed" in open(log, encoding="utf-8").read())
    finally:
        srv.shutdown()
        srv.server_close()


# ---- what a refusal costs and tells (items 4, 5, 9) ---------------------------------------------


def test_egr_flood_past_the_cap_refusals_are_counted_not_listed(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(eb, "REFUSE_ROWS", 3)
    clock = [1000.0]
    monkeypatch.setattr(eb.time, "monotonic", lambda: clock[0])
    srv = eb.Broker(str(tmp_path / "f.sock"), cfg, "acme")
    try:
        for n in range(10):
            srv.log("DENY", f"h{n}.io:443", "no")
            srv.req_log({"verdict": "DENY", "n": n})
        srv.log("ALLOW", "ok.io:443", "-> x")  # never left out
        srv.req_log({"verdict": "ALLOW"})
        clock[0] += 61.0
        srv.log("DENY", "later.io:443", "no")
        srv.req_log({"verdict": "DENY", "n": 99})
    finally:
        srv.server_close()
    rows = [r.split(" ", 1)[1] for r in open(eb.log_path(cfg, "acme")).read().splitlines()]
    assert rows == [
        "DENY h0.io:443 no", "DENY h1.io:443 no", "DENY h2.io:443 no", "ALLOW ok.io:443 -> x",
        "DENY - 7 more refusals in a minute, not listed", "DENY later.io:443 no",
    ]  # fmt: skip
    reqs = [json.loads(r) for r in open(eb.req_path(cfg, "acme")).read().splitlines()]
    assert [r.get("n") for r in reqs] == [0, 1, 2, None, 99]


def test_egr_quiet_the_cell_cannot_tell_an_internal_name_from_no_name(tmp_path, human_caller):
    cfg = _cfg(tmp_path)
    eb.command(cfg, "set-net", ["acme", "full"], False)
    known = {"nas.lan": ["100.64.0.1"]}
    srv, path = _serve(tmp_path, cfg, lambda h, p: known.get(h, []), lambda a, p: None)
    try:
        there = _ask(path, b"CONNECT nas.lan:443 HTTP/1.1\r\n\r\n").recv(500)
        gone = _ask(path, b"CONNECT foo.lan:443 HTTP/1.1\r\n\r\n").recv(500)
    finally:
        srv.shutdown()
        srv.server_close()
    assert there == gone and b"not a public address or name" in there
    log = open(eb.log_path(cfg, "acme"), encoding="utf-8").read()
    assert "nas.lan resolves to a non-public" in log and "foo.lan does not resolve" in log


def test_egr_a_wildcard_entry_never_dials_the_home_address():
    st = {"mode": "allowlist", "allow": ["*.example:443", "me.example:443"]}
    assert eb.decide(st, "x.example", 443, [HOME_IP], HOME_IP) == (
        [], "x.example resolves to our own home address")  # fmt: skip
    assert eb.decide(st, "x.example", 443, [HOME_IP, PUB], HOME_IP)[0] == [PUB]
    assert eb.decide(st, "me.example", 443, [HOME_IP], HOME_IP)[0] == [HOME_IP]  # written by name
    assert "not an IP address list" in eb.decide(st, "x.example", 443, [PUB], "junk")[1]


def test_egr_target_why_is_decides_first_half():
    st = {"mode": "allowlist", "allow": ["*.example:443", "me.example:443"]}
    for host, home in (("x.example", ""), ("y.io", ""), ("e\0.example", ""), ("x.example", "junk"),
                       ("me.example", "junk")):  # fmt: skip
        assert eb.target_why(st, host, 443, home) == eb.decide(st, host, 443, [PUB], home)[1]
    assert "not an IP address list" in eb.target_why(st, "x.example", 443, "junk")
    assert eb.target_why(st, "me.example", 443, "junk") == ""
