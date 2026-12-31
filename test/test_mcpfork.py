"""WO-8: an MCP tool call runs in a forked child of the warm server, not a fresh python.

A fork is only taken when the sources on disk are the ones the server imported (no deploy since)
and the server is single-threaded; otherwise (and always when in doubt) the subprocess path runs
exactly as before. The child must answer exactly what the subprocess would: same rc, stdout and
stderr, the caller's environment, nothing leaking onto the server's own stdout (the JSON-RPC
channel), a timeout kills the child, and a crash or exit code comes back as a plain rc."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time

import pytest

from cct import cli, daemon, mcp


@pytest.fixture
def warm(monkeypatch):
    """A fork is allowed, whatever else is running on the box.

    `_can_fork` compares the sources' newest mtime with the start stamp and wants ONE thread.
    Under the gate both are false for reasons that are not the test's business: a mutation
    replay rewrites cct/*.py in the same checkout, and an xdist worker has execnet threads.
    So the stamp is a constant and the thread count is 1; the tests of those two guards (fork_02,
    fork_03) change their own half explicitly.
    """
    import warnings

    warnings.filterwarnings(
        "ignore", message=".*multi-threaded, use of fork.*", category=DeprecationWarning
    )
    monkeypatch.setattr(daemon, "source_stamp", lambda root=daemon.ROOT: 1000.0)
    monkeypatch.setattr(threading, "active_count", lambda: 1)
    monkeypatch.setitem(mcp._FORK_STAMP, "start", 1000.0)


def test_fork_01_same_answer_as_the_subprocess_and_no_cct_subprocess(iso, warm, monkeypatch):
    real = subprocess.run
    started = []

    def spy(cmd, *a, **k):
        started.append(cmd)
        return real(cmd, *a, **k)

    monkeypatch.setattr(subprocess, "run", spy)
    for argv in (["--version"], ["who"], ["send", "--", "nobody", "x"]):
        monkeypatch.setitem(mcp._FORK_STAMP, "start", None)
        want = mcp._run_cct(iso.cfg, argv)
        assert [c for c in started if c[:1] == [sys.executable]], argv  # it did start a python
        started.clear()
        monkeypatch.setitem(mcp._FORK_STAMP, "start", daemon.source_stamp())  # the fork path
        got = mcp._run_cct(iso.cfg, argv)
        assert not [c for c in started if c[:1] == [sys.executable]], argv  # no new python
        assert got == want, argv
        started.clear()


def test_fork_02_a_deploy_since_the_server_started_takes_the_subprocess(iso, warm, monkeypatch):
    monkeypatch.setitem(
        mcp._FORK_STAMP, "start", daemon.source_stamp() - 5.0
    )  # sources newer: deployed
    calls = []
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **k: calls.append(a) or subprocess.CompletedProcess(a, 0, "v\n", ""),
    )
    assert mcp._run_cct(iso.cfg, ["--version"]) == (0, "v\n", "")
    assert len(calls) == 1


def test_fork_03_doubt_means_subprocess(iso, warm, monkeypatch):
    assert mcp._can_fork()
    monkeypatch.setenv("CCT_MCP_FORK", "0")
    assert not mcp._can_fork()
    monkeypatch.delenv("CCT_MCP_FORK")
    monkeypatch.setattr(threading, "active_count", lambda: 2)  # another thread is running
    assert not mcp._can_fork()
    monkeypatch.setattr(threading, "active_count", lambda: 1)
    monkeypatch.delattr(os, "fork")
    assert not mcp._can_fork()
    monkeypatch.setitem(mcp._FORK_STAMP, "start", None)
    assert not mcp._can_fork()


def test_fork_04_serve_records_the_start_stamp(iso, monkeypatch):
    monkeypatch.setitem(mcp._FORK_STAMP, "start", None)
    import io

    assert mcp.serve(iso.cfg, io.StringIO(""), io.StringIO()) == 0
    assert mcp._FORK_STAMP["start"] == daemon.source_stamp()


def test_fork_05_child_output_never_reaches_the_servers_stdout_and_env_is_the_callers(
    iso, warm, monkeypatch, capfd
):
    def fake_main(argv):  # pragma: no cover  # forked-child
        print("to stdout", argv)
        os.write(2, b"to stderr\n")
        print(os.environ.get("CCT_FORK_PROBE"), file=__import__("sys").stderr)
        return 3

    monkeypatch.setattr(cli, "main", fake_main)
    cfg = type(iso.cfg).from_env({**iso.cfg.process_env, "CCT_FORK_PROBE": "callers-env"})
    capfd.readouterr()
    rc, out, err = mcp._run_cct(cfg, ["x", "y"])
    assert (rc, out) == (3, "to stdout ['x', 'y']\n")
    assert err == "to stderr\ncallers-env\n"
    seen = capfd.readouterr()
    assert seen.out == "" and "to stdout" not in seen.err  # the JSON-RPC channel stays clean


def test_fork_06_exit_codes_crashes_and_signals_come_back_as_a_plain_rc(iso, warm, monkeypatch):
    def run(fn):
        monkeypatch.setattr(cli, "main", fn)
        return mcp._run_cct(iso.cfg, ["x"])

    def raise_exit(argv):  # pragma: no cover  # forked-child
        raise SystemExit(7)

    def bare_exit(argv):  # pragma: no cover  # forked-child
        raise SystemExit

    def text_exit(argv):  # pragma: no cover  # forked-child
        raise SystemExit("bye")

    def crash(argv):  # pragma: no cover  # forked-child
        raise RuntimeError("kaput")

    assert run(lambda argv: None)[0] == 0
    assert run(raise_exit)[0] == 7
    assert run(bare_exit)[0] == 0
    assert run(text_exit)[0] == 1
    rc, out, err = run(crash)
    assert rc == 1 and "RuntimeError: kaput" in err
    assert run(lambda argv: os.kill(os.getpid(), 9))[0] == -9


def test_fork_07_a_hung_verb_times_out_and_the_child_is_killed(iso, warm, monkeypatch):
    pids = []

    def hang(argv):  # pragma: no cover  # forked-child
        pids.append(os.getpid())
        os.write(1, b"")
        time.sleep(60)
        return 0

    monkeypatch.setattr(cli, "main", hang)
    monkeypatch.setattr(mcp, "_TIMEOUT_S", 0.5)
    t0 = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        mcp._run_cct(iso.cfg, ["x"])
    assert time.monotonic() - t0 < 30  # the kill is bounded; a loaded box is slow, not hung
    assert mcp._call(iso.cfg, "who", {}, mcp._run_cct)["isError"] is True


def test_fork_08_the_polled_verbs_ask_the_helper_first_like_bin_cct(iso, warm, monkeypatch):
    def helper(argv):  # pragma: no cover  # forked-child
        print(f"helper asked {argv}", file=sys.stderr)
        return 0

    monkeypatch.setattr(daemon, "try_client", helper)
    monkeypatch.setattr(cli, "main", lambda argv: 9)
    assert mcp._run_cct(iso.cfg, ["peek", "a"]) == (0, "", "helper asked ['peek', 'a']\n")
    monkeypatch.setattr(daemon, "try_client", lambda argv: None)
    assert mcp._run_cct(iso.cfg, ["peek", "a"])[0] == 9
    assert mcp._run_cct(iso.cfg, ["who"])[0] == 9


def test_fork_11_exec_verb_in_process_answers_like_bin_cct(iso, monkeypatch, capsys):
    """`_exec_verb` is what the child runs; run in THIS process so its branches are measured."""
    asked = []
    monkeypatch.setattr(daemon, "try_client", lambda argv: asked.append(argv) or None)

    def main(argv):
        if argv[0] == "d":
            return 5
        raise SystemExit({"a": 7, "b": None, "c": "bye"}[argv[0]])

    monkeypatch.setattr(cli, "main", main)
    assert [mcp._exec_verb([x]) for x in ("a", "b", "c", "d")] == [7, 0, 1, 5]
    assert asked == []  # not a polled verb: the helper is not asked
    monkeypatch.setattr(daemon, "try_client", lambda argv: 9)
    assert mcp._exec_verb(["peek", "x"]) == 9  # the helper answered first
    monkeypatch.setattr(daemon, "try_client", lambda argv: None)
    monkeypatch.setattr(cli, "main", lambda argv: None)
    assert mcp._exec_verb(["top"]) == 0  # the helper had nothing: cli.main runs
    monkeypatch.setattr(cli, "main", lambda argv: 1 / 0)
    assert mcp._exec_verb(["x"]) == 1
    assert "ZeroDivisionError" in capsys.readouterr().err


def test_fork_09_the_verb_reads_an_empty_stdin_on_both_paths(iso, warm, monkeypatch):
    # (a lambda: its body runs in the forked child, whose coverage is never written)
    reads = lambda argv: sys.stdout.write("stdin=" + repr(sys.stdin.read())) and 0  # noqa: E731

    monkeypatch.setattr(cli, "main", reads)
    rc, out, _err = mcp._run_cct(iso.cfg, ["x"])  # the fork path
    assert (rc, out) == (0, "stdin=''")
    seen = {}
    real = subprocess.run

    def spy(cmd, *a, **k):
        seen.update(k)
        return real(cmd, *a, **k)

    monkeypatch.setattr(subprocess, "run", spy)
    monkeypatch.setitem(mcp._FORK_STAMP, "start", None)  # the subprocess path
    mcp._run_cct(iso.cfg, ["--version"])
    assert seen["stdin"] == subprocess.DEVNULL


def test_fork_10_a_child_that_closes_its_pipes_and_keeps_running_is_killed_at_the_timeout(
    iso, warm, monkeypatch, tmp_path
):
    pidfile = tmp_path / "pid"

    # every fd closed (both pipe copies too): EOF at once, the process lives on
    linger = lambda argv: (  # noqa: E731
        pidfile.write_text(str(os.getpid())),
        os.closerange(1, 1024),
        time.sleep(60),
    )

    monkeypatch.setattr(cli, "main", linger)
    monkeypatch.setattr(mcp, "_TIMEOUT_S", 0.5)
    t0 = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        mcp._run_cct(iso.cfg, ["x"])
    assert time.monotonic() - t0 < 30  # the kill is bounded; a loaded box is slow, not hung
    with pytest.raises(ProcessLookupError):
        os.kill(int(pidfile.read_text()), 0)  # reaped: gone, not a zombie either
