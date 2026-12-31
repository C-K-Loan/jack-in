"""HB branch-coverage closure (QA-03) + the pid-reuse product-safety FIX: the identity
guard in _kill_existing / _hb_kill_target. Deterministic and in-process — no real tmux.

M1 (procinfo-mac-environ-broken): identity moved off the Linux-only /proc/<pid>/environ
read onto a portable token FILE the beater self-registers + flock-holds for its life
({hb_dir}/<pid>.tok). The recycled-pid hazard (a former beater pid the OS reassigned to an
unrelated process) is modelled FAITHFULLY by two decoys I OWN:
  * a LIVE beater = a child that wrote its .tok + HOLDS the flock (identity_ok True),
  * a recycled/foreign pid = either NO .tok, or a STALE .tok (right token, but no live
    lock-holder — the writer died and the OS recycled the pid) (identity_ok False).

FIX-REVERT (TEST_SPEC §0):
  * drop the flock-liveness check (return True whenever the .tok content matches) and the
    stale-.tok / spare-the-recycled-pid asserts go RED — a recycled pid whose stale file
    still matches gets SIGTERMed dead.
  * drop the content check and a foreign pid with no/other .tok would be matched -> RED.
"""

import json
import os
import signal
import subprocess
import sys
import time

import pytest

from cct import heartbeat as H


class _Cfg:
    """Minimal cfg stand-in: _state()/_kill_existing/_tok_path only touch hb_dir."""

    def __init__(self, hb_dir):
        self.hb_dir = hb_dir


def _cfg(tmp_path):
    d = str(tmp_path / "heartbeats")
    os.makedirs(d, exist_ok=True)
    return _Cfg(d)


# A live child that self-registers {hb_dir}/<pid>.tok under a HELD flock, then blocks — a
# genuine live beater. `python -c` (not the real beater) with COVERAGE_*/PYTHONPATH stripped
# so it never starts a stray coverage writer / imports cct.
_DECOY_SRC = (
    "import os,sys,fcntl,time\n"
    "hb,tok=sys.argv[1],sys.argv[2]\n"
    "fh=open(os.path.join(hb,str(os.getpid())+'.tok'),'w')\n"
    "fcntl.flock(fh,fcntl.LOCK_EX)\n"
    "fh.write(tok);fh.flush()\n"
    "sys.stdout.write('ready\\n');sys.stdout.flush()\n"
    "time.sleep(300)\n"
)


def _clean_env():
    skip = ("COVERAGE_PROCESS_START", "COVERAGE_FILE", "PYTHONPATH")
    return {k: v for k, v in os.environ.items() if not k.startswith("COVERAGE") and k not in skip}


def _beater_decoy(cfg, tok):
    """Live child holding an flock on its own {hb_dir}/<pid>.tok = tok (a genuine beater)."""
    p = subprocess.Popen(
        [sys.executable, "-c", _DECOY_SRC, cfg.hb_dir, tok],
        env=_clean_env(),
        stdout=subprocess.PIPE,
        text=True,
    )
    assert p.stdout.readline().strip() == "ready"  # .tok written + locked before we probe
    return p


def _bare_decoy():
    """A live process I own with NO .tok — a pid the OS recycled onto a stranger."""
    return subprocess.Popen(["sleep", "300"], env=_clean_env())


def _write_stale_tok(cfg, pid, tok):
    """A .tok on disk with the right token but NO live lock-holder (the writer died)."""
    with open(H._tok_path(cfg, pid), "w") as fh:
        fh.write(tok)


def _reap(p):
    p.kill()
    p.wait()


# ── _hb_verdict == HB_OURS ─────────────────────────────────────────────────────────
def test_identity_ok_matches_live_beater(tmp_path):
    cfg = _cfg(tmp_path)
    tok = "sess:123:abcd"
    p = _beater_decoy(cfg, tok)
    try:
        assert H._hb_verdict(cfg, p.pid, tok) == H.HB_OURS  # file + held lock == ours, alive
    finally:
        _reap(p)


def test_identity_no_tok_is_false(tmp_path):
    cfg = _cfg(tmp_path)
    p = _bare_decoy()  # live, but never wrote our .tok = recycled onto a stranger
    try:
        assert H._hb_verdict(cfg, p.pid, "sess:123:abcd") != H.HB_OURS  # open OSError -> False
    finally:
        _reap(p)


def test_identity_content_mismatch_is_false(tmp_path):
    cfg = _cfg(tmp_path)
    p = _beater_decoy(cfg, "the-real-token")
    try:
        # .tok exists + is locked, but its content is a DIFFERENT token -> not our beater
        assert H._hb_verdict(cfg, p.pid, "some-other-token") != H.HB_OURS
    finally:
        _reap(p)


def test_identity_stale_tok_spares_recycled_pid(tmp_path):
    # THE pid-reuse case the file approach must still defeat: a .tok whose content MATCHES
    # but no live process holds its lock (writer died, pid recycled onto this live stranger).
    # flock is acquirable -> stale -> False -> spared. (Fix-revert: skip the flock probe.)
    cfg = _cfg(tmp_path)
    tok = "sess:9:beef"
    p = _bare_decoy()  # a LIVE foreign pid...
    try:
        _write_stale_tok(cfg, p.pid, tok)  # ...with a matching-but-unlocked stale .tok
        assert H._hb_verdict(cfg, p.pid, tok) != H.HB_OURS
    finally:
        _reap(p)


# ── _hb_kill_target (pure-dict branches need no decoy) ───────────────────────
def test_kill_target_non_dict_is_none(tmp_path):
    cfg = _cfg(tmp_path)
    assert H._hb_kill_target(cfg, None) is None
    assert H._hb_kill_target(cfg, "not-a-dict") is None


def test_kill_target_bad_pid_or_token_is_none(tmp_path):
    cfg = _cfg(tmp_path)
    # each returns None BEFORE any file probe (short-circuit) — never touches identity
    assert H._hb_kill_target(cfg, {"pid": 0, "hb_token": "t"}) is None  # pid <= 0
    assert H._hb_kill_target(cfg, {"pid": "x", "hb_token": "t"}) is None  # pid not int
    assert H._hb_kill_target(cfg, {"pid": 123, "message": "no token"}) is None  # token absent
    assert H._hb_kill_target(cfg, {"pid": 123, "hb_token": 9}) is None  # token not str


def test_kill_target_returns_pid_for_our_beater(tmp_path):
    cfg = _cfg(tmp_path)
    tok = "sess:9:beef"
    p = _beater_decoy(cfg, tok)
    try:
        assert H._hb_kill_target(cfg, {"pid": p.pid, "hb_token": tok}) == p.pid
    finally:
        _reap(p)


def test_kill_target_spares_recycled_pid(tmp_path):
    cfg = _cfg(tmp_path)
    tok = "sess:9:beef"
    p = _bare_decoy()  # our token's .tok present but stale (no live holder)
    try:
        _write_stale_tok(cfg, p.pid, tok)
        assert H._hb_kill_target(cfg, {"pid": p.pid, "hb_token": tok}) is None
    finally:
        _reap(p)


# ── _kill_existing end-to-end (the product-safety fix) ──────────────────────
def test_kill_existing_spares_foreign_pid_clears_state_and_gcs_tok(tmp_path):
    # THE fix: a state file naming a LIVE pid whose .tok is stale must NOT be SIGTERMed.
    # Fix-revert: remove the flock-liveness check -> this decoy dies -> TimeoutExpired reds.
    cfg = _cfg(tmp_path)
    tok = "sess:1:x"
    p = _bare_decoy()  # innocent live process
    try:
        _write_stale_tok(cfg, p.pid, tok)  # stale .tok binds it by content only
        H.write_json_atomic(H._state(cfg, "s"), {"pid": p.pid, "hb_token": tok})
        H._kill_existing(cfg, "s")
        # never signaled: 0.5s is ample for a SIGTERM to have landed if it were sent
        with pytest.raises(subprocess.TimeoutExpired):
            p.wait(timeout=0.5)  # still alive == spared
        assert not os.path.isfile(H._state(cfg, "s"))  # housekeeping still runs
        assert not os.path.exists(H._tok_path(cfg, p.pid))  # stale .tok GC'd
    finally:
        _reap(p)


def test_kill_existing_signals_our_beater(tmp_path):
    cfg = _cfg(tmp_path)
    tok = "sess:2:live"
    p = _beater_decoy(cfg, tok)
    try:
        H.write_json_atomic(H._state(cfg, "s"), {"pid": p.pid, "hb_token": tok})
        H._kill_existing(cfg, "s")
        assert p.wait(timeout=3) == -signal.SIGTERM  # our beater IS signaled
        assert not os.path.isfile(H._state(cfg, "s"))
    finally:
        _reap(p)


def test_kill_existing_processlookup_backstop(tmp_path, monkeypatch):
    # identity passes (target returns a pid), but the pid dies between the match and os.kill:
    # the ProcessLookupError backstop swallows it (covers the suppress arc, no crash). No real
    # process — stub the target so os.kill is the ONLY caller we patch.
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(H, "_hb_kill_target", lambda cfg, st: 424242)

    def boom(pid, sig):
        raise ProcessLookupError

    monkeypatch.setattr(H.os, "kill", boom)
    H.write_json_atomic(H._state(cfg, "s"), {"pid": 424242, "hb_token": "t"})
    H._kill_existing(cfg, "s")  # os.kill raises PLE -> suppressed -> must not raise
    assert not os.path.isfile(H._state(cfg, "s"))


def test_kill_existing_missing_state_is_noop(tmp_path):
    cfg = _cfg(tmp_path)
    H._kill_existing(cfg, "absent")  # no state file -> _hb_kill_target(None) -> no kill


# ── _register_hb_token / _unregister_hb_token (beater self-registration) ─────
def test_register_unregister_roundtrip(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    monkeypatch.setenv("CCT_HB_TOKEN", "tk-round")
    fh = H._register_hb_token(cfg)
    try:
        assert fh is not None
        p = H._tok_path(cfg, os.getpid())
        assert open(p).read() == "tk-round"  # our token landed in the file
    finally:
        H._unregister_hb_token(fh, H._tok_path(cfg, os.getpid()))
    assert not os.path.exists(H._tok_path(cfg, os.getpid()))  # removed on unregister


def test_register_no_token_env_is_none(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    monkeypatch.delenv("CCT_HB_TOKEN", raising=False)
    assert H._register_hb_token(cfg) is None  # nothing minted -> nothing to register


def test_register_oserror_is_none(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    monkeypatch.setenv("CCT_HB_TOKEN", "tk")

    def boom(*a, **k):
        raise OSError

    monkeypatch.setattr(H.os, "makedirs", boom)  # can't create hb_dir -> suppressed -> None
    assert H._register_hb_token(cfg) is None


def test_unregister_none_is_noop():
    H._unregister_hb_token(None, "/nonexistent/path.tok")  # fh None -> return, no raise


def test_sweep_stale_skips_tok_gc_when_no_pid(tmp_path):
    # a STALE row whose state has NO valid pid (pid 0 -> _classify 'stale', pid "dead"):
    # _sweep_stale takes the FALSE arm of the .tok-GC guard (nothing to unlink) and still
    # removes the state file. Covers the 371->374 skip branch deterministically.
    cfg = _cfg(tmp_path)
    H.write_json_atomic(H._state(cfg, "s0"), {"pid": 0, "message": "m"})
    assert H.stale_heartbeats(cfg) == ["s0"]  # pid 0 == dead -> classified stale
    assert H._sweep_stale(cfg) == ["s0"]
    assert not os.path.isfile(H._state(cfg, "s0"))  # state swept, no .tok touched / no crash


def test_hb_loop_registers_and_cleans_up(tmp_path, monkeypatch):
    # in-process beater body: end_ts already past -> the loop breaks before any beat, so no
    # real `cct send` fires; covers _register at entry + the finally-unregister + tombstone.
    cfg = _cfg(tmp_path)
    monkeypatch.setenv("CCT_HB_TOKEN", "sess:5:feed")
    # HBI: the loop tombstones ITS OWN row, so the row has to exist — which in production it
    # always does, because start() writes it before the child ever reaches its end_ts. This
    # case used to call hb_loop with NO row and assert a tombstone appeared; that MINTED a row
    # nobody owned, which is the clobber class the ownership check closes (TEST_SPEC 56).
    H.write_json_atomic(
        H._state(cfg, "s"),
        {"pid": os.getpid(), "hb_token": "sess:5:feed", "interval_s": 0, "duration_s": 0},
    )
    rc = H.hb_loop(cfg, None, "s", 0, int(time.time()) - 1, "m")
    assert rc == 0
    assert not os.path.exists(H._tok_path(cfg, os.getpid()))  # our .tok cleaned up
    # a tombstone REPLACED the loop's own row for the (immediately-)expired loop
    assert H._classify(cfg, "s")[0] == "expired"
    assert not json.load(open(H._state(cfg, "s"))).get("pid")  # pid/token dropped by the tomb
