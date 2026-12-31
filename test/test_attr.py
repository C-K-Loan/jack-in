"""ATTR section (TEST_SPEC §47) — SND-ATTR-FALLBACK: who a message says it is from.

The defect: self_session_name returned '' for two different reasons — "not inside
tmux" and "could not tell" — and every caller could see only one of them. That let an
AGENT stamp as the literal human (a trust boundary, and across a host boundary the
same value becomes the RMT-11 origin, which is rung 1 on arrival), and it flipped the
three self-lifecycle guards onto their non-self paths.

Two tiers, because the two halves fail differently:
  * UNIT, with a fake pane table, for the VERDICTS — the only way to force a sick
    tmux without breaking every other thing cct needs tmux for;
  * INTEGRATION, in a REAL pane with the tmux env stripped, for the incident shape.
    The 98 iso.run_in call sites across 19 files all fabricate TMUX/TMUX_PANE, so the
    suite was blind to this by construction; these tests establish identity WITHOUT
    the environment or they establish nothing.
"""

import contextlib
import json
import os
import shlex
import subprocess
import types

import pytest
from conftest import CCT_BIN, wait_for

from cct import lifecycle
from cct.config import Config
from cct.errors import CctError
from cct.lifecycle import (
    SELF_BARE,
    SELF_RESOLVED,
    SELF_UNKNOWN,
    agent_runtime_env,
    self_session_id,
)
from cct.messaging import UNKNOWN_AGENT, resolved_sender

FAST_ENV = {
    "CCT_SEND_SETTLE_TIMEOUT": "5",
    "CCT_SEND_TOTAL_TIMEOUT": "8",
    "CCT_SEND_VERIFY_TIMEOUT": "3",
    "CCT_SEND_MAX_ATTEMPTS": "2",
}


# ── unit tier: the verdicts ─────────────────────────────────────────────────
class _FakeTmux:
    """Just enough tmux to drive self_session_id, recording what was asked.

    Recording matters: if _pane_table ever reverts to a RAW ambient `tmux` call it
    stops consulting this fake, the canned table stops applying, and the asserts below
    go red — which is the pin for "identity must be read off the CONFIGURED socket".
    """

    def __init__(self, panes=None, rc=0, stderr="", display=None):
        self.panes, self.rc, self.stderr, self.display = panes or [], rc, stderr, display
        self.calls = []

    def run(self, *args, check=False):
        self.calls.append(args)
        if args[0] == "display-message":
            if self.display is None:
                return types.SimpleNamespace(returncode=1, stdout="", stderr="")
            return types.SimpleNamespace(returncode=0, stdout=self.display + "\n", stderr="")
        # list-panes is the ONLY other call self-identification makes. No guard for a
        # third: it would be dead defence in a helper only these tests drive, and the
        # dead line plus its unreachable branch is what the coverage floor caught.
        if self.rc != 0:
            return types.SimpleNamespace(returncode=self.rc, stdout="", stderr=self.stderr)
        body = "".join(f"{t}|{p}|{s}\n" for t, p, s in self.panes)
        return types.SimpleNamespace(returncode=0, stdout=body, stderr="")

    def trusted_panes(self, name):
        """The server is one cct trusts; what any other gets is the subject of test_idn_32-36."""
        return "\n".join(f"{t}|{p}|{s}" for t, p, s in self.panes if s == name)


def _world(tmux):
    return types.SimpleNamespace(tmux=tmux)


def _cfg(**env):
    """A Config with NO site profile.

    CCT_PROFILE must be pinned to a non-file: ~/.cct/config on this box sets
    CCT_HUMAN=alex and config merges KNOWN profile keys into cfg.env, so a unit test
    that omits it silently inherits the human label and can never observe the
    no-CCT_HUMAN host. (That leak is the §2 finding, reproduced by accident here.)
    """
    return Config.from_env(
        {"CCT_DIR": "/tmp/attr-unit", "CCT_PROFILE": "/nonexistent/attr-unit-profile", **env}
    )


@pytest.fixture(autouse=True)
def _the_account_names_the_human(own):
    """This box: the account's own config says CCT_HUMAN=alex."""
    own(CCT_HUMAN="alex")


@contextlib.contextmanager
def at_a_terminal():
    """Assert from the position of a human at a shell: a CONTROLLING TERMINAL present.

    SND-ORIGIN: the CCT_HUMAN rung now needs THREE pieces of positive evidence — the exhausted pane
    walk these unit tests already construct, a controlling terminal, and no agent-runtime env marker
    (the synthetic _cfg env carries none). A pytest process inside an agent has NO controlling
    terminal, so without this the unit tests below assert the shape of a DETACHED HELPER while
    claiming to describe a human, which is the exact confusion that let 22 bus rows read
    the human's name.
    The predicate itself is exercised for real by test_snd.py's run_as_human path (a pty.fork
    child); patching here keeps these tests about the LADDER's ordering.
    """
    import cct.messaging as _m

    real = _m.has_controlling_tty
    _m.has_controlling_tty = lambda: True
    try:
        yield
    finally:
        _m.has_controlling_tty = real


def test_attr_01_resolved_by_ancestry_without_any_env():
    """Rung 2: identity from the PROCESS TREE, no TMUX var involved anywhere."""
    tm = _FakeTmux(panes=[("/dev/pts/99", os.getpid(), "the-agent")])
    name, verdict = self_session_id(_cfg(), _world(tm))
    assert (name, verdict) == ("the-agent", SELF_RESOLVED)
    assert any(c[0] == "list-panes" for c in tm.calls), "pane table not read via world.tmux"
    # and the attribution ladder uses it rather than any human label
    assert resolved_sender(_cfg(), _world(tm)) == "the-agent"


def test_attr_02_bare_is_positive_evidence_not_absence():
    """Chain walked to exhaustion against a table we READ: genuinely bare -> CCT_HUMAN."""
    tm = _FakeTmux(panes=[])  # enumeration SUCCEEDS and holds no pane of ours
    assert self_session_id(_cfg(), _world(tm)) == ("", SELF_BARE)
    with at_a_terminal():
        assert resolved_sender(_cfg(), _world(tm)) == "alex"
    # and the half this file lacked: the SAME bare verdict without a terminal is NOT the human.
    # The tty is PATCHED False rather than relied on: whether the pytest process itself has a
    # controlling terminal depends on how the runner was launched (it has one under some
    # harness spawns), which made this assert flake by launch shape.
    import cct.messaging as _m

    real = _m.has_controlling_tty
    _m.has_controlling_tty = lambda: False
    try:
        assert resolved_sender(_cfg(), _world(tm)) == UNKNOWN_AGENT
    finally:
        _m.has_controlling_tty = real


def test_attr_03_no_server_is_bare_but_a_sick_tmux_is_unknown():
    """The distinction the whole floor rests on (falsification path F5).

    'no server running' means there ARE no panes -> bare is proven. Any OTHER tmux
    failure proves nothing, and calling it bare would re-create the bug with a
    perfectly intact environment.
    """
    dead = _FakeTmux(rc=1, stderr="no server running on /tmp/tmux-1000/default")
    assert self_session_id(_cfg(), _world(dead)) == ("", SELF_BARE)
    with at_a_terminal():
        assert resolved_sender(_cfg(), _world(dead)) == "alex"

    # a socket that was NEVER created says something else entirely, and it is ALSO bare
    never = _FakeTmux(rc=1, stderr="error connecting to /tmp/s/x (No such file or directory)")
    assert self_session_id(_cfg(), _world(never)) == ("", SELF_BARE)
    with at_a_terminal():
        assert resolved_sender(_cfg(), _world(never)) == "alex"

    sick = _FakeTmux(rc=1, stderr="")  # exit 1, says nothing
    assert self_session_id(_cfg(), _world(sick)) == ("", SELF_UNKNOWN)
    assert resolved_sender(_cfg(), _world(sick)) == UNKNOWN_AGENT


def test_attr_04_cct_human_reservation_holds_under_every_undecidable():
    """THE trust boundary: undecidable must NEVER borrow the human's name."""
    for stderr in (
        "",
        "server exited unexpectedly",
        # SAME prefix as the no-socket case, DIFFERENT errno: a server we cannot reach is
        # undecidable, and must not ride in on the ENOENT recognition.
        "error connecting to /tmp/x (Permission denied)",
    ):
        tm = _FakeTmux(rc=1, stderr=stderr)
        got = resolved_sender(_cfg(), _world(tm))
        assert got == UNKNOWN_AGENT, f"undecidable ({stderr!r}) leaked the human label: {got!r}"


def test_attr_05_bare_path_is_real_on_a_host_without_cct_human(own):
    """CCT_HUMAN is always set by the profile on THIS box — a box fact, not a design
    assumption. Where it is unset, a genuinely bare CLI must still read as one."""
    own()
    tm = _FakeTmux(panes=[])
    with at_a_terminal():
        assert resolved_sender(_cfg(), _world(tm)) == "human-cli"
    # and undecidable still does NOT become the generic human label either
    assert resolved_sender(_cfg(), _world(_FakeTmux(rc=1, stderr=""))) == UNKNOWN_AGENT


def test_attr_06_the_env_rung_labels_a_send_and_never_identifies_self():
    """REVERSED twice. It once asserted that the env rung wins (2026-10-20: `TMUX_PANE=%4` made
    self_session_id return ANOTHER AGENT'S name), then that it answers when ancestry is silent.
    A silent ancestry is the sender's choice as well (a double fork), so the env pane names the
    sender of a message, visibly ENV_ASSERTED, and never the writer of a record.
    """
    # ancestry SILENT: nothing in this pane table is in our tree
    tm = _FakeTmux(display="env-answered", panes=[("/dev/pts/99999", 999999, "not-our-tree")])
    cfg = _cfg(TMUX="/tmp/s,1,0", TMUX_PANE="%1")
    assert self_session_id(cfg, _world(tm)) == ("", SELF_UNKNOWN)
    assert any(c[0] == "list-panes" for c in tm.calls), "ancestry must be CONSULTED, not skipped"
    assert resolved_sender(cfg, _world(tm)) == "env-answered"

    # ancestry ANSWERS and the env disagrees (the forgery shape): refused, naming BOTH
    tm2 = _FakeTmux(display="env-answered", panes=[("/dev/pts/1", os.getpid(), "walked")])
    with pytest.raises(CctError) as e:
        self_session_id(cfg, _world(tm2))
    assert "walked" in str(e.value) and "env-answered" in str(e.value)


def test_attr_07_stale_or_junk_pane_falls_to_the_walk_not_to_the_human():
    """F2/F3/F4: TMUX present, TMUX_PANE stale/junk/empty. display-message fails, and
    the old code read that failure as 'bare' -> the human."""
    for pane in ("%999999", "not-a-pane", ""):
        tm = _FakeTmux(display=None, panes=[("/dev/pts/9", os.getpid(), "walked-to")])
        got = resolved_sender(_cfg(TMUX="/tmp/s,1,0", TMUX_PANE=pane), _world(tm))
        assert got == "walked-to", f"TMUX_PANE={pane!r} resolved to {got!r}"


def test_attr_08_unknown_agent_is_a_reserved_identity():
    """A session spawned onto the label could impersonate the undecidable case."""
    from cct.names import RESERVED_NAMES

    assert UNKNOWN_AGENT in RESERVED_NAMES


# ── integration tier: the incident shape, in a real pane ────────────────────
def _spawn_ready(iso, suffix):
    name = iso.name(suffix)
    iso.run(name, "--detach", check=0)
    iso.wait_ready(name)
    wait_for(lambda: "Renamed to:" in iso.pane_text(name), desc="titler done")
    return name, iso.read_mapping(name)["uuid"]


def _in_real_pane(iso, sess, tmp_path, argv, tag):
    """Run cct from a REAL pane of `sess` with the tmux env stripped — pane -> bash ->
    cct, so a walk must actually walk and an env read must actually fail.

    The pane inherits the tmux SERVER's env, not the caller's, so the sandbox env is
    exported EXPLICITLY; without it cct falls back to REAL fleet paths.
    """
    env_for_pane = {k: v for k, v in iso.env.items() if k not in ("TMUX", "TMUX_PANE")}
    env_for_pane.update(FAST_ENV)
    exports = "\n".join(f"export {k}={shlex.quote(v)}" for k, v in env_for_pane.items())
    log = f"{iso.agent_root}/{tag}.log"
    script = tmp_path / f"{tag}.sh"
    script.write_text(
        "#!/bin/bash\nunset TMUX TMUX_PANE\n"
        f"{exports}\n"
        f"{shlex.quote(CCT_BIN)} {' '.join(shlex.quote(a) for a in argv)} "
        f"> {shlex.quote(log)} 2>&1\n"
        f"echo rc=$? >> {shlex.quote(log)}\n"
        f"touch {iso.agent_root}/{tag}.done\n"
    )
    script.chmod(0o755)
    # iso.tmux carries the sandbox env (incl. TMUX_TMPDIR); a raw tmux call finds the
    # wrong tmux dir and silently does nothing at all.
    r = iso.tmux("split-window", "-d", "-t", f"={sess}:", "bash", str(script))
    assert r.returncode == 0, f"split-window failed: {r.stderr}"
    return log, f"{iso.agent_root}/{tag}.done"


@pytest.mark.integration
def test_attr_09_agent_with_real_ancestry_never_stamps_as_the_human(iso, tmp_path):
    """THE INCIDENT. Real pane ancestry, no TMUX env, CCT_HUMAN armed via PROFILE."""
    target, _ = _spawn_ready(iso, "tgt")
    sender, _ = _spawn_ready(iso, "sndr")
    prof = tmp_path / "prof"
    prof.write_text("CCT_HUMAN=alex\n")

    def stamp(payload):
        recs = [json.loads(x) for x in iso.bus_lines() if '"kind": "send"' in x]
        hits = [r for r in recs if r.get("text", "").endswith(payload)]
        assert hits, f"no bus record for {payload!r}"
        return hits[-1]["from"]

    # POSITIVE CONTROL: the amplifier must be ARMED, or the real assert below can pass
    # because CCT_HUMAN never arrived — a false green this test actually hit once.
    # SND-ORIGIN: the control has to be a HUMAN-SHAPED send, i.e. at a controlling terminal. A plain
    # iso.run() is now indistinguishable from the detached helper this unit exists to catch, so it
    # stamps unknown-agent and the control refuses — which is the control working, not breaking.
    iso.run_as_human(
        "send",
        target,
        "control msg",
        env=FAST_ENV,
        check=0,
        timeout=45,
        human="alex",
    )
    assert stamp("control msg") == "alex", "amplifier not armed — the test would be vacuous"

    log, done = _in_real_pane(
        iso,
        sender,
        tmp_path,
        ["send", target, "ancestry msg"],
        "attr09",
    )
    wait_for(
        lambda: os.path.exists(done),
        desc="inner send finished",
        timeout=60,
        diag=lambda: open(log).read() if os.path.exists(log) else "(no inner log)",
    )
    got = stamp("ancestry msg")
    assert got == sender, (
        f"TRUST BOUNDARY: agent with real pane ancestry stamped {got!r}, expected {sender!r}"
    )


@pytest.mark.integration
def test_attr_10_self_restart_survives_a_stripped_env(iso, tmp_path):
    """The invisible half. With the false-empty, restart took the NON-self path and
    kill-waited its own pane: measured before the fix, the session did not come back
    and cct never wrote a byte."""
    sess, _ = _spawn_ready(iso, "rst")
    assert sess in iso.live_sessions()
    log, done = _in_real_pane(iso, sess, tmp_path, ["restart", sess], "attr10")
    wait_for(
        lambda: os.path.exists(done),
        desc="inner restart returned",
        timeout=60,
        diag=lambda: open(log).read() if os.path.exists(log) else "(no inner log)",
    )
    wait_for(
        lambda: sess in iso.live_sessions(),
        desc=f"{sess} back after self-restart",
        timeout=45,
        diag=lambda: open(log).read() if os.path.exists(log) else "(no inner log)",
    )


def _tmux_shim(dirpath, fail_arg):
    """A real-tmux PASSTHROUGH that fails on one exact argument (mirrors test_snd).

    This is how a SICK tmux is forced without breaking every other thing cct needs
    tmux for: only the pane enumeration fails, and it fails with a message that is NOT
    'no server running' — so the walk is undecidable rather than proven-bare.
    """
    import shutil

    real = shutil.which("tmux")
    assert real, "no real tmux on PATH to passthrough to"
    os.makedirs(dirpath, exist_ok=True)
    shim = os.path.join(dirpath, "tmux")
    with open(shim, "w") as fh:
        fh.write(
            "#!/bin/sh\n"
            f'case " $* " in *" {fail_arg} "*)\n'
            f'  echo "shim: refusing {fail_arg}" >&2; exit 1;;\n'
            "esac\n"
            f'exec {real} "$@"\n'
        )
    os.chmod(shim, 0o755)
    return dirpath


@pytest.mark.integration
def test_attr_11_undecidable_stamps_unknown_agent_end_to_end(iso, tmp_path):
    """Falsification path F5, through the REAL send path: env perfect, tmux merely
    sick. The old ladder read that failure as bare and handed over the human's name."""
    target, uuid = _spawn_ready(iso, "utgt")
    prof = tmp_path / "prof"
    prof.write_text("CCT_HUMAN=alex\n")
    shim = _tmux_shim(str(tmp_path / "shim"), "list-panes")
    iso.run(
        "send",
        target,
        "sick tmux msg",
        env={**FAST_ENV, "CCT_PROFILE": str(prof), "PATH": shim + os.pathsep + os.environ["PATH"]},
        check=0,
        timeout=45,
    )
    wait_for(
        lambda: any(
            x["text"] == f"[from {UNKNOWN_AGENT}] sick tmux msg" for x in iso.dummy_received(uuid)
        ),
        desc=f"[from {UNKNOWN_AGENT}] in the pane",
        diag=lambda: repr([x["text"] for x in iso.dummy_received(uuid)]),
    )
    assert not any(x["text"] == "[from alex] sick tmux msg" for x in iso.dummy_received(uuid)), (
        "a sick tmux handed the sender the human's name"
    )


@pytest.mark.integration
def test_attr_12_undecidable_is_not_laundered_across_a_host_boundary(iso, tmp_path):
    """The escalation. The cross-host ORIGIN is built from the SAME ladder, and origin
    is rung 1 on arrival — so a false human label stops being a local guess and becomes
    an authoritative, charset-validated, propagating claim."""
    prof = tmp_path / "prof"
    prof.write_text("CCT_HUMAN=alex\n")
    shim = _tmux_shim(str(tmp_path / "shim"), "list-panes")
    env = {
        "CCT_SSH": iso.ssh_recorder(per_arg={"--version": (0, "cct 1.1.0\n")}),
        "CCT_HOST": "mac",
        "CCT_PROFILE": str(prof),
        "PATH": shim + os.pathsep + os.environ["PATH"],
    }
    iso.run("send", "somehost:agent", "hi", env=env, check=0)
    remote_cmd = iso.ssh_argv_lines()[-1][-1]
    assert f"--from {UNKNOWN_AGENT}@mac" in remote_cmd, remote_cmd
    assert "--from alex@mac" not in remote_cmd, "the human label crossed a host boundary"


def test_attr_13_tty_rung_resolves_when_no_ancestor_is_a_pane_pid(monkeypatch):
    """The SECOND matcher, pinned ALONE and DETERMINISTICALLY.

    pane_pid covers the ordinary chain, so this branch would ride for free unless it is
    exercised where pane_pid CANNOT match: an orphaned descendant of a pane keeps the
    controlling tty long after its parent chain has been reparented away.

    The chain is synthesised rather than read off the real ancestry: a headless runner
    has no controlling tty anywhere above pytest, so a host-derived version SKIPPED on
    one host — and a skipped test kills no mutation arm. That is exactly how attr-08 came
    back SURVIVED from the gate while passing on the dev box.
    """
    from cct import lifecycle

    me = os.getpid()
    # ps reports ttys WITHOUT the /dev/ prefix; the walk adds it back.
    # SND-ORIGIN: the rung now carries a PRECONDITION — the matching ancestor must share the pane's
    # session id, because a tty match is a match on a RECYCLED pty name. So this case supplies the
    # sids it is entitled to: ancestor and pane in one session. Without them the verdict is UNKNOWN,
    # which is the guard working, not this test breaking.
    monkeypatch.setattr(lifecycle, "_ps_parents", lambda: {me: (1, "pts/42")})
    monkeypatch.setattr(lifecycle, "_ps_sids", lambda: {me: "s1", 999999: "s1"})
    tm = _FakeTmux(panes=[("/dev/pts/42", 999999, "tty-resolved")])  # pane_pid absent
    assert lifecycle.self_session_id(_cfg(), _world(tm)) == ("tty-resolved", SELF_RESOLVED)

    # and an already-absolute tty from ps is not double-prefixed
    monkeypatch.setattr(lifecycle, "_ps_parents", lambda: {me: (1, "/dev/pts/43")})
    monkeypatch.setattr(lifecycle, "_ps_sids", lambda: {me: "s1", 999999: "s1"})
    tm2 = _FakeTmux(panes=[("/dev/pts/43", 999999, "abs-tty")])
    assert lifecycle.self_session_id(_cfg(), _world(tm2)) == ("abs-tty", SELF_RESOLVED)


def test_attr_14_an_unwalkable_process_table_is_unknown_never_bare(monkeypatch):
    """A walk that could not RUN is not evidence of bareness — the same distinction
    one level down from the tmux one."""
    from cct import lifecycle

    monkeypatch.setattr(lifecycle, "_ps_parents", dict)
    tm = _FakeTmux(panes=[])
    assert lifecycle.self_session_id(_cfg(), _world(tm)) == ("", SELF_UNKNOWN)
    assert resolved_sender(_cfg(), _world(tm)) == UNKNOWN_AGENT


@pytest.mark.integration
def test_attr_15_self_restart_under_an_undecidable_identity_uses_the_relauncher(iso, tmp_path):
    """The guards' floor. Undecidable takes the SELF path because the detached
    relauncher is a superset — correct whether or not it is our own pane — while the
    direct path, run against ourselves, kills the pane we are running in."""
    sess, _ = _spawn_ready(iso, "urst")
    launches = len(iso.dummy_launches())
    shim = _tmux_shim(str(tmp_path / "shim"), "list-panes")
    r = iso.run(
        "restart",
        sess,
        env={"PATH": shim + os.pathsep + os.environ["PATH"]},
        check=0,
        timeout=45,
    )
    assert "UNVERIFIABLE self" in r.stderr, r.stderr
    # the DETACHED relauncher is what restarts it: wait for the engine's NEW launch, not for the
    # session name (it is live the whole time, so that returned at once, the iso teardown killed
    # the server, and the relauncher then started a fresh tmux server nobody ever killed: two
    # `cct-test-*` orphans found, 5 and 10 days old)
    wait_for(lambda: len(iso.dummy_launches()) > launches, desc=f"{sess} relaunched", timeout=45)
    wait_for(lambda: sess in iso.live_sessions(), desc=f"{sess} back", timeout=45)


@pytest.mark.integration
def test_attr_16_switch_refuses_rather_than_guessing_an_undecidable_self(iso, tmp_path):
    """switch is the ONE guard with no safe default — though not because the orderings
    are symmetric. SELF ordering is a NEAR-superset (right in three quadrants, wrong only
    when it is actually non-self AND the respawn fails); NON-SELF ordering is wrong across
    a whole quadrant, since the respawn replaces the writer before the write. We refuse
    anyway: the near-superset's failure mode is a SILENT stale label, this is one operator
    command rather than a fleet-wide path, and retrying from the session's own pane is
    free. Clarity beats a rare silent corruption."""
    iso.setup_account("b")  # or the refusal below is indistinguishable from 'no such account'
    sess, _ = _spawn_ready(iso, "uswi")
    shim = _tmux_shim(str(tmp_path / "shim"), "list-panes")
    r = iso.run(
        "switch",
        sess,
        "b",
        env={"PATH": shim + os.pathsep + os.environ["PATH"]},
        timeout=45,
    )
    assert r.returncode == 3, f"rc={r.returncode}\n{r.stdout}\n{r.stderr}"
    assert "cannot determine whether" in r.stderr, r.stderr
    assert sess in iso.live_sessions(), "refusal must not disturb the session"


@pytest.mark.integration
def test_attr_17_self_kill_under_an_undecidable_identity_uses_the_executor(iso, tmp_path):
    """KILL-03's floor, same superset argument as restart."""
    sess, _ = _spawn_ready(iso, "ukil")
    shim = _tmux_shim(str(tmp_path / "shim"), "list-panes")
    r = iso.run(
        "kill",
        sess,
        env={"PATH": shim + os.pathsep + os.environ["PATH"]},
        check=0,
        timeout=45,
    )
    assert "UNVERIFIABLE self" in r.stderr, r.stderr
    wait_for(lambda: sess not in iso.live_sessions(), desc=f"{sess} gone", timeout=45)


# ── the walk's defensive edges ──────────────────────────────────────────────
# Every one of these is a shape the real world hands you: `ps` refusing to run, a
# header row, a kernel thread with no tty, a pane whose id is not a number. The walk
# must degrade to a VERDICT on each of them and never to a guess, so they are pinned
# as behaviour rather than left as "defensive code".
def _ps_returning(monkeypatch, stdout="", rc=0, raises=None):
    from cct import lifecycle

    def fake_run(*_a, **_kw):
        if raises is not None:
            raise raises
        return subprocess.CompletedProcess(_a[0] if _a else [], rc, stdout=stdout, stderr="")

    monkeypatch.setattr(lifecycle.subprocess, "run", fake_run)


def test_attr_18_ps_that_cannot_run_yields_no_table(monkeypatch):
    """No ps binary, or a ps that fails: {} — which the caller reads as UNKNOWN."""
    from cct import lifecycle

    _ps_returning(monkeypatch, raises=OSError("no ps"))
    assert lifecycle._ps_parents() == {}
    _ps_returning(monkeypatch, raises=subprocess.TimeoutExpired("ps", 10))
    assert lifecycle._ps_parents() == {}
    _ps_returning(monkeypatch, rc=1, stdout="whatever")
    assert lifecycle._ps_parents() == {}


def test_attr_19_malformed_ps_rows_are_skipped_not_fatal(monkeypatch):
    """A header line, a short row, a non-numeric pid: skip the row, keep the walk.

    Aborting on the first odd line would turn a cosmetic ps difference on some host
    into a fleet-wide identity outage.
    """
    from cct import lifecycle

    _ps_returning(
        monkeypatch,
        stdout=(
            "  PID  PPID TT\n"  # a header: non-numeric -> ValueError
            "orphan\n"  # one field only -> too short
            "  101   100 pts/1\n"  # the one good row
            "  bad   100 pts/2\n"  # non-numeric pid
        ),
    )
    assert lifecycle._ps_parents() == {101: (100, "pts/1")}


def test_attr_20_malformed_pane_rows_are_skipped_and_a_blank_tty_is_not_indexed():
    """tmux can hand back a pane with no tty (a pane whose process has exited), and a
    blank key in the tty index would match every ancestor that also has none."""
    from cct import lifecycle

    class _Raw:
        def run(self, *args, check=False):
            return subprocess.CompletedProcess(
                args,
                0,
                stdout=(
                    "/dev/pts/1|11|good\n"
                    "not-three-fields\n"  # dropped
                    "|12|blank-tty\n"  # indexed by pid only
                    "/dev/pts/3|notanum|bad-pid\n"  # dropped from by_pid
                ),
                stderr="",
            )

    by_tty, by_pid, err = lifecycle._pane_table(_world(_Raw()))
    assert err == ""
    # SND-ORIGIN changed this shape and the change is strictly safer. by_tty now carries the pane
    # PID beside the session, because the sid guard cannot check a tty against anything without
    # knowing which process owns it — so a row whose PID does not parse is dropped from by_tty too,
    # not only from by_pid. An unverifiable tty entry could never resolve (the guard would return
    # UNKNOWN), and indexing it would STOP the climb at an unusable match instead of letting the
    # walk continue to a higher ancestor that can answer.
    assert by_tty == {"/dev/pts/1": ("good", 11)}
    assert by_pid == {11: "good", 12: "blank-tty"}
    assert "" not in by_tty, "a blank tty must never become a matchable key"


def test_attr_21_an_ancestor_without_a_tty_is_stepped_over(monkeypatch):
    """The walk must keep CLIMBING past every ancestor that does not answer.

    Two ways an ancestor fails to answer, and both must continue rather than conclude:
    a real controlling tty that belongs to no pane (a login shell), and no tty at all
    (kernel threads and daemons report '?' or '-'). Treating either as the end of the
    chain would report BARE for a process that is plainly inside a pane.
    """
    from cct import lifecycle

    me = os.getpid()
    # three shapes in one climb: a REAL tty that belongs to no pane (a login shell on
    # tty2 is the everyday case), a ttyless ancestor, and finally the pane's own tty.
    monkeypatch.setattr(
        lifecycle,
        "_ps_parents",
        lambda: {me: (400, "pts/99"), 400: (500, "?"), 500: (600, "-"), 600: (1, "pts/7")},
    )
    # SND-ORIGIN: the climb still has to REACH the pane's tty, and the rung now also requires the
    # matching ancestor to share the pane's session. The point here is the CLIMB, so the sids are
    # supplied and agree; the guard's own cases are 24-27.
    # pid 600 is the ancestor that carries the pane's tty, so IT is the one the guard compares
    # against the pane process (999999) — not `me`, which is the trap cases 24-27 pin.
    monkeypatch.setattr(lifecycle, "_ps_sids", lambda: {me: "caller", 600: "s9", 999999: "s9"})
    tm = _FakeTmux(panes=[("/dev/pts/7", 999999, "reached-past-the-ttyless")])
    assert lifecycle.self_session_id(_cfg(), _world(tm)) == (
        "reached-past-the-ttyless",
        SELF_RESOLVED,
    )


@pytest.mark.integration
def test_attr_22_detached_executors_never_consult_identity(iso, monkeypatch):
    """The idiom this unit RETIRES, pinned as a fact rather than left as a comment.

    `_kill-exec` and `_relaunch` are spawned with TMUX/TMUX_PANE popped, and the reason
    is that a relauncher must be able to `new-session` — tmux refuses to nest. What
    popping USED to also confer, by accident, was anonymity: self_session_name read the
    env, the env was gone, so the executor could not recognise itself. The ancestry walk
    ends that, because a detached child is still a descendant of the pane.

    That would matter enormously if either executor re-entered its guarded function: an
    executor that recognised itself as SELF would spawn another executor, forever. They
    do not — `kill_exec` and `relaunch` are separate bodies that call the primitives
    directly — and this asserts it structurally, so a later refactor that routes one of
    them back through `kill()` or `restart()` fails HERE with a clear reason instead of
    fork-bombing the fleet.
    """
    from cct import lifecycle
    from cct.resolve import World

    # A spy, not a raise. A `raise` here is unreachable whenever the test PASSES, which
    # is a dead line by construction — and it would abort inside the executor with a
    # TypeError-shaped mess instead of the sentence that explains the danger.
    consulted: list[tuple[object, ...]] = []

    def _spy(*a, **_kw):
        consulted.append(a)
        return "", lifecycle.SELF_UNKNOWN

    sess, _ = _spawn_ready(iso, "dtx")
    monkeypatch.setattr(lifecycle, "self_session_id", _spy)

    # POSITIVE CONTROL: the spy really is what the module resolves now. Without this,
    # `assert not consulted` passes just as happily when the patch targeted a name
    # nothing calls — the assertion would be satisfied by the patch being WRONG, which
    # is the same vacuity this file has already caught twice.
    assert lifecycle.self_session_id(iso.cfg, None) == ("", lifecycle.SELF_UNKNOWN)
    assert consulted, "the spy is not installed — the assertion below would be vacuous"
    consulted.clear()

    # the relaunch body: real logic, stubbed heavy ends
    calls = []
    monkeypatch.setattr(lifecycle, "_kill_and_wait", lambda *_a, **_k: True)
    monkeypatch.setattr(lifecycle, "prepare_session", lambda *a, **k: lambda: calls.append(a) or {})
    assert lifecycle.relaunch(iso.cfg, World(iso.cfg), sess) == 0
    assert calls, "relaunch did not reach create_session"

    # the kill-exec body: real, against the live session
    assert lifecycle.kill_exec(iso.cfg, World(iso.cfg), sess) == 0
    wait_for(lambda: sess not in iso.live_sessions(), desc=f"{sess} killed by the executor")

    assert not consulted, (
        f"a detached executor consulted self-identification {len(consulted)}x — it must "
        f"not, or recognising itself as SELF would spawn another executor without end"
    )


def test_attr_23_the_agent_marker_predicate_including_the_token_trap():
    """SND-ORIGIN's env-marker half, with the one name that must NOT count.

    The coverage leg caught that this predicate's TRUE path had no test at all: every other case in
    this file passes a synthetic env carrying no markers, so `agent_runtime_env` was only ever
    exercised returning False. I had checked these by hand while building and never pinned them,
    which is the gap between "measured" and "guarded".

    THE TRAP IS THE POINT: CLAUDE_CODE_OAUTH_TOKEN is present in CODEX panes too, inherited from the
    spawn environment, so it is useless as a claude marker and must not make this predicate true.
    Measured by reading env KEY NAMES (never values) from live codex panes on this fleet.
    """
    assert agent_runtime_env({"CLAUDECODE": "1"})
    assert agent_runtime_env({"CLAUDE_CODE_ENTRYPOINT": "cli"})
    assert agent_runtime_env({"CODEX_MANAGED_BY_NPM": "true"})
    assert agent_runtime_env({"AGY_SESSION": "x"})  # prefix form, UNMEASURED engine
    assert not agent_runtime_env({"CLAUDE_CODE_OAUTH_TOKEN": "sk-not-a-marker"})  # the trap
    assert not agent_runtime_env({})
    assert not agent_runtime_env({"CLAUDECODE": ""})  # set-but-empty is not a marker
    assert not agent_runtime_env({"AGY_SESSION": ""})  # same for the prefix form


# SND-ORIGIN sid guard. These three drive the TTY RUNG, which the real process tree on this box
# never
# reaches: measured, resolution happens at the by_pid rung at hop 3 with and without TMUX,
# because the
# pane process IS an ancestor. So the rung is exercised with a synthetic parents/sids pair — the
# only
# way to reach it deterministically — and the shapes are the ones measured live.
_PANE_PID, _ANC, _SHARED_SID = 900001, 777001, "555"


def _sid_world(monkeypatch, *, pane_pid, pane_sid, anc_sid=_SHARED_SID, anc_tty="pts/77"):
    """A tree whose only tty-bearing ancestor is `_ANC`, with the pane NOT among the ancestors.

    pane_pid deliberately absent from the ancestor chain: that is what forces the walk past the
    by_pid rung and into the tty rung. The caller gets its OWN session id, because the harness makes
    an agent's shell a session leader — measured here, my shell's sid differs from its pane's.
    """
    me = os.getpid()
    monkeypatch.setattr(lifecycle, "_ps_parents", lambda: {me: (_ANC, "?"), _ANC: (1, anc_tty)})
    monkeypatch.setattr(
        lifecycle, "_ps_sids", lambda: {me: "caller-own-session", _ANC: anc_sid, pane_pid: pane_sid}
    )
    return _world(_FakeTmux(panes=[("/dev/" + anc_tty, pane_pid, "the-pane")]))


def test_attr_24_the_sid_guard_compares_the_matching_ancestor_not_the_caller(monkeypatch):
    """THE WHOLE GUARD, and the trap I nearly built instead.

    A tty match is a match on a pty NAME and ptys are RECYCLED, so the rung could resolve to
    whichever
    session owns that number now — demonstrated before the guard as ('some-other-agent',
    'resolved'),
    a confident WRONG answer and the mirror of the bug this ladder prevents.

    The sids compared are THE MATCHING ANCESTOR's and THE PANE's. Comparing THE CALLER's instead
    looks
    equivalent and is not: an agent's shell is a session leader, so its sid differs from its pane's,
    and the guard would reject a legitimate deep descendant. That is the version I would have
    written
    from my first reading of my own measurement, and the arm for it must die here.
    """
    w = _sid_world(monkeypatch, pane_pid=_PANE_PID, pane_sid=_SHARED_SID)
    assert lifecycle._self_by_ancestry(w) == ("the-pane", SELF_RESOLVED)


def test_attr_25_a_recycled_pty_is_undecidable_not_resolved(monkeypatch):
    """The hazard itself: same tty name, DIFFERENT session -> UNKNOWN, never a name, never bare.

    Not bare either, which is the other half: bare would reach the CCT_HUMAN rung and claim to
    be the
    human, which is the original defect wearing a different hat.
    """
    w = _sid_world(monkeypatch, pane_pid=_PANE_PID, pane_sid="a-different-session")
    assert lifecycle._self_by_ancestry(w) == ("", SELF_UNKNOWN)


def test_attr_26_a_setsid_child_never_reaches_the_tty_rung(monkeypatch):
    """(b) in the ruling, and it is why the guard costs nothing for detached helpers.

    setsid gives the child a new session AND drops its controlling terminal, so there is no tty to
    match and the rung is unreachable. The walk exhausts instead, which is the BARE verdict the
    three-part CCT_HUMAN rule then judges on its own evidence.
    """
    w = _sid_world(monkeypatch, pane_pid=_PANE_PID, pane_sid=_SHARED_SID, anc_tty="?")
    assert lifecycle._self_by_ancestry(w) == ("", SELF_BARE)


def test_attr_27_an_unknown_verdict_still_leaves_send_routable(monkeypatch):
    """THIS UNIT'S OWN PROMISE, pinned: a guard that creates an outage is not an improvement.

    An undecidable self-identification must still produce a usable bus identity. UNKNOWN_AGENT is
    low-trust and routable; a refusal here would manufacture a messaging outage with an unbounded
    blast radius, which is the trade the ladder's own docstring refuses to make.
    """
    w = _sid_world(monkeypatch, pane_pid=_PANE_PID, pane_sid="a-different-session")
    assert resolved_sender(_cfg(), w) == UNKNOWN_AGENT


def test_attr_28_an_uncorroborated_origin_is_undecidable_not_a_name(monkeypatch):
    """THE RULING REVERSED ITSELF ON MEASURED EVIDENCE, and both halves are pinned here.

    This case USED to assert the opposite — that `CCT_SEND_ORIGIN` alone answers for a session
    with no pane of its own (e2d8537's "one ladder for every verb"). Prod measurement killed that:
    a shared engine daemon freezes its first caller's origin and outlives it, so the value names a
    GHOST as readily as the caller, and there is no corroboration the pane rung does not already
    provide. So for a WRITE verb the origin is no longer a rung at all; it only turns BARE into
    UNDECIDABLE at the floor.

    WHY UNDECIDABLE AND NOT BARE: "bare" claims POSITIVE evidence of no tmux ancestry, which would
    feed `resolved_sender`'s human rung and make kill/restart skip the detached executor. A process
    holding an origin it cannot prove has evidence of the opposite.
    """
    monkeypatch.setattr(lifecycle, "_ps_parents", lambda: {os.getpid(): (1, "?")})
    w = _world(_FakeTmux(panes=[]))  # no pane anywhere: ancestry can only say bare
    cfg = _cfg(CCT_SEND_ORIGIN="cct-architect")
    assert lifecycle.self_session_id(cfg, w) == ("", SELF_UNKNOWN)
    assert lifecycle.self_session_name(cfg, w) == ""
    # WITHOUT the origin the same shape is positively BARE, and the two must not be conflated
    assert lifecycle.self_session_id(_cfg(), w) == ("", SELF_BARE)
    # ruling (ii): SEND still labels from the origin, because a wrong answer there is a mislabel
    # rather than a write into another agent's record
    assert resolved_sender(cfg, w) == "cct-architect"


def test_attr_29_a_relay_origin_is_not_self(monkeypatch):
    """`name@host` says who a forwarded message is FROM, not which session is running HERE.

    Taking it as identity would make agent-status on a relay hop write the status of a session on
    another machine. `send` still accepts the @ form, because for the BUS the question really is
    "who is this from" — the two questions differ and only one of them is answered by this ladder.
    """
    monkeypatch.setattr(lifecycle, "_ps_parents", lambda: {os.getpid(): (1, "?")})
    w = _world(_FakeTmux(panes=[]))
    assert lifecycle.self_session_id(_cfg(CCT_SEND_ORIGIN="mac-deputy@mac"), w) == ("", SELF_BARE)
    # the BUS keeps honouring it, so the relay contract is untouched
    assert resolved_sender(_cfg(), w, origin="mac-deputy@mac") == "mac-deputy@mac"


def test_attr_30_a_malformed_origin_falls_through_it_does_not_raise(monkeypatch):
    """The deliberate split between the two consumers of an origin.

    `resolved_sender` REFUSES a malformed origin: a bus identity is load-bearing and a guess there
    propagates as the RMT-11 origin. Self-identification must NOT refuse, because the cost is an
    agent unable to set its status at all over a stray environment variable — so a bad value is
    simply not an answer, and the structural rungs get their turn.
    """
    monkeypatch.setattr(lifecycle, "_ps_parents", lambda: {os.getpid(): (1, "pts/5")})
    w = _world(_FakeTmux(panes=[("/dev/pts/5", 4242, "real-session")]))
    monkeypatch.setattr(lifecycle, "_ps_sids", lambda: {os.getpid(): "s", 4242: "s"})
    bad = _cfg(CCT_SEND_ORIGIN="Evil;$(x)")
    assert lifecycle.self_session_id(bad, w) == ("real-session", SELF_RESOLVED)
    with pytest.raises(CctError, match="invalid send origin"):
        resolved_sender(bad, w, origin="Evil;$(x)")


def test_attr_31_two_claims_that_disagree_are_still_two_claims(monkeypatch):
    """With the process tree silent, neither the env pane nor the origin says who writes."""
    w = _world(_FakeTmux(display="from-the-pane", panes=[]))
    cfg = _cfg(TMUX="/tmp/s,1,0", TMUX_PANE="%1", CCT_SEND_ORIGIN="from-the-origin")
    assert lifecycle.self_session_id(cfg, w) == ("", SELF_UNKNOWN)


def test_attr_32_the_sid_table_degrades_exactly_like_the_parent_table(monkeypatch):
    """`_ps_sids` has the same three failure shapes as `_ps_parents` (ATTR-18/19), and the same
    answer to all of them: {} — which the sid guard reads as UNKNOWN and refuses on, never as
    "the ids match".

    PINNED LATE, AND THAT IS THE FINDING: the guard's own cases (ATTR-24..27) monkeypatch this
    helper, so its BODY ran in no test at all. The sid-guard and ladder commits were verified
    with lint, format, mypy, pragma and the two named test files — not with the coverage leg —
    so 16 uncovered statements rode along until the first full `make check` of the unit. A
    subset of the legs cannot report on a leg it did not run.
    """
    from cct import lifecycle

    _ps_returning(monkeypatch, raises=OSError("no ps"))
    assert lifecycle._ps_sids() == {}
    _ps_returning(monkeypatch, raises=subprocess.TimeoutExpired("ps", 10))
    assert lifecycle._ps_sids() == {}
    _ps_returning(monkeypatch, rc=1, stdout="whatever")
    assert lifecycle._ps_sids() == {}
    _ps_returning(
        monkeypatch,
        stdout=(
            "  PID  SESS\n"  # header: non-numeric pid -> skipped
            "lonely\n"  # one field -> too short
            "  101  4242\n"  # the good row
            "  bad  4243\n"  # non-numeric pid -> skipped
        ),
    )
    assert lifecycle._ps_sids() == {101: "4242"}


def test_attr_33_a_frozen_origin_naming_a_live_session_still_refuses_a_write_verb(monkeypatch):
    """THE UNIT'S REASON TO EXIST (cct-architect: "that test is the unit's reason to exist").

    THE EXACT PROD SHAPE, measured 2026-10-11: codex app-server daemon pid 846619 (0.162.1,
    started 05:03:22, itself a replacement for the 0.160.1 daemon in the original report) carried
    `CCT_SEND_ORIGIN=alpha-manager` and that spawn's stale `TMUX_PANE=%8`. Two facts make this the
    case that kills the obvious fixes:

      * alpha-manager was LIVE — session $13, pane %13 — so "does the claimed session exist?"
        answers YES and still hands a codex worker another agent's identity. Liveness is
        necessary and NEVER sufficient.
      * `%8` was dead, and `tmux display-message -p -t %8 '#{session_name}'` answers rc 0 with
        EMPTY STDOUT rather than a non-zero code, which is why the pane rung tests the OUTPUT.

    The ghost's pane is in the table here, because the ghost IS live; it is simply not OUR pane.
    """
    monkeypatch.setattr(lifecycle, "_ps_parents", lambda: {os.getpid(): (1, "?")})
    ghost_pane = [("/dev/pts/6", 4242, "alpha-manager")]
    w = _world(_FakeTmux(panes=ghost_pane, display=""))  # rc 0, EMPTY stdout: the dead %8
    cfg = _cfg(
        CCT_SEND_ORIGIN="alpha-manager", TMUX="/tmp/tmux-1000/default,252269,8", TMUX_PANE="%8"
    )
    assert lifecycle.self_session_id(cfg, w) == ("", SELF_UNKNOWN)
    assert lifecycle.self_session_name(cfg, w) == ""
    # the pane rung was CONSULTED and declined on its output, not skipped
    assert any(c[0] == "display-message" for c in w.tmux.calls), w.tmux.calls
    # ruling (ii): the same environment may still LABEL a send
    assert resolved_sender(cfg, w) == "alpha-manager"


def test_attr_34_the_write_refusal_names_the_uncorroborated_origin(monkeypatch, iso):
    """A codex worker must not be told "not inside a tmux session": it IS, and it can send.

    Two different failures shared one message before. This one names the claimed value and the
    per-call way out, which is the difference between a dead end and a one-flag fix.
    """
    from cct import status

    monkeypatch.setattr(lifecycle, "_ps_parents", lambda: {os.getpid(): (1, "?")})
    w = _world(_FakeTmux(panes=[]))
    cfg = Config.from_env(
        {**iso.env, "CCT_SEND_ORIGIN": "alpha-manager", "TMUX": "", "TMUX_PANE": ""}
    )
    with pytest.raises(CctError) as e:
        status.agent_status(cfg, w, "working", "writing as the ghost")
    msg = str(e.value)
    assert "alpha-manager" in msg and "nothing corroborates it" in msg and "--name" in msg
    assert e.value.exit_code == 1
    # and the ordinary no-identity case keeps the ordinary message
    bare = Config.from_env({**iso.env, "TMUX": "", "TMUX_PANE": ""})
    with pytest.raises(CctError) as e2:
        status.agent_status(bare, w, "working")
    assert "not inside a tmux session" in str(e2.value)


def test_attr_35_a_degenerate_sid_table_is_undecidable_not_resolved(monkeypatch):
    """THE GUARD WAS INERT ON macOS, and the whole fix is that `0` is not an identity.

    REVIEWER-MEASURED on the mac: `ps -e -o pid=,sess=` exits 0 and answers **0 for every row**
    (768/768). The table is therefore readable, both lookups succeed, and `mine == theirs` is
    trivially true for ANY pair - so the undecidable path never fired and the recycled-pty guard
    did nothing at all on that host while passing every test on linux.

    `mine != "0"` is enough on its own because `mine == theirs` carries it to the other side. On
    linux it changes nothing for the reachable population: measured on this box, 268 of 862 ps rows
    carry sess 0 and every one is a kernel thread (kworker), which has no controlling tty, cannot
    appear in a user ancestry walk, and cannot own a tmux pane.
    """
    # the mac shape: the ancestor AND the pane both report the degenerate session
    w = _sid_world(monkeypatch, pane_pid=_PANE_PID, pane_sid="0", anc_sid="0")
    assert lifecycle._self_by_ancestry(w) == ("", SELF_UNKNOWN)
    # and the real-sid case still resolves, so the fix is not a blanket refusal
    w2 = _sid_world(monkeypatch, pane_pid=_PANE_PID, pane_sid=_SHARED_SID)
    assert lifecycle._self_by_ancestry(w2) == ("the-pane", SELF_RESOLVED)


# ── the human gate's /proc primitives (P1 2026-12-21) ──────────────────────────
# The gate (modelswitch._human_gate) derives its verdict from the caller's /proc parent
# chain: a chain holding a tmux server is an agent-pane caller; a chain walked to init
# with no server is the bare human. These pin the three kernel reads it relies on; the
# tmux one runs against a THROWAWAY server in a sandboxed TMUX_TMPDIR (never a real socket)
# or a fake tmux binary — the real fleet is never touched.
def test_attr_36_proc_comm_reads_the_kernel_name():
    """A live pid's comm from /proc; a vanished pid reads as '' (never a guess)."""
    from cct.lifecycle import _proc_comm

    live = open(f"/proc/{os.getpid()}/comm").read().strip()
    assert _proc_comm(os.getpid()) == live and live
    assert _proc_comm(2**30) == ""  # not running: no /proc entry, ps answers rc != 0


def test_attr_37_the_servers_socket_comes_from_its_own_fds(tmp_path):
    """tmux_server_socket: the socket a server SERVES, read from its file descriptors
    matched against /proc/net/unix — kernel state, never the environment."""
    import subprocess

    from cct.lifecycle import tmux_server_socket

    env = {"PATH": "/usr/bin:/bin", "TMUX_TMPDIR": str(tmp_path), "HOME": str(tmp_path)}
    subprocess.run(["tmux", "new-session", "-d", "-s", "attr", "sleep", "30"], env=env, check=True)
    sock = os.path.join(tmp_path, f"tmux-{os.getuid()}", "default")
    r = subprocess.run(
        ["tmux", "-S", sock, "display-message", "-p", "#{pid}"],
        capture_output=True,
        text=True,
        env=env,
    )
    server_pid = int(r.stdout.strip())
    assert tmux_server_socket(server_pid) == sock
    subprocess.run(["tmux", "-S", sock, "kill-server"], env=env)
    assert tmux_server_socket(os.getpid()) == ""  # a non-server process owns no named socket


def _fake_tmux(tmp_path, body="", rc=0, stderr="", slow_s=""):
    """A fake tmux BINARY: logs its argv, answers one canned list-panes."""
    binp, argv_log = tmp_path / "tmux", tmp_path / "argv"
    binp.write_text(
        "#!/bin/sh\n"
        f'echo "$@" >> {argv_log}\n'
        + (f"sleep {slow_s}\n" if slow_s else "")
        + (f'cat <<"X"\n{body}\nX\n' if not rc else "")
        + (f'echo "{stderr}" >&2\n' if stderr else "")
        + f"exit {rc}\n"
    )
    binp.chmod(0o755)
    return str(binp), str(argv_log)


def _socket_cfg(binp, **env):
    return Config.from_env(
        {
            "CCT_DIR": "/tmp/attr-unit",
            "CCT_PROFILE": "/nonexistent/attr-unit-profile",
            "PATH": "/usr/bin:/bin",
            "CCT_TMUX_BIN": binp,
            **env,
        }
    )


def test_attr_38_the_gate_reads_only_the_ancestry_derived_socket(tmp_path):
    """The one tmux call the gate makes is `-S <the server's socket>`; neither the configured
    socket nor any env-derived one can ride in its place."""
    from cct.lifecycle import pane_table_on

    binp, argv_log = _fake_tmux(tmp_path, body="/dev/pts/9|31|member-a")
    cfg = _socket_cfg(binp, CCT_TMUX_SOCKET="forged-socket", TMUX="/forged,1,0,1")
    by_tty, by_pid, err = pane_table_on(cfg, "/tmp/tmux-1000/prod")
    assert err == ""
    assert by_tty == {"/dev/pts/9": ("member-a", 31)} and by_pid == {31: "member-a"}
    argv = open(argv_log).read()
    assert "-S /tmp/tmux-1000/prod" in argv and "list-panes" in argv
    assert "-L" not in argv and "forged-socket" not in argv, "the configured socket must not ride"


def test_attr_39_malformed_rows_are_skipped_and_a_dead_server_is_an_error(tmp_path):
    """Same row contract as _pane_table (bad rows skipped, a blank tty indexed by pid
    only); and the read is FAIL-CLOSED: every failure shape is an err, never bareness."""
    from cct.lifecycle import pane_table_on

    binp, _ = _fake_tmux(tmp_path, body="/dev/pts/9|31|good\n|32|blank\nbad\n")
    by_tty, by_pid, err = pane_table_on(_socket_cfg(binp), "/tmp/x")
    assert err == ""
    assert by_tty == {"/dev/pts/9": ("good", 31)} and by_pid == {31: "good", 32: "blank"}
    binp, _ = _fake_tmux(tmp_path, rc=1, stderr="no server running on /tmp/x")
    assert pane_table_on(_socket_cfg(binp), "/tmp/x")[2] == "no server running on /tmp/x"
    binp, _ = _fake_tmux(tmp_path, rc=1)
    assert pane_table_on(_socket_cfg(binp), "/tmp/x")[2] == "tmux exited 1"


def test_attr_40_a_missing_tmux_a_wedged_server_and_a_dead_socket_are_errors(tmp_path):
    """No binary, a non-executable one, a server past CCT_TMUX_TIMEOUT, a socket that is
    not there: all refusals — a socket that did not answer never proves anything."""
    from cct.lifecycle import pane_table_on

    assert "tmux not found" in pane_table_on(_socket_cfg("/nonexistent/tmux"), "/tmp/x")[2]
    binp, _ = _fake_tmux(tmp_path)
    os.chmod(binp, 0o644)  # present but not executable
    assert "tmux failed" in pane_table_on(_socket_cfg(binp), "/tmp/x")[2]
    binp, _ = _fake_tmux(tmp_path, slow_s="3")
    cfg = _socket_cfg(binp, CCT_TMUX_TIMEOUT="0.3")
    assert "no answer within" in pane_table_on(cfg, "/tmp/x")[2]


def test_attr_41_proc_comm_error_arms_never_guess():
    """The comm read's failure arms: a ps that cannot run answers '' (an unreadable comm is
    no evidence, never a guess), and an empty /proc comm falls through to the ps rung
    rather than being returned as the process's name."""
    import builtins

    from cct import lifecycle
    from cct.lifecycle import _proc_comm

    vanishing = 2**30  # no /proc entry: the /proc arm already failed, ps must answer
    with pytest.MonkeyPatch.context() as mp:

        def _boom(*a, **kw):
            raise OSError("ps gone")

        mp.setattr(lifecycle.subprocess, "run", _boom)
        assert _proc_comm(vanishing) == ""  # both rungs failed: no name, never a guess

    # an EMPTY /proc comm is no name either: it must fall through to ps, not be returned
    real_open = builtins.open

    class _EmptyComm:
        def read(self):
            return ""

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def _open_empty(path, *a, **kw):
        return _EmptyComm() if path.endswith("/comm") else real_open(path, *a, **kw)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(builtins, "open", _open_empty)
        assert _proc_comm(os.getpid()) != "", "an empty comm is no name: ps must get its turn"


def test_attr_42_the_servers_socket_error_arms_answer_empty(tmp_path):
    """tmux_server_socket's failure arms: an unreadable /proc/net/unix and a table whose rows
    match no fd inode both answer '' — never a guessed socket."""
    import builtins
    import socket as sk

    from cct.lifecycle import tmux_server_socket

    srv = sk.socket(sk.AF_UNIX)
    srv.bind(str(tmp_path / "s"))  # a named unix socket fd of OURS: the inode set is non-empty
    try:
        real_open = builtins.open

        def _no_unix(path, *a, **kw):
            if path == "/proc/net/unix":
                raise OSError("hidden")
            return real_open(path, *a, **kw)

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(builtins, "open", _no_unix)
            assert tmux_server_socket(os.getpid()) == ""
            assert open("/proc/self/comm").read()  # the wrapper hides ONLY /proc/net/unix

        class _Rows:
            def read(self):
                return (
                    "Num RefCount Protocol Flags Type St Inode Path\n"
                    "0 00000002 00000000 00010000 0001 01 999999 /unrelated\n"
                )

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def _wrong_rows(path, *a, **kw):
            return _Rows() if path == "/proc/net/unix" else real_open(path, *a, **kw)

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(builtins, "open", _wrong_rows)
            assert tmux_server_socket(os.getpid()) == ""
    finally:
        srv.close()


def test_attr_43_is_tmux_server_comm_matches_the_two_server_spellings_only():
    """The gate's server match: the Linux title ('tmux: server') and the macOS executable name
    ('tmux', where ps cannot show a title) — and nothing that merely starts with 'tmux'."""
    from cct.lifecycle import is_tmux_server_comm

    assert is_tmux_server_comm("tmux: server")
    assert is_tmux_server_comm("tmux: server-extra")
    assert is_tmux_server_comm("tmux")
    assert not is_tmux_server_comm("tmuxfoo")
    assert not is_tmux_server_comm("tmux attach")
    assert not is_tmux_server_comm("")
