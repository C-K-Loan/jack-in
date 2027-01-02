"""HB section — heartbeat (TEST_SPEC §11). HB-06 (security) is the marquee."""

import json
import os
import time

import pytest
from conftest import wait_for

pytestmark = pytest.mark.integration

# Heartbeat IDENTITY values (hb_token). Named constants rather than inline literals: the
# linter's credential heuristic flags a literal passed as token=/hb_token= (S106), and these
# are session identity strings, not secrets — the same reason the seed helper takes `ident=`.
ID_OURS = "ours:5:gg"
ID_THEIRS = "theirs:1:aa"
ID_SURVIVOR = "ours:1:bb"

BEAT_ENV = {
    "CCT_SEND_THROTTLE": "0",
    "CCT_SEND_SETTLE_TIMEOUT": "6",
    "CCT_SEND_TOTAL_TIMEOUT": "9",
    "CCT_SEND_VERIFY_TIMEOUT": "2",
    "CCT_SEND_TRANSPORT": "scrape",
}


def spawn(iso, suffix, **env):
    name = iso.name(suffix)
    iso.run(name, "--detach", "--new", env=env or None, check=0)
    iso.wait_ready(name)
    wait_for(lambda: "Renamed to:" in iso.pane_text(name), desc="titler")
    return name, iso.read_mapping(name)["uuid"]


def hb_state(iso, name):
    return os.path.join(iso.cct_dir, "heartbeats", name + ".json")


def orphan_marker(iso, name):
    """The UNMANAGED marker — in a SUBDIR, out of the enumerated .json namespace (HB-18)."""
    return os.path.join(iso.cfg.hb_dir, "orphans", name + ".json")


def _orphan_records(iso, name):
    """Orphan records for <name>, found by CONTENT anywhere under hb_dir (HB-19).

    Path-blind on purpose: HB-19 pins that the record SURVIVES the sweep, so it must be able
    to find a record that a revert has MISPLACED — otherwise the survival assert reddens on
    "never written there" instead of on "the sweep ate it".
    """
    found = []
    for root, _dirs, files in os.walk(iso.cfg.hb_dir):
        for f in files:
            try:
                with open(os.path.join(root, f)) as fh:
                    rec = json.load(fh)
            except (OSError, ValueError):
                continue  # .tok files and friends are not JSON — not records
            if isinstance(rec, dict) and rec.get("reason") == "identity-undecidable":
                if rec.get("name") == name:  # scoped: never another test's record
                    found.append(os.path.join(root, f))
    return found


def beats(iso, uuid):
    return [x["text"] for x in iso.dummy_received(uuid) if "[heartbeat]" in x["text"]]


# ── HB-04 / HB-06 — pure [U] ────────────────────────────────────────────────
def test_hb_04_duration_parse():
    from cct.errors import CctError
    from cct.heartbeat import parse_dur

    assert parse_dur("30s") == 30
    assert parse_dur("5m") == 300
    assert parse_dur("2h") == 7200
    assert parse_dur("45") == 45
    for bad in ("abc", "", "-5", "5x", "1.5m", "s"):
        with pytest.raises(CctError, match="bad interval/duration"):
            parse_dur(bad)


def test_hb_04_interval_duration_bounds(iso):
    name, _ = spawn(iso, "hbbounds")
    # interval < 1
    r = iso.run_in(name, "heartbeat", "msg", "0s", "10s")
    assert r.returncode != 0
    # duration < interval
    r2 = iso.run_in(name, "heartbeat", "msg", "10s", "5s")
    assert r2.returncode != 0


def test_hb_06_security_message_never_evaluated(iso):
    canary = "/tmp/PWNED_HB_TEST"
    # seed then remove any stale canary (unconditional — the payload must never recreate it)
    open(canary, "w").close()
    os.unlink(canary)
    name, uuid = spawn(iso, "hbsec")
    payload = f"'; $(touch {canary}); echo `whoami` ${{HOME}}"
    r = iso.run_in(name, "heartbeat", payload, "1s", "4s", env=BEAT_ENV, check=0)
    wait_for(lambda: beats(iso, uuid), timeout=6, desc="a beat")
    time.sleep(1)
    assert not os.path.exists(canary)  # NEVER shell-evaluated
    assert beats(iso, uuid)[0] == f"[heartbeat] {payload}"  # literal delivery


# ── HB-01 / HB-08 — beats + prefix + throttle ───────────────────────────────
def test_hb_01_beats_arrive_and_expire(iso):
    name, uuid = spawn(iso, "hbbeat")
    # each beat is a real verified send and takes seconds on a loaded host: count them under a
    # duration that cannot run out meanwhile, then expire a short replacement
    iso.run_in(name, "heartbeat", "ping", "1s", "600s", env=BEAT_ENV, check=0)
    assert os.path.isfile(hb_state(iso, name))
    wait_for(lambda: len(beats(iso, uuid)) >= 2, timeout=60, desc="2 beats")
    iso.run_in(name, "heartbeat", "ping", "1s", "2s", env=BEAT_ENV, check=0)

    # after duration expires, the loop leaves a TOMBSTONE (HB-STATUS part 3): the
    # state file PERSISTS with expired_at (so 'expired' is distinguishable from
    # 'never armed'), instead of vanishing silently. The file is always present +
    # valid (atomic rename), so a bare read suffices.
    def _tombstoned():
        return bool(json.load(open(hb_state(iso, name))).get("expired_at"))

    wait_for(_tombstoned, timeout=60, desc="tombstone left at expiry")


def test_hb_08_beats_go_through_send_with_prefix(iso):
    name, uuid = spawn(iso, "hbprefix")
    iso.run_in(name, "heartbeat", "reminder text", "1s", "3s", env=BEAT_ENV, check=0)
    wait_for(lambda: beats(iso, uuid), timeout=8, desc="beat")
    assert beats(iso, uuid)[0] == "[heartbeat] reminder text"

    # The send bus record lands ONLY after the verify loop (SND-19) — strictly LATER than
    # the dummy injection we waited on above — so wait for it explicitly instead of reading
    # the bus the instant the beat is observable pane-side (class-b determinism, §0).
    def hb_send_recs():
        return [
            json.loads(l) for l in iso.bus_lines() if '"kind": "send"' in l and "heartbeat" in l
        ]

    wait_for(hb_send_recs, timeout=8, desc="heartbeat send bus record")
    assert hb_send_recs()[0]["text"] == "[heartbeat] reminder text"


# ── HB-02 / HB-03 — stop / list / replace ───────────────────────────────────
def test_hb_02_stop_and_list(iso):
    name, uuid = spawn(iso, "hbstop")
    iso.run_in(name, "heartbeat", "tick", "1s", "60s", env=BEAT_ENV, check=0)
    st = hb_state(iso, name)
    assert os.path.isfile(st)
    lst = iso.run("heartbeat", "--list", check=0)
    assert name in lst.stdout and "live" in lst.stdout
    iso.run_in(name, "heartbeat", "--stop", check=0)
    assert not os.path.isfile(st)  # pid killed + state removed
    # a stale (dead-pid) state shows as stale in --list
    with open(st, "w") as fh:
        json.dump(
            {
                "pid": 2_000_000_000,
                "message": "x",
                "interval_s": 1,
                "duration_s": 60,
                "started_at": int(time.time()),
            },
            fh,
        )
    lst2 = iso.run("heartbeat", "--list", check=0)
    assert "stale" in lst2.stdout


def test_hb_03_second_replaces_first(iso):
    name, uuid = spawn(iso, "hbreplace")
    iso.run_in(name, "heartbeat", "first", "1s", "60s", env=BEAT_ENV, check=0)
    pid1 = json.load(open(hb_state(iso, name)))["pid"]
    iso.run_in(name, "heartbeat", "second", "1s", "60s", env=BEAT_ENV, check=0)
    pid2 = json.load(open(hb_state(iso, name)))["pid"]
    assert pid2 != pid1
    # The old loop pid is dead (ESRCH) — the replacement beat killed it. The 0.5 s STAYS and is
    # deliberately not a wait_for: the predecessor is already dead before it begins (reviewer,
    # 20 trials, 0.0 ms median / 0.1 ms max, never a zombie), so polling here would only mask
    # the shape that DID red this case — a predecessor that was never signalled at all because
    # the row recorded a pid cct could not yet attribute (HB-20). Two bits on failure settle
    # which preimage it was, the nam_10 pattern.
    time.sleep(0.5)
    alive, tok1 = True, os.path.join(iso.cfg.hb_dir, f"{pid1}.tok")
    try:
        os.kill(pid1, 0)
    except OSError:
        alive = False
    assert not alive, (
        f"predecessor pid {pid1} survived the replacement.\n"
        f"  {pid1}.tok exists: {os.path.exists(tok1)} "
        f"(absent => it never armed, so the replacement could not attribute it: preimage B)\n"
        f"  row now: {json.load(open(hb_state(iso, name)))}"
    )
    iso.run_in(name, "heartbeat", "--stop")


# ── HB-05 — loop survives the caller's death ────────────────────────────────
def test_hb_05_loop_survives_caller_death(iso):
    name, uuid = spawn(iso, "hbsurvive")
    # iso.run_in returns once the `cct heartbeat` CALLER has exited; if the
    # detached loop dies with it, no beats arrive.
    iso.run_in(name, "heartbeat", "outlive", "1s", "4s", env=BEAT_ENV, check=0)
    wait_for(lambda: beats(iso, uuid), timeout=8, desc="beats after caller exited")


# ── HB-07 — _hb-status countdown ────────────────────────────────────────────
def test_hb_07_hb_status(iso):
    name, uuid = spawn(iso, "hbstatus")
    iso.run_in(name, "heartbeat", "tick", "1s", "600s", env=BEAT_ENV, check=0)
    r = iso.run("_hb-status", name, check=0)
    assert "♥" in r.stdout  # live countdown shown
    # stale/absent -> nothing
    iso.run_in(name, "heartbeat", "--stop")
    r2 = iso.run("_hb-status", name, check=0)
    assert r2.stdout.strip() == ""
    r3 = iso.run("_hb-status", iso.name("nobody"), check=0)
    assert r3.stdout.strip() == ""


# ── HB-STATUS (USER via architect): status cmd + REMAINING + tombstone + sweep ──
def _write_hb(iso, name, **fields):
    """Seed a raw heartbeat state file (bypasses cct, like write_mapping)."""
    os.makedirs(os.path.dirname(hb_state(iso, name)), exist_ok=True)
    with open(hb_state(iso, name), "w") as fh:
        json.dump(fields, fh)


def test_hb_09_status_exit_codes(iso):
    """HB-STATUS part 1: `cct heartbeat status <name>` — rc 0 live / 1 stale / 1
    expired (distinct text) / 2 none, each with its STATE line."""
    now = int(time.time())
    live, stale, exp = iso.name("hb-live"), iso.name("hb-stale"), iso.name("hb-exp")
    _write_hb(
        iso, live, pid=os.getpid(), message="m", interval_s=60, duration_s=3600, started_at=now - 10
    )
    _write_hb(
        iso,
        stale,
        pid=2_000_000_000,
        message="m",
        interval_s=30,
        duration_s=600,
        started_at=now - 10,
    )
    _write_hb(
        iso,
        exp,
        message="m",
        interval_s=30,
        duration_s=600,
        started_at=now - 1000,
        expired_at=now - 100,
    )
    rl = iso.run("heartbeat", "status", live)
    assert rl.returncode == 0 and "next beat in" in rl.stdout and "remaining" in rl.stdout
    rs = iso.run("heartbeat", "status", stale)
    assert rs.returncode == 1 and "STALE" in rs.stdout
    re_ = iso.run("heartbeat", "status", exp)
    assert re_.returncode == 1 and "EXPIRED" in re_.stdout  # distinct from stale + from none
    rn = iso.run("heartbeat", "status", iso.name("hb-none"))
    assert rn.returncode == 2 and "never armed" in rn.stdout


def test_hb_10_list_remaining_and_expired(iso):
    """HB-STATUS part 2/3: `--list` gains a REMAINING column; an expired row shows
    as a tombstone (remaining=expired), a live row shows time-left."""
    now = int(time.time())
    _write_hb(
        iso,
        iso.name("hb-l"),
        pid=os.getpid(),
        message="m",
        interval_s=60,
        duration_s=3600,
        started_at=now - 10,
    )
    _write_hb(
        iso,
        iso.name("hb-e"),
        message="m",
        interval_s=30,
        duration_s=600,
        started_at=now - 1000,
        expired_at=now - 100,
    )
    out = iso.run("heartbeat", "--list", check=0).stdout
    assert "remaining=" in out and "●live" in out
    assert "remaining=expired" in out  # tombstone labeled, not vanished


def test_hb_11_stop_leaves_every_other_row(iso):
    """`--stop` by one session clears (archives) its own row only; outside a session it refuses."""
    now = int(time.time())
    mine, _uuid = spawn(iso, "hbmine")
    other, tomb = iso.name("hb-orphan"), iso.name("hb-tomb")
    dead = {"pid": 2_000_000_000, "message": "m", "interval_s": 30, "duration_s": 600}
    _write_hb(iso, mine, started_at=now - 10, **dead)
    _write_hb(iso, other, started_at=now - 10, **dead)
    _write_hb(iso, tomb, message="m", interval_s=30, duration_s=600, expired_at=now - 100)
    assert iso.run("heartbeat", "--stop", check=None).returncode != 0  # nobody's session
    assert os.path.isfile(hb_state(iso, other)) and os.path.isfile(hb_state(iso, mine))
    iso.run_in(mine, "heartbeat", "--stop", check=0)
    assert not os.path.isfile(hb_state(iso, mine))
    assert os.path.isfile(hb_state(iso, other)) and os.path.isfile(hb_state(iso, tomb))
    (kept,) = os.listdir(os.path.join(iso.cfg.hb_dir, "archive"))
    assert kept.startswith(f"{mine}-{now - 10}-")


def test_hb_12_status_arms_in_process(iso):
    """HB-STATUS coverage (in-process, deterministic): newer-schema skip in
    _classify/status/list, _write_tombstone with no prior file, _fmt_ts(0), a
    live row with duration/interval 0 (expires 'never', nxt 0), status with no
    self-target, and --stop outside a session."""
    import io

    from cct import heartbeat as hb
    from cct.errors import CctError
    from cct.resolve import World

    world = World(iso.cfg)
    assert hb._fmt_ts(0) == "?"
    # newer-schema state -> _classify 'newer'; status rc1; --list skips (no crash)
    _write_hb(iso, iso.name("hb-new"), schema=99, pid=os.getpid(), interval_s=1, duration_s=9)
    assert hb._classify(iso.cfg, iso.name("hb-new"))[0] == "newer"
    assert hb.status_report(iso.cfg, world, iso.name("hb-new"), out=io.StringIO()) == 1
    hb.list_all(iso.cfg, world, out=io.StringIO())  # newer row skipped, no raise
    # OWNERSHIP (HBI): a tombstone may only overwrite the writer's OWN row, so with NO prior
    # row there is nothing of ours to retire and NOTHING is minted. This assertion is the
    # INVERSE of what it asserted before 2026-10-11, and the inversion is the point: minting a
    # row from nothing is the same clobber class as stamping over a successor's row — the shape
    # a beater hits after its own row was wrongly cleared (HB-20).
    ghost = iso.name("hb-ghost")
    hb._write_tombstone(iso.cfg, ghost, pid=os.getpid(), token=ID_OURS)
    assert not os.path.exists(hb_state(iso, ghost))
    _write_hb(iso, ghost, pid=os.getpid(), hb_token=ID_OURS, interval_s=1, duration_s=9)
    hb._write_tombstone(iso.cfg, ghost, pid=os.getpid(), token=ID_OURS)  # its OWN row
    assert json.load(open(hb_state(iso, ghost))).get("expired_at")
    # live row with duration_s=0 / interval_s=0 -> 'never' + nxt 0 arms
    _write_hb(
        iso,
        iso.name("hb-zero"),
        pid=os.getpid(),
        message="m",
        interval_s=0,
        duration_s=0,
        started_at=int(time.time()),
    )
    buf = io.StringIO()
    assert hb.status_report(iso.cfg, world, iso.name("hb-zero"), out=buf) == 0
    assert "expires never" in buf.getvalue()
    # no self-target (not in tmux) + no <name> -> usage
    with pytest.raises(CctError, match="heartbeat status: not inside tmux"):
        hb.status_report(iso.cfg, world, None)
    # --stop outside a session -> usage (there is no own row to stop)
    with pytest.raises(CctError, match=r"heartbeat --stop: not inside tmux"):
        hb.stop(iso.cfg, world)


# ── HB-12: an identity-REFUSED kill must never erase the evidence ────────────
def _seed_pre_m1a_state(iso, name, pid, ident=None):
    """A state row shaped like a PRE-M1a beater: a pid and NO identity token.

    ``ident`` opts into an M1a-era row instead — the DECIDABLE shape, where an identity
    failure disproves our beater at that pid rather than leaving it unknown.
    """
    row = {
        "pid": pid,
        "message": "pre-m1a",
        "interval_s": 60,
        "duration_s": 3600,
        "started_at": int(time.time()),
    }
    if ident is not None:
        row["hb_token"] = ident
    with open(hb_state(iso, name), "w") as fh:
        json.dump(row, fh)


def _write_tok(iso, pid, content):
    """Plant ``{hb_dir}/<pid>.tok`` — the fleet-SHARED, pid-keyed identity namespace."""
    os.makedirs(iso.cfg.hb_dir, exist_ok=True)
    path = os.path.join(iso.cfg.hb_dir, f"{pid}.tok")
    with open(path, "w") as fh:
        fh.write(content)
    return path


def test_hb_12_unprovable_loop_is_not_wiped_and_stop_reports_failure(iso):
    """THE BUG: `--stop` on a pre-M1a loop refused the kill (correct) but wiped the row
    anyway and reported success — a live beater with ZERO trace, and an operator told it
    was gone. A state whose owner cannot be proven dead is the one state never to wipe.

    Ambiguity is the point: a live pid with no matching token is EITHER a pre-M1a beater
    of ours OR a foreign process the OS recycled that pid onto (what M1a spares). We can
    tell neither, so we neither signal it nor pretend it is handled.
    FIX-REVERT: unlink the state unconditionally again -> RED on all three asserts.
    """
    import subprocess as sp

    name, _uuid = spawn(iso, "hborph")
    victim = sp.Popen(["sleep", "300"])  # a LIVE pid that is provably not our beater
    try:
        _seed_pre_m1a_state(iso, name, victim.pid)
        r = iso.run_in(name, "heartbeat", "--stop", check=3)  # EXIT_FAILED: it did NOT stop

        assert victim.poll() is None  # NOT killed — the identity guard held
        out = r.stdout + r.stderr
        assert "could NOT stop" in out and str(victim.pid) in out  # honest, and actionable
        assert "stopped on" not in out  # the old lie is gone
        assert os.path.isfile(hb_state(iso, name))  # row PRESERVED — the evidence survives
        orphan = orphan_marker(iso, name)
        assert os.path.isfile(orphan)  # and it is recorded where a tool can find it
        rec = json.load(open(orphan))
        assert rec["pid"] == victim.pid and rec["reason"] == "identity-undecidable"
    finally:
        victim.kill()
        victim.wait(timeout=5)


def test_hb_13_start_over_an_unprovable_loop_warns_but_never_wedges(iso):
    """start() must PROCEED, loudly — not refuse.

    Refusing would wedge heartbeats forever behind a stale row pointing at a recycled
    foreign pid, which is strictly worse than a visible double-beat. So: warn, record,
    and start. The operator gets the pid and the remedy.
    FIX-REVERT: drop the UNMANAGED arm in start() -> the warning vanishes -> RED.
    """
    import subprocess as sp

    name, _uuid = spawn(iso, "hborph2")
    victim = sp.Popen(["sleep", "300"])
    try:
        _seed_pre_m1a_state(iso, name, victim.pid)
        r = iso.run_in(name, "heartbeat", "beat on", "1s", "60s", env=BEAT_ENV, check=0)
        assert victim.poll() is None  # still not killed
        out = r.stdout + r.stderr
        assert "WARNING" in out and str(victim.pid) in out  # names the pid...
        assert f"ps -p {victim.pid}" in out  # ...and tells them to IDENTIFY it first
        # ...and never instructs the kill. cct cannot attribute this pid — it may be an
        # unrelated process the OS recycled it onto — so "kill <pid>" would be cct telling
        # a human to kill a stranger on its word. FIX-REVERT: restore that advice -> RED.
        assert f"kill {victim.pid}" not in out
        assert os.path.isfile(orphan_marker(iso, name))
        # rc 0, NOT 3: start() proceeded, so the row now belongs to the NEW beater, whose
        # identity IS provable — stopping it genuinely succeeds. (I first wrote check=3 here
        # and it failed on the host: an unmanaged START does not make the next STOP unmanaged.)
        iso.run_in(name, "heartbeat", "--stop", check=0)
        assert os.path.isfile(orphan_marker(iso, name))  # the marker OUTLIVES that stop
    finally:
        victim.kill()
        victim.wait(timeout=5)


def test_hb_14_a_dead_pid_row_is_still_cleared(iso):
    """The other arm END-TO-END: nothing of ours is running, so the row IS cleared, rc 0,
    and NO orphan marker is written (the marker is for unprovable-LIVE pids only).

    ⚠ WHAT THIS DOES NOT PIN: `stop()` sweeps stale rows BEFORE it looks for a live one,
    and a dead-pid row classifies as stale — so the sweep clears it and `stop()` returns
    via "no active heartbeat" WITHOUT ever calling `_kill_existing`. This asserts the
    user-visible outcome, not that function's clearing arm. HB-16 pins that, through
    `start()`, which takes no such shortcut. (Said plainly because the earlier wording
    here claimed to distinguish the fix from "never unlink anything" — it cannot.)
    """
    name, _uuid = spawn(iso, "hbdead")
    _seed_pre_m1a_state(iso, name, 2_000_000_000)  # a pid that cannot exist
    iso.run_in(name, "heartbeat", "--stop", check=0)  # rc 0: it really is stopped
    assert not os.path.isfile(hb_state(iso, name))  # cleared
    assert not os.path.isfile(orphan_marker(iso, name))


def test_hb_15_an_undecidable_pid_never_loses_its_tok_file(iso):
    """The .tok namespace is FLEET-SHARED and keyed by PID — so the GC must fire only on a
    file we can PROVE is ours.

    ``{hb_dir}/<pid>.tok`` belongs to whichever beater currently HAS that pid. If our row
    records pid P and the OS recycled P onto ANOTHER session's live beater, deleting "our"
    tok deletes THEIR live identity file — after which their own `--stop` can no longer
    prove identity, so their beater goes UNMANAGED and cct can never kill it. That is this
    very unit's bug, committed one session over: destroying the evidence of a process we
    cannot prove is ours.

    Branch coverage does NOT see this: HB-12/13 take the guard's False arm and HB-16 its
    True arm, and neither asserts the file's fate. Coverage is not falsification.
    FIX-REVERT: make the GC unconditional (`_tok_is_ours` -> True) -> RED here and in
    HB-17, and GREEN everywhere else, which is exactly why these pins have to exist.
    """
    import subprocess as sp

    name, _uuid = spawn(iso, "hbtok")
    victim = sp.Popen(["sleep", "300"])  # the foreign process the pid was recycled onto
    try:
        _seed_pre_m1a_state(iso, name, victim.pid)  # no hb_token -> UNDECIDABLE
        foreign = _write_tok(iso, victim.pid, "another-sessions-token")  # THEIR identity
        iso.run_in(name, "heartbeat", "--stop", check=3)  # UNMANAGED -> it did NOT stop
        assert os.path.isfile(foreign)  # their live identity file survives our stop
        with open(foreign) as fh:
            assert fh.read() == "another-sessions-token"  # untouched, not deleted+rewritten
    finally:
        victim.kill()
        victim.wait(timeout=5)


def test_hb_16_our_own_crash_orphaned_tok_is_still_gc_d(iso):
    """The GC's TRUE arm, exercised through the path that actually reaches it.

    A tok whose CONTENT is our recorded token is ours whether or not its writer still
    lives — that stale leftover is exactly what the GC exists to clear, so a recycled pid
    can never later match it. Without this, HB-15/17 would be satisfied by never GC'ing a
    tok at all, re-leaking the file M1a's GC was added to remove: an over-correction is
    still a regression.

    Via `start()`, which calls `_kill_existing` directly — `stop()` sweeps stale rows
    BEFORE it looks for a live one, so a dead-pid row never reaches it (see HB-14).
    FIX-REVERT: delete the tok unlink -> the orphaned .tok survives -> RED.
    """
    name, _uuid = spawn(iso, "hbtokgc")
    dead = 2_000_000_000  # a pid that cannot exist -> our beater is provably gone
    _seed_pre_m1a_state(iso, name, dead, ident="ours:1:abc")
    tok = _write_tok(iso, dead, "ours:1:abc")  # OUR token -> provably ours to delete
    try:
        iso.run_in(name, "heartbeat", "beat on", "1s", "60s", env=BEAT_ENV, check=0)
        assert not os.path.isfile(tok)  # our own crash-orphaned identity file is GC'd
    finally:
        iso.run_in(name, "heartbeat", "--stop", check=0)


def test_hb_17_a_disproved_identity_clears_the_row_and_spares_their_tok(iso):
    """THE REGRESSION THIS UNIT NEARLY SHIPPED: an identity failure is not an unknown.

    An M1a-era row carries hb_token, and its beater self-registers {hb_dir}/<pid>.tok and
    HOLDS an flock on it for life. So when such a row's identity check fails, that is a
    positive DISPROOF — our beater is not the process at that pid; it died and the pid was
    recycled. The row is therefore safely clearable and `--stop` genuinely succeeded.

    My first cut called every identity failure UNMANAGED, which would have: preserved a
    clearable row forever, marked a non-orphan, returned EXIT_FAILED for a stop that DID
    stop, and told an operator to kill a stranger's pid. A pre-existing M1a test
    (test_cov_hb.py::test_kill_existing_spares_foreign_pid_clears_state_and_gcs_tok) went
    RED on it — the suite caught my over-generalisation, which is what it is for.
    FIX-REVERT: drop `and _identity_undecidable(st)` -> rc 3 instead of 0 and the row
    survives -> RED here (and in that M1a test).
    """
    import subprocess as sp

    name, _uuid = spawn(iso, "hbdisproved")
    victim = sp.Popen(["sleep", "300"])  # the stranger the pid was recycled onto
    try:
        _seed_pre_m1a_state(iso, name, victim.pid, ident="ours:2:xyz")  # DECIDABLE row
        theirs = _write_tok(iso, victim.pid, "someone-elses:9:zzz")  # content MISMATCH
        r = iso.run_in(name, "heartbeat", "--stop", check=0)  # rc 0 — it really did stop
        assert victim.poll() is None  # the stranger is never signalled
        assert not os.path.isfile(hb_state(iso, name))  # our row IS cleared (disproved)
        assert not os.path.isfile(orphan_marker(iso, name))
        assert os.path.isfile(theirs)  # ...and THEIR tok is not ours to delete
        with open(theirs) as fh:
            assert fh.read() == "someone-elses:9:zzz"
        assert "could NOT stop" not in (r.stdout + r.stderr)  # no false failure report
    finally:
        victim.kill()
        victim.wait(timeout=5)


def test_hb_18_the_orphan_marker_is_not_a_heartbeat_row(iso):
    """The marker must OUTLIVE the row — so it cannot live in the row namespace.

    hb_dir is enumerated as listdir + .endswith(".json") by BOTH the `--list` view and
    the `--stop` path. The first cut wrote
    `{hb_dir}/<name>.orphan.json`, a sibling — so it read as a heartbeat named
    "<name>.orphan": a phantom row in --list, and, once the recorded pid finally exited,
    "stale" — which the sweep DELETES. The evidence would have been destroyed at exactly
    the moment an operator went looking for it, by the very command they would run.
    FIX-REVERT: put the marker back beside the rows -> the phantom appears in --list -> RED.

    ⚠ ASSERT ORDER IS LOAD-BEARING (reviewer condition): the PHANTOM assert comes FIRST. With
    the path assert first, a sibling-marker revert reddened on "no file at orphans/<name>.json"
    — true, but it demonstrated the path contract and never reached the phantom, so the
    phantom itself was argued rather than falsified. Phantom-first, the same revert REDs on
    the thing the placement actually exists to prevent.
    """
    import subprocess as sp

    name, _uuid = spawn(iso, "hborphns")
    victim = sp.Popen(["sleep", "300"])
    try:
        _seed_pre_m1a_state(iso, name, victim.pid)
        iso.run_in(name, "heartbeat", "--stop", check=3)  # UNMANAGED -> marker written
        # FIRST: it is not a heartbeat row (the harm), THEN: it is where we promised (the fix)
        assert f"{name}.orphan" not in iso.run("heartbeat", "--list", check=0).stdout
        assert os.path.isfile(orphan_marker(iso, name))
    finally:
        victim.kill()
        victim.wait(timeout=5)


def test_hb_19_the_orphan_record_survives_the_stop_that_follows(iso):
    """The record must outlive the ROW — including the sweep that clears the row.

    Once the unattributable pid finally exits, the preserved row IS stale and `--stop` sweeps
    it. That is correct and desirable. What must NOT happen is the sweep taking the orphan
    RECORD with it: that is the operator's only evidence, and they come looking for it
    precisely once the mystery process is gone — i.e. exactly when the sweep would fire.

    FOUND BY CONTENT, NOT BY PATH, and that shape is the whole point. A misplaced-marker
    revert still WRITES a record, so the precondition below holds either way, and the ONLY
    thing that can redden the final assert is the sweep DESTROYING it. A path-keyed lookup
    would redden on "absent" instead of "eaten" — the right verdict for the wrong reason,
    which is the trap this pin exists to avoid. Placement is HB-18's job; this is the
    behaviour that placement exists to buy.
    FIX-REVERT: marker back beside the rows -> written, then eaten by the sweep -> RED here.
    """
    import subprocess as sp

    name, _uuid = spawn(iso, "hborphsw")
    victim = sp.Popen(["sleep", "300"])
    try:
        _seed_pre_m1a_state(iso, name, victim.pid)
        iso.run_in(name, "heartbeat", "--stop", check=3)  # UNMANAGED -> record written
        # DECOYS, planted after the product has acted so they cannot influence it. The scan
        # is this test's instrument, and an instrument that mis-reads makes the verdict
        # worthless — so prove it skips non-JSON and is scoped to OUR name, rather than
        # leaving those arms to run only on some future failure.
        _write_tok(iso, victim.pid, "not-json-at-all")  # a .tok: not JSON, must be skipped
        other = os.path.join(iso.cfg.hb_dir, "orphans", "someone-elses-session.json")
        os.makedirs(os.path.dirname(other), exist_ok=True)
        with open(other, "w") as fh:  # a REAL record, but another session's
            rec = {"pid": 1, "name": "someone-elses-session", "reason": "identity-undecidable"}
            json.dump(rec, fh)

        recs = _orphan_records(iso, name)
        assert recs, "precondition: a record was written at all"
        assert len(recs) == 1  # non-JSON skipped, and the other session's record is not ours
    finally:
        victim.kill()
        victim.wait(timeout=5)
    # the pid is gone: the preserved row is NOW stale, and this sweep legitimately clears it...
    iso.run_in(name, "heartbeat", "--stop", check=0)
    assert not os.path.isfile(hb_state(iso, name))  # ...the row is indeed cleared
    assert _orphan_records(iso, name)  # ...and the record explaining it is STILL THERE


# ── HB-20..HB-24 — HBI: the startup window and tombstone ownership ───────────
def test_hb_20_a_live_pid_whose_tok_never_appeared_is_undecidable_not_dead(iso):
    """THE DEFECT (reviewer-measured 2026-10-11): "token recorded + pid alive + .tok ABSENT"
    has TWO preimages, and the code read only one of them.

    (A) the pid was recycled onto a stranger — ours exited, the row is clearable;
    (B) our own beater is alive and has not armed yet — the row is the ONLY record of it.
    The old `_identity_undecidable` was keyed on the ROW carrying a token rather than on
    whether the PID could be attributed, so this shape fell through to ALREADY_DEAD: no
    SIGTERM (right), but no warning, no marker, and the row UNLINKED — a live beater with
    zero trace and an operator told it stopped. Spare it in both preimages, erase it in
    neither.
    FIX-REVERT: key `_identity_undecidable` on token-presence again -> rc 0, row gone, RED.
    """
    import subprocess as sp

    name, _uuid = spawn(iso, "hbunarmed")
    victim = sp.Popen(["sleep", "300"])  # a LIVE pid the row records and cct cannot attribute
    try:
        _seed_pre_m1a_state(iso, name, victim.pid, ident="ours:3:unarmed")  # token PRESENT
        tok = os.path.join(iso.cfg.hb_dir, f"{victim.pid}.tok")
        assert not os.path.exists(tok)  # the premise: this is what the arming window looks like

        r = iso.run_in(name, "heartbeat", "--stop", check=3)  # EXIT_FAILED: it did NOT stop

        assert victim.poll() is None  # never signalled — sparing is right in BOTH preimages
        out = r.stdout + r.stderr
        assert "could NOT stop" in out and str(victim.pid) in out
        assert "never registered its identity" in out  # the message names preimage (B)
        assert "stopped on" not in out  # the false success is gone
        assert os.path.isfile(hb_state(iso, name))  # the row SURVIVES: it is the only evidence
        assert os.path.isfile(orphan_marker(iso, name))
        rec = json.load(open(orphan_marker(iso, name)))
        assert rec["pid"] == victim.pid and rec["reason"] == "identity-undecidable"
    finally:
        victim.kill()
        victim.wait(timeout=5)


def test_hb_21_start_over_an_unarmed_live_pid_warns_but_still_starts(iso):
    """The widened taxonomy must not WEDGE start() — the hb_13 property, new cell.

    A replacement landing on an unattributable live pid proceeds loudly: refusing would wedge
    heartbeats behind a row that may point at a stranger, and a visible double-beat is
    recoverable. What must not happen is silence.
    """
    import subprocess as sp

    name, _uuid = spawn(iso, "hbunarmed2")
    victim = sp.Popen(["sleep", "300"])
    try:
        _seed_pre_m1a_state(iso, name, victim.pid, ident="ours:4:unarmed")
        r = iso.run_in(name, "heartbeat", "beat", "1s", "60s", env=BEAT_ENV, check=0)
        out = r.stdout + r.stderr
        assert "WARNING" in out and str(victim.pid) in out
        assert "never registered its identity" in out
        assert victim.poll() is None  # not killed
        assert os.path.isfile(orphan_marker(iso, name))
        new_pid = json.load(open(hb_state(iso, name)))["pid"]
        assert new_pid != victim.pid  # a NEW beater really started
        iso.run_in(name, "heartbeat", "--stop")
    finally:
        victim.kill()
        victim.wait(timeout=5)


def test_hb_22_the_row_is_written_only_after_the_child_has_armed(iso, monkeypatch):
    """ORDER, not presence (the STK-16 pattern).

    start() used to Popen the beater and write its row IMMEDIATELY, while the child flocks
    {hb_dir}/<pid>.tok only after its interpreter boots: measured 73-114 ms bare and
    163-361 ms under coverage instrumentation, window OPEN at the row write in 20/20 trials.
    A row written inside that window RECORDS a pid its own writer cannot attribute. Only the
    ORDER distinguishes the fix, so the order is what this pins.
    FIX-REVERT: drop the `_await_arm` call -> the recorded sequence loses 'arm' -> RED.
    """
    from cct import heartbeat as hb
    from cct.resolve import World

    seq = []

    class FakeChild:
        pid = 424242

    def fake_spawn(*_a, **_k):
        seq.append("popen")
        return FakeChild()

    monkeypatch.setattr(hb, "self_session_name", lambda cfg, world: iso.name("hb-order"))
    monkeypatch.setattr(hb, "_spawn_detached", fake_spawn)
    monkeypatch.setattr(hb, "_await_arm", lambda *_a, **_k: (seq.append("arm"), True)[1])
    monkeypatch.setattr(hb, "write_json_atomic", lambda *_a, **_k: seq.append("row"))

    assert hb.start(iso.cfg, World(iso.cfg), "ordered", "1s", "60s") == 0
    assert seq == ["popen", "arm", "row"]  # the row is the LAST word, after the proof


def test_hb_22b_an_unarmed_beater_is_recorded_loudly_never_refused(iso, monkeypatch, capsys):
    """When the bound expires, start() must still start AND still speak.

    _register_hb_token is best-effort BY DESIGN (it suppresses OSError and returns None), so a
    child can live its entire life unarmed — which is why the wait NARROWS this window rather
    than closing it, and why the taxonomy re-key (HB-20) is the half that makes the residue
    safe. Two properties here: REFUSING is not an option (it would wedge heartbeats behind a
    child cct cannot see, the hb_13 reasoning), and SILENCE is not either (a row that is not
    proof of an armed beater must say so).
    FIX-REVERT: drop the warning -> no stderr; refuse instead -> rc 3 and no row -> RED.
    """
    from cct import heartbeat as hb
    from cct.resolve import World

    name = iso.name("hb-unarmed-row")

    class FakeChild:
        pid = 515151

    monkeypatch.setattr(hb, "self_session_name", lambda cfg, world: name)
    monkeypatch.setattr(hb, "_spawn_detached", lambda *_a, **_k: FakeChild())
    monkeypatch.setattr(hb, "_await_arm", lambda *_a, **_k: False)  # the bound expired

    assert hb.start(iso.cfg, World(iso.cfg), "unarmed", "1s", "60s") == 0  # NOT refused
    assert json.load(open(hb_state(iso, name)))["pid"] == FakeChild.pid  # row still written
    err = capsys.readouterr().err
    assert "did not register its identity" in err and str(FakeChild.pid) in err


def test_hb_23_the_arm_wait_is_bounded_loud_and_disableable(iso, monkeypatch):
    """The three arcs of the bound, with a SYNTHETIC clock (TEST_SPEC's standing law).

    A wall-clock-conditional gating arc gets a mock-race driver as a precondition of the arc
    existing — the _await_ssh_ready shape. Here: the expiry arc (a child that never arms), the
    success arc (it arms on a later poll), and the DISABLED arc (CCT_HB_ARM_WAIT=0 restores the
    legacy immediate write, which is the rollback lever).
    """
    import dataclasses

    from cct import heartbeat as hb

    cfg = dataclasses.replace(iso.cfg, hb_arm_wait=3.0)
    clock = [0.0]
    slept = []

    # EXPIRY: the verdict never says ours; the clock crosses the deadline -> False, bounded
    def tick(s):
        slept.append(s)
        clock[0] += 1.0

    monkeypatch.setattr(hb, "_hb_verdict", lambda *_a: hb.HB_UNKNOWN)
    assert hb._await_arm(cfg, 1, "t", now=lambda: clock[0], sleep=tick) is False
    assert slept and sum(slept) < cfg.hb_arm_wait  # it polled, and it did NOT sleep the bound away

    # SUCCESS: unknown on the first poll, ours on the second -> True without touching the clock
    # (an exhausted iterator would raise, so a polling bug fails LOUDLY instead of hanging)
    verdicts = iter([hb.HB_UNKNOWN, hb.HB_OURS])
    monkeypatch.setattr(hb, "_hb_verdict", lambda *_a: next(verdicts))
    clock[0] = 0.0
    assert hb._await_arm(cfg, 1, "t", now=lambda: clock[0], sleep=lambda _s: None) is True

    # DISABLED: bound 0 means "write the row now", and the verdict is never consulted
    monkeypatch.setattr(hb, "_hb_verdict", lambda *_a: pytest.fail("knob off must not poll"))
    assert hb._await_arm(dataclasses.replace(iso.cfg, hb_arm_wait=0.0), 1, "t") is True


def test_hb_24_a_tombstone_is_written_only_over_its_own_row(iso):
    """A survivor must never stamp 'expired' over the row of the beater that REPLACED it.

    Demonstrated end to end by the reviewer: the unrecorded survivor reached its own end_ts,
    tombstoned the replacement's live row and dropped its pid, so --list read "exprd ... pid=-"
    while that beater was kicking, and --stop printed success, unlinked the row and left it
    running with no record anywhere. A tombstone is a statement about OUR OWN run ending.
    FIX-REVERT: drop the _row_is_ours check -> the foreign row is clobbered -> RED.
    """
    from cct import heartbeat as hb

    name = iso.name("hb-tomb")
    _write_hb(iso, name, pid=4242, hb_token=ID_THEIRS, interval_s=60, duration_s=3600)

    hb._write_tombstone(iso.cfg, name, pid=os.getpid(), token=ID_SURVIVOR)  # a SURVIVOR's attempt
    row = json.load(open(hb_state(iso, name)))
    assert row["pid"] == 4242 and not row.get("expired_at")  # untouched: not ours to retire

    hb._write_tombstone(iso.cfg, name, pid=4242, token=ID_THEIRS)  # its OWN row
    assert json.load(open(hb_state(iso, name))).get("expired_at")
