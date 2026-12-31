"""opencode deletes its tool-output files after 7 days: the backup copies them, private ones never.

Fakes only: every folder, file and agent here is made by the test in its own temp dir.
"""

import dataclasses
import json
import time
from pathlib import Path

import pytest
from conftest import as_host

from cct import (
    backupflag,
    db,
    dbq,
    dbsmall,
    initcmd,
    isolation,
    lifecycle,
    mapping,
    privacy,
    settings,
)
from cct import transcriptbackup as tb
from cct import transcriptstore as ts
from cct.config import Config
from cct.errors import CctError

FULL = b"FAKE full tool result\n"


@pytest.fixture
def host(iso, tmp_path, monkeypatch):
    """A cfg whose every lookup stays inside the sandbox; fleet `boxed` runs in a cell."""
    iso.env.update(
        CCT_DB="on",
        CCT_DB_PRIMARY="local",
        CCT_DB_STORES="transcripts",
        CCT_HOST="sandbox",
        CCT_TRANSCRIPTS_DEST=str(Path(iso.state_dir) / "bulk"),
        CCT_ORG_STATE_GLOB=str(tmp_path / "home" / "cct-org-*" / "state"),
        CCT_OPENCODE_DIR=str(tmp_path / "oc"),
    )
    cfg = Config.from_env(iso.env)
    # who is an ordinary agent, the host itself says
    as_host(monkeypatch, str(Path(iso.state_dir) / "account"), iso.env)
    db.init(cfg)
    monkeypatch.setattr(lifecycle, "_spawn_detached", lambda *a: None)
    monkeypatch.setattr(ts, "low_priority", lambda c: None)
    monkeypatch.setattr(
        backupflag, "_cell_user", lambda c, r: "cct-org-boxed" if r.get("fleet") == "boxed" else ""
    )
    privacy.reset()
    yield cfg
    privacy.reset()


def _private(cfg, *fleets):
    """The REAL setting `cct org set-private` writes; nothing about who is off is stubbed."""
    for fleet in fleets:
        settings.set_value(cfg, "fleet", fleet, "private", {"on": True})
    privacy.reset()


def _put(folder, name="tool_01"):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_bytes(FULL)
    return str(folder / name)


def _own(cfg, name):
    return Path(cfg.cct_dir) / "opencode-xdg" / name / "opencode" / "tool-output"


def _saved(cfg):
    """{path: agents} of what one backup run stored; every copy is whole."""
    assert tb.backup(cfg) == 0
    dbq.drain(cfg, tb.STORE)
    recs = tb.records(cfg)
    assert all(Path(r["backup_path"]).read_bytes() == FULL for r in recs)
    return {r["local_path"]: ",".join(backupflag.owner_parts(r["owner"])[0]) for r in recs}


def _skipped(cfg):
    """The folders the last run left out whole and stamped: their files stay out later, too."""
    stamps = json.loads(Path(cfg.db_queue_dir, "tool-output-skipped.json").read_text())
    return {folder for folder, row in stamps.items() if row["off"]}


def _finds(cfg, name):
    """The exit code of `find`, a refusal included."""
    try:
        return tb.command(cfg, ["find", name])
    except CctError as e:
        return e.exit_code


def test_bto_01_every_store_is_copied_and_the_copy_outlives_opencodes_cleanup(
    host, iso, tmp_path, monkeypatch
):
    cfg = host
    name = iso.name("oc")
    iso.write_mapping(name, engine="opencode")
    state = tmp_path / "home" / "cct-org-acme" / "state"
    monkeypatch.setattr(tb, "container_agents", lambda c: {"cct-org-acme": ["one", "two"]})
    monkeypatch.setattr(tb.mapping, "load_listing", lambda c, n: {"engine": "opencode"})
    cell = _put(state / ".local/share/opencode/tool-output")
    want = {_put(_own(cfg, name)): name, _put(tmp_path / "oc/tool-output"): "", cell: "one,two"}
    _put(tmp_path / "oc/tool-output", "notes.txt")  # opencode's cleanup leaves it alone; so do we
    _put(tmp_path / "oc/log", "tool_99")  # the prefix counts only in a tool-output folder
    key = tmp_path / "id_fake"
    key.write_text("FAKE-HOST-TEXT")
    (Path(cell).parent / "tool_link").symlink_to(key)
    assert _saved(cfg) == want
    assert str(Path(cell).parent) in [r["local_path"] for r in tb.contained_paths(cfg, "one")]
    Path(cell).unlink()  # opencode's 7-day cleanup
    assert _saved(cfg) == want  # the row turns `missing`, its copy stays whole
    assert {r["local_path"] for r in tb.records(cfg) if r["state"] == "missing"} == {cell}


def test_bto_02_a_private_agents_text_is_never_copied(host, iso, tmp_path):
    cfg = host
    priv, norm = iso.name("priv"), iso.name("norm")
    iso.write_mapping(priv, engine="opencode", fleet="secret")
    iso.write_mapping(iso.name("box"), engine="opencode", fleet="boxed")
    iso.write_mapping(norm, engine="opencode", fleet="open")
    _private(cfg, "secret", "boxed")
    _put(_own(cfg, priv))
    _put(_own(cfg, "nobody-knows"))  # no mapping says whose: counts as off
    _put(tmp_path / "oc/tool-output")  # shared with priv
    _put(tmp_path / "home/cct-org-boxed/state/.local/share/opencode/tool-output")
    ok = {
        _put(_own(cfg, norm)): norm,
        _put(tmp_path / "home/cct-org-open/state/.local/share/opencode/tool-output"): "",
    }
    assert _saved(cfg) == ok


@pytest.mark.parametrize(
    ("engine", "fleet", "kept"),
    [("claude", "secret", False), ("opencode", "secret", False), ("opencode", "boxed", True)],
)
def test_bto_03_the_shared_folder_and_the_private_agents_engine_or_cell(
    host, iso, tmp_path, engine, fleet, kept
):
    cfg = host
    iso.write_mapping(iso.name("priv"), engine=engine, fleet=fleet)
    _private(cfg, fleet)
    shared = tmp_path / "oc/tool-output"
    _put(shared)
    assert _saved(cfg) == {}  # nobody can tell who wrote what was there at the first run
    time.sleep(0.02)
    new = _put(shared, "tool_02")
    assert _saved(cfg) == ({new: ""} if kept else {})


def test_bto_04_skipping_the_shared_folder_is_one_visible_line(host, iso, tmp_path, capsys):
    cfg = host
    priv = iso.name("priv")
    iso.write_mapping(priv, engine="opencode", fleet="secret")
    shared = Path(_put(tmp_path / "oc/tool-output")).parent
    line = f"sandbox: {shared} skipped: backup-off agent on this host may share it"

    def doctor(c):
        return [r for r in initcmd.checks(c) if r[0] == "backup"]

    assert _saved(cfg) == {str(shared / "tool_01"): ""} and doctor(cfg) == []
    assert "WARNING" not in capsys.readouterr().err
    _private(cfg, "secret")
    for dry in (True, False):
        assert tb.backup(cfg, dry_run=dry) == 0
        err = capsys.readouterr().err
        assert err.count("skipped:") == 1 and f"WARNING: {line}\n" in err
        assert "tool_01" not in err and priv not in err
    assert doctor(cfg) == [("backup", False, line, False)]  # a note: doctor's rc stays 0
    assert doctor(dataclasses.replace(cfg, transcripts_dest="")) == []


def test_bto_05_names_links_and_empty_fleets_do_not_open_a_private_folder(host, iso, tmp_path):
    cfg = host
    reused, linked, own = iso.name("reused"), iso.name("linked"), iso.name("own")
    iso.write_mapping(f"{reused}-archived-20261226T000000Z", engine="opencode", fleet="secret")
    for name in (reused, linked, own):
        iso.write_mapping(name, engine="opencode", fleet="open")
    _put(_own(cfg, reused))  # written by the private agent that had the name before
    elsewhere = tmp_path / "somewhere"
    _put(elsewhere / "tool-output")
    _own(cfg, linked).parent.parent.mkdir(parents=True)
    _own(cfg, linked).parent.symlink_to(elsewhere)
    ok = {_put(_own(cfg, own)): own}
    _private(cfg, "secret")
    links = []
    tb.discover(cfg, links=links)
    assert links == [str(_own(cfg, linked))]
    assert _saved(cfg) == ok
    assert _skipped(cfg) == {str(_own(cfg, reused))}
    # the private fleet loses its last agent: its folder still belongs to nobody we know
    _private(cfg, "gone")
    mapping.set_fields(cfg, f"{reused}-archived-20261226T000000Z", fleet="open")
    _put(_own(cfg, "left-behind"))
    assert not backupflag.off_agents(cfg) and backupflag.off_fleets(cfg)
    assert _saved(cfg) == ok
    assert _skipped(cfg) == {str(_own(cfg, "left-behind"))}


def test_bto_06_after_the_private_agent_is_gone_only_newer_files_are_copied(host, iso, tmp_path):
    cfg = host
    priv = iso.name("priv")
    iso.write_mapping(priv, engine="opencode", fleet="secret")
    _private(cfg, "secret")
    shared = tmp_path / "oc/tool-output"
    for folder in (shared, _own(cfg, priv)):
        _put(folder, "tool_01")
    assert _saved(cfg) == {}
    time.sleep(0.02)
    for folder in (shared, _own(cfg, priv)):
        _put(folder, "tool_02")  # after the last skipped run, and still the private agent's
    mapping.set_fields(cfg, priv, fleet="open")  # it is nobody's private agent any more
    stamp = Path(cfg.db_queue_dir) / "tool-output-skipped.json"
    before = stamp.read_bytes()
    assert tb.discover(cfg) == [] and stamp.read_bytes() == before  # a dry run writes nothing
    assert _saved(cfg) == {}
    time.sleep(0.02)
    want = {_put(shared, "tool_03"): "", _put(_own(cfg, priv), "tool_03"): priv}
    assert _saved(cfg) == want and _saved(cfg) == want


def test_bto_07_without_any_private_fleet_every_file_is_copied_at_once(host, tmp_path):
    cfg = host
    shared = _put(tmp_path / "oc/tool-output")
    assert _saved(cfg) == {shared: ""}
    assert not (Path(cfg.db_queue_dir) / "tool-output-skipped.json").exists()


def test_bto_08_a_private_fleet_with_backup_on_keeps_its_claim_to_the_files(
    host, iso, tmp_path, monkeypatch, capsys
):
    """Copied, but only the human finds them; and a purge never takes the shared folder's."""
    cfg = host
    priv, reused, norm = iso.name("priv"), iso.name("reused"), iso.name("norm")
    iso.write_mapping(priv, engine="opencode", fleet="secret")
    iso.write_mapping(f"{reused}-archived-20261226T000000Z", engine="opencode", fleet="secret")
    iso.write_mapping(iso.name("box"), engine="opencode", fleet="boxed")
    for name in (reused, norm):
        iso.write_mapping(name, engine="opencode", fleet="open")
    _private(cfg, "secret", "boxed")
    for fleet in ("secret", "boxed"):
        settings.set_value(cfg, "fleet", fleet, "backup", {"on": True})
    monkeypatch.setattr(backupflag.orgs, "org_of_fleet", lambda c, f: "acme")
    monkeypatch.setattr(backupflag, "_own_cells", lambda *a: {})
    want = {
        _put(_own(cfg, priv), "tool_priv"): {"secret"},
        _put(_own(cfg, reused), "tool_reused"): {"open", "secret"},
        _put(_own(cfg, norm), "tool_norm"): {"open"},
        _put(tmp_path / "oc/tool-output", "tool_shared"): {"", "open", "secret"},  # `boxed`: a cell
    }
    assert set(_saved(cfg)) == set(want)
    recs = tb.records(cfg)
    assert {r["local_path"]: set(backupflag.owner_parts(r["owner"])[1]) for r in recs} == want
    whose = backupflag.Whose(cfg, {}, ["secret"], everywhere=True)
    assert [r["engine_uuid"] for r in recs if whose.fleets(r) == {"secret"}] == ["tool_priv"]

    monkeypatch.setattr(isolation, "_not_human", lambda c: "inside a cct session")
    got = {name: _finds(cfg, f"tool_{name}") for name in ("priv", "reused", "shared", "norm")}
    hidden = privacy.EXIT_PRIVATE
    assert got == {"priv": hidden, "reused": hidden, "shared": hidden, "norm": 0}
    capsys.readouterr()


@pytest.mark.parametrize("when", ["private later", "settings missing during the run"])
def test_bto_09_a_shared_copy_names_every_fleet_that_could_write_it(
    host, iso, tmp_path, monkeypatch, capsys, when
):
    """Nothing but its tags says whose text it may hold, once a fleet is private (again)."""
    cfg = host
    iso.write_mapping(iso.name("priv"), engine="opencode", fleet="secret")
    iso.write_mapping(iso.name("norm"), engine="opencode", fleet="open")
    monkeypatch.setattr(backupflag.orgs, "org_of_fleet", lambda c, f: "acme")
    monkeypatch.setattr(backupflag, "_own_cells", lambda *a: {})
    shared = _put(tmp_path / "oc/tool-output", "tool_shared")
    stored = Path(dbsmall.path(cfg, "settings"))
    if when == "private later":
        assert _saved(cfg) == {shared: ""}
        _private(cfg, "secret")
    else:
        _private(cfg, "secret")
        settings.set_value(cfg, "fleet", "secret", "backup", {"on": True})
        text = stored.read_bytes()
        stored.unlink()
        privacy.reset()
        assert _saved(cfg) == {shared: ""}
        stored.write_bytes(text)
        privacy.reset()
    assert privacy.private_fleets(cfg) == {"secret"}
    (rec,) = tb.records(cfg)
    assert backupflag.owner_parts(rec["owner"])[1] == {"", "open", "secret"}
    monkeypatch.setattr(isolation, "_not_human", lambda c: "inside a cct session")
    assert _finds(cfg, "tool_shared") == privacy.EXIT_PRIVATE
    assert capsys.readouterr().out.count(shared) == 0
    whose = backupflag.Whose(cfg, {}, ["secret"], everywhere=True)
    assert whose.fleets(rec) > {"secret"}  # and still no purge owns it
