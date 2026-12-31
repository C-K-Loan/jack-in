"""EXG: the exit guard (permission profiles S6): a fake gluetun control server, no network."""

import json
import os
import shutil
import socket
import socketserver
import tempfile
import threading
import time

import pytest

from cct import egressbroker as eb
from cct import egressunit, exitguard, orgs, relay
from cct import vpnupstream as vu
from cct.config import Config

KEY = "MARKER-ctl-api-key"
HOME, EXIT = "203.0.113.20", "185.213.154.66"
PUB = "93.184.216.34"
ENV = {"CCT_EGRESS_HOME_IP": HOME}


pytestmark = pytest.mark.usefixtures("no_ambient_secrets")


def _cfg(tmp_path, cct_dir=None):
    home = tmp_path / "h"
    home.mkdir(exist_ok=True)
    env = {"HOME": str(home), "PATH": "/usr/bin:/bin", "CCT_TEST_MODE": "1"}
    if cct_dir is not None:
        env["CCT_DIR"] = cct_dir
    cfg = Config.from_env(env)
    orgs.add_org_file(cfg, "acme")
    return cfg


class Ctl(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    """Fake gluetun control server behind the `ctl` relay socket."""

    daemon_threads = True

    def __init__(self, cfg):
        path = relay.sock_path(cfg, "ctl")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self.reply = (200, {"public_ip": EXIT, "region": "Germany"})
        self.heads = []
        self.hang = False
        super().__init__(path, _CtlHandler)
        threading.Thread(target=self.serve_forever, daemon=True).start()

    def stop(self):
        self.shutdown()
        self.server_close()


class _CtlHandler(socketserver.StreamRequestHandler):
    server: Ctl

    def handle(self):
        head = b""
        while not head.endswith(b"\r\n\r\n"):
            c = self.rfile.read(1)
            if not c:
                return
            head += c
        self.server.heads.append(head.decode())
        if self.server.hang:
            self.rfile.read(1)
            return
        code, doc = self.server.reply
        body = doc if isinstance(doc, bytes) else json.dumps(doc).encode()
        self.wfile.write(b"HTTP/1.1 %d X\r\nContent-Length: %d\r\n\r\n" % (code, len(body)) + body)


def _short_dir(request):
    """A short socket dir of its own: both servers here bind `<cct dir>/.../*.sock`, and a
    pytest tmp path (xdist worker + this file's long test names) blows past the ~108-byte
    AF_UNIX limit. Regular files stay under tmp_path."""
    path = tempfile.mkdtemp(prefix="exg", dir="/tmp")
    request.addfinalizer(lambda: shutil.rmtree(path, ignore_errors=True))
    return path


@pytest.fixture
def ctl(tmp_path, request):
    cfg = _cfg(tmp_path, cct_dir=_short_dir(request))
    srv = Ctl(cfg)
    yield cfg, srv
    srv.stop()


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def _guard(cfg, tmp_path, **kw):
    kw.setdefault("env", ENV)
    kw.setdefault("read_key", lambda name: KEY)
    kw.setdefault("clock", Clock())
    log = []
    g = exitguard.ExitGuard(cfg, str(tmp_path / "g.json"), emit=lambda *a: log.append(a), **kw)
    return g, log


def _state(tmp_path):
    return json.loads((tmp_path / "g.json").read_text())


# ---- the verdicts, against a real HTTP fake on the relay socket ----------------------------------


def test_exg_01_a_verified_exit_unfreezes_and_the_key_goes_only_to_the_control_route(ctl, tmp_path):
    cfg, srv = ctl
    g, log = _guard(cfg, tmp_path)
    g.check()
    why, home, exits = g.verdict()
    assert (why, home, exits) == ("", frozenset({HOME}), frozenset({EXIT}))
    head = srv.heads[-1]
    assert head.startswith("GET /v1/publicip/ip HTTP/1.1")
    assert f"X-Api-Key: {KEY}" in head
    assert log[-1] == ("GUARD", "exit", f"verified exit {EXIT} Germany")
    st = _state(tmp_path)
    assert st["verified"] is True and st["exit"] == EXIT and st["region"] == "Germany"
    assert KEY not in json.dumps(st) and HOME not in json.dumps(st)


def test_exg_02_an_error_answer_freezes_and_a_later_verified_pass_unfreezes(ctl, tmp_path):
    cfg, srv = ctl
    g, log = _guard(cfg, tmp_path)
    srv.reply = (500, {"error": "boom"})
    g.check()
    why, home, exits = g.verdict()
    assert "answered 500" in why and not home and not exits
    assert log[-1][2].startswith("FROZEN: control server answered 500")
    assert _state(tmp_path)["verified"] is False
    srv.reply = (200, {"public_ip": EXIT, "region": ""})
    g.check()
    assert g.verdict()[0] == ""
    assert log[-1] == ("GUARD", "exit", f"verified exit {EXIT}")  # no trailing blank region


def test_exg_03_a_401_freezes_without_echoing_the_key(ctl, tmp_path):
    cfg, srv = ctl
    srv.reply = (401, {"error": "unauthorized"})
    g, log = _guard(cfg, tmp_path)
    g.check()
    why = g.verdict()[0]
    assert "refused the API key (401)" in why
    assert KEY not in why and all(KEY not in x for row in log for x in row)
    assert KEY not in (tmp_path / "g.json").read_text()


def test_exg_04_exit_equal_to_the_home_ip_freezes(ctl, tmp_path):
    cfg, srv = ctl
    srv.reply = (200, {"public_ip": HOME, "region": "Home"})
    g, _log = _guard(cfg, tmp_path)
    g.check()
    assert "equals the home IP" in g.verdict()[0]


def test_exg_05_a_missing_key_freezes_and_the_server_is_never_asked(ctl, tmp_path):
    cfg, srv = ctl
    names = []
    g, log = _guard(cfg, tmp_path, read_key=lambda name: names.append(name) or "")
    g.check()
    assert "secret vpn_control_apikey not configured" in g.verdict()[0]
    assert names == ["vpn_control_apikey", "vpn_control_apikey"]
    assert srv.heads == []
    assert log[0][2].startswith(
        "FROZEN: secret vpn_control_apikey not configured: set CCT_SECRET_CMD"
    )


def test_exg_06_a_stale_verdict_is_rechecked_on_demand_and_freezes_if_that_fails(ctl, tmp_path):
    cfg, srv = ctl
    clock = Clock()
    g, _log = _guard(cfg, tmp_path, clock=clock)
    g.check()
    assert g.verdict()[0] == ""
    n = len(srv.heads)
    clock.t += exitguard.STALE_S - 1  # still fresh: no new request
    assert g.verdict()[0] == ""
    assert len(srv.heads) == n
    clock.t += 5  # stale: asked again right here
    assert g.verdict()[0] == ""
    assert len(srv.heads) == n + 1
    clock.t += exitguard.STALE_S + 1
    srv.reply = (500, {})
    assert "answered 500" in g.verdict()[0]  # stale AND the re-check fails: frozen


def test_exg_07_a_timeout_or_an_absent_relay_freezes(ctl, tmp_path, monkeypatch):
    cfg, srv = ctl
    monkeypatch.setattr(exitguard, "TIMEOUT_S", 0.3)
    srv.hang = True
    g, _log = _guard(cfg, tmp_path)
    g.check()
    assert "unreachable or timed out" in g.verdict()[0]
    srv.stop()
    os.unlink(relay.sock_path(cfg, "ctl"))
    g.check()
    assert "unreachable or timed out" in g.verdict()[0]
    srv.hang = False


def test_exg_08_the_check_cannot_run_without_a_valid_home_ip(ctl, tmp_path):
    cfg, srv = ctl
    for env, word in (({}, "not set"), ({"CCT_EGRESS_HOME_IP": "nope"}, "not an IP")):
        g, _log = _guard(cfg, tmp_path, env=env)
        g.check()
        assert word in g.verdict()[0]
    assert srv.heads == []
    g, _log = _guard(cfg, tmp_path, env={"CCT_EGRESS_HOME_IP": f" {HOME} , 2001:db8::1 "})
    g.check()
    assert g.verdict() == ("", frozenset({HOME, "2001:db8::1"}), frozenset({EXIT}))


def test_exg_09_judge_table():
    home = frozenset({HOME})
    j = exitguard.judge
    assert j(200, json.dumps({"public_ip": EXIT, "region": "A\x1bB"}).encode(), home) == (
        EXIT,
        "AB",
        "",
    )
    assert "not a public" in j(200, b'{"public_ip": "::1"}', home)[2]
    for body in (
        b"",
        b"[]",
        b"{}",
        b'{"public_ip": 5}',
        b'{"public_ip": ""}',
        b'{"public_ip": "x"}',
    ):
        assert "no exit IP" in j(200, body, home)[2]
    assert "not a public" in j(200, b'{"public_ip": "10.0.0.5"}', home)[2]
    assert "not a public" in j(200, b'{"public_ip": "127.0.0.1"}', home)[2]
    assert "equals the home" in j(200, b'{"public_ip": "203.0.113.20"}', home)[2]
    assert "answered 0" in j(0, b"", home)[2]
    assert "(403)" in j(403, b"", home)[2]


def test_exg_10_a_guard_that_blows_up_freezes_instead_of_crashing(ctl, tmp_path):
    cfg, _srv = ctl

    def boom(path, key):
        raise RuntimeError(KEY)

    g, log = _guard(cfg, tmp_path, fetch=boom)
    g.check()
    why = g.verdict()[0]
    assert why == "exit check failed unexpectedly" and KEY not in why
    assert KEY not in repr(log)


def test_exg_11_the_log_gets_one_row_per_change_not_one_per_pass(ctl, tmp_path):
    cfg, srv = ctl
    g, log = _guard(cfg, tmp_path)
    for _ in range(3):
        g.check()
    assert len(log) == 1
    srv.reply = (500, {})
    g.check()
    g.check()
    assert len(log) == 2


def test_exg_12_an_unwritable_state_file_never_breaks_the_check(ctl, tmp_path):
    cfg, _srv = ctl
    g = exitguard.ExitGuard(
        cfg, "/proc/nope/g.json", env=ENV, read_key=lambda n: KEY, clock=Clock()
    )
    g.check()  # no emit, no state file: still a verdict
    assert g.verdict()[0] == ""


def test_exg_13_the_loop_checks_only_while_active_and_stops(ctl, tmp_path, monkeypatch):
    cfg, srv = ctl
    active = [False]
    g, _log = _guard(cfg, tmp_path, active=lambda: active[0])
    stop = threading.Event()
    waits = []

    def wait(timeout):
        waits.append(timeout)
        if len(waits) == 1:
            active[0] = True
            return False
        return True

    monkeypatch.setattr(stop, "wait", wait)
    g.run(stop)  # pass 1 inactive (no request), pass 2 active (one request), then stop
    assert waits == [exitguard.EVERY_S, exitguard.EVERY_S]
    assert len(srv.heads) == 1


# ---- the state line in `egress-unit status` ------------------------------------------------------


def test_exg_14_describe_states(tmp_path):
    p = tmp_path / "s.json"
    assert "no verdict yet" in exitguard.describe(str(p))
    p.write_text("{not json")
    assert "no verdict yet" in exitguard.describe(str(p))

    def put(**kw):
        doc = {"verified": True, "why": "", "exit": EXIT, "region": "Germany", "at": 100.0}
        p.write_text(json.dumps({**doc, **kw}))

    put()
    assert exitguard.describe(str(p), wall=lambda: 130.0) == (
        f"exit guard: verified exit {EXIT} Germany (30s ago)"
    )
    put(verified=False, why="exit IP equals the home IP", exit="", region="")
    line = exitguard.describe(str(p), wall=lambda: 90.0)  # a clock step back: age floors at 0
    assert line == "exit guard: FROZEN, all web-vpn refused: exit IP equals the home IP (0s ago)"
    assert "STALE" in exitguard.describe(str(p), wall=lambda: 100.0 + 500)


def test_exg_15_egress_unit_status_shows_the_guard_for_web_vpn_cells_only(
    tmp_path, monkeypatch, capsys
):
    from cct import isolation

    cfg = _cfg(tmp_path)
    monkeypatch.setattr(isolation, "_not_human", lambda _cfg: "")
    monkeypatch.setattr(egressunit, "_linger_ok", lambda _cfg: True)
    egressunit._status(cfg, "acme", "")
    assert "exit guard" not in capsys.readouterr().out
    eb.command(cfg, "set-net", ["acme", "web-vpn"], False)
    egressunit._status(cfg, "acme", "")
    assert "exit guard: no verdict yet" in capsys.readouterr().out
    path = exitguard.state_path(cfg, "acme")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({"verified": False, "why": "x", "exit": "", "region": "", "at": 1.0}, fh)
    egressunit._status(cfg, "acme", "")
    assert "exit guard: STALE" in capsys.readouterr().out


# ---- the freeze reaches the broker's upstream, and the ctl relay exists --------------------------


class _Guard:
    def __init__(self, why="", home=frozenset({HOME}), exits=frozenset({EXIT})):
        self.out = (why, frozenset(), frozenset()) if why else ("", home, exits)

    def verdict(self):
        return self.out


def _open_with(cfg, guard, host=PUB):
    peer, ours = socket.socketpair()
    peer.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
    dials = []

    def connect(path):
        dials.append(path)
        return ours

    up = vu.Upstream(cfg, auth=vu.VpnAuth(read=lambda n: "pw"), connect=connect, check=lambda: "")
    up.guard = guard
    try:
        return up, dials, up.open(host, 443, [443])
    finally:
        peer.close()


def test_exg_16_frozen_means_503_for_everything_and_nothing_is_dialled(tmp_path):
    cfg = _cfg(tmp_path)
    up = vu.Upstream(cfg, check=lambda: "", connect=lambda p: pytest.fail("dialled"))
    up.guard = _Guard(why="exit IP equals the home IP")
    for host in (PUB, "example.com"):
        with pytest.raises(vu.UpstreamError) as exc:
            up.open(host, 443, [443])
        assert exc.value.code == 503 and exc.value.tag == "vpn-frozen"
        assert exc.value.why == "vpn exit not verified: exit IP equals the home IP"
    assert up.home_ips == frozenset() and up.exit_ips == frozenset()


def test_exg_17_verified_hands_the_ips_to_the_rules_and_the_target_goes_through(tmp_path):
    cfg = _cfg(tmp_path)
    up, dials, (ip, sock) = _open_with(cfg, _Guard())
    sock.close()
    assert ip == PUB and dials == [relay.sock_path(cfg, "vpn")]
    assert up.home_ips == frozenset({HOME}) and up.exit_ips == frozenset({EXIT})
    with pytest.raises(vu.UpstreamError) as exc:  # the exit IP itself is still never a target
        _open_with(cfg, _Guard(), host=EXIT)
    assert exc.value.code == 403


def test_exg_18_no_guard_attached_keeps_both_ips_empty_and_refuses(tmp_path):
    cfg = _cfg(tmp_path)
    up = vu.Upstream(cfg, check=lambda: "", connect=lambda p: pytest.fail("dialled"))
    with pytest.raises(vu.UpstreamError) as exc:
        up.open(PUB, 443, [443])
    assert "not known yet" in exc.value.why


def test_exg_19_serve_attaches_a_guard_that_only_runs_for_web_vpn_cells(
    tmp_path, request, monkeypatch
):
    cfg = _cfg(tmp_path, cct_dir=_short_dir(request))
    seen = {}

    def serve_forever(self):
        seen["guard"] = self.vpn.guard
        seen["active_before"] = self.vpn.guard._active()

    monkeypatch.setattr(eb.Broker, "serve_forever", serve_forever)
    assert eb.serve(cfg, "acme") == 0
    assert isinstance(seen["guard"], exitguard.ExitGuard) and seen["active_before"] is False
    assert seen["guard"]._state_file == exitguard.state_path(cfg, "acme")
    from cct import isolation

    monkeypatch.setattr(isolation, "_not_human", lambda _cfg: "")
    eb.command(cfg, "set-net", ["acme", "web-vpn"], False)
    assert eb.serve(cfg, "acme") == 0
    assert seen["active_before"] is True


def test_exg_20_the_ctl_relay_targets_gluetuns_control_port(tmp_path, capsys):
    cfg = _cfg(tmp_path)
    assert "ctl" in relay.SERVICES and relay.default_port(cfg, "ctl") == 8001
    assert relay.command(cfg, ["print"], service="ctl") == 0
    out = capsys.readouterr().out
    assert "cct-relay-ctl.service" in out and "127.0.0.1:8001" in out
    assert "0.0.0.0" not in out  # noqa: S104
    assert relay.check_target("127.0.0.1", relay.CTL_PORT) == ""


def test_exg_21_a_client_that_hangs_up_before_the_blank_line_is_ignored(ctl):
    cfg, srv = ctl
    c = socket.socket(socket.AF_UNIX)
    c.connect(relay.sock_path(cfg, "ctl"))
    c.sendall(b"GET /v1/publicip/ip HTTP/1.1\r\n")  # no blank line, then EOF
    c.close()
    time.sleep(0.2)  # the handler saw EOF and returned
    assert srv.heads == []


def test_exg_21_the_home_ip_written_as_ipv6_is_still_the_home_ip():
    """B14: `::ffff:a.b.c.d` is a.b.c.d, on either side of the comparison."""
    body = json.dumps({"public_ip": "::ffff:8.8.4.4"}).encode()
    for raw in ("8.8.4.4", "::ffff:8.8.4.4"):
        home, why = exitguard.home_of(raw)
        assert why == "" and "equals the home IP" in exitguard.judge(200, body, home)[2]
        plain = json.dumps({"public_ip": "8.8.4.4"}).encode()
        assert "equals the home IP" in exitguard.judge(200, plain, home)[2]
    assert exitguard.judge(200, body, frozenset({"1.1.1.1"})) == ("8.8.4.4", "", "")
