"""COR — small correctness items (issue #23).

One-line failures that each turned a handled situation into a traceback, a wrong verdict, or a
wedge: a notify hook with an unbalanced quote, a lone surrogate in a parked row, a bare scalar
on the bus, a non-UTF-8 parent transcript, a terminal too small for curses, `int()` off argv,
a trailing `--cct-dir`/`--account`, `backup` swallowing unknown words, a vanished file or a
symlink loop mid-snapshot, a same-second edit hardlinked stale, a hung holder of the injection
lock, a process that merely CALLS itself sshd, and a payload typed while the agent was still
cooking on the backlog the send had just drained.
"""

from __future__ import annotations

import dataclasses
import fcntl
import io
import json
import os
import shutil
import threading
import time

import pytest
from conftest import wait_for
from test_fhf import CWD, B, P, _clone_rows, _rows, _seed, tcfg  # noqa: F401 — fixture re-export
from test_inb import SEND_ENV

from cct import backup, bus, inbox, peek, picker, provenance, throttle, top, transcripts
from cct.errors import EXIT_FAILED, EXIT_USAGE, CctError
from cct.resolve import World


# ── uncaught exceptions ────────────────────────────────────────────────────
def test_cor_02_a_lone_surrogate_in_a_parked_row_survives_the_round_trip(iso):
    name = iso.name("surrogate")
    text = "bad byte \udcff here"  # what surrogateescape makes of a non-UTF-8 argv byte
    inbox.park(iso.cfg, name, "tester", text)
    inbox.park(iso.cfg, name, "tester", "plain ünïcode")  # still written readably
    rows = inbox.rows(iso.cfg, name)
    assert [r["text"] for r in rows] == [text, "plain ünïcode"]
    raw = open(inbox.path(iso.cfg, name), "rb").read()
    assert b"\\udcff" in raw and "ünïcode".encode() in raw


def test_cor_03_a_bare_scalar_on_the_bus_is_not_a_record(iso):
    os.makedirs(os.path.dirname(iso.cfg.bus), exist_ok=True)
    good = {"ts": "2026-01-01T00:00:00Z", "from": "a", "to": "b", "kind": "send"}
    with open(iso.cfg.bus, "w") as fh:
        fh.write(json.dumps(good) + "\n")
        fh.write("12345\n")  # json.loads succeeds; .get raised AttributeError
        fh.write("[1, 2]\n")
        fh.write("null\n")
    assert list(peek._iter_bus(iso.cfg)) == [good]
    assert peek._recent_for(iso.cfg, "a", 5) == [good]
    assert bus.quiet_seconds(iso.cfg, now=1_767_225_600.0 + 30) == 30.0  # the scalars were skipped


def test_cor_04_a_non_utf8_parent_transcript_still_forks_and_leaves_no_tmp(tcfg):  # noqa: F811
    src = _seed(tcfg, _rows())
    with open(src, "ab") as fh:
        fh.write(b'{"type": "user", "sessionId": "' + P.encode() + b'", "x": "\xff\xfe"}\n')
    path, n = transcripts.clone_for_fork(tcfg, P, B, CWD)
    assert path and n == 8  # the bad bytes are dropped from the row, the row itself is kept
    assert not os.path.exists(path + ".tmp")
    assert _clone_rows(tcfg)[-2]["sessionId"] == B


def test_cor_05_a_terminal_too_small_for_curses_is_a_clean_refusal(iso, monkeypatch):
    import curses

    def boom(*_a, **_k):
        raise curses.error("addnwstr() returned ERR")

    monkeypatch.setattr(curses, "wrapper", boom)
    monkeypatch.setattr(picker, "build_rows", lambda cfg, world: [])
    with pytest.raises(CctError) as ei:
        picker.run(iso.cfg, World(iso.cfg))
    assert ei.value.exit_code == EXIT_FAILED and "too small" in str(ei.value)
    assert "cct ls" in str(ei.value)
    monkeypatch.setattr(picker, "interactive", lambda *_a: True)
    with pytest.raises(CctError) as ei2:
        top.top(iso.cfg, World(iso.cfg), [])
    assert "cct top --json" in str(ei2.value)


# ── CLI parse ──────────────────────────────────────────────────────────────
def test_cor_06_every_int_off_argv_is_a_usage_refusal_never_a_traceback(iso):
    cases = [
        (["peek", iso.name("nosuch"), "²"], "peek"),  # '²'.isdigit() is True; int() raised
        (["log", "²"], "log"),
        (["monitor", "--once", "--interval", "abc"], "monitor"),
        (["_hb-loop", "--cct-dir", iso.cct_dir, "n", "x", "1", "m"], "_hb-loop"),
        (["_hb-loop", "--cct-dir", iso.cct_dir, "n", "1", "²", "m"], "_hb-loop"),
        (["_relaunch", "--cct-dir", iso.cct_dir, "n", "--account"], "--account"),
        (["backup", "--dest"], "--dest"),
        (["backup", "--bogus"], "unknown arg"),
        (["backup", "extra", "--dest", os.path.join(iso.cct_dir, "b")], "unknown arg"),
    ]
    for args, needle in cases:
        r = iso.run(*args, check=None)
        assert r.returncode == EXIT_USAGE, (args, r.returncode, r.stderr)
        assert needle in r.stderr and "Traceback" not in r.stderr, (args, r.stderr)
    assert not os.path.exists(os.path.join(iso.cct_dir, "b"))  # no snapshot taken on a refusal
    # a trailing --cct-dir on a pinned verb: before, IndexError OUTSIDE main's try
    r = iso.run("_relaunch", "--cct-dir", check=None)
    assert (
        r.returncode == EXIT_FAILED and "needs a path" in r.stderr and "Traceback" not in r.stderr
    )
    # --dest NOT first is still --dest (it was silently ignored and the default dir used)
    dest = os.path.join(iso.cct_dir, "elsewhere")
    os.makedirs(iso.cct_dir, exist_ok=True)  # the destination's PARENT must exist (BKP)
    assert iso.run("backup", "--dest", dest, check=None).returncode == 0
    assert any(d.startswith("snap-") for d in os.listdir(dest))


# ── backup ─────────────────────────────────────────────────────────────────
def _snap(iso, stamp, dest):
    out = io.StringIO()
    path = backup.backup(iso.cfg, None, stamp=stamp, dest=dest, out=out)
    return path, out.getvalue()


def test_cor_07_a_file_that_vanishes_mid_snapshot_is_skipped_not_an_abort(iso, monkeypatch):
    d = iso.cfg.map_dir
    os.makedirs(d, exist_ok=True)
    for n in ("keep.json", "gone.json"):
        with open(os.path.join(d, n), "w") as fh:
            fh.write("{}")
    real = shutil.copy2

    def vanishing(src, dst, **kw):
        if src.endswith("gone.json"):
            os.unlink(src)  # a heartbeat token / status record removed between listdir and copy
        return real(src, dst, **kw)

    monkeypatch.setattr(backup.shutil, "copy2", vanishing)
    dest = os.path.join(iso.cct_dir, "backups")
    snap, out = _snap(iso, "20260101-000000", dest)
    assert os.path.isdir(snap) and not os.path.exists(snap + ".partial")
    assert os.path.isfile(os.path.join(snap, "sessions", "keep.json"))
    assert not os.path.exists(os.path.join(snap, "sessions", "gone.json"))
    assert "skipped" in out and "gone.json" in out


def test_cor_07b_a_symlinked_directory_is_skipped_not_recursed_forever(iso):
    d = iso.cfg.map_dir
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "a.json"), "w") as fh:
        fh.write("{}")
    os.symlink(iso.cfg.cct_dir, os.path.join(d, "loop"))  # a link back up the tree
    dest = os.path.join(iso.cct_dir, "backups")
    snap, out = _snap(iso, "20260101-000000", dest)
    assert os.path.isfile(os.path.join(snap, "sessions", "a.json"))
    assert not os.path.lexists(os.path.join(snap, "sessions", "loop"))
    assert "loop" in out and "symlinked" in out


def test_cor_07c_a_same_size_edit_within_one_second_is_a_change(iso):
    d = iso.cfg.map_dir
    os.makedirs(d, exist_ok=True)
    f = os.path.join(d, "rec.json")
    n = 1_700_000_000
    with open(f, "w") as fh:
        fh.write("aa")
    os.utime(f, ns=(n * 10**9 + 100, n * 10**9 + 100))
    dest = os.path.join(iso.cct_dir, "backups")
    s1, _ = _snap(iso, "20260101-000000", dest)
    with open(f, "w") as fh:
        fh.write("bb")  # same size, same whole second: the old _same hardlinked the stale "aa"
    os.utime(f, ns=(n * 10**9 + 900, n * 10**9 + 900))
    s2, _ = _snap(iso, "20260102-000000", dest)
    assert open(os.path.join(s2, "sessions", "rec.json")).read() == "bb"
    assert open(os.path.join(s1, "sessions", "rec.json")).read() == "aa"  # add-only: s1 intact


# ── throttle ───────────────────────────────────────────────────────────────
def test_cor_08_a_hung_holder_of_the_injection_lock_is_reported_not_waited_on_forever(iso):
    cfg = dataclasses.replace(iso.cfg, send_lock_timeout=0.4, send_throttle=0.0)
    os.makedirs(os.path.dirname(cfg.send_lock), exist_ok=True)
    holder = open(cfg.send_lock, "a")
    fcntl.flock(holder, fcntl.LOCK_EX)
    try:
        t0 = time.monotonic()
        with pytest.raises(CctError) as ei:
            throttle.throttle(cfg).__enter__()  # never yields: the deadline refuses first
        assert ei.value.exit_code == EXIT_FAILED
        assert cfg.send_lock in str(ei.value) and "CCT_SEND_LOCK_TIMEOUT" in str(ei.value)
        assert 0.4 <= time.monotonic() - t0 < 5
        # a holder that lets go inside the window is simply waited for
        threading.Timer(0.15, lambda: fcntl.flock(holder, fcntl.LOCK_UN)).start()
        with throttle.throttle(cfg):
            pass
    finally:
        holder.close()
    # the knob reads from the environment, and 0 keeps the old wait-forever
    assert dataclasses.replace(iso.cfg).send_lock_timeout == 300.0
    from cct.config import Config

    assert Config.from_env(dict(iso.env, CCT_SEND_LOCK_TIMEOUT="0")).send_lock_timeout == 0.0
    holder2 = open(cfg.send_lock, "a")
    fcntl.flock(holder2, fcntl.LOCK_EX)
    threading.Timer(0.6, lambda: fcntl.flock(holder2, fcntl.LOCK_UN)).start()
    with throttle.throttle(dataclasses.replace(cfg, send_lock_timeout=0.0)):
        pass  # blocked ~0.6 s and then went through, no deadline
    holder2.close()


# ── provenance ─────────────────────────────────────────────────────────────
def test_cor_09_a_process_that_merely_calls_itself_sshd_is_no_sshd_ancestor():
    parents = {10: 20, 20: 30, 30: 0}
    comm = lambda p: "sshd" if "/20/" in p else "bash"  # noqa: E731
    assert provenance._ancestor_sshd(parents, 10, read=comm, exe=lambda pid: True) == 20
    # prctl(PR_SET_NAME, "sshd") from a same-uid python: comm says sshd, exe says python
    assert provenance._ancestor_sshd(parents, 10, read=comm, exe=lambda pid: False) == 0
    # the exe check itself: our own pid is python, a dead pid is unreadable (not evidence)
    assert provenance._exe_is_sshd(os.getpid()) is False
    assert provenance._exe_is_sshd(2**22 + 7) is True


# ── send after a drained backlog ───────────────────────────────────────────
@pytest.mark.integration
def test_cor_10_the_send_re_settles_after_typing_the_backlog(iso):
    """The send path drains mail it finds on a LIVE target (parked while it was dormant, woken
    by something other than a send) and then typed its own payload straight away, while the
    agent was cooking on the backlog. The verifier then saw no user row inside its window and
    reported rc 5 for a message that had in fact been queued and delivered. With the re-settle
    the payload is typed into an idle pane: rc 0, and the stderr says the backlog went first."""
    name = iso.name("resettle")
    # the backlog's turn (8 s) outlasts the verify budget (2 attempts x 2 s + the sleeps), so
    # a payload typed into the cooking pane is unconfirmed when the budget runs out: rc 5
    iso.run(name, "--detach", "--new", env={"DUMMY_RESPONSE_DELAY": "8"}, check=0)
    iso.wait_ready(name)
    wait_for(lambda: "Renamed to:" in iso.pane_text(name), desc="titler")
    inbox.park(iso.cfg, name, "peer-a", "parked first")  # mail for a live target
    env = dict(
        SEND_ENV,
        CCT_SEND_SETTLE_TIMEOUT="30",
        CCT_SEND_TOTAL_TIMEOUT="60",
        CCT_SEND_VERIFY_TIMEOUT="2",
        CCT_SEND_MAX_ATTEMPTS="2",
    )
    t0 = time.monotonic()
    r = iso.run("send", name, "the trigger", env=env, check=None, timeout=90)
    took = round(time.monotonic() - t0, 1)
    pane = iso.pane_text(name)
    ev = f"\nsend took {took}s rc={r.returncode}\nstderr:\n{r.stderr}\npane:\n{pane[-1500:]}"
    assert "delivered 1 parked on-wake message(s)" in r.stderr, ev
    assert r.returncode == 0, ev
    assert "parked first" in pane and "the trigger" in pane, ev
    assert pane.index("parked first") < pane.index("the trigger"), ev
    assert inbox.rows(iso.cfg, name) == []
