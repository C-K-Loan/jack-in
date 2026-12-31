"""Archive contracts: moving identities never moves conversations or resurrects names."""

import io
import json
import os
import time
from functools import partial

import pytest

from cct import adopt, archive, fleet, ids, journal, mapping, ptyhost, registry
from cct.config import Config
from cct.errors import CctError
from cct.resolve import SpawnArgs, World, resolve


def _seed(iso, suffix, *, v2=True, transcript=True, **fields):
    cfg = Config.from_env(iso.env)
    name = iso.name(suffix)
    u, path = iso.seed_transcript(iso.agent_root) if transcript else ("missing-" + suffix, "")
    iso.write_mapping(name, uuid=u, **fields)
    if v2:
        mapping.set_fields(cfg, name, custom_rider={"retain": True})
    return cfg, name, path


@pytest.mark.parametrize("v2", [True, False])
def test_archive_roundtrip_and_views(iso, v2):
    cfg, name, transcript = _seed(iso, "round", v2=v2, fleet="afleet")
    registry.upsert(cfg, "afleet", name, cwd=iso.agent_root, session_id="sid", fleet="afleet")
    before = open(transcript, "rb").read()
    m = mapping.load(cfg, name)
    cid = m.get("cct_uuid")
    assert iso.run("archive", name, "--dry-run", check=0).stdout.startswith("would archive")
    assert mapping.load(cfg, name) == m
    iso.run("archive", name, "--why", "finished work", check=0)
    assert not os.path.exists(mapping.path(cfg, name))
    assert mapping.load(cfg, name) is None
    from cct import top

    assert all(r["name"] != name and r["uuid"] != m["uuid"] for r in top.snapshot(cfg, World(cfg)))
    assert mapping.exists(cfg, name)
    assert name not in mapping.all_names(cfg)
    saved = mapping.load_archived(cfg, name)
    assert saved["archive"]["why"] == "finished work"
    assert saved["archive"]["by"] and saved["archive"]["at"] and saved["archive"]["host"]
    assert saved["uuid"] == m["uuid"]
    if cid:
        assert not os.path.exists(ids.record_path(cfg, cid))
        assert os.path.exists(ids.record_path(mapping.archive_config(cfg), cid))
        assert cid not in journal.replay(cfg)
    from test_ctr import contracts

    envelope = json.loads(iso.run("ls", "--archived", "--json", check=0).stdout)
    contracts.check(envelope, "archived-json")
    rows = envelope["archived"]
    assert rows[0]["name"] == name
    assert name in iso.run("ls", "--archived", check=0).stdout
    assert name not in iso.run("ls", "--names", check=0).stdout
    assert all(e["uuid"] != m["uuid"] for e in adopt.unmanaged_all(cfg, unscoped=True))
    who = io.StringIO()
    fleet.who(cfg, World(cfg), "afleet", as_json=True, out=who)
    assert name not in who.getvalue()
    ls = json.loads(iso.run("ls", "--all", "--json", check=0).stdout)
    assert all(e["name"] != name for k in ("live", "dormant", "broken") for e in ls[k])
    for args in (
        ("send", name, "hi"),
        ("send", name, "hi", "--on-wake"),
        (name,),
        (name, "--id", m["uuid"]),
    ):
        r = iso.run(*args, check=2)
        assert "archived" in r.stderr and f"cct unarchive {name}" in r.stderr
    assert open(transcript, "rb").read() == before
    iso.run("unarchive", name, "--why", "needed again", check=0)
    restored = mapping.load(cfg, name)
    assert restored["uuid"] == m["uuid"]
    assert restored.get("cct_uuid") == cid
    assert restored["archive"]["state"] == "active"
    assert restored["archive_history"][0]["why"] == "finished work"
    if cid:
        assert restored["custom_rider"] == {"retain": True}
        assert journal.replay(cfg)[cid] == ids.load_record(cfg, cid)
    assert name not in mapping.archived_names(cfg)
    assert open(transcript, "rb").read() == before


def test_selectors_and_age_are_preview_by_default(iso):
    cfg, broken, _ = _seed(iso, "broken", transcript=False, started_at=1)
    placed = os.path.join(iso.agent_root, "a-project")
    os.makedirs(placed)
    _, healthy, path = _seed(iso, "healthy", cwd=placed)
    # Only the broken root mapping is undecidable; the other has an existing project cwd.
    world = World(cfg)
    assert archive.select(cfg, world, broken=True, unplaced=False, older_than=None) == [broken]
    assert broken in archive.select(cfg, world, broken=False, unplaced=True, older_than=None)
    assert healthy not in archive.select(cfg, world, broken=False, unplaced=True, older_than=None)
    for flag in ("--broken", "--unplaced", "--older-than"):
        args = (flag, "1") if flag == "--older-than" else (flag,)
        r = iso.run("archive", *args, check=0)
        assert "would archive " + broken in r.stdout
        assert mapping.load(cfg, broken)
    os.utime(path, (1, 1))
    # Last activity is transcript metadata, not launch time.
    assert fleet.last_saved_activity(cfg, healthy, mapping.load(cfg, healthy)) >= 0
    iso.run("archive", "--broken", "--older-than", "1", "--apply", check=0)
    assert mapping.load(cfg, broken) is None
    assert mapping.load(cfg, healthy)
    iso.run("archive", "--broken", check=0)


def test_no_new_or_writer_can_steal_archived_identity(iso):
    cfg, name, _ = _seed(iso, "reserved", transcript=False)
    iso.run("archive", name, check=0)
    for action, why in (
        (lambda: mapping.upsert(cfg, name, cwd=iso.agent_root), "is archived"),
        (lambda: mapping.set_fields(cfg, name, tags=["accident"]), "is archived"),
        (lambda: mapping.rename_mapping(cfg, iso.name("other"), name), "appeared while renaming"),
    ):
        with pytest.raises(CctError, match=why):
            action()
    sa = SpawnArgs(positionals=[name], force_new=True, cwd=iso.agent_root)
    with pytest.raises(CctError, match="--force-new-identity"):
        resolve(cfg, World(cfg), sa)  # `--new` alone no longer makes a second identity
    old = mapping.load_archived(cfg, name)
    sa.force_new_identity = True
    assert resolve(cfg, World(cfg), sa).mode == "fresh"
    # D1: the archived identity was set aside (kept), so the name holds ONE identity again
    assert mapping.load_archived(cfg, name) is None
    [aside] = [n for n in mapping.archived_names(cfg) if n.startswith(f"{name}-archived-")]
    assert mapping.load_archived(cfg, aside)["cct_uuid"] == old["cct_uuid"]
    mapping.upsert(cfg, name, cwd=iso.agent_root, uuid="brand-new", allow_archived=True)
    assert mapping.load(cfg, name)["uuid"] == "brand-new"
    iso.run("unarchive", name, check=1)  # nothing archived is left under the name
    iso.run("archive", name, check=0)  # and the new identity can be retired like any other


@pytest.mark.parametrize("who", ["holder", "engine"])
def test_live_and_pty_held_refuse_before_writing(iso, monkeypatch, who):
    cfg, name, _ = _seed(iso, "live")
    world = World(cfg)
    original = open(mapping.path(cfg, name), "rb").read()
    monkeypatch.setattr(world, "has_live", lambda n: True)
    with pytest.raises(CctError, match="LIVE"):
        archive.run(cfg, world, [name])
    monkeypatch.setattr(world, "has_live", lambda n: False)
    monkeypatch.setattr(ptyhost, who + "_pid", lambda *a: os.getpid())
    with pytest.raises(CctError, match="pty-held"):
        archive.run(cfg, world, [name])
    # Writer rechecks liveness even if its caller already did a preflight.
    with pytest.raises(CctError, match="pty-held"):
        mapping.archive_mapping(cfg, name, check=partial(archive.refuse_live, cfg, world, name))
    assert open(mapping.path(cfg, name), "rb").read() == original


@pytest.mark.parametrize("restore", [True, False])
def test_interrupted_dual_move_is_hidden_and_can_finish(iso, monkeypatch, restore):
    cfg, name, _ = _seed(iso, "split")
    if restore:
        iso.run("archive", name, check=0)
    real = os.rename

    def interrupt(src, dst):
        if src.endswith(name + ".json"):
            raise OSError("power loss between moves")
        return real(src, dst)

    monkeypatch.setattr(mapping.os, "rename", interrupt)
    with pytest.raises(OSError, match="power loss"):
        mapping.archive_mapping(cfg, name, restore=restore, check=lambda m: None)
    assert name not in mapping.all_names(cfg)
    assert name in mapping.archived_names(cfg)
    with pytest.raises(CctError, match="archived"):
        mapping.refuse_archived(cfg, name)
    monkeypatch.setattr(mapping.os, "rename", real)
    iso.run("unarchive" if restore else "archive", name, check=0)
    assert (mapping.load(cfg, name) is not None) == restore


@pytest.mark.parametrize("off", ["CCT_IDV2", "CCT_JOURNAL"])
def test_kill_switch_still_moves_both_artifacts(iso, off):
    cfg, name, _ = _seed(iso, "off")
    cid = mapping.load(cfg, name)["cct_uuid"]
    iso.run("archive", name, env={off: "off"}, check=0)
    assert not os.path.exists(ids.record_path(cfg, cid))
    assert os.path.exists(ids.record_path(mapping.archive_config(cfg), cid))
    iso.run("unarchive", name, env={off: "off"}, check=0)
    assert ids.load_record(cfg, cid)["archive"]["state"] == "active"


@pytest.mark.parametrize(
    "args",
    [
        (),
        ("--wat",),
        ("--older-than",),
        ("--older-than", "x"),
        ("--older-than", "-1"),
        ("--older-than", "nan"),
        ("--older-than", "inf"),
        ("--apply", "--dry-run", "x"),
        ("--broken", "x"),
    ],
)
def test_archive_bad_args(iso, args):
    iso.run("archive", *args, check=1)


def test_unarchive_and_listing_bad_args(iso):
    iso.run("unarchive", "--broken", check=1)
    iso.run("ls", "--archived", "--names", check=1)
    iso.run("archive", iso.name("absent"), check=1)
    iso.run("unarchive", iso.name("absent"), check=1)


def test_real_tmux_refusal_and_explicit_new(iso):
    cfg, name, _ = _seed(iso, "new", transcript=False)
    iso.raw_session(name)
    iso.run("archive", name, check=2)
    assert mapping.load(cfg, name)
    iso.tmux("kill-session", "-t", "=" + name)
    iso.run("archive", name, check=0)
    old = mapping.load_archived(cfg, name)
    r = iso.run(name, "--new", "--detach", "--cwd", iso.agent_root, check=2)
    assert f"cct unarchive {name}" in r.stderr and "--force-new-identity" in r.stderr
    assert mapping.load(cfg, name) is None  # `--new` alone made no second identity
    iso.run(name, "--force-new-identity", "--detach", "--cwd", iso.agent_root, check=0)
    iso.wait_ready(name)
    assert mapping.load(cfg, name)["cct_uuid"] != old["cct_uuid"]
    assert mapping.load_archived(cfg, name) is None  # the old one was set aside, kept
    [aside] = [n for n in mapping.archived_names(cfg) if n.startswith(f"{name}-archived-")]
    assert mapping.load_archived(cfg, aside)["cct_uuid"] == old["cct_uuid"]
    iso.tmux("kill-session", "-t", "=" + name)
    iso.run("archive", name, check=0)  # no dead end: the new identity archives


def test_new_alone_never_reuses_an_archived_name_only_force_new_identity_does(iso):
    cfg, name, _ = _seed(iso, "newonly", transcript=False)
    iso.run("archive", name, check=0)
    with pytest.raises(CctError, match=rf"cct unarchive {name}.*--force-new-identity"):
        mapping.refuse_archived(cfg, name, force_new=True)
    mapping.refuse_archived(cfg, name, force_new=True, new_identity=True, check=True)  # asks only
    with pytest.raises(CctError, match="archived"):
        mapping.refuse_archived(cfg, name)  # no flag: refused as before
    mapping.refuse_archived(cfg, name, force_new=True, new_identity=True)  # the explicit way
    assert mapping.load_archived(cfg, name) is None  # set aside, not deleted (D1)
    assert any(n.startswith(f"{name}-archived-") for n in mapping.archived_names(cfg))
    other = iso.name("never-archived")
    mapping.refuse_archived(cfg, other, force_new=True)  # an ordinary --new on a free name


def test_batch_preflight_and_age_fallbacks(iso, monkeypatch):
    cfg, first, _ = _seed(iso, "batch1", transcript=False)
    _, second, _ = _seed(iso, "batch2", transcript=False)
    iso.raw_session(second)
    iso.run("archive", first, second, check=2)
    assert mapping.load(cfg, first) and mapping.load(cfg, second)
    before = time.time()
    assert fleet.last_saved_activity(cfg, first, {"started_at": "broken"}) >= before
    assert fleet.last_saved_activity(cfg, "missing", {}) >= before
    assert fleet.last_saved_activity(cfg, first, {}) == os.path.getmtime(mapping.path(cfg, first))
    assert fleet.last_saved_activity(cfg, first, {"started_at": 12}) == 12
    monkeypatch.setattr(archive.mapping, "archived_names", lambda cfg: ["ghost"])
    monkeypatch.setattr(archive.mapping, "load_archived", lambda cfg, n: None)
    out = io.StringIO()
    assert archive.listing(cfg, out=out) == 0 and out.getvalue() == ""


def test_writer_absent_and_archive_without_uuid(iso):
    cfg = Config.from_env(iso.env)
    with pytest.raises(CctError, match="no saved mapping"):
        mapping.archive_mapping(cfg, iso.name("absent"), check=lambda m: None)
    mapping.refuse_archived(cfg, iso.name("unreserved"))
    name = iso.name("empty")
    iso.write_mapping(name)
    iso.run("archive", name, check=0)
    assert adopt._managed_uuids(cfg) == {}
    assert mapping.uuid_owner(cfg, "unused") is None
    iso.run("unarchive", name, check=0)


def test_selectors_exclude_live_owners_and_unknown_transcript_age(iso, monkeypatch):
    cfg, name, _ = _seed(iso, "selector-owner", transcript=False)
    world = World(cfg)
    assert archive.select(cfg, world, broken=True, unplaced=False, older_than=None) == [name]
    iso.raw_session(name)
    assert archive.select(cfg, world, broken=False, unplaced=True, older_than=None) == []
    iso.tmux("kill-session", "-t", "=" + name)
    monkeypatch.setattr(ptyhost, "holder_pid", lambda *args: os.getpid())
    assert archive.select(cfg, world, broken=True, unplaced=False, older_than=None) == []
    monkeypatch.setattr(ptyhost, "holder_pid", lambda *args: None)
    monkeypatch.setattr(ptyhost, "engine_pid", lambda *args: os.getpid())
    assert archive.select(cfg, world, broken=True, unplaced=False, older_than=None) == []
    monkeypatch.setattr(fleet.transcripts, "locate", lambda *args: "unreadable")
    monkeypatch.setattr(fleet.transcripts, "last_activity_epoch", lambda *args: 0)
    assert fleet.last_saved_activity(cfg, name, {}) >= time.time() - 1


def test_duplicate_identities_and_corrupt_mirrors_are_never_overwritten(iso):
    cfg, name, _ = _seed(iso, "duplicate", transcript=False)
    m = mapping.load(cfg, name)
    ids.write_record(cfg, ids.from_legacy(name, m, ids.mint()))
    iso.run("archive", name, check=2)
    assert name in mapping.all_names(cfg)
    cfg, corrupt, _ = _seed(iso, "corrupt", transcript=False)
    with open(mapping.path(cfg, corrupt), "w") as f:
        f.write("broken json")
    iso.run("archive", corrupt, "--dry-run", check=2)
    iso.run("archive", corrupt, check=2)
    assert open(mapping.path(cfg, corrupt)).read() == "broken json"
    assert ids.find_by_name(cfg, corrupt)


def test_reserved_uuid_and_synthesized_name_cannot_revive_archives(iso):
    cfg, name, _ = _seed(iso, "synthesized", transcript=False)
    uuid = mapping.load(cfg, name)["uuid"]
    iso.run("archive", name, check=0)
    with pytest.raises(CctError, match="archived; use cct unarchive"):
        mapping.upsert(cfg, iso.name("another"), cwd=iso.agent_root, uuid=uuid)
    with pytest.raises(CctError, match="archived"):
        resolve(cfg, World(cfg), SpawnArgs(positionals=name.rsplit("-", 1)))


def test_archive_of_a_paneless_identity_is_human_only(iso, monkeypatch):
    """CALLS r2 findings 1+3: archiving a kind=call identity removes the fleet's reply
    target, so it reuses the same human gate + audit row as register --headless — an agent
    is refused. The removal is WHOLE (roster row and inbox go with the mapping) and the
    resurrection (`cct unarchive`) is human-gated the same way and restores the identity
    whole (roster row re-created, inbox starts empty)."""
    from cct import headless, isolation

    cfg = Config.from_env(iso.env)
    name = iso.name("call-arch")
    iso.write_mapping(
        name,
        kind="call",
        uuid="",
        cwd="",
        fleet="afleet",
        project="proj-arch",
        working_on="the voice call master",
    )
    os.makedirs(os.path.join(iso.agent_root, "proj-arch"), exist_ok=True)
    registry.upsert(cfg, "proj-arch", name, fleet="afleet", session_id="", cwd="")
    headless.store(cfg, name, "member-a", "a reply")
    world = World(cfg)
    monkeypatch.setattr(isolation, "_not_human", lambda c: "inside a cct session")
    with pytest.raises(CctError, match="human"):
        archive.run(cfg, world, [name])
    assert mapping.load(cfg, name) is not None  # refused: nothing moved
    audit = os.path.join(cfg.cct_dir, "isolation-audit.jsonl")
    assert "archive-headless" in open(audit).read()  # every attempt leaves a row
    monkeypatch.setattr(isolation, "_not_human", lambda c: "")
    out = io.StringIO()  # r3 finding 3: the clear of the unread queue is never silent
    archive.run(cfg, world, [name], out=out)  # the human may remove the identity
    assert (
        f"inbox cleared (1 unread replies kept in {headless.archive_path(cfg, name)}"
        in out.getvalue()
    )
    assert "cct log" in out.getvalue()
    assert mapping.load(cfg, name) is None and mapping.exists(cfg, name)
    assert name not in registry.all_agent_names(cfg)  # the roster row went with it
    assert not os.path.exists(headless._path(cfg, name))  # and so did the inbox
    monkeypatch.setattr(isolation, "_not_human", lambda c: "inside a cct session")
    with pytest.raises(CctError, match="restoring it"):  # an agent cannot resurrect it
        archive.run(cfg, world, [name], restore=True)
    assert mapping.load(cfg, name) is None  # the resurrection was refused: still retired
    monkeypatch.setattr(isolation, "_not_human", lambda c: "")
    archive.run(cfg, world, [name], restore=True)  # the human resurrects it WHOLE
    assert headless.is_headless(mapping.load(cfg, name))
    assert name in registry.all_agent_names(cfg)  # the roster row is re-created
    row = next(
        e for e in registry.load(cfg, "proj-arch")["agents"].values() if e.get("name") == name
    )
    assert row["working_on"] == "the voice call master"  # r3 nit 4: the desc comes back too
    assert headless.messages(cfg, name) == []  # the inbox starts empty (cleared rows stay gone)
    # a kind=call mapping with no recorded project files under no repo on restore: the
    # mapping union still lists it, so it is not lost, and the restore is not a crash
    bare = iso.name("call-bare")
    iso.write_mapping(bare, kind="call", uuid="", cwd="", fleet="afleet")
    archive.run(cfg, world, [bare])
    archive.run(cfg, world, [bare], restore=True)
    assert headless.is_headless(mapping.load(cfg, bare))


def test_force_new_identity_cannot_take_a_retired_call_name(iso, monkeypatch):
    """CALLS r3 finding 1 (MUST): in the archive -> re-register window the retired kind=call
    name is RESERVED — `--force-new-identity` (a plain spawn flag, no human gate anywhere)
    refuses it, so no agent can squat the call master's name and steal the fleet's replies.
    Only the human-gated headless re-register takes it back (test_paneless_register.py); an
    ordinary archived name still sets aside as before."""
    from cct import headless, isolation

    cfg = Config.from_env(iso.env)
    name = iso.name("call-fni")
    iso.write_mapping(name, kind="call", uuid="", cwd="", fleet="afleet")
    monkeypatch.setattr(isolation, "_not_human", lambda c: "")
    archive.run(cfg, World(cfg), [name])  # the human retires it
    with pytest.raises(CctError, match="retired name of a registered pane-less identity"):
        mapping.refuse_archived(cfg, name, force_new=True, new_identity=True)
    assert mapping.load(cfg, name) is None  # refused: the set-aside did NOT happen
    assert headless.register(cfg, name, project=os.path.basename(iso.agent_root)) == 0
    assert headless.is_headless(mapping.load(cfg, name))  # the human's re-register takes it back
    plain = iso.name("plain-arch")
    iso.write_mapping(plain, uuid="u-fni", cwd=iso.agent_root)
    archive.run(cfg, World(cfg), [plain])
    mapping.refuse_archived(cfg, plain, force_new=True, new_identity=True)  # ordinary: fine
    assert not mapping.exists(cfg, plain)  # the ordinary set-aside worked too


def test_an_unreadable_retired_record_fails_closed_and_a_probe_answers_reserved(iso, monkeypatch):
    """CALLS r4 findings 1+2: a reserved-but-unreadable retired record must fail CLOSED (the
    state that would silently disarm the reservation is exactly when an agent must not slip
    through — the human's re-register is refused too, nothing is set aside), and the
    `--would-accept` preflight must answer RESERVED for a reserved name, never "fresh"."""
    from cct import isolation

    cfg = Config.from_env(iso.env)
    name = iso.name("call-corrupt")
    iso.write_mapping(name, kind="call", uuid="", cwd="", fleet="afleet")
    monkeypatch.setattr(isolation, "_not_human", lambda c: "")
    archive.run(cfg, World(cfg), [name])  # the human retires it
    with pytest.raises(CctError, match="retired name of a registered pane-less identity"):
        mapping.refuse_archived(cfg, name, force_new=True, new_identity=True, check=True)
    plain = iso.name("plain-corrupt")
    iso.write_mapping(plain, uuid="u-c4", cwd=iso.agent_root)
    archive.run(cfg, World(cfg), [plain])
    # an ordinary archived name's probe still answers OK (nothing changed for it)
    mapping.refuse_archived(cfg, plain, force_new=True, new_identity=True, check=True)
    monkeypatch.setattr(mapping, "load_archived", lambda c, n: None)  # unreadable record
    with pytest.raises(CctError, match="unreadable retired record"):
        mapping.refuse_archived(cfg, name, force_new=True, new_identity=True)
    with pytest.raises(CctError, match="unreadable retired record"):  # the human too: closed
        mapping.create_paneless(cfg, name, journal_op="headless-register", kind="call")
    aside = mapping.archive_config(cfg).map_dir
    assert not any(f.startswith(name + "-archived") for f in os.listdir(aside))  # squat debris
