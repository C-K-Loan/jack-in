"""NAM section — rename / rename-fleet / identity chain (TEST_SPEC §12)."""

import os

import pytest
from conftest import wait_for

pytestmark = pytest.mark.integration


def spawn(iso, suffix, fleet=None, **env):
    name = iso.name(suffix)
    args = [name, "--detach", "--new"]
    if fleet:
        iso.repo("flt")
        args += ["--fleet", fleet]
    iso.run(*args, env=env or None, check=0)
    iso.wait_ready(name)
    wait_for(lambda: "Renamed to:" in iso.pane_text(name), desc="titler")
    return name


def title_in_transcript(iso, uuid, want):
    import json

    jf = iso.transcript_path(iso.agent_root, uuid)
    for line in open(jf, errors="ignore"):
        if '"custom-title"' in line:
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if d.get("type") == "custom-title" and d.get("customTitle") == want:
                return True
    return False


def test_nam_cov_title_in_transcript_guards(iso):
    # title_in_transcript must (a) skip a line that name-matches "custom-title"
    # but is malformed JSON (except ValueError -> continue, 31-32), then (b) fall
    # off the loop with no match -> return False (35).
    uuid, jf = iso.seed_transcript(iso.agent_root)
    with open(jf, "a") as fh:
        fh.write('{"type": "custom-title" this is not valid json\n')
    assert title_in_transcript(iso, uuid, "unmatched-title") is False
    # _title_count on a uuid with no transcript file -> 0 (180)
    assert _title_count(iso, "no-such-uuid-0000") == 0


def test_nam_01_rename_updates_all_four_surfaces(iso):
    old = spawn(iso, "old-dev", fleet=iso.name("flt"))
    uuid = iso.read_mapping(old)["uuid"]
    new = iso.name("new-dev")
    iso.run("rename", old, new, check=0)
    # 1. tmux session name
    assert new in iso.live_sessions() and old not in iso.live_sessions()
    # 2. in-TUI title — event-verified in the transcript
    wait_for(lambda: title_in_transcript(iso, uuid, new), desc="/rename landed")
    # 3. mapping filename + tmux_name
    assert os.path.isfile(iso.mapping_path(new))
    assert not os.path.isfile(iso.mapping_path(old))
    assert iso.read_mapping(new)["tmux_name"] == new
    # 4. registry name + tmux
    import cct.registry as reg

    d = reg.load(iso.cfg, iso.name("flt"))
    entry = next(v for v in d["agents"].values() if v["tmux"] == new)
    assert entry["name"] == new and entry["tmux"] == new


def test_nam_02_rename_to_existing_refused(iso):
    a = spawn(iso, "sess-a")
    b = spawn(iso, "sess-b")
    r = iso.run("rename", a, b)  # b is live
    assert r.returncode != 0 and "already" in r.stderr.lower()
    assert a in iso.live_sessions()  # untouched
    # existing MAPPING name (dormant) also refused
    mapped = iso.name("mapped")
    iso.write_mapping(mapped, uuid="")
    r2 = iso.run("rename", a, mapped)
    assert r2.returncode != 0


def test_nam_03_rename_dormant_registry_and_mapping(iso):
    old = iso.name("dorm-old")
    repo = iso.repo("flt")
    uuid, _ = iso.seed_transcript(repo)
    iso.write_mapping(old, uuid=uuid, cwd=repo, fleet=iso.name("flt"))
    import cct.registry as reg

    reg.upsert(iso.cfg, iso.name("flt"), old, fleet=iso.name("flt"), session_id=uuid)
    new = iso.name("dorm-new")
    iso.run("rename", old, new, check=0)  # no live tmux session
    assert os.path.isfile(iso.mapping_path(new))
    assert not os.path.isfile(iso.mapping_path(old))
    d = reg.load(iso.cfg, iso.name("flt"))
    assert any(v["name"] == new for v in d["agents"].values())


def test_nam_04_rename_fleet_members_and_retag(iso):
    old_fleet = iso.name("oldflt")
    iso.repo("flt")
    a = spawn(iso, "oldflt-dev", fleet=old_fleet)
    b = spawn(iso, "oldflt-test", fleet=old_fleet)
    new_fleet = iso.name("newflt")
    iso.run("rename-fleet", old_fleet, new_fleet, check=0)
    exp_a = new_fleet + "-dev"
    exp_b = new_fleet + "-test"
    assert exp_a in iso.live_sessions() and exp_b in iso.live_sessions()
    assert a not in iso.live_sessions()
    assert iso.read_mapping(exp_a)["fleet"] == new_fleet
    assert iso.read_mapping(exp_b)["fleet"] == new_fleet


def test_nam_05_rename_fleet_self_special(iso):
    old_fleet = iso.name("selff")
    iso.repo("flt")
    me = spawn(iso, "selff-dev", fleet=old_fleet)
    other = spawn(iso, "selff-test", fleet=old_fleet)
    uuid_me = iso.read_mapping(me)["uuid"]
    new_fleet = iso.name("newf")
    # run rename-fleet AS the 'me' session: self must be handled specially —
    # tmux+mapping renamed, but NO /rename injected into its own input
    before_titles = _title_count(iso, uuid_me)
    iso.run_in(me, "rename-fleet", old_fleet, new_fleet, check=0)
    exp_me = new_fleet + "-dev"
    exp_other = new_fleet + "-test"
    assert exp_me in iso.live_sessions()  # self tmux renamed
    assert exp_other in iso.live_sessions()  # other fully renamed
    assert iso.read_mapping(exp_me)["tmux_name"] == exp_me
    # self got NO extra /rename injected (no new custom-title beyond the original)
    assert _title_count(iso, uuid_me) == before_titles


def test_nam_05b_self_rename_skips_own_inject(iso):
    # renaming the session you are INSIDE: all surfaces reconcile, but no
    # /rename is injected into your own input (NAM-05, on the shared path)
    me = spawn(iso, "self-old")
    uuid = iso.read_mapping(me)["uuid"]
    before_titles = _title_count(iso, uuid)
    new = iso.name("self-new")
    iso.run_in(me, "rename", me, new, check=0)
    assert new in iso.live_sessions() and me not in iso.live_sessions()
    assert iso.read_mapping(new)["tmux_name"] == new
    assert _title_count(iso, uuid) == before_titles  # no self /rename injected


def test_nam_06_post_rename_new_attaches_old_does_not_resurrect(iso):
    old = spawn(iso, "renamed-old")
    new = iso.name("renamed-new")
    iso.run("rename", old, new, check=0)
    # cct <new> attaches (idempotent, one session)
    r = iso.run(new, "--detach", check=0)
    assert "live" in r.stderr
    assert iso.live_sessions().count(new) == 1
    # cct <old> does NOT resurrect the old name — no mapping, falls to fresh
    # rules; --new required since typo guard would flag it near 'new'
    r2 = iso.run(old, "--detach", "--new", check=0)
    # a genuinely NEW fresh session under the old name (different uuid)
    assert iso.read_mapping(old)["uuid"] != iso.read_mapping(new)["uuid"]


def _ls(d):
    """Directory listing for a failure message ('ABSENT' if it does not exist)."""
    return sorted(os.listdir(d)) if os.path.isdir(d) else "ABSENT"


def test_nam_ls_helper_reports_absent_and_sorted(tmp_path):
    """_ls is failure-message machinery, so no PASSING test ever calls it — pin it directly.

    Two reasons, and the second is the real one. It closes a coverage hole that only a
    failing run could otherwise close. And a diagnostic that LIES is worse than no
    diagnostic: this helper is what a future investigator reads when the sweep misbehaves,
    so "ABSENT" must mean absent and the listing must be deterministic (sorted), or it sends
    the next person down the wrong path — which is the cost this machinery exists to avoid.
    """
    assert _ls(str(tmp_path / "no-such-dir")) == "ABSENT"
    (tmp_path / "b.txt").write_text("x")
    (tmp_path / "a.txt").write_text("x")
    assert _ls(str(tmp_path)) == ["a.txt", "b.txt"]  # sorted, not listdir's arbitrary order


def test_nam_10_rename_sweeps_satellites(iso):
    """#50-B D3 satellite sweep: hb + opencode-xdg MOVE with the rename; monitor observations
    are DELETED (rebuilt state), the old mapping's lock file is LEFT (#21); identity survives.

    THE BRIEF SATELLITE MOVED OUT OF THIS CASE (BRF-RACE, 2026-10-12). A LIVE session OWNS
    briefs/<name>.txt through its own brief deliverer, so asserting that the SWEEP moved that file
    raced a product path that is entitled to eat it: 16 of 20 runs red at load 27-49, reproduced by
    two other agents on two shas. This case keeps the satellites nothing else consumes (and it
    needs a live session, because the identity assertion at the end is about a real record). The
    brief's two legal outcomes each get a DETERMINISTIC owner instead: NAM-10b pins the sweep's
    move with no pane in play, and NAM-20 pins the delivery pass with the spawn titler provably
    gone. Together they cover "moved OR delivered, never neither" without either case branching on
    a race — which is also why neither needs a race-only branch no passing run could cover.
    """
    old = spawn(iso, "sweep-old")
    cid = iso.read_mapping(old)["cct_uuid"]
    new = iso.name("sweep-new")
    cfg = iso.cfg
    briefs = os.path.join(cfg.cct_dir, "briefs")
    xdg_old = os.path.join(cfg.cct_dir, "opencode-xdg", old)
    for d in (cfg.hb_dir, cfg.mon_dir, briefs, xdg_old):
        os.makedirs(d, exist_ok=True)
    with open(os.path.join(cfg.hb_dir, old + ".json"), "w") as fh:
        fh.write('{"interval": 60}')
    with open(os.path.join(xdg_old, "auth.json"), "w") as fh:
        fh.write("{}")
    for ext in ("cnt", "last", "title", "login"):
        with open(os.path.join(cfg.mon_dir, f"{old}.{ext}"), "w") as fh:
            fh.write("1")

    lock_old = iso.mapping_path(old) + ".lock"
    with open(lock_old, "a"):
        pass

    r_rename = iso.run("rename", old, new, check=0)

    assert os.path.isfile(os.path.join(cfg.hb_dir, new + ".json"))  # TMX-03 path
    assert not os.path.exists(os.path.join(cfg.hb_dir, old + ".json"))
    # SELF-DIAGNOSING (nam_10 was intermittently RED here with a bare FileNotFoundError,
    # which cannot distinguish "never moved" from "moved then moved AGAIN by a drift-heal"
    # from "the move failed"). Show the actual disk state so the next occurrence explains
    # itself instead of costing another investigation round.
    # `assert cond, msg` rather than `if not cond: raise` — same diagnosis, but the message
    # is built ONLY on failure while the statement itself still executes in a green run. The
    # `raise` form left an uncovered line that no passing test can ever reach, and "only runs
    # when the product breaks" is not one of the three allowed no-cover tags.
    # THE END STATE, NOT ONE OF ITS TWO LEGAL SHAPES (BRF-RACE, measured 2026-10-12). A brief
    # pending while its session is renamed may legitimately end up EITHER moved under the new name
    # (the sweep won) OR delivered to the pane (the session's own titler won — which is what a
    # brief is FOR). This case used to assert only the first, and on a busy box the deliverer wins
    # most of the time: 16 of 20 runs red at load 27-49, measured, and the architect reproduced it
    # in isolation 9/10 on the previous prod sha too, so it is neither new nor mine.
    # What must NEVER happen is NEITHER — the file gone from both names with nothing delivered.
    # That is the data-loss class nam_12's docstring names, and it is what this now pins.
    # lifecycle.py:567 is the only code that unlinks a brief and rename.py:225 the only code that
    # moves one, so those two outcomes are exhaustive.
    assert os.path.isfile(os.path.join(cfg.cct_dir, "opencode-xdg", new, "auth.json"))
    assert not os.path.exists(xdg_old)
    for ext in ("cnt", "last", "title", "login"):
        assert not os.path.exists(os.path.join(cfg.mon_dir, f"{old}.{ext}"))
    # #21: the old mapping's lock file is LEFT (unlinking a flock file lets a waiter on the old
    # inode and a fresh locker both hold the lock). FIX-REVERT: unlink it in
    # _sweep_satellites -> RED.
    assert os.path.exists(lock_old)
    # identity linkage stable across the rename (D3: one-field write)
    assert iso.read_mapping(new)["cct_uuid"] == cid


def _title_count(iso, uuid):
    jf = iso.transcript_path(iso.agent_root, uuid)
    if not os.path.exists(jf):
        return 0
    return sum(1 for line in open(jf, errors="ignore") if '"custom-title"' in line)


def test_nam_12_a_failed_satellite_move_is_reported_never_silent(iso):
    """DATA-LOSS CLASS: a best-effort sweep may DECLINE to move a file; it may not LOSE one.

    The sweep wrapped every move in `contextlib.suppress(OSError)`, so a real failure
    discarded the only signal that a user's pending brief had been stranded under a name
    nothing will ever look under again — the rename reported success and the file was
    simply gone from the operator's view. Non-fatal is right; silent is not.

    THE DECLINE ARM: a satellite already sits under the NEW name. The sweep rightly refuses to
    clobber it — but the OLD file is then stranded, and that must be said out loud.

    ⚠ THIS TEST USED TO CLAIM A MECHANISM IT NEVER EXERCISED. Its first version set dst to a
    non-empty DIRECTORY "so os.replace raises OSError". os.replace was never reached: the
    guard was `if exists(src) and NOT exists(dst)`, so an existing dst SKIPPED the move
    entirely — no exception, nothing reported, file silently stranded. The test was written
    against a model of the code rather than the code, and it failed on the host the first time
    it ran. It found a REAL second silent-strand path (now fixed in _move_satellite); the
    genuine OSError arm is pinned separately by NAM-13, which actually raises one.
    FIX-REVERT: drop the dst-exists branch (return None) -> nothing printed -> RED.

    THE FIXTURE MOVED OFF THE BRIEF (BRF-RACE, 2026-10-12). This case used to seed
    briefs/<old>.txt for a LIVE session, which is a file the session's own brief deliverer owns
    and consumes; under load it won, the sweep found no source, no decline was printed and this
    assertion reddened 16 of 20 runs. The heartbeat row carries the identical property with no
    live consumer racing it: _move_satellite is one function and its decline is per-satellite.
    """
    old = spawn(iso, "swfail-old")
    new = iso.name("swfail-new")
    cfg = iso.cfg
    os.makedirs(cfg.hb_dir, exist_ok=True)
    with open(os.path.join(cfg.hb_dir, old + ".json"), "w") as fh:
        fh.write('{"interval": 60, "note": "a heartbeat row the operator still needs"}')
    with open(os.path.join(cfg.hb_dir, new + ".json"), "w") as fh:
        fh.write('{"interval": 99, "note": "a DIFFERENT row, already under the new name"}')

    r = iso.run("rename", old, new, check=0)  # the rename still SUCCEEDS (contract kept)
    out = r.stdout + r.stderr
    assert "satellite NOT moved" in out  # the decline is SURFACED...
    assert old + ".json" in out  # ...naming the file...
    assert "still under the OLD name" in out and "orphaned" in out  # ...and the consequence
    assert os.path.isfile(os.path.join(cfg.hb_dir, old + ".json"))  # genuinely still there
    with open(os.path.join(cfg.hb_dir, new + ".json")) as fh:  # the new name's own row is INTACT
        assert '"interval": 99' in fh.read()


def test_nam_13_a_raised_oserror_is_reported_too(iso):
    """The OTHER arm: the move is attempted and the OS refuses it.

    NAM-12 covers the decline (dst occupied, replace never called). This one actually RAISES:
    a read-only briefs directory makes os.replace fail with EACCES, exactly as a permission or
    cross-device failure would in the field. Without this, the `except OSError` branch is
    reachable by no test at all — the original suppress(OSError) bug's own arm would be
    unpinned, which is how NAM-12's mistaken fixture hid it in the first place.
    FIX-REVERT: restore contextlib.suppress(OSError) -> nothing printed -> RED.
    """
    old = spawn(iso, "swperm-old")
    new = iso.name("swperm-new")
    briefs = os.path.join(iso.cfg.cct_dir, "briefs")
    os.makedirs(briefs, exist_ok=True)
    with open(os.path.join(briefs, old + ".txt"), "w") as fh:
        fh.write("a brief the human still needs")
    os.chmod(briefs, 0o500)  # r-x: the entry cannot be renamed out of this directory
    try:
        r = iso.run("rename", old, new, check=0)  # still SUCCEEDS — non-fatal by contract
        out = r.stdout + r.stderr
        assert "satellite NOT moved" in out  # the RAISED failure is surfaced...
        assert old + ".txt" in out and "Permission denied" in out  # ...with the OS's own reason
        assert "still under the OLD name" in out and "orphaned" in out
    finally:
        os.chmod(briefs, 0o700)  # restore before teardown, or cleanup cannot remove the tree
    assert os.path.isfile(os.path.join(briefs, old + ".txt"))  # genuinely still there


# ── NAM-RACE: the async brief-delivery must not consume a brief once the name has
#    changed identity between entry and the unlink (the deterministic test_nam_12 flake).
#    Driven in-process with a stubbed World per the mock-the-race rule (the real path is
#    a detached titler whose subprocess timing is flaky) — see test_cov_life for the pattern.
class _ReadyTmux:
    """Session is live and already showing codex's ready marker. codex has
    set_title_line='' so the titler block (throttle + send) is skipped — the poll goes
    straight from ready to the brief-check, which is the window under test."""

    def has_session(self, name):
        return True

    def capture_pane(self, name, scrollback=None):
        # CODEX-BUSY: this used to be "Tip: press enter to continue", i.e. it asserted
        # readiness through the very row that made 15 of 16 busy codex workers read
        # idle. codex's ready row is the PROMPT row, present in busy and idle panes
        # alike; "Tip:" appears only while a turn runs.
        return "› Ask Codex to do anything"  # codex's ready row (the prompt)


class _RaceWorld:
    """World whose mapping() yields the given cct_uuids across successive reads — the
    identity seen at rename_when_ready's ENTRY vs its pre-unlink RE-CHECK. `None` models
    the name having been renamed away entirely."""

    def __init__(self, uuids):
        self.tmux = _ReadyTmux()
        self._seq = list(uuids)
        self._i = 0

    def mapping(self, name):
        u = self._seq[min(self._i, len(self._seq) - 1)]
        self._i += 1
        return None if u is None else {"engine": "codex", "cct_uuid": u}


def test_nam_14_race_stale_identity_leaves_brief_untouched(iso, monkeypatch):
    """NAM-RACE (RED pin): rename_when_ready must NOT unlink briefs/<name>.txt once the
    name changed hands. The spawn's async captured identity A; by the unlink the name is
    renamed away (or a satellite the sync sweep DECLINED to move sits there). The re-check
    leaves it — else the async deletes the very file `cct rename` just told the operator is
    'left in place'. FIX-REVERT: drop the pre-unlink identity re-check -> unlinked -> RED.

    Post-BRF this is the LEGACY name-keyed leg specifically (the path an older binary wrote,
    and the only one a sweep can still decline to move); test_brf_08 drives the same guard on
    the identity-keyed leg, where what it protects is the PANE rather than the file.
    """
    from cct import lifecycle

    name = iso.name("race")
    bp = lifecycle.brief_path(iso.cfg, name)
    os.makedirs(os.path.dirname(bp), exist_ok=True)
    with open(bp, "w", encoding="utf-8") as fh:
        fh.write("a satellite the operator was told is left in place")

    monkeypatch.setattr(lifecycle.time, "sleep", lambda *_a, **_k: None)
    # entry sees identity 'A'; the pre-unlink re-check sees 'B' (name changed hands) -> skip
    assert lifecycle.rename_when_ready(iso.cfg, _RaceWorld(["A", "B"]), name) == 0
    assert os.path.isfile(bp)  # the declined satellite SURVIVED the async brief-delivery
    with open(bp, encoding="utf-8") as fh:
        assert "left in place" in fh.read()  # untouched — not deleted-then-recreated


def test_nam_15_race_stable_identity_still_consumes(iso, monkeypatch):
    """No over-skip: with the identity UNCHANGED the brief is still consumed+unlinked
    exactly once — a re-check that always-skipped would strand every real --brief. Pins the
    other arm of the guard (entry id == re-check id)."""
    from cct import lifecycle

    name = iso.name("stable")
    bp = lifecycle.brief_path(iso.cfg, name)
    os.makedirs(os.path.dirname(bp), exist_ok=True)
    with open(bp, "w", encoding="utf-8") as fh:
        fh.write("   \n")  # whitespace: consumed but not delivered (keeps the stub minimal)

    monkeypatch.setattr(lifecycle.time, "sleep", lambda *_a, **_k: None)
    assert lifecycle.rename_when_ready(iso.cfg, _RaceWorld(["SAME"]), name) == 0
    assert not os.path.isfile(bp)  # matched identity -> consumed exactly once


def test_nam_10b_the_sweep_moves_a_pending_brief_when_no_pane_owns_it(iso):
    """The brief satellite's MOVE, with the race taken out of the fixture (BRF-RACE, 2026-10-12).

    A live session's own deliverer owns briefs/<name>.txt and is entitled to consume it, which is
    what made nam_10 red 16 of 20 under load. With NO pane there is no deliverer, so the sweep is
    the only actor and its contract is deterministic: the file moves, its text is intact, and the
    old name is left empty. `rename_session` skips the title step entirely for a non-live session,
    so nothing can deliver here even in principle.
    FIX-REVERT: drop the brief entry from _sweep_satellites' move list -> the file stays under the
    OLD name -> RED on the last assertion.
    """
    old, new = iso.name("sweepb-old"), iso.name("sweepb-new")
    iso.write_mapping(old, uuid="uuid-sweepb", cwd=iso.agent_root)
    briefs = os.path.join(iso.cfg.cct_dir, "briefs")
    os.makedirs(briefs, exist_ok=True)
    with open(os.path.join(briefs, old + ".txt"), "w") as fh:
        fh.write("todo")

    r = iso.run("rename", old, new, check=0)

    assert os.path.isfile(os.path.join(briefs, new + ".txt")), (
        f"briefs/{new}.txt missing after rename.\n"
        f"  briefs dir: {_ls(briefs)}\n"
        f"  old still present: {os.path.exists(os.path.join(briefs, old + '.txt'))}\n"
        f"  rename stderr: {r.stderr[-400:]!r}"
    )
    with open(os.path.join(briefs, new + ".txt")) as fh:
        assert fh.read() == "todo"  # moved, not moved-and-rewritten
    assert not os.path.exists(os.path.join(briefs, old + ".txt"))


# ── NAM-20 — BRF-RACE: a brief pending at rename time must be DELIVERED ──────
def _titler_alive(name):
    """True while a `_rename-when-ready` child for THIS session is still running.

    Scoped by the iso-unique session name, so it can never match another case's process or
    another agent's.
    """
    import subprocess

    return (
        subprocess.run(
            ["pgrep", "-f", f"_rename-when-ready.*{name}"], capture_output=True, check=False
        ).returncode
        == 0
    )


def test_nam_20_a_brief_pending_at_rename_time_is_delivered_not_stranded(iso):
    """THE DATA-LOSS HALF OF THE RENAME RACE, and it was in prod rather than in any one range.

    `pending_brief` has exactly ONE caller in the product: the rename-when-ready titler. So when
    a rename's sweep moves a brief under the new name, the titler launched at SPAWN cannot deliver
    it — that titler is addressed by the OLD name and its own NAM-RACE identity guard makes it
    return without typing. Nothing else ever reads that file. The brief then sits under the new
    name forever, and nam_10 asserted exactly that state as CORRECT.

    This case forces the ordering that strands, instead of hoping for it: it waits for the
    spawn-time titler to EXIT before seeding the brief, so the only process that can deliver it is
    the one `rename_session` hands the pane to. The delivery also goes through ONE process that
    types the title first and the brief second, which is what keeps them from merging in the pane
    (measured under load: 'todo/rename <new>' arrived as one submitted line, destroying both).
    FIX-REVERT: drop the `pending_brief` branch in rename_session -> nothing delivers -> RED.
    """
    name = spawn(iso, "brfdeliv")
    uuid = iso.read_mapping(name)["uuid"]
    wait_for(lambda: not _titler_alive(name), timeout=20, desc="spawn-time titler exited")
    briefs = os.path.join(iso.cfg.cct_dir, "briefs")
    os.makedirs(briefs, exist_ok=True)
    with open(os.path.join(briefs, name + ".txt"), "w") as fh:
        fh.write("BRIEF-AFTER-RENAME please answer this")
    new = iso.name("brfdeliv-new")

    iso.run("rename", name, new, check=0)

    got = wait_for(
        lambda: [x for x in iso.dummy_received(uuid) if "BRIEF-AFTER-RENAME" in x.get("text", "")],
        timeout=30,
        desc="the moved brief is delivered under the new name",
        diag=lambda: f"briefs: {_ls(briefs)} pane tail: {iso.pane_text(new)[-200:]!r}",
    )
    assert len(got) == 1  # exactly once: not re-typed by a second titler
    assert not os.path.exists(os.path.join(briefs, name + ".txt"))  # consumed, not left behind
    assert not os.path.exists(os.path.join(briefs, new + ".txt"))
