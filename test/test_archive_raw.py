"""Archive accepts existing legacy spellings without weakening creation-name validation."""

import io
import json
import os

import pytest

from cct import archive, cli, ids, mapping, names
from cct.errors import CctError
from cct.resolve import World


@pytest.fixture
def raw_mappings(iso):
    """Exact historical filenames in the isolated store, never actual tmux session names."""
    fixture = os.path.join(os.path.dirname(__file__), "fixtures", "archive", "raw-mappings.json")
    with open(fixture) as f:
        rows = json.load(f)
    os.makedirs(iso.cfg.map_dir, exist_ok=True)
    for name, m in rows.items():
        m["cwd"] = iso.agent_root
        with open(mapping.path(iso.cfg, name), "w") as f:
            json.dump(m, f)
    return rows


@pytest.mark.parametrize("selector", ["--broken", "--unplaced", "--older-than"])
@pytest.mark.parametrize("v2", [False, True])
def test_selectors_archive_and_restore_raw_names(iso, raw_mappings, selector, v2):
    cfg = iso.cfg
    if v2:
        for name in raw_mappings:
            mapping.set_fields(cfg, name, legacy_fixture=True)
    original = {name: mapping.load(cfg, name) for name in raw_mappings}
    opts = [selector, "30"] if selector == "--older-than" else [selector]
    preview = iso.run("archive", *opts, check=0)
    for name, m in original.items():
        assert "would archive " + name in preview.stdout
        assert mapping.load(cfg, name) == m
        with pytest.raises(CctError, match="invalid session name"):
            names.validate_name(name)  # normal validation is unchanged
    iso.run("archive", *opts, "--apply", "--why", "legacy typo junk", check=0)
    archived = json.loads(iso.run("ls", "--archived", "--json", check=0).stdout)["archived"]
    assert {m["name"] for m in archived} == set(original)
    plain = iso.run("ls", "--archived", check=0).stdout
    for name, m in original.items():
        assert name in plain
        assert not os.path.exists(mapping.path(cfg, name))
        assert mapping.load(cfg, name) is None
        saved = mapping.load_archived(cfg, name)
        assert saved["tmux_name"] == name
        assert saved["uuid"] == m["uuid"]
        assert saved["archive"]["why"] == "legacy typo junk"
        if v2:
            cid = m["cct_uuid"]
            assert not os.path.exists(ids.record_path(cfg, cid))
            assert ids.load_record(mapping.archive_config(cfg), cid)["name"] == name
    # Option-shaped names require the literal-name separator.
    iso.run("unarchive", "--", "--help", check=0)
    iso.run("unarchive", "--", "--version", "spawn---help", check=0)
    for name, m in original.items():
        restored = mapping.load(cfg, name)
        assert restored["tmux_name"] == name
        assert restored["uuid"] == m["uuid"]
        assert restored.get("cct_uuid") == m.get("cct_uuid")
        assert restored["archive"]["state"] == "active"
    assert mapping.archived_names(cfg) == []


def test_explicit_raw_names_and_help_disambiguation(iso, raw_mappings):
    for name in raw_mappings:
        original = mapping.load(iso.cfg, name)
        if name.startswith("-"):
            iso.run("archive", name, check=0 if name == "--help" else 1)
            assert mapping.load(iso.cfg, name) == original
        args = ["--", name] if name.startswith("-") else [name]
        preview = iso.run("archive", "--dry-run", *args, check=0)
        assert "would archive " + name in preview.stdout
        assert mapping.load(iso.cfg, name)["tmux_name"] == name
        iso.run("archive", "--why", "--", *args, check=0)
        saved = mapping.load_archived(iso.cfg, name)
        assert saved["tmux_name"] == name
        assert saved["archive"]["why"] == "--"
        if name.startswith("-"):
            iso.run("unarchive", name, check=0 if name == "--help" else 1)
            assert mapping.load_archived(iso.cfg, name) == saved
            assert mapping.load(iso.cfg, name) is None
    # No record named -h: the normal help surface remains available.
    help_text = iso.run("archive", "-h", check=0).stdout
    assert help_text.startswith("cct archive ") and "would archive" not in help_text
    # A missing raw name is never treated as permission to create a record.
    iso.run("archive", "--", "--missing", check=1)
    iso.run("unarchive", "--", "--missing", check=1)
    assert not os.path.exists(mapping.path(iso.cfg, "--missing"))


def test_literal_option_names_empty_records_and_case_are_preserved(iso):
    cfg = iso.cfg
    os.makedirs(cfg.map_dir, exist_ok=True)
    for name in ("--broken", "Old Agent.Name", "empty---legacy"):
        with open(mapping.path(cfg, name), "w") as f:
            json.dump({}, f)
    preview = iso.run("archive", "--broken", check=0).stdout
    assert all(
        "would archive " + n in preview for n in ("--broken", "Old Agent.Name", "empty---legacy")
    )
    for name in ("--broken", "Old Agent.Name", "empty---legacy"):
        iso.run("archive", "--", name, check=0)
        assert mapping.load_archived(cfg, name)["archive"]["state"] == "archived"
        iso.run("unarchive", "--", name, check=0)
        assert mapping.load(cfg, name)["archive"]["state"] == "active"


@pytest.mark.parametrize("name", ["", ".", "..", "../outside", "/absolute", "nul\0name"])
def test_raw_name_cannot_escape_store_or_create_locks_elsewhere(iso, name):
    cfg = iso.cfg
    for operation in (
        lambda: mapping.archive_source(cfg, name),
        lambda: mapping.archive_mapping(cfg, name, check=lambda m: None),
        lambda: archive.run(cfg, World(cfg), [name], dry_run=True, out=io.StringIO()),
    ):
        with pytest.raises(CctError, match="stored name, not a path"):
            operation()
    assert not os.path.exists(cfg.map_dir)


def test_raw_missing_name_is_refused_in_process(iso):
    assert cli.cmd_archive(iso.cfg, ["--broken"]) == 0
    with pytest.raises(CctError, match="no saved mapping"):
        archive.run(iso.cfg, World(iso.cfg), ["nonexistent---legacy"], dry_run=True)


def test_raw_record_with_live_pty_owner_still_refuses(iso, raw_mappings):
    from cct import ptyhost

    cfg = iso.cfg
    mapping.set_fields(cfg, "spawn---help", pty=True)
    m = mapping.load(cfg, "spawn---help")
    ident = mapping.session_ident(m)
    os.makedirs(cfg.pty_dir, exist_ok=True)
    with open(ptyhost.record_path(cfg, ident), "w") as f:
        json.dump({"holder_pid": os.getpid(), "holder_start": ptyhost._proc_start(os.getpid())}, f)
    r = iso.run("archive", "spawn---help", check=2)
    assert "pty-held" in r.stderr
    assert mapping.load(cfg, "spawn---help") == m


def test_help_without_raw_mapping_is_still_help(iso):
    for verb in ("archive", "unarchive", "who"):
        assert iso.run(verb, "--help", check=0).stdout.startswith("cct " + verb + " ")
    iso.run("archive", "--", "--help", check=1)


def test_raw_v2_only_record_keeps_its_literal_name_and_id(iso, raw_mappings):
    cfg = iso.cfg
    name = "--help"
    m = mapping.set_fields(cfg, name, legacy_fixture=True)
    # Simulate a lost mirror without deleting any fixture artifact.
    os.rename(mapping.path(cfg, name), os.path.join(iso.state_dir, "help-mirror.preserved"))
    assert name in mapping.all_names(cfg)
    iso.run("archive", "--dry-run", "--", name, check=0)
    iso.run("archive", "--", name, check=0)
    assert mapping.load_archived(cfg, name)["cct_uuid"] == m["cct_uuid"]
    iso.run("unarchive", "--", name, check=0)
    restored = mapping.load(cfg, name)
    assert (restored["tmux_name"], restored["cct_uuid"]) == (name, m["cct_uuid"])


@pytest.mark.parametrize("archived", [False, True])
@pytest.mark.parametrize("v2", [False, True])
def test_help_never_moves_a_raw_help_record(iso, raw_mappings, archived, v2):
    cfg = iso.cfg
    if v2:
        mapping.set_fields(cfg, "--help", legacy_fixture=True)
    if archived:
        iso.run("archive", "--", "--help", check=0)
    active_before = mapping.load(cfg, "--help")
    archived_before = mapping.load_archived(cfg, "--help")
    for verb in ("archive", "unarchive"):
        for flag in ("--help", "-h"):
            assert iso.run(verb, flag, check=0).stdout.startswith("cct " + verb + " ")
            assert mapping.load(cfg, "--help") == active_before
            assert mapping.load_archived(cfg, "--help") == archived_before
