"""State files are never silently lost (FABLE-SWEEP-schema, 2026-12-26).

A checkpoint, identity record, mapping or settings file that is there but cannot be read is never
taken for an empty one: the writer refuses, or moves it aside and rebuilds it.
"""

import io
import json
import os

import pytest

from cct import (
    __version__,
    codexid,
    cwdmig,
    dbmappings,
    deprecations,
    fleetcarry,
    ids,
    initcmd,
    isolation,
    journal,
    jsonio,
    ledger,
    lifecycle,
    limits,
    mapping,
    membership,
    privacy,
    registry,
    rename,
    schema,
    settings,
)
from cct.config import Config
from cct.errors import EXIT_BLOCKED, EXIT_FAILED, CctError, NoMappingError

TORN = '{"as_of": 4, "rec'


def _cfg(tmp_path, **env):
    home = tmp_path / "home"
    (home / "Agent").mkdir(parents=True, exist_ok=True)
    cfg = Config.from_env(
        {
            "HOME": str(home),
            "PATH": "/usr/bin:/bin",
            "CCT_TEST_MODE": "1",
            "CCT_NO_DAEMON": "1",
            "CCT_DIR": str(home / ".cct"),
            "CCT_ROOT": str(home / "Agent"),
            **env,
        }
    )
    cfg.ensure_dirs()
    return cfg


def _read(path):
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def _write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


def _asides(path, tag="corrupt"):
    d, base = os.path.split(path)
    return sorted(os.path.join(d, f) for f in os.listdir(d) if f.startswith(f"{base}.{tag}-"))


def _agents(cfg, *names):
    return {n: mapping.upsert(cfg, n, cwd=cfg.agent_root, uuid=f"u-{n}") for n in names}


def _names(cfg):
    return sorted(r["name"] for r in journal.replay(cfg).values())


# ── shared helpers ───────────────────────────────────────────────────────────
def test_stf_01_move_aside_keeps_every_copy(tmp_path, monkeypatch):
    monkeypatch.setattr(jsonio.time, "strftime", lambda *a: "20260101T000000Z")
    p = str(tmp_path / "x.json")
    for body in ("one", "two"):  # two within one second
        _write(p, body)
        jsonio.move_aside(p)
    assert [_read(a) for a in _asides(p)] == ["one", "two"]
    assert not os.path.exists(p)


def test_stf_02_read_existing_defaults_only_for_a_missing_file(tmp_path):
    p = str(tmp_path / "x.json")
    assert jsonio.read_existing(p, 7) == 7
    _write(p, '{"a": 1}')
    assert jsonio.read_existing(p) == {"a": 1}
    _write(p, "{")
    with pytest.raises(ValueError, match="Expecting"):
        jsonio.read_existing(p, 7)


# ── item 1: the journal checkpoint ───────────────────────────────────────────
@pytest.mark.parametrize("body", [TORN, "[]", '{"records": {}}', '{"as_of": 1}'])
def test_stf_10_unreadable_checkpoint_stops_rotation_and_prune(tmp_path, body):
    cfg = _cfg(tmp_path)
    _agents(cfg, "a", "b", "c")
    journal.rotate(cfg, force=True)
    mapping.set_fields(cfg, "c", model="x")
    ck = journal.checkpoint_path(cfg)
    _write(ck, body)
    before = sorted(os.listdir(cfg.journal_dir))
    for act in (lambda: journal.rotate(cfg, force=True), lambda: journal.prune(cfg, keep=0)):
        with pytest.raises(CctError, match="cannot be read") as e:
            act()
        assert ck in str(e.value) and e.value.exit_code == EXIT_BLOCKED
    assert sorted(os.listdir(cfg.journal_dir)) == before and _read(ck) == body


def test_stf_11_compact_moves_it_aside_and_rebuilds_from_the_segments(tmp_path, capsys):
    cfg = _cfg(tmp_path)
    _agents(cfg, "a", "b", "c")
    journal.rotate(cfg, force=True)
    journal.prune(cfg, keep=0)  # an archived segment is still a source
    _agents(cfg, "d")
    journal.rotate(cfg, force=True)
    mapping.set_fields(cfg, "c", model="x")
    want = journal.replay(cfg)
    ck = journal.checkpoint_path(cfg)
    _write(ck, TORN)
    assert journal.replay(cfg) == want  # rebuilt in memory, nothing written
    assert _read(ck) == TORN
    journal.compact(cfg)
    assert [_read(a) for a in _asides(ck)] == [TORN]
    assert _asides(ck)[0] in capsys.readouterr().err
    assert json.loads(_read(ck))["records"] == want
    journal.rotate(cfg, force=True)
    journal.prune(cfg, keep=0)
    assert _names(cfg) == ["a", "b", "c", "d"]


def test_stf_12_missing_checkpoint_is_rebuilt_by_the_next_rotation(tmp_path):
    cfg = _cfg(tmp_path)
    _agents(cfg, "a", "b")
    journal.rotate(cfg, force=True)
    os.unlink(journal.checkpoint_path(cfg))
    _agents(cfg, "c")
    assert journal.rotate(cfg, force=True)
    assert sorted(
        r["name"] for r in json.loads(_read(journal.checkpoint_path(cfg)))["records"].values()
    ) == ["a", "b", "c"]


def test_stf_13_no_rebuild_around_a_hole(tmp_path):
    cfg = _cfg(tmp_path)
    for n in ("a", "b"):
        _agents(cfg, n)
        journal.rotate(cfg, force=True)
    ck, seg = journal.checkpoint_path(cfg), journal.segment_path(cfg, 1)
    _write(ck, TORN)

    def refused(match):
        with pytest.raises(CctError, match=match) as e:
            journal.compact(cfg)
        assert e.value.exit_code == EXIT_BLOCKED
        assert _read(ck) == TORN and _asides(ck) == []

    body = _read(seg)
    os.rename(seg, seg + ".away")
    refused("identity.000001.jsonl cannot be read")
    _write(seg, body + "x\n")
    refused("does not match its seal")
    seals = _read(journal.seals_path(cfg)).splitlines(keepends=True)
    _write(journal.seals_path(cfg), seals[1])
    refused("events 1 to .* are missing")
    _write(journal.seals_path(cfg), "")
    refused("events 1 to .* are missing")


def test_stf_14_an_append_survives_a_rotation_that_cannot_run(tmp_path, capsys):
    cfg = _cfg(tmp_path)
    _agents(cfg, "a")
    journal.rotate(cfg, force=True)
    _write(journal.checkpoint_path(cfg), TORN)
    cfg.env["CCT_JOURNAL_MAX_BYTES"] = "1"
    _agents(cfg, "b")
    assert "was not rotated" in capsys.readouterr().err
    assert len(journal.read_seals(cfg)) == 1
    assert _names(cfg) == ["a", "b"]


def test_stf_15_a_seal_without_its_rename_is_read_once(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    _agents(cfg, "a")

    def crash(*a):
        raise OSError("killed")

    with monkeypatch.context() as mp:
        mp.setattr(journal, "_finish_seal", crash)
        with pytest.raises(OSError, match="killed"):
            journal.rotate(cfg, force=True)
    os.unlink(journal.checkpoint_path(cfg))
    assert _names(cfg) == ["a"]


def test_stf_16_the_lock_follows_a_renamed_segment(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    _agents(cfg, "a")
    real, calls = os.stat, []

    def gone_once(p, *a, **k):
        if p == journal.journal_path(cfg) and not calls:
            calls.append(p)
            raise FileNotFoundError(p)
        return real(p, *a, **k)

    monkeypatch.setattr(journal.os, "stat", gone_once)
    with journal._active_lock(cfg):
        assert calls == [journal.journal_path(cfg)]


def test_stf_17_a_newer_journal_event_refuses_the_replay(tmp_path):
    cfg = _cfg(tmp_path)
    _agents(cfg, "a")
    jsonio.append_jsonl_seq(journal.journal_path(cfg), {"op": "spawn", "schema": 99})
    with pytest.raises(CctError, match="schema 99"):
        journal.rotate(cfg, force=True)
    assert journal.read_seals(cfg) == []


# ── item 2: the identity record ──────────────────────────────────────────────
def test_stf_20_no_write_mints_over_an_unreadable_record(tmp_path):
    cfg = _cfg(tmp_path)
    cid = _agents(cfg, "ag")["ag"]["cct_uuid"]
    rp = ids.record_path(cfg, cid)
    size = os.path.getsize(journal.journal_path(cfg))
    for body in ('{"schema": 2, "cct_', "[]"):
        _write(rp, body)
        for act in (
            lambda: mapping.set_fields(cfg, "ag", model="y"),
            lambda: mapping.upsert(cfg, "ag", cwd="/w"),
            lambda: mapping.rename_mapping(cfg, "ag", "ag2"),
            lambda: mapping.archive_mapping(cfg, "ag", check=lambda m: None),
            lambda: ids.write_record(cfg, {"cct_uuid": cid, "name": "ag"}),
        ):
            with pytest.raises(CctError, match="cannot be read") as e:
                act()
            assert rp in str(e.value) and e.value.exit_code == EXIT_BLOCKED
        assert _read(rp) == body
    assert mapping.load(cfg, "ag")["cct_uuid"] == cid  # reads still answer from the mirror
    assert [f for f in os.listdir(ids.ids_dir(cfg)) if f.endswith(".json")].count(
        cid + ".json"
    ) == 1
    assert os.path.getsize(journal.journal_path(cfg)) == size  # nothing journaled


def test_stf_21_the_index_names_the_record_when_the_mirror_does_not(tmp_path):
    cfg = _cfg(tmp_path)
    cid = _agents(cfg, "ag")["ag"]["cct_uuid"]
    _write(ids.record_path(cfg, cid), "{")
    os.unlink(mapping.path(cfg, "ag"))
    with pytest.raises(CctError, match=cid):
        mapping.upsert(cfg, "ag", cwd="/w")


def test_stf_22_a_missing_record_keeps_the_mirrors_id(tmp_path):
    cfg = _cfg(tmp_path)
    cid = _agents(cfg, "ag")["ag"]["cct_uuid"]
    for act in (
        lambda: mapping.set_fields(cfg, "ag", model="y"),
        lambda: mapping.upsert(cfg, "ag", cwd="/w"),
        lambda: mapping.rename_mapping(cfg, "ag", "ag2"),
    ):
        os.unlink(ids.record_path(cfg, cid))
        assert act()["cct_uuid"] == cid
    # a pointer to a record that lives under ANOTHER name is a ghost: not this agent's id
    jsonio.write_json_atomic(mapping.path(cfg, "ghost"), {"tmux_name": "ghost", "cct_uuid": cid})
    with pytest.raises(NoMappingError, match="it is 'ag2' now"):
        mapping.set_fields(cfg, "ghost", model="z")  # X7: a field write makes no agent
    assert mapping.upsert(cfg, "ghost", cwd="/w")["cct_uuid"] != cid


def test_stf_29_a_field_write_adds_no_name_to_a_mirror_without_one(tmp_path):
    cfg = _cfg(tmp_path)
    jsonio.write_json_atomic(mapping.path(cfg, "old"), {"cwd": "/w"})  # no record, no tmux_name
    out = mapping.set_fields(cfg, "old", model="y")
    assert out["model"] == "y" and "tmux_name" not in out
    assert "tmux_name" not in json.loads(_read(mapping.path(cfg, "old")))


def test_stf_23_reconcile_restores_the_record_from_the_journal(tmp_path, monkeypatch, capsys):
    from cct import cli

    cfg = _cfg(tmp_path)
    cid = _agents(cfg, "ag", "other")["ag"]["cct_uuid"]
    rp = ids.record_path(cfg, cid)
    want = _read(rp)
    _write(rp, "{")
    assert cli.cmd_journal(cfg, ["reconcile"]) == 0
    assert f"unreadable-record: {cid}" in capsys.readouterr().out and _read(rp) == "{"
    assert cli.cmd_journal(cfg, ["reconcile", "--apply"]) == 0
    assert "restored" in capsys.readouterr().out
    assert _read(rp) == want and [_read(a) for a in _asides(rp)] == ["{"]
    assert journal.reconcile(cfg, apply=True) == []
    # repaired by someone else between the scan and the lock: theirs is kept
    assert journal._heal_record(cfg, {"cct_uuid": cid}) is False and _read(rp) == want


@pytest.mark.parametrize("how", ["journal off", "journal damaged"])
def test_stf_24_reconcile_falls_back_to_the_mirror(tmp_path, how):
    cfg = _cfg(tmp_path)
    cid = _agents(cfg, "aa", "ag", "zz")["ag"]["cct_uuid"]
    mapping.set_fields(cfg, "ag", model="m1")
    if how == "journal off":
        cfg.env["CCT_JOURNAL"] = "off"
    else:
        jsonio.append_jsonl_seq(journal.journal_path(cfg), {"op": "spawn", "schema": 99})
    _write(ids.record_path(cfg, cid), "{")
    (d,) = journal.reconcile(cfg, apply=True)
    assert d["healed"] is True
    rec = ids.load_record(cfg, cid)
    assert (rec["name"], rec["model"], rec["engine_uuid"]) == ("ag", "m1", "u-ag")


def test_stf_25_a_record_nobody_can_restore_stays(tmp_path, capsys):
    from cct import cli

    cfg = _cfg(tmp_path)
    rp = ids.record_path(cfg, "lost")
    _write(rp, "{")
    assert cli.cmd_journal(cfg, ["reconcile", "--apply"]) == EXIT_BLOCKED
    got = capsys.readouterr()
    assert "not restored" in got.out and "left as they are" in got.err
    assert _read(rp) == "{" and _asides(rp) == []


def test_stf_26_unreadable_mapping(tmp_path, capsys):
    cfg = _cfg(tmp_path)
    cid = _agents(cfg, "ag")["ag"]["cct_uuid"]
    mf = mapping.path(cfg, "ag")
    _write(mf, "{nope")  # the record stands behind it: aside, then a new mirror
    assert mapping.set_fields(cfg, "ag", model="y")["cct_uuid"] == cid
    assert [_read(a) for a in _asides(mf)] == ["{nope"]
    assert _asides(mf)[0] in capsys.readouterr().err
    legacy = mapping.path(cfg, "old")  # nothing behind it: refused
    _write(legacy, "{nope")
    with pytest.raises(CctError, match="no identity record") as e:
        mapping.set_fields(cfg, "old", model="y")
    assert legacy in str(e.value) and _read(legacy) == "{nope"
    with pytest.raises(CctError, match="appeared while renaming"):
        mapping.rename_mapping(cfg, "ag", "old")
    assert _read(legacy) == "{nope"


def test_stf_28_a_sweep_survives_one_unreadable_record(tmp_path):
    cfg = _cfg(tmp_path)
    cid = mapping.upsert(cfg, "cx", cwd="/w", engine="codex")["cct_uuid"]
    _write(ids.record_path(cfg, cid), "{")
    got, why = codexid._reconcile(cfg, "cx", "observed-id")
    assert got == "observed-id" and cid in why
    assert "already mapped" not in why  # damage is not a shared id (#1415's catch sits inside)
    assert _read(ids.record_path(cfg, cid)) == "{"
    mapping.upsert(cfg, "owner", cwd="/w", engine="codex", uuid="theirs")
    mapping.upsert(cfg, "late", cwd="/w", engine="codex")
    got, why = codexid._reconcile(cfg, "late", "theirs")
    assert got == "" and "already mapped to another name" in why


def test_stf_27_writers_refuse_a_newer_mirror(tmp_path):
    cfg = _cfg(tmp_path)
    _agents(cfg, "ag")
    body = json.dumps({"tmux_name": "ag", "schema": 9})
    _write(mapping.path(cfg, "ag"), body)
    for act in (
        lambda: mapping.set_fields(cfg, "ag", model="y"),
        lambda: mapping.upsert(cfg, "ag", cwd="/w"),
    ):
        with pytest.raises(CctError, match="schema 9"):
            act()
    assert _read(mapping.path(cfg, "ag")) == body


# ── item 3: the settings file ────────────────────────────────────────────────
@pytest.fixture
def human(monkeypatch):
    who = {"why": ""}
    monkeypatch.setattr(isolation, "_not_human", lambda cfg: who["why"])
    monkeypatch.setattr(settings, "_NOTED", set(), raising=False)
    privacy.reset()
    yield who
    privacy.reset()


def _settings(cfg, doc):
    p = os.path.join(cfg.cct_dir, "settings.json")
    _write(p, doc if isinstance(doc, str) else json.dumps(doc))
    privacy.reset()
    return p


def _row(scope, key, value, kind="fleet"):
    return {"scope_kind": kind, "scope": scope, "key": key, "value": value}


PRIVATE = _row("f1", "private", {"on": True})
HOST = {**_row("h1", "k", 1, "host"), "extra": 2}


def _readers(cfg):
    return (
        lambda: settings.stored(cfg, "fleet", "f1", "limits"),
        lambda: limits.fleet_has_limits(cfg, "f1"),
        lambda: isolation.enabled(cfg, "acme", "f1"),
    )


def _all_private(cfg):
    """Privacy does not raise on a store it cannot read: every fleet counts as private."""
    privacy.reset()
    assert privacy.undecided(cfg)
    assert privacy.is_private_fleet(cfg, "f1") and privacy.is_private_fleet(cfg, "other")


def test_stf_30_an_unknown_row_is_skipped_once_and_kept(tmp_path, capsys, human):
    cfg = _cfg(tmp_path)
    p = _settings(cfg, {"v": 1, "settings": [HOST, PRIVATE]})
    for read in _readers(cfg):
        read()
    err = capsys.readouterr().err
    assert privacy.is_private_fleet(cfg, "f1") and settings.problem(cfg) == ""
    assert err.count("unknown scope kind host") == 1 and p in err
    settings.set_value(cfg, "fleet", "f1", "limits", {"pids": 5})
    assert HOST in json.loads(_read(p))["settings"]
    assert settings.stored(cfg, "fleet", "f1", "limits") == {"pids": 5}


def test_stf_31_a_newer_file_is_read_only(tmp_path, capsys, human):
    cfg = _cfg(tmp_path)
    p = _settings(cfg, {"v": 2, "settings": [PRIVATE]})
    body = _read(p)
    assert privacy.is_private_fleet(cfg, "f1")
    assert "v 2, newer than this cct" in capsys.readouterr().err
    with pytest.raises(CctError, match="written by a newer cct") as e:
        settings.set_value(cfg, "global", "", "x", 1)
    assert p in str(e.value) and _read(p) == body and _asides(p) == []


def test_stf_32_a_newer_file_is_not_rewritten_as_a_repair(tmp_path, human):
    cfg = _cfg(tmp_path)
    p = _settings(cfg, {"v": 2, "settings": [PRIVATE, {"scope_kind": "fleet", "new": 1}]})
    body = _read(p)
    _all_private(cfg)
    with pytest.raises(CctError, match=r"row 1: .*v 2, written by a newer cct.*Upgrade") as e:
        settings.set_value(cfg, "global", "", "x", 1)
    assert p in str(e.value) and _read(p) == body and _asides(p) == []


DAMAGED = [
    ("{torn", "JSON object"),
    ({"v": 0, "settings": []}, "not a version number"),
    ({"v": 1, "settings": {}}, "must be an array"),
    ({"v": 1, "settings": [PRIVATE, {"scope_kind": "fleet", "scope": "f2"}]}, "row 1"),
    ({"v": 1, "settings": [PRIVATE, 7]}, "row 1"),
    ({"v": 1, "settings": [PRIVATE, PRIVATE]}, "row 1: duplicate"),
    ("", "it is empty"),
    (" \n", "it is empty"),
    *(
        ({"v": 1, "settings": [PRIVATE, {**HOST, "key": key}]}, "row 1: security key")
        for key in ("isolation", "isolation@x", "private", "limits", "net", "sandbox", 7)
    ),
]


@pytest.mark.parametrize(("doc", "why"), DAMAGED)
def test_stf_33_damaged_file_every_reader_refuses_and_a_human_repairs(
    tmp_path, capsys, human, doc, why
):
    cfg = _cfg(tmp_path)
    p = _settings(cfg, doc)
    body = _read(p)
    for read in _readers(cfg):
        with pytest.raises(CctError, match=why) as e:  # closed: never "not private", "no limits"
            read()
        assert p in str(e.value)
    _all_private(cfg)
    assert why in settings.problem(cfg)
    human["why"] = "under an agent"
    with pytest.raises(CctError, match="only the human may"):
        settings.command(cfg, ["set", "x", "1"])
    assert _read(p) == body and _asides(p) == []
    human["why"] = ""
    assert settings.command(cfg, ["set", "x", "1"]) == 0
    assert [_read(a) for a in _asides(p)] == [body]
    assert _asides(p)[0] in capsys.readouterr().err
    kept = settings.rows(cfg)
    assert _row("", "x", "1", "global") in kept
    assert (PRIVATE in kept) == ("private" in body)
    with open(os.path.join(cfg.cct_dir, "isolation-audit.jsonl"), encoding="utf-8") as fh:
        audit = [json.loads(line) for line in fh]
    assert [(r["verb"], r["verdict"]) for r in audit] == [
        ("settings-repair", "refused"),
        ("settings-repair", "ok"),
    ]


def test_stf_34_bytes_that_are_not_text(tmp_path, human):
    cfg = _cfg(tmp_path)
    p = _settings(cfg, "x")
    with open(p, "wb") as fh:
        fh.write(b"\xff\xfe")
    with pytest.raises(CctError, match="cannot be used"):
        settings.rows(cfg)


def test_stf_35_a_repair_never_leaves_a_moment_without_settings(tmp_path, monkeypatch, human):
    cfg = _cfg(tmp_path)
    p = _settings(cfg, "{torn")

    def full(*a, **k):
        assert _read(p) == "{torn"  # still in place while the new one is written
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as patch:
        patch.setattr(settings, "write_json_atomic", full)
        with pytest.raises(OSError, match="No space"):
            settings.set_value(cfg, "global", "", "x", 1)
    assert [_read(a) for a in _asides(p)] == ["{torn"]
    for read in _readers(cfg):
        with pytest.raises(CctError, match="cannot be used"):
            read()
    _all_private(cfg)


def test_stf_36_a_repair_recovers_private_fleets_or_says_it_cannot(tmp_path, capsys, human):
    cfg = _cfg(tmp_path)
    mirror = os.path.join(cfg.cct_dir, privacy.MIRROR)
    _write(mirror, '{"v": 1, "fleets": ["f1", "", 3]}')
    _settings(cfg, "")
    settings.set_value(cfg, "global", "", "x", 1)
    assert PRIVATE in settings.rows(cfg)
    assert "NOT be recovered" not in capsys.readouterr().err
    for body in ("{", "[]", '{"fleets": 3}'):
        settings._NOTED.clear()
        _write(mirror, body)
        _settings(cfg, "")
        settings.set_value(cfg, "global", "", "x", 1)
        err = capsys.readouterr().err
        assert "NOT be recovered" in err and mirror in err


def test_stf_37_doctor_names_a_settings_file_that_went_missing(tmp_path, human):
    cfg = _cfg(tmp_path)
    assert settings.problem(cfg) == ""  # never had one
    settings.set_value(cfg, "global", "", "x", 1)
    p = settings.dbsmall.path(cfg, "settings")
    assert settings.problem(cfg) == ""
    os.unlink(p)
    assert f"{p} is missing" in settings.problem(cfg)
    os.unlink(p + ".lock")
    assert settings.problem(cfg) == ""
    _write(os.path.join(cfg.cct_dir, privacy.MIRROR), '{"v": 1, "fleets": ["f1"]}')
    assert "private-fleet list (f1)" in settings.problem(cfg)
    _write(os.path.join(cfg.cct_dir, privacy.MIRROR), "[]")
    assert "private-fleet list (unreadable)" in settings.problem(cfg)
    _write(p + ".corrupt-20260101T000000Z", "{")
    assert any(".corrupt-20260101T000000Z" in line for line in initcmd.state_problems(cfg))


def test_stf_38_keep_copy_never_replaces_a_name_taken_in_between(tmp_path, monkeypatch):
    p = str(tmp_path / "x.json")
    _write(p, "new")
    _write(p + ".taken", "old")
    names = iter([p + ".taken", p + ".free"])
    monkeypatch.setattr(jsonio, "_aside_name", lambda *a: next(names))
    assert jsonio.keep_copy(p) == p + ".free"
    assert [_read(p + x) for x in ("", ".taken", ".free")] == ["new", "old", "new"]


# ── doctor lists what a write refuses ────────────────────────────────────────
def test_stf_40_doctor_names_every_unreadable_file(tmp_path, human):
    cfg = _cfg(tmp_path)
    assert initcmd.state_problems(cfg) == []
    cid = _agents(cfg, "ag")["ag"]["cct_uuid"]
    _write(ids.record_path(cfg, cid), "{")
    _write(journal.checkpoint_path(cfg), TORN)
    p = _settings(cfg, "{")
    lines = initcmd.state_problems(cfg)
    for path in (journal.checkpoint_path(cfg), p, ids.record_path(cfg, cid)):
        assert sum(path in line for line in lines) == 1
    checks = [c for c in initcmd.checks(cfg) if c[0] == "state file"]
    assert [(ok, line, required) for _n, ok, line, required in checks] == [
        (False, line, True) for line in lines
    ]
    db_cfg = _cfg(tmp_path, CCT_DB="on", CCT_DB_PRIMARY="local", CCT_DB_STORES="mappings")
    assert not any("identity record" in line for line in initcmd.state_problems(db_cfg))
    assert journal.unreadable_drifts(db_cfg) == []


# ── items 4 to 6 and 11: migrate-cwds and repoint ────────────────────────────
def _placed(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    os.makedirs(os.path.join(cfg.agent_root, "orgA", "proj"))
    target = os.path.join(cfg.agent_root, "orgA")
    monkeypatch.setattr(cwdmig, "_derive_org", lambda *a: (target, "at-root/project"))
    return cfg, target


def _run(fn, *a, **k):
    out = io.StringIO()
    assert fn(*a, **k, out=out) == 0
    return out.getvalue()


def test_stf_50_a_trailing_slash_is_repointed_once(tmp_path, monkeypatch):
    cfg, target = _placed(tmp_path, monkeypatch)
    mapping.upsert(cfg, "ts", cwd=cfg.agent_root + "/", uuid="u1")
    reg = os.path.join(target, "proj", "cct-agents.json")
    _write(reg, json.dumps({"agents": {"k": {"name": "z", "cwd": cfg.agent_root + "/"}}}))
    assert reg in registry.all_paths(cfg)
    out = _run(cwdmig.run, cfg, apply=True)
    assert "1 mapping + 1 registry row(s) repointed" in out and "meanwhile" not in out
    assert mapping.load(cfg, "ts")["cwd"] == target
    assert json.loads(_read(reg))["agents"]["k"]["cwd"] == target
    assert "0 mapping + 0 registry" in _run(cwdmig.run, cfg, apply=True)


@pytest.mark.parametrize("agents", [[{"name": "x"}], None])
def test_stf_51_a_registry_without_an_agents_object_is_held(tmp_path, monkeypatch, agents):
    cfg, target = _placed(tmp_path, monkeypatch)
    mapping.upsert(cfg, "ok", cwd=cfg.agent_root, uuid="u1")
    reg = os.path.join(target, "proj", "cct-agents.json")
    _write(reg, json.dumps({"agents": agents}))
    out = _run(cwdmig.run, cfg)
    assert any("HOLD" in ln and reg in ln and "not an object" in ln for ln in out.splitlines())
    assert "0 registry row(s)" not in _run(cwdmig.repoint, cfg, "ok", target)


def test_stf_52_a_declined_repoint_writes_nothing_and_is_not_counted(tmp_path, monkeypatch):
    cfg, target = _placed(tmp_path, monkeypatch)
    mapping.upsert(cfg, "ag", cwd="/moved/by/itself", uuid="u1")
    size = os.path.getsize(journal.journal_path(cfg))
    monkeypatch.setattr(mapping, "load_listing", lambda c, n: {"cwd": cfg.agent_root})
    ch = cwdmig.Change("mapping", "ag", "", cfg.agent_root, target, "at-root/project")
    assert cwdmig._apply_mappings(cfg, [ch]) == (0, 1)
    assert os.path.getsize(journal.journal_path(cfg)) == size
    assert mapping.load(cfg, "ag")["cwd"] == "/moved/by/itself"


def test_stf_53_a_paneless_identity_is_held(tmp_path, monkeypatch):
    cfg, _target = _placed(tmp_path, monkeypatch)
    mapping.upsert(cfg, "call", cwd=cfg.agent_root)
    mapping.set_fields(cfg, "call", kind="call")
    assert "pane-less" in _run(cwdmig.run, cfg, apply=True)
    assert mapping.load(cfg, "call")["cwd"] == cfg.agent_root


def test_stf_54_no_uuid_matches_no_registry_row(tmp_path):
    reg = str(tmp_path / "cct-agents.json")
    _write(reg, json.dumps({"agents": {"": {"name": "other", "cwd": "/w"}}}))
    assert cwdmig._rows_matching(reg, "me", {"uuid": ""}, "/w") == []


# ── one damaged record in a list: named, and the others are still written ─────
def _one_torn(cfg, **kw):
    """Agents a, b, c alike, with the identity record of `b` torn; returns that file."""
    made = {n: mapping.upsert(cfg, n, uuid=f"u-{n}", **kw) for n in ("a", "b", "c")}
    rp = ids.record_path(cfg, made["b"]["cct_uuid"])
    _write(rp, "{")
    return rp


def _rename_fleet(cfg, monkeypatch, out):
    monkeypatch.setattr(lifecycle, "self_session_name", lambda *a: "")
    monkeypatch.setattr(membership, "check_rename_fleet", lambda *a: None)
    monkeypatch.setattr(fleetcarry, "carry", lambda *a, **k: None)
    return rename.rename_fleet(cfg, None, "old", "new", out=out)


def test_stf_55_rename_fleet_names_a_damaged_member_and_retags_the_rest(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    rp = _one_torn(cfg, cwd="/w", fleet="old")
    out = io.StringIO()
    assert _rename_fleet(cfg, monkeypatch, out) == EXIT_FAILED
    assert "FAILED b: keeps fleet 'old'" in out.getvalue() and rp in out.getvalue()
    assert "NOT retagged: b " in out.getvalue() and "fleet: done" not in out.getvalue()
    assert [mapping.load(cfg, n)["fleet"] for n in "abc"] == ["new", "old", "new"]
    assert _read(rp) == "{"
    assert journal.reconcile(cfg, apply=True)[0]["healed"]
    assert _rename_fleet(cfg, monkeypatch, out) == 0  # repaired: a second run finishes it
    assert mapping.load(cfg, "b")["fleet"] == "new"


def test_stf_56_migrate_cwds_names_a_damaged_agent_and_moves_the_rest(tmp_path, monkeypatch):
    cfg, target = _placed(tmp_path, monkeypatch)
    rp = _one_torn(cfg, cwd=cfg.agent_root)
    out = io.StringIO()
    assert cwdmig.run(cfg, apply=True, out=out) == EXIT_FAILED
    assert "FAILED b: " in out.getvalue() and rp in out.getvalue()
    assert "2 mapping + " in out.getvalue() and "1 FAILED (named above)" in out.getvalue()
    assert [mapping.load(cfg, n)["cwd"] for n in "abc"] == [target, cfg.agent_root, target]


def test_stf_57_the_fleet_heal_names_a_damaged_agent_and_heals_the_rest(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    rp = _one_torn(cfg, cwd="/w")
    monkeypatch.setattr(registry, "ambiguous_fleets", lambda _c: {})
    monkeypatch.setattr(registry, "fleet_by_agent", lambda _c: dict.fromkeys("abc", "f"))
    out = io.StringIO()
    assert ids.reconcile_fleet(cfg, apply=True, out=out) == 2
    assert "NOT healed b: " in out.getvalue() and rp in out.getvalue()
    assert [mapping.load(cfg, n)["fleet"] for n in "abc"] == ["f", "", "f"]


def test_stf_58_a_store_that_does_not_answer_stops_the_run(tmp_path, monkeypatch):
    cfg, target = _placed(tmp_path, monkeypatch)
    refused, down = dbmappings.MappingRefusedError("no"), CctError("no answer", EXIT_FAILED)
    assert mapping.refused_alone(cfg, down)  # files: always about the one agent
    with monkeypatch.context() as mp:
        mp.setattr(dbmappings, "enabled", lambda c: True)
        said = [mapping.refused_alone(cfg, e) for e in (refused, NoMappingError("gone"), down)]
    assert said == [True, True, False]
    _one_torn(cfg, cwd=cfg.agent_root, fleet="old")
    monkeypatch.setattr(mapping, "refused_alone", lambda c, e: False)
    with pytest.raises(CctError, match="cannot be read"):
        rename._retag_fleet(cfg, "old", "new")
    ch = cwdmig.Change("mapping", "b", "", cfg.agent_root, target, "at-root/project")
    with pytest.raises(CctError, match="cannot be read"):
        cwdmig._apply_mappings(cfg, [ch])
    mapping.upsert(cfg, "d", cwd="/w")
    _write(ids.record_path(cfg, mapping.load(cfg, "d")["cct_uuid"]), "{")
    monkeypatch.setattr(registry, "ambiguous_fleets", lambda _c: {})
    monkeypatch.setattr(registry, "fleet_by_agent", lambda _c: {"d": "f"})
    with pytest.raises(CctError, match="cannot be read"):
        ids.reconcile_fleet(cfg, apply=True, out=io.StringIO())


# ── item 7: migrate-ids ──────────────────────────────────────────────────────
def _legacy(cfg, name, **kv):
    jsonio.write_json_atomic(mapping.path(cfg, name), {"tmux_name": name, "uuid": "", **kv})


@pytest.mark.parametrize("window", ["write_record", "from_legacy"])
def test_stf_60_a_killed_migration_finishes_the_same_identity(tmp_path, monkeypatch, window):
    cfg = _cfg(tmp_path)
    _legacy(cfg, "codex")
    assert "1 record(s) to create" in _run(ids.migrate, cfg, set())
    assert "cct_uuid" not in _read(mapping.path(cfg, "codex"))  # dry run

    def crash(*a, **k):
        raise KeyboardInterrupt

    with monkeypatch.context() as mp:
        mp.setattr(ids, window, crash)
        with pytest.raises(KeyboardInterrupt):
            ids.migrate(cfg, set(), apply=True)
    cid = json.loads(_read(mapping.path(cfg, "codex")))["cct_uuid"]
    assert "(kept)" in _run(ids.migrate, cfg, set(), apply=True)
    assert list(journal.replay(cfg)) == [cid]
    before = _read(mapping.path(cfg, "codex"))
    assert "1 already migrated" in _run(ids.migrate, cfg, set(), apply=True)
    assert _read(mapping.path(cfg, "codex")) == before
    assert ids.find_by_name(cfg, "codex")["cct_uuid"] == cid


def test_stf_61_a_live_write_first_wins_and_a_missing_pointer_is_added(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    _legacy(cfg, "live")
    monkeypatch.setattr(ids, "record_names", lambda c: set())  # the scan came before the write
    cid = mapping.set_fields(cfg, "live", model="m")["cct_uuid"]
    assert "1 already migrated" in _run(ids.migrate, cfg, set(), apply=True)
    assert [c for c, _r in ids.iter_raw_records(cfg)] == [cid]
    monkeypatch.undo()
    _legacy(cfg, "live")  # killed before the pointer, by an older cct
    _run(ids.migrate, cfg, set())
    assert "cct_uuid" not in _read(mapping.path(cfg, "live"))  # dry run
    _run(ids.migrate, cfg, set(), apply=True)
    assert json.loads(_read(mapping.path(cfg, "live")))["cct_uuid"] == cid


def test_stf_62_unreadable_files_are_counted_not_migrated(tmp_path):
    cfg = _cfg(tmp_path)
    _write(mapping.path(cfg, "bad"), "{")
    _legacy(cfg, "new", schema=9)
    _legacy(cfg, "rec", uuid="u-rec")
    _write(ids.record_path(cfg, "u-rec"), "{")
    out = _run(ids.migrate, cfg, set(), apply=True)
    assert "0 record(s) created" in out and "3 NOT migrated" in out
    assert _read(ids.record_path(cfg, "u-rec")) == "{"


# ── items 8 to 11 ────────────────────────────────────────────────────────────
def test_stf_70_a_newer_comm_generation_is_not_appended_to(tmp_path, capsys):
    cfg = _cfg(tmp_path)
    p = ledger.comm_path(cfg)
    _write(p, json.dumps({"seq": 1, "op": "generation", "schema": 3}) + "\n")
    body = _read(p)
    got = ledger.record_blocked(cfg, sender="a", target="b", reason="dialog", rc=2, text="hi")
    assert got is None and _read(p) == body
    assert "schema 3" in capsys.readouterr().err


def test_stf_71_an_infinite_schema_is_refused_not_a_traceback():
    with pytest.raises(CctError, match="Upgrade cct"):
        schema.check(json.loads('{"schema": 1e999}'), "mapping")


def test_stf_72_a_deprecation_ends_at_its_removal_version():
    assert deprecations.expired(__version__) == [], "move the entry to cli.REMOVED"
    assert deprecations.expired("1.2.9") == []
    assert deprecations.expired("1.3.0-dev") == ["dm"]


def test_stf_73_a_ghost_mirror_is_moved_aside(tmp_path, capsys):
    from cct import cli

    cfg = _cfg(tmp_path)
    cid = _agents(cfg, "ag")["ag"]["cct_uuid"]
    mf = mapping.path(cfg, "ghost")
    jsonio.write_json_atomic(mf, {"tmux_name": "ghost", "cct_uuid": cid, "model": "only-here"})
    with pytest.raises(CctError, match="usage"):
        cli.cmd_journal(cfg, ["reconcile", "--bogus"])
    assert cli.cmd_journal(cfg, ["reconcile", "--apply"]) == 0
    assert "stale-mirror: ghost" in capsys.readouterr().out
    assert not os.path.exists(mf)
    assert ["only-here" in _read(a) for a in _asides(mf, "ghost")] == [True]
    assert mapping.all_names(cfg) == ["ag"]
