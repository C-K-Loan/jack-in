"""`cct/proxyshared.py`: what the cell proxies and their callers share."""

from __future__ import annotations

import gzip
import json
import os
import socket
import struct
import subprocess
import sys

import pytest
from conftest import wait_for

from cct import proxyshared
from cct.config import Config
from cct.errors import CctError

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def test_ps_01_addresses(tmp_path):
    assert proxyshared.loopback("127.0.0.1") and proxyshared.loopback("::1")
    assert not proxyshared.loopback("192.0.2.1") and not proxyshared.loopback("localhost")
    assert proxyshared.listen_addr(" 127.0.0.1:19000 ") == ("127.0.0.1", 19000)
    for bad in ("192.0.2.1:80", "127.0.0.1", "127.0.0.1:0", "127.0.0.1:70000", "127.0.0.1:x"):
        with pytest.raises(CctError, match="is not a loopback host:port"):
            proxyshared.listen_addr(bad)
    env = {"HOME": str(tmp_path), "CCT_DIR": str(tmp_path / "cct")}
    assert proxyshared.addr_of(Config.from_env(env)) == proxyshared.DEFAULT_ADDR
    env["CCT_SANDBOX_PROXY"] = "127.0.0.1:19001"
    assert proxyshared.addr_of(Config.from_env(env)) == "127.0.0.1:19001"


def test_ps_02_port_free():
    with socket.socket() as held:
        held.bind(("127.0.0.1", 0))
        held.listen()
        port = held.getsockname()[1]
        assert not proxyshared.port_free("127.0.0.1", port)
    assert proxyshared.port_free("127.0.0.1", port)
    assert isinstance(proxyshared.port_free("::1", port), bool)


def test_ps_03_png_size():
    head = b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR"
    assert proxyshared.png_size(head + struct.pack(">II", 3, 4)) == (3, 4)
    assert proxyshared.png_size(b"nope") == (0, 0)
    assert proxyshared.png_size(head) == (0, 0)


def test_ps_04_budget_counts_per_day_and_survives_a_restart(tmp_path):
    path = str(tmp_path / "egress" / "budget.json")
    budget = proxyshared.Budget(path, 2, 100)
    assert budget.charge(60) == ""
    assert "daily token budget" in budget.charge(60)
    assert proxyshared.Budget(path, 2, 100).charge(1) == ""
    assert "daily request budget" in budget.charge(1)
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    assert (data["requests"], data["tokens"]) == (2, 61)
    data["day"] = "2000-01-01"
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh)
    assert budget.charge(100) == ""
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("not json")
    assert budget.charge(100) == ""


def test_ps_05_rotate_keeps_the_old_log_compressed(tmp_path, monkeypatch):
    path = tmp_path / "cell.log"
    assert proxyshared.rotate(str(path)) == ""  # no file
    path.write_bytes(b"one line\n")
    assert proxyshared.rotate(str(path)) == ""  # under LOG_MAX
    with monkeypatch.context() as m:

        def refuse(src, dst):
            raise OSError("lost the race")

        m.setattr(proxyshared.os, "rename", refuse)
        assert proxyshared.rotate(str(path), 1) == ""
    monkeypatch.setattr(proxyshared, "LOG_MAX", 1)
    kept = proxyshared.rotate(str(path))
    with gzip.open(kept, "rb") as fh:
        assert fh.read() == b"one line\n"
    assert os.listdir(tmp_path) == [os.path.basename(kept)]


def test_ps_06_importing_it_loads_no_http_server():
    code = (
        f"import sys; sys.path.insert(0, {REPO!r}); import cct.proxyshared; "
        "print('http.server' in sys.modules)"
    )
    env = {k: v for k, v in os.environ.items() if k != "COVERAGE_PROCESS_START"}
    r = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True, env=env
    )
    assert r.stdout.strip() == "False"


def test_ps_20_the_look_secret_is_one_private_file_only_the_creator_makes(tmp_path):
    d = str(tmp_path / "cct")
    assert proxyshared.look_secret(d) == "" and not os.path.exists(d)  # a reader makes nothing
    got = proxyshared.look_secret(d, create=True)
    path = os.path.join(d, "boxproxy", "look.key")
    assert len(got) == 64 and os.stat(path).st_mode & 0o777 == 0o600
    assert proxyshared.look_secret(d) == got == proxyshared.look_secret(d, create=True)
    assert os.listdir(os.path.dirname(path)) == ["look.key"]  # no temp file stays


def test_ps_21_a_look_file_others_can_read_is_no_secret(tmp_path):
    d = str(tmp_path)
    assert proxyshared.look_secret(d, create=True)
    path = os.path.join(d, "boxproxy", "look.key")
    os.chmod(path, 0o644)
    assert proxyshared.look_secret(d) == ""
    with pytest.raises(PermissionError, match="delete it"):
        proxyshared.look_secret(d, create=True)


def test_ps_22_two_creators_agree_on_the_first_secret(tmp_path, monkeypatch):
    d = str(tmp_path)
    first = proxyshared.look_secret(d, create=True)
    monkeypatch.setattr(proxyshared.os.path, "lexists", lambda _p: False)  # it looked too early
    assert proxyshared.look_secret(d, create=True) == first


def test_ps_cap_extra_connections_are_closed_and_the_slot_comes_back():
    """B14: past `max_connections` a client is dropped; a finished handler frees its slot."""
    import http.server
    import threading

    gate, inside = threading.Event(), threading.Event()

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            inside.set()
            assert gate.wait(10)
            self.send_response(204)
            self.end_headers()

        def log_message(self, *a):
            return

    class S(proxyshared.ConnectionCap, http.server.ThreadingHTTPServer):
        max_connections = 1
        daemon_threads = True

    srv = S(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    port = srv.server_address[1]
    req = b"GET / HTTP/1.0\r\n\r\n"
    try:
        first = socket.create_connection(("127.0.0.1", port), timeout=5)
        first.sendall(req)
        assert inside.wait(5)
        with socket.create_connection(("127.0.0.1", port), timeout=5) as second:
            assert second.recv(10) == b""  # over the cap: closed without an answer
        gate.set()
        assert first.recv(100).startswith(b"HTTP/1.0 204")
        first.close()

        def third() -> bool:
            with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
                s.sendall(req)
                return s.recv(100).startswith(b"HTTP/1.0 204")

        wait_for(third, desc="the slot is released when the handler thread ends")
    finally:
        srv.shutdown()
        srv.server_close()


def test_ps_deadline_a_dripping_client_loses_its_slot_and_another_cell_is_served():
    """B14: one byte now and then beats the per-read timeout; the whole-request clock does not."""
    import http.server
    import threading
    import time

    class H(proxyshared.RequestDeadline, http.server.BaseHTTPRequestHandler):
        timeout = 5.0  # per read: the dripper never trips this
        deadline_s = 0.5

        def do_POST(self):
            body = self.read_body(int(self.headers.get("Content-Length") or 0))
            self.send_response(204 if body is not None else 400)
            self.end_headers()

        def log_message(self, *a):
            return

    class S(proxyshared.ConnectionCap, http.server.ThreadingHTTPServer):
        max_connections = 1
        daemon_threads = True

    srv = S(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    port = srv.server_address[1]
    try:
        drip = socket.create_connection(("127.0.0.1", port), timeout=10)
        drip.sendall(b"POST / HTTP/1.0\r\nContent-Length: 100\r\n\r\n")  # headers in, body drips
        t0 = time.monotonic()
        closed = False
        while time.monotonic() - t0 < 10 and not closed:
            try:
                drip.sendall(b"x")
                drip.settimeout(0.05)
                closed = drip.recv(100) == b""  # the server's answer or its close ends the wait
            except OSError as e:  # a timeout: drip on; anything else: the server cut us off
                closed = not isinstance(e, TimeoutError)
        assert closed and time.monotonic() - t0 < 5  # cut off near deadline_s, not after 100 bytes
        drip.close()

        def another() -> bool:
            with socket.create_connection(("127.0.0.1", port), timeout=5) as ok:
                ok.sendall(b"POST / HTTP/1.0\r\nContent-Length: 2\r\n\r\nhi")
                return ok.recv(100).startswith(b"HTTP/1.0 204")

        wait_for(another, desc="the slot is free again: another cell gets an answer")
    finally:
        srv.shutdown()
        srv.server_close()


def test_ps_handle_error_hides_a_client_that_left_but_not_a_bug():
    seen = []

    class Base:
        def handle_error(self, request, client_address):
            seen.append(type(sys.exc_info()[1]).__name__)

    class S(proxyshared.ConnectionCap, Base):
        pass

    srv = S.__new__(S)
    for exc in (TimeoutError("slow"), ValueError("bug")):
        try:
            raise exc  # noqa: TRY301
        except Exception:
            srv.handle_error(None, ("127.0.0.1", 1))
    assert seen == ["ValueError"]
