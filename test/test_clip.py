"""#83 native Ctrl+V image paste: the clipboard shim and its source side (cct/clip.py).

Everything here is pure: tmux, ssh, xclip and /proc are injected fakes, so no test reads or
writes a real clipboard. The argv shapes under test are claude's OWN, copied from the binary
(2.1.316/2.1.319): if a release changes them, PIN-CLAUDE-ARGV is the test that says so.
"""

from __future__ import annotations

import dataclasses
import io
import json
import os
import pwd
import socket
import subprocess

import pytest

from cct import cli, clip, lifecycle
from cct.errors import CctError

PNG = b"\x89PNG\r\n\x1a\nfake"


class Fake:
    """A subprocess.run stand-in: answers by argv[0] (and records every call)."""

    def __init__(self, **answers):
        self.answers = answers
        self.calls = []

    def __call__(self, argv, **kw):
        self.calls.append((argv, kw))
        ans = self.answers[os.path.basename(argv[0])]
        if callable(ans):
            ans = ans(argv)
        if isinstance(ans, BaseException):
            raise ans
        rc, out = ans
        return subprocess.CompletedProcess(argv, rc, out, b"")


def _hosts(iso, *aliases):
    os.makedirs(iso.cct_dir, exist_ok=True)
    with open(os.path.join(iso.cct_dir, "hosts"), "w") as fh:
        fh.write("# registry\n" + "".join(a + "\n" for a in aliases))


def _ssh_g(table):
    """`ssh -G <alias>` answers from {alias: hostname}; unknown alias -> rc 255."""

    def answer(argv):
        if "-G" in argv:
            alias = argv[argv.index("-G") + 1]
            if alias in table:
                return 0, f"user user\nhostname {table[alias]}\nport 22\n".encode()
            return 255, b""
        return clip_answers.pop(0)

    clip_answers = []
    answer.queue = clip_answers
    return answer


# ── PIN-CLAUDE-ARGV: the exact argv claude's Ctrl+V runs ─────────────────────────
@pytest.mark.parametrize(
    ("tool", "args", "want"),
    [
        ("xclip", ["-selection", "clipboard", "-t", "TARGETS", "-o"], clip.Request("targets")),
        (
            "xclip",
            ["-selection", "clipboard", "-t", "image/png", "-o"],
            clip.Request("image", "image/png"),
        ),
        (
            "xclip",
            ["-selection", "clipboard", "-t", "image/bmp", "-o"],
            clip.Request("image", "image/bmp"),
        ),
        ("wl-paste", ["-l"], clip.Request("targets")),
        ("wl-paste", ["--type", "image/png"], clip.Request("image", "image/png")),
        ("wl-paste", ["--type", "image/bmp"], clip.Request("image", "image/bmp")),
    ],
)
def test_claude_argv_is_recognised(tool, args, want):
    assert clip.parse_request(tool, args) == want


@pytest.mark.parametrize(
    ("tool", "args", "want"),
    [
        # claude's TEXT read: never served on the remote path
        ("xclip", ["-selection", "clipboard", "-t", "text/plain", "-o"], clip.Request("other")),
        ("wl-paste", [], clip.Request("other")),
        # a copy (no -o) and the primary selection are not ours
        ("xclip", ["-selection", "clipboard", "-t", "image/png"], clip.Request("other")),
        ("xclip", ["-t", "image/png", "-o"], clip.Request("other")),  # default = primary
        ("xclip", ["-sel", "primary", "-target", "image/png", "-out"], clip.Request("other")),
        ("xclip", ["-o", "-selection"], clip.Request("other")),  # dangling: no selection
        ("wl-paste", ["-p", "-t", "image/png"], clip.Request("other")),
        ("wl-paste", ["--primary"], clip.Request("other")),
        # spellings xclip / wl-paste accept
        ("xclip", ["-sel", "c", "-target", "TARGETS", "-out"], clip.Request("targets")),
        (
            "xclip",
            ["-verbose", "-o", "-selection", "clip", "-t", "image/gif"],
            clip.Request("image", "image/gif"),
        ),
        ("xclip", ["-o", "-selection", "clipboard", "-t"], clip.Request("other")),  # dangling -t
        ("wl-paste", ["--list-types"], clip.Request("targets")),
        ("wl-paste", ["-n", "-t", "image/webp"], clip.Request("image", "image/webp")),
        ("wl-paste", ["--type=image/jpeg"], clip.Request("image", "image/jpeg")),
        ("wl-paste", ["-t"], clip.Request("other")),  # dangling -t
        ("wl-paste", ["--type", "image/svg+xml"], clip.Request("other")),  # not allowlisted
    ],
)
def test_parse_edges(tool, args, want):
    assert clip.parse_request(tool, args) == want


# ── shim location + PATH ───────────────────────────────────────────────────────
def test_shim_dir_holds_both_tools():
    d = clip.shim_dir()
    for tool in clip.SHIM_TOOLS:
        p = os.path.join(d, tool)
        assert os.access(p, os.X_OK), p
        with open(p) as fh:
            assert f"_clip-shim {tool} " in fh.read()


def test_shim_path_first_and_once():
    d = clip.shim_dir()
    assert clip.shim_path(f"/a::{d}:/b:{d}") == f"{d}:/a:/b"
    assert clip.shim_path("") == d


def test_real_tool_skips_shim_and_non_executables(tmp_path):
    d = clip.shim_dir()
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "xclip").write_text("not executable")
    real = tmp_path / "real"
    real.mkdir()
    (real / "xclip").write_text("#!/bin/sh\n")
    (real / "xclip").chmod(0o755)
    path = os.pathsep.join(["", d, str(plain), str(real)])
    assert clip._real_tool("xclip", path) == str(real / "xclip")
    assert clip._real_tool("xclip", os.pathsep.join([d, str(plain)])) == ""


# ── /proc environ ───────────────────────────────────────────────────────────────
def test_read_environ_child_and_missing():
    # /proc/<pid>/environ is the STARTUP env. Read a SPAWNED child's, not the worker's own: xdist's
    # setproctitle can rewrite the worker's own environ area (test_clip red on user only).
    env = {"PATH": "/usr/bin:/bin", "CCT_CLIP_PROBE": "x=y"}
    child = subprocess.Popen(
        ["/bin/sh", "-c", "echo up; read _"],
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert child.stdout is not None
        child.stdout.readline()  # shell is up and parked in `read` (no exec race)
        got = clip._read_environ(child.pid)
    finally:
        child.kill()
        child.wait()
        child.stdout.close()
        child.stdin.close()
    assert got == {"PATH": "/usr/bin:/bin", "CCT_CLIP_PROBE": "x=y"}
    assert clip._read_environ(2**31 - 1) == {}


def test_read_environ_skips_malformed(monkeypatch):
    seen = []

    def fake_open(path, mode="r"):
        seen.append((path, mode))
        return io.BytesIO(b"A=1\0junk\0B=x=y\0")

    monkeypatch.setattr("builtins.open", fake_open)
    assert clip._read_environ(42) == {"A": "1", "B": "x=y"}
    assert seen == [("/proc/42/environ", "rb")]


# ── who pressed Ctrl+V ────────────────────────────────────────────────────────────
NOW = 1_000_000
PANE_SESSION = "cctt-pane"
ANCESTOR = 4242  # the pid of pane %3's root process, an ancestor of "this process" in these tests
_REAL_ANCESTORS = clip._ancestor_pids


@pytest.fixture(autouse=True)
def _ancestry(monkeypatch):
    """#88: the pane is derived from process ancestry; pin it so the fakes need no real tmux."""
    monkeypatch.setattr(clip, "_ancestor_pids", lambda pid=None: [os.getpid(), ANCESTOR])


def _tmux(session=PANE_SESSION, clients=b"", rc=0):
    """`tmux display-message` names the pane's session; `list-clients` lists `clients`."""

    def answer(argv):
        if argv[1] == "display-message":
            return rc, (session + "\n").encode()
        if argv[1] == "list-panes":
            return 0, f"%9 1\n%3 {ANCESTOR}\n".encode()
        return rc, clients

    return answer


def _clients(*rows):
    return "".join(f"{act} {pid} {sess}\n" for act, pid, sess in rows).encode()


SSH_ENV = {77: {"SSH_CONNECTION": "100.64.0.14 54080 100.64.0.84 22"}}


def _origin(iso, run, environ=SSH_ENV.get, **kw):
    cfg = iso.cfg
    cfg.env["TMUX_PANE"] = "%3"
    kw.setdefault("now", lambda: NOW)
    return clip.find_origin_host(cfg, run, environ, **kw)


def test_tmux_query_failures_are_empty():
    assert clip._tmux(Fake(tmux=(1, b"x")), ["ls"], 1) == ""
    assert clip._tmux(Fake(tmux=subprocess.TimeoutExpired("tmux", 1)), ["ls"], 1) == ""


def test_attached_client_only_this_session_most_recent():
    run = Fake(
        tmux=(
            0,
            _clients((NOW, 11, "other"), (NOW - 9, 22, "mine"), (NOW - 1, 33, "mine"))
            + b"junk\nx 9 mine\n",
        )
    )
    assert clip._attached_client(run, "mine", 1) == (int(NOW - 1), 33)
    assert clip._attached_client(run, "nobody", 1) == (0, 0)


def test_origin_fresh_ssh_client_of_this_session(iso):
    _hosts(iso, "host-a")
    run = Fake(
        tmux=_tmux(clients=_clients((NOW - 1, 77, PANE_SESSION))),
        ssh=_ssh_g({"host-a": "100.64.0.14"}),
    )
    assert _origin(iso, run) == clip.Origin("host-a", "client from 100.64.0.14 = host-a", True)
    argv = [c[0] for c in run.calls]
    assert ["tmux", "display-message", "-p", "-t", "%3", "#{session_name}"] in argv


def test_origin_refuses_an_idle_client(iso):
    """RULING 1: attached is not intent. Idle past the window = refused, and no host lookup."""
    _hosts(iso, "host-a")
    run = Fake(tmux=_tmux(clients=_clients((NOW - 6, 77, PANE_SESSION))))
    got = _origin(iso, run)
    assert (got.alias, got.remote) == ("", True)
    assert "idle 6s (> 5s)" in got.why


def test_origin_refuses_a_client_on_another_session(iso):
    """RULING 1: a human typing in ANOTHER session on this server did not paste here."""
    _hosts(iso, "host-a")
    run = Fake(tmux=_tmux(clients=_clients((NOW, 77, "someone-else"))))
    got = _origin(iso, run)
    assert got == clip.Origin("", f"no client viewing session {PANE_SESSION}")


def test_origin_local_and_unanchored_cases(iso):
    run = Fake(tmux=_tmux(clients=_clients((NOW, 77, PANE_SESSION))))
    assert _origin(iso, run, environ=lambda pid: {}) == clip.Origin(
        "", "the viewing client is local (no SSH_CONNECTION)", client_pid=77
    )
    assert _origin(iso, Fake(tmux=_tmux(rc=1))) == clip.Origin(
        "", "cannot name this pane's session"
    )
    cfg = iso.cfg
    cfg.env.pop("TMUX_PANE", None)
    assert clip.find_origin_host(cfg, Fake()) == clip.Origin("", "not inside a tmux pane")


def test_origin_unknown_host_is_refused(iso):
    _hosts(iso, "mac")
    run = Fake(
        tmux=_tmux(clients=_clients((NOW, 77, PANE_SESSION))), ssh=_ssh_g({"mac": "192.0.2.9"})
    )
    got = _origin(iso, run, getaddrinfo=lambda h, p: [(0, 0, 0, "", ("192.0.2.9", 0))])
    assert (got.alias, got.remote) == ("", True)
    assert "100.64.0.14 matches no host" in got.why


def test_match_alias_literal_first_then_dns(iso):
    _hosts(iso, "gone", "byname", "byip")
    ssh = _ssh_g({"byname": "ws.lan", "byip": "100.64.0.14"})
    dns = []

    def gai(host, port):
        dns.append(host)
        return [(0, 0, 0, "", ("100.64.0.14", 0))]

    clock = iter(range(100)).__next__
    got = clip._match_alias(iso.cfg, "100.64.0.14", Fake(ssh=ssh), 50, clock, gai)
    assert (got, dns) == ("byip", [])  # the literal match wins; no resolver was asked
    _hosts(iso, "gone", "byname")
    clock = iter(range(100)).__next__
    assert clip._match_alias(iso.cfg, "100.64.0.14", Fake(ssh=ssh), 50, clock, gai) == "byname"
    assert dns == ["ws.lan"]
    clock = iter(range(100)).__next__
    assert clip._match_alias(iso.cfg, "1.1.1.1", Fake(ssh=ssh), 50, clock, gai) == ""


def test_match_alias_stops_at_the_deadline(iso):
    _hosts(iso, "a", "b")
    ssh = _ssh_g({"a": "a.lan", "b": "b.lan"})
    dns = []
    # records, never raises: a raise inside the resolver thread would die unseen
    gai = lambda host, port: dns.append(host) or []  # noqa: E731
    run = Fake(ssh=ssh)
    clock = iter([0, 5]).__next__  # first alias in time, second past it
    assert clip._match_alias(iso.cfg, "9.9.9.9", run, 5, clock, gai) == ""
    assert len(run.calls) == 1  # the second `ssh -G` was never started
    clock = iter([0, 1, 5]).__next__  # both -G in time, the DNS phase past it
    assert clip._match_alias(iso.cfg, "9.9.9.9", run, 5, clock, gai) == ""
    assert dns == []


def test_ssh_hostname_failures(iso):
    cfg = iso.cfg
    assert clip._ssh_hostname(cfg, "x", Fake(ssh=(255, b"")), 1) == ""
    assert clip._ssh_hostname(cfg, "x", Fake(ssh=(0, b"user user\n")), 1) == ""
    assert clip._ssh_hostname(cfg, "x", Fake(ssh=subprocess.TimeoutExpired("ssh", 1)), 1) == ""
    run = Fake(ssh=(0, b"hostname 1.2.3.4\n"))
    assert clip._ssh_hostname(cfg, "x", run, 1) == "1.2.3.4"
    assert run.calls[0][0][-2:] == ["-G", "x"]
    assert "BatchMode=yes" in run.calls[0][0]  # the configured ssh base, not a bare `ssh`


def test_resolve_has_a_hard_deadline():
    """FINDING 2: a resolver that hangs costs the deadline, never more."""
    import threading
    import time

    release = threading.Event()
    ended = threading.Event()

    def hang(host, port):
        try:
            release.wait(30)
            return []
        finally:
            ended.set()  # runs after `return []` was traced; the test waits for it

    t0 = time.monotonic()
    assert clip._resolve("stuck.invalid", 0.2, hang) == set()
    assert time.monotonic() - t0 < 2
    release.set()
    assert ended.wait(
        5
    )  # the abandoned thread finishes inside the test, not after coverage stopped

    def fail(host, port):
        raise socket.gaierror("nope")

    assert clip._resolve("x", 2, fail) == set()
    assert clip._resolve("x", 2, lambda h, p: [(0, 0, 0, "", ("1.2.3.4", 0))]) == {"1.2.3.4"}


def test_origin_cache_per_client_pid(iso):
    _hosts(iso, "host-a")
    run = Fake(
        tmux=_tmux(clients=_clients((NOW, 77, PANE_SESSION))),
        ssh=_ssh_g({"host-a": "100.64.0.14"}),
    )
    assert _origin(iso, run).alias == "host-a"
    run2 = Fake(tmux=_tmux(clients=_clients((NOW, 77, PANE_SESSION))))  # no ssh: must not resolve
    assert _origin(iso, run2).alias == "host-a"
    # pid reuse from another address is a MISS, and an alias since removed is a miss too
    assert clip._cached_alias(iso.cfg, 77, "192.0.2.5") == ""
    _hosts(iso, "mac")
    assert clip._cached_alias(iso.cfg, 77, "100.64.0.14") == ""


def test_origin_cache_is_bounded_and_never_creates_cct_dir(iso, tmp_path, monkeypatch):
    _hosts(iso, "host-a")
    cfg = iso.cfg
    for pid in range(clip._CACHE_MAX + 5):
        clip._cache_alias(cfg, pid, "1.1.1.1", "host-a")
    data = clip.read_json(clip._cache_path(cfg))
    assert len(data) == clip._CACHE_MAX
    assert str(clip._CACHE_MAX + 4) in data
    gone = dataclasses.replace(cfg, cct_dir=str(tmp_path / "absent"))
    clip._cache_alias(gone, 1, "1.1.1.1", "host-a")
    assert not os.path.exists(gone.cct_dir)

    def boom(*a, **k):
        raise OSError("ro")

    monkeypatch.setattr(clip, "write_json_atomic", boom)
    clip._cache_alias(iso.cfg, 1, "1.1.1.1", "host-a")  # a failed write is silent


# ── the shim end to end ───────────────────────────────────────────────────────────
def _remote_world(iso, clip_answers, activity=NOW - 1, session=PANE_SESSION):
    _hosts(iso, "host-a")
    ssh = _ssh_g({"host-a": "100.64.0.14"})
    ssh.queue.extend(clip_answers)
    run = Fake(tmux=_tmux(clients=_clients((activity, 77, session))), ssh=ssh)
    return run, SSH_ENV.get


def _shim(iso, tool, args, run, environ, execv=None, path=None, pane_env=None, **kw):
    out, err = io.BytesIO(), io.BytesIO()
    cfg = iso.cfg
    cfg.env["TMUX_PANE"] = "%3"
    for k in ("DISPLAY", "WAYLAND_DISPLAY"):
        cfg.env.pop(k, None)  # a pane cct spawned outside the desktop session
    cfg.env.update(pane_env or {})
    if path is not None:
        cfg.env["PATH"] = path  # this Config's own dict: the fixture's tmux keeps its PATH
    kw.setdefault("now", lambda: NOW)
    rc = clip.clip_shim(
        cfg,
        tool,
        args,
        run=run,
        environ_of=environ,
        execv=execv or (lambda *a: pytest.fail("must not exec")),
        out=out,
        err=err,
        **kw,
    )
    return rc, out.getvalue(), err.getvalue().decode()


XCLIP_TARGETS = ["-selection", "clipboard", "-t", "TARGETS", "-o"]
XCLIP_PNG = ["-selection", "clipboard", "-t", "image/png", "-o"]


def test_shim_serves_remote_targets_images_only(iso):
    run, environ = _remote_world(iso, [(0, b"image/png\nTARGETS\ntext/plain\n")])
    rc, out, _ = _shim(iso, "xclip", XCLIP_TARGETS, run, environ)
    assert (rc, out) == (0, b"image/png\n")
    remote_cmd = run.calls[-1][0][-1]
    assert remote_cmd == "cct _clip-read --targets"
    assert run.calls[-1][1]["stdin"] is subprocess.DEVNULL


def test_shim_targets_without_images_is_no_image(iso):
    run, environ = _remote_world(iso, [(0, b"TARGETS\ntext/plain\n")])
    rc, out, _ = _shim(iso, "wl-paste", ["-l"], run, environ)
    assert (rc, out) == (1, b"")


def test_shim_streams_remote_png(iso):
    run, environ = _remote_world(iso, [(0, PNG)])
    rc, out, _ = _shim(iso, "wl-paste", ["--type", "image/png"], run, environ)
    assert (rc, out) == (0, PNG)
    assert run.calls[-1][0][-1] == "cct _clip-read --type image/png"


@pytest.mark.parametrize(
    ("answer", "msg"),
    [
        ((1, b""), "no image on host-a's clipboard (rc 1)"),
        ((0, b""), "no image on host-a's clipboard (rc 0)"),
        (subprocess.TimeoutExpired("ssh", 10), "host-a gave no clipboard within 10s"),
    ],
)
def test_shim_remote_failures_are_no_image(iso, answer, msg):
    run, environ = _remote_world(iso, [answer])
    rc, out, err = _shim(iso, "xclip", XCLIP_PNG, run, environ)
    assert (rc, out) == (1, b"")
    assert msg in err


@pytest.mark.parametrize(
    ("activity", "session"),
    [(NOW - 30, PANE_SESSION), (NOW, "another-session")],
)
def test_shim_without_live_intent_never_pulls(iso, tmp_path, activity, session):
    """RULING 1 end to end: idle or foreign client = no ssh fetch, no real-tool fallback."""
    run, environ = _remote_world(iso, [], activity=activity, session=session)
    rc, out, _ = _shim(iso, "xclip", XCLIP_PNG, run, environ, path=str(tmp_path))
    assert (rc, out) == (1, b"")
    assert not [c for c in run.calls if c[0][-1].startswith("cct ")]


def test_shim_refuses_a_remote_client_it_cannot_place(iso, tmp_path):
    run, environ = _remote_world(iso, [])
    _hosts(iso, "elsewhere")
    rc, _, err = _shim(iso, "xclip", XCLIP_PNG, run, environ, path=str(tmp_path))
    assert rc == 1
    assert "refused (client from 100.64.0.14 matches no host" in err


def test_shim_whole_call_bounded_with_an_unresolvable_alias(iso, tmp_path, monkeypatch):
    """FINDING 2: an alias whose DNS hangs still ends the Ctrl+V inside the resolve budget."""
    import threading
    import time

    monkeypatch.setattr(clip, "RESOLVE_BUDGET", 0.3)  # real clock, shrunken budget
    _hosts(iso, "stuck")
    release = threading.Event()
    hung = []

    def hang(host, port):
        hung.append(threading.current_thread())
        release.wait(60)
        return []

    run = Fake(
        tmux=_tmux(clients=_clients((NOW, 77, PANE_SESSION))),
        ssh=_ssh_g({"stuck": "stuck.invalid"}),
    )
    t0 = time.monotonic()
    rc, _, err = _shim(
        iso, "xclip", XCLIP_PNG, run, SSH_ENV.get, path=str(tmp_path), getaddrinfo=hang
    )
    elapsed = time.monotonic() - t0
    release.set()
    for th in hung:  # let hang() reach its return: coverage stops at the end of the test otherwise
        th.join(5)
    assert hung and not any(th.is_alive() for th in hung)
    assert rc == 1
    assert "matches no host" in err
    assert elapsed < 0.3 + 1


def test_resolve_budget_leaves_room_for_the_fetch():
    assert 0 < clip.RESOLVE_BUDGET < clip.FETCH_TIMEOUT / 2


def test_shim_text_never_crosses_hosts(iso, tmp_path):
    """A text read from a REMOTE client must not reach ssh, nor even tmux."""
    run, environ = _remote_world(iso, [])
    rc, out, err = _shim(
        iso,
        "xclip",
        ["-selection", "clipboard", "-t", "text/plain", "-o"],
        run,
        environ,
        path=str(tmp_path),  # no real xclip
    )
    assert (rc, out) == (1, b"")
    assert "not an image read" in err
    assert run.calls == []


def test_shim_hands_local_clients_to_the_real_tool(iso, tmp_path):
    (tmp_path / "xclip").write_text("#!/bin/sh\n")
    (tmp_path / "xclip").chmod(0o755)
    execs = []
    run = Fake(tmux=_tmux(clients=_clients((NOW, 77, PANE_SESSION))))
    rc, _, _ = _shim(
        iso,
        "xclip",
        XCLIP_TARGETS,
        run,
        lambda pid: {},
        execv=lambda path, argv: execs.append((path, argv)),
        path=os.pathsep.join([clip.shim_dir(), str(tmp_path)]),
    )
    assert execs == [(str(tmp_path / "xclip"), ["xclip", *XCLIP_TARGETS])]
    assert rc == 1  # only reachable because the fake execv returns


def _local_exec(iso, tmp_path, client_env, pane_env=None):
    """Run the shim for a LOCAL viewing client; return (execs, the env the real tool would get)."""
    (tmp_path / "xclip").write_text("#!/bin/sh\n")
    (tmp_path / "xclip").chmod(0o755)
    execs, exec_env = [], {}
    run = Fake(tmux=_tmux(clients=_clients((NOW, 77, PANE_SESSION))))
    _shim(
        iso,
        "xclip",
        XCLIP_TARGETS,
        run,
        lambda pid: client_env if pid == 77 else {},
        execv=lambda path, argv: execs.append((path, argv)),
        path=os.pathsep.join([clip.shim_dir(), str(tmp_path)]),
        exec_env=exec_env,
        pane_env=pane_env,
    )
    return execs, exec_env


def test_shim_local_client_lends_its_display_to_the_real_tool(iso, tmp_path):
    # USER 12-08: kitty on user's desktop attached to a pane cct spawned without DISPLAY:
    # Ctrl+V reached the real xclip with no display, "Can't open display: (null)", no image.
    client = {"DISPLAY": ":1", "XAUTHORITY": "/run/user/1000/gdm/Xauthority", "HOME": "/h"}
    execs, env = _local_exec(iso, tmp_path, client)
    assert execs == [(str(tmp_path / "xclip"), ["xclip", *XCLIP_TARGETS])]
    assert env == {"DISPLAY": ":1", "XAUTHORITY": "/run/user/1000/gdm/Xauthority"}


def test_shim_local_client_on_wayland(iso, tmp_path):
    client = {"WAYLAND_DISPLAY": "wayland-0", "XDG_RUNTIME_DIR": "/run/user/1000"}
    _, env = _local_exec(iso, tmp_path, client)
    assert env == client


def test_shim_local_pane_with_its_own_display_is_left_alone(iso, tmp_path):
    _, env = _local_exec(iso, tmp_path, {"DISPLAY": ":9"}, pane_env={"DISPLAY": ":0"})
    assert env == {}


def test_shim_local_client_without_display_falls_back_to_the_desktop(iso, tmp_path):
    # e.g. a client started from a bare tty: the desktop session's processes still know it
    (tmp_path / "xclip").write_text("#!/bin/sh\n")
    (tmp_path / "xclip").chmod(0o755)
    exec_env = {}
    for tmux, who in (
        (_tmux(clients=_clients((NOW, 77, PANE_SESSION))), "client"),
        (_tmux(rc=1), "none"),
    ):
        exec_env.clear()
        _shim(
            iso,
            "xclip",
            XCLIP_TARGETS,
            Fake(tmux=tmux),
            lambda pid: {} if pid == 77 else {"DISPLAY": ":5"},
            execv=lambda path, argv: None,
            path=os.pathsep.join([clip.shim_dir(), str(tmp_path)]),
            exec_env=exec_env,
        )
        assert exec_env == {"DISPLAY": ":5"}, who


def test_shim_local_without_real_tool(iso, tmp_path):
    rc, _, err = _shim(
        iso, "wl-paste", ["-l"], Fake(tmux=_tmux(rc=1)), lambda pid: {}, path=str(tmp_path)
    )
    assert rc == 1
    assert "no wl-paste here and no remote clipboard (cannot name this pane's session)" in err


# ── the source side ─────────────────────────────────────────────────────────────────
def test_gui_env_own_session_wins():
    env = {"DISPLAY": ":1", "XAUTHORITY": "/x", "HOME": "/h"}
    assert clip.gui_env(env, pids=[1], environ_of=lambda p: pytest.fail("no scan")) == {
        "DISPLAY": ":1",
        "XAUTHORITY": "/x",
    }


def test_gui_env_most_common_session():
    procs = {
        1: {"DISPLAY": ":1", "XAUTHORITY": "/a"},
        2: {"DISPLAY": ":1", "XAUTHORITY": "/a"},
        3: {"DISPLAY": ":99"},
        4: {"HOME": "/h"},
    }
    assert clip.gui_env({}, pids=procs, environ_of=procs.get) == {
        "DISPLAY": ":1",
        "XAUTHORITY": "/a",
    }
    assert clip.gui_env({}, pids=[4], environ_of=procs.get) == {}


def test_gui_env_scans_own_processes(monkeypatch):
    monkeypatch.setattr(clip, "_own_pids", lambda: [5])
    assert clip.gui_env({}, environ_of={5: {"WAYLAND_DISPLAY": "wayland-0"}}.get) == {
        "WAYLAND_DISPLAY": "wayland-0"
    }


def test_own_pids(monkeypatch):
    assert os.getpid() in clip._own_pids()
    real_stat = os.stat

    def fake_stat(p, *a, **k):
        if p == "/proc/1":
            raise OSError("gone")
        return real_stat(p, *a, **k)

    monkeypatch.setattr(os, "listdir", lambda p: ["1", "self", str(os.getpid())])
    monkeypatch.setattr(os, "stat", fake_stat)
    assert clip._own_pids() == [os.getpid()]

    def no_proc(p):
        raise OSError("no /proc")

    monkeypatch.setattr(os, "listdir", no_proc)
    assert clip._own_pids() == []


def test_own_pids_skips_other_users(monkeypatch):
    monkeypatch.setattr(os, "listdir", lambda p: ["1"])
    monkeypatch.setattr(os, "getuid", lambda: -5)
    assert clip._own_pids() == []


def _which(*present):
    return lambda name: f"/usr/bin/{name}" if name in present else None


@pytest.mark.parametrize(
    ("gui", "which", "want", "argv"),
    [
        (
            {"WAYLAND_DISPLAY": "w", "DISPLAY": ":1"},
            _which("wl-paste", "xclip"),
            "targets",
            ["wl-paste", "-l"],
        ),
        (
            {"WAYLAND_DISPLAY": "w"},
            _which("wl-paste"),
            "image/png",
            ["wl-paste", "-t", "image/png"],
        ),
        (
            {"WAYLAND_DISPLAY": "w", "DISPLAY": ":1"},
            _which("xclip"),
            "targets",
            ["xclip", "-selection", "clipboard", "-t", "TARGETS", "-o"],
        ),
        (
            {"DISPLAY": ":1"},
            _which("xclip"),
            "image/bmp",
            ["xclip", "-selection", "clipboard", "-t", "image/bmp", "-o"],
        ),
        ({"DISPLAY": ":1"}, _which(), "targets", None),
        ({}, _which("xclip", "wl-paste"), "targets", None),
    ],
)
def test_reader_argv(gui, which, want, argv):
    req = clip.Request("targets") if want == "targets" else clip.Request("image", want)
    assert clip._reader_argv(gui, req, which) == argv


def _read(iso, args, run, gui=None, which=None):
    iso.env.pop("DISPLAY", None)
    iso.env.pop("WAYLAND_DISPLAY", None)
    if gui is not None:
        iso.env.update(gui)
    out, err = io.BytesIO(), io.BytesIO()
    rc = clip.clip_read(
        iso.cfg, args, run=run, which=which or _which("xclip"), pids=[], out=out, err=err
    )
    return rc, out.getvalue(), err.getvalue().decode()


@pytest.mark.parametrize(
    "args",
    [[], ["--type", "text/plain"], ["--type"], ["--targets", "x"], ["--other"]],
)
def test_clip_read_refuses_non_image_requests(iso, args):
    rc, out, err = _read(iso, args, Fake())
    assert (rc, out) == (2, b"")
    assert "--targets | --type" in err


def test_clip_read_targets_filtered(iso):
    run = Fake(xclip=(0, b"TARGETS\nimage/png\nUTF8_STRING\ntext/plain\n"))
    rc, out, _ = _read(iso, ["--targets"], run, gui={"DISPLAY": ":1"})
    assert (rc, out) == (0, b"image/png\n")
    argv, kw = run.calls[0]
    assert argv == ["xclip", "-selection", "clipboard", "-t", "TARGETS", "-o"]
    assert kw["env"]["DISPLAY"] == ":1"


def test_clip_read_png(iso):
    run = Fake(xclip=(0, PNG))
    assert _read(iso, ["--type", "image/png"], run, gui={"DISPLAY": ":1"})[:2] == (0, PNG)


@pytest.mark.parametrize(
    "answer",
    [(1, b""), (0, b""), subprocess.TimeoutExpired("xclip", 5)],
)
def test_clip_read_failures(iso, answer):
    rc, out, _ = _read(iso, ["--type", "image/png"], Fake(xclip=answer), gui={"DISPLAY": ":1"})
    assert (rc, out) == (1, b"")


def test_clip_read_text_only_clipboard_is_no_image(iso):
    run = Fake(xclip=(0, b"TARGETS\nUTF8_STRING\n"))
    assert _read(iso, ["--targets"], run, gui={"DISPLAY": ":1"})[:2] == (1, b"")


def test_clip_read_headless(iso):
    rc, _, err = _read(iso, ["--targets"], Fake())
    assert rc == 1
    assert "no graphical session" in err


def test_clip_read_defaults_to_shutil_which(iso, monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: None)
    iso.env["DISPLAY"] = ":1"
    out, err = io.BytesIO(), io.BytesIO()
    assert clip.clip_read(iso.cfg, ["--targets"], run=Fake(), pids=[], out=out, err=err) == 1


# ── workstation gate: audit + lock (ruling 2) ───────────────────────────────────────
ME = pwd.getpwuid(os.getuid()).pw_name


def _audit_rows(iso):
    path = os.path.join(iso.cct_dir, clip.AUDIT_NAME)
    with open(path) as fh:
        return [json.loads(ln) for ln in fh]


def test_every_attempt_is_audited_refusals_included(iso):
    iso.env["SSH_CONNECTION"] = "100.64.0.84 40000 100.64.0.14 3921"
    _read(iso, ["--type", "text/plain"], Fake())  # bad request
    _read(iso, ["--targets"], Fake())  # headless
    _read(iso, ["--type", "image/png"], Fake(xclip=(0, PNG)), gui={"DISPLAY": ":1"})  # served
    rows = _audit_rows(iso)
    assert [(r["requested"], r["outcome"]) for r in rows] == [
        ("--type text/plain", "refused"),
        ("--targets", "refused"),
        ("--type image/png", "served"),
    ]
    assert {r["peer"] for r in rows} == {"100.64.0.84"}
    assert rows[0]["reason"] == "not an image request"
    assert rows[1]["reason"] == "no graphical session"
    assert rows[2]["reason"] == f"{len(PNG)} bytes, lock unknown"
    assert set(rows[0]) == {"ts", "peer", "requested", "outcome", "reason"}  # never content
    mode = os.stat(os.path.join(iso.cct_dir, clip.AUDIT_NAME)).st_mode & 0o777
    assert mode == 0o600


def test_audit_tightens_a_loose_file_and_names_local_peers(iso):
    os.makedirs(iso.cct_dir, exist_ok=True)
    path = os.path.join(iso.cct_dir, clip.AUDIT_NAME)
    with open(path, "w"):
        pass
    os.chmod(path, 0o644)
    iso.env.pop("SSH_CONNECTION", None)
    _read(iso, ["--targets"], Fake())
    assert os.stat(path).st_mode & 0o777 == 0o600
    assert _audit_rows(iso)[0]["peer"] == "local"


def test_no_audit_no_image(iso, monkeypatch):
    """Fail closed: a read that cannot be recorded is not served."""
    opened = []

    def no_log(path, *a, **k):
        opened.append(path)
        raise OSError("read-only")

    monkeypatch.setattr(os, "open", no_log)
    rc, out, err = _read(iso, ["--type", "image/png"], Fake(xclip=(0, PNG)), gui={"DISPLAY": ":1"})
    assert (rc, out) == (1, b"")
    assert "cannot write the audit log" in err
    assert opened == [os.path.join(iso.cct_dir, clip.AUDIT_NAME)]


def _loginctl(sessions, props):
    """list-sessions -> `sessions` rows; show-session <id> -> props[id]."""

    def answer(argv):
        if argv[1] == "list-sessions":
            return 0, "".join(f"{sid} 1000 {user} seat0 tty2\n" for sid, user in sessions).encode()
        return 0, props[argv[2]].encode()

    return answer


GRAPHICAL_LOCKED = "Type=x11\nLockedHint=yes\n"
GRAPHICAL_OPEN = "Type=wayland\nLockedHint=no\n"


def test_locked_session_is_refused(iso):
    login = _loginctl([("4", ME), ("9", "someone")], {"4": GRAPHICAL_LOCKED})
    run = Fake(xclip=(0, PNG), loginctl=login)
    rc, out, err = _read(
        iso, ["--type", "image/png"], run, gui={"DISPLAY": ":1"}, which=_which("xclip", "loginctl")
    )
    assert (rc, out) == (1, b"")
    assert "locked" in err
    assert not [c for c in run.calls if c[0][0] == "xclip"]  # the clipboard was never read
    assert _audit_rows(iso)[-1]["reason"] == "session locked"


def test_unlocked_session_is_served(iso):
    login = _loginctl(
        [("2", ME), ("4", ME)], {"2": "Type=tty\nLockedHint=no\n", "4": GRAPHICAL_OPEN}
    )
    run = Fake(xclip=(0, PNG), loginctl=login)
    rc, out, _ = _read(
        iso, ["--type", "image/png"], run, gui={"DISPLAY": ":1"}, which=_which("xclip", "loginctl")
    )
    assert (rc, out) == (0, PNG)
    assert _audit_rows(iso)[-1]["reason"].endswith("lock unlocked")


@pytest.mark.parametrize(
    "login",
    [
        _loginctl([("2", ME)], {"2": "Type=tty\nLockedHint=no\n"}),  # no graphical session
        _loginctl([("3", "someone")], {}),  # none of ours
        subprocess.TimeoutExpired("loginctl", 2),
    ],
)
def test_lock_unknown_proceeds_audited(iso, login):
    run = Fake(xclip=(0, PNG), loginctl=login)
    rc, out, _ = _read(
        iso, ["--type", "image/png"], run, gui={"DISPLAY": ":1"}, which=_which("xclip", "loginctl")
    )
    assert (rc, out) == (0, PNG)
    assert _audit_rows(iso)[-1]["reason"].endswith("lock unknown")


# ── CLI + spawn wiring ─────────────────────────────────────────────────────────────
def test_cli_clip_shim_usage(iso):
    with pytest.raises(CctError, match="_clip-shim <xclip"):
        cli._clip_shim(iso.cfg, [])
    with pytest.raises(CctError, match="_clip-shim <xclip"):
        cli._clip_shim(iso.cfg, ["xsel", "-o"])


def test_cli_routes_to_clip(iso, monkeypatch):
    seen = []
    monkeypatch.setattr(clip, "clip_shim", lambda cfg, tool, args: seen.append((tool, args)) or 0)
    monkeypatch.setattr(clip, "clip_read", lambda cfg, args: seen.append(("read", args)) or 0)
    assert cli._clip_shim(iso.cfg, ["wl-paste", "-l"]) == 0
    assert cli._clip_read(iso.cfg, ["--targets"]) == 0
    assert seen == [("wl-paste", ["-l"]), ("read", ["--targets"])]


def test_spawn_puts_shim_first_on_the_command_line(iso):
    """`new-session -e PATH=` does NOT reach the pane (tmux uses the client's PATH), so the shim
    PATH must be in the command prefix."""
    cfg = iso.cfg
    cfg.env["PATH"] = "/usr/bin:/bin"
    got = lifecycle._with_clip_shim(cfg, {"X": "1"})
    assert got == {"X": "1", "PATH": f"{clip.shim_dir()}:/usr/bin:/bin"}


def test_spawn_without_libexec_is_unchanged(iso, monkeypatch, tmp_path):
    monkeypatch.setattr(clip, "shim_dir", lambda: str(tmp_path / "absent"))
    prefix = {"X": "1"}
    assert lifecycle._with_clip_shim(iso.cfg, prefix) is prefix


# ── #88: the pane comes from process ancestry, not the env var ───────────────────────
def test_origin_refuses_a_pane_that_is_not_in_my_ancestry(iso):
    """A process in session B exporting session A's pane id must not pass the gate. Revert the
    ancestry check -> this returns an Origin for the exported pane -> RED."""
    _hosts(iso, "host-a")
    run = Fake(tmux=_tmux(clients=_clients((NOW, 77, PANE_SESSION))))
    cfg = iso.cfg
    cfg.env["TMUX_PANE"] = "%9"  # exported from another pane; my ancestry says %3
    got = clip.find_origin_host(cfg, run, SSH_ENV.get, now=lambda: NOW)
    assert got.alias == "" and got.remote is True
    assert "TMUX_PANE %9 does not match" in got.why and "%3" in got.why
    assert not [c for c in run.calls if c[0][1] == "display-message"]  # refused before the lookup


def test_origin_refuses_when_no_pane_is_an_ancestor(iso, monkeypatch):
    monkeypatch.setattr(clip, "_ancestor_pids", lambda pid=None: [1234])
    run = Fake(tmux=_tmux(clients=_clients((NOW, 77, PANE_SESSION))))
    got = _origin(iso, run)
    assert got.alias == "" and "(none)" in got.why


def test_ancestor_pids_walks_proc_and_stops(monkeypatch):
    chain = _REAL_ANCESTORS(os.getpid())
    assert chain[0] == os.getpid() and len(chain) == len(set(chain))
    assert 1 not in chain
    assert _REAL_ANCESTORS(2**31 - 1) == [2**31 - 1]  # unreadable: just itself, no raise
    monkeypatch.setattr(os, "getpid", lambda: 2**31 - 1)
    assert _REAL_ANCESTORS() == [2**31 - 1]  # default start is this process


def test_pane_of_ancestry_skips_malformed_rows():
    run = Fake(tmux=(0, b"junk\n%1 x\n %2 7\n%3 8\n"))
    assert clip._pane_of_ancestry(run, [8], 1) == "%3"
    assert clip._pane_of_ancestry(run, [99], 1) == ""


def _holder_record(cfg, name, pid, pane, start=None):
    from cct import ptyhost
    from cct.jsonio import write_json_atomic

    os.makedirs(cfg.pty_dir, exist_ok=True)
    start = ptyhost._proc_start(pid) if start is None else start
    write_json_atomic(
        os.path.join(cfg.pty_dir, name),
        {"holder_pid": pid, "holder_start": start, "pane_id": pane},
    )


def test_pane_of_a_pty_holder_that_is_not_below_its_pane(iso):
    """Pty mode: claude's holder is setsid'd and reparented to 1, so the pane root (the face) is
    NOT an ancestor. The holder's record names its pane. Revert the holder lookup -> '' -> RED."""
    cfg = iso.cfg
    me = os.getpid()
    run = Fake(tmux=(0, b"%10 3260376\n%11 5\n"))
    anc = [3459383, me]  # claude, then the holder (this test process plays it)
    _holder_record(cfg, "a.json", me, "%10")
    assert clip._pane_of_ancestry(run, anc, 1, cfg) == "%10"
    assert clip._pane_of_ancestry(run, anc, 1) == ""  # no cfg: the plain ancestry walk only
    # spoof guard: the resolved pane is the HOLDER's, so another TMUX_PANE still mismatches
    cfg.env["TMUX_PANE"] = "%11"
    got = clip.find_origin_host(cfg, run, SSH_ENV.get, now=lambda: NOW, ancestors=lambda: anc)
    assert "TMUX_PANE %11 does not match" in got.why and "%10" in got.why


def test_a_holder_record_must_be_live_current_and_listed(iso):
    cfg = iso.cfg
    me = os.getpid()
    run = Fake(tmux=(0, b"%10 1\n"))
    pty = cfg.pty_dir
    assert clip._pane_of_ancestry(run, [me], 1, cfg) == ""  # no pty dir at all
    _holder_record(cfg, "stale.json", me, "%10", start="1")  # recycled pid: start ticks differ
    _holder_record(cfg, "gone.json", me, "%99")  # pane no longer listed by tmux
    _holder_record(cfg, "other.json", me + 1, "%10")  # not my ancestor
    _holder_record(cfg, "empty.json", 2**31 - 1, "%10", start="")  # unreadable pid
    with open(os.path.join(pty, "broken.json"), "w") as fh:
        fh.write("not json")
    with open(os.path.join(pty, "a.sock"), "w") as fh:
        fh.write("{}")
    assert clip._pane_of_ancestry(run, [me, 2**31 - 1], 1, cfg) == ""
    _holder_record(cfg, "ok.json", me, "%10")
    assert clip._pane_of_ancestry(run, [me], 1, cfg) == "%10"


# ── #88: clip-audit.log rotates ─────────────────────────────────────────────────────
def test_audit_rotates_once_over_the_cap(iso, monkeypatch):
    """The log had no cap. Revert the rotation -> no generation -> RED."""
    monkeypatch.setattr(clip, "AUDIT_MAX_BYTES", 200)
    cfg = iso.cfg
    path = os.path.join(iso.cct_dir, clip.AUDIT_NAME)
    for i in range(6):
        assert clip._audit(cfg, ["x"], "refused", f"reason {i}" + "x" * 40)
    assert os.path.exists(path + ".000001")
    assert os.path.getsize(path) <= 200 + 200
    assert os.stat(path).st_mode & 0o777 == 0o600
