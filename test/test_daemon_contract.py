"""cct-46 CONTRACT: a verb answered by the daemon is byte-identical to the same verb in-process.

The first daemon shipped answering 0 bytes / rc 0 to every request after its first (a stdout
default frozen at import), and every poller got empty answers for 90 minutes while the unit tests
were green -- they never asked twice and never compared against the real thing. This runs the REAL
entry point, a REAL daemon process and a real (dummy-engine) session, and compares stdout, stderr
and rc against `CCT_NO_DAEMON=1` for each polled verb, asking the daemon several times.
"""

import json
import os
import re
import subprocess
import sys
import time

import pytest

CCT_BIN = os.path.join(os.path.dirname(__file__), "..", "bin", "cct")


def _settle(iso, name):
    """Poll `peek` in-process until two consecutive reads agree (the pane stops repainting).

    peek prints "last output 55s ago": a clock, not paint, so it is blanked before comparing. On a
    loaded box one read takes seconds and the raw text never matched twice (the gate's setup
    ERROR, "the dummy pane never settled"). The wait is a deadline, not a try count, for the
    same reason.
    """

    def read():
        out = iso.run("peek", name, env={"CCT_NO_DAEMON": "1"}).stdout
        return re.sub(r"last output \d+\w* ago", "last output N ago", out)

    deadline = time.monotonic() + 90
    prev, cur = None, read()
    while cur != prev and time.monotonic() < deadline:
        time.sleep(0.4)
        prev, cur = cur, read()
    assert cur == prev, "the dummy pane never settled"


def test_dmc_00_settle_ignores_the_peek_clock():
    """A slow box: every read is a second later, so "last output Ns ago" differs each time."""
    from types import SimpleNamespace

    n = iter(range(40, 400))
    iso = SimpleNamespace(
        run=lambda *a, **k: SimpleNamespace(stdout=f"pane\nlast output {next(n)}s ago\n")
    )
    _settle(iso, "x")  # the paint is the same: settled on the second read


@pytest.fixture
def live(iso):
    """A dummy-engine session plus a running daemon on the sandbox CCT_DIR."""
    name = iso.name("dmc")
    iso.run(name, "--detach", check=0)
    iso.wait_ready(name)
    _settle(iso, name)
    proc = subprocess.Popen(
        [sys.executable, CCT_BIN, "_daemon", "--ttl", "0"],
        env=iso.env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    sock = os.path.join(iso.cct_dir, "cctd.sock")
    deadline = time.time() + 30
    while not os.path.exists(sock) and time.time() < deadline:
        time.sleep(0.1)
    assert os.path.exists(sock), "daemon never bound its socket"
    yield iso, name
    proc.terminate()
    proc.wait(10)
    iso.run("kill", name)
    # the client's empty-reply guard hides a broken daemon by running in-process: it must NEVER
    # have had to (a daemon answering empty is a bug even though the poller got a right answer)
    log = os.path.join(iso.cct_dir, "cctd-client.log")
    assert not os.path.exists(log), open(log).read()


def _norm_top(text):
    """`top --json` carries live cpu/rss/age numbers: compare its SHAPE (keys + value types)."""

    def shape(v):
        if isinstance(v, dict):
            return {k: shape(x) for k, x in v.items()}
        if isinstance(v, list):
            return [shape(x) for x in v]
        return type(v).__name__

    return json.dumps(shape(json.loads(text)), sort_keys=True)


def _via(iso, argv, daemon):
    env = {} if daemon else {"CCT_NO_DAEMON": "1"}
    r = iso.run(*argv, env=env)
    # the one wall-clock field in a polled text answer: peek's "last output 2s ago"
    out = re.sub(r"last output \d+\w* ago", "last output N ago", r.stdout)
    return r.returncode, out, r.stderr


VERBS = (
    ("ls",),
    ("ls", "--json"),
    ("ls", "--all", "--json"),
    ("peek", "@NAME@"),
    ("peek", "@NAME@", "--json"),
    ("peek", "no-such-session"),
    ("top", "--json"),
    ("_hb-status", "@NAME@"),
)


@pytest.mark.parametrize("argv", VERBS, ids=["_".join(a) for a in VERBS])
def test_dmc_01_daemon_answer_equals_in_process_answer_every_time(live, argv):
    iso, name = live
    argv = [name if a == "@NAME@" else a for a in argv]
    want = _via(iso, argv, daemon=False)
    for attempt in range(3):  # the original bug only showed from the SECOND request on
        got = _via(iso, argv, daemon=True)
        if argv[0] == "top":
            assert got[0] == want[0] and _norm_top(got[1]) == _norm_top(want[1]), attempt
        else:
            assert got == want, f"attempt {attempt}: daemon answer differs for {argv}"
    if argv[:2] == ["ls", "--json"]:
        assert want[1].strip() and name in want[1]  # the comparison is not between two empties


def test_dmc_02_the_daemon_really_answered(live):
    """Guard against the contract test passing because every call fell back in-process."""
    iso, name = live
    for _ in range(3):  # the original bug broke every request after the first
        iso.run("ls", "--json")
    r = subprocess.run(
        [sys.executable, "-X", "importtime", CCT_BIN, "ls", "--json"],
        env=iso.env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert r.returncode == 0 and name in r.stdout
    assert "cct.cli" not in r.stderr  # served by the daemon: this process never imported cct.cli


def test_dmc_03_a_tty_caller_gets_the_in_process_answer(live):
    iso, name = live
    for argv in (["ls"], ["peek", name]):
        tty = iso.run_as_human(*argv, env={"CCT_NO_DAEMON": "1"})
        via = iso.run_as_human(*argv)
        assert tty.returncode == via.returncode == 0
        assert via.stdout.strip()
        assert name in via.stdout and name in tty.stdout
