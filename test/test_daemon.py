"""cct-46 — the per-host poll helper (cct/daemon.py)."""

import contextlib
import json
import os
import socket
import subprocess
import sys
import threading
import time

import pytest

from cct import daemon

CCT_BIN = os.path.join(os.path.dirname(__file__), "..", "bin", "cct")


@pytest.fixture(autouse=True)
def _stable_source_stamp(monkeypatch):
    """The server's stale check compares the sources' newest mtime with the one it started with.
    A mutation replay rewriting cct/*.py in the same checkout (the gate runs them beside the
    suite) made a live test server answer "fallback" mid-test. The checkout's stamp is a
    constant here; a test that wants a stale server sets `srv.stamp` itself."""
    real = daemon.source_stamp
    monkeypatch.setattr(
        daemon,
        "source_stamp",
        lambda root=daemon.ROOT: 1000.0 if root == daemon.ROOT else real(root),
    )


def _env(home):
    return {"PATH": os.environ["PATH"], "HOME": str(home)}


def _req(_argv, home, **kw):
    base = {"argv": _argv, "cwd": str(home), "env": _env(home), "root": daemon.ROOT}
    return json.dumps({**base, **kw}).encode()


def test_dm_01_allow_list():
    ok = [["peek", "a"], ["ls"], ["ls", "--json"], ["top", "--json"], ["_hb-status", "x"]]
    no = [[], ["send", "a", "b"], ["top"], ["ls", "--archived"], ["spawn"], ["kill", "x"]]
    assert all(daemon.allowed(a) for a in ok)
    assert not any(daemon.allowed(a) for a in no)


def test_dm_02_plain_cct_dir(tmp_path):
    h = str(tmp_path)
    assert daemon.plain_cct_dir({"HOME": h}) == os.path.join(h, ".cct")
    assert daemon.plain_cct_dir({"HOME": h, "CCT_DIR": "/x/y"}) == "/x/y"
    for bad in ("$HOME/x", "~/x", "a b", ""):
        assert daemon.plain_cct_dir({"HOME": h, "CCT_DIR": bad}) is None
    (tmp_path / ".cct").mkdir()
    (tmp_path / ".cct" / "config").write_text("CCT_DIR=/elsewhere\n")
    assert daemon.plain_cct_dir({"HOME": h}) is None  # a relocating profile: in-process decides
    assert daemon.plain_cct_dir({"HOME": h, "CCT_PROFILE": str(tmp_path)}) is None  # unreadable
    assert daemon.plain_cct_dir({"HOME": h, "CCT_DIR": "/z"}) == "/z"  # env wins, no profile read


def test_dm_03b_cache_key_is_shared_across_panes_but_not_across_tmux_servers():
    """S7: the same poll from different panes of one server must share one cache entry."""
    base = {"TMUX": "/tmp/tmux-1/default,1,0", "HOME": "/h"}
    a = daemon.cache_key(["ls"], "/c", {**base, "TMUX_PANE": "%1"})
    assert a == daemon.cache_key(["ls"], "/c", {**base, "TMUX_PANE": "%7"})
    assert a == daemon.cache_key(["ls"], "/c", base)
    assert a != daemon.cache_key(["ls"], "/c", {**base, "TMUX": "/tmp/tmux-1/other,2,0"})


def test_dm_03_cache_key_ignores_noise_keeps_steering_env():
    a = daemon.cache_key(["ls"], "/c", {"CCT_X": "1", "RANDOM_NOISE": "a", "HOME": "/h"})
    assert a == daemon.cache_key(["ls"], "/c", {"CCT_X": "1", "RANDOM_NOISE": "b", "HOME": "/h"})
    assert a != daemon.cache_key(["ls"], "/c", {"CCT_X": "2", "HOME": "/h"})
    assert a != daemon.cache_key(["ls"], "/d", {"CCT_X": "1", "HOME": "/h"})


def test_dm_04_handle_runs_with_callers_env_and_caches(tmp_path, monkeypatch):
    calls = []

    def fake(req):
        calls.append(req["argv"])
        return {"rc": 0, "out": f"n{len(calls)}", "err": ""}

    monkeypatch.setattr(daemon, "run_request", fake)
    t = [0.0]
    srv = daemon.Server(str(tmp_path), ttl=1.0, clock=lambda: t[0])
    assert srv.handle(_req(["ls"], tmp_path))["out"] == "n1"
    assert srv.handle(_req(["ls"], tmp_path))["out"] == "n1"  # inside the ttl: cached
    t[0] = 2.0
    assert srv.handle(_req(["ls"], tmp_path))["out"] == "n2"  # expired: re-run
    assert len(calls) == 2
    srv0 = daemon.Server(str(tmp_path), ttl=0)
    srv0.handle(_req(["ls"], tmp_path))
    srv0.handle(_req(["ls"], tmp_path))
    assert len(calls) == 4 and srv0.cache == {}  # ttl 0 = no caching


def test_dm_04b_a_peek_is_never_served_from_the_cache(tmp_path, monkeypatch):
    """M23 D3: a cached peek said `idle` for a pane that had gone busy (up to a TTL stale)."""
    calls = []

    def fake(req):
        calls.append(req["argv"])
        return {"rc": 0, "out": f"state{len(calls)}", "err": ""}

    monkeypatch.setattr(daemon, "run_request", fake)
    srv = daemon.Server(str(tmp_path), ttl=60.0, clock=lambda: 0.0)
    for want in ("state1", "state2", "state3"):  # same instant, same argv: still re-run
        assert srv.handle(_req(["peek", "--", "x", "--json"], tmp_path))["out"] == want
    assert srv.cache == {}
    srv.handle(_req(["ls"], tmp_path))  # the other polled verbs keep their cache
    srv.handle(_req(["ls"], tmp_path))
    assert len(calls) == 4 and len(srv.cache) == 1


def test_dm_04c_per_verb_ttl_and_explicit_ttl_override(tmp_path, monkeypatch):
    """ls/top live 3 s by default, peek is never cached, any explicit ttl is uniform."""
    calls = []

    def fake(req):
        calls.append(req["argv"][0])
        return {"rc": 0, "out": f"n{len(calls)}", "err": ""}

    monkeypatch.setattr(daemon, "run_request", fake)
    t = [0.0]
    srv = daemon.Server(str(tmp_path), clock=lambda: t[0], verb_ttl=daemon.DEFAULT_VERB_TTL)
    assert (srv.ttl_for("ls"), srv.ttl_for("top"), srv.ttl_for("_hb-status")) == (3.0, 3.0, 1.0)
    polls = (["ls"], ["top", "--json"], ["_hb-status"], ["peek", "--", "x", "--json"])
    for argv in polls:
        srv.handle(_req(argv, tmp_path))
    t[0] = 2.5  # ls/top still fresh, _hb-status (1 s) expired, peek always re-runs
    for argv in polls:
        srv.handle(_req(argv, tmp_path))
    assert calls == ["ls", "top", "_hb-status", "peek", "_hb-status", "peek"]
    t[0] = 3.5  # past 3 s: ls re-runs
    srv.handle(_req(["ls"], tmp_path))
    assert calls[-1] == "ls"
    flat = daemon.Server(str(tmp_path), ttl=1.0, clock=lambda: t[0])  # explicit ttl: no map
    assert flat.ttl_for("ls") == 1.0 and flat.verb_ttl == {}
    off = daemon.Server(str(tmp_path), clock=lambda: t[0], verb_ttl={"ls": 0.0})
    off.handle(_req(["ls"], tmp_path))
    assert off.cache == {}  # a verb ttl of 0 disables caching for that verb


def test_dm_05_handle_refuses_anything_odd(tmp_path, monkeypatch):
    monkeypatch.setattr(daemon, "run_request", lambda r: pytest.fail("must not run"))
    srv = daemon.Server(str(tmp_path))
    fb = {"fallback": True}
    assert srv.handle(b"not json") == fb
    assert srv.handle(b"{}") == fb
    assert srv.handle(_req(["send", "a", "b"], tmp_path)) == fb  # not allow-listed
    assert srv.handle(_req(["ls"], tmp_path, root="/other/tree")) == fb  # a different cct tree
    assert srv.handle(_req(["ls"], tmp_path, argv=["ls", 1])) == fb
    assert srv.handle(_req(["ls"], tmp_path, env={"A": 1})) == fb
    assert srv.handle(_req(["ls"], tmp_path, cwd=5)) == fb
    srv.stamp = -1.0  # sources changed since start
    assert srv.handle(_req(["ls"], tmp_path)) == fb and srv.stale


def test_dm_06_run_request_captures_and_restores(tmp_path, monkeypatch):
    from cct import cli

    seen = {}

    def main(argv):
        seen["env"] = os.environ.get("MARK")
        seen["cwd"] = os.getcwd()
        print("out", argv)
        print("err", file=sys.stderr)
        return 7

    monkeypatch.setattr(cli, "main", main)
    before = (dict(os.environ), os.getcwd())
    rep = daemon.run_request({"argv": ["ls"], "cwd": str(tmp_path), "env": {"MARK": "m"}})
    assert rep == {"rc": 7, "out": "out ['ls']\n", "err": "err\n"}
    assert seen == {"env": "m", "cwd": str(tmp_path)}
    assert (dict(os.environ), os.getcwd()) == before
    rep = daemon.run_request({"argv": ["ls"], "cwd": "/no/such/dir", "env": {}})
    assert rep["rc"] == 7  # an unreachable cwd does not abort the request

    def boom(argv):
        raise RuntimeError("x")

    monkeypatch.setattr(cli, "main", boom)
    rep = daemon.run_request({"argv": ["ls"], "cwd": str(tmp_path), "env": {}})
    assert rep["rc"] == 1 and "RuntimeError" in rep["err"]
    for code, want in ((None, 0), (3, 3), ("msg", 1)):
        monkeypatch.setattr(cli, "main", lambda a, c=code: sys.exit(c))
        assert daemon.run_request({"argv": ["ls"], "cwd": ".", "env": {}})["rc"] == want


def test_dm_07_source_stamp(tmp_path):
    (tmp_path / "cct").mkdir()
    assert daemon.source_stamp(str(tmp_path)) == 0.0
    (tmp_path / "cct" / "a.py").write_text("")
    (tmp_path / "cct" / "b.txt").write_text("")
    assert daemon.source_stamp(str(tmp_path)) > 0
    assert daemon.source_stamp(str(tmp_path / "missing")) == 0.0


def _serve(tmp_path, ttl=0.0):
    # max_rss_mb=0: the default cap (100 MB) is compared with THIS process's RSS, and a pytest
    # worker late in a gate run is far above it, so the server went stale after its first answer
    # and the next request found no socket (test_dm_23 failed in trains 86/86b, passed alone)
    srv = daemon.Server(str(tmp_path), ttl, max_rss_mb=0)
    s = srv.bind()
    th = threading.Thread(target=srv.serve_forever, args=(s,), daemon=True)
    th.start()
    return srv, th


def _stop(srv, th):
    """Stop a test server. The loop may already have seen `stale` (a probe connection handled
    late) and unlinked its socket, so the wake-up connect is allowed to find nothing."""
    srv.stale = True
    with contextlib.suppress(OSError):
        socket.socket(socket.AF_UNIX).connect(srv.path)
    th.join(5)


def test_dm_08_socket_is_0600_and_second_daemon_refuses(tmp_path):
    srv, th = _serve(tmp_path)
    try:
        assert oct(os.stat(srv.path).st_mode & 0o777) == "0o600"
        with pytest.raises(SystemExit, match="already running"):
            daemon.Server(str(tmp_path)).bind()
        # a stale socket file of a dead daemon is replaced
        _stop(srv, th)
        assert not os.path.exists(srv.path)  # clean shutdown unlinks
        open(srv.path, "w").close()  # a leftover file
        s2 = daemon.Server(str(tmp_path)).bind()
        s2.close()
    finally:
        _stop(srv, th)


def test_dm_09_client_roundtrip_and_fallbacks(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(daemon, "run_request", lambda r: {"rc": 4, "out": "OUT", "err": "ERR"})
    srv, th = _serve(tmp_path)
    env = {**_env(tmp_path), "CCT_DIR": str(tmp_path)}
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False, raising=False)
    try:
        assert daemon.try_client(["ls"], env) == 4
        cap = capsys.readouterr()
        assert (cap.out, cap.err) == ("OUT", "ERR")
        assert daemon.try_client(["send", "a", "b"], env) is None  # not allow-listed
        assert daemon.try_client(["ls"], {**env, "CCT_NO_DAEMON": "1"}) is None  # opt-out
        assert daemon.try_client(["ls"], {**env, "CCT_DIR": "a b"}) is None  # unusual dir
        srv.stamp = -1.0  # the daemon's code is stale: it answers "fallback" and exits
        assert daemon.try_client(["ls"], env) is None
        th.join(5)
        assert not th.is_alive()
    finally:
        _stop(srv, th)
    assert daemon.try_client(["ls"], env) is None  # no socket: in-process


def test_dm_10_client_never_serves_a_tty_or_a_dead_socket(tmp_path, monkeypatch):
    env = {**_env(tmp_path), "CCT_DIR": str(tmp_path)}
    open(daemon.sock_path(str(tmp_path)), "w").close()  # a socket file nobody listens on
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False, raising=False)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: False, raising=False)
    assert daemon.try_client(["ls"], env) is None
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True, raising=False)
    assert daemon.try_client(["ls"], env) is None


def test_dm_11_wrong_uid_and_oversize_are_refused(tmp_path, monkeypatch):
    srv, th = _serve(tmp_path)
    try:

        def ask(payload, uid=None):
            if uid is not None:
                monkeypatch.setattr(os, "getuid", lambda: uid)
            c = socket.socket(socket.AF_UNIX)
            c.connect(srv.path)
            c.sendall(payload)
            c.shutdown(socket.SHUT_WR)
            out = b""
            while chunk := c.recv(65536):
                out += chunk
            c.close()
            return json.loads(out)

        assert ask(b"x" * (daemon.MAX_REQUEST + 10)) == {"fallback": True}
        assert ask(b"{}", uid=os.getuid() + 1) == {"fallback": True}
    finally:
        monkeypatch.undo()
        _stop(srv, th)


def test_dm_12_main_binds_and_serves_until_stale(tmp_path, monkeypatch):
    seen = {}

    def fake_serve(self, s):
        seen["ttl"], seen["path"], seen["verb_ttl"] = self.ttl, self.path, self.verb_ttl
        s.close()
        return 0

    monkeypatch.setattr(daemon.Server, "serve_forever", fake_serve)
    home = tmp_path / "h"
    home.mkdir()
    assert daemon.main(["--ttl", "2.5"], {"HOME": str(home)}) == 0
    assert (seen["ttl"], seen["path"]) == (2.5, str(home / ".cct" / "cctd.sock"))
    assert daemon.main([], {"HOME": str(home), "CCT_DAEMON_TTL": "0.5"}) == 0
    assert seen["ttl"] == 0.5
    assert daemon.main([], {"HOME": str(home), "CCT_DIR": "$X"}) == 0  # unusual: default dir
    assert seen["verb_ttl"] == daemon.DEFAULT_VERB_TTL  # nothing set: ls/top get 3 s
    assert daemon.main(["--ttl", "1"], {"HOME": str(home)}) == 0
    assert seen["verb_ttl"] == {}  # an explicit ttl is uniform
    assert daemon.main([], {"HOME": str(home), "CCT_DAEMON_TTL": "1.0"}) == 0
    assert seen["verb_ttl"] == {}  # even when it equals the default


def test_dm_13_end_to_end_through_bin_cct(tmp_path):
    """The real entry point: daemon answers, output equals the in-process run, no cct.cli import."""
    env = _env(tmp_path)
    p = subprocess.Popen([sys.executable, CCT_BIN, "_daemon", "--ttl", "0"], env=env)
    sock = tmp_path / ".cct" / "cctd.sock"
    try:
        deadline = time.monotonic() + 10
        while not sock.exists() and time.monotonic() < deadline:
            time.sleep(0.1)
        assert sock.exists()

        def run(*a, extra=None):
            return subprocess.run(
                [sys.executable, "-X", "importtime", CCT_BIN, *a],
                env={**env, **(extra or {})},
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )

        via = run("ls", "--json")
        direct = run("ls", "--json", extra={"CCT_NO_DAEMON": "1"})
        assert (via.returncode, via.stdout) == (direct.returncode, direct.stdout)
        assert "cct.cli" not in via.stderr and "cct.cli" in direct.stderr
        bad = run("ls", "--josn")  # a usage error keeps its rc and message
        want = run("ls", "--josn", extra={"CCT_NO_DAEMON": "1"})
        assert (bad.returncode, "unknown flag" in bad.stderr) == (want.returncode, True)
    finally:
        p.terminate()
        p.wait(10)


def test_dm_14_big_replies_are_not_cached_and_the_cache_is_bounded(tmp_path, monkeypatch):
    big = {"rc": 0, "out": "x" * (daemon.CACHE_MAX_BYTES + 1), "err": ""}
    reps = iter([big, big])
    monkeypatch.setattr(daemon, "run_request", lambda r: next(reps))
    srv = daemon.Server(str(tmp_path), ttl=60)
    srv.handle(_req(["ls"], tmp_path))
    srv.handle(_req(["ls"], tmp_path))
    assert srv.cache == {}  # never held: both calls ran
    monkeypatch.setattr(daemon, "run_request", lambda r: {"rc": 0, "out": "o", "err": ""})
    monkeypatch.setattr(daemon, "CACHE_MAX_ENTRIES", 3)
    for i in range(6):
        srv.handle(_req(["ls", f"n{i}"], tmp_path))
    assert len(srv.cache) == 3


def test_dm_14b_a_574kb_listing_is_cached_and_the_total_is_bounded(tmp_path, monkeypatch):
    """user's `ls --all --json` is 574 KB: over the old 256 KB cap, so it never cached."""
    rep = {"rc": 0, "out": "x" * (574 * 1024), "err": ""}
    calls = []
    monkeypatch.setattr(daemon, "run_request", lambda r: calls.append(1) or dict(rep))
    srv = daemon.Server(str(tmp_path), ttl=60)
    srv.handle(_req(["ls", "--all", "--json"], tmp_path))
    srv.handle(_req(["ls", "--all", "--json"], tmp_path))
    assert len(calls) == 1  # the second was a hit
    for i in range(10):  # distinct keys: the total bound stops the pile
        srv.handle(_req(["ls", f"n{i}"], tmp_path))
    held = sum(len(v[1]["out"]) for v in srv.cache.values())
    assert held <= daemon.CACHE_TOTAL_BYTES


def test_dm_15_rss_over_the_cap_makes_the_daemon_exit_after_the_reply(tmp_path, monkeypatch):
    monkeypatch.setattr(daemon, "run_request", lambda r: {"rc": 0, "out": "o", "err": ""})
    srv = daemon.Server(str(tmp_path), ttl=0, max_rss_mb=50)
    monkeypatch.setattr(daemon, "rss_mb", lambda: 49.0)
    assert srv.handle(_req(["ls"], tmp_path))["out"] == "o" and not srv.stale
    monkeypatch.setattr(daemon, "rss_mb", lambda: 51.0)
    assert srv.handle(_req(["ls"], tmp_path))["out"] == "o"  # still answered
    assert srv.stale
    off = daemon.Server(str(tmp_path), ttl=0, max_rss_mb=0)  # 0 = no cap
    off.handle(_req(["ls"], tmp_path))
    assert not off.stale


def test_dm_16_rss_and_reclaim_helpers(monkeypatch):
    assert daemon.rss_mb() > 1
    monkeypatch.setattr(daemon.os, "sysconf", lambda n: (_ for _ in ()).throw(ValueError()))
    assert daemon.rss_mb() == 0.0
    daemon.reclaim()  # real libc

    def nolibc(name):
        raise OSError(name)

    monkeypatch.setattr(daemon.ctypes, "CDLL", nolibc)
    daemon.reclaim()  # no libc / no malloc_trim: still just a gc


def test_dm_17_main_reads_the_rss_cap(tmp_path, monkeypatch):
    seen = {}
    monkeypatch.setattr(
        daemon.Server,
        "serve_forever",
        lambda self, s: seen.update(c=self.max_rss_mb) or s.close() or 0,
    )
    assert daemon.main([], {"HOME": str(tmp_path), "CCT_DAEMON_MAX_RSS_MB": "77"}) == 0
    assert seen["c"] == 77.0


def test_dm_17b_main_reads_the_child_cap(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(
        daemon.Server,
        "serve_forever",
        lambda self, s: seen.append(self.max_children) or s.close() or 0,
    )
    home = {"HOME": str(tmp_path)}
    assert daemon.main([], home) == 0
    assert daemon.main([], {**home, "CCT_DAEMON_MAX_CHILDREN": "6"}) == 0
    assert daemon.main([], {**home, "CCT_DAEMON_MAX_CHILDREN": "0"}) == 0
    assert seen == [4, 6, 1]  # default 4, the knob, and never below 1


def _switched(monkeypatch):
    """Install the Switch proxies for ONE test body (pytest's capture swaps sys.stdout between
    fixture setup and the call, so a fixture cannot do this) and put the real streams back after."""
    monkeypatch.setattr(sys, "stdout", sys.stdout)
    monkeypatch.setattr(sys, "stderr", sys.stderr)
    daemon.install_streams(preload=False)


def test_dm_18_every_request_gets_its_own_output_through_the_switch(monkeypatch):
    """THE REGRESSION (90 min of empty answers): a function whose `out=sys.stdout` default froze
    at import used to print into request 1's dead buffer, so request 2 came back as 0 bytes."""
    from cct import cli

    _switched(monkeypatch)

    def default_out(out=sys.stdout):  # bound NOW, while the Switch is installed -- as at import
        out.write("via-default\n")

    def main(argv):
        default_out()
        print("via-print", argv[0])
        print("e", file=sys.stderr)
        return 3

    monkeypatch.setattr(cli, "main", main)
    first = daemon.run_request({"argv": ["a"], "cwd": ".", "env": {}})
    second = daemon.run_request({"argv": ["b"], "cwd": ".", "env": {}})
    assert first == {"rc": 3, "out": "via-default\nvia-print a\n", "err": "e\n"}
    assert second == {"rc": 3, "out": "via-default\nvia-print b\n", "err": "e\n"}
    assert sys.stdout.target is None and sys.stderr.target is None  # re-pointed back
    assert sys.stdout.isatty() is False
    assert sys.stdout.encoding  # attribute access falls through to the current stream


def test_dm_19_switch_without_a_request_writes_to_the_real_stream(monkeypatch, capsys):
    _switched(monkeypatch)
    sys.stdout.write("direct")
    sys.stdout.flush()
    assert capsys.readouterr().out == "direct"


def test_dm_20_install_streams_is_idempotent_and_preloads_cli(monkeypatch):
    monkeypatch.setattr(sys, "stdout", sys.stdout)
    monkeypatch.setattr(sys, "stderr", sys.stderr)
    daemon.install_streams()
    first = sys.stdout
    daemon.install_streams()
    assert sys.stdout is first and isinstance(sys.stderr, daemon.Switch)


def test_dm_21_client_never_returns_an_empty_or_invalid_reply(tmp_path, monkeypatch, capsys):
    env = {**_env(tmp_path), "CCT_DIR": str(tmp_path)}
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False, raising=False)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: False, raising=False)
    for rep in (
        {"rc": 0, "out": "", "err": ""},  # the original bug: empty, rc 0
        {"rc": 0, "out": None, "err": ""},  # not text
        {"rc": 0, "out": "x", "err": 5},
    ):
        monkeypatch.setattr(daemon, "run_request", lambda r, rep=rep: rep)
        srv, th = _serve(tmp_path)
        try:
            assert daemon.try_client(["ls", "--json"], env) is None
            assert capsys.readouterr().out == ""
        finally:
            _stop(srv, th)
    log = (tmp_path / "cctd-client.log").read_text()
    assert "empty reply for ['ls', '--json'] rc=0" in log


def test_dm_22_note_is_capped(tmp_path):
    daemon.note(str(tmp_path), "one")
    p = tmp_path / "cctd-client.log"
    p.write_text("x" * (64 * 1024 + 1))
    daemon.note(str(tmp_path), "two")
    assert p.read_text().endswith(" two\n") and len(p.read_text()) < 100
    daemon.note("/no/such/dir", "ignored")  # best effort, never raises


def test_dm_23_a_valid_empty_hb_status_is_served_not_a_fallback(tmp_path, monkeypatch, capsys):
    env = {**_env(tmp_path), "CCT_DIR": str(tmp_path)}
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False, raising=False)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: False, raising=False)
    monkeypatch.setattr(daemon, "run_request", lambda r: {"rc": 2, "out": "", "err": ""})
    monkeypatch.setattr(daemon, "rss_mb", lambda: 10_000.0)  # a fat worker: must not matter here
    srv, th = _serve(tmp_path)
    try:
        assert daemon.try_client(["_hb-status", "x"], env) == 2  # served, rc kept, nothing printed
        out = capsys.readouterr()
        assert (out.out, out.err) == ("", "")
        assert daemon.try_client(["peek", "x"], env) is None  # empty from a verb that cannot be
    finally:
        _stop(srv, th)
    assert (
        "hb-status" not in (tmp_path / "cctd-client.log").read_text()
    )  # no spam for the valid one


def test_dm_24_the_empty_ok_mark_is_only_trusted_for_its_verbs(tmp_path, monkeypatch):
    env = {**_env(tmp_path), "CCT_DIR": str(tmp_path)}
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False, raising=False)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: False, raising=False)
    path = daemon.sock_path(str(tmp_path))
    srv = socket.socket(socket.AF_UNIX)
    srv.bind(path)
    srv.listen(4)

    def forge():  # a daemon that claims empty_ok for everything
        for _ in range(2):
            c, _ = srv.accept()
            c.recv(65536)
            c.sendall(json.dumps({"rc": 0, "out": "", "err": "", "empty_ok": True}).encode())
            c.close()

    th = threading.Thread(target=forge, daemon=True)
    th.start()
    assert daemon.try_client(["ls", "--json"], env) is None  # `ls` can never be validly empty
    assert daemon.try_client(["_hb-status", "x"], env) == 0
    th.join(5)
    srv.close()


def test_dm_25_an_empty_ls_names_answer_is_trusted_but_other_empty_ls_is_not():
    assert daemon.is_empty_ok(["ls", "--names"])
    assert daemon.is_empty_ok(["_hb-status", "x"])
    assert not daemon.is_empty_ok(["ls", "--json"])
    assert not daemon.is_empty_ok(["ls"])
    assert not daemon.is_empty_ok(["peek", "--names"])


def test_dm_25_a_daemon_that_answers_fallback_runs_the_verb_in_process(tmp_path, monkeypatch):
    """The client's `fallback` line, on its own: a bare one-shot socket answers it (no Server)."""
    path = daemon.sock_path(str(tmp_path))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    srv = socket.socket(socket.AF_UNIX)
    srv.bind(path)
    srv.listen(1)

    def answer():
        c, _ = srv.accept()
        c.recv(65536)
        c.sendall(b'{"fallback": true}')
        c.close()

    th = threading.Thread(target=answer, daemon=True)
    th.start()
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False, raising=False)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: False, raising=False)
    try:
        assert daemon.try_client(["ls"], {**_env(tmp_path), "CCT_DIR": str(tmp_path)}) is None
    finally:
        th.join(5)
        srv.close()
