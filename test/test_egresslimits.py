"""ELM: the limits and the request log wired into the broker (S7; fake upstreams, no network)."""

import contextlib
import glob
import gzip
import json
import os
import socket
import tempfile
import threading
import time

import pytest

from cct import egressbroker as eb
from cct import isolation, orgs, proxyshared, settings
from cct import netlimits as nl
from cct.config import Config

BIG = {"rate": 60, "hostrate": 20, "conns": 16, "down": 2 << 30, "up": 200 << 20}


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    root = tempfile.mkdtemp(prefix="el")  # a unix socket path is capped at ~100 bytes
    c = Config.from_env({"HOME": str(tmp_path), "PATH": "/usr/bin:/bin", "CCT_TEST_MODE": "1",
                         "CCT_ROOT": root, "CCT_DIR": root})  # fmt: skip
    orgs.add_org_file(c, "acme")
    monkeypatch.setattr(isolation, "_not_human", lambda _cfg: "")
    return c


def _lim(monkeypatch, **kw):
    monkeypatch.setattr(eb, "limits_of", lambda *a: {**BIG, **kw})


def _rig(cfg, mode="allowlist allow=a.io:443,b.io:443,c.io:80", up=None, vpn=None):
    eb.command(cfg, "set-net", ["acme", *mode.split()], False)
    path = tempfile.mkdtemp(prefix="el") + "/p.sock"
    dialled = []

    def connect(a, p):
        dialled.append(a)
        return up()

    srv = eb.Broker(path, cfg, "acme", lambda h, p: ["93.184.216.34"], connect, vpn=vpn)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, path, dialled


def _ask(path, target="a.io:443"):
    c = socket.socket(socket.AF_UNIX)
    c.settimeout(5)
    c.connect(path)
    c.sendall(f"CONNECT {target} HTTP/1.1\r\n\r\n".encode())
    return c


def _req(cfg):
    return eb.req_path(cfg, "acme")


def _lines(cfg, want=1):
    """The request log once it has `want` lines (a ticket closes just after the client sees EOF)."""
    for _ in range(500):
        try:
            rows = [json.loads(x) for x in open(_req(cfg)).read().splitlines()]
        except OSError:
            rows = []
        if len(rows) >= want:
            return rows
        time.sleep(0.01)
    raise AssertionError(f"request log has {len(rows)} lines, wanted {want}")


def _until(pred):
    for _ in range(500):
        if pred():
            return
        time.sleep(0.01)
    raise AssertionError("the condition never held")


def _stop(srv):
    srv.shutdown()
    srv.server_close()


def _echo():
    a, b = socket.socketpair()

    def run():
        while d := b.recv(65536):
            b.sendall(d)

    threading.Thread(target=run, daemon=True).start()
    return a


def test_elm_01_rate_limit_answers_429_with_retry_after_and_logs_it(cfg, monkeypatch):
    _lim(monkeypatch, rate=2, hostrate=100)
    srv, path, dialled = _rig(cfg, up=_echo)
    try:
        for _ in range(2):
            c = _ask(path)
            assert c.recv(100).startswith(b"HTTP/1.1 200")
            c.close()
        c = _ask(path)
        head = c.recv(500)
        assert head.startswith(b"HTTP/1.1 429 cct-egress\r\nRetry-After: ")
        assert b"rate: more than 2/min for the cell" in head
        assert len(dialled) == 2  # the refused one never dialled
    finally:
        _stop(srv)
    assert "DENY a.io:443 rate: more than 2/min" in open(eb.log_path(cfg, "acme")).read()
    rows = _lines(cfg, 3)
    assert [r["verdict"] for r in rows].count("DENY") == 1
    assert [r["verdict"] for r in rows].count("ALLOW") == 2


def test_elm_02_hostrate_and_conns(cfg, monkeypatch):
    _lim(monkeypatch, hostrate=1, conns=1)
    srv, path, _ = _rig(cfg, up=_echo)
    try:
        first = _ask(path, "a.io:443")
        assert first.recv(100).startswith(b"HTTP/1.1 200")
        full = _ask(path, "b.io:443")  # another site, but the one tunnel slot is taken
        assert full.recv(500).startswith(b"HTTP/1.1 503 cct-egress")
        first.close()
        _until(lambda: srv.limits.live() == 0)  # the slot frees when the tunnel ends
        again = _ask(path, "a.io:443")  # the same site inside the minute
        assert b"429 cct-egress\r\nRetry-After: " in again.recv(500)
        assert b"hostrate: more than 1/min for a.io" in open(eb.log_path(cfg, "acme"), "rb").read()
        other = _ask(path, "b.io:443")
        assert other.recv(100).startswith(b"HTTP/1.1 200")
        other.close()
    finally:
        _stop(srv)


def test_elm_03_a_tunnel_is_cut_mid_pipe_when_the_day_budget_is_crossed(cfg, monkeypatch):
    _lim(monkeypatch, down=50, up=1000)
    a, b = socket.socketpair()
    srv, path, _ = _rig(cfg, up=lambda: a)
    try:
        c = _ask(path)
        assert c.recv(100).startswith(b"HTTP/1.1 200")
        b.sendall(b"x" * 40)  # under the budget: forwarded
        assert c.recv(100) == b"x" * 40
        b.sendall(b"y" * 40)  # 80 > 50: cut BEFORE the bytes are forwarded
        assert c.recv(100) == b""
        (rec, *_) = _lines(cfg)
    finally:
        _stop(srv)
    assert (rec["verdict"], rec["bytes_down"], rec["bytes_up"]) == ("CUT", 80, 0)
    assert rec["why"].startswith("down: daily budget of 50 bytes")
    assert "CUT a.io:443 down: " in open(eb.log_path(cfg, "acme")).read()
    got = json.load(open(eb.budget_path(cfg, "acme")))  # persisted: a restart keeps it
    assert got["down"] == 80
    _lim(monkeypatch, down=50, up=1000)
    srv2, path2, dialled = _rig(cfg, up=_echo)  # a fresh broker reads the file
    try:
        assert b"429 cct-egress" in _ask(path2).recv(500)
        assert dialled == []
    finally:
        _stop(srv2)


def test_elm_04_upload_budget_cuts_too(cfg, monkeypatch):
    _lim(monkeypatch, up=10)
    srv, path, _ = _rig(cfg, up=_echo)
    try:
        c = _ask(path)
        assert c.recv(100).startswith(b"HTTP/1.1 200")
        c.sendall(b"z" * 11)
        assert c.recv(100) == b""
        assert _lines(cfg)[0]["why"].startswith("up: daily budget of 10 bytes")
    finally:
        _stop(srv)


def test_elm_05_idle_and_lifetime_cut_and_are_logged(cfg, monkeypatch):
    _lim(monkeypatch)
    monkeypatch.setattr(eb, "IDLE_S", 0.0)
    srv, path, _ = _rig(cfg, up=_echo)
    try:
        c = _ask(path)
        c.recv(100)
        assert c.recv(100) == b""
        assert _lines(cfg)[0]["why"].startswith("idle: ")
    finally:
        _stop(srv)
    monkeypatch.undo()
    _lim(monkeypatch)
    monkeypatch.setattr(isolation, "_not_human", lambda _cfg: "")
    monkeypatch.setattr(nl, "TUNNEL_S", -1.0)  # the hour is already up
    os.unlink(_req(cfg))
    srv, path, _ = _rig(cfg, up=_echo)
    try:
        c = _ask(path)
        c.recv(100)
        assert c.recv(100) == b""
        assert _lines(cfg)[0]["why"].startswith("tunnel: open for 1 h")
        assert "CUT a.io:443 tunnel: open for 1 h" in open(eb.log_path(cfg, "acme")).read()
    finally:
        _stop(srv)


def test_elm_06_request_log_has_no_path_is_0600_and_rotates_without_deleting(cfg, monkeypatch):
    _lim(monkeypatch)
    srv, path, _ = _rig(cfg, up=_echo)
    try:
        c = _ask(path, "a.io:443")
        c.recv(100)
        c.sendall(b"GET /secret/path?token=abc HTTP/1.1\r\n\r\n")  # inside the tunnel: never read
        c.recv(100)
        c.close()
        d = _ask(path, "evil.io/secret?t=1:443")  # not on the list; the path-ish host is cut
        assert b"403" in d.recv(500)
        rows = _lines(cfg, 2)
    finally:
        _stop(srv)
    text = open(_req(cfg)).read()
    assert "secret" not in text and "token" not in text and "abc" not in text
    assert all(r["host"] in ("a.io", "evil.io") for r in rows)
    ok = next(r for r in rows if r["verdict"] == "ALLOW")
    assert (ok["method"], ok["kind"], ok["port"], ok["ip"]) == (
        "TLS",
        "CONNECT",
        443,
        "93.184.216.34",
    )
    assert ok["bytes_up"] == ok["bytes_down"] > 0
    assert os.stat(_req(cfg)).st_mode & 0o777 == 0o600
    monkeypatch.setattr(proxyshared, "LOG_MAX", 1)  # every line now rotates the file before it
    b2 = eb.Broker(tempfile.mkdtemp(prefix="el") + "/p.sock", cfg, "acme")
    b2.req_log({"n": 1})
    b2.req_log({"n": 2})
    b2.server_close()
    kept = glob.glob(_req(cfg) + ".*.gz")
    assert kept  # rotated, compressed and kept
    assert any(json.loads(gzip.open(k).read().splitlines()[0]).get("n") == 1 for k in kept)


def test_elm_07_a_request_log_that_cannot_be_written_never_stops_traffic(cfg, monkeypatch):
    _lim(monkeypatch)
    os.makedirs(os.path.dirname(_req(cfg)))
    os.mkdir(_req(cfg))  # a directory where the log file should be
    srv, path, _ = _rig(cfg, up=_echo)
    try:
        c = _ask(path)
        assert c.recv(100).startswith(b"HTTP/1.1 200")
        c.sendall(b"hi")
        assert c.recv(100) == b"hi"
    finally:
        _stop(srv)


def test_elm_08_full_and_none_are_not_counted(cfg, monkeypatch):
    _lim(monkeypatch, rate=1, hostrate=1, conns=1)
    srv, path, _ = _rig(cfg, mode="full", up=_echo)
    try:
        for _ in range(3):  # `full` is out of scope of the limits: no 429
            c = _ask(path)
            assert c.recv(100).startswith(b"HTTP/1.1 200")
            c.close()
    finally:
        _stop(srv)
    assert not os.path.exists(_req(cfg)) and not os.path.exists(eb.budget_path(cfg, "acme"))
    srv, path, _ = _rig(cfg, mode="none", up=_echo)
    try:
        assert b"403" in _ask(path).recv(300)
    finally:
        _stop(srv)
    assert not os.path.exists(_req(cfg))


class FakeVpn:
    def __init__(self, fail=None):
        self.opened, self.fail = [], fail

    def open(self, host, port, ports):
        self.opened.append(host)
        if self.fail:
            raise self.fail
        return "93.184.216.34", _echo()


def test_elm_09_web_vpn_checks_the_limits_before_it_resolves_or_dials(cfg, monkeypatch):
    from cct import vpnupstream as vu

    _lim(monkeypatch, rate=1)
    vpn = FakeVpn()
    srv, path, _ = _rig(cfg, mode="web-vpn", vpn=vpn)
    try:
        c = _ask(path, "a.io:443")
        assert c.recv(100).startswith(b"HTTP/1.1 200")
        c.sendall(b"\x16\x03\x01\x00\x05hello")  # a TLS-looking first payload (the S5 check)
        assert c.recv(100).endswith(b"hello")  # the echo answered: read it before closing
        c.close()
        assert b"429 cct-egress\r\nRetry-After: " in _ask(path, "b.io:443").recv(500)
        assert vpn.opened == ["a.io"]  # the second one cost no DoH lookup and no tunnel
        # rows land as the tunnels end, so the order is not fixed
        assert sorted(r["verdict"] for r in _lines(cfg, 2)) == ["ALLOW", "DENY"]
    finally:
        _stop(srv)
    os.unlink(_req(cfg))
    _lim(monkeypatch)
    vpn = FakeVpn(vu.UpstreamError(403, "no", "rules"))
    srv, path, _ = _rig(cfg, mode="web-vpn", vpn=vpn)
    try:
        assert b"403" in _ask(path, "a.io:443").recv(500)
        (rec,) = _lines(cfg)
        assert (rec["verdict"], rec["why"]) == ("DENY", "rules: no")
    finally:
        _stop(srv)


def test_elm_09b_s5_x_s7_glue_the_request_log_says_http_and_the_verb_and_a_cut_is_a_cut(
    cfg, monkeypatch
):
    _lim(monkeypatch)
    srv, path, _ = _rig(cfg, mode="web-vpn", vpn=FakeVpn())
    try:
        c = socket.socket(socket.AF_UNIX)
        c.settimeout(5)
        c.connect(path)
        c.sendall(
            b"POST http://a.io/secret?t=1 HTTP/1.1\r\nHost: a.io\r\nContent-Length: 0\r\n\r\n"
        )
        assert c.recv(500).startswith(
            b"POST /secret?t=1 HTTP/1.1"
        )  # the echo got the rewritten head
        c.close()
        c = _ask(path, "b.io:443")  # CONNECT, then a first payload that is not TLS
        assert c.recv(100).startswith(b"HTTP/1.1 200")
        c.sendall(b"SSH-2.0-OpenSSH_9.6\r\n")
        with contextlib.suppress(ConnectionResetError):  # cut: closed (or reset: bytes unread)
            assert c.recv(10) == b""
        c.close()
        # The log has one row per FINISHED connection, in the order they finished: each is closed
        # by its own handler thread, so under load the CUT row can land before the POST row
        # although the client ended the POST first. Pick the rows by what they are, not position.
        rows = {r["kind"]: r for r in _lines(cfg, 2)}
        plain, cut = rows["HTTP"], rows["CONNECT"]
        assert (plain["kind"], plain["method"], plain["verdict"], plain["host"]) == (
            "HTTP",
            "POST",
            "ALLOW",
            "a.io",
        )
        assert "/secret" not in json.dumps(plain)  # no path in the log
        assert (cut["kind"], cut["method"], cut["verdict"], cut["why"]) == (
            "CONNECT",
            "TLS",
            "CUT",
            "non-TLS on 443",
        )
    finally:
        _stop(srv)


def test_elm_10_limits_come_from_the_cell_profile_and_default_to_the_design(cfg):
    assert eb.limits_of(cfg, "acme") == BIG
    settings.set_value(cfg, "org", "acme", "isolation", {"rate": 5, "down": 1 << 20})
    got = eb.limits_of(cfg, "acme")
    assert (got["rate"], got["down"], got["conns"]) == (5, 1 << 20, 16)


def test_elm_11_cct_org_net_shows_used_limit_and_throttled(cfg, capsys):
    eb.command(cfg, "set-net", ["acme", "allowlist", "allow=a.io:443"], False)
    eb.command(cfg, "net", ["acme"], False)
    out = capsys.readouterr().out
    assert "| down 0/2G up 0/200M | 60/min 20/min/host 16 conns" in out
    assert "THROTTLED" not in out
    os.makedirs(os.path.dirname(eb.budget_path(cfg, "acme")), exist_ok=True)
    day = time.strftime("%Y-%m-%d", time.gmtime())
    json.dump({"day": day, "down": 3 << 30, "up": 5}, open(eb.budget_path(cfg, "acme"), "w"))
    eb.command(cfg, "net", ["acme"], False)
    assert "down 3G/2G up 5/200M" in capsys.readouterr().out
    eb.command(cfg, "net", [], True)
    row = json.loads(capsys.readouterr().out)["orgs"][0]
    assert row["throttled"] is True and row["used"] == {"down": 3 << 30, "up": 5}
    assert row["limits"]["rate"] == 60
    eb.command(cfg, "net", ["acme"], False)
    assert "THROTTLED until 00:00 UTC" in capsys.readouterr().out
    eb.command(cfg, "set-net", ["acme", "none"], False)
    eb.command(cfg, "net", ["acme"], False)  # an uncounted mode prints no numbers
    assert "limits" not in eb._net_row(cfg, "acme", "")
    assert "down" not in capsys.readouterr().out.split("\n")[-2]


def test_elm_12_size_text_rounds_down_to_a_unit():
    assert [isolation.size_text(n) for n in (0, 1023, 1024, 5 << 20, (3 << 30) + 5)] == [
        "0", "1023", "1K", "5M", "3G"]  # fmt: skip


def test_elm_99_the_waiters_give_up_with_a_message(cfg, monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda s: None)  # the waits run out at once
    with pytest.raises(AssertionError, match="request log has 0 lines, wanted 1"):
        _lines(cfg)  # no log file at all
    with pytest.raises(AssertionError, match="never held"):
        _until(lambda: False)
