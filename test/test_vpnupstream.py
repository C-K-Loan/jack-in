"""VUP: the web-vpn upstream (fake gluetun on a unix socket, fake secret provider: no network)."""

import json
import os
import signal
import socket
import socketserver
import subprocess
import threading

import pytest

from cct import egressbroker as eb
from cct import egressunit, orgs, relay
from cct import vpnupstream as vu
from cct.config import Config
from cct.errors import CctError

PW = "MARKER-s3cret-pw"
PUB = "93.184.216.34"
HOME, EXIT = "203.0.113.9", "198.51.100.7"
TLS = b"\x16\x03\x01"  # what a TLS client opens with: port 443 must start like this (S5)


pytestmark = pytest.mark.usefixtures("no_ambient_secrets")


def _cfg(tmp_path):
    home = tmp_path / "h"
    home.mkdir(exist_ok=True)
    cfg = Config.from_env({"HOME": str(home), "PATH": "/usr/bin:/bin", "CCT_TEST_MODE": "1"})
    orgs.add_org_file(cfg, "acme")
    return cfg


class Gluetun(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    """Fake gluetun behind the relay: CONNECT + Basic auth, DoH answers, an echo target."""

    daemon_threads = True

    def __init__(self, cfg):
        path = relay.sock_path(cfg, "vpn")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self.heads, self.doh, self.doh_calls, self.password = [], {}, [], PW
        self.mode = "ok"  # ok | 502 | garbage | close | hang | 407
        self.hang_done = threading.Event()  # set when the hang handler has returned
        self.ttl = 100
        super().__init__(path, _GlHandler)
        threading.Thread(target=self.serve_forever, daemon=True).start()

    def stop(self):
        self.shutdown()
        self.server_close()


def _head(rf):
    head = b""
    while not head.endswith(b"\r\n\r\n"):
        c = rf.read(1)
        if not c:
            break
        head += c
    return head


class _GlHandler(socketserver.StreamRequestHandler):
    server: Gluetun

    def handle(self):  # noqa: PLR0911 -- one early return per scripted behaviour
        gl = self.server
        head = _head(self.rfile)
        gl.heads.append(head)
        first = head.split(b"\r\n")[0].decode()
        if gl.mode == "close":
            return None
        if gl.mode == "hang":
            try:
                self.rfile.read(1)  # blocks until the broker times out and closes the socket
            finally:
                gl.hang_done.set()  # the return below must be observed, never raced
            return None
        if gl.mode == "garbage":
            return self.wfile.write(b"nonsense\r\n\r\n")
        if gl.mode == "502":
            return self.wfile.write(b"HTTP/1.1 502 Bad Gateway\r\n\r\n")
        import base64

        want = base64.b64encode(f"sandbox:{gl.password}".encode()).decode()
        if gl.mode == "407" or f"Proxy-Authorization: Basic {want}".encode() not in head:
            return self.wfile.write(b"HTTP/1.1 407 Proxy Authentication Required\r\n\r\n")
        self.wfile.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
        if first.startswith(f"CONNECT {vu.DOH_IP}:443"):
            req = _head(self.rfile).decode()
            name = req.split("name=")[1].split("&")[0]
            gl.doh_calls.append(name)
            ans = gl.doh.get(name, [])
            body = json.dumps(
                {"Status": 0 if ans else 3, "Answer": [
                    {"name": name, "type": 5, "TTL": 1, "data": "alias.example."},
                    *({"name": name, "type": 1, "TTL": gl.ttl, "data": a} for a in ans)]}
            ).encode()  # fmt: skip
            self.wfile.write(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(body) + body)
            return None
        data = self.request.recv(100)
        self.wfile.write(b"pong:" + data)
        return None


def _upstream(cfg, reads=None, **kw):
    reads = reads if reads is not None else []
    auth = vu.VpnAuth(read=lambda name: reads.append(name) or PW)
    up = vu.Upstream(cfg, auth=auth, wrap=lambda s, h: s, check=lambda: "", **kw)
    up.home_ips, up.exit_ips = frozenset({HOME}), frozenset({EXIT})
    return up, reads


@pytest.fixture
def no_direct(monkeypatch):
    """Any direct TCP dial from the host fails the test."""
    seen = []

    def boom(*a, **k):
        seen.append(a)
        raise AssertionError("direct dial")

    monkeypatch.setattr(socket, "create_connection", boom)
    monkeypatch.setattr(socket, "getaddrinfo", boom)
    return seen


def _broker(tmp_path, cfg, up, monkeypatch, mode=("web-vpn",)):
    from cct import isolation

    monkeypatch.setattr(isolation, "_not_human", lambda _cfg: "")
    eb.command(cfg, "set-net", ["acme", *mode], False)
    direct = []
    path = tempfile.mkdtemp(dir="/tmp") + "/proxy.sock"
    srv = eb.Broker(
        path,
        cfg,
        "acme",
        vpn=up,
        resolve=lambda h, p: direct.append(h) or [],
        connect=lambda a, p: direct.append(a),
    )
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, path, direct


def _ask(path, target, send=b""):
    c = socket.socket(socket.AF_UNIX)
    c.settimeout(5)
    c.connect(path)
    c.sendall(f"CONNECT {target} HTTP/1.1\r\n\r\n".encode())
    data = c.recv(4096)
    if send and data.startswith(b"HTTP/1.1 200"):
        c.sendall(send)
        data += c.recv(4096)
    c.close()
    return data


import tempfile  # noqa: E402


@pytest.fixture
def rig(tmp_path, monkeypatch, no_direct):
    cfg = _cfg(tmp_path)
    gl = Gluetun(cfg)
    up, reads = _upstream(cfg)
    srv, path, direct = _broker(tmp_path, cfg, up, monkeypatch)
    yield cfg, gl, up, reads, path, direct
    srv.shutdown()
    srv.server_close()
    gl.stop()
    assert no_direct == [] and direct == []  # nothing was ever dialled or resolved on the host


def _log(cfg):
    return open(eb.log_path(cfg, "acme")).read()


def test_vup_01_name_goes_through_doh_and_the_tunnel_with_an_ip_literal(rig):
    cfg, gl, up, reads, path, _ = rig
    gl.doh["example.com"] = [PUB]
    data = _ask(path, "Example.COM.:443", TLS + b"hi")
    assert data.startswith(b"HTTP/1.1 200 Connection established\r\n\r\n") and data.endswith(
        b"pong:" + TLS + b"hi"
    )
    firsts = [h.split(b"\r\n")[0] for h in gl.heads]
    assert firsts == [
        f"CONNECT {vu.DOH_IP}:443 HTTP/1.1".encode(),
        f"CONNECT {PUB}:443 HTTP/1.1".encode(),
    ]
    assert gl.doh_calls == ["example.com"]  # the DoH name was normalised
    assert all(h.count(b"Proxy-Authorization: Basic") == 1 for h in gl.heads)  # exactly one each
    assert not any(b"example.com" in h for h in gl.heads)  # a name is never sent as a target
    assert reads == ["vpn_proxy_password"]  # read once, kept in memory
    assert PW not in data.decode() and PW not in _log(cfg) and "ALLOW Example.COM.:443" in _log(cfg)


def test_vup_02_literal_targets_skip_doh_and_follow_the_same_rules(old_names, rig):
    cfg, gl, up, reads, path, _ = rig
    assert _ask(path, "8.8.8.8:443", TLS + b"x").endswith(b"pong:" + TLS + b"x")
    assert gl.doh_calls == [] and gl.heads[-1].startswith(b"CONNECT 8.8.8.8:443 ")
    n = len(gl.heads)
    for bad in ("10.0.0.1:443", "100.90.0.5:443", HOME + ":443", EXIT + ":443", "127.0.0.1:80",
                "[::1]:443", "localhost:443", "a.ts.net:443", "router:80", "8.8.8.8:25",
                "8.8.8.8:8080", "evil.oldlan:443"):  # fmt: skip
        data = _ask(path, bad)
        assert data.startswith(b"HTTP/1.1 403"), bad
    assert len(gl.heads) == n and gl.doh_calls == []  # a refused name is never even looked up
    assert "DENY" in _log(cfg) and "rules:" in _log(cfg)


def test_vup_03_dns_rebinding_one_private_answer_refuses_the_name(rig):
    cfg, gl, up, reads, path, _ = rig
    for answers in (["10.0.0.5"], [PUB, "10.0.0.5"], ["100.64.0.1"], ["192.168.50.84", PUB],
                    ["not-an-ip"], ["::1"], [HOME], [EXIT]):  # fmt: skip
        up.doh._cache.clear()
        gl.doh["rebind.example"] = answers
        assert _ask(path, "rebind.example:443").startswith(b"HTTP/1.1 403"), answers
    assert [
        h for h in gl.heads if f"CONNECT {vu.DOH_IP}".encode() not in h
    ] == []  # only DoH, no target
    # the answer turns private later: the cache is reused but judged again on every use
    gl.doh["turn.example"] = [PUB]
    assert _ask(path, "turn.example:443").startswith(b"HTTP/1.1 200")
    up.doh._cache["turn.example"] = (up.doh._cache["turn.example"][0], ["192.168.0.1"])
    n = len(gl.doh_calls)
    assert _ask(path, "turn.example:443").startswith(b"HTTP/1.1 403")
    assert len(gl.doh_calls) == n  # served from the cache, still refused


def test_vup_03b_the_cell_never_reads_which_address_was_ours(rig):
    cfg, gl, up, reads, path, _ = rig
    up.home_ips = frozenset({PUB})  # a public home address, as a real one is
    heard = set()
    for name, answers in (("h.example", [PUB]), ("p.example", ["100.64.0.5"]),
                          ("m.example", [f"93.184.216.{n}" for n in range(1, 40)])):  # fmt: skip
        gl.doh[name] = answers
        heard.add(_ask(path, f"{name}:443"))
    (said,) = heard  # the same answer for home, private and a name with hundreds of candidates
    assert b"403" in said and PUB.encode() not in said
    assert f"{PUB} is our own home" in _log(cfg)  # the host's log keeps the reason


def test_vup_04_home_and_exit_unknown_refuses_everything(tmp_path, monkeypatch, no_direct):
    cfg = _cfg(tmp_path)
    gl = Gluetun(cfg)
    up, _ = _upstream(cfg)
    up.home_ips = frozenset()
    srv, path, direct = _broker(tmp_path, cfg, up, monkeypatch)
    try:
        assert b"not learned" in _ask(path, "8.8.8.8:443")
    finally:
        srv.shutdown()
        srv.server_close()
        gl.stop()
    assert gl.heads == [] and direct == []


def test_vup_05_auth_407_rereads_once_then_succeeds(rig):
    cfg, gl, up, reads, path, _ = rig
    up.auth.header()  # cached: PW
    gl.password = "rotated"  # noqa: S105
    pws = iter(["rotated"])
    up.auth._read = lambda name: reads.append(name) or next(pws)
    assert _ask(path, "8.8.8.8:443", TLS + b"x").endswith(b"pong:" + TLS + b"x")
    assert len(reads) == 2  # the cached one, then ONE re-read after the 407
    assert [h.count(b"Proxy-Authorization") for h in gl.heads] == [1, 1]


def test_vup_06_a_second_407_is_vpn_auth_and_nothing_is_forwarded(rig):
    cfg, gl, up, reads, path, _ = rig
    gl.password = "other"  # noqa: S105
    data = _ask(path, "8.8.8.8:443")
    assert data.startswith(b"HTTP/1.1 503") and b"vpn-auth" in data
    assert len(reads) == 2 and len(gl.heads) == 2
    assert PW not in data.decode() and PW not in _log(cfg) and "vpn-auth" in _log(cfg)
    up.auth._read = lambda name: ""  # cct-secret cannot give it
    up.auth.forget()
    assert b"auth unavailable" in _ask(path, "8.8.8.8:443")


def test_vup_07_relay_down_is_503_and_there_is_no_direct_fallback(rig):
    cfg, gl, up, reads, path, direct = rig
    gl.stop()
    os.unlink(relay.sock_path(cfg, "vpn"))
    for target in ("8.8.8.8:443", "example.com:443"):
        data = _ask(path, target)
        assert data.startswith(b"HTTP/1.1 503") and b"vpn-down" in data
    # (the rig fixture asserts no direct dial and no host resolve happened)


@pytest.mark.parametrize(
    ("mode", "code", "tag"),
    [("502", 502, "vpn-502"), ("garbage", 502, "vpn-0"), ("close", 502, "vpn-0"),
     ("hang", 502, "vpn-io")],
)  # fmt: skip
def test_vup_08_upstream_failures_refuse_and_dial_nothing_else(rig, monkeypatch, mode, code, tag):
    cfg, gl, up, reads, path, _ = rig
    monkeypatch.setattr(vu, "UPSTREAM_S", 0.3)
    gl.mode = mode
    data = _ask(path, "8.8.8.8:443")
    assert data.startswith(f"HTTP/1.1 {code}".encode()) and tag.encode() in data
    if mode == "hang":  # the handler returns only once the broker's timeout closed the socket:
        assert gl.hang_done.wait(5)  # wait for that return itself, so its line never races


def test_vup_09_connect_via_relay_refuses_a_name(tmp_path):
    spy = []
    with pytest.raises(vu.UpstreamError) as ei:
        vu.connect_via_relay("x", "example.com", 443, vu.VpnAuth(lambda n: PW), spy.append)
    assert ei.value.code == 403 and spy == []
    with pytest.raises(vu.UpstreamError):
        vu.connect_via_relay("x", "::1", 443, vu.VpnAuth(lambda n: PW), spy.append)


def test_vup_10_the_next_address_is_tried_only_for_non_fatal_failures(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    up, _ = _upstream(cfg)
    up.doh.resolve = lambda name: [PUB, "93.184.216.35"]
    calls = []

    def tunnel(ip, port):
        calls.append(ip)
        raise vu.UpstreamError(502, "x", "vpn-502")

    up._tunnel = tunnel
    with pytest.raises(vu.UpstreamError) as ei:
        up.open("a.example", 443, [443])
    assert calls == [PUB, "93.184.216.35"] and ei.value.tag == "vpn-502"
    calls.clear()

    def down(ip, port):
        calls.append(ip)
        raise vu.UpstreamError(503, "x", "vpn-down")

    up._tunnel = down
    with pytest.raises(vu.UpstreamError) as ei:
        up.open("a.example", 443, [443])
    assert calls == [PUB] and ei.value.tag == "vpn-down"  # fatal: no further address


def test_vup_11_resolver_errors_refuse_and_relay_errors_stay_visible(tmp_path):
    cfg = _cfg(tmp_path)
    up, _ = _upstream(cfg)

    def bad(name):
        raise ValueError("garbled")

    up.doh.resolve = bad
    with pytest.raises(vu.UpstreamError) as ei:
        up.open("a.example", 443, [443])
    assert ei.value.code == 403 and "does not resolve" in ei.value.why

    def down(name):
        raise vu.UpstreamError(503, "vpn path down", "vpn-down")

    up.doh.resolve = down
    with pytest.raises(vu.UpstreamError) as ei:
        up.open("a.example", 443, [443])
    assert ei.value.tag == "vpn-down"


def test_vup_12_self_check_refuses_every_connection_when_not_confined(
    tmp_path, monkeypatch, no_direct
):
    made = []

    def ok_make(family, kind):  # an IP socket CAN be made: the process is not confined
        s = socket.socket(socket.AF_UNIX)
        made.append(family)
        return s

    assert "not confined" in vu.confinement_why(ok_make)
    assert made == [socket.AF_INET]  # one success is enough

    def v6_only(family, kind):
        if family == socket.AF_INET:
            raise PermissionError("EAFNOSUPPORT")
        return ok_make(family, kind)

    assert "not confined" in vu.confinement_why(v6_only)

    def denied(family, kind):
        raise OSError("EAFNOSUPPORT")

    assert vu.confinement_why(denied) == ""
    assert vu.confinement_why() != "x"  # the real call runs (host-dependent answer)
    cfg = _cfg(tmp_path)
    gl = Gluetun(cfg)
    calls = []
    up = vu.Upstream(
        cfg,
        auth=vu.VpnAuth(lambda n: PW),
        check=lambda: calls.append(1) or "broker not confined (x)",
    )
    up.home_ips, up.exit_ips = frozenset({HOME}), frozenset({EXIT})
    srv, path, direct = _broker(tmp_path, cfg, up, monkeypatch)
    try:
        for _ in range(2):
            data = _ask(path, "8.8.8.8:443")
            assert data.startswith(b"HTTP/1.1 503") and b"not confined" in data
    finally:
        srv.shutdown()
        srv.server_close()
        gl.stop()
    assert calls == [1] and gl.heads == [] and direct == []  # checked once, nothing dialled


def test_vup_13_doh_ttl_clamp_cache_and_answer_filtering(tmp_path):
    cfg = _cfg(tmp_path)
    gl = Gluetun(cfg)
    now = [1000.0]
    up, _ = _upstream(cfg, clock=lambda: now[0])
    try:
        gl.doh["a.example"] = [PUB]
        for ttl, held in ((1, 30), (9999, 300), (100, 100)):
            gl.ttl = ttl
            up.doh._cache.clear()
            gl.doh_calls.clear()
            assert up.doh.resolve("a.example") == [PUB]  # the CNAME (type 5) is ignored
            now[0] += held - 1
            up.doh.resolve("a.example")
            assert len(gl.doh_calls) == 1  # still cached just before the clamped TTL
            now[0] += 2
            up.doh.resolve("a.example")
            assert len(gl.doh_calls) == 2  # expired just after
        assert up.doh.resolve("none.example") == []  # NXDOMAIN: Status 3
        gl.mode = "502"
        up.doh._cache.clear()
        with pytest.raises(vu.UpstreamError):
            up.doh.resolve("a.example")
    finally:
        gl.stop()


def test_vup_14_doh_http_failures(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    up, _ = _upstream(cfg)
    good = b'{"Status":0,"Answer":[{"type":1,"data":"1.1.1.1"}]}'
    for status, body in ((500, b"{}"), (200, b"not json"), (200, b'{"Status":0}'), (200, good)):
        a, b = socket.socketpair()
        b.sendall(f"HTTP/1.1 {status} X\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body)
        up.doh._tunnel = lambda ip, port, a=a: a
        up.doh._cache.clear()
        if body == b"not json":
            with pytest.raises(ValueError):
                up.doh.resolve("x.example")
        else:
            got = up.doh.resolve("x.example")
            assert got == (["1.1.1.1"] if b"1.1.1.1" in body else [])
        b.close()


def test_vup_15_default_tls_wrap_verifies_the_resolver(tmp_path):
    a, b = socket.socketpair()
    b.close()  # no TLS server: the handshake must fail, never fall back to plain
    with pytest.raises(OSError):
        vu._tls_wrap(a, vu.DOH_HOST)


def test_vup_16_secret_is_read_from_the_provider_and_forgotten(monkeypatch):
    calls = []

    def fake_run(argv, **kw):
        calls.append((argv, kw))
        return subprocess.CompletedProcess(argv, 0, stdout=f"{PW}\n")

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setenv("CCT_SECRET_CMD", "cct-secret get")  # USER's profile line
    monkeypatch.setenv("CCT_EGRESS_VPN_SECRET", "x/y")
    monkeypatch.setenv("CCT_EGRESS_VPN_USER", "bob")
    auth = vu.VpnAuth()
    import base64

    want = b"Proxy-Authorization: Basic " + base64.b64encode(f"bob:{PW}".encode()) + b"\r\n"
    assert auth.header() == want and auth.header() == want
    argv, kw = calls[0]
    assert argv == ["cct-secret", "get", "x/y"] and len(calls) == 1
    assert kw["stderr"] == subprocess.DEVNULL and kw["timeout"] == 5  # no echo, bounded
    assert PW not in " ".join(argv) and PW not in repr(os.environ)  # not in argv, not in env
    auth.forget()
    auth.header()
    assert len(calls) == 2
    # SIGHUP forgets it too
    old = signal.getsignal(signal.SIGHUP)
    try:
        vu.install_sighup(auth)
        os.kill(os.getpid(), signal.SIGHUP)
        auth.header()
        assert len(calls) == 3
        t = threading.Thread(target=vu.install_sighup, args=(auth,))
        t.start()
        t.join()  # off the main thread: a quiet no-op
    finally:
        signal.signal(signal.SIGHUP, old)


@pytest.mark.parametrize("how", ["rc", "oserror", "timeout"])
def test_vup_17_unreadable_secret_gives_empty(monkeypatch, how):
    def fake_run(argv, **kw):
        if how == "oserror":
            raise FileNotFoundError("cct-secret")
        if how == "timeout":
            raise subprocess.TimeoutExpired(argv, 5)
        return subprocess.CompletedProcess(argv, 1, stdout="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setenv("CCT_SECRET_CMD", "cct-secret get")
    assert vu._read_secret("n") == ""
    with pytest.raises(vu.UpstreamError, match="unavailable"):
        vu.VpnAuth().header()


def test_vup_18_unit_is_af_unix_only_for_web_vpn_and_ensure_never_detaches(tmp_path, monkeypatch):
    import cct.lifecycle as lc
    from cct import isolation

    cfg = _cfg(tmp_path)
    monkeypatch.setattr(isolation, "_not_human", lambda _cfg: "")
    assert "RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6\n" in egressunit.unit_text(cfg, "acme")
    eb.command(cfg, "set-net", ["acme", "web-vpn"], False)
    text = egressunit.unit_text(cfg, "acme")
    assert "RestrictAddressFamilies=AF_UNIX\n" in text and "AF_INET" not in text
    monkeypatch.setattr(lc, "_spawn_detached", lambda *a: pytest.fail("a detached broker"))
    with pytest.raises(CctError, match="needs the AF_UNIX unit"):
        eb.ensure(cfg, "acme")
    eb.command(cfg, "set-net", ["acme", "none"], False)
    assert "AF_INET" in egressunit.unit_text(cfg, "acme")


def test_vup_19_the_secret_never_reaches_status_unit_or_errors(tmp_path):
    cfg = _cfg(tmp_path)
    up, _ = _upstream(cfg)
    up.auth.header()
    blob = repr(vars(up)).replace(repr(up.auth._header), "")
    assert PW not in blob and PW not in egressunit.unit_text(cfg, "acme")
    with pytest.raises(vu.UpstreamError) as ei:
        up.open("10.0.0.1", 443, [443])
    assert PW not in ei.value.why and PW not in repr(ei.value)


def test_vup_20_the_pinned_resolver_is_one_that_answers_inside_the_tunnel():
    """M3: Mullvad's own DoH (194.242.2.x) timed out through the tunnel; the pin is Cloudflare's."""
    assert (vu.DOH_HOST, vu.DOH_IP) == ("security.cloudflare-dns.com", "1.1.1.2")
    assert not vu.DOH_IP.startswith("194.242.")


def test_vup_21_an_unreachable_resolver_says_so_and_still_fails_closed(tmp_path):
    cfg = _cfg(tmp_path)
    up, _ = _upstream(cfg)

    def tunnel(ip, port):
        raise vu.UpstreamError(502, "vpn proxy did not answer", "vpn-io")

    up.doh = vu.Doh(tunnel)
    with pytest.raises(vu.UpstreamError) as ei:
        up.open("a.example", 443, [443])
    assert (ei.value.code, ei.value.tag, ei.value.why) == (
        502, "vpn-dns", "DoH resolver unreachable"
    )  # fmt: skip

    def down(ip, port):
        raise vu.UpstreamError(503, "vpn path down", "vpn-down")

    up.doh = vu.Doh(down)
    with pytest.raises(vu.UpstreamError) as ei:  # a FATAL tag is not relabelled
        up.open("a.example", 443, [443])
    assert ei.value.tag == "vpn-down"


def test_vup_22_local_relay_dials_only_the_fixed_unix_socket(tmp_path):
    cfg = _cfg(tmp_path)
    seen = []
    up, _ = _upstream(cfg, connect=lambda path: seen.append(path) or "SOCK")
    assert up.local("model") == "SOCK" and seen == [relay.sock_path(cfg, "model")]

    def gone(path):
        raise OSError("no socket")

    up2, _ = _upstream(cfg, connect=gone)
    with pytest.raises(vu.UpstreamError) as ei:
        up2.local("report")
    assert (ei.value.code, ei.value.tag) == (503, "report-down")


def test_vup_99_the_fake_heads_and_the_no_direct_guard_work(no_direct):
    import io

    assert _head(io.BytesIO(b"CONNECT x:1 HTTP/1.1\r\n\r\n")) == b"CONNECT x:1 HTTP/1.1\r\n\r\n"
    assert _head(io.BytesIO(b"CONNECT x")) == b"CONNECT x"  # EOF before the blank line: stop
    for fn in (socket.create_connection, socket.getaddrinfo):
        with pytest.raises(AssertionError, match="direct dial"):
            fn(("h.io", 1))
    assert len(no_direct) == 2
