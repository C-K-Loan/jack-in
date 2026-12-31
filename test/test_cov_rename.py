"""Branch-coverage closure for the rename cluster: cct/rename.py, cct/resolve.py,
cct/monitor.py (QA-03 shadow-week grind).

Runs alongside the existing module suites (test_nam / test_res_unit / test_res_int
/ test_mon / test_rp); this file only closes the branches those leave open. Unit
tiers drive the pure logic in-process (resolver ladder edges, reap/lock gates,
fleet-registry fan-out); the integration tiers exercise the live rename/monitor
paths on the isolated tmux socket via the `iso` fixture.
"""

import dataclasses
import io
import json
import os
import time

import pytest
from conftest import FakeWorld, wait_for

from cct import mapping as mapping_mod
from cct import monitor as M
from cct import registry
from cct.errors import CctError
from cct.rename import (
    _fleet_members,
    _retag_fleet,
    _sync_registries,
    rename_fleet,
    rename_session,
)
from cct.resolve import SpawnArgs, World, resolve

FORCED = "22222222-2222-4222-8222-222222222222"
FORCED2 = "33333333-3333-4333-8333-333333333333"


# ══════════════════════════════════════════════════════════════════════════
# resolve.py — RES ladder edge branches (unit tier)
# ══════════════════════════════════════════════════════════════════════════
def rr(iso, arg_list=(), at=None, live=(), titles=None, **sa_kw):
    cfg = iso.cfg
    world = FakeWorld(cfg, cwd=at, live=live, titles=titles)
    return resolve(cfg, world, SpawnArgs(positionals=list(arg_list), **sa_kw))


def test_res_cov_too_many_positionals_refused(iso):
    # RES: >2 positionals is a usage refusal (resolve.py:184)
    with pytest.raises(CctError) as e:
        rr(iso, ["a", "b", "c"])
    assert "too many arguments" in str(e.value)


def test_res_cov_two_arg_offstandard_role_and_missing_project_cwd(iso):
    # 2-arg form: an off-standard role appends a warn note (resolve.py:198) and,
    # with a project dir that does NOT exist, _fresh_cwd falls back to CCT_ROOT
    # (the explicit_project isdir-false branch, resolve.py:155->157).
    proj = iso.name("noproj")  # deliberately NOT created under agent_root
    r = rr(iso, [proj, "banana"])  # 'banana' is not a VALID_ROLE
    assert r.name == proj + "-banana"
    assert r.mode == "fresh"
    assert r.cwd == iso.agent_root  # explicit_project dir absent -> CCT_ROOT
    assert any("off-standard" in n for n in r.notes)


def test_res_cov_forced_uuid_resume_cwd_from_transcript(iso):
    # RES-24 forced uuid with NO mapping cwd -> cwd is derived from the
    # transcript (_resume_cwd_from_transcript, resolve.py:245,248-249).
    repo = iso.repo("fu")
    iso.seed_transcript(repo, uuid=FORCED)
    r = rr(iso, [iso.name("fuuid")], id_uuid=FORCED)
    assert r.mode == "resume" and r.uuid == FORCED
    # cwd came from the transcript (== repo), NOT the agent_root fallback
    assert r.cwd and r.cwd != iso.agent_root

    # and with NO transcript for the forced uuid -> the find_transcript guard
    # returns "" (resolve.py:246) and cwd falls back to agent_root.
    r2 = rr(iso, [iso.name("fuuid2")], id_uuid=FORCED2)
    assert r2.mode == "resume" and r2.uuid == FORCED2
    assert r2.cwd == iso.agent_root


def test_res_cov_mode_for_attach_on_resolved_name(iso):
    # two-arg synthesis resolves to a name that is already LIVE -> _mode_for
    # takes the attach branch. (#50-B: role-word single-arg is gone; the
    # two-arg form is the synthesis path that exercises _mode_for now.)
    proj = iso.name("app")
    iso.repo("app")
    resolved = proj + "-dev"
    r = rr(iso, [proj, "dev"], live={resolved})
    assert r.name == resolved and r.mode == "attach"


def test_res_cov_mode_for_forced_uuid(iso):
    # 2-arg explicit-project form + forced uuid, name not live -> _mode_for
    # forced-resume branch (resolve.py:268-269,276).
    proj = iso.name("mfp")
    iso.repo("mfp")
    r = rr(iso, [proj, "dev"], id_uuid=FORCED)
    assert r.name == proj + "-dev"
    assert r.mode == "resume" and r.uuid == FORCED


def test_res_cov_mode_for_dormant_resume(iso):
    # two-arg synthesis resolves to a name carrying a USABLE dormant record ->
    # _mode_for record-resume branch. (#50-B: usable = uuid + transcript; a
    # transcript-less record is the explicit BROKEN error, tested in RES/IDV.)
    proj = iso.name("dr")
    repo = iso.repo("dr")
    resolved = proj + "-dev"
    uuid, _ = iso.seed_transcript(repo)
    iso.write_mapping(resolved, uuid=uuid, cwd=repo)
    r = rr(iso, [proj, "dev"])
    assert r.name == resolved
    assert r.mode == "resume" and r.uuid == uuid


# ══════════════════════════════════════════════════════════════════════════
# rename.py — helper fan-out + refusals (unit tier, FakeWorld / direct calls)
# ══════════════════════════════════════════════════════════════════════════
def test_rename_noop_when_names_equal(iso):
    # new == old short-circuits before any work (rename.py:61)
    assert rename_session(iso.cfg, FakeWorld(iso.cfg), iso.name("same"), iso.name("same")) == 0


def test_rename_nonexistent_source_refused(iso):
    # neither a live session nor a mapping for OLD -> refusal (rename.py:68)
    with pytest.raises(CctError) as e:
        rename_session(iso.cfg, FakeWorld(iso.cfg), iso.name("ghost"), iso.name("nghost"))
    assert "no live session or mapping" in str(e.value)


def test_rename_refuses_a_paneless_identity_both_ways(iso):
    # CALLS r1 finding 2: renaming a kind=call identity away would orphan its inbox and free
    # the name for an impostor; renaming ONTO its name is a takeover. Both refuse, before
    # any state changes — the mapping, the inbox store and the roster row all stay put.
    from cct import headless
    from cct.errors import EXIT_BLOCKED

    call = iso.name("call-master")
    hosted = iso.name("hosted-one")
    iso.write_mapping(call, kind="call", uuid="", cwd="", fleet="afleet")
    iso.write_mapping(hosted, uuid="u-1", cwd=iso.agent_root)
    with pytest.raises(CctError) as e:  # FROM a pane-less identity: refused
        rename_session(iso.cfg, FakeWorld(iso.cfg), call, iso.name("moved"))
    assert e.value.exit_code == EXIT_BLOCKED and "pane-less" in str(e.value)
    with pytest.raises(CctError) as e:  # TO a pane-less identity: refused too
        rename_session(iso.cfg, FakeWorld(iso.cfg), hosted, call)
    assert e.value.exit_code == EXIT_BLOCKED and "pane-less" in str(e.value)
    assert headless.is_headless_name(iso.cfg, call)  # nothing moved
    assert mapping_mod.load(iso.cfg, hosted) is not None
    assert os.path.exists(iso.mapping_path(call))


def test_sync_registries_missing_root_and_no_match(iso):
    # OSError on listdir(agent_root) -> quiet return (rename.py:32-33)
    badcfg = dataclasses.replace(iso.cfg, agent_root=os.path.join(iso.state_dir, "no-such-root"))
    _sync_registries(badcfg, iso.name("x"), iso.name("y"))  # must not raise

    # a registry present, but no agent named OLD -> changed stays False, no write
    # (rename.py:45->34). Prove nothing was rewritten by capturing mtime.
    iso.repo("reg45")
    registry.upsert(iso.cfg, iso.name("reg45"), iso.name("agentX"), fleet=iso.name("reg45"))
    regpath = registry.path(iso.cfg, iso.name("reg45"))
    before = os.stat(regpath).st_mtime_ns
    _sync_registries(iso.cfg, iso.name("nomatch"), iso.name("nomatch2"))
    assert registry.load(iso.cfg, iso.name("reg45"))  # untouched, still valid
    # the entry's name is unchanged (no false rewrite)
    d = registry.load(iso.cfg, iso.name("reg45"))
    assert any(v.get("name") == iso.name("agentX") for v in d["agents"].values())
    assert os.stat(regpath).st_mtime_ns == before


def test_fleet_members_missing_root_and_nonmatching(iso):
    # OSError on listdir(agent_root) -> repos=[] (rename.py:154-155)
    badcfg = dataclasses.replace(iso.cfg, agent_root=os.path.join(iso.state_dir, "no-such-root"))
    assert _fleet_members(badcfg, iso.name("flt")) == []

    # a registry agent AND a mapping both tagged a DIFFERENT fleet -> neither is
    # collected (rename.py:161->160 and 164->163).
    iso.repo("fm")
    registry.upsert(iso.cfg, iso.name("fm"), iso.name("other-agent"), fleet=iso.name("other"))
    iso.write_mapping(iso.name("other-map"), fleet=iso.name("other"))
    assert _fleet_members(iso.cfg, iso.name("flt")) == []


def test_retag_fleet_missing_root_and_nonmatching(iso):
    # OSError on listdir(agent_root) -> quiet return (rename.py:172-173)
    badcfg = dataclasses.replace(iso.cfg, agent_root=os.path.join(iso.state_dir, "no-such-root"))
    _retag_fleet(badcfg, iso.name("old"), iso.name("new"))  # must not raise

    # registry agent + mapping tagged a DIFFERENT fleet -> not retagged
    # (rename.py:181->180, 184->174, 188->186).
    iso.repo("rt")
    registry.upsert(iso.cfg, iso.name("rt"), iso.name("keep-agent"), fleet=iso.name("keep"))
    iso.write_mapping(iso.name("keep-map"), fleet=iso.name("keep"))
    _retag_fleet(iso.cfg, iso.name("oldf"), iso.name("newf"))
    assert iso.read_mapping(iso.name("keep-map"))["fleet"] == iso.name("keep")  # untouched
    d = registry.load(iso.cfg, iso.name("rt"))
    assert all(v.get("fleet") == iso.name("keep") for v in d["agents"].values())


def test_rename_fleet_no_members_refused(iso):
    # no agent carries the fleet -> refusal (rename.py:208)
    with pytest.raises(CctError) as e:
        rename_fleet(iso.cfg, FakeWorld(iso.cfg), iso.name("emptyf"), iso.name("newf"))
    assert "no agents tagged" in str(e.value)


def test_rename_fleet_member_named_exactly_fleet(iso):
    # a member whose NAME == the fleet itself renames to the bare new fleet
    # (rename.py:213); the dormant rename leaves nn not-live (rename.py:228->211).
    old_fleet = iso.name("f213")
    new_fleet = iso.name("nf213")
    iso.write_mapping(old_fleet, fleet=old_fleet, uuid=FORCED)  # dormant, name == fleet
    buf = io.StringIO()
    assert rename_fleet(iso.cfg, FakeWorld(iso.cfg), old_fleet, new_fleet, out=buf) == 0
    assert os.path.isfile(iso.mapping_path(new_fleet))
    assert not os.path.isfile(iso.mapping_path(old_fleet))
    assert f"renamed {old_fleet} -> {new_fleet}" in buf.getvalue()


def test_rename_fleet_member_without_prefix_retag_only(iso):
    # a member tagged with the fleet but whose name lacks the fleet prefix is
    # retag-only, never renamed (rename.py:217-218).
    old_fleet = iso.name("f217")
    new_fleet = iso.name("nf217")
    loose = iso.name("loose")
    iso.write_mapping(loose, fleet=old_fleet, uuid=FORCED)
    buf = io.StringIO()
    assert rename_fleet(iso.cfg, FakeWorld(iso.cfg), old_fleet, new_fleet, out=buf) == 0
    assert "no '" in buf.getvalue() and "fleet-retag only" in buf.getvalue()
    assert os.path.isfile(iso.mapping_path(loose))  # name unchanged
    assert iso.read_mapping(loose)["fleet"] == new_fleet  # but fleet retagged


def test_rename_fleet_identical_names_is_clean_noop(iso):
    # rename-fleet f f (a user typo the CLI does not block): every member maps to
    # itself so the nn==on guard skips it BEFORE the success print (rename.py:220).
    fleet = iso.name("samef")
    member = fleet + "-dev"
    iso.write_mapping(member, fleet=fleet, uuid=FORCED)
    buf = io.StringIO()
    assert rename_fleet(iso.cfg, FakeWorld(iso.cfg), fleet, fleet, out=buf) == 0
    assert "  renamed " not in buf.getvalue()  # nothing was renamed
    assert os.path.isfile(iso.mapping_path(member))  # untouched


def test_rename_fleet_member_rename_failure_is_warned(iso):
    # a per-member rename that raises (target mapping already exists) is caught
    # warned, and the verb exits 3 (B9); the other members still go on.
    old_fleet = iso.name("wf")
    new_fleet = iso.name("nwf")
    member = old_fleet + "-dev"
    blocker = new_fleet + "-dev"  # occupies the member's target name
    iso.write_mapping(member, fleet=old_fleet, uuid=FORCED)
    iso.write_mapping(blocker)  # dormant, NOT tagged old_fleet -> not itself a member
    buf = io.StringIO()
    assert rename_fleet(iso.cfg, FakeWorld(iso.cfg), old_fleet, new_fleet, out=buf) == 3
    assert "WARN: rename failed" in buf.getvalue()
    assert os.path.isfile(iso.mapping_path(member))  # member left intact by the failure


# ══════════════════════════════════════════════════════════════════════════
# rename.py — live-session rename paths (integration, real World, in-process)
# ══════════════════════════════════════════════════════════════════════════
def _spawn(iso, suffix, wait=True, **env):
    name = iso.name(suffix)
    iso.run(name, "--detach", "--new", env=env or None, check=0)
    if wait:
        iso.wait_ready(name)
        wait_for(lambda: "Renamed to:" in iso.pane_text(name), desc="titler")
    return name


@pytest.mark.integration
def test_rename_cov_spawn_helper_nowait(iso):
    # _spawn(wait=False) returns the name without polling readiness (242->245).
    name = _spawn(iso, "nowait", wait=False)
    assert name == iso.name("nowait")


@pytest.mark.integration
def test_rename_live_session_without_mapping(iso):
    # a LIVE session that has no mapping file: the tmux surface reconciles, and
    # the missing-mapping branch is skipped (rename.py:86->92) — no mapping is
    # fabricated for the new name.
    old = iso.name("livonly")
    new = iso.name("livonly-new")
    iso.raw_session(old)  # bare live session, no mapping
    assert rename_session(iso.cfg, World(iso.cfg), old, new) == 0
    assert new in iso.live_sessions() and old not in iso.live_sessions()
    assert not os.path.isfile(iso.mapping_path(new))  # nothing invented


@pytest.mark.integration
def test_rename_cooking_target_defers_not_inline(iso, monkeypatch):
    # NAM-08: when the target classifies as cooking at rename time, the in-TUI
    # /rename is DEFERRED (rename.py:112) rather than injected inline into the
    # busy input box. We stub _defer_rename to prove the cooking branch routes to
    # it (and NOT the inline-inject else branch).
    import cct.engines as engines_mod
    import cct.rename as rename_mod

    old = _spawn(iso, "cookr")
    new = iso.name("cookr-new")
    monkeypatch.setattr(engines_mod, "classify", lambda *a, **k: "cooking")
    called = {}
    monkeypatch.setattr(rename_mod, "_defer_rename", lambda cfg, name: called.setdefault("n", name))
    assert rename_session(iso.cfg, World(iso.cfg), old, new) == 0
    assert new in iso.live_sessions() and old not in iso.live_sessions()
    assert called.get("n") == new  # cooking -> deferred, never inline-injected


def test_defer_rename_launches_pinned_detached_titler(iso, monkeypatch):
    # _defer_rename builds and launches a DETACHED _rename-when-ready child pinned to this
    # sandbox's CCT_DIR, through lifecycle._spawn_detached (GRW: the one detached-helper seam,
    # whose own-session/no-fd/reaped shape test_grw_01b proves). We intercept the seam so no
    # real orphan is spawned and assert on the exact launch shape.
    from cct import lifecycle
    from cct.rename import _defer_rename

    calls = []
    monkeypatch.setattr(lifecycle, "_spawn_detached", lambda argv, env: calls.append((argv, env)))
    _defer_rename(iso.cfg, iso.name("deferme"))
    assert len(calls) == 1
    argv, env = calls[0]
    assert "_rename-when-ready" in argv
    assert iso.cct_dir in argv and iso.name("deferme") in argv
    assert env == iso.cfg.env  # the child inherits the sandbox's pinned environment


@pytest.mark.integration
def test_rename_non_titling_engine_skips_inject(iso, monkeypatch):
    # an engine with no set_title_line (opencode) reconciles tmux/mapping but
    # injects NOTHING into the pane (rename.py:101->122). Spy on send_literal to
    # prove the whole inject block is skipped.
    from cct import tmuxctl

    old = _spawn(iso, "octitle")
    mapping_mod.set_fields(iso.cfg, old, engine="opencode")  # record as non-titling
    new = iso.name("octitle-new")
    sent = []
    orig = tmuxctl.Tmux.send_literal
    monkeypatch.setattr(
        tmuxctl.Tmux,
        "send_literal",
        lambda self, name, text: sent.append(text) or orig(self, name, text),
    )
    assert rename_session(iso.cfg, World(iso.cfg), old, new) == 0
    assert new in iso.live_sessions() and old not in iso.live_sessions()
    assert sent == []  # no title line (nor anything) injected for a non-titling engine


# ══════════════════════════════════════════════════════════════════════════
# monitor.py — title-drift stability-gate edges (integration)
# ══════════════════════════════════════════════════════════════════════════
def _monitor(iso, *flags, env=None, timeout=40):
    return iso.run(
        "monitor",
        "--once",
        *flags,
        env={"CCT_REAP": "off", **(env or {})},
        check=None,
        timeout=timeout,
    )


def _tui_rename(iso, name, title):
    iso.tmux("send-keys", "-t", f"={name}:", "-l", f"/rename {title}")
    iso.tmux("send-keys", "-t", f"={name}:", "Enter")
    wait_for(lambda: f"Renamed to: {title}" in iso.pane_text(name), desc=f"renamed in {name}")


def _obs_path(iso, name):
    return os.path.join(iso.cct_dir, "monitor", name + ".title")


@pytest.mark.integration
def test_mon_drift_corrupt_obs_state_resets(iso):
    # a corrupt drift-observation file (unparseable timestamp) is treated as a
    # fresh observation: the read except-clause resets prev (monitor.py:151-152)
    # and, prev_title now "" != current, the record is rewritten and the pass
    # returns without acting (monitor.py:154-155).
    old = _spawn(iso, "cdrift")
    new = iso.name("cdrift-new")
    _tui_rename(iso, old, new)
    obs = _obs_path(iso, old)
    os.makedirs(os.path.dirname(obs), exist_ok=True)
    with open(obs, "w") as fh:
        fh.write("not-a-float\tstale-prev-title")
    now = time.time()
    _monitor(iso, env={"CCT_TEST_MON_NOW": str(now)})
    assert old in iso.live_sessions() and new not in iso.live_sessions()  # not acted
    with open(obs) as fh:
        content = fh.read()
    assert content.startswith(str(now)) and new in content  # re-recorded cleanly


@pytest.mark.integration
def test_mon_drift_stable_but_too_soon_no_action(iso):
    # same drifting title on two passes but < DRIFT_STABLE_SECS apart -> the
    # stability gate holds, no rename (monitor.py:157).
    old = _spawn(iso, "sdrift")
    new = iso.name("sdrift-new")
    _tui_rename(iso, old, new)
    now = time.time()
    _monitor(iso, env={"CCT_TEST_MON_NOW": str(now)})  # pass 1 records
    _monitor(iso, env={"CCT_TEST_MON_NOW": str(now + 5)})  # 5s < 25s later
    assert old in iso.live_sessions() and new not in iso.live_sessions()


@pytest.mark.integration
def test_mon_drift_mapping_collision_skips(iso):
    # drift target already owns a (dormant) mapping -> skip+warn, never clobber
    # (monitor.py:170-175).
    old = _spawn(iso, "mdrift")
    taken = iso.name("mdrift-taken")
    iso.write_mapping(taken, uuid="")  # a dormant mapping occupies the target
    _tui_rename(iso, old, taken)
    now = time.time()
    _monitor(iso, env={"CCT_TEST_MON_NOW": str(now)})
    r = _monitor(iso, env={"CCT_TEST_MON_NOW": str(now + 30)})
    assert "SKIPPED" in r.stderr and "mapping" in r.stderr
    assert old in iso.live_sessions()  # untouched
    assert iso.read_mapping(old)["tmux_name"] == old


@pytest.mark.integration
def test_mon_drift_to_an_invalid_name_is_skipped_silently(iso):
    # a drift title that is no valid session name is never a rename target any more (it used to
    # be tried and refused every pass, e.g. 'cct-architect (2)'): no attempt, no FAILED noise
    old = _spawn(iso, "fdrift")
    bad = "Zzz"  # uppercase -> not a valid session name
    _tui_rename(iso, old, bad)
    now = time.time()
    _monitor(iso, env={"CCT_TEST_MON_NOW": str(now)})
    r = _monitor(iso, env={"CCT_TEST_MON_NOW": str(now + 30)})
    assert "FAILED" not in r.stderr and "SELF-HEALED" not in r.stderr
    assert old in iso.live_sessions()  # not renamed


def test_mon_drift_rename_failure_is_caught(iso, monkeypatch):
    # the reconcile rename can still refuse for a VALID name; the heal catches it and must not
    # crash the pass
    name = iso.name("fdrift2")
    iso.write_mapping(name, uuid="22222222-2222-4222-8222-222222222222", engine="claude")
    monkeypatch.setattr(M, "_latest_title", lambda cfg, m: iso.name("newtitle"))
    monkeypatch.setattr(M, "rename_session", lambda *a, **k: (_ for _ in ()).throw(OSError("x")))

    class _W:
        def has_live(self, n):
            return False

    now = time.time()
    M.check_title_drift(iso.cfg, _W(), name, now)
    M.check_title_drift(iso.cfg, _W(), name, now + 600)  # no raise


# ══════════════════════════════════════════════════════════════════════════
# monitor.py — reaper / lock / run edges (unit tier)
# ══════════════════════════════════════════════════════════════════════════
def test_mon_latest_title_empty_uuid(iso):
    # defensive early return for an empty uuid (monitor.py:118)
    assert M._latest_title(iso.cfg, "") == ""


class _AttachedTmux:
    def is_attached(self, name):
        return True  # a human is watching


def test_mon_reap_ok_attached_session_blocked(iso):
    # RP-11: an attached client blocks the reap (monitor.py:211)
    cfg = iso.cfg
    name = iso.name("watched")
    iso.write_mapping(name, uuid=FORCED, engine="claude")
    world = FakeWorld(cfg)
    world.tmux = _AttachedTmux()
    assert M.reap_ok(cfg, world, name, protect=()) is False


class _KillFailTmux:
    """A tmux double whose kill-session fails (models a session that vanished
    between the idle check and the kill) — deterministically exercises the
    kill-returned-False branch without a real race."""

    def pane_dead(self, name):
        return False  # #112: a live pane -- classify asks this before it reads the text

    def capture_pane_esc(self, name):
        return ""  # no styled input in this double; preserve conservative classification

    def cursor(self, name):
        return None  # #15: no cursor data -> callers stay conservative

    def __init__(self, name, now):
        self._name = name
        self._now = now

    def list_session_names(self):
        return [self._name]

    def capture_pane(self, name, *a, **k):
        return "❯"  # ready marker -> classify() == 'idle'

    def window_activity(self, name):
        return int(self._now - 10_000)  # long idle -> reap_due True

    def is_attached(self, name):
        return False

    def kill_session(self, name):
        return False  # the kill fails


class _StubWorld:
    def __init__(self, cfg, tmux):
        self.cfg = cfg
        self.tmux = tmux

    def has_live(self, name):
        return False  # pragma: no cover  # defensive-unreachable


def test_mon_reap_kill_failure_not_marked_reaped(iso):
    # reap eligible + reap='on', but kill_session returns False -> the log/print
    # /mark-reaped block is skipped (monitor.py:322->252); state stays 'idle'.
    cfg = iso.cfg
    name = iso.name("killfail")
    iso.write_mapping(name, uuid=FORCED, engine="claude")
    now = 1_000_000.0
    world = _StubWorld(cfg, _KillFailTmux(name, now))
    res = M.monitor_pass(cfg, world, reap="on", after=1.0, now=now, out=io.StringIO())
    assert res.get(name) == "idle"  # NOT 'reaped' — the kill failed


def test_mon_second_monitor_instance_refused(iso):
    # MON-13: a second concurrent monitor cannot acquire the flock and refuses
    # (monitor.py:360-362).
    cfg = iso.cfg
    lock = M._acquire_monitor_lock(cfg)  # first holder
    try:
        with pytest.raises(CctError) as e:
            M._acquire_monitor_lock(cfg)  # second -> contention
        assert "another monitor is already running" in str(e.value)
    finally:
        lock.close()


def test_mon_run_once_with_explicit_after_and_protect(iso):
    # run(once=True) with after/protect passed non-None exercises the
    # skip-the-default branches (monitor.py:394->396, 396->398) and the once
    # path (404-407).
    cfg = iso.cfg
    world = FakeWorld(cfg)  # no live sessions -> an empty, harmless pass
    assert M.run(cfg, world, once=True, after=1.0, protect=(iso.name("prot"),)) == 0


def test_mon_run_loop_body_executes_once(iso, monkeypatch):
    # the non-once branch: header print + the while-loop body + sleep
    # (monitor.py:408-411). A patched sleep breaks out after one iteration.
    cfg = iso.cfg
    world = FakeWorld(cfg)

    class _Stop(Exception):
        pass

    seen, slept = [], []
    monkeypatch.setattr(M, "monitor_pass", lambda *a, **k: seen.append(True) or {})

    def _fake_sleep(secs):
        slept.append(secs)
        raise _Stop

    monkeypatch.setattr(M.time, "sleep", _fake_sleep)
    with pytest.raises(_Stop):
        M.run(cfg, world, once=False, interval=0.01)
    assert seen == [True] and slept == [0.01]  # one loop body, then the sleep


def test_retag_fleet_skips_a_paneless_identity(iso):
    # CALLS r2 finding 1 (MUST): a kind=call identity never follows a fleet rename — its
    # mapping AND its roster row keep the old fleet (they must not diverge), so the old
    # fleet's members keep sending to exactly the registered reply target.
    from cct import headless as _headless

    call = iso.name("call-tag")
    hosted = iso.name("hosted-tag")
    os.makedirs(os.path.join(iso.agent_root, "repo-tag"), exist_ok=True)
    iso.write_mapping(call, kind="call", uuid="", cwd="", fleet="oldf")
    iso.write_mapping(hosted, uuid="u-tag", cwd=iso.agent_root, fleet="oldf")
    registry.upsert(iso.cfg, "repo-tag", call, fleet="oldf", session_id="", cwd="")
    registry.upsert(iso.cfg, "repo-tag", hosted, fleet="oldf", session_id="s", cwd=iso.agent_root)
    _retag_fleet(iso.cfg, "oldf", "newf")
    assert mapping_mod.load(iso.cfg, call)["fleet"] == "oldf"  # the pane-less one stays
    assert mapping_mod.load(iso.cfg, hosted)["fleet"] == "newf"  # the hosted one follows
    rows = registry.load(iso.cfg, "repo-tag")["agents"]
    by_name = {e.get("name"): e for e in rows.values()}
    assert by_name[call]["fleet"] == "oldf" and by_name[hosted]["fleet"] == "newf"
    assert _headless.is_headless_name(iso.cfg, call)  # untouched, still registered


def test_rename_fleet_says_it_kept_the_paneless_member(iso):
    # CALLS r3 finding 5: the pane-less identity is never renamed and never retagged — the
    # summary must SAY so, not count it as a moved member.
    buf = io.StringIO()
    call = iso.name("call-rf")
    hosted = iso.name("oldf-host")
    iso.write_mapping(call, kind="call", uuid="", cwd="", fleet="oldf")
    iso.write_mapping(hosted, uuid="u-rf", cwd=iso.agent_root, fleet="oldf")
    os.makedirs(os.path.join(iso.agent_root, "repo-rf"), exist_ok=True)
    registry.upsert(iso.cfg, "repo-rf", call, fleet="oldf", session_id="", cwd="")
    registry.upsert(iso.cfg, "repo-rf", hosted, fleet="oldf", session_id="s", cwd=iso.agent_root)
    assert rename_fleet(iso.cfg, FakeWorld(iso.cfg), "oldf", "newf", out=buf, dry_run=True) == 0
    text = buf.getvalue()
    assert f"kept {call} (pane-less; fleet fixed at registration" in text
    assert "no 'oldf' prefix; fleet-retag only" in text  # the hosted member: its own line


def test_registry_sweeps_skip_a_bad_entry_and_touch_only_their_rows(iso):
    """FLT-06: the rewrite and the member scan both pass over an entry that is no object."""
    iso.repo("sweep")
    reg = registry.path(iso.cfg, iso.name("sweep"))
    agents = {
        "junk": "text",
        "u1": {"name": "in-a", "fleet": "old"},
        "u2": {"name": "out-b", "fleet": "keep"},
    }
    with open(reg, "w") as fh:
        json.dump({"version": 4, "agents": agents}, fh)
    assert _fleet_members(iso.cfg, "old") == ["in-a"]
    _retag_fleet(iso.cfg, "old", "new")
    assert [r["fleet"] for r in registry.load_path(reg)["agents"].values() if r != "text"] == [
        "new",
        "keep",
    ]
