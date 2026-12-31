"""Unit coverage for the test HARNESS itself (conftest helpers + fakes).

QA-03/USER amendment: the harness is under the SAME 100% gate as cct/ — a harness
bug is how hollow tests happen, so its liveness/plant-heal/sandbox helpers and the
unit-tier fakes are exercised directly here. X-07: no session/name creation, no real
dir writes — pure in-process logic over tmp_path.
"""

import hashlib
import json
import os
import re
import time

import conftest as C
import pytest


# ── _pid_alive: alive / dead / not-owned / generic-oserror ──────────────────
def test_pid_alive_alive_and_dead():
    assert C._pid_alive(os.getpid()) is True
    assert C._pid_alive(2**31 - 1) is False  # no such pid -> ProcessLookupError -> dead


def test_pid_alive_permission_and_oserror(monkeypatch):
    def raise_it(exc):
        def _k(*_a):
            raise exc

        return _k

    monkeypatch.setattr(C.os, "kill", raise_it(PermissionError()))
    assert C._pid_alive(123) is True  # exists but not ours -> alive
    monkeypatch.setattr(C.os, "kill", raise_it(OSError()))
    assert C._pid_alive(123) is True  # generic oserror -> treat as alive (defensive)


# ── _foreign_runid_dead: the concurrency-safe heal decision (every branch) ──
def test_foreign_runid_dead_all_branches(tmp_path, monkeypatch):
    monkeypatch.setattr(C, "LOCK_DIR", str(tmp_path))
    fp = tmp_path / "plant"
    fp.write_text("x")
    assert C._foreign_runid_dead("r1", str(fp)) is False  # no lock, young -> leave alone
    old = time.time() - C.PLANT_STALE_AGE - 10
    os.utime(fp, (old, old))
    assert C._foreign_runid_dead("r2", str(fp)) is True  # no lock, ancient -> healable
    (tmp_path / "r3.pid").write_text(str(2**31 - 1))
    assert C._foreign_runid_dead("r3", str(fp)) is True  # lock + dead pid -> healable
    (tmp_path / "r4.pid").write_text(str(os.getpid()))
    assert C._foreign_runid_dead("r4", str(fp)) is False  # lock + live pid -> leave alone
    (tmp_path / "r5.pid").write_text("not-an-int")
    assert C._foreign_runid_dead("r5", str(fp)) is False  # unreadable lock -> cannot prove dead
    assert C._foreign_runid_dead("r6", str(tmp_path / "gone")) is False  # getmtime OSError -> False
    assert C._foreign_runid_dead(None, str(fp)) in (True, False)  # no runid -> mtime path


def test_runid_of_plant():
    assert C._runid_of_plant(C._PLANT_PREFIX + "abc123") == "abc123"
    assert C._runid_of_plant("unrelated") is None


# ── wait_for timeout + path helpers ─────────────────────────────────────────
def test_launch_or_none_guards(iso):
    # the two `return None` arms only run in a real test when a poll races the dummy's launch
    # file (a 1-in-N coverage flake, #47): pinned here once for every test that polls with it.
    assert iso.launch_or_none(iso.name("never-launched")) is None
    sid = iso.name("co")
    os.makedirs(iso.dummy_state, exist_ok=True)
    with open(os.path.join(iso.dummy_state, f"launch-{sid}.json"), "w") as fh:
        json.dump({"resumed": False}, fh)
    assert iso.launch_or_none(sid, resumed=True) is None
    assert iso.launch_or_none(sid, resumed=False) == {"resumed": False}
    assert iso.launch_or_none(sid) == {"resumed": False}


def test_wait_for_times_out():
    with pytest.raises(AssertionError, match="never-true"):
        C.wait_for(lambda: False, timeout=0.02, desc="never-true")


def test_within_overlaps_sha(tmp_path):
    a = tmp_path / "a"
    a.mkdir()
    (a / "f").write_text("hello")
    assert C._within(str(a / "f"), str(a)) is True
    assert C._within(str(tmp_path), str(a)) is False  # parent is not within child
    assert C._overlaps(str(a), str(a / "f")) is True
    assert C._sha(str(a / "f")) == hashlib.sha256(b"hello").hexdigest()
    assert C._sha(str(a / "f"), limit=2) == hashlib.sha256(b"he").hexdigest()


# ── the unit-tier fakes (FakeWorld + _FakeTmux) ─────────────────────────────
def test_fake_tmux_stub():
    ft = C._FakeTmux()
    assert ft.is_attached("x") is False
    assert ft.has_session("x") is False
    assert ft.list_session_names() == []


def test_fakeworld_surface(iso):
    w = C.FakeWorld(iso.cfg, cwd="/somewhere", live=["a-dev"], titles={"T": ["n1"]})
    assert w.cwd() == "/somewhere"
    assert w.has_live("a-dev") is True and w.has_live("b-dev") is False
    assert w.live_names() == ["a-dev"]
    assert w.mapping("no-such") is None  # reads the real sandbox mapping dir (absent)
    assert w.scan_title("T") == ["n1"]
    assert w.scan_title("missing") == []
    assert w.is_repo("no-such-repo") is False
    assert "a-dev" in w.known_names()


def test_fakeworld_default_cwd_is_agent_root(iso):
    assert C.FakeWorld(iso.cfg).cwd() == iso.cfg.agent_root  # cwd=None -> agent_root


# ── the X-07 DETECTION sweep meta-tested against synthetic planted leaks ──────
# _sweep is the safety net; it only fires on a leak, so clean runs never exercise
# its detection branches. We plant one leak of EACH class in a throwaway "home"
# and a synthetic state, then assert the tripwire catches every one. (This is
# meta-testing the safety net, NOT pragma-ing it — an untested tripwire is worse
# than none.) X-07-safe: everything is under tmp_path, no real dir is touched.
def _synthetic_state(tmp_path):
    import types

    return types.SimpleNamespace(
        protected={
            "P1:~/.claude": str(tmp_path / ".claude"),
            "P2:~/.cct": str(tmp_path / ".cct"),
            "P4:~/.config/tracker": str(tmp_path / ".config" / "tracker"),
        },
        roots=[str(tmp_path / "sandbox"), str(tmp_path / "e2e")],
        plants=[{"path": str(tmp_path / "gone-plant"), "sha": "x", "inode": 1}],  # missing -> F
        snapshot={},
        real_cct=str(tmp_path / ".cct"),
        real_cct_before={"existed": False},  # absent-before + present-now -> SENTINEL
        hard=[],
        soft=[],
    )


def test_sweep_detects_every_leak_class(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".claude" / "tmux-sessions").mkdir(parents=True)
    (home / ".cct" / "sessions").mkdir(parents=True)
    (home / ".config" / "tracker").mkdir(parents=True)
    (home / ".claude" / "projects").mkdir(parents=True)
    (home / "Agent" / "repo").mkdir(parents=True)
    st = _synthetic_state(home)
    st.protected = {
        "P1:~/.claude": str(home / ".claude"),
        "P2:~/.cct": str(home / ".cct"),
        "P4:~/.config/tracker": str(home / ".config" / "tracker"),
    }
    st.real_cct = str(home / ".cct")  # exists now, absent-before -> SENTINEL hard

    # A:file-namespace — a cctt-named file under a protected dir. A 2ND .json in the SAME
    # dir drives the *.json glob-loop's loop-BACK arc (arity>=2) — kills the same
    # env-arity-conditional coverage class as the creds/keys loops (all glob loops >=2).
    (home / ".claude" / (C.PREFIX + "leak.json")).write_text("{}")
    (home / ".claude" / "innocent.json").write_text("{}")  # 2nd json -> loop-back
    # #24 foreign debris: a DEAD-runid file -> best-effort SWEPT (soft), a
    # LIVE/unproven-runid file -> left (soft). Neither is THIS run's breach.
    import subprocess as _sp

    _d = _sp.Popen(["true"])
    _d.wait()
    (tmp_path / "locks").mkdir(exist_ok=True)
    (tmp_path / "locks" / "aa11bb.pid").write_text(str(_d.pid))  # dead pid
    (home / ".claude" / "ccttaa11bb-foreign.json").write_text("{}")  # dead-runid -> swept
    (home / ".claude" / "ccttcc22dd-foreign.json").write_text("{}")  # no lock, recent -> unresolved
    # A:registry-namespace — a real registry containing cctt (+ a 2nd registry for loop-back)
    (home / "Agent" / "repo" / "agents.json").write_text('{"a": "cctt-x"}')
    (home / "Agent" / "repo2" / "agents.json").parent.mkdir(parents=True)
    (home / "Agent" / "repo2" / "agents.json").write_text('{"b": "clean"}')
    # A:map-dir-tmp-cwd-residue (soft) — a real-map-dir mapping with a /tmp cwd
    (home / ".claude" / "tmux-sessions" / "resid.json").write_text('{"cwd": "/tmp/x/agent"}')
    # C:encoded-cwd-leak — a cctt project dir + a NON-cctt dir whose name starts with
    # an encoded sandbox root and has a recent mtime (the getmtime "newer" arm).
    from cct.transcripts import encode

    (home / ".claude" / "projects" / "cctt-proj").mkdir()
    (home / ".claude" / "projects" / (encode(str(home / "sandbox")) + "-recent")).mkdir()
    # B:bus-append-only (head mismatch) + A:bus-namespace (own-runid record); the
    # leading non-JSON line exercises the ValueError-skip in the bus scan.
    bus = home / ".claude" / "bus-messages.jsonl"
    # a leading non-JSON line (ValueError-skip) + a clean non-cctt record (the
    # startswith-PREFIX False arm) + an OWN-runid PREFIX record (#34: the True arm,
    # scoped to this run) -> both bus-scan arcs covered deterministically.
    bus.write_text(
        "not-json-line\n"
        '{"from": "human", "to": "tracker"}\n'
        '{"from": "%sagent", "to": "human"}\n' % C.PREFIX
    )
    st.snapshot = {
        "t0_wall": time.time(),
        "bus": {"path": str(bus), "size": 0, "head_sha": "WRONG", "head_n": 0},
        "shape": {},  # filled below
        "s0": ["tracker", "gone-session"],  # both vanish -> D (tracker is protected -> hard)
    }
    # E:secret-shape — a fleet-accounts file that is not valid JSON (garbage/clobber)
    creds = home / ".config" / "tracker" / "fleet-accounts.json"
    creds.write_text("secret")  # not parseable JSON -> shape fails
    st.snapshot["shape"][str(creds)] = "json"

    monkeypatch.setattr(C, "_real_socket_sessions", lambda: ["cctt-live-leak"])  # A:tmux-namespace
    monkeypatch.setattr(C, "LOCK_DIR", str(tmp_path / "locks"))  # keep lock-cleanup off real dirs

    C._sweep(home_dir=str(home), x07=st)

    checks = {h["check"] for h in st.hard}
    assert "SENTINEL:default-CCT_DIR-created" in checks
    assert "A:tmux-namespace" in checks
    assert "A:file-namespace" in checks
    assert "A:registry-namespace" in checks
    assert "A:bus-namespace" in checks
    assert "B:bus-append-only" in checks
    assert "C:encoded-cwd-leak" in checks
    assert "D:real-sessions-vanished" in checks  # tracker protected -> hard
    assert "E:secret-shape" in checks  # X-07d: fleet-accounts not valid JSON
    assert "F:plant" in checks
    soft = {s["check"] for s in st.soft}
    assert "A:map-dir-tmp-cwd-residue" in soft
    # #24: foreign debris is WARN-class, never a hard-fail. DEAD-runid swept, the
    # LIVE/unproven-runid left in place.
    assert "A:file-namespace-foreign-swept" in soft
    assert "A:file-namespace-foreign-unresolved" in soft
    assert not (home / ".claude" / "ccttaa11bb-foreign.json").exists()  # dead -> swept
    assert (home / ".claude" / "ccttcc22dd-foreign.json").exists()  # unproven -> left


def test_sweep_clean_home_and_preexisting_cct(tmp_path, monkeypatch):
    # the else/false edges: a CLEAN home yields no hard findings, and a
    # pre-existing real ~/.cct is a SOFT note (not owned), not a hard SENTINEL.
    import types

    home = tmp_path / "clean"
    (home / ".claude").mkdir(parents=True)
    (home / ".cct").mkdir(parents=True)
    st = types.SimpleNamespace(
        protected={
            "P1:~/.claude": str(home / ".claude"),
            "P2:~/.cct": str(home / ".cct"),
            "P4:~/.config/tracker": str(home / "nope"),
        },
        roots=[str(home / "sandbox")],
        plants=[],
        snapshot={"t0_wall": time.time(), "bus": None, "stats": {}, "s0": []},
        real_cct=str(home / ".cct"),
        real_cct_before={"existed": True},  # pre-existing -> SOFT, not hard
        hard=[],
        soft=[],
    )
    monkeypatch.setattr(C, "_real_socket_sessions", list)
    monkeypatch.setattr(C, "LOCK_DIR", str(tmp_path / "locks"))
    C._sweep(home_dir=str(home), x07=st)
    assert st.hard == []
    assert any(s["check"] == "SENTINEL:real-cct-preexists" for s in st.soft)


def test_sweep_creds_weak_sentinel_positive_control(tmp_path, monkeypatch):
    # X-07b POSITIVE CONTROL: a ROTATED real-creds file (present + nonempty, even after an
    # atomic replace mid-check) must NOT trip; truncation and deletion MUST.
    import types

    home = tmp_path / "h"
    (home / ".claude").mkdir(parents=True)
    cred = home / ".claude" / ".credentials.json"

    def _state(creds):
        return types.SimpleNamespace(
            protected={
                "P1:~/.claude": str(home / ".claude"),
                "P2:~/.cct": str(home / ".cct"),
                "P4:~/.config/tracker": str(home / "nolab"),
            },
            roots=[str(home / "sandbox")],
            plants=[],
            snapshot={"t0_wall": time.time(), "bus": None, "stats": {}, "creds": creds, "s0": []},
            real_cct=str(home / ".cct"),
            real_cct_before={"existed": False},  # absent-before + absent-now -> no sentinel
            hard=[],
            soft=[],
        )

    monkeypatch.setattr(C, "_real_socket_sessions", list)
    monkeypatch.setattr(C, "LOCK_DIR", str(tmp_path / "locks"))

    def tripped(st):
        return any(h["check"] == "E:creds-gone" for h in st.hard)

    # rotation: recorded present at t0; atomically replaced mid-check -> still nonempty -> NO trip
    cred.write_text("token-v1")
    ok = _state({str(cred): True})
    cred.write_text("token-v2-rotated")
    C._sweep(home_dir=str(home), x07=ok)
    assert not tripped(ok)

    # truncation: empty now (getsize>0 is False) -> TRIP
    cred.write_text("")
    trunc = _state({str(cred): True})
    C._sweep(home_dir=str(home), x07=trunc)
    assert tripped(trunc)

    # deletion: getsize raises (except-OSError arm) -> TRIP
    cred.unlink()
    gone = _state({str(cred): True})
    C._sweep(home_dir=str(home), x07=gone)
    assert tripped(gone)


def test_assert_sandboxed_flags_violations(tmp_path):
    # assert_sandboxed returns a problem per derived path outside the roots / over a
    # protected dir, and per forbidden var set. A clean base_env yields none (covered
    # by the pre-flight); here we drive the VIOLATION branches with a bad env.
    bad = {
        "HOME": str(tmp_path),
        "CCT_DIR": "/etc/cct",  # outside every sandbox root
        "CCT_ROOT": "/etc/agent",
        "CCT_CLAUDE_DIR": str(tmp_path / "prot" / "claude"),  # overlaps a protected dir
        "CCT_DASH_FAVS": str(tmp_path / "prot" / "pins.json"),
        "CCT_SETTINGS_FILE": str(tmp_path / "outside" / "settings.json"),
        "CCT_PROFILE": str(tmp_path / "none"),
        "TMUX_TMPDIR": "/etc/tmux",
        "TMUX": "leaked",  # forbidden var set
    }
    roots = [str(tmp_path / "sandbox")]
    protected = {"P:prot": str(tmp_path / "prot")}
    problems = C.assert_sandboxed(bad, roots, protected)
    assert any("outside every sandbox root" in p for p in problems)
    assert any("overlaps protected" in p for p in problems)
    assert any("TMUX must be unset" in p for p in problems)
    assert any(p.startswith("CCT_DASH_FAVS=") and "overlaps protected" in p for p in problems)
    assert any(
        p.startswith("CCT_SETTINGS_FILE=") and "outside every sandbox root" in p for p in problems
    )


def test_sweep_extra_edges(tmp_path, monkeypatch):
    # the _sweep sub-branches the all-classes test doesn't hit: an UNREADABLE real
    # registry (open OSError -> skipped), a MISSING creds file in the snapshot stat
    # set (stat OSError -> after=None -> mismatch), and a NON-protected vanished
    # session (the D soft edge, not hard).
    import types

    home = tmp_path / "home"
    (home / "Agent" / "repo").mkdir(parents=True)
    (home / ".claude").mkdir(parents=True)
    # a registry path that is a DIRECTORY -> open() raises OSError -> except: pass
    (home / "Agent" / "repo" / "agents.json").mkdir()
    st = types.SimpleNamespace(
        protected={
            "P1:~/.claude": str(home / ".claude"),
            "P2:~/.cct": str(home / "nc"),
            "P4:~/.config/tracker": str(home / "ng"),
        },
        roots=[str(home / "s")],
        plants=[],
        snapshot={
            "t0_wall": time.time(),
            "bus": None,
            "shape": {str(home / "gone-creds.json"): "json"},  # missing -> shape fails
            "s0": ["ordinary-session"],  # not in PROTECT_LIST -> D soft
        },
        real_cct=str(home / ".cct"),
        real_cct_before={"existed": True},
        hard=[],
        soft=[],
    )
    monkeypatch.setattr(C, "_real_socket_sessions", list)  # ordinary-session vanished
    monkeypatch.setattr(C, "LOCK_DIR", str(tmp_path / "locks"))
    C._sweep(home_dir=str(home), x07=st)
    checks = {h["check"] for h in st.hard}
    assert "E:secret-shape" in checks  # missing secret -> exists+shape fails (X-07d)
    assert "D:real-sessions-vanished" in {s["check"] for s in st.soft}  # non-protected -> soft


def test_sweep_a_vanished_session_that_slept_on_the_reaper_ask_is_info_not_a_finding(
    tmp_path, monkeypatch
):
    # the _sweep arm where the reaper's ask explains the vanished session: it goes to X07.info
    # (D:slept-on-reaper-ask) and NOT to soft/hard (#945; the whole-sweep path of the helper)
    import json
    import types

    home = tmp_path / "home"
    (home / ".cct").mkdir(parents=True)
    (home / ".claude").mkdir(parents=True)
    ask = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "from": "cct-reaper",
        "to": "ordinary-session",
        "kind": "send",
        "text": "idle",
    }
    (home / ".cct" / "messages.jsonl").write_text(json.dumps(ask) + "\n")
    monkeypatch.setenv("HOME", str(home))
    st = types.SimpleNamespace(
        protected={
            "P1:~/.claude": str(home / ".claude"),
            "P2:~/.cct": str(home / "nc"),
            "P4:~/.config/tracker": str(home / "ng"),
        },
        roots=[str(home / "s")],
        plants=[],
        snapshot={
            "t0_wall": time.time(),
            "bus": None,
            "shape": {},
            "s0": ["ordinary-session"],
        },
        real_cct=str(home / ".cct"),
        real_cct_before={"existed": True},
        hard=[],
        soft=[],
        info=[],
    )
    monkeypatch.setattr(C, "_real_socket_sessions", list)  # ordinary-session is gone
    monkeypatch.setattr(C, "LOCK_DIR", str(tmp_path / "locks"))
    C._sweep(home_dir=str(home), x07=st)
    assert st.info == [{"check": "D:slept-on-reaper-ask", "observed": ["ordinary-session"]}]
    assert "D:real-sessions-vanished" not in {f["check"] for f in st.soft + st.hard}


def test_heal_foreign_plants(tmp_path, monkeypatch):
    # the pytest_configure plant-heal decision, extracted + synthetic-tested: a
    # provably-dead foreign plant of the exact 64-byte shape is HEALED; a live one,
    # a wrong-shape one, and an unreadable one are all LEFT (stale); our own runid
    # and non-plant files are skipped.
    locks = tmp_path / "locks"
    locks.mkdir()
    monkeypatch.setattr(C, "LOCK_DIR", str(locks))
    d = tmp_path / "plants"
    d.mkdir()
    dead = d / (C._PLANT_PREFIX + "deadrun")
    dead.write_bytes(b"x" * 64)
    (locks / "deadrun.pid").write_text(str(2**31 - 1))  # dead pid
    live = d / (C._PLANT_PREFIX + "liverun")
    live.write_bytes(b"y" * 64)
    (locks / "liverun.pid").write_text(str(os.getpid()))  # live pid
    malformed = d / (C._PLANT_PREFIX + "malfrun")
    malformed.write_bytes(b"short")  # dead but wrong shape
    (locks / "malfrun.pid").write_text(str(2**31 - 1))
    asdir = d / (C._PLANT_PREFIX + "dirrun")  # dead but a DIRECTORY -> read OSError
    asdir.mkdir()
    (locks / "dirrun.pid").write_text(str(2**31 - 1))
    (d / (C._PLANT_PREFIX + C.RUNID)).write_bytes(b"z" * 64)  # our own -> skipped
    (d / "unrelated.txt").write_text("hi")  # non-plant -> skipped

    stale, healed = C._heal_foreign_plants(str(d))
    assert str(dead) in healed and not dead.exists()  # dead + right shape -> healed
    assert str(live) in stale and live.exists()  # live -> left alone
    assert str(malformed) in stale  # wrong shape -> left
    assert str(asdir) in stale  # unreadable (dir) -> left


def test_sweep_and_report_hard_and_soft_paths(tmp_path, monkeypatch):
    # _sweep_and_report: the hard path writes the report + prints VIOLATION + returns
    # True; the swept guard makes a 2nd call a no-op; a soft-only run prints the soft
    # note + returns False. _sweep itself is stubbed so no real dir is swept.
    import json as _json
    import types

    monkeypatch.setattr(C, "_sweep", lambda *a, **k: None)
    (tmp_path / "tmuxempty").mkdir()

    def _state(hard, soft):
        xdir = tmp_path / f"x07-{len(hard)}-{len(soft)}"
        xdir.mkdir()
        return types.SimpleNamespace(
            swept=False,
            hard=hard,
            soft=soft,
            plants=[],
            sandbox=str(tmp_path),
            tmux_dir=str(tmp_path / "tmuxempty"),
            x07_dir=str(xdir),
        )

    hardstate = _state([{"check": "X", "observed": "y"}], [])
    monkeypatch.setattr(C, "X07", hardstate)
    assert C._sweep_and_report() is True  # hard -> True + report + print
    assert hardstate.swept is True
    report = _json.loads((tmp_path / "x07-1-0" / "report.json").read_text())
    assert report["hard"] == hardstate.hard
    assert C._sweep_and_report() is True  # swept guard -> no-op, still True

    softstate = _state([], [{"check": "s", "observed": "z"}])
    monkeypatch.setattr(C, "X07", softstate)
    assert C._sweep_and_report() is False  # soft only -> False


def test_pytest_sessionfinish_escalates_hard(monkeypatch):
    """`_retire_sandbox` IS STUBBED HERE, AND THAT IS THE SUBSTANCE OF THIS TEST, NOT TIDINESS.

    This test calls the REAL `pytest_sessionfinish`, which calls the REAL `_retire_sandbox`. The
    first call declares a HARD verdict, so retirement retains and nothing happened. THE SECOND CALL
    DECLARES A CLEAN PASS, and `_retire_sandbox` then `rmtree`d THIS RUN'S OWN LIVE SANDBOX: the
    real path passes its blast-radius guard exactly, being a direct `/tmp` child named
    `cctt-sandbox-*`. Every later test still passed, because `Iso.__init__` re-`makedirs` what it
    needs, but NOTHING recreates `x07/` -- so the run died in its own teardown writing
    `report.json`, at an exit path outside pytest's rc handling. Every test passed and the run was
    red. Under xdist it hid instead, in a worker whose teardown never becomes the controller's exit
    code, which is why the full gate stayed green while narrow selections failed.

    Stubbing it also makes the test STRONGER rather than merely safer: the handoff from the sweep's
    verdict to the retirement decision is the thing this test is about, so it is now asserted.
    """
    import types

    retired = []
    monkeypatch.setattr(C, "_retire_sandbox", lambda status, hard: retired.append((status, hard)))
    monkeypatch.setattr(C, "_sweep_and_report", lambda: True)
    sess = types.SimpleNamespace(exitstatus=0)
    C.pytest_sessionfinish(sess, 0)
    assert sess.exitstatus == 2  # hard finding forces a non-zero session exit
    monkeypatch.setattr(C, "_sweep_and_report", lambda: False)
    sess2 = types.SimpleNamespace(exitstatus=0)
    C.pytest_sessionfinish(sess2, 0)
    assert sess2.exitstatus == 0  # clean -> untouched
    # THE ORIGINAL exitstatus reaches retirement, never the escalated one: a hard finding must
    # RETAIN its sandbox, and it is `hard` that carries that, not the rewritten session status.
    assert retired == [(0, True), (0, False)]


def test_sweep_and_report_survives_a_sandbox_retired_under_it(tmp_path, monkeypatch):
    """A vanished `x07/` is RECORDED and re-asserted, so no caller can turn a green run red.

    The fix above removes the only known way for this to happen, and this pins the floor under it:
    a report write is not worth a red on an otherwise clean run, which is the principle
    `_retire_sandbox` already states for cleanup ("a cleanup that fails a green run is worse than
    the litter"). Healed SILENTLY would be the wrong trade, so the heal leaves a SOFT finding.
    """
    import json as _json
    import types

    monkeypatch.setattr(C, "_sweep", lambda *a, **k: None)
    (tmp_path / "tmuxempty").mkdir()
    gone = tmp_path / "x07-never-created"  # deliberately NOT mkdir'd: retired under us
    state = types.SimpleNamespace(
        swept=False,
        hard=[],
        soft=[],
        plants=[],
        sandbox=str(tmp_path),
        tmux_dir=str(tmp_path / "tmuxempty"),
        x07_dir=str(gone),
    )
    monkeypatch.setattr(C, "X07", state)
    assert C._sweep_and_report() is False  # soft only -> False, and it did NOT raise
    assert [f["check"] for f in state.soft] == ["x07-dir-vanished-midrun"]
    assert state.soft[0]["observed"] == str(gone)
    report = _json.loads((gone / "report.json").read_text())
    assert report["soft"] == state.soft and report["sandbox"] == str(tmp_path)


def test_sweep_bus_stat_oserror_is_soft(tmp_path, monkeypatch):
    # _sweep: a snapshot bus whose file has vanished -> os.path.getsize OSError ->
    # B:bus-stat-failed (soft, never fatal).
    import types

    home = tmp_path / "h"
    (home / ".claude").mkdir(parents=True)
    st = types.SimpleNamespace(
        protected={
            "P1:~/.claude": str(home / ".claude"),
            "P2:~/.cct": str(home / "n"),
            "P4:~/.config/tracker": str(home / "n2"),
        },
        roots=[str(home / "s")],
        plants=[],
        snapshot={
            "t0_wall": time.time(),
            "bus": {"path": str(home / "gone-bus.jsonl"), "size": 5, "head_sha": "x", "head_n": 5},
            "stats": {},
            "s0": [],
        },
        real_cct=str(home / ".cct"),
        real_cct_before={"existed": True},
        hard=[],
        soft=[],
    )
    monkeypatch.setattr(C, "_real_socket_sessions", list)
    monkeypatch.setattr(C, "LOCK_DIR", str(tmp_path / "locks"))
    C._sweep(home_dir=str(home), x07=st)
    assert any(s["check"] == "B:bus-stat-failed" for s in st.soft)


def test_x07_bus_namespace_scoped_to_own_runid(tmp_path, monkeypatch):
    """#34 (bus canary): A:bus-namespace checks from/to SEPARATELY (no
    delimiter-less concat) and trips ONLY on this run's OWN-runid PREFIX.

    Fix-revert guards: a boundary phantom ("cct"+"tail-dev" = "ccttail-dev") and
    a foreign-runid record must NOT trip (revert the concat/scope fix -> they DO
    -> RED); an OWN-runid PREFIX record MUST still hard-trip.
    """
    import types

    home = tmp_path / "h"
    (home / ".claude").mkdir(parents=True)
    bus = home / ".claude" / "bus-messages.jsonl"
    monkeypatch.setattr(C, "_real_socket_sessions", list)
    monkeypatch.setattr(C, "LOCK_DIR", str(tmp_path / "locks"))

    def _bus_checks(lines):
        bus.write_text("".join(ln + "\n" for ln in lines))
        st = types.SimpleNamespace(
            protected={
                "P1:~/.claude": str(home / ".claude"),
                "P2:~/.cct": str(home / "n"),
                "P4:~/.config/tracker": str(home / "n2"),
            },
            roots=[str(home / "s")],
            plants=[],
            snapshot={
                "t0_wall": time.time(),
                "bus": {"path": str(bus), "size": 0, "head_sha": "x", "head_n": 0},
                "stats": {},
                "s0": [],
            },
            real_cct=str(home / ".cct"),
            real_cct_before={"existed": True},
            hard=[],
            soft=[],
        )
        C._sweep(home_dir=str(home), x07=st)
        return {h["check"] for h in st.hard}

    # A DIFFERENT runid, deterministically != this run's RUNID (flip first hex).
    other = ("1" + C.RUNID[1:]) if C.RUNID[0] != "1" else ("0" + C.RUNID[1:])
    # Defect (a) — boundary phantom: from="cct"+to="tail-dev" concats to
    # "ccttail-dev" (contains "cctt") though NEITHER field is a marker.
    assert "A:bus-namespace" not in _bus_checks(['{"from": "cct", "to": "tail-dev"}'])
    # Defect (b) — a foreign run's OWN bus record on the shared bus is not ours.
    assert "A:bus-namespace" not in _bus_checks(['{"from": "cctt%s-x", "to": "human"}' % other])

    # An OWN-runid PREFIX record (either field) MUST hard-trip.
    assert "A:bus-namespace" in _bus_checks(['{"from": "%sagent", "to": "human"}' % C.PREFIX])
    assert "A:bus-namespace" in _bus_checks(['{"from": "peer", "to": "%sagent"}' % C.PREFIX])


def test_heal_unlink_failure_leaves_stale(tmp_path, monkeypatch):
    # _heal_foreign_plants: a dead + correct-shape plant whose os.unlink RAISES is
    # left stale (never crashes the heal).
    locks = tmp_path / "locks"
    locks.mkdir()
    monkeypatch.setattr(C, "LOCK_DIR", str(locks))
    d = tmp_path / "p"
    d.mkdir()
    p = d / (C._PLANT_PREFIX + "deadrun")
    p.write_bytes(b"x" * 64)
    (locks / "deadrun.pid").write_text(str(2**31 - 1))
    monkeypatch.setattr(C.os, "unlink", lambda *_a: (_ for _ in ()).throw(OSError("nope")))
    stale, healed = C._heal_foreign_plants(str(d))
    assert str(p) in stale and healed == []  # unlink failed -> left stale


def test_iso_setup_account_idempotent(iso):
    # Iso.setup_account: a second call for the same account finds the projects
    # symlink already present and skips re-linking (the islink-true edge).
    d1 = iso.setup_account("acct-x")
    d2 = iso.setup_account("acct-x")
    assert d1 == d2
    assert os.path.islink(os.path.join(d1, "projects"))


def test_heal_stale_locks(tmp_path):
    locks = tmp_path / "l"
    locks.mkdir()
    (locks / "deadrun.pid").write_text(str(2**31 - 1))  # dead -> healed
    (locks / "liverun.pid").write_text(str(os.getpid()))  # live -> kept
    (locks / "bad.pid").write_text("xx")  # unreadable -> treated dead -> healed
    (locks / f"{C.RUNID}.pid").write_text("1")  # our own -> skipped
    (locks / "notalock.txt").write_text("x")  # non-pid -> skipped
    healed = C._heal_stale_locks(str(locks))
    assert str(locks / "deadrun.pid") in healed and not (locks / "deadrun.pid").exists()
    assert str(locks / "bad.pid") in healed
    assert (locks / "liverun.pid").exists() and (locks / f"{C.RUNID}.pid").exists()
    assert C._heal_stale_locks(str(tmp_path / "nope")) == []  # missing dir -> [] (OSError)


def test_session_snapshot(tmp_path, monkeypatch):
    # Drives BOTH glob loops (creds, keys) at every ARITY — 0 matches (loop not entered),
    # and 2+ matches so the loop-BACK arc fires — plus a dir-named match for the isfile-False
    # arm. Loop-back coverage was env-arity-conditional before (fired only when a box had
    # >=2 real matching files); this kills that class deterministically for both loops.
    monkeypatch.setattr(C, "_real_socket_sessions", lambda: ["s1"])
    home = tmp_path / "h"
    (home / ".claude").mkdir(parents=True)
    (home / ".config" / "tracker" / "openrouter").mkdir(parents=True)
    # ARITY 0: no creds/keys yet -> both globs empty (loop-not-entered arc)
    snap0 = C._session_snapshot(str(home))
    assert snap0["bus"] is None and snap0["shape"] == {} and snap0["creds"] == {}
    assert snap0["s0"] == ["s1"]
    (home / ".claude" / "bus-messages.jsonl").write_text("line1\n")
    (home / ".config" / "tracker" / "fleet-accounts.json").write_text('{"a": 1}')
    # ARITY 2+: two credential FILES + two key FILES (loop iterates -> loop-back arc), plus
    # a dir named like each (isfile-False arm, skipped).
    (home / ".claude" / ".credentials.json").write_text("tok-a")
    (home / ".claude-c").mkdir()
    (home / ".claude-c" / ".credentials.json").write_text("tok-c")
    (home / ".claude-b" / ".credentials.json").mkdir(parents=True)  # dir -> isfile False
    (home / ".config" / "tracker" / "openrouter" / "one.key").write_text("k1")
    (home / ".config" / "tracker" / "openrouter" / "two.key").write_text("k2")
    (home / ".config" / "tracker" / "openrouter" / "d.key").mkdir()  # dir -> isfile False
    snap1 = C._session_snapshot(str(home))
    assert snap1["bus"]["path"].endswith("bus-messages.jsonl")
    assert snap1["shape"].get(str(home / ".config" / "tracker" / "fleet-accounts.json")) == "json"
    # exactly 2 in each bucket -> the loop iterated over all matches (loop-back) AND the
    # dir-named match was excluded (isfile-False arm) — both arcs, deterministically.
    assert sum(p.endswith(".credentials.json") for p in snap1["creds"]) == 2
    assert sum(p.endswith(".key") for p in snap1["shape"]) == 2


def test_session_snapshot_creds_weak_secrets_strict(tmp_path, monkeypatch):
    # X-07b: EVERY real .credentials.json (canonical ~/.claude + any ~/.claude-*) lands in
    # the WEAK creds bucket (exists+nonempty); non-creds secrets keep the strict stat-triple.
    monkeypatch.setattr(C, "_real_socket_sessions", list)
    home = tmp_path / "h"
    for d in (home / ".claude", home / ".claude-b", home / ".config" / "tracker"):
        d.mkdir(parents=True)
    (home / ".claude" / ".credentials.json").write_text("canon-token")
    (home / ".claude-b" / ".credentials.json").write_text("sibling-token")
    (home / ".config" / "tracker" / "fleet-accounts.json").write_text('{"accts": 1}')
    snap = C._session_snapshot(str(home))
    # both creds files -> weak bucket (nonempty True); never stat-tripled
    assert sum(p.endswith(".credentials.json") for p in snap["creds"]) == 2
    assert all(v is True for v in snap["creds"].values())
    # X-07d: fleet-accounts is a SHAPE watch (exists+valid-json), NOT the strict triple —
    # it has a legit live writer (set-fleet), and creds live in the weak bucket, not shape.
    assert not any(p.endswith(".credentials.json") for p in snap["shape"])
    assert snap["shape"].get(str(home / ".config" / "tracker" / "fleet-accounts.json")) == "json"


def test_base_env_without_coverage(monkeypatch):
    # the base_env coverage-forwarding block's false arm (not running under coverage).
    monkeypatch.delenv("COVERAGE_PROCESS_START", raising=False)
    env = C.base_env("/tmp/x-state", "sock")
    assert "COVERAGE_PROCESS_START" not in env
    # the repo joins them only under coverage
    assert env["PYTHONPATH"] == os.pathsep.join((C.ACCOUNT_HOOK, C._TREE_END))


def test_real_socket_sessions_handles_failure(monkeypatch):
    # _real_socket_sessions swallows any subprocess failure -> [] (never crashes teardown).
    def boom(*_a, **_k):
        raise OSError("no tmux")

    monkeypatch.setattr(C.subprocess, "run", boom)
    assert C._real_socket_sessions() == []


def test_sweep_and_report_clean_state_returns_false(tmp_path, monkeypatch):
    # neither hard nor soft -> the if/elif both fall through, returns False.
    import types

    monkeypatch.setattr(C, "_sweep", lambda *a, **k: None)
    (tmp_path / "t").mkdir()
    xdir = tmp_path / "x"
    xdir.mkdir()
    clean = types.SimpleNamespace(
        swept=False,
        hard=[],
        soft=[],
        plants=[],
        sandbox=str(tmp_path),
        tmux_dir=str(tmp_path / "t"),
        x07_dir=str(xdir),
    )
    monkeypatch.setattr(C, "X07", clean)
    assert C._sweep_and_report() is False


def test_sweep_c_getmtime_oserror(tmp_path, monkeypatch):
    # _sweep C-sweep: a project entry whose getmtime raises (broken symlink) ->
    # newer=False (swallowed), not a crash.
    import types

    home = tmp_path / "h"
    proj = home / ".claude" / "projects"
    proj.mkdir(parents=True)
    (proj / "broken").symlink_to(tmp_path / "does-not-exist")  # getmtime raises
    st = types.SimpleNamespace(
        protected={
            "P1:~/.claude": str(home / ".claude"),
            "P2:~/.cct": str(home / "n"),
            "P4:~/.config/tracker": str(home / "n2"),
        },
        roots=[str(home / "s")],
        plants=[],
        snapshot={"t0_wall": time.time(), "bus": None, "stats": {}, "s0": []},
        real_cct=str(home / ".cct"),
        real_cct_before={"existed": True},
        hard=[],
        soft=[],
    )
    monkeypatch.setattr(C, "_real_socket_sessions", list)
    monkeypatch.setattr(C, "LOCK_DIR", str(tmp_path / "locks"))
    C._sweep(home_dir=str(home), x07=st)  # must not raise


def test_cct_sentinel_exists_and_absent(tmp_path):
    absent = C._cct_sentinel(str(tmp_path / "nope"))
    assert absent == {"existed": False}
    real = tmp_path / ".cct"
    real.mkdir()
    present = C._cct_sentinel(str(real))
    assert present["existed"] is True and "inode" in present and "mtime_ns" in present


def test_iso_dummy_launches_and_received_empty(iso):
    # dummy_launches / dummy_received before any spawn -> [] (the file-absent arm).
    assert iso.dummy_launches() == []
    assert iso.dummy_received("no-such-sid") == []


def test_dummy_launch_tolerates_torn_read(tmp_path):
    # belt+suspenders to the atomic launch write: an EMPTY (truncate window) or HALF-written
    # launch file -> JSONDecodeError -> None, so wait_for retries instead of erroring under
    # parallel spawns; a complete file loads normally. Fix-revert: drop the except -> the
    # empty-file read raises JSONDecodeError.
    import types

    stand_in = types.SimpleNamespace(dummy_state=str(tmp_path))
    (tmp_path / "launch-empty.json").write_text("")
    assert C.Iso.dummy_launch(stand_in, "empty") is None
    (tmp_path / "launch-half.json").write_text('{"sid": "x", "pi')
    assert C.Iso.dummy_launch(stand_in, "half") is None
    (tmp_path / "launch-ok.json").write_text('{"sid": "x", "resumed": false}')
    assert C.Iso.dummy_launch(stand_in, "ok") == {"sid": "x", "resumed": False}


def test_plant_canaries(tmp_path):
    import types

    x07 = types.SimpleNamespace(plants=[])
    d1 = tmp_path / "exists"
    d1.mkdir()
    stale, healed = C._plant_canaries([str(d1), str(tmp_path / "absent")], x07)
    assert stale == [] and healed == []  # no foreign plants present
    assert len(x07.plants) == 1  # planted only in the existing dir (absent skipped)
    assert os.path.exists(x07.plants[0]["path"]) and C._PLANT_PREFIX in x07.plants[0]["path"]


def test_report_stale(tmp_path):
    import types

    x07 = types.SimpleNamespace(soft=[])
    C._report_stale(x07, [], [], [])  # nothing -> no findings
    assert x07.soft == []
    C._report_stale(x07, ["a"], ["b"], ["c"])  # all present -> 3 soft findings
    assert {s["check"] for s in x07.soft} == {
        "stale-plants-unresolved",
        "stale-plants-healed",
        "stale-locks-healed",
    }


def test_reap_iso_bound_dead_and_matching(tmp_path, monkeypatch):
    # The vanished-pid branch DETERMINISTICALLY: an already-dead pid's
    # /proc/<pid>/environ does not exist -> OSError -> skipped (no race needed).
    kills = []
    monkeypatch.setattr(C.os, "kill", lambda pid, sig: kills.append((pid, sig)))
    assert C._reap_iso_bound(["2147483647", "not-a-pid"], "/state", "/cct") == []
    assert kills == []  # neither read/matched -> nothing killed
    # a live process whose environ carries THIS iso's DUMMY_STATE_DIR -> reaped;
    # os.kill is stubbed so we never actually SIGKILL it here.
    import subprocess as sp

    p = sp.Popen(
        ["sleep", "30"], env={"DUMMY_STATE_DIR": str(tmp_path), "PATH": os.environ.get("PATH", "")}
    )
    try:
        # wait for the child to exec so its /proc environ is populated (Popen returns
        # before exec, so an immediate read can be empty).
        C.wait_for(
            lambda: (
                f"DUMMY_STATE_DIR={tmp_path}"
                in open(f"/proc/{p.pid}/environ", "rb").read().decode("utf-8", "replace")
            ),
            timeout=5,
            desc="child environ populated",
        )
        assert C._reap_iso_bound([str(p.pid)], str(tmp_path), "/nomatch") == [str(p.pid)]
        assert (p.pid, 9) in kills  # matched -> os.kill(pid, 9)
        assert C._reap_iso_bound([str(p.pid)], "/other", "/other") == []  # non-matching -> skip
    finally:
        monkeypatch.undo()  # the stub swallowed Popen.terminate's os.kill: wait() blocked all 30 s
        p.terminate()
        p.wait()


# ════════════════════════════════════════════════════════════════════════════
# X-07c — sanctioned-shadow sweep exception (hash-pinned declaration; soft only where
# declared root+class, hard else; positive control; sunset; tamper=hard; code-only).
# ════════════════════════════════════════════════════════════════════════════
import json as _json  # noqa: E402
import types as _types  # noqa: E402


def _write_scope(
    tmp_path, *, roots=None, prefixes=None, writes=None, mutate=False, scope_body=None
):
    """Write a synthetic shadow-week declaration whose day0 pin matches SHADOW_SCOPE.json
    (unless mutate=True: bytes change AFTER pinning -> hash mismatch)."""
    d = tmp_path / "shadow-week"
    d.mkdir()
    scope = scope_body or {
        "sanctioned_cwd_roots": ["/home/user/Agent-cct-test/shadow-week"]
        if roots is None
        else roots,
        "sanctioned_name_prefixes": ["cct2-shadow-"] if prefixes is None else prefixes,
        "real_state_writes_expected": writes
        if writes is not None
        else ["~/.claude/tmux-sessions/cct2-shadow-*.json (C2 mappings)"],
    }
    sp = d / "SHADOW_SCOPE.json"
    sp.write_text(_json.dumps(scope))
    pin = C._sha(str(sp))
    if mutate:
        sp.write_text(_json.dumps(scope) + " ")  # goalpost-move AFTER the pin
    (d / "day0-baseline.json").write_text(_json.dumps({"shadow_scope_sha256": pin}))
    return str(d)


def _x07():
    return _types.SimpleNamespace(hard=[], soft=[])


def _claude_dir(home, *parts):
    p = home.joinpath(".claude", *parts)
    p.parent.mkdir(parents=True, exist_ok=True)
    return str(p)


def test_x07c_softens_declared_c_d_f(tmp_path):
    home = tmp_path / "home"
    sd = _write_scope(tmp_path)
    x = _x07()
    x.hard = [
        {
            "check": "C:encoded-cwd-leak",
            "observed": ["-home-user-Agent-cct-test-shadow-week-probe"],
        },
        {"check": "D:real-sessions-vanished", "observed": ["cct2-shadow-api"]},
        {"check": "F:plant", "evidence_path": _claude_dir(home, "tmux-sessions", ".x07-canary-x")},
    ]
    C._reclassify_shadow(x, shadow_dir=sd, home=str(home))
    assert x.hard == []  # all three resolve into a declared root AND class -> softened
    assert len(x.soft) == 3
    assert all(f["shadow"] == "KNOWN-SHADOW" for f in x.soft)


def test_x07c_positive_control_out_of_scope_stays_hard(tmp_path):
    # guardrail c: an out-of-scope hit during an active window still trips HARD.
    home = tmp_path / "home"
    sd = _write_scope(tmp_path)
    x = _x07()
    x.hard = [
        {"check": "C:encoded-cwd-leak", "observed": ["-home-user-real-project"]},  # not under root
        {"check": "D:real-sessions-vanished", "observed": ["tracker"]},  # not cct2-shadow-*
        {
            "check": "F:plant",
            "evidence_path": _claude_dir(home, "projects", ".x07-canary-x"),
        },  # undeclared dir
    ]
    C._reclassify_shadow(x, shadow_dir=sd, home=str(home))
    assert len(x.hard) == 3 and x.soft == []


def test_x07c_wrong_class_right_dir_stays_hard(tmp_path):
    # guardrail b: a namespace hit INSIDE a declared write-dir is not a declared class -> HARD.
    home = tmp_path / "home"
    sd = _write_scope(tmp_path)
    x = _x07()
    x.hard = [
        {"check": "A:file-namespace", "observed": [_claude_dir(home, "tmux-sessions", "cctt-leak")]}
    ]
    C._reclassify_shadow(x, shadow_dir=sd, home=str(home))
    assert len(x.hard) == 1 and x.soft == []


def test_x07c_scope_hash_mismatch_is_hard(tmp_path):
    # guardrail a + fix-revert: scope edited after pinning -> TAMPERED -> HARD, softens nothing.
    # (Revert the `_sha(scope) != pin` check -> the mutated scope softens -> this goes red.)
    home = tmp_path / "home"
    sd = _write_scope(tmp_path, mutate=True)
    x = _x07()
    x.hard = [
        {"check": "F:plant", "evidence_path": _claude_dir(home, "tmux-sessions", ".x07-canary-x")}
    ]
    C._reclassify_shadow(x, shadow_dir=sd, home=str(home))
    assert any(f["check"] == "X-07c:scope-hash-mismatch" for f in x.hard)
    assert any(f["check"] == "F:plant" for f in x.hard)  # the real hit NOT softened
    assert x.soft == []


def test_x07c_sunset_no_scope_all_hard(tmp_path):
    # guardrail d: no declaration file -> None -> everything stays HARD.
    home = tmp_path / "home"
    x = _x07()
    x.hard = [
        {"check": "F:plant", "evidence_path": _claude_dir(home, "tmux-sessions", ".x07-canary-x")}
    ]
    C._reclassify_shadow(x, shadow_dir=str(tmp_path / "empty"), home=str(home))
    assert len(x.hard) == 1 and x.soft == []


def test_x07c_day0_pin_but_scope_absent_is_none(tmp_path):
    # day0 present with a pin, but SHADOW_SCOPE.json missing -> no active declaration.
    d = tmp_path / "shadow-week"
    d.mkdir()
    (d / "day0-baseline.json").write_text(_json.dumps({"shadow_scope_sha256": "deadbeef"}))
    assert C._shadow_scope(str(d)) is None


def test_x07c_pinned_garbage_scope_parse_fails_none(tmp_path):
    # a scope whose bytes hash to the pin but are not valid JSON -> parse fails -> None
    # (defensive: the pin is normally over valid JSON, but the branch must be honest).
    d = tmp_path / "shadow-week"
    d.mkdir()
    sp = d / "SHADOW_SCOPE.json"
    sp.write_text("}{ not json")
    (d / "day0-baseline.json").write_text(_json.dumps({"shadow_scope_sha256": C._sha(str(sp))}))
    assert C._shadow_scope(str(d)) is None


def test_x07c_active_declaration_loads(tmp_path):
    # a signed, hash-matching declaration loads as an ACTIVE scope (not None/TAMPERED).
    # SYNTHETIC -> deterministic: never depends on whatever the live shadow-week state is
    # (the earlier live-state form flipped this branch's coverage run-to-run — §0 determinism).
    sd = _write_scope(tmp_path)
    scope = C._shadow_scope(sd)
    assert scope not in (None, "TAMPERED")
    assert scope["sanctioned_cwd_roots"] == ["/home/user/Agent-cct-test/shadow-week"]


def test_x07c_day0_without_pin_is_none(tmp_path):
    # day0 exists but carries no shadow_scope_sha256 -> no pin -> no active declaration.
    d = tmp_path / "shadow-week"
    d.mkdir()
    (d / "day0-baseline.json").write_text(_json.dumps({"day0_ts": "x"}))  # pin field absent
    (d / "SHADOW_SCOPE.json").write_text("{}")
    assert C._shadow_scope(str(d)) is None


# ── X-07d: secrets with a legit live writer -> existence + valid-SHAPE (not strict) ──
def test_shape_ok_json_and_nonempty(tmp_path):
    j = tmp_path / "a.json"
    j.write_text('{"x": 1}')
    assert C._shape_ok(str(j), "json") is True
    j.write_text("not json")
    assert C._shape_ok(str(j), "json") is False  # garbage -> shape broken
    k = tmp_path / "k.key"
    k.write_text("sk-abc")
    assert C._shape_ok(str(k), "nonempty") is True
    k.write_text("")
    assert C._shape_ok(str(k), "nonempty") is False  # truncated
    assert C._shape_ok(str(tmp_path / "gone"), "json") is False  # missing


def test_x07d_shape_tolerates_legit_edit_catches_break(tmp_path, monkeypatch):
    # the cry-wolf fix: a LEGITIMATE fleet-accounts rewrite (USER's set-fleet) keeps valid JSON
    # -> NO trip; garbage / deletion -> E:secret-shape. (Fix-revert: re-strict fleet-accounts
    # to a stat-triple and the same legit edit's size/mtime change false-trips -> RED.)
    home = tmp_path / "h"
    (home / ".config" / "tracker").mkdir(parents=True)
    fa = home / ".config" / "tracker" / "fleet-accounts.json"

    def _state(shape):
        return _types.SimpleNamespace(
            protected={
                "P1:~/.claude": str(home / ".claude"),
                "P2:~/.cct": str(home / ".cct"),
                "P4:~/.config/tracker": str(home / ".config" / "tracker"),
            },
            roots=[str(home / "s")],
            plants=[],
            snapshot={"t0_wall": time.time(), "bus": None, "shape": shape, "s0": []},
            real_cct=str(home / ".cct"),
            real_cct_before={"existed": False},
            hard=[],
            soft=[],
        )

    monkeypatch.setattr(C, "_real_socket_sessions", list)
    monkeypatch.setattr(C, "LOCK_DIR", str(tmp_path / "locks"))

    def tripped(st):
        return any(h["check"] == "E:secret-shape" for h in st.hard)

    fa.write_text('{"acorn": ["a"]}')
    ok = _state({str(fa): "json"})
    fa.write_text('{"acorn": ["a", "b"], "lunar": ["c"]}')  # the operator's legit set-fleet edit
    C._sweep(home_dir=str(home), x07=ok)
    assert not tripped(ok)  # shape held -> no cry-wolf

    fa.write_text("}{garbage")  # clobber
    bad = _state({str(fa): "json"})
    C._sweep(home_dir=str(home), x07=bad)
    assert tripped(bad)

    fa.unlink()  # deletion
    gone = _state({str(fa): "json"})
    C._sweep(home_dir=str(home), x07=gone)
    assert tripped(gone)


def test_protected_set_claude_star_arity(tmp_path):
    # protected_set globs ~/.claude-* -> drive it at 0 and 2+ matches so the loop-BACK arc
    # is covered independent of how many .claude-* dirs the real box has (arity class).
    empty = tmp_path / "e"
    empty.mkdir()
    assert not any(k.startswith("P7:") for k in C.protected_set(str(empty)))  # 0 -> not entered
    rich = tmp_path / "r"
    (rich / ".claude-b").mkdir(parents=True)
    (rich / ".claude-c").mkdir()
    assert sum(k.startswith("P7:") for k in C.protected_set(str(rich))) == 2  # 2 -> loop-back


def test_kill_sandbox_servers_arity(tmp_path):
    # the socket-glob loop must iterate at 0 and 2+ (loop-back) without crashing on a
    # non-socket path (kill-server on a bogus path fails silently, captured).
    C._kill_sandbox_servers(str(tmp_path / "nonexistent"))  # 0 -> loop not entered
    td = tmp_path / "tmux"
    (td / "tmux-1").mkdir(parents=True)
    (td / "sockA").write_text("")
    (td / "sockB").write_text("")
    (td / "tmux-1" / "s1").write_text("")
    C._kill_sandbox_servers(str(td))  # 3 matches across both globs -> loop-back, no crash


def test_retire_sandbox_decides_from_exitstatus_hard_and_the_callers_expectation(
    tmp_path, capsys, monkeypatch
):
    """Every arc of the one function here that DELETES, including the two the reviewer found.

    A KILLED MUTATION ARM IS A NON-ZERO EXIT, so deciding on the exit code alone retains the
    sandbox of every successful kill and exempts `mutate` -- the volume driver this retention was
    written for (measured: 21 survivors against exactly 21 killed arms). A caller that EXPECTS
    failure declares it. And `ignore_errors` is SILENT on partial failure, so the leak could come
    back unnoticed; errors are collected and WARNED, never raised.
    """
    import shutil as _sh
    import stat as _st
    import tempfile as _tf

    monkeypatch.delenv("CCT_SANDBOX_EXPECT_FAILURE", raising=False)

    class _S:
        def __init__(self, p):
            self.sandbox = str(p)

    monkeypatch.setattr(C, "X07", None)
    C._retire_sandbox(0, False)  # no session state -> no-op, must not raise

    # REFUSAL, driven with a foreign path so the guard is not unreachable code.
    foreign = tmp_path / "not-a-sandbox"
    foreign.mkdir()
    monkeypatch.setattr(C, "X07", _S(foreign))
    C._retire_sandbox(0, False)
    assert foreign.is_dir(), "only a dir this harness minted may be deleted"
    assert "unrecognised path" in capsys.readouterr().err

    def _box():
        return _tf.mkdtemp(prefix="cctt-sandbox-selftest-")

    boxes = []
    try:
        # RETIRED after a real failure too, unless somebody asks for the post-mortem.
        monkeypatch.delenv("CCTT_KEEP_SANDBOX", raising=False)
        b = _box()
        monkeypatch.setattr(C, "X07", _S(b))
        C._retire_sandbox(1, False)
        assert not os.path.exists(b), "a failed run must not leak its sandbox"

        # RETAINED: a failure when asked, and an x07 HARD finding even at exitstatus 0.
        monkeypatch.setenv("CCTT_KEEP_SANDBOX", "1")
        for status, hard in ((1, False), (0, True)):
            b = _box()
            boxes.append(b)
            monkeypatch.setattr(C, "X07", _S(b))
            C._retire_sandbox(status, hard)
            assert os.path.isdir(b), f"exitstatus={status} hard={hard} must retain"
            assert b in capsys.readouterr().err, "retained but unfindable is litter"

        # RETIRED: a clean pass, and a non-zero exit the CALLER EXPECTED (the mutate case).
        b = _box()
        monkeypatch.setattr(C, "X07", _S(b))
        C._retire_sandbox(0, False)
        assert not os.path.exists(b), "a clean pass must not leak its sandbox"

        b = _box()
        boxes.append(b)
        monkeypatch.setenv("CCT_SANDBOX_EXPECT_FAILURE", "1")
        monkeypatch.setattr(C, "X07", _S(b))
        C._retire_sandbox(1, False)
        assert not os.path.exists(b), "an EXPECTED failure is not a post-mortem (mutate's arms)"
        monkeypatch.delenv("CCT_SANDBOX_EXPECT_FAILURE")

        # PARTIAL FAILURE IS WARNED, NOT SWALLOWED: an unwritable subdir blocks its child's
        # removal, so the sandbox survives and the operator is told how much is left.
        b = _box()
        boxes.append(b)
        sub = os.path.join(b, "locked")
        os.mkdir(sub)
        open(os.path.join(sub, "stuck.txt"), "w").write("x")
        os.chmod(sub, _st.S_IRUSR | _st.S_IXUSR)
        try:
            monkeypatch.setattr(C, "X07", _S(b))
            C._retire_sandbox(0, False)
            err = capsys.readouterr().err
            assert "PARTIALLY retired" in err, "a silent partial failure is how the leak returns"
            assert "path(s) left behind" in err
        finally:
            os.chmod(sub, _st.S_IRWXU)
    finally:
        for b in boxes:
            _sh.rmtree(b, ignore_errors=True)  # a test for a leak must not leak


# ── QA-10 — deterministic driver for the sshd-readiness retry arc (standing law) ─
def test_await_ssh_ready_retries_then_succeeds():
    # QA-10: a probe that FAILS ONCE then succeeds forces the retry (the fail-branch + the sleep),
    # so it is covered EVERY run regardless of how fast the real localhost sshd answers. This is the
    # TEMPLATE for the standing law: a wall-clock-conditional GATING arc gets a synthetic mock-race
    # driver as a precondition of the arc existing. FIX-REVERT: break the retry (return on the first
    # failed probe) and this misses the retry -> RED.
    from conftest import _await_ssh_ready

    calls = {"n": 0}
    slept = []

    def probe():
        calls["n"] += 1
        return calls["n"] >= 2  # False on the 1st probe, True on the 2nd

    assert _await_ssh_ready(probe, sleep=slept.append) is True
    assert calls["n"] == 2 and slept == [0.3]  # retried exactly once, slept once


def test_await_ssh_ready_times_out_when_never_ready():
    # a never-ready probe + a bounded fake clock -> returns False (the timeout exit), no real wait.
    from conftest import _await_ssh_ready

    ticks = iter([0.0, 5.0, 20.0])  # deadline = 0+10 = 10; 5<10 -> probe; 20>=10 -> exit False
    assert (
        _await_ssh_ready(
            lambda: False, timeout=10.0, monotonic=lambda: next(ticks), sleep=lambda s: None
        )
        is False
    )


# ── the pty pairs get to leave on their own before the X-10 reaper (QA-10 shape) ──────────
def test_await_pty_pairs_gone_retries_then_returns_true():
    # a pair still up on the first look and gone on the second: one retry, one sleep, True.
    from conftest import _await_pty_pairs_gone

    looks = iter([["4242"], []])
    slept = []
    assert _await_pty_pairs_gone(lambda: next(looks), sleep=slept.append) is True
    assert slept == [0.05]


def test_await_pty_pairs_gone_times_out_when_a_pair_hangs():
    # a pair that never leaves + a bounded fake clock -> False (the reaper's turn), no real wait.
    from conftest import _await_pty_pairs_gone

    ticks = iter([0.0, 1.0, 5.0])  # deadline 0+3; 1<3 -> look; 5>=3 -> give up
    assert (
        _await_pty_pairs_gone(lambda: ["4242"], monotonic=lambda: next(ticks), sleep=lambda s: None)
        is False
    )


def test_pty_pairs_alive_filters_by_iso_env_and_skips_vanished(tmp_path, monkeypatch):
    # the /proc scan is faked (a dead pid, a child bound to THIS iso, a child bound elsewhere);
    # only the bound live one is reported, the vanished one is skipped without a race.
    import subprocess as sp

    env_path = {"PATH": os.environ.get("PATH", "")}
    ours = sp.Popen(["sleep", "30"], env={"DUMMY_STATE_DIR": str(tmp_path), **env_path})
    other = sp.Popen(["sleep", "30"], env={"DUMMY_STATE_DIR": "/elsewhere", **env_path})
    try:
        for child in (ours, other):
            C.wait_for(
                lambda c=child: b"DUMMY_STATE_DIR=" in open(f"/proc/{c.pid}/environ", "rb").read(),
                timeout=5,
                desc="child exec'd",
            )
        fake = ["2147483647", str(ours.pid), str(other.pid)]
        monkeypatch.setattr(C, "_proc_pids", lambda pattern: fake)
        assert C._pty_pairs_alive(str(tmp_path), "/no-such-cct-dir") == [str(ours.pid)]
        assert C._pty_pairs_alive("/no-such-state", "/no-such-cct-dir") == []
    finally:
        for child in (ours, other):
            child.kill()
            child.wait()


def test_proc_pids_matches_cmdline_like_pgrep_f_and_skips_self_and_vanished(monkeypatch):
    import subprocess as sp

    tag = f"proc-pids-probe-{os.getpid()}"
    p = sp.Popen(["sh", "-c", f"sleep 30; : {tag}"])
    try:
        C.wait_for(lambda: C._proc_pids(tag + "$") == [str(p.pid)], timeout=5, desc="child visible")
        assert C._proc_pids(f"sh -c sleep 30; : {tag}|no-such-cmd") == [
            str(p.pid)
        ]  # args joined by spaces
        assert C._proc_pids("no-such-cmd-anywhere-" + tag + "$") == []
        # this very process matches its own cmdline pattern but is never returned (as pgrep)
        me = open(f"/proc/{os.getpid()}/cmdline", "rb").read().split(b"\0")[0].decode()
        assert str(os.getpid()) not in C._proc_pids(re.escape(me))
        # a non-numeric /proc entry and a pid that exited after listdir are skipped
        real = os.listdir
        monkeypatch.setattr(C.os, "listdir", lambda d: [*real(d), "self", "2147483647"])
        assert C._proc_pids(tag + "$") == [str(p.pid)]
    finally:
        p.kill()
        p.wait()


def test_scope_namespace_hits_runid_partition(tmp_path, monkeypatch):
    # #24: A:file-namespace partition — OWN-runid hit = HARD; foreign DEAD-runid
    # debris = best-effort SWEPT (WARN); foreign LIVE/unproven or non-conforming =
    # left alone (WARN, never cry-wolf). Pure logic over tmp_path + monkeypatched
    # LOCK_DIR; covers own/dead-swept/live/no-runid/unlink-fail branches.
    import os
    import subprocess

    import conftest
    from conftest import PREFIX, _scope_namespace_hits

    locks = tmp_path / "locks"
    locks.mkdir()
    monkeypatch.setattr(conftest, "LOCK_DIR", str(locks))

    p = subprocess.Popen(["true"])
    p.wait()
    dead_pid = str(p.pid)  # a reaped (dead) pid

    own = tmp_path / f"{PREFIX}mysess.json"
    own.write_text("{}")
    (locks / "abc123.pid").write_text(dead_pid)
    fdead = tmp_path / "ccttabc123-x.json"
    fdead.write_text("{}")
    (locks / "def456.pid").write_text(str(os.getpid()))  # our pid -> LIVE
    flive = tmp_path / "ccttdef456-y.json"
    flive.write_text("{}")
    fbad = tmp_path / "ccttzz.json"  # no conforming runid -> unresolved
    fbad.write_text("{}")
    (locks / "111222.pid").write_text(dead_pid)
    fgone = str(
        tmp_path / "cctt111222-z.json"
    )  # DEAD but file absent -> unlink fails -> unresolved

    own_h, swept, unresolved = _scope_namespace_hits(
        [str(own), str(fdead), str(flive), str(fbad), fgone]
    )
    assert own_h == [str(own)]  # OWN-runid -> HARD
    assert swept == [str(fdead)] and not fdead.exists()  # dead foreign -> swept + removed
    assert str(flive) in unresolved and flive.exists()  # live foreign -> left (no cry-wolf)
    assert str(fbad) in unresolved  # non-conforming -> left
    assert fgone in unresolved  # dead but unlink failed (gone) -> left


def test_sandbox_path_shadows_bare_cct(tmp_path):
    # #29: base_env's PATH resolves a BARE `cct` to the SANDBOX binary, never the
    # post-flip ~/.local/bin/cct (= cct-prod). The abs-path discipline made
    # STRUCTURAL — even a non-absolute `cct` invocation stays in the sandbox.
    import shutil

    env = C.base_env(str(tmp_path), "sock-29")
    resolved = shutil.which("cct", path=env["PATH"])
    assert resolved is not None
    assert os.path.realpath(resolved) == os.path.realpath(C.CCT_BIN)  # sandbox, not cct-prod
    assert env["PATH"].split(os.pathsep)[0] == C._SANDBOX_BIN  # sandbox-bin is FIRST


def test_sweep_bus_ok_and_plant_ok_arcs(tmp_path, monkeypatch):
    """PAR: pin _sweep's HAPPY-PATH arcs deterministically — an INTACT bus
    (append-only OK, 675->683) and an INTACT canary plant (verify OK, 766->760).

    Both were covered ONLY by the atexit session-teardown _sweep, which pytest-cov
    (the xdist-sharded coverage engine) does not trace (coverage stops at
    session-finish, before atexit) -> flaky <100% under -n. A direct crafted call
    pins them under BOTH serial and sharded runs (coverage-is-not-falsification:
    incidental-teardown coverage is not a real pin)."""
    import time
    import types

    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    (home / ".cct").mkdir(parents=True)
    (tmp_path / "locks").mkdir()
    monkeypatch.setattr(C, "_real_socket_sessions", list)  # no real sockets
    monkeypatch.setattr(C, "LOCK_DIR", str(tmp_path / "locks"))
    # INTACT bus: current size == recorded, head sha matches -> append-only OK (675->683)
    bus = home / "bus.jsonl"
    bus.write_text('{"a": 1}\n{"b": 2}\n')
    bus_snap = {
        "path": str(bus),
        "size": bus.stat().st_size,
        "head_n": 4,
        "head_sha": C._sha(str(bus), limit=4),
    }
    # INTACT plant: present, inode + sha match recorded -> verify OK (766->760)
    plantf = home / ".claude" / (C._PLANT_PREFIX + C.RUNID)
    plantf.write_bytes(b"p" * 64)
    ps = plantf.stat()
    plant = {
        "path": str(plantf),
        "sha": C._sha(str(plantf)),
        "inode": ps.st_ino,
        "size": ps.st_size,
    }
    st = types.SimpleNamespace(
        protected={
            "P1:~/.claude": str(home / ".claude"),
            "P2:~/.cct": str(home / ".cct"),
            "P4:~/.config/tracker": str(home / "ng"),
        },
        roots=[str(home / "s")],
        plants=[plant],
        snapshot={"t0_wall": time.time(), "bus": bus_snap, "shape": {}, "s0": []},
        real_cct=str(home / ".cct"),
        real_cct_before={"existed": True},
        hard=[],
        soft=[],
    )
    C._sweep(home_dir=str(home), x07=st)
    checks = {h["check"] for h in st.hard}
    assert "B:bus-append-only" not in checks  # intact bus -> OK arm taken (675->683)
    assert "F:plant" not in checks  # intact plant verified -> OK arm taken (766->760)
    assert not plantf.exists()  # _sweep unlinks the verified plant (teardown cleanup)


def test_par_worker_isolation_arm(tmp_path, monkeypatch):
    """PAR worker-isolation arm: two concurrent xdist workers = two DISTINCT RUNIDs
    with disjoint sandbox/socket/canary/lock names, and neither disturbs the
    other's X-07 canary. Proper isolation → X-07 clean per worker; a cross-worker
    bleed (one worker's canary deleted) → that worker's F:plant goes hard-RED.

    Fix-revert: revert the cry-wolf guard so _heal_foreign_plants deletes a LIVE
    foreign plant → worker B's canary vanishes under worker A's heal → the
    `b_canary.exists()` assert RED, and B's F:plant tripwire (proven below) fires."""
    import types

    locks = tmp_path / "locks"
    locks.mkdir()
    monkeypatch.setattr(C, "LOCK_DIR", str(locks))
    d = tmp_path / "claude"
    d.mkdir()
    run_a, run_b = "aaa111", "bbb222"  # two workers' runids
    # per-RUNID naming → disjoint sandbox-bin / socket / canary / lock across workers
    assert f"cct-test-{run_a}-0" != f"cct-test-{run_b}-0"
    assert C._PLANT_PREFIX + run_a != C._PLANT_PREFIX + run_b
    (locks / f"{run_a}.pid").write_text(str(os.getpid()))  # both workers LIVE
    (locks / f"{run_b}.pid").write_text(str(os.getpid()))
    (d / (C._PLANT_PREFIX + run_a)).write_bytes(b"a" * 64)
    b_canary = d / (C._PLANT_PREFIX + run_b)
    b_canary.write_bytes(b"b" * 64)

    # ISOLATION: acting as worker A, a foreign-plant heal LEAVES worker B's LIVE
    # canary intact (cry-wolf prevention = the parallel-safety guarantee).
    monkeypatch.setattr(C, "RUNID", run_a)
    stale, healed = C._heal_foreign_plants(str(d))
    assert b_canary.exists()  # B's live canary untouched by A (fix-revert pin)
    assert str(b_canary) in stale and not healed  # left as a soft finding, never deleted

    # X-07 TRIPWIRE: if a cross-worker bleed DID delete B's canary, B's F:plant goes
    # hard-RED at B's own teardown _sweep. Prove the tripwire fires on the missing plant.
    b_plant = {
        "path": str(b_canary),
        "sha": C._sha(str(b_canary)),
        "inode": b_canary.stat().st_ino,
        "size": 64,
    }
    b_canary.unlink()  # the bleed
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    (home / ".cct").mkdir(parents=True)
    monkeypatch.setattr(C, "_real_socket_sessions", list)
    st = types.SimpleNamespace(
        protected={
            "P1:~/.claude": str(home / ".claude"),
            "P2:~/.cct": str(home / ".cct"),
            "P4:~/.config/tracker": str(home / "ng"),
        },
        roots=[str(home / "s")],
        plants=[b_plant],
        snapshot={"t0_wall": time.time(), "bus": None, "shape": {}, "s0": []},
        real_cct=str(home / ".cct"),
        real_cct_before={"existed": True},
        hard=[],
        soft=[],
    )
    C._sweep(home_dir=str(home), x07=st)
    assert any(h["check"] == "F:plant" for h in st.hard)  # missing canary → X-07 RED


# ── #27b diag: the FAILURE path must be exercised, not just present ─────────
def test_wait_for_diag_is_attached_and_cannot_mask_the_failure():
    """conftest wait_for's diag branch — both the useful and the broken diag.

    A diagnostic that only exists on paper is worth nothing, so this drives the
    timeout path directly: the evidence must reach the assertion message, and a
    diag that itself raises must degrade to a note rather than replacing the
    real timeout failure (which would be strictly worse than no diag at all).
    """
    with pytest.raises(AssertionError) as e:
        C.wait_for(lambda: False, timeout=0.02, desc="never-true", diag=lambda: "EVIDENCE-HERE")
    assert "state at timeout" in str(e.value) and "EVIDENCE-HERE" in str(e.value)

    def boom():
        raise RuntimeError("diag exploded")

    with pytest.raises(AssertionError) as e2:
        C.wait_for(lambda: False, timeout=0.02, desc="never-true", diag=boom)
    msg = str(e2.value)
    assert "timed out after" in msg  # the REAL failure still surfaces
    assert "diag failed" in msg and "diag exploded" in msg  # and the breakage is named


@pytest.mark.integration
def test_wait_ready_timeout_produces_spawn_evidence(iso):
    """iso.wait_ready() on a NEVER_READY session -> the diag evidence fires.

    This is the case #27b exists for: the engine launched but never became
    ready. Nothing else drives the HARNESS wait to timeout — the NEVER_READY
    tests in test_spn hit the CLI's own CCT_READY_TIMEOUT instead — so without
    this the diag would ship unexercised and its first real use would be the
    first time anyone learned whether it works.
    """
    name = iso.name("diagnr")
    iso.run(name, "--detach", "--new", env={"NEVER_READY": "1"}, check=0)
    C.wait_for(iso.dummy_launches, desc="engine launched")
    with pytest.raises(AssertionError) as e:
        iso.wait_ready(name, timeout=0.5)
    msg = str(e.value)
    assert "state at timeout" in msg
    assert f"session '{name}' live=True" in msg  # the session EXISTS — narrows the cause
    assert name in msg and "live sessions:" in msg
    assert "dummy launches: " in msg and "0 []" not in msg  # the engine DID launch
    assert "pane tail:" in msg and "still loading" in msg  # what the pane actually showed


@pytest.mark.integration
def test_pane_snapshot_returns_at_deadline_when_pane_never_settles(iso):
    """pane_snapshot's deadline arm: a pane that never stops changing.

    Two consecutive captures can never match while output streams, so the
    settle loop must give up and return a comparison-safe value rather than
    hanging the suite — the caller's assert then compares like-for-like and
    fails on its own terms.
    """
    name = iso.name("nosettle")
    iso.raw_session(name, "while true; do date +%s%N; sleep 0.05; done")
    C.wait_for(lambda: iso.pane_text(name).strip(), desc="pane painting")
    snap = iso.pane_snapshot(name, settle=0.05, timeout=0.3)  # cannot ever settle
    assert isinstance(snap, str) and snap.strip()  # returned rather than hung


# ── the pane-settle deadline, the same standing law as _await_ssh_ready above ──
def test_pane_snapshot_deadline_returns_the_last_capture():
    """A pane that NEVER settles must return at the deadline, covered EVERY run.

    The architect's gate leg went RED on this exact line and GREEN on retry: whether a pane stops
    changing before the deadline depends on the box's LOAD, so the branch was a coin flip against
    the 100% floor on every full gate. Same treatment as the sshd-readiness retry arc — inject the
    clock, drive it synthetically, no pragma and no wall-clock dependence.
    """
    from conftest import Iso

    captures = iter(["one", "two", "three", "four"])
    # deadline = 100 + 10; the first check is inside it (so one sleep happens), the second is past
    clock = iter([100.0, 105.0, 200.0])

    class _Never:
        pane_text = staticmethod(lambda _name: next(captures))

    slept = []
    out = Iso.pane_snapshot(
        _Never(), "x", settle=0.35, timeout=10, now=lambda: next(clock), sleep=slept.append
    )
    assert out == "two"  # the LAST capture taken, not an exception and not an empty string
    assert slept == [0.35]  # polled once, then the deadline returned rather than looping forever


def test_pane_snapshot_returns_as_soon_as_two_captures_match():
    """The positive control, so the deadline case above cannot pass by breaking the normal path."""
    from conftest import Iso

    captures = iter(["a", "b", "b"])

    class _Settles:
        pane_text = staticmethod(lambda _name: next(captures))

    slept = []
    out = Iso.pane_snapshot(
        _Settles(), "x", settle=0.35, timeout=10, now=lambda: 0.0, sleep=slept.append
    )
    # two sleeps: one after "a", one after the first "b"; the third capture matches and returns
    assert out == "b" and slept == [0.35, 0.35]


# ── coverage source resolution: a cwd directory can shadow a relative `source` name ─────────
def _cov_probe(tmp_path, tag, *, setting, shadow):
    """Run one instrumented child and report whether the package's module was measured.

    The child is a SCRIPT, not `-c`, so sys.path[0] is the script's directory and never the cwd —
    the same shape as `python bin/cct`. That asymmetry is the whole mechanism: the IMPORT finds the
    real package on PYTHONPATH while coverage's directory test finds the decoy in the cwd.
    """
    import glob
    import subprocess
    import sys

    root = tmp_path / f"root-{tag}"
    (root / "demo").mkdir(parents=True)
    (root / "demo" / "__init__.py").write_text("")
    (root / "demo" / "work.py").write_text("def go():\n    return 1 + 1\n")
    (root / "sitecustomize.py").write_text(
        "import os\n"
        "if os.environ.get('COVERAGE_PROCESS_START'):\n"
        "    import coverage\n"
        "    coverage.process_startup()\n"
    )
    (root / "runner.py").write_text(
        "import demo.work\nraise SystemExit(0 if demo.work.go() == 2 else 9)\n"
    )
    cwd = tmp_path / f"cwd-{tag}"
    cwd.mkdir()
    if shadow:
        (cwd / "demo").mkdir()  # the empty org folder a sandbox agent root carries
    data = tmp_path / f"data-{tag}"
    data.mkdir()
    cfg = tmp_path / f"cov-{tag}.toml"
    cfg.write_text(f"[run]\nbranch = true\nparallel = true\n{setting}\n")

    env = {k: v for k, v in os.environ.items() if not k.startswith("COVERAGE_")}
    env["PYTHONPATH"] = str(root)
    env["COVERAGE_PROCESS_START"] = str(cfg)
    env["COVERAGE_FILE"] = str(data / ".cov")
    r = subprocess.run(
        [sys.executable, str(root / "runner.py")],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert r.returncode == 0, f"child failed: {r.returncode}\n{r.stdout}\n{r.stderr}"

    import coverage

    files = glob.glob(str(data / ".cov.*"))
    assert files, "the child wrote no data file at all — that is a plumbing failure, not shadowing"
    measured = set()
    for f in files:
        cd = coverage.CoverageData(basename=f)
        cd.read()
        measured |= set(cd.measured_files())
    return {m for m in measured if m.endswith(os.path.join("demo", "work.py"))}


def test_a_child_started_in_home_measures_nothing_outside_the_checkout(tmp_path):
    """The real pyproject config, in a child with cwd=$HOME where HOME has its own scripts/, test/
    and plugins/ folders. A relative `source` or `omit` entry resolves against that cwd: the decoys
    were listed at 0% (gate lane 2 stopped on it), and the omitted fixtures were not omitted."""
    import glob
    import subprocess
    import sys

    import coverage

    home = tmp_path / "home"
    for name in ("scripts", "test", "plugins"):
        (home / name).mkdir(parents=True)
        (home / name / "decoy.py").write_text("X = 1\n")
    env = {k: v for k, v in os.environ.items() if not k.startswith("COVERAGE_")}
    deps = os.path.dirname(os.path.dirname(coverage.__file__))  # a user-site install follows HOME
    env.update(
        HOME=str(home),
        PYTHONPATH=os.pathsep.join([C.REPO, env.get("PYTHONPATH", ""), deps]),
        COV_PLUGINS_ROOT=C.REPO,
        COVERAGE_PROCESS_START=os.path.join(C.REPO, "pyproject.toml"),
        COVERAGE_FILE=str(tmp_path / ".cov"),
    )
    subprocess.run(
        [sys.executable, "-c", "import cct.config"], cwd=home, env=env, check=True, timeout=60
    )
    measured = set()
    for f in glob.glob(str(tmp_path / ".cov.*")):
        data = coverage.CoverageData(basename=f)
        data.read()
        measured |= set(data.measured_files())
    root = os.path.realpath(C.REPO) + os.sep
    assert root + os.path.join("cct", "config.py") in measured  # the child did measure
    assert not sorted(m for m in measured if not m.startswith(root))
    fixtures = root + os.path.join("test", "fixtures", "")
    assert not sorted(m for m in measured if m.startswith(fixtures))  # omitted from any cwd


def test_a_flake_rerun_combined_into_the_gate_data_adds_no_test_helper(tmp_path):
    """The gate's flake path (gatelib.sh): one test rerun under pytest-cov into a FRESH data file,
    WITHOUT COV_PLUGINS_ROOT in the environment, then `coverage combine --append`. The rerun test
    launches the fake engine the way the pty tests do, with the coverage environment and a clean
    exit. Anchored sources measured that file (535 statements, never in the report before) and the
    total fell to 99%: every measured test/ file must be one the pytest parent lists anyway."""
    import glob
    import subprocess
    import sys

    import coverage

    ran = tmp_path / "engine-ran"
    (tmp_path / "test_rerun.py").write_text(
        "import os, subprocess, sys\n"
        "import conftest as C\n"
        "def test_children(iso):\n"
        "    iso.run('ls', check=0)\n"
        "    r = subprocess.run([sys.executable, C.DUMMY], env=iso.env, cwd=iso.agent_root,\n"
        "        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)\n"
        "    assert 'dummy-engine 1.0' in r.stdout, r.stderr\n"
        f"    open({str(ran)!r}, 'w').write(str(r.returncode))\n"
    )
    env = {k: v for k, v in os.environ.items() if not k.startswith(("COV", "PYTEST_"))}
    deps = os.path.dirname(os.path.dirname(coverage.__file__))
    env.update(
        PYTHONPATH=os.pathsep.join([C.REPO, os.path.join(C.REPO, "test"), deps]),
        COVERAGE_PROCESS_START=os.path.join(C.REPO, "pyproject.toml"),
    )
    fresh = str(tmp_path / ".coverage-fl-1-1")
    gate = str(tmp_path / ".coverage")
    rerun = "-p no:cacheprovider -p conftest -o addopts= -q --cov=cct --cov=test --cov=scripts"
    rerun += " --cov=plugins --cov-branch --cov-report= --cov-fail-under=0"
    # without the cut pytest collects from / down to the file and lists all of /tmp (100 s measured)
    rerun += f" --confcutdir={tmp_path}"
    r = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            *rerun.split(),
            "-c",
            os.path.join(C.REPO, "pyproject.toml"),
        ]
        + [str(tmp_path / "test_rerun.py")],
        cwd=C.REPO,
        env={**env, "COVERAGE_FILE": fresh},
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert "1 passed" in r.stdout, r.stdout + r.stderr
    assert ran.read_text() == "0"  # a clean exit: a measured engine would have saved its data
    c = subprocess.run(
        [sys.executable, "-m", "coverage", "combine", "--append", *glob.glob(fresh + "*")],
        cwd=C.REPO,
        env={**env, "COVERAGE_FILE": gate},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert c.returncode == 0, c.stdout + c.stderr
    data = coverage.CoverageData(basename=gate)
    data.read()
    root = os.path.realpath(C.REPO)
    assert data.lines(os.path.join(root, "cct", "cli.py"))  # the children did record
    tests = os.path.join(root, "test")
    measured = {f for f in data.measured_files() if f.startswith(tests + os.sep)}
    assert os.path.join(tests, "conftest.py") in measured
    assert not sorted(measured - set(glob.glob(os.path.join(tests, "*.py"))))


def test_a_cwd_directory_shadows_a_relative_coverage_source_name(tmp_path):
    """WHY pyproject splits `cct` into source_pkgs: the mechanism, driven, with both controls.

    `source` entries are RELATIVE NAMES, and coverage resolves each against the PROCESS'S CWD as a
    DIRECTORY first (inorout.py: ``if os.path.isdir(src)``), falling through to a package import
    only when no such directory exists. Every `bin/cct` child runs with cwd = the sandbox AGENT
    ROOT, and the root-lock tests have to build the real org folders there — one of which is
    literally `cct`. So `source = ["cct"]` resolved to an EMPTY sandbox directory, the real package
    was in nobody's source, and the child measured NOTHING with the instrumentation perfectly
    intact. Measured 2026-11-10 on a two-test selection: 10 of 10 bin/cct data files held zero
    measured files, and `cov_canary` went red saying the chain was broken, which it was not.

    This drives the mechanism rather than asserting the config text, so it still fails if someone
    "simplifies" the setting back, and it fails for a coverage upgrade that changes the resolution
    order. The POSITIVE CONTROL is what makes the negative leg mean anything: the same `source`
    setting from a cwd WITHOUT the decoy directory records the module, so the one variable is the
    directory and not the setting, the script shape or the data path.
    """
    shadowed = _cov_probe(tmp_path, "shadow-src", setting='source = ["demo"]', shadow=True)
    assert shadowed == set(), (
        "a same-named cwd directory should take the package out of measurement entirely"
    )
    control = _cov_probe(tmp_path, "clean-src", setting='source = ["demo"]', shadow=False)
    assert len(control) == 1, "without the decoy the SAME setting must record the module"
    fixed = _cov_probe(tmp_path, "shadow-pkgs", setting='source_pkgs = ["demo"]', shadow=True)
    assert len(fixed) == 1, "source_pkgs is import-resolved, so no directory can shadow it"


def test_cov_x07_the_vanished_finding_names_an_outside_kill_from_the_fleet_log(tmp_path):
    import time as _t

    from conftest import _outside_kill_hint

    now = _t.time()
    stamp = _t.strftime("%Y-%m-%dT%H:%M:%SZ", _t.gmtime(now))
    old = _t.strftime("%Y-%m-%dT%H:%M:%SZ", _t.gmtime(now - 3600))
    bus = tmp_path / "messages.jsonl"
    bus.write_text(
        "\n".join(
            [
                json.dumps({"ts": stamp, "from": "cct", "to": "tracker", "kind": "kill"}),
                json.dumps({"ts": old, "from": "cct", "to": "tracker", "kind": "kill"}),
                json.dumps({"ts": stamp, "from": "cct", "to": "other", "kind": "kill"}),
                json.dumps({"ts": stamp, "from": "a", "to": "tracker", "kind": "note"}),
                json.dumps({"to": "tracker", "kind": "kill"}),  # no ts
                "not json",
            ]
        )
    )
    hint = _outside_kill_hint(["tracker"], now - 30, bus=str(bus))
    assert len(hint) == 1 and hint[0].startswith("tracker: cct kill logged " + stamp)
    # nothing in the window (or no log at all): it says it was NOT a cct kill, and where to look
    for hint in (
        _outside_kill_hint(["nobody"], now - 30, bus=str(bus)),
        _outside_kill_hint(["tracker"], now - 30, bus=str(tmp_path / "missing")),
    ):
        assert len(hint) == 1 and "not `cct kill`" in hint[0] and "OOM" in hint[0]


def test_cov_x07_a_session_the_reaper_asked_slept_it_did_not_vanish(tmp_path):
    from conftest import _slept_on_reaper_ask

    now = time.time()
    fmt = "%Y-%m-%dT%H:%M:%SZ"
    stamp = time.strftime(fmt, time.gmtime(now - 30))
    old = time.strftime(fmt, time.gmtime(now - 600))
    bus = tmp_path / "messages.jsonl"
    rows = [
        {"ts": stamp, "from": "cct-reaper", "to": "tracker", "kind": "note"},
        {"ts": old, "from": "cct-reaper", "to": "ghost-marketing", "kind": "note"},
        {"ts": stamp, "from": "someone", "to": "cct-gate", "kind": "note"},
        {"ts": stamp, "from": "cct", "to": "ghost-marketing", "kind": "kill"},  # a bare kill: no
        {"from": "cct-reaper", "to": "tracker"},
    ]
    bus.write_text("\n".join(json.dumps(r) for r in rows) + "\nnot json\n")
    names = ["tracker", "ghost-marketing", "cct-gate"]
    assert _slept_on_reaper_ask(names, now, bus=str(bus)) == ["tracker"]
    assert _slept_on_reaper_ask(names, now, bus=str(tmp_path / "missing")) == []


@pytest.mark.parametrize("tz", ["Europe/Berlin", "America/New_York", "UTC"])
def test_cov_x07_bus_timestamps_parse_as_utc_whatever_the_local_zone_and_dst(monkeypatch, tz):
    from conftest import _bus_ts

    monkeypatch.setenv("TZ", tz)
    time.tzset()
    try:
        assert _bus_ts("2027-07-01T12:00:00Z") == 1814443200  # summer: DST in force
        assert _bus_ts("2027-01-01T12:00:00Z") == 1798804800
    finally:
        monkeypatch.undo()
        time.tzset()


# ── an iso teardown reads only the processes started since the iso was made ──────────────────
def _mark_files(tmp_path, loadavg="0.50 0.40 0.30 2/900 4242\n", stat=None, pid_max="4194304\n"):
    stat = "cpu  1 2 3\nprocesses 1000\nprocs_running 2\n" if stat is None else stat
    paths = []
    for name, text in (("loadavg", loadavg), ("stat", stat), ("pid_max", pid_max)):
        (tmp_path / name).write_text(text)
        paths.append(str(tmp_path / name))
    return paths


def test_pid_mark_reads_last_pid_forks_and_pid_max(tmp_path):
    assert C._pid_mark(*_mark_files(tmp_path)) == (4242, 1000, 4194304)
    # the real files of this box parse too: three positive numbers
    last, forks, top = C._pid_mark()
    assert 0 < last <= top and forks > 0


@pytest.mark.parametrize(
    "broken",
    [
        {"loadavg": "0.50 0.40 0.30 2/900\n"},  # no 5th field
        {"loadavg": "0.50 0.40 0.30 2/900 x\n"},  # not a number
        {"stat": "cpu  1 2 3\n"},  # no `processes` line
        {"stat": "processes many\n"},
        {"pid_max": "\n"},
    ],
)
def test_pid_mark_is_none_when_a_file_does_not_parse(tmp_path, broken):
    assert C._pid_mark(*_mark_files(tmp_path, **broken)) is None


def test_pid_mark_is_none_when_a_file_is_missing(tmp_path):
    loadavg, stat, pid_max = _mark_files(tmp_path)
    assert C._pid_mark(str(tmp_path / "absent"), stat, pid_max) is None
    assert C._pid_mark(loadavg, str(tmp_path / "absent"), pid_max) is None
    assert C._pid_mark(loadavg, stat, str(tmp_path / "absent")) is None


def test_pid_window_is_the_span_between_two_marks_or_nothing():
    top = 4194304
    assert C._pid_window((100, 1000, top), (160, 1050, top)) == (100, 160)
    assert C._pid_window((top - 5, 1000, top), (310, 1400, top)) == (top - 5, 310)  # past the top
    assert C._pid_window((100, 1000, top), (100, 1000, top)) == (100, 100)  # nothing started
    # no proof, no window: a missing mark, a ring that may have gone all the way round (half of
    # the SMALLER pid_max is the limit), a fork counter that ran backwards
    assert C._pid_window(None, (160, 1050, top)) is None
    assert C._pid_window((100, 1000, top), None) is None
    assert C._pid_window((100, 1000, top), (160, 1000 + top // 2, top)) is None
    assert C._pid_window((100, 1000, top), (160, 1000 + top // 2 - 1, top)) == (100, 160)
    assert C._pid_window((100, 1000, top), (160, 1000 + 16384, 32768)) is None
    assert C._pid_window((100, 1000, 32768), (160, 1000 + 16384, top)) is None
    assert C._pid_window((100, 1000, top), (160, 999, top)) is None


def test_in_pid_window_straight_and_around_the_top():
    assert [p for p in (100, 101, 160, 161) if C._in_pid_window(p, (100, 160))] == [101, 160]
    assert [p for p in (9, 10, 11, 300, 989, 990, 991) if C._in_pid_window(p, (990, 10))] == [
        9,
        10,
        991,
    ]
    assert not C._in_pid_window(100, (100, 100))


def test_proc_pids_since_a_mark_reads_only_what_started_after_it(monkeypatch):
    import subprocess as sp

    tag = f"proc-pids-since-{os.getpid()}"
    # `read` is built into sh: a `sleep` would be forked, and until that child execs it carries
    # the shell's own command line, tag and all
    waiter = ["sh", "-c", f"read x; : {tag}"]
    older = sp.Popen(waiter, stdin=sp.PIPE)
    try:
        C.wait_for(lambda: C._proc_pids(tag + "$") == [str(older.pid)], timeout=5, desc="older up")
        mark = C._pid_mark()
        younger = sp.Popen(waiter, stdin=sp.PIPE)
        try:
            both = sorted([str(older.pid), str(younger.pid)])
            C.wait_for(lambda: sorted(C._proc_pids(tag + "$")) == both, timeout=5, desc="both up")
            # bounded: the one started after the mark, and only that one, is read and reported
            opened = []
            spy = lambda f, *a, **k: (opened.append(str(f)), open(f, *a, **k))[1]  # noqa: E731
            monkeypatch.setattr(C, "open", spy, raising=False)
            assert C._proc_pids(tag + "$", since=mark) == [str(younger.pid)]
            monkeypatch.delattr(C, "open")
            assert f"/proc/{younger.pid}/cmdline" in opened
            assert f"/proc/{older.pid}/cmdline" not in opened
            # no proof (the mark of now cannot be read): the walk reads everything, as before
            monkeypatch.setattr(C, "_pid_mark", lambda: None)
            assert sorted(C._proc_pids(tag + "$", since=mark)) == both
        finally:
            younger.kill()
            younger.wait()
            younger.stdin.close()
    finally:
        older.kill()
        older.wait()
        older.stdin.close()


def test_iso_teardown_still_reaps_what_the_iso_started(iso):
    # a stand-in for a cct helper bound to THIS iso (its env names the iso's state dir, its
    # command line reads like `bin/cct _<verb>`): kill_server's bounded walk finds and kills it.
    import subprocess as sp

    tag = f"bin/cct _probe-{os.getpid()}"
    env = {"PATH": os.environ.get("PATH", ""), "DUMMY_STATE_DIR": iso.dummy_state}
    assert iso.dummy_state.startswith(iso.state_dir) and iso.pid_mark is not None
    p = sp.Popen(["sh", "-c", f"sleep 30; : {tag}"], env=env)
    try:
        C.wait_for(lambda: C._proc_pids(re.escape(tag) + "$") == [str(p.pid)], timeout=5, desc="up")
        iso.kill_server()
        assert p.wait(timeout=10) == -9
    finally:
        p.kill()
        p.wait()


# ── the sandbox gate resolves each path once per gate, and afresh in the next gate ───────────
def test_assert_sandboxed_resolves_each_path_once_and_says_what_it_said_before(
    tmp_path, monkeypatch
):
    import types

    bad = {
        "HOME": str(tmp_path),
        "CCT_DIR": "/etc/cct",
        "CCT_ROOT": "/etc/agent",
        "CCT_CLAUDE_DIR": str(tmp_path / "prot" / "claude"),
        "CCT_DASH_FAVS": str(tmp_path / "prot" / "pins.json"),
        "CCT_PROFILE": str(tmp_path / "none"),
        "TMUX_TMPDIR": str(tmp_path / "sandbox" / "tmux"),
    }
    roots = [str(tmp_path / "sandbox"), str(tmp_path / "e2e")]
    protected = {"P:prot": str(tmp_path / "prot"), "P:other": str(tmp_path / "other")}
    asked = []
    real_rp = C._rp
    monkeypatch.setattr(C, "_rp", lambda p: (asked.append(p), real_rp(p))[1])
    memo = C.assert_sandboxed(bad, roots, protected)
    once = list(asked)
    assert len(once) == len(set(once))  # no path resolved twice in one gate
    # the gate without the memo (every comparison resolves both of its paths, as it used to):
    # the same problems in the same order, from the same paths, asked many times over
    del asked[:]
    monkeypatch.setattr(C, "functools", types.SimpleNamespace(cache=lambda fn: fn))
    assert C.assert_sandboxed(bad, roots, protected) == memo
    assert set(asked) == set(once) and len(asked) > 10 * len(once)
    assert any("overlaps protected P:prot" in p for p in memo)
    assert any(p.startswith("CCT_DIR=/etc/cct is outside") for p in memo)


def test_assert_sandboxed_memo_does_not_outlive_one_gate(tmp_path):
    # a link that pointed into the sandbox at one gate and at a protected dir at the next is
    # caught at the next: nothing resolved in one gate is remembered for another.
    for d in ("sandbox/real", "prot"):
        (tmp_path / d).mkdir(parents=True)
    link = tmp_path / "sandbox" / "link"
    link.symlink_to(tmp_path / "sandbox" / "real")
    env = C.base_env(str(tmp_path / "sandbox" / "t001"), "cct-test-memo")
    env["CCT_HANDOFF_ROOT"] = str(link / "handoff")
    roots = [str(tmp_path / "sandbox"), *C.X07.roots]  # base_env's tmux dir is in X07's
    protected = {"P:prot": str(tmp_path / "prot")}
    assert C.assert_sandboxed(env, roots, protected) == []
    link.unlink()
    link.symlink_to(tmp_path / "prot")
    problems = C.assert_sandboxed(env, roots, protected)
    assert len(problems) == 2 and all(p.startswith("CCT_HANDOFF_ROOT=") for p in problems)
    assert "outside every sandbox root" in problems[0] and "overlaps protected" in problems[1]
