"""HFW: plain-http forward + the TLS check on 443 (permission profiles S5). Fakes, no network."""

import contextlib
import json
import os
import socket
import socketserver
import threading
import time
from types import SimpleNamespace

import pytest
from test_vpnupstream import (
    EXIT,
    HOME,
    PUB,
    PW,
    TLS,
    Gluetun,
    _broker,
    _cfg,
    _head,
    _upstream,
    no_direct,  # noqa: F401 -- the fixture
)

from cct import egressbroker as eb
from cct import httpfwd as hf
from cct import relay

pytestmark = pytest.mark.usefixtures("no_ambient_secrets")

NL = b"\r\n"


def _rw(line, *headers):
    parts = line.split()
    return hf.rewrite(line.encode() + NL, parts, [h.encode() + NL for h in headers])


# ---- the pure rewrite ----


def test_hfw_01_absolute_form_becomes_origin_form_and_proxy_headers_are_gone():
    fwd = _rw(
        "GET http://Example.com/a/b?q=1 HTTP/1.1",
        "Host: other.test",
        "Proxy-Authorization: Basic c2VjcmV0",
        "Proxy-Connection: keep-alive",
        "proxy-x: y",
        "Keep-Alive: timeout=5",
        "Connection: keep-alive, Proxy-Authorization",
        "Accept: text/html",
        "X-Thing:  two  spaces",
    )
    assert (fwd.host, fwd.port, fwd.method) == ("Example.com", 80, "GET")
    assert fwd.head == (
        b"GET /a/b?q=1 HTTP/1.1\r\nHost: Example.com\r\nAccept: text/html\r\n"
        b"X-Thing:  two  spaces\r\nConnection: close\r\n\r\n"
    )
    assert b"Proxy" not in fwd.head and b"proxy" not in fwd.head and b"other.test" not in fwd.head


@pytest.mark.parametrize(
    ("target", "path", "host", "port", "hosthdr"),
    [
        ("http://h.io", "/", "h.io", 80, "h.io"),
        ("http://h.io?x=1", "/?x=1", "h.io", 80, "h.io"),
        ("http://h.io#frag", "/", "h.io", 80, "h.io"),
        ("HTTP://h.io:8080/p", "/p", "h.io", 8080, "h.io:8080"),
        ("http://h.io:80/p", "/p", "h.io", 80, "h.io:80"),
        ("http://1.2.3.4/p", "/p", "1.2.3.4", 80, "1.2.3.4"),
        ("http://[::1]/p", "/p", "[::1]", 80, "[::1]"),
        ("http://[::1]:81/p", "/p", "[::1]", 81, "[::1]:81"),
    ],
)
def test_hfw_02_target_forms(target, path, host, port, hosthdr):
    fwd = _rw(f"POST {target} HTTP/1.0")
    assert (fwd.host, fwd.port, fwd.method) == (host, port, "POST")
    assert fwd.head.startswith(f"POST {path} HTTP/1.0\r\nHost: {hosthdr}\r\n".encode())


@pytest.mark.parametrize("method", ["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "PROPFIND"])
def test_hfw_03_any_http_method_forwards(method):
    assert _rw(f"{method} http://h.io/ HTTP/1.1").method == method


def test_hfw_04_an_upgrade_request_keeps_its_upgrade_and_says_so():
    fwd = _rw(
        "GET http://h.io/ws HTTP/1.1",
        "Upgrade: websocket",
        "Connection: Upgrade",
        "Sec-WebSocket-Key: abc",
    )
    assert fwd.head.endswith(
        b"Upgrade: websocket\r\nSec-WebSocket-Key: abc\r\nConnection: Upgrade\r\n\r\n"
    )
    assert b"close" not in fwd.head


@pytest.mark.parametrize(
    ("line", "headers", "code", "text"),
    [
        ("GET https://h.io/ HTTP/1.1", [], 400, "https goes by CONNECT"),
        ("GET /path HTTP/1.1", [], 400, "absolute-form"),
        ("GET ftp://h.io/ HTTP/1.1", [], 400, "absolute-form"),
        ("GET http://u:p@h.io/ HTTP/1.1", [], 400, "userinfo"),
        ("GET http:///x HTTP/1.1", [], 400, "userinfo"),
        ("GET http://h.io:99999/ HTTP/1.1", [], 400, "port"),
        ("GET http://h.io:0/ HTTP/1.1", [], 400, "port"),
        ("GET http://:80/ HTTP/1.1", [], 400, "port"),
        ("get http://h.io/ HTTP/1.1", [], 400, "request line"),
        ("GET http://h.io/ HTTP/2", [], 400, "request line"),
        ("GET http://h.io/\x01 HTTP/1.1", [], 400, "target"),
        ("GET http://h.io/é HTTP/1.1", [], 400, "target"),
        ("GET http://h.io/ HTTP/1.1", [" folded: x"], 400, "malformed"),
        ("GET http://h.io/ HTTP/1.1", ["no colon here"], 400, "malformed"),
        ("GET http://h.io/ HTTP/1.1", ["Bad Name: x"], 400, "malformed"),
        ("GET http://h.io/ HTTP/1.1", ["\tfolded: x"], 400, "malformed"),
        ("GET http://h.io/ HTTP/1.1", ["X-A: 1\rHost: evil.example"], 400, "control"),
        ("GET http://h.io/ HTTP/1.1", ["X-A: 1\r"], 400, "control"),
        ("GET http://h.io/ HTTP/1.1", ["X-A: a\x00b"], 400, "control"),
        ("GET http://h.io/ HTTP/1.1", ["X-A: a\x7fb"], 400, "control"),
        ("GET http://h.io/ HTTP/1.1", ["X-A\x01: b"], 400, "control"),
        ("GET http://h.io/ HTTP/1.1", ["Host: a", "Host: b"], 400, "more than one Host"),
        (
            "GET http://h.io/ HTTP/1.1",
            ["Content-Length: 3", "Transfer-Encoding: chunked"],
            400,
            "together",
        ),
        ("GET http://h.io/ HTTP/1.1", ["Transfer-Encoding: gzip"], 400, "exactly chunked"),
        (
            "GET http://h.io/ HTTP/1.1",
            ["Transfer-Encoding: chunked", "Transfer-Encoding: chunked"],
            400,
            "exactly chunked",
        ),
        ("GET http://h.io/ HTTP/1.1", ["Content-Length: 3, 3"], 400, "Content-Length"),
        (
            "GET http://h.io/ HTTP/1.1",
            ["Content-Length: 3", "Content-Length: 4"],
            400,
            "Content-Length",
        ),
        ("GET http://h.io/ HTTP/1.1", ["Content-Length: \xb2"], 400, "Content-Length"),
    ],
)
def test_hfw_05_refusals(line, headers, code, text):
    with pytest.raises(hf.FwdError) as ei:
        _rw(line, *headers)
    assert ei.value.code == code and text in ei.value.why


def test_hfw_05b_clean_headers_pass_and_a_bare_lf_line_ends_are_fine():
    fwd = hf.rewrite(
        b"POST http://h.io/ HTTP/1.1\r\n",
        ["POST", "http://h.io/", "HTTP/1.1"],
        [b"X-T: a\tb\n", b"Content-Length: 3\r\n", b"Transfer-Encoding-X: q\r\n"],
    )
    assert b"X-T: a\tb\r\n" in fwd.head and not fwd.upgrade
    chunked = _rw("POST http://h.io/ HTTP/1.1", "Transfer-Encoding: Chunked")
    assert b"Transfer-Encoding: Chunked" in chunked.head
    assert _rw("GET http://h.io/ HTTP/1.1", "Upgrade: websocket").upgrade


def test_hfw_06_over_long_lines_are_refused_and_the_log_target_has_no_path():
    parts = ["GET", "http://h.io/secret-token", "HTTP/1.1"]
    with pytest.raises(hf.FwdError) as ei:
        hf.rewrite(b"GET http://h.io/" + b"a" * 2040, parts, [])  # filled the read cap: no newline
    assert ei.value.code == 431
    with pytest.raises(hf.FwdError) as ei:
        hf.rewrite(b"GET http://h.io/x HTTP/1.1\r\n", parts, [b"X: " + b"a" * 2040])
    assert ei.value.code == 431 and ei.value.target == "h.io:80"  # host:port, never the path
    with pytest.raises(hf.FwdError) as ei:
        hf.rewrite(b"CONNECT a.io:443 HTTP/1.1\r\n", ["CONNECT", "a.io:443", "HTTP/1.1"], [])
    assert ei.value.code == 400  # CONNECT never takes this path


def test_hfw_07_tls_start_table():
    assert hf.tls_start(b"\x16\x03\x01\x02") is True
    assert hf.tls_start(b"\x16\x03") is True
    assert hf.tls_start(b"\x16") is None  # need the second byte
    for bad in (b"", b"S", b"GET", b"\x16\x02", b"\x15\x03", b"\x16\x04"):
        assert hf.tls_start(bad) is False, bad


# ---- through the broker, to a fake gluetun that records what the web server would hear ----


class _Web(socketserver.StreamRequestHandler):
    """The far side of gluetun's CONNECT: a web server (or an echo for TLS-looking bytes)."""

    server: Gluetun

    def handle(self):
        gl = self.server
        head = _head(self.rfile)
        gl.heads.append(head)
        import base64

        want = base64.b64encode(f"sandbox:{gl.password}".encode()).decode()
        if f"Proxy-Authorization: Basic {want}".encode() not in head:
            return self.wfile.write(b"HTTP/1.1 407 Proxy Authentication Required\r\n\r\n")
        self.wfile.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
        first = self.rfile.read(1)
        if first == b"\x16":  # TLS-looking: echo
            self.wfile.write(b"pong:" + first + self.rfile.read1(100))
            return None
        if not first:
            return None
        req = first + _head(self.rfile)
        gl.reqs.append(req)
        n = (
            int(req.lower().split(b"content-length:")[1].split(b"\r\n")[0])
            if b"ength:" in req
            else 0
        )
        gl.bodies.append(self.rfile.read(n) if n else b"")
        if b"Upgrade: websocket" in req:
            self.wfile.write(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n\r\n")
            while data := self.request.recv(100):
                self.wfile.write(b"echo:" + data)
            gl.ws_done.set()  # the client closed: the echo loop ended
            return None
        return self.wfile.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")


@pytest.fixture
def rig(tmp_path, monkeypatch, no_direct):  # noqa: F811
    cfg = _cfg(tmp_path)
    gl = Gluetun(cfg)
    gl.RequestHandlerClass = _Web
    gl.reqs, gl.bodies = [], []
    gl.ws_done = threading.Event()
    up, _reads = _upstream(cfg)
    srv, path, direct = _broker(tmp_path, cfg, up, monkeypatch)
    yield cfg, gl, up, path
    srv.shutdown()
    srv.server_close()
    gl.stop()
    assert no_direct == [] and direct == []  # nothing was dialled or resolved on the host


def _log(cfg):
    return open(eb.log_path(cfg, "acme")).read()


def _talk(path, data, tail=b"", wait=2.0):
    """Send `data` (then `tail`), read until the broker closes or `wait` s pass."""
    c = socket.socket(socket.AF_UNIX)
    c.settimeout(wait)
    c.connect(path)
    c.sendall(data)
    if tail:
        time.sleep(0.15)
        with contextlib.suppress(OSError):  # the broker may have ended the connection already
            c.sendall(tail)
    out = b""
    try:
        while chunk := c.recv(4096):
            out += chunk
    except OSError:  # timeout: the far side keeps the pipe open
        pass
    c.close()
    return out


def test_hfw_10_a_plain_get_is_rewritten_and_goes_through_the_tunnel(rig):
    cfg, gl, up, path = rig
    req = (
        f"GET http://{PUB}/p/secret-token?k=1 HTTP/1.1\r\nHost: evil.test\r\n"
        "Proxy-Authorization: Basic Zm9vOmJhcg==\r\nProxy-Connection: keep-alive\r\n"
        "Accept: */*\r\n\r\n"
    ).encode()
    data = _talk(path, req)
    assert data == b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok"  # not gluetun's own 200 head
    assert gl.heads[0].startswith(f"CONNECT {PUB}:80 HTTP/1.1".encode())
    assert gl.heads[0].count(b"Proxy-Authorization: Basic") == 1  # gluetun's, never the cell's
    assert b"Zm9vOmJhcg" not in gl.heads[0] + gl.reqs[0]
    assert gl.reqs == [
        (
            f"GET /p/secret-token?k=1 HTTP/1.1\r\nHost: {PUB}\r\nAccept: */*\r\n"
            "Connection: close\r\n\r\n"
        ).encode()
    ]
    log = _log(cfg)
    assert f"ALLOW {PUB}:80 -> {PUB} (web-vpn GET)" in log
    assert "secret-token" not in log and PW not in log and PW not in data.decode()


def test_hfw_11_a_post_body_survives_whether_it_rides_with_the_head_or_follows(rig):
    cfg, gl, up, path = rig
    head = f"POST http://{PUB}/f HTTP/1.1\r\nContent-Length: 5\r\n\r\n".encode()
    assert _talk(path, head + b"hello").endswith(b"ok")  # head and body in one segment
    assert _talk(path, head, b"world").endswith(b"ok")  # the body comes later
    assert gl.bodies == [b"hello", b"world"]
    assert all(r.startswith(b"POST /f HTTP/1.1\r\nHost: ") for r in gl.reqs)


def test_hfw_12_a_name_is_looked_up_and_only_its_literal_goes_upstream(rig):
    cfg, gl, up, path = rig
    asked = []
    up.doh = SimpleNamespace(resolve=lambda name: asked.append(name) or [PUB])
    assert _talk(path, b"GET http://Example.COM./x HTTP/1.1\r\n\r\n").endswith(b"ok")
    assert asked == ["example.com"]
    assert gl.heads[0].startswith(f"CONNECT {PUB}:80 ".encode())
    assert not any(b"xample" in h for h in gl.heads)  # a name is never sent as a target


def test_hfw_13_a_websocket_upgrade_passes_its_bytes_after_the_head(rig):
    cfg, gl, up, path = rig
    req = (
        f"GET http://{PUB}/ws HTTP/1.1\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
        "Sec-WebSocket-Key: k\r\n\r\n"
    ).encode()
    data = _talk(path, req, b"frame-1", wait=0.7)
    assert data.startswith(b"HTTP/1.1 101 Switching Protocols") and data.endswith(b"echo:frame-1")
    assert b"Connection: Upgrade\r\n" in gl.reqs[0]
    assert gl.ws_done.wait(10)  # _talk closed the client: the server's echo loop must end


def test_hfw_14_refused_requests_never_reach_gluetun(rig):
    cfg, gl, up, path = rig
    cases = {
        b"GET https://h.io/ HTTP/1.1": b"400",
        b"GET /origin-form HTTP/1.1": b"400",
        b"GET http://u@h.io/ HTTP/1.1": b"400",
        b"GET http://10.0.0.1/ HTTP/1.1": b"403",
        b"GET http://127.0.0.1/ HTTP/1.1": b"403",
        f"GET http://{HOME}/ HTTP/1.1".encode(): b"403",
        f"GET http://{EXIT}/ HTTP/1.1".encode(): b"403",
        b"GET http://a.ts.net/ HTTP/1.1": b"403",
        b"GET http://router/ HTTP/1.1": b"403",
        f"GET http://{PUB}:8080/ HTTP/1.1".encode(): b"403",  # not in ports=
        f"GET http://{PUB}:25/ HTTP/1.1".encode(): b"403",
        f"GET http://{PUB}:443/ HTTP/1.1".encode(): b"403",  # 443 gets the TLS check: CONNECT only
        f"CONNECT {PUB}:80 HTTP/1.1".encode(): b"403",  # port 80 is the HTTP parser's
    }
    for line, code in cases.items():
        data = _talk(path, line + b"\r\n\r\n")
        assert data.startswith(b"HTTP/1.1 " + code), (line, data)
    assert gl.heads == [] and gl.reqs == []
    log = _log(cfg)
    assert "DENY 10.0.0.1:80 rules:" in log and "DENY GET " in log
    assert "origin-form" not in log  # the refused target text is not logged (no paths)


def test_hfw_15_only_web_vpn_cells_forward_plain_http_and_junk_stays_405(rig, monkeypatch):
    cfg, gl, up, path = rig
    for junk in (b"GET\r\n\r\n", b"GET http://h.io/ HTTP/1.1 extra\r\n\r\n"):
        assert _talk(path, junk).startswith(b"HTTP/1.1 405")
    from cct import isolation

    monkeypatch.setattr(isolation, "_not_human", lambda _cfg: "")
    eb.command(cfg, "set-net", ["acme", "allowlist", "allow=h.io:80"], False)
    assert _talk(path, b"GET http://h.io/ HTTP/1.1\r\n\r\n").startswith(b"HTTP/1.1 405")
    assert gl.heads == []


def test_hfw_16_an_oversized_request_line_or_header_is_refused_before_any_dial(rig):
    cfg, gl, up, path = rig
    pre, post = b"GET http://h.io/", b" HTTP/1.1"
    cap = eb.MAX_LINE
    exact = pre + b"a" * (cap - len(pre) - len(post)) + post  # fills the read cap, no newline yet
    assert _talk(path, exact + b"\r\n\r\n").startswith(b"HTTP/1.1 431")
    longer = pre + b"a" * (cap + 100) + post  # over the cap: a clear 431, never half a line
    assert b"request line longer than" in _talk(path, longer + b"\r\n\r\n")
    long_h = b"GET http://" + PUB.encode() + b"/ HTTP/1.1\r\nX: " + b"a" * (cap + 100) + b"\r\n\r\n"
    out = _talk(path, long_h)
    assert out.startswith(b"HTTP/1.1 431") and b"header line longer than" in out
    assert gl.heads == []


def test_hfw_16b_a_header_line_of_a_few_kb_is_a_header_not_a_400(rig):
    cfg, gl, up, path = rig
    big = b"GET http://" + PUB.encode() + b"/ HTTP/1.1\r\nCookie: " + b"a" * 5000 + b"\r\n\r\n"
    out = _talk(path, big)
    assert not out.startswith((b"HTTP/1.1 400", b"HTTP/1.1 431"))


def test_hfw_17_a_failed_first_send_still_closes_the_tunnel(rig, monkeypatch):
    cfg, gl, up, path = rig
    closed = []

    class Sock(socket.socket):
        def send(self, data, *a):
            raise OSError("peer gone")

        def close(self):
            closed.append(1)
            super().close()

    real = up.open

    def open_(host, port, ports):
        ip, s = real(host, port, ports)
        fake = Sock(fileno=s.detach())
        return ip, fake

    monkeypatch.setattr(up, "open", open_)
    assert _talk(path, f"GET http://{PUB}/ HTTP/1.1\r\n\r\n".encode()) == b""
    assert closed


def test_hfw_17b_a_stalled_first_send_is_a_logged_cut_not_silence(rig, monkeypatch):
    cfg, gl, up, path = rig
    monkeypatch.setattr(eb, "IDLE_S", 0.2)  # the whole wait for a peer that takes nothing
    seen = []

    class Sock(socket.socket):
        def send(self, data, *a):
            raise TimeoutError

    real = up.open

    def open_(host, port, ports):
        ip, s = real(host, port, ports)
        return ip, Sock(fileno=s.detach())

    monkeypatch.setattr(up, "open", open_)
    seen.append(_talk(path, f"GET http://{PUB}/ HTTP/1.1\r\n\r\n".encode()))
    assert seen == [b""]
    log = _log(cfg)
    assert f"CUT {PUB}:80 stalled: peer took no data" in log


# ---- the TLS check on 443 ----


def _connect(path, target, data=b"", tail=b"", wait=2.0):
    return _talk(path, f"CONNECT {target} HTTP/1.1\r\n\r\n".encode() + data, tail, wait)


def test_hfw_20_a_tls_hello_on_443_passes_and_is_forwarded_whole(rig):
    cfg, gl, up, path = rig
    out = _connect(path, f"{PUB}:443", TLS + b"hello")
    assert out.startswith(b"HTTP/1.1 200 Connection established") and out.endswith(
        b"pong:" + TLS + b"hello"
    )
    assert "CUT" not in _log(cfg)


def test_hfw_21_a_hello_in_two_pieces_is_waited_for(rig):
    cfg, gl, up, path = rig
    out = _connect(path, f"{PUB}:443", b"\x16", b"\x03\x01xyz")
    assert out.endswith(b"pong:\x16\x03\x01xyz")


@pytest.mark.parametrize(
    "first", [b"SSH-2.0-OpenSSH_9\r\n", b"GET / HTTP/1.1\r\n\r\n", b"\x16\x02x"]
)
def test_hfw_22_anything_but_a_tls_hello_on_443_is_cut(rig, first):
    cfg, gl, up, path = rig
    out = _connect(path, f"{PUB}:443", first)
    assert out == b"HTTP/1.1 200 Connection established\r\n\r\n"  # nothing came back, then closed
    assert f"CUT {PUB}:443 non-TLS on 443" in _log(cfg)
    assert gl.reqs == []


def test_hfw_23_silence_or_a_lone_first_byte_or_a_close_is_cut(rig, monkeypatch):
    cfg, gl, up, path = rig
    assert _connect(path, f"{PUB}:443") == b"HTTP/1.1 200 Connection established\r\n\r\n"  # EOF
    monkeypatch.setattr(eb, "HEADER_S", 0.3)
    for data in (b"", b"\x16"):  # nothing at all / only the first byte, within the deadline
        assert _connect(path, f"{PUB}:443", data, wait=2) == (
            b"HTTP/1.1 200 Connection established\r\n\r\n"
        )
    time.sleep(0.1)
    assert _log(cfg).count("non-TLS on 443") == 3  # EOF, silence, a lone first byte


def test_hfw_24_the_check_is_for_443_only(rig):
    cfg, gl, up, path = rig
    eb.command(cfg, "set-net", ["acme", "web-vpn", "ports=80,443,8080"], False)
    out = _connect(path, f"{PUB}:8080", b"not tls at all\r\n\r\n")
    assert out.startswith(b"HTTP/1.1 200 Connection established") and out.endswith(b"ok")
    assert "CUT" not in _log(cfg)


# ---- M5: the plain request head is upload (counted); M4: the model filter + the cell report ----


def _rows(cfg):
    return [json.loads(x) for x in open(eb.req_path(cfg, "acme")).read().splitlines()]


def test_hfw_30_the_plain_head_is_counted_in_bytes_up(rig):
    cfg, gl, up, path = rig
    head = f"GET http://{PUB}/f HTTP/1.1\r\nX-Pad: {'a' * 500}\r\n\r\n".encode()
    assert _talk(path, head).endswith(b"ok")
    row = next(r for r in _rows(cfg) if r["verdict"] == "ALLOW")
    assert row["bytes_up"] >= 500  # the rewritten head (>= the padding) is in the count


def test_hfw_31_a_head_over_the_up_budget_is_cut_before_it_is_sent(rig, monkeypatch):
    cfg, gl, up, path = rig
    monkeypatch.setattr(eb, "limits_of", lambda *a: {**BIG, "up": 100})
    head = f"GET http://{PUB}/f HTTP/1.1\r\nX-Pad: {'a' * 500}\r\n\r\n".encode()
    assert _talk(path, head) == b""  # nothing came back: cut, the web server never heard it
    assert gl.reqs == [] and "CUT" in _log(cfg) and "up: daily budget" in _log(cfg)


BIG = {"rate": 60, "hostrate": 20, "conns": 16, "down": 2 << 30, "up": 200 << 20}


class _Local(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


class _Echo(socketserver.BaseRequestHandler):
    def handle(self):
        self.request.sendall(b"svc:" + self.request.recv(100))


def _local_relay(cfg, svc):
    p = relay.sock_path(cfg, svc)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    srv = _Local(p, _Echo)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


@pytest.mark.parametrize(("svc", "port"), [("model", 18793), ("report", 8192)])
def test_hfw_32_the_model_and_report_literals_go_to_their_relay_not_the_vpn(rig, svc, port):
    cfg, gl, up, path = rig
    assert relay.default_port(cfg, svc) == port
    eb.command(cfg, "set-net", ["acme", "web-vpn", f"allow=127.0.0.1:{port}"], False)
    srv = _local_relay(cfg, svc)
    try:
        out = _connect(path, f"127.0.0.1:{port}", b"hi")
    finally:
        srv.shutdown()
        srv.server_close()
    assert out.startswith(b"HTTP/1.1 200 Connection established") and out.endswith(b"svc:hi")
    assert gl.heads == []  # nothing went to gluetun, no DoH, no tunnel
    row = next(r for r in _rows(cfg) if r["verdict"] == "ALLOW")  # still counted and logged
    assert row["bytes_up"] == 2 and row["bytes_down"] == 6 and f"{svc} relay" in _log(cfg)


def test_hfw_33_only_the_exact_allow_literal_of_those_two_ports_is_local(rig):
    cfg, gl, up, path = rig
    for allow, target in (
        ("", "127.0.0.1:18793"),  # no allow= literal: refused (port rules), as before
        ("127.0.0.1:9999", "127.0.0.1:9999"),  # a literal, but not the model/report port
        ("192.0.2.1:18793", "192.0.2.1:18793"),  # the model port on another address
    ):
        eb.command(
            cfg, "set-net", ["acme", "web-vpn", *([f"allow={allow}"] if allow else [])], False
        )
        out = _connect(path, target)
        assert out.startswith(b"HTTP/1.1 403"), (allow, out)
    eb.command(cfg, "set-net", ["acme", "web-vpn", "allow=127.0.0.1:8192"], False)
    out = _talk(path, b"GET http://127.0.0.1:8192/ HTTP/1.1\r\n\r\n")  # plain http: never local
    assert out.startswith(b"HTTP/1.1 403") and gl.heads == []


def test_hfw_34_a_missing_relay_is_a_503_never_the_vpn(rig):
    cfg, gl, up, path = rig
    eb.command(cfg, "set-net", ["acme", "web-vpn", "allow=127.0.0.1:18793"], False)
    out = _connect(path, "127.0.0.1:18793")
    assert out.startswith(b"HTTP/1.1 503") and b"model-down" in out and gl.heads == []


def test_hfw_35_a_wrong_upstream_password_is_a_407_and_nothing_else_goes_through(rig):
    cfg, gl, up, path = rig
    gl.password = gl.password[::-1] + "x"  # the fake gluetun now refuses what the broker sends
    out = _connect(path, f"{PUB}:443")
    assert b"200" not in out.split(b"\r\n")[0] and gl.heads and gl.reqs == []


# ---- strict heads and one request per connection, through the broker ----


def test_hfw_40_a_bare_cr_in_a_header_is_a_400_and_leaves_a_row(rig):
    cfg, gl, up, path = rig
    req = f"GET http://{PUB}/ HTTP/1.1\r\nX-A: 1\rHost: evil.example\r\n\r\n".encode()
    assert _talk(path, req).startswith(b"HTTP/1.1 400")
    assert gl.heads == [] and gl.reqs == []  # never reached gluetun or the origin
    row = _rows(cfg)[-1]
    assert (row["verdict"], row["kind"], row["method"], row["host"], row["port"]) == (
        "DENY",
        "HTTP",
        "GET",
        PUB,
        80,
    )
    assert "control character" in row["why"]


@pytest.mark.parametrize(
    "hdrs",
    [
        "Content-Length: 4\r\nTransfer-Encoding: chunked",
        "Host: a\r\nHost: b",
        "X-A: a\x00b",
        "Transfer-Encoding: gzip",
    ],
)
def test_hfw_41_smuggling_shapes_are_refused_before_any_dial(rig, hdrs):
    cfg, gl, up, path = rig
    req = f"GET http://{PUB}/ HTTP/1.1\r\n{hdrs}\r\n\r\n".encode()
    assert _talk(path, req).startswith(b"HTTP/1.1 400")
    assert gl.heads == [] and _rows(cfg)[-1]["verdict"] == "DENY"


def test_hfw_42_a_refusal_row_of_an_unknown_target_and_a_junk_method(rig):
    cfg, gl, up, path = rig
    out = _talk(path, b"get http://h.io/ HTTP/1.1\r\n\r\n")
    assert out.startswith(b"HTTP/1.1 400")
    row = _rows(cfg)[-1]
    assert (row["verdict"], row["method"], row["port"]) == ("DENY", "?", 0)


def test_hfw_43_a_pipelined_pair_with_an_upgrade_header_gets_one_response(rig):
    cfg, gl, up, path = rig
    one = f"GET http://{PUB}/a HTTP/1.1\r\nUpgrade: x\r\n\r\n".encode()
    two = f"GET http://{PUB}/b HTTP/1.1\r\n\r\n".encode()
    out = _talk(path, one + two)
    # closing over the unread second request may reset the socket before the reply is read
    assert out.count(b"HTTP/1.1 ") <= 1 and out[:12] in (b"", b"HTTP/1.1 200")
    time.sleep(0.2)
    assert len(gl.reqs) == 1 and b"/b" not in gl.reqs[0]
    assert len([r for r in _rows(cfg) if r["verdict"] == "ALLOW"]) == 1


def test_hfw_44_a_plain_pipelined_pair_gets_one_response(rig):
    cfg, gl, up, path = rig
    one = f"GET http://{PUB}/a HTTP/1.1\r\n\r\n".encode()
    out = _talk(path, one + one)
    time.sleep(0.2)
    assert out.count(b"HTTP/1.1 ") <= 1 and len(gl.reqs) == 1


def test_hfw_45_an_upgrade_the_origin_does_not_switch_is_relayed_once_and_ends(rig, monkeypatch):
    cfg, gl, up, path = rig
    monkeypatch.setattr(_Web, "handle", _no_switch)
    one = f"GET http://{PUB}/a HTTP/1.1\r\nUpgrade: websocket\r\n\r\n".encode()
    out = _talk(path, one, b"GET /b HTTP/1.1\r\n\r\n")
    assert out.count(b"HTTP/1.1 ") <= 1 and len(gl.reqs) == 1
    assert "upgrade refused" in _log(cfg)


def _no_switch(self):
    gl = self.server
    gl.heads.append(_head(self.rfile))
    self.wfile.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
    first = self.rfile.read(1)
    gl.reqs.append(first + _head(self.rfile))
    self.wfile.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")


def test_hfw_46_a_silent_or_closing_origin_ends_the_upgrade(rig, monkeypatch):
    cfg, gl, up, path = rig
    monkeypatch.setattr(eb, "HEADER_S", 0.3)
    monkeypatch.setattr(_Web, "handle", _silent)
    one = f"GET http://{PUB}/a HTTP/1.1\r\nUpgrade: websocket\r\n\r\n".encode()
    assert _talk(path, one, wait=1.5) == b""
    monkeypatch.setattr(_Web, "handle", _closing)
    assert _talk(path, one, wait=1.5) == b""


def _silent(self):
    self.server.heads.append(_head(self.rfile))
    self.wfile.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
    time.sleep(0.8)


def _closing(self):
    self.server.heads.append(_head(self.rfile))
    self.wfile.write(b"HTTP/1.1 200 Connection established\r\n\r\n")


class _Tk:
    host, port = "h.io", 80

    def __init__(self, why=""):
        self.why, self.charged = why, []

    def charge(self, n, outbound):
        self.charged.append((n, outbound))
        return self.why


def _switching(reply, tk):
    """Drive `_Handler._switching` on a socketpair as the origin; returns (ok, sent to cell)."""
    import io

    a, b = socket.socketpair()
    logs, sent = [], io.BytesIO()
    h = eb._Handler.__new__(eb._Handler)
    h.server = SimpleNamespace(log=lambda *x: logs.append(x))
    h.wfile = sent
    b.sendall(reply)
    b.close()
    ok = h._switching(a, tk)
    a.close()
    return ok, sent.getvalue(), logs


def test_hfw_47_switching_counts_the_origins_answer_down_and_relays_it():
    tk = _Tk()
    ok, sent, _ = _switching(b"HTTP/1.1 101 Switching Protocols\r\n\r\n", tk)
    assert ok and sent.startswith(b"HTTP/1.1 101") and tk.charged == [(len(sent), False)]


def test_hfw_48_switching_an_origin_that_closes_without_a_word_is_not_a_switch():
    tk = _Tk()
    ok, sent, logs = _switching(b"", tk)  # EOF at once: nothing to count or relay
    assert not ok and sent == b"" and tk.charged == [] and "upgrade refused" in logs[0][2]


def test_hfw_49_switching_cut_by_the_limits_relays_nothing():
    tk = _Tk("down: daily budget used up")
    ok, sent, logs = _switching(b"HTTP/1.1 101 Switching Protocols\r\n\r\n", tk)
    assert not ok and sent == b"" and logs == [("CUT", "h.io:80", "down: daily budget used up")]
