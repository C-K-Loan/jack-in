"""cct-boxproxy (Sandboxie wrapper slice W4): schema, gates, pinned ssh, rate limits, allowlist.

A REAL loopback server and a FAKE ssh endpoint: a local executable that stands in for `ssh`, reads
the proxy's own known_hosts line, answers `Host key verification failed.` (rc 255) when the key it
"presents" is not the pinned one, and otherwise plays boxd's one-line reply. A guard makes any
socket connect to a non-loopback address fail the test, so nothing leaves this machine."""

import base64
import hashlib
import http.client
import http.server
import importlib
import json
import os
import socket
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import ModuleType
from typing import ClassVar

import pytest
from conftest import CCT_BIN, REPO

from cct import cli, egressbroker, isolation, orgs, plugins, proxyshared, settings
from cct.config import Config
from cct.errors import EXIT_BLOCKED, EXIT_FAILED, EXIT_USAGE, CctError
from plugins.sbie import boxproxy, sbienames, sbieschema

PIN = "AAAAC3NzaC1lZDI1NTE5AAAAIWindowsPinnedKey"
LINUX = "AAAAC3NzaC1lZDI1NTE5AAAAILinuxHostKeyOther"
KEY = "-----BEGIN FAKE KEY-----\nsecret-material\n-----END FAKE KEY-----\n"
PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 32

FAKE_SSH = """#!{py}
import json, os, sys, time
args = sys.argv[1:]
cfg = json.load(open(os.environ["FAKE_SSH_CFG"]))
opts = [args[i + 1] for i, a in enumerate(args) if a == "-o"]
kh = [o.split("=", 1)[1] for o in opts if o.startswith("UserKnownHostsFile=")][0]
key = args[args.index("-i") + 1]
line = sys.stdin.read()
row = {{"args": args, "stdin": line, "key_mode": oct(os.stat(key).st_mode & 0o777),
        "key_text": open(key).read()}}
open(cfg["log"], "a").write(json.dumps(row) + "\\n")
if open(kh).read().split()[-1] != cfg["server_key"]:
    sys.stderr.write("Host key verification failed.\\n")
    sys.exit(255)
time.sleep(cfg.get("sleep", 0))
sys.stderr.write(cfg.get("stderr", ""))
if "raw_hex" in cfg:
    sys.stdout.buffer.write(bytes.fromhex(cfg["raw_hex"]))
    sys.exit(0)
if "big" in cfg:
    try:
        sys.stdout.write("x" * cfg["big"])
        sys.stdout.flush()
    except BrokenPipeError:
        pass
    sys.exit(0)
reply = cfg.get("reply")
reply = cfg.get("replies", {{}}).get(json.loads(line)["verb"], reply)
if reply is None:
    reply = json.dumps({{"ok": True, "verb": json.loads(line)["verb"]}}) + "\\n"
sys.stdout.write(reply)
sys.exit(cfg.get("rc", 0))
"""

# The user's one profile line, as a dict (a SECRET-named kwarg trips ruff S106)
BUSY = sbienames.code("user_busy")
PROFILE_SECRET = {"CCT_SECRET_CMD": "secret-tool get"}


@pytest.fixture(autouse=True)
def only_loopback(monkeypatch):
    real = socket.socket.connect

    def guard(self, addr):
        host = addr[0] if isinstance(addr, tuple) else ""
        assert host in ("127.0.0.1", "::1", "localhost"), f"non-loopback connect: {addr!r}"
        return real(self, addr)

    monkeypatch.setattr(socket.socket, "connect", guard)


@pytest.fixture
def sbie(tmp_path, monkeypatch):
    """Load the sbie plugin the way cli.main does, and forget it again afterwards."""
    monkeypatch.setattr(plugins, "SUBCOMMANDS", {})
    monkeypatch.setattr(plugins, "_loaded", set())
    before = set(sys.modules)
    plugins.load(_cfg(tmp_path, CCT_PLUGINS="sbie"))
    importlib.import_module("cct_plugin_sbie.boxproxy")
    yield
    for mod in [m for m in set(sys.modules) - before if m.startswith("cct_plugin_")]:
        del sys.modules[mod]


def _cfg(tmp_path, **env):
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    return Config.from_env(
        {
            "HOME": str(home),
            "PATH": "/usr/bin:/bin",
            "CCT_TEST_MODE": "1",
            "CCT_DIR": str(tmp_path / "cct"),
            **env,
        }
    )


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class Fake:
    """The fake ssh endpoint's knobs and what it saw."""

    def __init__(self, tmp_path, monkeypatch):
        self.cfg_file, self.log = tmp_path / "fake-ssh.json", tmp_path / "fake-ssh.log"
        self.bin = tmp_path / "fake-ssh"
        self.bin.write_text(FAKE_SSH.format(py=sys.executable))
        self.bin.chmod(0o755)
        self.set()
        monkeypatch.setenv("FAKE_SSH_CFG", str(self.cfg_file))

    def set(self, **kw):
        base = {"log": str(self.log), "server_key": PIN}
        self.cfg_file.write_text(json.dumps({**base, **kw}))

    def calls(self):
        return (
            [json.loads(x) for x in self.log.read_text().splitlines()] if self.log.exists() else []
        )


@pytest.fixture
def env(tmp_path, monkeypatch):
    made = []
    clock = Clock()
    fake = Fake(tmp_path, monkeypatch)
    gpu = {"state": {"gpu": {"os": "windows"}, "hold": None}, "n": 0, "boom": None}

    def gpu_fetch():
        gpu["n"] += 1
        if gpu["boom"]:
            raise gpu["boom"]
        return gpu["state"]

    def start(key_source=lambda: KEY, pinned=True, **cfg_env):
        cfg = _cfg(tmp_path, CCT_BOXPROXY_SSH="boxrpc@192.0.2.192", **cfg_env)
        kh = tmp_path / "cct" / "boxproxy" / "known_hosts"
        if pinned:
            kh.parent.mkdir(parents=True, exist_ok=True)
            kh.write_text(f"host-w ssh-ed25519 {PIN}\n")
        srv = boxproxy.Proxy(
            cfg,
            ("127.0.0.1", 0),
            gpu_fetch=gpu_fetch,
            key_source=key_source,
            ssh_bin=str(fake.bin),
            clock=clock,
        )
        threading.Thread(
            target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        ).start()
        made.append(srv)
        return srv

    class E:
        pass

    e = E()
    e.start, e.fake, e.gpu, e.clock, e.tmp = start, fake, gpu, clock, tmp_path
    yield e
    for srv in made:
        srv.shutdown()
        srv.server_close()


def _post(srv, body, path="/v1/box", method="POST", headers=None):
    raw = body if isinstance(body, bytes) else json.dumps(body).encode()
    c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=10)
    c.request(
        method, path, body=raw, headers={"Content-Type": "application/json", **(headers or {})}
    )
    r = c.getresponse()
    data = r.read()
    c.close()
    return r.status, (json.loads(data) if data else {})


def _audit(srv):
    path = os.path.join(srv.cfg.cct_dir, "boxproxy", "audit.log")
    return [json.loads(x) for x in open(path, encoding="utf-8")]


VALID = [
    {"verb": "status"},
    {"verb": "items"},
    {"verb": "install", "item": "7-Zip 24.09", "box": "Cell_01"},
    {"verb": "install", "item": "setup.v2", "box": "Cell_08", "mode": "manual"},
    {"verb": "launch", "box": "Cell_01", "relpath": "App\\bin/app.exe"},
    {"verb": "procs", "box": "Cell_01"},
    {"verb": "kill", "box": "Cell_01"},
    {"verb": "kill", "box": "Cell_01", "pid": 4242},
    {"verb": "ui", "box": "Cell_01"},
    {"verb": "ui", "box": "Cell_01", "hwnd": 131074},
    {"verb": "act", "box": "Cell_01", "element": "e:12.3", "action": "invoke"},
    {"verb": "act", "box": "Cell_01", "element": "e1", "action": "set_text", "value": "D:\\Apps"},
    {"verb": "key", "box": "Cell_01", "hwnd": 7, "combo": "alt+f4"},
    {"verb": "key", "box": "Cell_01", "hwnd": 7, "combo": "f12"},
    {"verb": "click_xy", "box": "Cell_01", "hwnd": 7, "x": 10, "y": 20},
    {"verb": "shot", "box": "Cell_01", "hwnd": 7},
    {"verb": "playnite_add", "box": "Cell_01", "relpath": "g/app.exe", "name": "My App"},
    {"verb": "reset", "box": "Cell_01"},
]

INVALID = [
    b"not json",
    b"[1]",
    {},
    {"verb": "shell"},
    {"verb": 7},
    {"verb": "status", "extra": 1},
    {"verb": "install", "box": "Cell_01"},  # item missing
    {"verb": "install", "item": "../etc", "box": "Cell_01"},
    {"verb": "install", "item": "x", "box": "Cell_01", "mode": "root"},
    {"verb": "procs", "box": "Desktop"},  # only Cell_NN exists to the tool
    {"verb": "procs", "box": "Cell_1"},
    {"verb": "procs", "box": "Cell_001"},
    {"verb": "procs", "box": "cell_01"},
    {"verb": "procs", "box": "Cell_01\n"},
    {"verb": "launch", "box": "Cell_01", "relpath": "..\\x.exe"},
    {"verb": "launch", "box": "Cell_01", "relpath": "a/../x.exe"},
    {"verb": "launch", "box": "Cell_01", "relpath": "/abs/x.exe"},
    {"verb": "launch", "box": "Cell_01", "relpath": "C:\\x.exe"},
    {"verb": "launch", "box": "Cell_01", "relpath": "a//x.exe"},
    {"verb": "launch", "box": "Cell_01", "relpath": "x.bat"},
    {"verb": "launch", "box": "Cell_01", "relpath": "x*.exe"},
    {"verb": "launch", "box": "Cell_01", "relpath": "a" * 300 + ".exe"},
    {"verb": "launch", "box": "Cell_01", "relpath": 5},
    {"verb": "launch", "box": "Cell_01", "relpath": "x.exe", "args": "/c"},  # no free args
    {"verb": "kill", "box": "Cell_01", "pid": 0},
    {"verb": "kill", "box": "Cell_01", "pid": True},
    {"verb": "kill", "box": "Cell_01", "pid": "12"},
    {"verb": "ui", "box": "Cell_01", "hwnd": 0},
    {"verb": "act", "box": "Cell_01", "element": "e", "action": "click"},
    {"verb": "act", "box": "Cell_01", "element": "e", "action": "set_text"},  # no value
    {"verb": "act", "box": "Cell_01", "element": "e", "action": "invoke", "value": "x"},
    {"verb": "act", "box": "Cell_01", "element": "bad id", "action": "invoke"},
    {
        "verb": "act",
        "box": "Cell_01",
        "element": "e",
        "action": "set_text",
        "value": "ghp_abcdefgh12345678",
    },
    {"verb": "key", "box": "Cell_01", "hwnd": 7, "combo": "win+r"},
    {"verb": "key", "box": "Cell_01", "hwnd": 7, "combo": "ctrl+v"},
    {"verb": "key", "box": "Cell_01", "combo": "enter"},  # hwnd required
    {"verb": "click_xy", "box": "Cell_01", "hwnd": 7, "x": -1, "y": 0},
    {"verb": "click_xy", "box": "Cell_01", "hwnd": 7, "x": 1, "y": 99999},
    {"verb": "shot", "box": "Cell_01"},
    {"verb": "playnite_add", "box": "Cell_01", "relpath": "g/app.exe", "name": "x;y"},
]


@pytest.mark.parametrize("req", VALID, ids=[r["verb"] + str(i) for i, r in enumerate(VALID)])
def test_box_01_the_schema_accepts_each_of_the_13_verbs(req):
    got, why = boxproxy.check_request(json.dumps(req).encode())
    assert why == "" and got == req
    assert {r["verb"] for r in VALID} == set(boxproxy.VERBS) and len(boxproxy.VERBS) == 13


@pytest.mark.parametrize("req", INVALID, ids=range(len(INVALID)))
def test_box_02_the_schema_refuses_everything_else(req):
    raw = req if isinstance(req, bytes) else json.dumps(req).encode()
    got, why = boxproxy.check_request(raw)
    assert got == {} and why


def test_box_03_typed_text_filters():
    ok = sbieschema.text_ok
    assert ok("hello world\nD:\\Apps\\x")
    assert not ok("") and not ok("a" * 257) and not ok(5)
    assert not ok("tab\there") and not ok("caf\u00e9")
    assert not ok("sk-live1234567890") and not ok("ou-abcdefghijk")
    assert not ok("A" * 24)  # a long base64/hex-looking run
    assert not ok("q7!Zx#2vB$k9&Lm@4Wp%8Rt^1Yu*3Io")  # high entropy, long
    assert ok("short q7!Z")  # high entropy but short


def test_box_04_a_request_goes_to_the_pinned_host_with_the_key_never_in_argv(env):
    srv = env.start()
    status, body = _post(srv, {"verb": "status"})
    assert (status, body) == (200, {"ok": True, "verb": "status"})
    (call,) = env.fake.calls()
    args = call["args"]
    opts = [args[i + 1] for i, a in enumerate(args) if a == "-o"]
    assert "StrictHostKeyChecking=yes" in opts and "BatchMode=yes" in opts
    assert "GlobalKnownHostsFile=/dev/null" in opts and "IdentityAgent=none" in opts
    assert (
        "HostKeyAlias=192.0.2.192" in opts
    )  # default alias = the ssh target host, never a lab name
    assert f"UserKnownHostsFile={env.tmp / 'cct' / 'boxproxy' / 'known_hosts'}" in opts
    assert args[-1] == "boxrpc@192.0.2.192" and args[args.index("-p") + 1] == "22"
    assert args[:3] == ["-F", "/dev/null", "-T"]
    assert json.loads(call["stdin"]) == {"v": 1, "verb": "status"}
    assert call["key_mode"] == "0o600" and call["key_text"] == KEY
    assert "secret-material" not in " ".join(args)
    key_path = args[args.index("-i") + 1]
    assert not os.path.exists(key_path)  # the key file is gone as soon as ssh returns
    rows = _audit(srv)
    assert rows[-1]["verdict"] == "ALLOW" and "secret-material" not in json.dumps(rows)


def test_box_05_a_linux_host_key_is_box_not_windows(env):
    env.fake.set(server_key=LINUX)  # host-c booted Linux: another key answers on .192
    srv = env.start()
    status, body = _post(srv, {"verb": "status"})
    assert status == 403 and body["error"] == sbienames.code("box_not_windows")
    assert body["detail"] == "the box host key is not the pin"
    assert len(env.fake.calls()) == 1  # ssh was tried, and ssh itself refused


def test_box_06_gpu_says_linux_or_hold_means_no_ssh_at_all(env):
    srv = env.start()
    env.gpu["state"] = {"gpu": {"os": "linux"}, "hold": None}
    assert _post(srv, {"verb": "status"})[1]["error"] == sbienames.code("box_not_windows")
    env.clock.t += 31
    env.gpu["state"] = {"gpu": {"os": "windows"}, "hold": {"reason": "training"}}
    status, body = _post(srv, {"verb": "status"})
    assert status == 403 and body["error"] == sbienames.code("user_held")
    assert env.fake.calls() == []


def test_box_07_gpu_errors_are_no_and_are_not_cached(env):
    srv = env.start()
    for boom in (OSError("down"), ValueError("junk"), KeyError("gpu")):
        env.gpu["boom"] = boom
        status, body = _post(srv, {"verb": "status"})
        assert status == 503 and body["error"] == "gpu_unknown"
    env.gpu["boom"] = None
    env.gpu["state"] = {"gpu": "linux"}  # a malformed state: no
    assert _post(srv, {"verb": "status"})[1]["error"] == "gpu_unknown"
    env.gpu["state"] = {"gpu": {"os": "windows"}}
    assert _post(srv, {"verb": "status"})[0] == 200  # the errors were not remembered


def test_box_08_the_gpu_verdict_is_cached_for_30_seconds(env):
    srv = env.start()
    for _ in range(3):
        assert _post(srv, {"verb": "status"})[0] == 200
    assert env.gpu["n"] == 1
    env.clock.t += 31
    assert _post(srv, {"verb": "status"})[0] == 200
    assert env.gpu["n"] == 2


def test_box_09_schema_refusals_are_400_and_never_reach_ssh(env):
    srv = env.start()
    for req in INVALID[3:12]:
        status, body = _post(srv, req)
        assert status == 400 and body["error"] == "bad_request" and body["detail"]
    assert _post(srv, b"not json")[0] == 400
    assert env.fake.calls() == [] and env.gpu["n"] == 0


@pytest.mark.parametrize(
    ("method", "path"),
    [("POST", "/v1/shell"), ("GET", "/v1/box"), ("PUT", "/v1/box"), ("POST", "/v1/box?x=1")],
)
def test_box_10_only_post_v1_box_is_answered(env, method, path):
    srv = env.start()
    status, body = _post(srv, {"verb": "status"}, path=path, method=method)
    assert status == 403 and body["error"] == "not_allowed"
    assert env.fake.calls() == []


def test_box_11_body_size_and_framing_rules(env):
    srv = env.start()
    assert _post(srv, b"")[0] == 400
    assert _post(srv, b"x" * (boxproxy.MAX_BODY + 1))[0] == 400
    c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=5)
    c.putrequest("POST", "/v1/box")
    c.putheader("Content-Type", "application/json")
    c.putheader("Transfer-Encoding", "chunked")
    c.putheader("Content-Length", "x")
    c.endheaders()
    assert c.getresponse().status == 411
    c.close()
    c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=5)
    c.putrequest("POST", "/v1/box")
    c.putheader("Content-Type", "application/json")
    c.putheader("Content-Length", "nope")
    c.endheaders()
    assert c.getresponse().status == 400
    c.close()


def test_box_11b_a_client_that_leaves_mid_body_gets_no_answer_and_a_whole_body_does(env):
    """Both ways of the short-body check, in every run: no timing decides either one."""
    srv = env.start()
    body = json.dumps({"verb": "status"}).encode()
    head = (
        "POST /v1/box HTTP/1.0\r\nContent-Type: application/json\r\n"
        f"Content-Length: {len(body) + 1}\r\n\r\n"
    ).encode()
    with socket.create_connection(("127.0.0.1", srv.server_address[1]), timeout=10) as s:
        s.sendall(head + body)
        s.shutdown(socket.SHUT_WR)  # one byte short, then end of stream
        assert s.recv(1) == b""  # the handler is done: it closed without a reply
    assert env.fake.calls() == []
    status, reply = _post(srv, body, headers={"Content-Type": "application/json"})
    assert status == 200 and reply["ok"] is True
    assert len(env.fake.calls()) == 1


@pytest.mark.parametrize("path", ["/v1/box", "/v1/look"])
def test_box_11b_a_web_page_may_not_call_the_box_proxy(env, path):
    """A cell with a browser may list this address too: its pages must get nothing from it."""
    srv = env.start()
    ask = {"verb": "status"}
    for origin in ("https://evil.example", "null", "", "http://localhost:3000"):
        for method in ("POST", "GET"):
            status, body = _post(srv, ask, path=path, method=method, headers={"Origin": origin})
            assert status == 403 and "web page" in body["detail"], (origin, method)
    assert _audit(srv)[-1]["verdict"] == "DENY not_allowed"
    # what a form or a no-cors fetch can say, and a post that says nothing
    for kind in ("text/plain", "application/x-www-form-urlencoded", "multipart/form-data", ""):
        status, body = _post(srv, ask, path=path, headers={"Content-Type": kind})
        assert status == 415 and "application/json" in body["detail"], kind
    assert env.fake.calls() == []
    ok = {"Content-Type": "Application/JSON; charset=utf-8"}
    assert _post(srv, ask, path=path, headers=ok)[0] not in (403, 415)


def test_box_12_rate_limits_per_verb_and_the_window_slides(env):
    srv = env.start()
    ui = {"verb": "ui", "box": "Cell_01"}
    assert [_post(srv, ui)[0] for _ in range(3)] == [200, 200, 429]
    assert _post(srv, ui)[1]["error"] == "rate_limited"
    env.clock.t += 1.1
    assert _post(srv, ui)[0] == 200
    pn = {"verb": "playnite_add", "box": "Cell_01", "relpath": "g.exe", "name": "G"}
    assert [_post(srv, pn)[0] for _ in range(6)] == [200] * 5 + [429]  # 5 a day
    rs = {"verb": "reset", "box": "Cell_01"}
    assert [_post(srv, rs)[0] for _ in range(2)] == [200, 429]  # 1 per 2 min


def test_box_13_one_session_is_one_box_and_has_a_call_cap(env, monkeypatch):
    srv = env.start()
    assert _post(srv, {"verb": "procs", "box": "Cell_01"})[0] == 200
    assert _post(srv, {"verb": "status"})[0] == 200  # no box: always fine
    status, body = _post(srv, {"verb": "procs", "box": "Cell_02"})
    assert status == 409 and body["error"] == "session_box"
    env.clock.t += boxproxy.SESSION_IDLE_S + 1  # idle: the session ends
    assert _post(srv, {"verb": "procs", "box": "Cell_02"})[0] == 200
    monkeypatch.setattr(boxproxy, "SESSION_MAX", 2)
    env.clock.t += 5
    assert _post(srv, {"verb": "status"})[0] == 200
    status, body = _post(srv, {"verb": "status"})
    assert status == 429 and body["error"] == "session_cap"


@pytest.mark.parametrize(
    "reason", ["pad_activity", "playnite_game", "gopher_watch", "stream-active"]
)
def test_box_14_user_busy_reasons_pass_through_as_a_distinct_refusal(env, reason):
    reply = json.dumps({"ok": False, "error": "user_busy", "reason": reason}) + "\n"
    env.fake.set(reply=reply)
    srv = env.start()
    status, body = _post(srv, {"verb": "launch", "box": "Cell_01", "relpath": "g.exe"})
    assert status == 403 and body["error"] == f"{BUSY}:{reason}"
    assert _audit(srv)[-1]["verdict"] == f"DENY {BUSY}:{reason}"


@pytest.mark.parametrize("reason", ["Has Space", "x" * 41, 7, None])
def test_box_15_a_weird_busy_reason_becomes_unknown(env, reason):
    env.fake.set(reply=json.dumps({"ok": False, "error": "user_busy", "reason": reason}) + "\n")
    srv = env.start()
    assert _post(srv, {"verb": "status"})[1]["error"] == f"{BUSY}:unknown"


def test_box_16_other_boxd_verdicts_are_results_not_refusals(env):
    env.fake.set(reply='{"ok": false, "error": "needs_driver"}\n')
    srv = env.start()
    assert _post(srv, {"verb": "status"}) == (200, {"ok": False, "error": "needs_driver"})
    assert "user_busy" in boxproxy.ERRORS  # shown to the cell as user_busy:<reason>


@pytest.mark.parametrize("reply", ["", "garbage\n", "[1]\n", '{"ok": "yes"}\n', '{"x": 1}\n'])
def test_box_17_a_reply_that_is_not_ok_bool_is_a_bad_reply(env, reply):
    env.fake.set(reply=reply)
    srv = env.start()
    status, body = _post(srv, {"verb": "status"})
    assert status == 502 and body["error"] == "bad_reply"


def test_box_18_ssh_failures_are_classified(env):
    srv = env.start()
    env.fake.set(rc=255, stderr="ssh: connect to host: Connection timed out\n")
    assert _post(srv, {"verb": "status"}) == (
        502,
        {"ok": False, "error": "unreachable", "detail": "ssh rc 255"},
    )
    env.fake.set(rc=1, stderr="rpc blew up\n")
    assert _post(srv, {"verb": "status"})[1]["error"] == "rpc_failed"
    env.fake.set(
        rc=255, stderr="REMOTE HOST IDENTIFICATION HAS CHANGED!\nHost key verification failed.\n"
    )
    assert _post(srv, {"verb": "status"})[1]["error"] == sbienames.code("box_not_windows")
    srv.ssh_bin = str(env.tmp / "no-such-ssh")
    assert _post(srv, {"verb": "status"})[1]["error"] == "unreachable"


def test_box_19_a_slow_box_host_times_out(env, monkeypatch):
    monkeypatch.setattr(boxproxy, "SSH_TIMEOUT_S", 0.3)
    env.fake.set(sleep=3)
    srv = env.start()
    status, body = _post(srv, {"verb": "status"})
    assert status == 504 and body["error"] == "timeout"
    assert body["detail"] == "the box host did not answer in time"


def test_box_20_no_pinned_key_file_or_no_ssh_key_is_refused(env):
    srv = env.start(pinned=False)
    assert _post(srv, {"verb": "status"})[1]["error"] == "hostkey_not_pinned"
    srv2 = env.start(key_source=lambda: "")
    status, body = _post(srv2, {"verb": "status"})
    assert status == 503 and body["error"] == "key_unavailable"
    assert env.fake.calls() == []


def test_box_21_the_ssh_key_is_read_once_and_kept_in_memory(env):
    n = []
    srv = env.start(key_source=lambda: n.append(1) or KEY)
    for _ in range(3):
        _post(srv, {"verb": "status"})
    assert len(n) == 1


def test_box_22_a_screenshot_is_archived_and_hashed(env):
    b64 = base64.b64encode(PNG).decode()
    env.fake.set(reply=json.dumps({"ok": True, "png": b64}) + "\n")  # boxd's key is `png`
    srv = env.start()
    status, body = _post(srv, {"verb": "shot", "box": "Cell_01", "hwnd": 9})
    assert status == 200 and body["png_b64"] == b64 and "png" not in body
    files = [p for d in (env.tmp / "cct" / "boxproxy" / "archive").iterdir() for p in d.iterdir()]
    assert len(files) == 1 and files[0].read_bytes() == PNG
    assert _audit(srv)[-1]["png_sha256"] == hashlib.sha256(PNG).hexdigest()


@pytest.mark.parametrize(
    "png",
    [
        None,
        "!!notbase64",
        base64.b64encode(b"GIF89a").decode(),
    ],
)
def test_box_23_a_screenshot_that_is_not_a_small_png_is_refused(env, png):
    env.fake.set(reply=json.dumps({"ok": True, "png": png}) + "\n")
    srv = env.start()
    status, body = _post(srv, {"verb": "shot", "box": "Cell_01", "hwnd": 9})
    assert status == 502 and body["error"] == "bad_reply"


def test_box_23b_oversized_replies_and_pngs_are_refused_without_the_ssh_round_trip(env):
    srv = env.start()
    status, body = srv.answer({"verb": "status"}, "x" * (boxproxy.MAX_REPLY + 1))
    assert status == 502 and body["error"] == "bad_reply" and "too large" in body["detail"]
    big = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"0" * boxproxy.MAX_PNG).decode()
    assert srv.archive_shot(big) == ""
    assert srv.archive_shot(base64.b64encode(PNG).decode()) == hashlib.sha256(PNG).hexdigest()


def test_box_24_one_install_at_a_time_and_a_cap_on_calls_in_flight(env):
    srv = env.start()
    inst = {"verb": "install", "item": "x", "box": "Cell_01"}
    assert srv.install_lock.acquire(blocking=False)  # an install is already running
    status, body = _post(srv, inst)
    assert status == 429 and body["error"] == "busy" and "install" in body["detail"]
    srv.install_lock.release()
    assert _post(srv, inst)[0] == 200  # and the lock is released again after a call
    for _ in range(boxproxy.IN_FLIGHT):
        srv.slots.acquire()
    status, body = _post(srv, {"verb": "status"})
    assert status == 429 and body["error"] == "busy"


def test_box_25_the_audit_log_has_every_decision_and_typed_text_verbatim(env):
    srv = env.start()
    req = {"verb": "act", "box": "Cell_01", "element": "e1", "action": "set_text", "value": "D:\\G"}
    _post(srv, req)
    _post(srv, {"verb": "nope"})
    rows = _audit(srv)
    assert rows[0]["req"] == req and rows[0]["verdict"] == "ALLOW" and rows[0]["status"] == 200
    assert rows[1]["verdict"] == "DENY bad_request" and rows[1]["status"] == 400


def test_box_26_the_key_dir_falls_back_without_a_runtime_dir(env, monkeypatch):
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    srv = env.start()
    assert _post(srv, {"verb": "status"})[0] == 200
    assert os.listdir(env.tmp / "cct" / "boxproxy") and not [
        f for f in os.listdir(env.tmp / "cct" / "boxproxy") if f.startswith(".boxkey-")
    ]


def test_box_27_loopback_only_listen_and_ssh_target_checks(tmp_path):
    assert boxproxy.DEFAULT_ADDR == proxyshared.BOXPROXY_DEFAULT_ADDR == "127.0.0.1:18796"
    assert boxproxy.INSTALL_TIMEOUT_S == proxyshared.BOXPROXY_INSTALL_TIMEOUT_S
    assert not {"uncproxy", "egressbroker"} & set(vars(boxproxy))  # sbie needs no cells module
    assert boxproxy.listen_addr("127.0.0.1:18796") == ("127.0.0.1", 18796)
    assert boxproxy.listen_addr("[::1]:5".replace("[", "").replace("]", "")) == ("::1", 5)
    for bad in ("0.0.0.0:18796", "192.0.2.84:18796", "localhost:1", "127.0.0.1:0", "127.0.0.1:x"):
        with pytest.raises(CctError, match="not a loopback"):
            boxproxy.listen_addr(bad)
    with pytest.raises(CctError, match="not a loopback"):
        boxproxy.Proxy(_cfg(tmp_path), ("0.0.0.0", 18796))  # noqa: S104
    cfg = _cfg(tmp_path)
    with pytest.raises(CctError, match="CCT_BOXPROXY_SSH is not set"):
        boxproxy.ssh_target(cfg)  # the shipped default is empty: no target, ever
    assert boxproxy.DEFAULT_SSH == "" and boxproxy.DEFAULT_GPU_URL == ""
    assert boxproxy.ssh_target(_cfg(tmp_path, CCT_BOXPROXY_SSH="boxrpc@192.0.2.192")) == (
        "boxrpc",
        "192.0.2.192",
        "22",
    )
    assert boxproxy.ssh_target(_cfg(tmp_path, CCT_BOXPROXY_SSH="u@host-w:2222")) == (
        "u",
        "host-w",
        "2222",
    )
    # the known_hosts alias: the configured one, else the ssh target's own host (never a lab name)
    assert boxproxy.key_alias(_cfg(tmp_path, CCT_BOXPROXY_SSH="u@host-w")) == "host-w"
    assert (
        boxproxy.key_alias(
            _cfg(tmp_path, CCT_BOXPROXY_SSH="u@host-w", CCT_BOXPROXY_KEY_ALIAS="box-w")
        )
        == "box-w"
    )
    with pytest.raises(CctError, match="CCT_BOXPROXY_SSH is not set"):
        boxproxy.key_alias(_cfg(tmp_path))
    for bad in ("boxrpc", "-oProxyCommand=x@h", "u@-h", "u@h:port"):
        with pytest.raises(CctError, match="user@host"):
            boxproxy.ssh_target(_cfg(tmp_path, CCT_BOXPROXY_SSH=bad))
    assert boxproxy.known_hosts(cfg).endswith("boxproxy/known_hosts")


def test_box_28_read_key_and_fetch_gpu(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, **PROFILE_SECRET)  # The user's profile line
    done = subprocess.CompletedProcess([], 0, stdout="  KEYDATA \n", stderr="")
    seen = []
    monkeypatch.setattr(boxproxy.subprocess, "run", lambda cmd, **kw: seen.append(cmd) or done)
    assert boxproxy.read_key(cfg) == "KEYDATA\n" and seen == [
        ["secret-tool", "get", boxproxy.DEFAULT_KEY]
    ]
    assert boxproxy.key_name(_cfg(tmp_path, CCT_BOXPROXY_KEY="hosta/box_token")) == (
        "hosta/box_token"  # a profile mapping line
    )
    done.returncode = 1
    assert boxproxy.read_key(cfg) == ""
    done.returncode, done.stdout = 0, "  \n"
    assert boxproxy.read_key(cfg) == ""

    def gone(*a, **k):
        raise OSError("no secret-tool")

    monkeypatch.setattr(boxproxy.subprocess, "run", gone)
    cfg_y = _cfg(tmp_path, CCT_BOXPROXY_KEY="x/y", **PROFILE_SECRET)
    assert boxproxy.read_key(cfg_y) == ""

    class Resp:
        def __init__(self, data):
            self.data = data

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self, n):
            return self.data

    urls = []
    monkeypatch.setattr(
        boxproxy.urllib.request,
        "urlopen",
        lambda url, timeout: urls.append(url) or Resp(b'{"a": 1}'),
    )
    assert boxproxy.fetch_gpu("https://host-a.example/state") == {"a": 1} and urls
    monkeypatch.setattr(boxproxy.urllib.request, "urlopen", lambda url, timeout: Resp(b"[1]"))
    with pytest.raises(TypeError):
        boxproxy.fetch_gpu("https://host-a.example/state")
    # the default fetch of a Proxy uses CCT_BOXPROXY_GPU_URL
    monkeypatch.setattr(
        boxproxy.urllib.request, "urlopen", lambda url, timeout: urls.append(url) or Resp(b"{}")
    )
    srv = boxproxy.Proxy(
        _cfg(
            tmp_path,
            CCT_BOXPROXY_SSH="boxrpc@192.0.2.192",
            CCT_BOXPROXY_GPU_URL="http://127.0.0.1:1/s",
        ),
        ("127.0.0.1", 0),
    )
    try:
        srv._gpu_fetch()
    finally:
        srv.server_close()
    assert urls[-1] == "http://127.0.0.1:1/s"
    srv = boxproxy.Proxy(  # the default key source is the secret provider
        _cfg(tmp_path, CCT_BOXPROXY_SSH="boxrpc@192.0.2.192", **PROFILE_SECRET), ("127.0.0.1", 0)
    )
    try:
        monkeypatch.setattr(boxproxy.subprocess, "run", lambda cmd, **kw: done)
        done.stdout = "K"
        assert srv.key() == "K\n"
    finally:
        srv.server_close()


def test_box_29_entropy_and_limiter_helpers():
    assert sbieschema._entropy("aaaa") == 0
    assert sbieschema._entropy("abcd") == 2
    clock = Clock()
    lim = boxproxy.Limiter(clock)
    assert [lim.take("reset") for _ in range(2)] == [True, False]
    clock.t += 121
    assert lim.take("reset")


def _unit_cfg(tmp_path, rc=0, **env):
    log = tmp_path / "systemctl.log"
    fake = tmp_path / "fake-systemctl"
    fake.write_text(f'#!/bin/sh\necho "$@" >> {log}\nexit {rc}\n')
    fake.chmod(0o755)
    cfg = _cfg(tmp_path, CCT_SYSTEMCTL=str(fake), XDG_CONFIG_HOME=str(tmp_path / "xdg"), **env)
    return cfg, log, tmp_path / "xdg" / "systemd" / "user" / boxproxy.UNIT


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_box_30_unit_text_is_loopback_only(tmp_path):
    cfg, _log, _unit = _unit_cfg(tmp_path, CCT_DIR=str(tmp_path / "d"))
    text = boxproxy.unit_text(cfg)
    assert 'Environment="CCT_BOXPROXY_ADDR=127.0.0.1:18796"' in text
    assert f'Environment="CCT_DIR={tmp_path / "d"}"' in text
    assert "sandbox-model box-proxy" in text and "0.0.0.0" not in text  # noqa: S104
    assert "Restart=on-failure" in text
    wild = _unit_cfg(tmp_path, CCT_BOXPROXY_ADDR="0.0.0.0:18796")[0]
    with pytest.raises(CctError, match="not a loopback"):
        boxproxy.unit_text(wild)
    assert "CCT_DIR=" not in boxproxy.unit_text(_cfg(tmp_path, CCT_DIR=""))


def test_box_31_install_writes_the_unit_and_refuses_a_taken_port(tmp_path, capsys):
    port = _free_port()
    cfg, log, unit = _unit_cfg(tmp_path, CCT_BOXPROXY_ADDR=f"127.0.0.1:{port}")
    assert boxproxy.install_unit(cfg) == 0 and f"127.0.0.1:{port}" in unit.read_text()
    assert log.read_text().splitlines() == [
        f"--user is-active --quiet {boxproxy.UNIT}",
        "--user daemon-reload",
        f"--user enable --now {boxproxy.UNIT}",
    ]
    assert "loopback only" in capsys.readouterr().out


def test_box_32_install_refuses_a_taken_port_and_reports_systemctl_failures(tmp_path):
    with socket.socket() as held:
        held.bind(("127.0.0.1", 0))
        held.listen()
        port = held.getsockname()[1]
        cfg, log, unit = _unit_cfg(tmp_path, CCT_BOXPROXY_ADDR=f"127.0.0.1:{port}", rc=3)
        with pytest.raises(CctError, match="already taken") as e:
            boxproxy.install_unit(cfg)
    assert str(port) in str(e.value) and not unit.exists()
    assert "daemon-reload" not in log.read_text()
    cfg, _log, _unit = _unit_cfg(tmp_path, CCT_BOXPROXY_ADDR=f"127.0.0.1:{_free_port()}", rc=1)
    with pytest.raises(CctError, match="could not enable"):
        boxproxy.install_unit(cfg)


def test_box_33_serve_refuses_a_taken_port_and_runs_otherwise(tmp_path, monkeypatch):
    with socket.socket() as held:
        held.bind(("127.0.0.1", 0))
        held.listen()
        cfg = _cfg(
            tmp_path,
            CCT_BOXPROXY_SSH="boxrpc@192.0.2.192",
            CCT_BOXPROXY_ADDR=f"127.0.0.1:{held.getsockname()[1]}",
        )
        with pytest.raises(CctError, match="cannot listen"):
            boxproxy.serve(cfg)
    monkeypatch.setattr(boxproxy.Proxy, "serve_forever", lambda self: None)
    assert (
        boxproxy.serve(
            _cfg(
                tmp_path,
                CCT_BOXPROXY_SSH="boxrpc@192.0.2.192",
                CCT_BOXPROXY_ADDR=f"127.0.0.1:{_free_port()}",
            )
        )
        == 0
    )


def test_box_34_cli_verbs(tmp_path, monkeypatch, capsys, sbie):
    cfg, _log, _unit = _unit_cfg(tmp_path)
    assert cli.cmd_sandbox_model(cfg, ["box-proxy-unit"]) == 0
    assert "ExecStart=" in capsys.readouterr().out
    assert cli.cmd_sandbox_model(cfg, ["box-proxy-unit", "show"]) == 0
    assert cli.cmd_sandbox_model(cfg, ["box-allow"]) == 0
    out = capsys.readouterr().out
    assert "allow=127.0.0.1:18796" in out and "human-only" in out
    seen = []
    loaded = sys.modules["cct_plugin_sbie.boxproxy"]  # the copy the loader's handler imports
    monkeypatch.setattr(loaded, "install_unit", lambda c: seen.append("i") or 0)
    monkeypatch.setattr(loaded, "serve", lambda c: seen.append("s") or 0)
    assert cli.cmd_sandbox_model(cfg, ["box-proxy-unit", "install"]) == 0
    assert cli.cmd_sandbox_model(cfg, ["box-proxy"]) == 0
    assert seen == ["i", "s"]
    for bad in (["box-proxy", "install"], ["box-proxy-unit", "rm"], ["box-allow", "x"]):
        with pytest.raises(CctError, match=r"usage: cct sandbox-model \["):
            cli.cmd_sandbox_model(cfg, bad)


@pytest.mark.parametrize("sub", ["box-proxy-unit", "box-allow"])
def test_box_35_without_the_plugin_the_verbs_refuse_and_name_it(tmp_path, monkeypatch, sub):
    monkeypatch.setattr(plugins, "SUBCOMMANDS", {})
    with pytest.raises(CctError, match=r"needs plugin 'sbie'.*CCT_PLUGINS") as e:
        cli.cmd_sandbox_model(_cfg(tmp_path), [sub])
    assert e.value.exit_code == EXIT_USAGE


def test_box_36_the_unit_command_line_runs_with_the_plugin_enabled(iso):
    """The live unit's `cct sandbox-model box-allow`/`box-proxy-unit` as a real process."""
    off = iso.run("sandbox-model", "box-allow", check=None)
    assert off.returncode == EXIT_USAGE and "needs plugin 'sbie'" in off.stderr
    on = iso.run("sandbox-model", "box-proxy-unit", env={"CCT_PLUGINS": "sbie"})
    assert "sandbox-model box-proxy\n" in on.stdout


@pytest.mark.parametrize(("sub", "plugin"), [("box-proxy", "sbie")])
def test_box_36b_a_service_verb_without_its_plugin_ends_quietly_for_systemd(iso, sub, plugin):
    """Restart=on-failure: a non-zero exit here restarted the unit every 5 s for good (#1376)."""
    r = iso.run("sandbox-model", sub, check=None)
    assert r.returncode == 0 and r.stdout == ""
    assert "NOT running" in r.stderr and f"Add {plugin} to CCT_PLUGINS" in r.stderr
    assert len(r.stderr.strip().splitlines()) == 1


@pytest.mark.parametrize(("sub", "plugin"), [("box-proxy", "sbie")])
def test_box_36c_an_enabled_but_missing_plugin_fails_and_names_the_folder(
    tmp_path, monkeypatch, sub, plugin
):
    """A broken install must show as a failed unit, never as a quiet exit 0."""
    monkeypatch.setattr(plugins, "SUBCOMMANDS", {})
    monkeypatch.setattr(plugins, "_REPO_PLUGINS", tmp_path / "repo-plugins")
    cfg = _cfg(tmp_path, CCT_PLUGINS=f"home, {plugin}")
    with pytest.raises(CctError, match="its folder is missing") as e:
        cli.cmd_sandbox_model(cfg, [sub])
    assert e.value.exit_code == EXIT_FAILED
    assert str(tmp_path / "repo-plugins" / plugin) in str(e.value)
    assert f"Add {plugin}" not in str(e.value)
    # a security plugin put there would be refused, so the message must not send anyone there
    assert str(Path(cfg.cct_dir) / "plugins") not in str(e.value)


@pytest.mark.parametrize(("sub", "plugin"), [("box-proxy", "sbie")])
def test_box_36d_a_copy_in_the_host_plugin_dir_fails_and_names_it(iso, sub, plugin):
    """Security plugins load from the repo only (#1392): a host copy fails the unit."""
    d = Path(iso.env["CCT_DIR"]) / "plugins" / plugin
    d.mkdir(parents=True)
    r = iso.run("sandbox-model", sub, check=None, env={"CCT_PLUGINS": plugin})
    assert r.returncode != 0
    assert f"plugin '{plugin}'" in r.stderr and str(d) in r.stderr


@pytest.mark.parametrize("plugin", ["sbie"])
def test_box_36e_an_enabled_but_broken_plugin_fails_and_names_its_folder(
    tmp_path, monkeypatch, plugin
):
    """`main` loads the plugins before any verb, so this refusal is what the unit ends with."""
    d = tmp_path / "repo-plugins" / plugin
    d.mkdir(parents=True)
    (d / "__init__.py").write_text(
        f'PLUGIN = {{"name": "{plugin}", "version": "1"}}\nimport no_such_module_here\n'
    )
    # a valid plugin.json, so the loader's manifest check passes and the import itself fails
    requires = {"python": {"stdlib": True}, "host": {"os": ["linux", "macos"]}}
    manifest = {"name": plugin, "version": "1", "description": plugin, "requires": requires}
    (d / "plugin.json").write_text(json.dumps(manifest))
    monkeypatch.setattr(plugins, "_REPO_PLUGINS", d.parent)
    monkeypatch.setattr(plugins, "_loaded", set())
    monkeypatch.setattr(sys, "meta_path", list(sys.meta_path))
    stale = f"cct_plugin_{plugin}"  # a stand-in, so the removal runs with no earlier test
    monkeypatch.setitem(sys.modules, stale, ModuleType(stale))
    for mod in [m for m in sys.modules if m.split(".")[0] == stale]:
        monkeypatch.delitem(sys.modules, mod)  # also the real one, if an earlier test loaded it
    with pytest.raises(CctError, match="no_such_module_here") as e:
        plugins.load(_cfg(tmp_path, CCT_PLUGINS=plugin))
    assert e.value.exit_code != 0
    assert f"plugin '{plugin}'" in str(e.value) and str(d) in str(e.value)


def test_box_37_only_the_declared_seams_can_be_served_and_only_once(monkeypatch):
    monkeypatch.setattr(plugins, "SUBCOMMANDS", {})
    api = plugins.PluginApi("demo", {"subcommands": ["sandbox-model box-allow"]})
    api.add_subcommand("sandbox-model", "box-allow", print)
    for verb, sub in (("sandbox-model", "box-allow"), ("sandbox-model", "show"), ("send", "x")):
        with pytest.raises(CctError, match="not a free core seam"):
            api.add_subcommand(verb, sub, print)


def test_box_38_a_child_in_a_sandbox_cwd_measures_the_plugin(tmp_path):
    """The plugins/ coverage source works where the unit runs: another cwd, the loader's name."""
    import coverage

    data = tmp_path / ".cov"
    env = {
        "HOME": str(tmp_path),
        "CCT_DIR": str(tmp_path / "cct"),
        "CCT_TEST_MODE": "1",
        "CCT_PLUGINS": "sbie",
        "PATH": os.environ["PATH"],
        "PYTHONPATH": REPO,
        "COV_PLUGINS_ROOT": REPO,
        "COVERAGE_PROCESS_START": os.path.join(REPO, "pyproject.toml"),
        "COVERAGE_FILE": str(data),
    }
    argv = [sys.executable, CCT_BIN, "sandbox-model", "box-allow"]
    subprocess.run(argv, env=env, cwd=tmp_path, check=True, capture_output=True, timeout=60)
    seen = set()
    for f in tmp_path.glob(".cov.*"):
        got = coverage.CoverageData(str(f))
        got.read()
        seen |= set(got.measured_files())
    assert os.path.join(REPO, "plugins", "sbie", "boxproxy.py") in seen


# --- the broker row: only through the human-only gated set-net ---------------------------------


def _cell(tmp_path, monkeypatch):
    monkeypatch.setattr(isolation, "_not_human", lambda cfg: "")
    cfg = _cfg(tmp_path)
    orgs.add_org_file(cfg, "acme")
    settings.set_value(cfg, "fleet", "f1", "isolation", {"state": "on", "model": "local"})
    return cfg


def test_box_35_the_broker_row_comes_only_from_the_human_gated_set_net(tmp_path, monkeypatch):
    cfg = _cell(tmp_path, monkeypatch)
    row = f"allow={boxproxy.DEFAULT_ADDR}"
    monkeypatch.setattr(isolation, "_not_human", lambda cfg: "under an agent")
    with pytest.raises(CctError, match="only the human") as e:  # an agent: refused
        egressbroker.command(cfg, "set-net", ["acme", "allowlist", row], False, fleet="f1")
    assert e.value.exit_code == EXIT_BLOCKED
    for key, val in (("net", '{"mode":"allowlist","allow":["127.0.0.1:18796"]}'),):
        with pytest.raises(CctError, match="cct org set-net") as e:  # the generic writer: refused
            settings.command(cfg, ["--fleet", "f1", "set", key, val, "--json"])
        assert e.value.exit_code == EXIT_BLOCKED
    assert egressbroker.effective(cfg, "acme", "f1")["mode"] == "none"  # nothing was written
    monkeypatch.setattr(isolation, "_not_human", lambda cfg: "")  # the human: allowed
    assert egressbroker.command(cfg, "set-net", ["acme", "allowlist", row], False, fleet="f1") == 0
    st = egressbroker.effective(cfg, "acme", "f1")
    assert st == {"mode": "allowlist", "allow": ["127.0.0.1:18796"]}


def test_box_35b_the_line_to_paste_holds_only_a_loopback_address(tmp_path):
    assert "allow=127.0.0.1:18796 " in boxproxy.allow_hint(_cfg(tmp_path))
    with pytest.raises(CctError, match="loopback"):
        boxproxy.allow_hint(_cfg(tmp_path, CCT_BOXPROXY_ADDR="192.0.2.7:80; id"))


def test_box_36_with_the_row_the_broker_reaches_only_that_loopback_port(tmp_path, monkeypatch):
    cfg = _cell(tmp_path, monkeypatch)
    egressbroker.command(
        cfg, "set-net", ["acme", "allowlist", "allow=127.0.0.1:18796"], False, fleet="f1"
    )
    st = egressbroker.effective(cfg, "acme", "f1")
    assert egressbroker.decide(st, "127.0.0.1", 18796, ["127.0.0.1"])[1] == ""
    for host, port in (("127.0.0.1", 18793), ("127.0.0.1", 22), ("192.0.2.192", 22)):
        assert egressbroker.decide(st, host, port, [host])[0] == []
    # a NAME that resolves to loopback never passes, and mode full never reaches loopback
    assert egressbroker.decide(st, "localhost", 18796, ["127.0.0.1"])[0] == []
    full = {"mode": "full", "allow": []}
    assert egressbroker.decide(full, "127.0.0.1", 18796, ["127.0.0.1"])[0] == []


# --- look() (slice W7, design 12.6): a loopback capture server stands in for the vision path ---
class Capture(http.server.BaseHTTPRequestHandler):
    seen: ClassVar[list] = []
    looks: ClassVar[list] = []
    answer: ClassVar[tuple] = (200, b"")

    def log_message(self, *a):
        pass

    def do_POST(self):
        Capture.seen.append(
            (self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
        )
        Capture.looks.append(self.headers[proxyshared.LOOK_HEADER])
        code, data = Capture.answer
        self.send_response(code)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def _png(w=800, h=600):
    return (
        b"\x89PNG\r\n\x1a\n"
        + struct.pack(">I", 13)
        + b"IHDR"
        + struct.pack(">II", w, h)
        + b"0" * 20
    )


def _completion(obj):
    return (200, json.dumps({"choices": [{"message": {"content": json.dumps(obj)}}]}).encode())


UI_FEW = {
    "ok": True,
    "windows": [
        {
            "hwnd": 7,
            "elements": [
                {"id": "e1", "type": "Button", "name": "Next", "enabled": True},
                {"id": "e2", "type": "Text", "name": "Welcome"},
                {"id": "e3", "type": "Button", "name": "Off", "enabled": False},
                "junk",
                {"id": "e4", "type": "Image", "name": 5},
            ],
        },
        {"hwnd": "x"},
        "junk",
    ],
}


@pytest.fixture
def look(env):
    Capture.seen, Capture.looks, Capture.answer = [], [], _completion({"kind": "none"})
    srv = http.server.HTTPServer(("127.0.0.1", 0), Capture)
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()

    def start(ui=UI_FEW, png=None, **kw):
        png = png or _png()
        env.fake.set(
            replies={
                "ui": json.dumps(ui) + "\n",
                "shot": json.dumps({"ok": True, "png": base64.b64encode(png).decode()}) + "\n",
            }
        )
        p = env.start(CCT_SANDBOX_PROXY=f"127.0.0.1:{srv.server_port}", **kw)
        assert _post(p, {"verb": "ui", "box": "Cell_01"})[0] == 200
        return p

    env.look = start
    yield env
    srv.shutdown()
    srv.server_close()


ASK = {"box": "Cell_01", "hwnd": 7, "question": "Where is the Next button?"}


def test_look_01_the_schema_of_a_look_request():
    ok, why = boxproxy.check_look(json.dumps(ASK))
    assert ok == ASK and not why
    for bad in (
        b"nope",
        b"[]",
        {**ASK, "extra": 1},
        {"box": "Cell_01", "hwnd": 7},
        {**ASK, "box": "Desktop"},
        {**ASK, "hwnd": 0},
        {**ASK, "hwnd": True},
        {**ASK, "question": ""},
        {**ASK, "question": "x" * 201},
        {**ASK, "question": "a\nb"},
        {**ASK, "question": "sk-aaaaaaaaaaaaaaaa"},
        {**ASK, "question": 5},
    ):
        assert boxproxy.check_look(bad if isinstance(bad, bytes) else json.dumps(bad))[1]


def test_look_02_a_target_answer_is_the_strict_structure_with_pixels(look):
    Capture.answer = _completion(
        {
            "kind": "target",
            "x": 500,
            "y": 250,
            "element": "Next",
            "state": "eula",
            "label": "Next >",
            "evil": "x",
        }
    )
    srv = look.look()
    status, body = _post(srv, ASK, "/v1/look")
    assert status == 200
    assert body == {
        "ok": True, "kind": "target", "x": 500, "y": 250, "w": 800, "h": 600, "px": 400, "py": 150,
        "element": "Next", "state": "eula", "label": "Next >",
    }  # fmt: skip
    # exactly the one request to the vision path, shaped as the design says
    ((path, sent),) = Capture.seen
    assert path == "/v1/chat/completions" and sent["model"] == "local-vision-model"
    assert sent["max_tokens"] == 150 and sent["response_format"] == {"type": "json_object"}
    assert not {"tools", "tool_choice", "stream", "n"} & set(sent)
    # it shows the host-side look secret, and the cell's answer never holds it
    secret = proxyshared.look_secret(srv.cfg.cct_dir)
    assert secret and Capture.looks == [secret] and secret not in json.dumps(body)
    parts = [
        p
        for m in sent["messages"]
        for p in (m["content"] if isinstance(m["content"], list) else [])
    ]
    imgs = [p for p in parts if p["type"] == "image_url"]
    assert len(imgs) == 1 and imgs[0]["image_url"]["url"].startswith("data:image/png;base64,")
    assert base64.b64decode(imgs[0]["image_url"]["url"].split(",", 1)[1]) == _png()
    assert any(p.get("text") == ASK["question"] for p in parts)
    # the screenshot is archived and carries the one-shot look marker
    marks = list((look.tmp / "cct" / "boxproxy" / "archive").rglob("*.png.look"))
    assert len(marks) == 1


def test_look_03_untrusted_fields_are_dropped_not_passed(look):
    Capture.answer = _completion(
        {"kind": "state", "state": "error", "element": "Not in the tree", "label": "x\ny", "x": 5}
    )
    status, body = _post(look.look(), ASK, "/v1/look")
    assert status == 200 and body == {"ok": True, "kind": "state", "state": "error"}
    for label in ("a" * 61, "sk-" + "A" * 20, 7):
        Capture.answer = _completion({"kind": "none", "label": label})
        status, body = _post(look.look(), ASK, "/v1/look")
        assert status == 200 and "label" not in body
        look.clock.t += 20  # the limiter window slides


@pytest.mark.parametrize(
    "obj",
    [
        {"kind": "maybe"},
        {"kind": "target"},
        {"kind": "target", "x": 1001, "y": 0},
        {"kind": "target", "x": True, "y": 0},
        {"kind": "state", "state": "root_shell"},
        ["not", "an", "object"],
    ],
)
def test_look_04_an_answer_outside_the_schema_is_refused_whole(look, obj):
    Capture.answer = _completion(obj)
    status, body = _post(look.look(), ASK, "/v1/look")
    assert status == 502 and body["error"] == "bad_reply"


def test_look_05_unusable_vision_replies(look):
    srv = look.look()
    for ans in (
        (200, b"not json"),
        (200, b"{}"),
        (500, b"{}"),
        (200, json.dumps({"choices": [{"message": {"content": 5}}]}).encode()),
        (200, json.dumps({"choices": [{"message": {"content": "{{"}}]}).encode()),
    ):
        Capture.answer = ans
        assert _post(srv, ASK, "/v1/look")[1]["error"] == "bad_reply"
        look.clock.t += 20


def test_look_06_refused_when_the_ui_tree_has_controls_or_was_never_read(look):
    busy = {
        "ok": True,
        "windows": [
            {
                "hwnd": 7,
                "elements": [{"id": f"e{i}", "type": "Button", "name": f"b{i}"} for i in range(4)],
            }
        ],
    }
    srv = look.look(ui=busy)
    status, body = _post(srv, ASK, "/v1/look")
    assert status == 409 and body["error"] == "look_not_needed"
    assert _post(srv, {**ASK, "hwnd": 99}, "/v1/look")[1]["error"] == "look_needs_ui"
    look.clock.t += 700  # a stale ui is no ui
    srv2 = look.look()
    look.clock.t += 700
    assert _post(srv2, ASK, "/v1/look")[1]["error"] == "look_needs_ui"
    assert Capture.seen == []


def test_look_07_the_same_gates_as_every_call_apply(look):
    srv = look.look()
    assert _post(srv, {**ASK, "box": "Desktop"}, "/v1/look")[0] == 400
    look.gpu["state"] = {"gpu": {"os": "linux"}, "hold": None}
    look.clock.t += 40
    assert _post(srv, ASK, "/v1/look")[1]["error"] == sbienames.code("box_not_windows")
    look.gpu["state"] = {"gpu": {"os": "windows"}, "hold": None}
    look.clock.t += 40
    assert _post(srv, {**ASK, "box": "Cell_02"}, "/v1/look")[1]["error"] == "session_box"
    assert Capture.seen == []
    look.clock.t += 20
    for _ in range(3):
        Capture.answer = _completion({"kind": "none"})
        assert _post(srv, ASK, "/v1/look")[0] == 200
    assert _post(srv, ASK, "/v1/look")[1]["error"] == "rate_limited"


def test_look_08_user_busy_and_boxd_errors_pass_through(look):
    srv = look.look()
    look.fake.set(
        replies={"shot": json.dumps({"ok": False, "error": "user_busy", "reason": "pad"}) + "\n"}
    )
    status, body = _post(srv, ASK, "/v1/look")
    assert status == 403 and body["error"] == f"{BUSY}:pad"
    look.fake.set(replies={"shot": json.dumps({"ok": False, "error": "no_such_box"}) + "\n"})
    look.clock.t += 20
    status, body = _post(srv, ASK, "/v1/look")
    assert status == 200 and body["error"] == "no_such_box"  # a boxd verdict is a result


def test_look_09_an_oversized_screenshot_never_reaches_the_model(look):
    srv = look.look(png=_png(1920, 1080))
    status, body = _post(srv, ASK, "/v1/look")
    assert status == 502 and "1280x800" in body["detail"] and Capture.seen == []


def test_look_10_the_daily_budget(look, monkeypatch):
    monkeypatch.setattr(boxproxy, "LOOK_DAILY", 1)
    srv = look.look()
    assert _post(srv, ASK, "/v1/look")[0] == 200
    look.clock.t += 20
    assert _post(srv, ASK, "/v1/look")[1]["error"] == "look_budget"


def test_look_11_click_xy_only_at_a_fresh_look_target_once(look):
    srv = look.look()
    click = {"verb": "click_xy", "box": "Cell_01", "hwnd": 7, "x": 400, "y": 150}
    assert _post(srv, click)[1]["error"] == "no_look_target"  # no look yet
    Capture.answer = _completion({"kind": "target", "x": 500, "y": 250})
    assert _post(srv, ASK, "/v1/look")[0] == 200
    assert _post(srv, {**click, "x": 450})[1]["error"] == "no_look_target"  # off by 50 px
    assert _post(srv, click)[1]["error"] == "no_look_target"  # and a miss spends the target
    look.clock.t += 20
    assert _post(srv, ASK, "/v1/look")[0] == 200
    assert _post(srv, {**click, "x": 405, "y": 145})[0] == 200  # within 10 px: goes to boxd
    assert _post(srv, click)[1]["error"] == "no_look_target"  # one use
    look.clock.t += 20
    assert _post(srv, ASK, "/v1/look")[0] == 200
    look.clock.t += 200  # an old target is no target
    assert _post(srv, click)[1]["error"] == "no_look_target"


def test_look_12_a_state_answer_sets_no_click_target(look):
    srv = look.look()
    Capture.answer = _completion({"kind": "state", "state": "done"})
    assert _post(srv, ASK, "/v1/look")[0] == 200
    click = {"verb": "click_xy", "box": "Cell_01", "hwnd": 7, "x": 1, "y": 1}
    assert _post(srv, click)[1]["error"] == "no_look_target"


def test_look_13_routes_and_the_unreachable_vision_path(look):
    srv = look.look()
    assert _post(srv, ASK, "/v1/look", method="GET")[0] == 403
    assert _post(srv, b"{}", "/v1/other")[0] == 403
    # the real vision_post against a closed port: an OSError is a bad_reply, never a crash
    srv.cfg.env["CCT_SANDBOX_PROXY"] = "127.0.0.1:1"
    srv._vision = srv.vision_post
    assert _post(srv, ASK, "/v1/look")[1]["error"] == "bad_reply"
    # a refusal from the path filter (403) comes back as its status
    cap = http.server.HTTPServer(("127.0.0.1", 0), Capture)
    threading.Thread(target=cap.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    Capture.answer = (403, b"no")
    srv.cfg.env["CCT_SANDBOX_PROXY"] = f"127.0.0.1:{cap.server_port}"
    assert srv.vision_post(b"{}") == (403, b"")
    Capture.answer = (200, b"{}")
    assert srv.vision_post(b"{}") == (200, b"{}")
    # a setting that points off this host: the screenshot is not sent (a bad_reply, no crash)
    srv.cfg.env["CCT_SANDBOX_PROXY"] = "192.0.2.7:80"
    with pytest.raises(OSError, match="not on loopback"):
        srv.vision_post(b"{}")
    cap.shutdown()
    cap.server_close()


def test_look_14_no_free_slot_is_busy_and_nothing_is_asked(look):
    srv = look.look()
    for _ in range(boxproxy.IN_FLIGHT):
        assert srv.slots.acquire(blocking=False)
    status, body = _post(srv, ASK, "/v1/look")
    assert status == 429 and body["error"] == "busy" and Capture.seen == []


def test_look_15_a_screenshot_that_was_not_archived_is_not_asked_about(look, monkeypatch):
    srv = look.look()
    monkeypatch.setattr(boxproxy, "glob_archive", lambda *_: [])
    status, body = _post(srv, ASK, "/v1/look")
    assert status == 502 and "not archived" in body["detail"] and Capture.seen == []


def test_box_limits_env_override_and_validation(tmp_path, capsys):
    eff = boxproxy.effective_limits
    assert eff({}) == boxproxy.LIMITS  # defaults unchanged
    got = eff({"CCT_BOXPROXY_LIMIT_INSTALL": "20/3600", "CCT_BOXPROXY_LIMIT_CLICK_XY": " 5/2.5 "})
    assert got["install"] == (20, 3600.0) and got["click_xy"] == (5, 2.5)
    assert got["status"] == boxproxy.LIMITS["status"] and capsys.readouterr().err == ""
    bad = [
        "",
        "20",
        "x/3600",
        "20/y",
        "0/60",
        "1001/60",
        "-1/60",
        "5/0",
        "5/0.5",
        "5/86401",
        "5/nan",
        "1.5/60",
    ]
    for raw in bad:
        assert eff({"CCT_BOXPROXY_LIMIT_INSTALL": raw})["install"] == (6, 3600.0), raw
    err = capsys.readouterr().err
    assert err.count("keeping 6/3600") == len(bad) and "CCT_BOXPROXY_LIMIT_INSTALL" in err
    assert eff({"CCT_BOXPROXY_LIMIT_NOPE": "5/5"}) == boxproxy.LIMITS
    assert "unknown verb, ignored" in capsys.readouterr().err
    assert eff({"CCT_BOXPROXY_LIMIT_RESET": "1000/86400"})["reset"] == (1000, 86400.0)
    assert eff({"CCT_BOXPROXY_LIMIT_RESET": "1/1"})["reset"] == (1, 1.0)


def test_box_limits_read_once_at_start(tmp_path):
    cfg = _cfg(tmp_path, CCT_BOXPROXY_SSH="boxrpc@192.0.2.192", CCT_BOXPROXY_LIMIT_RESET="3/120")
    srv = boxproxy.Proxy(cfg, ("127.0.0.1", 0))
    try:
        cfg.env["CCT_BOXPROXY_LIMIT_RESET"] = "1/120"  # changed after start: not seen
        assert [srv.limiter.take("reset") for _ in range(4)] == [True, True, True, False]
    finally:
        srv.server_close()
    plain = boxproxy.Proxy(_cfg(tmp_path, CCT_BOXPROXY_SSH="boxrpc@192.0.2.192"), ("127.0.0.1", 0))
    try:
        assert plain.limiter.limits == boxproxy.LIMITS
    finally:
        plain.server_close()


def _ask(srv, verb, box, **kw):
    return _post(srv, {"verb": verb, "box": box, **kw})


LAUNCH = {"relpath": "g.exe"}
INST = {"item": "7-Zip 24.09"}


def _rebinds(srv):
    return [r["verdict"] for r in _audit(srv) if r["verdict"].startswith("session_rebind")]


def test_box_rebind_install_then_install_on_another_box(env):
    srv = env.start()
    assert _ask(srv, "install", "Cell_01", **INST)[0] == 200
    env.fake.set(replies={"procs": json.dumps({"ok": True, "procs": []}) + "\n"})
    assert _ask(srv, "install", "Cell_02", **INST)[0] == 200
    assert _rebinds(srv) == ["session_rebind Cell_01->Cell_02"]
    assert [c["stdin"] for c in env.fake.calls()][1:2] == [
        boxproxy.wire_line({"verb": "procs", "box": "Cell_01"})
    ]
    # the new box is now the session's box, and install is the last call: Cell_03 may follow
    assert _ask(srv, "install", "Cell_03", **INST)[0] == 200
    assert _rebinds(srv) == ["session_rebind Cell_01->Cell_02", "session_rebind Cell_02->Cell_03"]


def test_box_rebind_failed_install_still_counts_as_finished(env):
    env.fake.set(replies={"install": json.dumps({"ok": False, "error": "no_such_item"}) + "\n"})
    srv = env.start()
    assert _ask(srv, "install", "Cell_01", **INST)[0] == 200  # answered, ok:false
    env.fake.set(replies={"procs": json.dumps({"ok": True, "procs": []}) + "\n"})
    assert _ask(srv, "install", "Cell_02", **INST)[0] == 200


def test_box_rebind_refused_after_a_launch(env):
    srv = env.start()
    assert _ask(srv, "launch", "Cell_01", **LAUNCH)[0] == 200
    assert _ask(srv, "install", "Cell_01", **INST)[0] == 200  # same box: always fine
    status, body = _ask(srv, "install", "Cell_02", **INST)
    assert status == 409 and body["error"] == "session_box" and _rebinds(srv) == []
    assert not any('"procs"' in c["stdin"] for c in env.fake.calls())  # refused before boxd


def test_box_rebind_launch_kill_then_install_on_another_box(env):
    srv = env.start()
    env.fake.set(replies={"procs": json.dumps({"ok": True, "procs": []}) + "\n"})
    assert _ask(srv, "launch", "Cell_01", **LAUNCH)[0] == 200
    assert _ask(srv, "kill", "Cell_01")[0] == 200
    assert _ask(srv, "install", "Cell_02", **INST)[0] == 200
    assert _rebinds(srv) == ["session_rebind Cell_01->Cell_02"]


def test_box_rebind_reset_path(env):
    srv = env.start()
    env.fake.set(replies={"procs": json.dumps({"ok": True, "procs": []}) + "\n"})
    assert _ask(srv, "launch", "Cell_01", **LAUNCH)[0] == 200
    assert _ask(srv, "reset", "Cell_01")[0] == 200
    assert _ask(srv, "launch", "Cell_02", **LAUNCH)[0] == 200  # reset frees the box
    assert _rebinds(srv) == ["session_rebind Cell_01->Cell_02"]


def test_box_rebind_unanswered_kill_does_not_free_the_box(env):
    srv = env.start()
    assert _ask(srv, "launch", "Cell_01", **LAUNCH)[0] == 200
    env.fake.set(rc=1)  # the kill never gets an answer (rpc_failed)
    assert _ask(srv, "kill", "Cell_01")[0] == 502
    env.fake.set()
    assert _ask(srv, "install", "Cell_02", **INST)[1]["error"] == "session_box"


@pytest.mark.parametrize(
    ("verb", "extra"),
    [
        ("ui", {}),
        ("act", {"element": "OK", "action": "invoke"}),
        ("key", {"hwnd": 5, "combo": "enter"}),
        ("shot", {"hwnd": 5}),
        ("click_xy", {"hwnd": 5, "x": 1, "y": 1}),
        ("procs", {}),
    ],
)
def test_box_rebind_refused_for_driving_and_reading_verbs(env, verb, extra, monkeypatch):
    srv = env.start()
    monkeypatch.setattr(boxproxy.Proxy, "take_look_target", lambda *_: True)
    png = base64.b64encode(PNG).decode()
    env.fake.set(replies={"shot": json.dumps({"ok": True, "png": png}) + "\n"})
    assert _ask(srv, verb, "Cell_01", **extra)[0] == 200
    assert _ask(srv, "install", "Cell_02", **INST)[1]["error"] == "session_box"


def test_box_rebind_driving_after_install_makes_the_box_driven(env):
    srv = env.start()
    assert _ask(srv, "install", "Cell_01", **INST)[0] == 200
    assert _ask(srv, "ui", "Cell_01")[0] == 200
    assert _ask(srv, "install", "Cell_01", **INST)[0] == 200  # last call install again ...
    assert _ask(srv, "install", "Cell_02", **INST)[1]["error"] == "session_box"  # ... still driven


@pytest.mark.parametrize(
    "reply",
    [
        json.dumps({"ok": True, "procs": [{"pid": 4}]}) + "\n",  # something runs there
        json.dumps({"ok": False, "error": "bad_box"}) + "\n",
        json.dumps({"ok": True}) + "\n",
        "garbage\n",
    ],
)
def test_box_rebind_needs_an_empty_procs_list(env, reply):
    srv = env.start()
    assert _ask(srv, "install", "Cell_01", **INST)[0] == 200
    env.fake.set(replies={"procs": reply})
    assert _ask(srv, "install", "Cell_02", **INST)[1]["error"] == "session_box"
    assert _rebinds(srv) == []


def test_box_rebind_procs_error_and_full_slots_fail_closed(env):
    srv = env.start()
    assert _ask(srv, "install", "Cell_01", **INST)[0] == 200
    env.fake.set(rc=255, stderr="boom")  # ssh unreachable
    assert _ask(srv, "install", "Cell_02", **INST)[1]["error"] == "session_box"
    for _ in range(boxproxy.IN_FLIGHT):
        assert srv.slots.acquire(blocking=False)
    assert srv.box_empty("Cell_01") is False  # no free slot: refuse, do not wait


def test_box_rebind_look_after_install_is_a_driving_call(env):
    srv = env.start()
    assert _ask(srv, "install", "Cell_01", **INST)[0] == 200
    assert srv.bind_session({"box": "Cell_01", "hwnd": 5, "question": "q"}) == ""
    assert srv.session["driven"] is True and srv.session["verb"] == "look"


def test_box_session_idle_resets_the_rebind_state(env):
    srv = env.start()
    assert _ask(srv, "install", "Cell_01", **INST)[0] == 200
    env.clock.t += boxproxy.SESSION_IDLE_S + 1
    assert _ask(srv, "launch", "Cell_02", **LAUNCH)[0] == 200  # idle: plain new session
    assert _rebinds(srv) == [] and srv.session["driven"] is True


def test_box_session_idle_env_override(env):
    srv = env.start(CCT_BOXPROXY_SESSION_IDLE_S="120")
    assert srv.session_idle == 120.0
    assert _ask(srv, "launch", "Cell_01", **LAUNCH)[0] == 200
    env.clock.t += 100
    assert _ask(srv, "launch", "Cell_02", **LAUNCH)[1]["error"] == "session_box"
    env.clock.t += 121
    assert _ask(srv, "launch", "Cell_02", **LAUNCH)[0] == 200


def test_box_session_idle_env_read_once_and_validated(tmp_path, capsys):
    eff = boxproxy.effective_session_idle
    assert eff({}) == boxproxy.SESSION_IDLE_S and capsys.readouterr().err == ""
    assert eff({"CCT_BOXPROXY_SESSION_IDLE_S": " 60 "}) == 60.0
    assert eff({"CCT_BOXPROXY_SESSION_IDLE_S": "86400"}) == 86400.0
    bad = ["", "x", "59", "86401", "-5", "nan", "0"]
    for raw in bad:
        assert eff({"CCT_BOXPROXY_SESSION_IDLE_S": raw}) == boxproxy.SESSION_IDLE_S, raw
    err = capsys.readouterr().err
    assert err.count("keeping 1800") == len(bad) and "CCT_BOXPROXY_SESSION_IDLE_S" in err
    cfg = _cfg(tmp_path, CCT_BOXPROXY_SSH="boxrpc@192.0.2.192", CCT_BOXPROXY_SESSION_IDLE_S="300")
    srv = boxproxy.Proxy(cfg, ("127.0.0.1", 0))
    try:
        cfg.env["CCT_BOXPROXY_SESSION_IDLE_S"] = "600"  # after start: not seen
        assert srv.session_idle == 300.0
    finally:
        srv.server_close()


def test_box_rebind_a_late_answer_of_an_older_call_is_ignored(env):
    srv = env.start()
    assert _ask(srv, "install", "Cell_01", **INST)[0] == 200
    srv.finish_call({"verb": "kill", "box": "Cell_01"}, True)  # not the session's last call
    assert srv.session["verb"] == "install" and srv.session["done"] is True
    srv.finish_call({"verb": "install", "box": "Cell_09"}, False)  # another box
    assert srv.session["done"] is True


EMPTY = json.dumps({"ok": True, "procs": []}) + "\n"


@pytest.mark.parametrize("verb", ["launch", "install"])
def test_box_rebind_is_decided_again_after_the_procs_probe(env, monkeypatch, verb):
    # B3: a call into the old box admitted while `procs` was asked: the session stays there, even
    # when that call has already finished (its answer is newer than the empty list)
    srv = env.start()
    extra = {"launch": LAUNCH, "install": INST}[verb]
    assert _ask(srv, "install", "Cell_01", **INST)[0] == 200
    env.fake.set(replies={"procs": EMPTY})
    real, during = srv.box_empty, []

    def probe(box):
        empty = real(box)
        during.append((empty, _ask(srv, verb, "Cell_01", **extra)[0]))
        return empty

    monkeypatch.setattr(srv, "box_empty", probe)
    assert _ask(srv, "install", "Cell_02", **INST)[1]["error"] == "session_box"
    assert during == [(True, 200)] and srv.session["box"] == "Cell_01" and _rebinds(srv) == []


def test_box_rebind_waits_for_a_call_still_in_flight(env):
    # a launch still on its way when `kill` is answered may land after the empty `procs`
    srv = env.start()
    env.fake.set(replies={"procs": EMPTY})
    launch = {"verb": "launch", "box": "Cell_01", **LAUNCH}
    assert srv.bind_session(launch) == ""
    assert _ask(srv, "kill", "Cell_01")[0] == 200
    assert _ask(srv, "install", "Cell_02", **INST)[1]["error"] == "session_box"
    env.clock.t += boxproxy.SESSION_IDLE_S + 1  # nor does the idle time end such a session
    assert _ask(srv, "install", "Cell_02", **INST)[1]["error"] == "session_box"
    srv.leave(launch)
    env.clock.t += 1
    assert _ask(srv, "install", "Cell_02", **INST)[0] == 200
    assert srv.session["box"] == "Cell_02" and srv.session["inflight"] == 0


def test_box_every_admitted_call_leaves_the_session_again(look):
    srv = look.look()
    look.gpu["state"] = {"gpu": {"os": "linux"}, "hold": None}
    look.clock.t += 40
    assert _post(srv, ASK, "/v1/look")[0] == 403
    assert _ask(srv, "ui", "Cell_01")[0] == 403
    assert _post(srv, {"verb": "status"})[0] == 403  # names no box: never counted
    assert srv.session["inflight"] == 0


def test_look_16_a_refused_click_keeps_its_target(look):
    # B13: the one-shot target used to be gone before the rate, session and GPU checks
    srv = look.look()
    Capture.answer = _completion({"kind": "target", "x": 500, "y": 250})
    assert _post(srv, ASK, "/v1/look")[0] == 200
    click = {"verb": "click_xy", "box": "Cell_01", "hwnd": 7, "x": 400, "y": 150}
    look.gpu["state"] = {"gpu": {"os": "windows"}, "hold": "busy"}
    look.clock.t += 40
    assert _post(srv, click)[1]["error"] == sbienames.code("user_held")
    look.gpu["state"] = {"gpu": {"os": "windows"}, "hold": None}
    look.clock.t += 40
    assert _post(srv, click)[0] == 200
    assert _post(srv, click)[1]["error"] == "no_look_target"  # still one use


def test_look_17_two_clicks_cannot_both_use_one_target(look, monkeypatch):
    srv = look.look()
    monkeypatch.setattr(srv, "take_look_target", lambda _req, spend: not spend)  # lost the race
    click = {"verb": "click_xy", "box": "Cell_01", "hwnd": 7, "x": 1, "y": 1}
    assert "another click" in _post(srv, click)[1]["detail"]
    assert not any("click_xy" in c["stdin"] for c in look.fake.calls())


def test_look_18_a_look_that_never_asks_the_model_is_not_charged(look, monkeypatch):
    monkeypatch.setattr(boxproxy, "LOOK_DAILY", 1)
    srv = look.look()
    for _ in range(boxproxy.IN_FLIGHT):
        assert srv.slots.acquire(blocking=False)
    assert _post(srv, ASK, "/v1/look")[1]["error"] == "busy"
    srv.slots.release(boxproxy.IN_FLIGHT)
    look.clock.t += 20
    assert _post(srv, ASK, "/v1/look")[0] == 200


def test_look_19_a_look_file_others_can_read_stops_look(look):
    srv = look.look()
    proxyshared.look_secret(srv.cfg.cct_dir, create=True)
    os.chmod(os.path.join(srv.cfg.cct_dir, "boxproxy", "look.key"), 0o644)
    assert _post(srv, ASK, "/v1/look")[1]["error"] == "bad_reply" and Capture.seen == []


# ---- the sbie sweep fixes (B1, B4, B11, B14) -------------------------------------------------


def test_box_s02_the_real_sbieui_shot_reply_passes_the_proxy(env):
    """B1 contract: what UiVerbs answers is what Proxy.answer accepts (neither side is faked)."""
    from test_sbie_w3 import Rig, b64, png

    rig = Rig()
    good = b64(png(64, 48))
    rig.worker.replies = [{"ok": True, "png": good}]
    rep = rig.call(verb="shot", box="Cell_01", hwnd=100)
    srv = env.start()
    status, body = srv.answer({"verb": "shot", "box": "Cell_01", "hwnd": 100}, json.dumps(rep))
    assert status == 200 and body["png_b64"] == good and body["w"] == 64


@pytest.mark.parametrize("word", ["outstanding", "skateboarding", "ghost-writing-today", "AKIA"])
def test_box_s04_ordinary_words_are_not_keys(word):
    assert sbieschema.text_ok(word)
    from plugins.sbie import sbieui

    assert sbieui.clean_text(word) == word


@pytest.mark.parametrize(
    "key",
    [
        "sk-abcdefgh1234",
        "ghp_abcdefghij12",
        "xox" + "b-12345678ab",
        "ou-abcdefghijk",
        "".join(["AK", "IA", "ABCDEFGHIJKLMNOP"]),
    ],
)
def test_box_s05_real_key_shapes_are_still_refused(key):
    assert not sbieschema.text_ok(key)


def test_box_s06_an_oversized_reply_stops_the_read_and_is_named(env, monkeypatch):
    """B11: ssh output past MAX_REPLY is not read to its end."""
    monkeypatch.setattr(boxproxy, "MAX_REPLY", 1000)
    env.fake.set(big=500_000)
    status, body = _post(env.start(), {"verb": "status"})
    assert status == 502 and body["error"] == "bad_reply" and "too large" in body["detail"]


def test_box_s07_a_reply_with_a_bad_byte_is_decoded_not_crashed(env):
    """B11: a non-UTF-8 byte inside the JSON line is replaced, the call still answers."""
    line = b'{"ok": true, "detail": "a\xffb"}\n'
    env.fake.set(raw_hex=line.hex())
    status, body = _post(env.start(), {"verb": "status"})
    assert status == 200 and body["detail"] == "a\ufffdb"


def test_box_s08_a_client_that_sends_nothing_is_dropped(env, monkeypatch):
    """B14: the handler has a socket timeout, so a silent cell frees its thread."""
    assert boxproxy._Handler.timeout == proxyshared.SOCKET_TIMEOUT_S
    monkeypatch.setattr(boxproxy._Handler, "timeout", 0.2)
    srv = env.start()
    with socket.create_connection(("127.0.0.1", srv.server_address[1]), timeout=5) as s:
        assert s.recv(10) == b""  # the server closed after the timeout


def test_box_s09_a_dripping_client_is_cut_off_by_the_whole_request_clock(env, monkeypatch):
    """B14: headers and body must arrive within deadline_s in total, not per read."""
    monkeypatch.setattr(boxproxy._Handler, "deadline_s", 0.4)
    srv = env.start()
    s = socket.create_connection(("127.0.0.1", srv.server_address[1]), timeout=5)
    s.sendall(
        b"POST /v1/box HTTP/1.0\r\nContent-Type: application/json\r\nContent-Length: 500\r\n\r\n"
    )
    t0 = time.monotonic()
    got = b"x"
    while got and time.monotonic() - t0 < 5:
        try:
            s.sendall(b"y")
            s.settimeout(0.05)
            got = s.recv(1000)
        except OSError as e:  # a timeout: drip on; anything else: the server cut us off
            got = b"x" if isinstance(e, TimeoutError) else b""
    assert time.monotonic() - t0 < 3
    s.close()
    assert env.fake.calls() == []  # nothing reached ssh
