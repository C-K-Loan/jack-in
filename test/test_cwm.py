"""CWM: the compat-symlink cwd migration (`cct migrate-cwds`), architect ruling 2026-11-09.

The reorg left a compat symlink at every old depth-1 project path, so cwds stored before the
move still resolve while naming a project that is no longer where they say it is. This unit
repoints them at their realpath through the stores' own write paths, dry-run by default.

WHY A STRING REWRITE IS SAFE FOR REVIVE, which was the brief's open question: measured, not
reasoned. `cct`'s resume argv is `claude --resume <uuid>` with no path in it, and a real probe
conversation resumed from an unrelated directory appended to its ORIGINAL transcript under one
sessionId without creating a second project dir. `_scripts/real_engine_revive.py` is that probe
as a re-runnable script; cwm_10 below is its gate-cheap half on the dummy engine.
"""

from __future__ import annotations

import io
import json
import os

import pytest
from conftest import wait_for

from cct import cwdmig, journal, mapping, names, registry
from cct import orgs as orgs_mod
from cct.config import Config
from cct.errors import CctError


def _linked_project(iso, org="cct", proj="swarm-board"):
    """A real `<root>/<org>/<proj>` plus the compat symlink `<root>/<proj>` that the reorg left.

    Only ever under `iso.agent_root`: the X-07 sandbox, never the real ~/Agent.
    """
    real = os.path.join(iso.agent_root, org, proj)
    os.makedirs(real, exist_ok=True)
    link = os.path.join(iso.agent_root, proj)
    os.symlink(os.path.join(org, proj), link)
    return link, real


def _orgs(iso, rows=None):
    """An orgs.json in the SANDBOX cct dir plus the org folders it names (never real ~/Agent)."""
    rows = (
        rows
        if rows is not None
        else [{"org": "CCT", "folder": "cct", "fleets": ["swarm-dashboard"]}]
    )
    os.makedirs(iso.cct_dir, exist_ok=True)
    with open(os.path.join(iso.cct_dir, "orgs.json"), "w") as fh:
        json.dump({"v": 1, "orgs": rows}, fh)
    for row in rows:
        os.makedirs(
            os.path.join(iso.agent_root, row.get("folder") or row["org"].lower()), exist_ok=True
        )
    return Config.from_env(iso.env)


def _write_orgs_file(cfg, rows):
    """Hand-write the SANDBOX's orgs.json, to make the mirror disagree with the DB on purpose."""
    os.makedirs(cfg.cct_dir, exist_ok=True)
    with open(orgs_mod.path(cfg), "w") as fh:
        json.dump({"v": 1, "orgs": rows}, fh)


def _transcript_lines(iso, raw):
    """A transcript for a fresh uuid whose body is exactly `raw`: crafted, not seeded."""
    uuid, p = iso.seed_transcript(iso.agent_root)
    with open(p, "w") as fh:
        fh.write(raw)
    return uuid


def _drift_mirror(cfg, name, cwd):
    """Make the legacy mirror disagree with the v2 record, the way the live store does."""
    raw = json.load(open(mapping.path(cfg, name)))
    raw["cwd"] = cwd
    with open(mapping.path(cfg, name), "w") as fh:
        json.dump(raw, fh)


def test_cwm_04_the_plan_finds_both_stores_and_applying_it_twice_changes_nothing(iso):
    """Idempotent BY CONSTRUCTION: every class is defined by the stored string DIFFERING from
    its target, so a second run plans nothing.

    Both stores in one plan, and both halves of the ownership split in one run: the at-root rows
    are written, the relocate-owned row beside them is reported and left for `cct relocate`.
    """
    cfg = _orgs(iso)
    org = os.path.join(iso.agent_root, "cct")
    link, real = _linked_project(iso, proj="moved-away")
    iso.write_mapping(
        iso.name("m1"), cwd=iso.agent_root, fleet="swarm-dashboard", project="", uuid="u-cwm04"
    )
    iso.write_mapping(iso.name("m1b"), cwd=link, uuid="u-cwm04b")
    registry.upsert(
        cfg, "reg-proj", "agent-1", cwd=iso.agent_root, session_id="s-1", fleet="swarm-dashboard"
    )

    # the registry lands under its org now (F2), so its own row resolves to the PROJECT dir --
    # the narrower true answer -- while the mapping, which records no project, gets the folder
    reg_dir = os.path.join(org, "reg-proj")
    planned = cwdmig.plan(cfg)
    assert sorted((c.store, c.cls, c.new) for c in planned) == sorted(
        [
            ("mapping", "at-root/fleet", org),
            ("mapping", "relocate-owned", real),
            ("registry", "at-root/fleet", reg_dir),
        ]
    ), planned

    assert cwdmig.run(cfg, apply=True) == 0
    assert mapping.load_listing(cfg, iso.name("m1"))["cwd"] == org
    rows = registry.load_path(registry.path(cfg, "reg-proj", "swarm-dashboard"))["agents"]
    assert rows["s-1"]["cwd"] == reg_dir
    assert mapping.load_listing(cfg, iso.name("m1b"))["cwd"] == link  # relocate's row, untouched

    assert [c.cls for c in cwdmig.plan(cfg)] == ["relocate-owned"]  # nothing of ours is left
    assert cwdmig.run(cfg, apply=True) == 0


def test_cwm_05_a_dry_run_writes_nothing_at_all(iso):
    """The default. Byte-compared, because "nothing written" is the whole promise of a dry run."""
    cfg = _orgs(iso)
    name = iso.name("m2")
    iso.write_mapping(name, cwd=iso.agent_root, fleet="swarm-dashboard", uuid="u-cwm05")
    registry.upsert(
        cfg, "swarm-board", "agent-2", cwd=iso.agent_root, session_id="s-2", fleet="swarm-dashboard"
    )

    before = {
        p: open(p, "rb").read()
        for p in (mapping.path(cfg, name), registry.path(cfg, "swarm-board"))
    }
    r = iso.run("migrate-cwds", check=0)
    assert "dry run (use --apply)" in r.stdout and "1 mapping + 1 registry" in r.stdout
    assert all(open(p, "rb").read() == b for p, b in before.items())


def test_cwm_06_a_cwd_whose_realpath_is_gone_is_reported_and_left_alone(iso):
    """A dangling compat link resolves to nothing, and a path that reads as nothing is worse.

    Measured on the live store first: 22 of 404 stored values are exactly this, all of them
    projects deleted after the move. Deciding a dead session is not this command's job.
    """
    cfg = Config.from_env(iso.env)
    link = os.path.join(iso.agent_root, "vanished")
    os.symlink(os.path.join(iso.agent_root, "cct", "never-made"), link)
    name = iso.name("m3")
    iso.write_mapping(name, cwd=link, uuid="u-cwm06")

    (c,) = cwdmig.plan(cfg)
    assert c.skip == "the realpath does not exist" and c.store == "mapping"
    assert c.cls == "relocate-owned"
    cwdmig.run(cfg, apply=True)
    assert mapping.load_listing(cfg, name)["cwd"] == link  # untouched


def test_cwm_07_paths_outside_the_agent_root_and_the_roots_own_spelling_are_not_ours(iso):
    """TWO ways a path can look dirty without being part of the reorg.

    A cwd outside the agent root was never a compat spelling. And if the agent ROOT itself is
    reached through a link -- CCT_ROOT under a symlinked home, or any sandbox whose tmpdir is
    one -- then realpath rewrites every child, and a plain inequality would declare the entire
    store dirty and rewrite all of it. Both must plan nothing.
    """
    cfg = Config.from_env(iso.env)
    outside = os.path.join(iso.state_dir, "elsewhere")
    os.makedirs(outside, exist_ok=True)
    iso.write_mapping(iso.name("m4"), cwd=outside, uuid="u-a")
    assert cwdmig.plan(cfg) == []

    # now reach the SAME root through a link and confirm the guard, not the inequality, decides
    alias = os.path.join(iso.state_dir, "root-alias")
    os.symlink(iso.agent_root, alias)
    _, real = _linked_project(iso, org="cct", proj="p7")
    acfg = Config.from_env({**iso.env, "CCT_ROOT": alias})
    iso.write_mapping(iso.name("m5"), cwd=os.path.join(alias, "cct", "p7"), uuid="u-b")
    assert [c for c in cwdmig.plan(acfg) if c.where.endswith("m5")] == []
    assert os.path.realpath(os.path.join(alias, "cct", "p7")) == real  # the link IS live


def test_cwm_08_every_write_is_journaled_by_the_path_that_already_journals_it(iso):
    """A mapping is an identity record (WAL, op `repoint`); a registry row is not (witness).

    The ruling asked for journaled, and the stores already disagree about what that means: one
    has a post-image to replay, the other has no identity at all. Inventing a third mechanism
    for this command would put a second thing in front of `cct verify chain`.
    """
    cfg = _orgs(iso)
    org = os.path.join(iso.agent_root, "cct")
    name = iso.name("m6")
    iso.write_mapping(name, cwd=iso.agent_root, fleet="swarm-dashboard", project="", uuid="u-cwm08")
    registry.upsert(
        cfg, "reg-six", "agent-6", cwd=iso.agent_root, session_id="s-6", fleet="swarm-dashboard"
    )

    before = len(journal.read_events(cfg))
    cwdmig.run(cfg, apply=True)
    events = journal.read_events(cfg)[before:]
    ops = [e.get("op") for e in events]
    assert "repoint" in ops, ops  # the mapping, through set_fields' WAL
    ann = [e for e in events if e.get("op") == cwdmig.ANNOTATION_OP]
    rows = [{"agent": "s-6", "old": iso.agent_root, "new": os.path.join(org, "reg-six")}]
    assert len(ann) == 1 and ann[0]["rows"] == rows, ann
    assert "post_image" not in ann[0]  # witness-only: nothing for the determinism compare


def test_cwm_09_a_mirror_that_disagrees_with_its_record_is_reported_not_overwritten(iso):
    """Measured on the live store: two sessions whose v2 record holds the BARE AGENT ROOT while
    the legacy mirror still remembers the project they ran in.

    The record wins by contract, so repointing the mirror would resurrect a value the
    authoritative view does not have. Reporting it is the whole fix: the alternative is a string
    that stays in the store with nothing ever naming it.
    """
    link, real = _linked_project(iso)
    cfg = Config.from_env(iso.env)
    name = iso.name("m7")
    iso.write_mapping(name, cwd=iso.agent_root, uuid="u-cwm09")
    mapping.set_fields(cfg, name, cwd=iso.agent_root)  # make the v2 record the authority
    raw = json.load(open(mapping.path(cfg, name)))
    raw["cwd"] = link  # the mirror drifts back to the compat spelling
    with open(mapping.path(cfg, name), "w") as fh:
        json.dump(raw, fh)

    rows = [x for x in cwdmig.plan(cfg) if x.where == name]
    (mir,) = [x for x in rows if x.cls == "evidence/mirror"]
    assert mir.old == link and mir.new == real
    assert "the v2 record (authoritative) says" in mir.skip and iso.agent_root in mir.skip
    # and the RECORD's own row is still reported beside it: one must not hide the other, which
    # is what an earlier cut did (it returned the first row it found and dropped the mirror).
    (rec,) = [x for x in rows if x.cls != "evidence/mirror"]
    assert rec.old == iso.agent_root and rec.cls == "at-root/undecidable"
    cwdmig.run(cfg, apply=True)
    assert json.load(open(mapping.path(cfg, name)))["cwd"] == link  # NOT rewritten


def test_cwm_10_a_migrated_session_still_resumes_the_same_conversation(iso):
    """The brief's requirement -- "revive must still find each conversation" -- on the dummy.

    The transcript stays in the project dir the OLD cwd encodes, which is exactly the case the
    `resume_cwd_for` docstring warns about. It resumes anyway, because the resume argv carries
    the uuid and not a path. `_scripts/real_engine_revive.py` is the same assertion against the
    real claude, kept out of the suite so the gate spends no tokens.
    """
    cfg = _orgs(iso)
    org = os.path.join(iso.agent_root, "cct")
    name = iso.name("rev")
    uuid, jf = iso.seed_transcript(iso.agent_root, title=name)  # encoded from the OLD cwd
    iso.write_mapping(  # CCT_ENGINE_CMD_CLAUDE=dummy
        name, cwd=iso.agent_root, fleet="swarm-dashboard", project="", uuid=uuid, engine="claude"
    )

    assert cwdmig.run(cfg, apply=True) == 0
    assert mapping.load_listing(cfg, name)["cwd"] == org

    assert iso.launch_or_none(uuid) is None  # the resume must create a fresh launch record
    iso.run(name, "--detach", check=0)
    launch = wait_for(lambda: iso.launch_or_none(uuid), desc="resume after migration")
    assert launch["resumed"], launch
    assert launch["cwd"] == org, launch  # launched at the repointed cwd
    assert os.path.isfile(jf)  # and the transcript was not moved to get there


def test_cwm_11_every_class_has_a_place_in_the_plan_file(iso):
    """PLAN_ORDER drives the sections, so a new class with no row there would go unreported."""
    assert sorted(cwdmig.PLAN_ORDER) == sorted(cwdmig.CLASSES)
    assert set(cwdmig.CLASSES) >= cwdmig.APPLIED
    # the decision rows come FIRST: they are what travels to USER
    assert cwdmig.PLAN_ORDER[0] == "at-root/undecidable"


def test_cwm_12_a_cwd_at_the_root_is_placed_by_its_fleet_then_by_its_project(iso):
    """Requirement (b): the derivable half, and the project dir beats the org folder."""
    cfg = _orgs(iso)
    org = os.path.join(iso.agent_root, "cct")
    iso.write_mapping(iso.name("f1"), cwd=iso.agent_root, fleet="swarm-dashboard", uuid="u-f1")
    (c,) = [x for x in cwdmig.plan(cfg) if x.where == iso.name("f1")]
    assert (c.cls, c.new) == ("at-root/fleet", org)  # no project dir yet: the org folder

    # with the project directory present, THAT is the answer -- the narrower true one
    os.makedirs(os.path.join(org, "swarm-board"))
    iso.write_mapping(
        iso.name("f2"), cwd=iso.agent_root, fleet="swarm-dashboard", project="swarm-board"
    )
    (c,) = [x for x in cwdmig.plan(cfg) if x.where == iso.name("f2")]
    assert (c.cls, c.new) == ("at-root/fleet", os.path.join(org, "swarm-board"))

    # no fleet at all, but exactly one org folder holds a dir of that project's name
    iso.write_mapping(iso.name("f3"), cwd=iso.agent_root, project="swarm-board")
    (c,) = [x for x in cwdmig.plan(cfg) if x.where == iso.name("f3")]
    assert (c.cls, c.new) == ("at-root/project", os.path.join(org, "swarm-board"))

    assert cwdmig.run(cfg, apply=True) == 0
    assert mapping.load_listing(cfg, iso.name("f1"))["cwd"] == org


def test_cwm_13_a_cwd_at_the_root_that_nothing_places_is_a_decision_not_a_guess(iso):
    """Requirement (b): the other half. 179 live mappings land here, so it must NOT guess."""
    cfg = _orgs(iso)
    name = iso.name("u1")
    iso.write_mapping(name, cwd=iso.agent_root, fleet="nobody-owns-me", uuid="u-u1")
    (c,) = [x for x in cwdmig.plan(cfg) if x.where == name]
    assert c.cls == "at-root/undecidable"
    assert c.new == ""  # NEVER guessed
    assert c.fleet == "nobody-owns-me" and c.last_active > 0  # the fields the decision list needs
    assert not cwdmig._eligible(c)  # --apply cannot touch it

    out = io.StringIO()
    cwdmig.run(cfg, apply=True, out=out)
    assert mapping.load_listing(cfg, name)["cwd"] == iso.agent_root  # untouched
    assert "HOLD at-root/undecidable" in out.getvalue()


def test_cwm_14_the_conversations_own_cwd_is_reported_as_evidence_never_applied(iso):
    """A transcript that recorded a real directory is the best information there is -- and it is
    still not a derivation, so it goes on the list for USER instead of into the store."""
    cfg = _orgs(iso)
    _link, real = _linked_project(iso)
    name, uuid = iso.name("t1"), "u-cwm14"
    iso.write_mapping(name, cwd=iso.agent_root, uuid=uuid, engine="claude")
    iso.seed_transcript(real, uuid=uuid)
    (c,) = [x for x in cwdmig.plan(cfg) if x.where == name]
    assert (c.cls, c.new) == ("evidence/transcript", real)
    assert not cwdmig._eligible(c) and "not a derivation" in c.skip
    cwdmig.run(cfg, apply=True)
    assert mapping.load_listing(cfg, name)["cwd"] == iso.agent_root  # evidence does not write


def test_cwm_15_the_plan_file_leads_with_the_decision_rows_and_names_the_fix(iso):
    """Requirement (b)'s deliverable: the file the architect takes to USER."""
    cfg = _orgs(iso)
    _link, real = _linked_project(iso)
    iso.write_mapping(iso.name("p1"), cwd=iso.agent_root, fleet="nobody", uuid="u-p1")
    iso.write_mapping(iso.name("p2"), cwd=iso.agent_root, fleet="swarm-dashboard", uuid="u-p2")
    iso.write_mapping(iso.name("p3"), cwd=iso.agent_root, uuid="u-p3", engine="claude")
    iso.seed_transcript(real, uuid="u-p3")
    dest = os.path.join(iso.agent_root, "cct", "plan.txt")
    path = cwdmig.write_plan(cfg, cwdmig.plan(cfg), dest)
    body = open(path).read()
    # decision section first, before the mechanical ones
    assert body.index("## at-root/undecidable") < body.index("## at-root/fleet")
    (row,) = [ln for ln in body.splitlines() if iso.name("p1") in ln]
    assert "fleet=nobody" in row and "last-active=" in row and "proposed=-" in row
    # the evidence row carries the exact command that acts on it
    assert f"cct repoint {iso.name('p3')} {real} --apply" in body
    assert cwdmig.write_plan(cfg, [], dest)  # an empty plan still writes a readable file

    with pytest.raises(CctError) as e:
        cwdmig.write_plan(cfg, [], os.path.join(iso.agent_root, "nope", "plan.txt"))
    assert "directory does not exist" in str(e.value)


def test_cwm_16_applying_the_plan_never_stomps_a_session_that_moved_meanwhile(iso):
    """The plan is a snapshot of a LIVE store. A blind `cwd=` write would overwrite the value a
    session chose for itself between the survey and the write."""
    link, real = _linked_project(iso)
    cfg = _orgs(iso)
    moved, still = iso.name("r1"), iso.name("r2")
    iso.write_mapping(moved, cwd=link, uuid="u-r1")
    iso.write_mapping(still, cwd=link, uuid="u-r2")
    planned = cwdmig.plan(cfg)

    elsewhere = os.path.join(iso.agent_root, "cct", "elsewhere")
    os.makedirs(elsewhere)
    mapping.set_fields(cfg, moved, cwd=elsewhere)  # the session moves itself, after the survey

    out = io.StringIO()
    did, raced = cwdmig._apply_mappings(cfg, [c for c in planned if c.store == "mapping"])
    assert (did, raced) == (1, 1)
    assert mapping.load_listing(cfg, moved)["cwd"] == elsewhere  # their value wins
    assert mapping.load_listing(cfg, still)["cwd"] == real
    # and the CAS itself declines, not just the re-read in front of it
    assert cwdmig._cas(link, real)({"cwd": elsewhere}) == {}
    assert cwdmig._cas(link, real)({"cwd": link}) == {"cwd": real}
    cwdmig.run(cfg, apply=True, out=out)


def test_cwm_17_repoint_is_a_dry_run_until_applied_and_then_idempotent(iso):
    """Requirement (a): the supported verb. Records only, journaled, dry-run by default."""
    cfg = _orgs(iso)
    target = os.path.join(iso.agent_root, "cct", "swarm-board")
    os.makedirs(target)
    name = iso.name("rp")
    iso.write_mapping(name, cwd=iso.agent_root, uuid="u-rp", fleet="swarm-dashboard")
    registry.upsert(cfg, "swarm-board", name, cwd=iso.agent_root, session_id="u-rp")

    out = io.StringIO()
    assert cwdmig.repoint(cfg, name, target, out=out) == 0
    assert "dry run (use --apply)" in out.getvalue()
    assert mapping.load_listing(cfg, name)["cwd"] == iso.agent_root  # nothing written

    before = len(journal.read_events(cfg))
    out = io.StringIO()
    assert cwdmig.repoint(cfg, name, target, apply=True, out=out) == 0
    assert mapping.load_listing(cfg, name)["cwd"] == target
    assert "running pane keeps its old cwd" in out.getvalue()
    ops = [e.get("op") for e in journal.read_events(cfg)[before:]]
    assert "repoint" in ops and cwdmig.ANNOTATION_OP in ops, ops
    # the registry row followed, so the fleet view stops showing a path nothing will launch in
    assert registry.load(cfg, "swarm-board")["agents"]["u-rp"]["cwd"] == target

    out = io.StringIO()
    assert cwdmig.repoint(cfg, name, target, apply=True, out=out) == 0  # idempotent
    assert "already records" in out.getvalue()


def test_cwm_18_repoint_refuses_a_target_a_session_could_not_work_in(iso):
    """Writing down an unusable cwd is the bug this unit exists to remove, so the verb cannot
    be the thing that creates one."""
    cfg = _orgs(iso)
    name = iso.name("rf")
    iso.write_mapping(name, cwd=iso.agent_root, uuid="u-rf")
    good = os.path.join(iso.agent_root, "cct")

    for bad, want in [
        ("relative/path", "refusing a relative path"),
        (os.path.join(iso.agent_root, "cct", "missing"), "is not a directory"),
        (iso.agent_root, "is the agent root"),
    ]:
        with pytest.raises(CctError) as e:
            cwdmig.repoint(cfg, name, bad)
        assert want in str(e.value), bad
    with pytest.raises(CctError) as e:
        cwdmig.repoint(cfg, iso.name("no-such"), good)
    assert "no session named" in str(e.value)

    os.chmod(good, 0o555)
    try:
        with pytest.raises(CctError) as e:
            cwdmig.repoint(cfg, name, good)
        assert "is not writable" in str(e.value)
    finally:
        os.chmod(good, 0o755)


def test_cwm_19_the_refusal_prints_the_command_that_ends_it(iso):
    """Requirement (c). The chosen behaviour is UNCHANGED from e42dc5d -- warn + org fallback
    where a fleet gives an org, refuse otherwise -- and the refusal now carries the fix.

    Justified by measurement rather than preference: `claude --resume` is uuid-addressed, so a
    refused revive loses nothing but the launch, while a silent third fallback would write a
    directory nobody chose into the record on the next respawn and so manufacture the very data
    this unit removes, on exactly the rows USER has not ruled on yet.
    """
    from cct import lifecycle

    cfg = _orgs(iso)
    org = os.path.join(iso.agent_root, "cct")
    # The sandbox root is WRITABLE, and the gate is keyed on that permission: unlocked, the root
    # is a usable cwd and is handed back untouched. Only the lock turns it into a decision.
    assert lifecycle._usable_cwd(cfg, iso.agent_root, "nobody-owns-me", "") == iso.agent_root

    iso.write_mapping(
        iso.name("dormant-one"), cwd=iso.agent_root, fleet="nobody-owns-me", uuid="u-d1"
    )
    iso.write_mapping(iso.name("no-fleet-one"), cwd=iso.agent_root, fleet="", uuid="u-d2")
    os.chmod(iso.agent_root, 0o555)
    try:
        # derivable: a WARNING and the org folder, never a refusal
        assert lifecycle._usable_cwd(cfg, iso.agent_root, "swarm-dashboard", "", name="w") == org
        with pytest.raises(CctError) as e:
            lifecycle._usable_cwd(
                cfg, iso.agent_root, "nobody-owns-me", "", name=iso.name("dormant-one")
            )
        msg = str(e.value)
        assert f"cct repoint {iso.name('dormant-one')} <dir> --apply" in msg
        assert "addressed by uuid, so nothing is lost" in msg
        assert "cct org add-fleet <Org> nobody-owns-me" in msg  # the named fleet, not <fleet>
        # cct-7: with no name, or a name that has no record (a fresh spawn), `cct repoint`
        # would answer "no such session" -- so the hint is not offered, and the text says why.
        for nm in ("", "never-recorded"):
            with pytest.raises(CctError) as e:
                lifecycle._usable_cwd(cfg, iso.agent_root, "nobody-owns-me", "", name=nm)
            msg = str(e.value)
            assert "cct repoint" not in msg and "<session>" not in msg
            assert "re-spawn with --cwd <dir>" in msg
            assert "nothing to repoint" in msg

        # REVIEWER C5. This is the text 190 refusing sessions read, so it says each thing once
        # and offers only what can be acted on. With NO fleet -- which is every row on the
        # decision list, and the only way to reach this refusal with no org at all -- the
        # `add-fleet` line has no fleet to fill in, and `where` has already named the locked
        # path, which the sentence then repeated.
        with pytest.raises(CctError) as e:
            lifecycle._usable_cwd(cfg, iso.agent_root, "", "", name=iso.name("no-fleet-one"))
        msg = str(e.value)
        assert "cct org add-fleet" not in msg
        assert msg.count(iso.agent_root) == 1, msg
        assert (
            f"cct repoint {iso.name('no-fleet-one')} <dir> --apply" in msg
        )  # what DOES work, still there
    finally:
        os.chmod(iso.agent_root, 0o755)


def test_cwm_20_the_two_verbs_are_reachable_and_argument_checked(iso):
    """Both are in the command registry, so a typo is a usage error and never an agent spawn."""
    cfg = _orgs(iso)
    org = os.path.join(iso.agent_root, "cct")
    name = iso.name("cli")
    iso.write_mapping(name, cwd=iso.agent_root, fleet="swarm-dashboard", project="", uuid="u-cli")

    # RESERVED like `migrate-ids` and `relocate` are, so neither word can become a session
    # name and the resolver never has to choose between a verb and an agent.
    assert names.is_reserved("migrate-cwds") and names.is_reserved("repoint")

    r = iso.run("migrate-cwds", check=0)
    assert "dry run (use --apply)" in r.stdout
    assert mapping.load_listing(cfg, name)["cwd"] == iso.agent_root  # read-only

    dest = os.path.join(iso.agent_root, "plan.txt")
    r = iso.run("migrate-cwds", "--out", dest, check=0)
    assert f"plan written to {dest}" in r.stdout and os.path.exists(dest)
    assert iso.run("migrate-cwds", "--out").returncode != 0  # a flag with no value
    assert iso.run("migrate-cwds", "--bogus").returncode != 0

    r = iso.run("migrate-cwds", "--apply", check=0)
    assert mapping.load_listing(cfg, name)["cwd"] == org

    assert iso.run("repoint").returncode != 0  # ACTION-CARRYING: no args is a usage error
    assert iso.run("repoint", name).returncode != 0
    target = os.path.join(org, "elsewhere")
    os.makedirs(target)
    r = iso.run("repoint", name, target, "--apply", check=0)
    assert "now records" in r.stdout
    assert mapping.load_listing(cfg, name)["cwd"] == target

    # the same argv shapes AT THE HANDLER (test_cov_cli's convention): a subprocess's exit
    # code cannot say which branch refused, and the parse is where the two verbs differ.
    from cct import cli

    assert cli.cmd_migrate_cwds(cfg, []) == 0  # dry run is the default
    assert cli.cmd_migrate_cwds(cfg, ["--out", dest]) == 0
    assert cli.cmd_migrate_cwds(cfg, ["--apply"]) == 0
    for argv in (["--out"], ["--out", dest, "extra"], ["--bogus"], [dest]):
        with pytest.raises(CctError) as e:
            cli.cmd_migrate_cwds(cfg, argv)
        assert "usage: cct migrate-cwds" in str(e.value), argv
    for argv in ([], [name], [name, target, "extra"]):
        with pytest.raises(CctError) as e:
            cli.cmd_repoint(cfg, argv)
        assert "usage: cct repoint" in str(e.value), argv
    assert cli.cmd_repoint(cfg, [name, org]) == 0  # dry run
    assert mapping.load_listing(cfg, name)["cwd"] == target
    assert cli.cmd_repoint(cfg, [name, org, "--apply"]) == 0
    assert mapping.load_listing(cfg, name)["cwd"] == org


def test_cwm_21_a_compat_symlink_row_is_handed_to_relocate_not_rewritten(iso):
    """`cct relocate` (#151) owns a tree that MOVED, and does the half a record rewrite cannot.

    Measured before deciding: 30 of the 31 remaining old spellings on this host still have their
    Claude project directory at the OLD encoding and not one of the realpath targets has one, so
    repointing the record alone would strand the transcripts. A second mechanism for the same
    job would also make the store's history tell two stories, and relocate is already draining
    them (397 rows to 46 while infra-master ran it over 41 links).
    """
    link, real = _linked_project(iso, proj="was-moved")
    cfg = _orgs(iso)
    name = iso.name("rel")
    iso.write_mapping(name, cwd=link, uuid="u-rel")

    (c,) = [x for x in cwdmig.plan(cfg) if x.where == name]
    assert c.cls == "relocate-owned" and c.new == real
    assert not cwdmig._eligible(c)  # reported, never written
    assert "relocate-owned" not in cwdmig.APPLIED

    out = io.StringIO()
    cwdmig.run(cfg, apply=True, out=out)
    assert mapping.load_listing(cfg, name)["cwd"] == link  # untouched by --apply
    assert "HOLD relocate-owned" in out.getvalue()

    dest = os.path.join(iso.agent_root, "cct", "plan.txt")
    body = open(cwdmig.write_plan(cfg, cwdmig.plan(cfg), dest)).read()
    assert f"cct relocate {link} {real}" in body  # the command that owns it, spelled out
    assert f"cct repoint {name}" not in body  # and NOT ours

    # ONE command per directory, not per row: relocate takes the whole tree and every
    # mapping under it, so a second session on the same link adds a row and no second
    # command. Printing it twice would read as twice the work there is.
    second = iso.name("rel2")
    iso.write_mapping(second, cwd=link, uuid="u-rel2")
    body = open(cwdmig.write_plan(cfg, cwdmig.plan(cfg), dest)).read()
    assert body.count(f"# fix with: cct relocate {link} {real}") == 1
    assert name in body and second in body  # both rows, one command
    assert "\tblocked=-" in body  # nothing blocking these two, and the field says so

    # REVIEWER C3: THE CAVEAT TRAVELS WITH THE COMMAND. `skip` was printed on the console and
    # dropped from the file that actually reaches USER, so a row whose realpath does not exist
    # shipped a `cct relocate` that refuses on sight (22 of 43 rows when the reviewer surveyed)
    # with nothing in the artifact saying why.
    dangling = os.path.join(iso.agent_root, "gone-proj")
    os.symlink(os.path.join("cct", "never-created"), dangling)
    third = iso.name("rel3")
    iso.write_mapping(third, cwd=dangling, uuid="u-rel3")
    (d,) = [c for c in cwdmig.plan(cfg) if c.where == third]
    assert d.skip == "the realpath does not exist"
    body = open(cwdmig.write_plan(cfg, cwdmig.plan(cfg), dest)).read()
    assert f"\tblocked={d.skip}" in body
    assert f"# NOT RUNNABLE AS IT STANDS: {d.skip}\n\t# fix with: cct relocate {dangling}" in body


def test_cwm_22_a_v2_only_record_is_dated_unknown_and_a_blank_cwd_is_not_ours(iso):
    """Two store shapes the live survey meets that the happy path never does.

    `all_names` lists a V2-ONLY name (its legacy mirror deleted out-of-band), so the file the
    date comes from is not there: the row is still worth reporting, dated `unknown` rather than
    dropped, because name and fleet are what a decision row is read for. And a record with NO
    cwd is not part of the reorg at all -- F1's count started by mistaking those for the whole
    exposure -- so it must plan nothing.
    """
    cfg = _orgs(iso)
    v2, blank = iso.name("v2only"), iso.name("blank")
    iso.write_id_record(v2, mirror=False, cwd=iso.agent_root, fleet="swarm-dashboard")
    iso.write_mapping(blank, cwd="", uuid="u-blank")

    rows = cwdmig.plan(cfg)
    assert [c for c in rows if c.where == blank] == []  # no cwd, nothing to repoint
    (c,) = [c for c in rows if c.where == v2]
    assert (c.cls, c.new) == ("at-root/fleet", os.path.join(iso.agent_root, "cct"))
    assert c.last_active == 0.0 and cwdmig._day(c.last_active) == "unknown"

    body = open(cwdmig.write_plan(cfg, rows, os.path.join(iso.agent_root, "cct", "p22.txt"))).read()
    assert f"{v2}\tfleet=swarm-dashboard\tlast-active=unknown" in body


def test_cwm_23_a_project_the_org_folder_does_not_hold_falls_back_to_the_folder(iso):
    """The fleet PLACES a session; its project only narrows the answer inside that org folder.

    A `project` that names no directory there (renamed, never created, or a label rather than a
    tree) must not produce a path that does not exist -- `--apply` would then write a cwd no
    session can launch in, which is the defect this unit exists to remove.
    """
    cfg = _orgs(iso)
    name = iso.name("pf")
    iso.write_mapping(
        name, cwd=iso.agent_root, fleet="swarm-dashboard", project="not-a-dir-here", uuid="u-pf"
    )
    (c,) = [x for x in cwdmig.plan(cfg) if x.where == name]
    assert (c.cls, c.new) == ("at-root/fleet", os.path.join(iso.agent_root, "cct"))
    assert os.path.isdir(c.new)  # a written cwd is always a directory that is there


def test_cwm_24_the_transcript_reader_takes_the_first_real_cwd_and_nothing_else(iso, monkeypatch):
    """EVIDENCE, read off the FRONT of a file that reaches tens of MB (306 MB in USER's store),
    so at most TRANSCRIPT_SCAN_LINES and only lines that could carry the field.

    Measured: the first `cwd` record sits at line 1..81, modal 4. Every shape below is one the
    live store really holds -- a record without the field, a truncated tail, an unparseable
    line, a non-object record, a blank value, a directory that is gone, and the agent root
    itself (144 of the undecidable transcripts record THAT, which is the problem and not the
    answer) -- and not one of them may be read as a placement.
    """
    cfg = Config.from_env(iso.env)
    _link, real = _linked_project(iso)

    # a short file with no cwd field at all: the read ends at EOF, inside the line budget
    assert cwdmig._transcript_cwd(cfg, {"uuid": _transcript_lines(iso, '{"t":1}\n{"t":2}\n')}) == ""

    # THE BUDGET: 200 other records, and the cwd on line 201 is deliberately not reached
    u = _transcript_lines(iso, '{"t":0}\n' * cwdmig.TRANSCRIPT_SCAN_LINES + '{"cwd": "/tmp"}\n')
    assert cwdmig._transcript_cwd(cfg, {"uuid": u}) == ""

    # junk in front of the answer: unparseable, non-object and blank-value records all skipped
    u = _transcript_lines(
        iso,
        '{"cwd": oops}\n'  # has the field, is not json
        '["cwd"]\n'  # is json, is not an object
        '{"cwd": "   "}\n'  # the field, no value
        + json.dumps({"type": "session-start", "cwd": real + "/"})
        + "\n",
    )
    assert cwdmig._transcript_cwd(cfg, {"uuid": u}) == real  # canonicalised, trailing slash off

    for rec in ({"cwd": os.path.join(iso.agent_root, "cct", "gone")}, {"cwd": iso.agent_root}):
        u = _transcript_lines(iso, json.dumps(rec) + "\n")
        assert cwdmig._transcript_cwd(cfg, {"uuid": u}) == "", rec

    # a transcript it cannot READ is not evidence either. Driven through `locate` with a path
    # that is a DIRECTORY, so the failure is IsADirectoryError and not pinned to a umask.
    d = os.path.join(iso.state_dir, "not-a-file")
    os.makedirs(d, exist_ok=True)
    monkeypatch.setattr(cwdmig.transcripts, "locate", lambda cfg, m: d)
    assert cwdmig._transcript_cwd(cfg, {"uuid": "u-unreadable"}) == ""


def test_cwm_25_a_mirror_is_evidence_only_when_it_still_names_somewhere_else(iso):
    """The mirror is read for ONE case: it remembers a project the authoritative record lost.

    Four mirrors that disagree and say nothing usable add no decision row, because a row whose
    proposal is the root, is outside the reorg, is gone, or is where the record's own row
    already points would be noise in the list that travels to USER.
    """
    cfg = _orgs(iso)
    link, real = _linked_project(iso)
    outside = os.path.join(iso.state_dir, "not-ours")
    os.makedirs(outside, exist_ok=True)
    cases = {
        iso.name("e1"): iso.agent_root,  # the root itself: the problem, not the answer
        iso.name("e2"): outside,  # never a compat spelling
        iso.name("e3"): os.path.join(iso.agent_root, "cct", "vanished"),  # nothing there now
        iso.name("e4"): real,  # the record's own row already proposes it
    }
    for i, (name, mirror_cwd) in enumerate(cases.items()):
        iso.write_mapping(name, cwd=link, uuid=f"u-e{i}")
        mapping.set_fields(cfg, name, cwd=link)  # the v2 record is the authority
        _drift_mirror(cfg, name, mirror_cwd)

    rows = cwdmig.plan(cfg)
    assert [c for c in rows if c.cls == "evidence/mirror"] == []
    for name in cases:
        (c,) = [x for x in rows if x.where == name]
        assert (c.cls, c.new) == ("relocate-owned", real)  # only the record's own row


def test_cwm_26_a_registry_file_is_read_row_by_row_and_only_its_own_rows_count(iso):
    """`agents` holds foreign shapes written by every version that ever ran.

    A row can be junk, carry no cwd, carry one outside the reorg, sit at the root with nothing
    to place it, or reach through a compat symlink -- five verdicts from one file. The file's
    own DIRECTORY stands in for the project, which is measured rather than recorded, and a
    registry in no org folder is exactly the case that has nothing to derive from.
    """
    cfg = _orgs(iso)
    link, real = _linked_project(iso)
    outside = os.path.join(iso.state_dir, "elsewhere-reg")
    os.makedirs(outside, exist_ok=True)
    reg_dir = os.path.join(iso.agent_root, "orphan-proj")  # depth 1, inside no org folder
    os.makedirs(reg_dir, exist_ok=True)
    with open(os.path.join(reg_dir, cfg.registry_file), "w") as fh:
        json.dump(
            {
                "agents": {
                    "junk": "not a dict at all",
                    "no-cwd": {"name": "a"},
                    "outside": {"name": "b", "cwd": outside},
                    "at-root": {"name": "c", "cwd": iso.agent_root},
                    "symlinked": {"name": "d", "cwd": link},
                }
            },
            fh,
        )

    rows = {c.who: c for c in cwdmig.plan(cfg) if c.store == "registry"}
    assert set(rows) == {"at-root", "symlinked"}
    assert (rows["at-root"].cls, rows["at-root"].new) == ("at-root/undecidable", "")
    assert "no fleet or project places this row" in rows["at-root"].skip
    assert (rows["symlinked"].cls, rows["symlinked"].new) == ("relocate-owned", real)


def test_cwm_27_the_registry_write_decides_again_under_its_own_lock(iso):
    """The plan is built OUTSIDE the lock, so the write re-reads and may do nothing.

    A row that changed meanwhile is not ours to rewrite any more, and a file with nothing to do
    is not rewritten at all: a registry's mtime is what a `cct fleet` reader watches, and this
    command must not make 103 files look touched to report that it touched none of them.
    """
    cfg = _orgs(iso)
    org = os.path.join(iso.agent_root, "cct")
    reg_dir = os.path.join(org, "reg-27")
    os.makedirs(reg_dir)
    reg = os.path.join(reg_dir, cfg.registry_file)

    for body in ("[]", '{"agents": []}'):  # not a registry; a registry with no agents mapping
        with open(reg, "w") as fh:
            fh.write(body)
        assert registry.repoint_cwds(reg, {"other": (iso.agent_root, org)}) == []

    with open(reg, "w") as fh:
        json.dump(
            {"agents": {"junk": 1, "other": {"name": "o", "cwd": org}}}, fh
        )  # a row that is not a row, and one whose cwd is not what the plan saw
    before = os.stat(reg).st_mtime_ns
    # four ways the write declines, all four leaving the file alone: the row is not a row, it
    # moved since the snapshot, the key is gone entirely, and the caller named no target.
    asks = {
        "junk": (iso.agent_root, org),
        "other": (iso.agent_root, org),
        "vanished": (iso.agent_root, org),
    }
    assert registry.repoint_cwds(reg, asks) == []
    assert registry.repoint_cwds(reg, {"other": (org, "")}) == []
    assert os.stat(reg).st_mtime_ns == before  # NOT rewritten

    # and the driver reports what it DID: a file it could not touch is not witnessed either.
    c = cwdmig.Change("registry", reg, "other", iso.agent_root, org, "at-root/fleet")
    seen = len(journal.read_events(cfg))
    assert cwdmig._apply_registries(cfg, [c]) == 0
    assert [e for e in journal.read_events(cfg)[seen:] if e.get("op") == cwdmig.ANNOTATION_OP] == []


def test_cwm_28_repoint_claims_only_what_the_store_took(iso, monkeypatch):
    """`repoint` reads, then writes under a lock, so the record can move in between.

    Saying "now records <dir>" after a declined CAS would be a claim about a value that is not
    in the store, which is the one thing a records-only verb must never get wrong. The registry
    half of the same race is quieter: the row is left alone and NOT witnessed, because the
    annotation is a record of a write that happened.
    """
    cfg = _orgs(iso)
    org = os.path.join(iso.agent_root, "cct")
    name = iso.name("cas")
    target, elsewhere = os.path.join(org, "t28"), os.path.join(org, "moved28")
    os.makedirs(target)
    os.makedirs(elsewhere)
    iso.write_mapping(name, cwd=iso.agent_root, uuid="u-cas")
    registry.upsert(cfg, "reg-28", name, cwd=iso.agent_root, session_id="u-cas", fleet="")
    reg = os.path.join(iso.agent_root, "reg-28", cfg.registry_file)
    m = mapping.load_listing(cfg, name)

    # only rows that are THIS session AND carry the cwd being replaced
    with open(reg) as fh:
        d = json.load(fh)
    d["agents"].update(
        {
            "junk": "not a dict",
            "someone-else": {"name": "other-agent", "cwd": iso.agent_root},
            "stale-cwd": {"name": name, "cwd": org},
        }
    )
    with open(reg, "w") as fh:
        json.dump(d, fh)
    assert [c.who for c in cwdmig._rows_matching(reg, name, m, iso.agent_root)] == ["u-cas"]

    real_set = mapping.set_fields
    out = io.StringIO()

    def moves_the_record(cfg_, nm, **kw):
        real_set(cfg_, nm, cwd=elsewhere)  # the session moves itself, inside the window
        return real_set(cfg_, nm, **kw)

    monkeypatch.setattr(cwdmig.mapping_mod, "set_fields", moves_the_record)
    with pytest.raises(CctError) as e:
        cwdmig.repoint(cfg, name, target, apply=True, out=out)
    assert f"moved to {elsewhere!r} while this ran" in str(e.value)
    assert "nothing was changed" in str(e.value)
    assert mapping.load_listing(cfg, name)["cwd"] == elsewhere  # their value, not ours
    assert "now records" not in out.getvalue()
    monkeypatch.undo()

    # now the registry half: the record takes the write, the ROW moved meanwhile. Back to the
    # root first, because that is the cwd the registry row still carries.
    mapping.set_fields(cfg, name, cwd=iso.agent_root)

    def moves_the_row(cfg_, nm, **kw):
        rec = real_set(cfg_, nm, **kw)
        registry.repoint_cwds(reg, {"u-cas": (iso.agent_root, org)})  # a respawn gets there first
        return rec

    monkeypatch.setattr(cwdmig.mapping_mod, "set_fields", moves_the_row)
    seen = len(journal.read_events(cfg))
    assert cwdmig.repoint(cfg, name, target, apply=True, out=out) == 0
    assert mapping.load_listing(cfg, name)["cwd"] == target
    anns = [e for e in journal.read_events(cfg)[seen:] if e.get("op") == cwdmig.ANNOTATION_OP]
    assert anns == []  # nothing was rewritten here, so nothing is witnessed
    assert "(0 registry row(s) too)" in out.getvalue()  # nor claimed: it said the planned count
    assert registry.load_path(reg)["agents"]["u-cas"]["cwd"] == org


def test_cwm_29_one_eligible_row_authorises_itself_and_nothing_else(iso):
    """Reviewer C1, the one finding that gated the write.

    Rows in one registry file SHARE the string being replaced -- the bare agent root is very
    nearly the only `old` this migration has -- so a rewrite keyed on that string let ONE
    eligible row carry the whole file: rows printed as HOLD for USER's decision were written
    anyway, and two rows with different fleets both took whichever org was collapsed into the
    dict last, so a derived write contradicted its own recorded fleet. Measured on the live
    store: 13 registry files hold 2 or more rows at the bare root, the largest 15.
    """
    cfg = _orgs(
        iso,
        rows=[
            {"org": "CCT", "folder": "cct", "fleets": ["alpha"]},
            {"org": "Ghost", "folder": "ghost", "fleets": ["beta"]},
        ],
    )
    reg_dir = os.path.join(iso.agent_root, "orphan-29")  # depth 1, inside no org folder
    os.makedirs(reg_dir)
    reg = os.path.join(reg_dir, cfg.registry_file)
    with open(reg, "w") as fh:
        json.dump(
            {
                "agents": {
                    "a-alpha": {"name": "a", "cwd": iso.agent_root, "fleet": "alpha"},
                    "b-beta": {"name": "b", "cwd": iso.agent_root, "fleet": "beta"},
                    "c-held": {"name": "c", "cwd": iso.agent_root},
                }
            },
            fh,
        )

    out = io.StringIO()
    seen = len(journal.read_events(cfg))
    assert cwdmig.run(cfg, apply=True, out=out) == 0
    assert "HOLD at-root/undecidable" in out.getvalue()
    assert {k: v["cwd"] for k, v in registry.load_path(reg)["agents"].items()} == {
        "a-alpha": os.path.join(iso.agent_root, "cct"),  # its OWN fleet's org
        "b-beta": os.path.join(iso.agent_root, "ghost"),  # ... and this one its own
        "c-held": iso.agent_root,  # the row nothing places: USER's call, untouched
    }
    # and the witness records the two rows that moved, not the file's whole at-root population
    (ann,) = [e for e in journal.read_events(cfg)[seen:] if e.get("op") == cwdmig.ANNOTATION_OP]
    assert sorted(r["agent"] for r in ann["rows"]) == ["a-alpha", "b-beta"]

    # THE SAME CAUSE IN `cct repoint`, which is worse in kind: `_rows_matching` selects this
    # session's rows and the command PRINTS them, then the write went back to the shared
    # string and rewrote the file's other sessions while reporting one row.
    name = iso.name("mine")
    target = os.path.join(iso.agent_root, "cct", "t29")
    os.makedirs(target)
    iso.write_mapping(name, cwd=iso.agent_root, uuid="u-mine")
    for key, who in (("u-mine", name), ("u-theirs", "another-session-29")):
        registry.upsert(cfg, "shared-29", who, cwd=iso.agent_root, session_id=key, fleet="alpha")
    shared = registry.path(cfg, "shared-29", "alpha")

    out = io.StringIO()
    assert cwdmig.repoint(cfg, name, target, apply=True, out=out) == 0
    assert "(1 registry row(s) too)" in out.getvalue()
    rows = registry.load_path(shared)["agents"]
    assert rows["u-mine"]["cwd"] == target
    assert rows["u-theirs"]["cwd"] == iso.agent_root  # another session's row, not ours to move


def test_cwm_30_one_location_is_resolved_one_way_by_callers_that_hold_different_inputs(iso):
    """Reviewer C2: F2 threaded the fleet into the registry WRITE and nothing else.

    `load` and `fleet_agents` cannot pass a fleet -- a repo-keyed read has no fleet in hand --
    so resolving the fleet FIRST split the location for any name that is a fleet of one org and
    a directory in another: the registry was written under the fleet's org, read under the
    directory's, and the write left a stray empty directory behind. One such name live today,
    `user-test-vm` (fleet of acme, a directory in user only). The DIRECTORY is what every caller
    can measure, so it decides; the fleet is the hint for a location that is not there yet,
    which is F2's own case.
    """
    from cct import lifecycle as lifecycle_mod

    cfg = _orgs(
        iso,
        rows=[
            {"org": "ACME", "folder": "acme", "fleets": ["shared-name"]},
            {"org": "USER", "folder": "user", "fleets": ["other-fleet"]},
        ],
    )
    in_user = os.path.join(iso.agent_root, "user", "shared-name")
    os.makedirs(in_user)  # the DIRECTORY is in user; the NAME is a fleet of acme

    # every caller, with the fleet and without it, resolves the directory that exists
    assert registry.repo_dir(cfg, "shared-name") == in_user
    assert registry.repo_dir(cfg, "shared-name", "shared-name") == in_user
    assert lifecycle_mod._ensure_repo_dir(cfg, "shared-name", "shared-name") == in_user
    registry.upsert(cfg, "shared-name", "a-30", fleet="shared-name", session_id="s30")
    assert registry.load(cfg, "shared-name")["agents"]["s30"]  # the repo-keyed READ finds it
    assert not os.path.isdir(os.path.join(iso.agent_root, "acme", "shared-name"))  # no stray dir
    agents, _ = registry.fleet_agents(cfg, "shared-name")
    assert [a["name"] for a in agents] == ["a-30"]

    # and the fleet is still the hint where nothing is on disk yet (F2's case, cwm-03/04)
    assert registry.repo_dir(cfg, "brand-new-30", "shared-name") == os.path.join(
        iso.agent_root, "acme", "brand-new-30"
    )
    # with nothing naming it at all the depth-1 path comes back, so no READ raises here
    assert registry.repo_dir(cfg, "nowhere-30", "nobody-owns-me") == os.path.join(
        iso.agent_root, "nowhere-30"
    )


def test_cwm_31_the_folder_resolver_reads_the_store_the_cutover_moved_it_into(iso):
    """#153 moved the org FOLDER into the central DB, under this unit's resolver.

    `orgs` has a `folder` column and `cct org set-folder` writes it, so orgs.json is an EXPORT
    now: a path decision read from the file answers from a mirror that `cct db pull` rewrites
    and that is only as fresh as the last export, while the directory a session is launched in
    is a decision the primary already holds. Every org-folder decision in this unit -- the
    launch gate's replacement cwd and the migration's own derivation -- goes through
    `_folder_map`, so this is where that is read correctly or not at all. Measured on this host
    2026-11-10: the replica carries all 11 folders, and the file agrees today, which is what
    makes the change safe to make before it bites rather than after.
    """
    from test_db import _fake_ssh, _lcfg, _op, _seed

    from cct import db, orgs

    cfg = _seed(iso, CCT=["swarm-dashboard"])  # a PRIMARY sandbox, DB on
    assert db.enabled(cfg) and db.is_primary(cfg)
    for folder in ("cct", "stale-export"):
        os.makedirs(os.path.join(iso.agent_root, folder), exist_ok=True)
    db.apply(cfg, [_op(cfg, "set-folder", org="CCT", folder="cct")])
    # THE FILE SAYS SOMETHING ELSE, which is the only way to tell which store answered: a
    # mirror goes stale the moment the primary takes a write from another host, and its folder
    # resolves to a real directory, so reading it is a wrong answer and not an error.
    _write_orgs_file(cfg, [{"org": "CCT", "folder": "stale-export", "fleets": ["swarm-dashboard"]}])
    orgs._DOC_CACHE.clear()

    assert orgs._doc_source(cfg) == db.primary_path(cfg)
    assert orgs.folder_of(cfg, "CCT") == "cct"
    assert orgs.folders(cfg) == frozenset({"cct"})
    assert orgs.org_folder_for(cfg, fleet="swarm-dashboard") == "cct"
    assert orgs.project_dir(cfg, "p31", fleet="swarm-dashboard") == os.path.join(
        iso.agent_root, "cct", "p31"
    )
    assert orgs.folder_of(cfg, "CCT") == "cct"  # again: the cached doc answers the same

    # and a REPLICA host reads its replica, which is what every host but the primary is
    lcfg = _lcfg(iso, ssh=_fake_ssh(iso))
    db.pull(lcfg)
    _write_orgs_file(lcfg, [{"org": "CCT", "folder": "stale-export"}])
    orgs._DOC_CACHE.clear()
    assert orgs._doc_source(lcfg) == db.replica_path(lcfg)
    assert orgs.folder_of(lcfg, "CCT") == "cct"

    # ... and with the kill-switch OFF the file IS the store, exactly as before the cutover:
    # the same sandbox file, two switch states, two answers, and only one of them is a mirror.
    off = Config.from_env(iso.env)  # iso.env sets no CCT_DB, so the DB branches are dark
    assert orgs._doc_source(off) == orgs_mod.path(off)
    assert orgs.folder_of(off, "CCT") == "stale-export"


def test_cwm_32_a_destination_nobody_could_create_is_withheld_and_the_row_says_why(iso):
    """A `cct relocate` whose `<new>` cannot exist is worse than no command at all (D5).

    The live row this came from: `~/Agent/linux` is a compat symlink pointing at
    `~/Agent/infra/linux`, for a tree that is now `~/Agent/org-ops/linux`. `infra` is not an
    org folder, the root is chmod a-w and a genuinely new top-level folder needs USER, so nobody
    the plan is written for can make that destination exist. Pasting the command fails, and the
    obvious next move is `agent-root mkdir ~/Agent/infra`, which puts back exactly the
    top-level folder the lock exists to prevent. A dangling link cannot name where its tree
    went, so the destination is withheld and the reason travels in the row.
    """
    cfg = _orgs(iso)  # CCT -> cct, the only org folder in this sandbox
    os.makedirs(os.path.join(iso.agent_root, "infra"))  # a real directory, and no org's
    withheld = os.path.join(iso.agent_root, "linux")
    os.symlink(os.path.join("infra", "linux"), withheld)  # dangling, first component not an org
    nameable = os.path.join(iso.agent_root, "named")
    os.symlink(os.path.join("cct", "not-made-yet"), nameable)  # dangling, but inside an org
    outside = os.path.join(iso.state_dir, "not-under-the-root-32", "tree")
    elsewhere = os.path.join(iso.agent_root, "elsewhere")
    os.symlink(outside, elsewhere)  # dangling, and not in the reorg's namespace
    m_w, m_n, m_o = iso.name("d5w"), iso.name("d5n"), iso.name("d5o")
    iso.write_mapping(m_w, cwd=withheld, uuid="u-d5w")
    iso.write_mapping(m_n, cwd=nameable, uuid="u-d5n")
    iso.write_mapping(m_o, cwd=elsewhere, uuid="u-d5o")
    reg_dir = os.path.join(iso.agent_root, "cct", "reg-32")
    os.makedirs(reg_dir)
    with open(os.path.join(reg_dir, cfg.registry_file), "w") as fh:
        json.dump({"agents": {"r-held": {"name": "r", "cwd": withheld}}}, fh)

    rows = cwdmig.plan(cfg)
    (held,) = [c for c in rows if c.where == m_w]
    (nam,) = [c for c in rows if c.where == m_n]
    (rheld,) = [c for c in rows if c.store == "registry"]

    # THE WITHHELD ROW: still ours, still reported, with no destination to paste.
    assert held.cls == "relocate-owned" and held.new == ""
    assert f"points at {os.path.realpath(withheld)}" in held.skip
    assert "'infra' is not an org folder" in held.skip
    assert not cwdmig._eligible(held)
    # the REGISTRY store reaches the same verdict: "" with a reason is not a row to drop, and
    # dropping it would hide the row in the store whose rows nothing else surveys.
    assert (rheld.who, rheld.cls, rheld.new) == ("r-held", "relocate-owned", "")
    assert rheld.skip == held.skip

    # AND THE TWO THAT ARE STILL WORTH PRINTING, so this withholds a verdict and not a class.
    # A destination inside an org folder is one `mkdir` from runnable and naming it measures
    # the symlink rather than guessing a tree's new home.
    assert nam.new == os.path.join(iso.agent_root, "cct", "not-made-yet")
    assert nam.skip == "the realpath does not exist"
    # And a destination OUTSIDE the agent root is not in the reorg's namespace at all, so the
    # lock has no opinion about it: the org rule would answer a question nobody asked, and the
    # tree it names may well be somewhere a human put it on purpose.
    (out,) = [c for c in rows if c.where == m_o]
    assert out.new == os.path.realpath(outside) and out.skip == "the realpath does not exist"

    dest = os.path.join(iso.agent_root, "cct", "plan32.txt")
    body = open(cwdmig.write_plan(cfg, cwdmig.plan(cfg), dest)).read()
    assert f"cct relocate {withheld}" not in body  # no command that cannot succeed
    assert f"\tproposed=-\tblocked={held.skip}" in body  # the row carries the reason instead
    assert f"# fix with: cct relocate {nameable} {nam.new}" in body
    cwdmig.run(cfg, apply=True)
    assert mapping.load_listing(cfg, m_w)["cwd"] == withheld  # neither row is ever written


def test_cwm_33_a_folder_written_under_a_warm_cache_is_the_one_that_answers(iso):
    """The resolver caches, so the cache is part of the answer (reviewer D2).

    `project_of_cwd` is on the bus and send hot paths and in DB mode this read is a sqlite
    open, so `_resolver_doc` keeps the document and re-reads it only when its SOURCE changed.
    That makes the invalidation key a correctness claim: a `cct org set-folder` that a warm
    process cannot see would place the next launch in the old folder and the operator would
    have no way to tell, because nothing is wrong with the store.

    The hazard the key has to survive is WAL. A primary write commits into `<db>-wal` and the
    main file's mtime and size can both stay exactly as they were until a checkpoint, so a key
    that stats only the main file can hit on a document the DB has already replaced. Both
    stores are driven here: a primary write under the warm cache, and a `db pull` that replaces
    a replica under one.
    """
    from test_db import _fake_ssh, _lcfg, _op, _seed

    from cct import db

    cfg = _seed(iso, CCT=["swarm-dashboard"])
    for folder in ("cct", "moved-32"):
        os.makedirs(os.path.join(iso.agent_root, folder), exist_ok=True)
    db.apply(cfg, [_op(cfg, "set-folder", org="CCT", folder="cct")])
    orgs_mod._DOC_CACHE.clear()
    assert orgs_mod.folder_of(cfg, "CCT") == "cct"  # warms it
    assert orgs_mod._DOC_CACHE.get(orgs_mod._doc_source(cfg)) is not None  # really warm

    # THE WRITE LANDS UNDER THE WARM CACHE, with no clear() between it and the read.
    db.apply(cfg, [_op(cfg, "set-folder", org="CCT", folder="moved-32")])
    assert orgs_mod.folder_of(cfg, "CCT") == "moved-32"
    assert orgs_mod.folders(cfg) == frozenset({"moved-32"})

    # A READER HELD OPEN is what keeps the WAL from checkpointing, which is the state a long
    # lived process is actually in: the write cannot reach the main file while this is open.
    reader = db.open_read(cfg)
    try:
        assert orgs_mod.folder_of(cfg, "CCT") == "moved-32"  # warm again, through the reader
        db.apply(cfg, [_op(cfg, "set-folder", org="CCT", folder="cct")])
        assert orgs_mod.folder_of(cfg, "CCT") == "cct"
    finally:
        reader.close()

    # AND THE REPLICA SIDE: `db pull` replaces the file this host resolves from.
    lcfg = _lcfg(iso, ssh=_fake_ssh(iso))
    db.pull(lcfg)
    assert orgs_mod._doc_source(lcfg) == db.replica_path(lcfg)
    assert orgs_mod.folder_of(lcfg, "CCT") == "cct"  # warms the replica's entry
    db.apply(cfg, [_op(cfg, "set-folder", org="CCT", folder="moved-32")])
    db.pull(lcfg)
    assert orgs_mod.folder_of(lcfg, "CCT") == "moved-32"


def test_cwm_34_the_refusal_names_the_command_that_ends_this_failure(iso):
    """Four failures wear one sentence, and `add-fleet` ends exactly one of them (D1, E1).

    `cct org add-fleet` was the only advice either refusal gave. It is right for a fleet no org
    owns and a no-op for the others: an org that owns the fleet and has no FOLDER needs
    `cct org set-folder`, which is a command only since #153 -- the same change that made
    editing ~/.cct/orgs.json wrong, because it is an export now -- and a folder whose DIRECTORY
    is missing on this host needs the directory, which the root lock leaves to `agent-root`.
    FOUR sites read `orgs.folder_gap`, not the two this line used to assert (reviewer H1, the
    same error as G1 in `lifecycle.py`). Both halves of the old sentence were wrong: the count,
    and the conclusion that they "cannot drift into disagreeing" -- which named a property of the
    code while nothing in the code enforced it, at a moment when two of the four did not read it
    at all. What enforces it is a census over the TREE,
    `test_qa.py::test_no_refusal_site_builds_its_own_org_folder_advice`, and that is why the rule
    lives there instead of as an arm on any one site: an arm on a complying site is green exactly
    as narrowly as the count was.

    THE PROJECT-ONLY CASE IS THE FOURTH and the reviewer found it in the one branch D1 did not
    restructure (E1): a project resolves by MEASUREMENT, never through membership, so
    `add-fleet` could not end it -- and following it would file a project name as a fleet
    membership in the central DB, leaving a false row behind. It now names the measurement and
    offers nothing, which is asserted here in BOTH directions: the fact is named AND no command
    is offered, because either half alone would let the other regress.
    """
    from cct import lifecycle

    cfg = Config.from_env(iso.env)
    _write_orgs_file(
        cfg,
        [
            # no `folder`, and no `<root>/deep-org` either, so the slug cannot stand in for one
            {"org": "Deep-Org", "fleets": ["d1-fleet"]},
            # a folder that IS recorded, for a directory nothing has created on this host
            {"org": "CCT", "folder": "cct-missing", "fleets": ["c3-fleet"]},
        ],
    )
    orgs_mod._DOC_CACHE.clear()
    missing_dir = os.path.join(iso.agent_root, "cct-missing")

    assert orgs_mod.folder_gap(cfg, fleet="d1-fleet") == (
        "org 'Deep-Org' has no folder",
        "cct org set-folder Deep-Org <folder>",
    )
    assert orgs_mod.folder_gap(cfg, fleet="c3-fleet") == (
        f"org folder {missing_dir} does not exist",
        f'agent-root "<why>" mkdir {missing_dir}',
    )
    assert orgs_mod.folder_gap(cfg, fleet="nobody-owns-me") == (
        "no org folder is known for fleet 'nobody-owns-me'",
        "cct org add-fleet <Org> nobody-owns-me",
    )
    assert orgs_mod.folder_gap(cfg) == ("nothing names an org folder for this session", "")
    # E1: project-only. The fact is the MEASUREMENT org_folder_for actually makes, and there is
    # no command, because which org should hold it is a human's choice.
    assert orgs_mod.folder_gap(cfg, project="p34-unplaced") == (
        "no org folder holds a directory named 'p34-unplaced'",
        "",
    )
    # and a fleet still gets its command even when a project rides along with it, since
    # org_folder_for asks the fleet first and add-fleet does end that one
    assert orgs_mod.folder_gap(cfg, fleet="nobody-owns-me", project="p34-unplaced") == (
        "no org folder is known for fleet 'nobody-owns-me'",
        "cct org add-fleet <Org> nobody-owns-me",
    )

    # THE ORG-REGISTRY REFUSAL takes its words from there, for both of the new states.
    with pytest.raises(CctError) as e:
        orgs_mod.org_dir(cfg, fleet="d1-fleet")
    assert "org 'Deep-Org' has no folder" in str(e.value)
    assert "cct org set-folder Deep-Org <folder>" in str(e.value)
    assert "add-fleet" not in str(e.value)  # the command that would change nothing here
    with pytest.raises(CctError) as e:
        orgs_mod.project_dir(cfg, "p34", fleet="d1-fleet")
    assert "cct org set-folder Deep-Org <folder>" in str(e.value)
    # and with nothing to name at all there is no command to offer, so it offers none: the
    # sentence drops to what always works rather than printing a template with a hole in it
    with pytest.raises(CctError) as e:
        orgs_mod.org_dir(cfg)
    assert "Fix: pass --cwd with an absolute path" in str(e.value)
    assert "nothing names an org folder for this session" in str(e.value)
    # E1 THROUGH THE REFUSAL, not just the helper: a project-only session is told what was
    # measured and is NOT handed a membership command it would follow for nothing.
    with pytest.raises(CctError) as e:
        orgs_mod.project_dir(cfg, "p34-unplaced")
    assert "no org folder holds a directory named 'p34-unplaced'" in str(e.value)
    assert "add-fleet" not in str(e.value)
    assert "Fix: pass --cwd with an absolute path" in str(e.value)

    # AND THE LAUNCH GATE, which is the one 190 sessions read. Keyed on the permission, so the
    # sandbox root has to be locked for the refusal to exist at all.
    for rec in ("d1-one", "c3-one"):  # cct-7: the repoint hint needs a record to repoint
        iso.write_mapping(iso.name(rec), cwd=iso.agent_root, uuid="u-" + rec)
    os.chmod(iso.agent_root, 0o555)
    try:
        with pytest.raises(CctError) as e:
            lifecycle._usable_cwd(cfg, iso.agent_root, "d1-fleet", "", name=iso.name("d1-one"))
        msg = str(e.value)
        assert "org 'Deep-Org' has no folder" in msg and "add-fleet" not in msg
        assert "cct org set-folder Deep-Org <folder>        # then retry" in msg
        assert (
            f"cct repoint {iso.name('d1-one')} <dir> --apply" in msg
        )  # what works regardless, still there

        # the recorded folder whose directory is gone: the subject stops claiming that no
        # folder is known, because one is, and names the directory that is not there
        with pytest.raises(CctError) as e:
            lifecycle._usable_cwd(cfg, iso.agent_root, "c3-fleet", "", name=iso.name("c3-one"))
        msg = str(e.value)
        assert f"org folder {missing_dir} does not exist" in msg
        assert f'agent-root "<why>" mkdir {missing_dir}' in msg
        assert "no org folder is known" not in msg

        # and once the directory exists the gate stops refusing and uses it, which is what
        # makes the advice above a fix and not a formula
        os.chmod(iso.agent_root, 0o755)
        os.makedirs(missing_dir)
        os.chmod(iso.agent_root, 0o555)
        assert lifecycle._usable_cwd(
            cfg, iso.agent_root, "c3-fleet", "", name=iso.name("c3-one")
        ) == (missing_dir)
    finally:
        os.chmod(iso.agent_root, 0o755)


def test_cwm_35_a_restart_asks_the_cwd_questions_before_it_kills_anything(iso):
    """#154: the refusal used to land after the kill, so the agent stayed dead.

    `restart` and `relaunch` killed the tmux session and only then built the resume Resolution
    and called `create_session`, where both cwd refusals live. Both are reachable on a revive:
    a tree that MOVED (`cct relocate`'s), and the locked agent root that 343 of 746 mappings
    recorded (this unit's). So a session one command away from being repaired was killed and
    not brought back, and on the detached self-restart path the message went to a child nobody
    reads. It took out `cct-architect` and `acme-articles-code`, both revived by hand.

    Four legs, because "it refuses" and "it refuses while the session is still there" are
    different claims, and the fix is worthless without the second.
    """
    from cct import lifecycle
    from cct.resolve import World

    cfg = _orgs(iso)
    locked = iso.name("r154")
    iso.run(locked, "--new", "--detach", check=0)
    iso.wait_ready(locked)
    # set_fields, not write_mapping: the launch reads the CANONICAL store, and a hand-written
    # legacy mirror is not what it resolves from (the spawn already recorded the root here).
    mapping.set_fields(cfg, locked, cwd=iso.agent_root)
    gone = iso.name("moved154")
    iso.run(gone, "--new", "--detach", check=0)
    iso.wait_ready(gone)
    vanished = os.path.join(iso.agent_root, "cct", "moved-away-154")
    mapping.set_fields(cfg, gone, cwd=vanished)

    os.chmod(iso.agent_root, 0o555)
    try:
        # (1) THE LOCKED ROOT, nothing to place it: this unit's refusal, and the session lives.
        r = iso.run("restart", locked, check=3)  # failed(), not usage()
        assert "refusing to launch into a directory nothing can write" in r.stderr
        assert "cct repoint" in r.stderr and "add-fleet" not in r.stderr  # no fleet to name
        assert locked in iso.live_sessions()

        # (2) A TREE THAT MOVED: relocate's refusal, in the order that keeps the two apart,
        # and the session lives through that one too.
        r = iso.run("restart", gone, check=1)  # usage(): relocate is the repair
        assert f"recorded cwd '{vanished}' is gone" in r.stderr
        assert "cct relocate <old> <new>" in r.stderr
        assert gone in iso.live_sessions()

        # (3) THE DETACHED SELF-RESTART BODY, which is the worse half: its refusal is written
        # where nobody looks, so it has to happen before the kill or not at all.
        with pytest.raises(CctError) as e:
            lifecycle.relaunch(cfg, World(cfg), locked)
        assert "refusing to launch into a directory nothing can write" in str(e.value)
        assert locked in iso.live_sessions()

        # (4) AND WHAT A PREFLIGHT MUST NOT DO: refuse what it can place. With a fleet naming
        # an org the gate SUBSTITUTES, so the restart happens and lands in the org folder.
        mapping.set_fields(cfg, locked, cwd=iso.agent_root, fleet="swarm-dashboard")
        # The dummy's default lookup is cwd-keyed, unlike the real-engine probe above.
        # Keep its original transcript explicit or it exits after launch and an immediate
        # liveness assertion races that exit instead of proving the restart worked.
        sid = iso.read_mapping(locked)["uuid"]
        iso.run(
            "restart",
            locked,
            env={
                "DUMMY_TRANSCRIPT": iso.dummy_launch(sid)["transcript"],
                "CCT_TEST_FORWARD_ENV": iso.env["CCT_TEST_FORWARD_ENV"] + ",DUMMY_TRANSCRIPT",
            },
            check=0,
        )
        iso.wait_ready(locked)
        wait_for(
            lambda: iso.read_mapping(locked)["cwd"] == os.path.join(iso.agent_root, "cct"),
            desc="the restart recorded the org folder it was placed in",
        )
        assert locked in iso.live_sessions()
    finally:
        os.chmod(iso.agent_root, 0o755)


def test_cwm_repoint_refuses_a_paneless_identity(iso):
    """CALLS r2 finding 1 (MUST): a kind=call identity has no working directory BY DESIGN —
    `cct repoint` refuses it instead of recording one."""
    from cct import headless

    name = iso.name("call-rp")
    iso.write_mapping(name, kind="call", uuid="", cwd="", fleet="swarm-dashboard")
    r = iso.run("repoint", name, iso.agent_root, "--apply", check=None)
    assert r.returncode == 2 and "pane-less" in (r.stdout + r.stderr)
    assert headless.is_headless(iso.read_mapping(name))  # the mapping is untouched


def test_cwm_registry_readers_skip_a_bad_entry_and_keep_the_good_rows(iso):
    """FLT-06: one entry that is no object must not stop either registry reader."""
    iso.repo("rows")
    name = iso.name("rows-a")
    _linked_project(iso)
    old = os.path.join(iso.agent_root, "swarm-board")  # the compat symlink: a row to repoint
    reg = registry.path(iso.cfg, iso.name("rows"))
    row = {"name": name, "cwd": old}
    with open(reg, "w") as fh:
        json.dump({"version": 4, "agents": {"junk": "text", "u1": row}}, fh)
    assert [c.who for c in cwdmig._registry_changes(iso.cfg, reg)] == ["u1"]
    assert [c.who for c in cwdmig._rows_matching(reg, name, {}, old)] == ["u1"]
    assert cwdmig._rows_matching(reg, iso.name("other"), {}, old) == []
