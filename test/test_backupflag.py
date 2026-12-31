"""P0 privacy: the per-fleet backup flag, the backup skip and `cct transcripts purge`.

Fakes only: fake mappings, fake engine trees, a fake backup destination and a fake DB. No real
transcript, backup or DB body is read; the "transcripts" here are the words FAKE-TEXT.
"""

import contextlib
import io
import json
import os
from pathlib import Path

import pytest
from conftest import REPO, as_host

from cct import (
    backupflag,
    containerrunner,
    db,
    dbcli,
    dbq,
    errors,
    fleetcarry,
    fleetreq,
    hostcfg,
    isolation,
    lifecycle,
    mapping,
    orgs,
    privacy,
    rename,
    settings,
    transcripts,
)
from cct import egressbroker as eb
from cct import transcriptbackup as tb
from cct import transcriptpurge as tp
from cct import transcriptstore as ts
from cct.config import Config
from cct.errors import CctError
from cct.resolve import World

PRIV, NORM = "private-fleet", "ordinary"
U_PRIV, U_NORM, U_SUB = (
    "00000000-0000-0000-0000-0000000000a1",
    "00000000-0000-0000-0000-0000000000b2",
    "00000000-0000-0000-0000-0000000000c3",
)


@pytest.fixture
def cfg(iso, monkeypatch):
    iso.env.update(
        CCT_DB="on",
        CCT_DB_PRIMARY="local",
        CCT_DB_STORES="transcripts",
        CCT_HOST="sandbox",
        CCT_TRANSCRIPTS_DEST=str(Path(iso.state_dir) / "bulk"),
    )
    as_host(monkeypatch, os.path.join(iso.state_dir, "account"), iso.env)
    c = Config.from_env(iso.env)
    db.init(c)
    monkeypatch.setattr(lifecycle, "_spawn_detached", lambda *a: None)
    monkeypatch.setattr(ts, "low_priority", lambda c: None)
    orgs.add_fleet(c, "Org-ops", PRIV, create_org=True)
    orgs.add_fleet(c, "Org-ops", NORM)
    iso.write_mapping(iso.name("priv"), uuid=U_PRIV, engine="claude", fleet=PRIV)
    iso.write_mapping(iso.name("norm"), uuid=U_NORM, engine="claude", fleet=NORM)
    monkeypatch.setattr(isolation, "_not_human", lambda cfg: "")  # the human by default
    privacy.reset()
    yield c
    privacy.reset()


@pytest.fixture(autouse=True)
def purge_code(monkeypatch):
    """`purge --apply` always refuses (test_purge_off.py). Here the code behind the refusal runs."""
    monkeypatch.setattr(tp, "_switched_off", lambda cfg, args: None)
    monkeypatch.setattr(ts, "refuse_delete", lambda: None)


def _set(cfg, verb, fleet, state, org="Org-ops"):
    return dbcli.cmd_org(cfg, [verb, org, "--fleet", fleet, state])


def _file(cfg, uuid, text=b"FAKE-TEXT\n", sub=""):
    path = Path(cfg.projects_dir) / "project" / (sub or f"{uuid}.jsonl")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text)
    return path


def _human(monkeypatch, who=""):
    monkeypatch.setattr(isolation, "_not_human", lambda cfg: who)


def _audit(cfg):
    return [json.loads(x) for x in open(os.path.join(cfg.cct_dir, "isolation-audit.jsonl"))]


def test_bf_01_defaults_private_off_ordinary_on(cfg):
    assert backupflag.off_fleets(cfg) == frozenset()
    assert not backupflag.is_off_fleet(cfg, PRIV) and not backupflag.is_off_fleet(cfg, "")
    _set(cfg, "set-private", PRIV, "on")
    privacy.reset()
    assert backupflag.is_off_fleet(cfg, PRIV) and not backupflag.is_off_fleet(cfg, NORM)
    assert list(backupflag.off_agents(cfg).values()) == [PRIV]


def test_bf_02_default_off_for_a_fleet_made_private_before_the_flag_existed(cfg):
    settings.set_value(cfg, "fleet", PRIV, privacy.SETTING_KEY, {"on": True})  # no backup row
    privacy.reset()
    assert backupflag.off_fleets(cfg) == {PRIV}


def test_bf_03_off_and_on_for_a_private_fleet_are_human_only(cfg, monkeypatch, capsys):
    _set(cfg, "set-private", PRIV, "on")
    privacy.reset()
    _human(monkeypatch, "inside a cct session")
    with pytest.raises(CctError) as e:  # an agent may not turn it on for a private fleet
        _set(cfg, "set-backup", PRIV, "on")
    assert e.value.exit_code == errors.EXIT_BLOCKED and backupflag.is_off_fleet(cfg, PRIV)
    for fleet in (NORM, PRIV):  # nor off, for any fleet
        with pytest.raises(CctError, match="a human must run this") as e:
            _set(cfg, "set-backup", fleet, "off")
        assert e.value.exit_code == errors.EXIT_BLOCKED
    assert backupflag.off_fleets(cfg) == {PRIV}  # the refused off wrote nothing
    assert _set(cfg, "set-backup", NORM, "on") == 0  # not private: on is the default, free
    _human(monkeypatch, "")
    assert _set(cfg, "set-backup", NORM, "off") == 0  # the human may
    assert backupflag.off_fleets(cfg) == {PRIV, NORM}
    assert _set(cfg, "set-backup", PRIV, "on") == 0  # the human may
    assert not backupflag.is_off_fleet(cfg, PRIV)
    assert "fleet private-fleet backup: on" in capsys.readouterr().out
    rows = [(r["verb"], r["by"], r["to"]["on"], r["verdict"]) for r in _audit(cfg)]
    assert ("set-backup", "agent", True, "refused") in rows
    assert ("set-backup", "agent", False, "refused") in rows
    assert ("set-backup", "agent", False, "ok") not in rows
    assert ("set-backup", "agent", True, "ok") in rows
    assert ("set-backup", "unverified", False, "ok") in rows
    assert ("set-backup", "unverified", True, "ok") in rows


def test_bf_04_set_private_on_resets_an_earlier_backup_on(cfg):
    assert _set(cfg, "set-backup", PRIV, "on") == 0
    _set(cfg, "set-private", PRIV, "on")
    privacy.reset()
    assert backupflag.is_off_fleet(cfg, PRIV)  # private again means off again


def test_bf_05_bad_input_and_the_generic_writer_does_not_reach_it(cfg):
    for rest, why in (
        (["Org-ops", "on"], r"set-backup: <org> --fleet <fleet> on\|off"),
        (["Org-ops", "--fleet", PRIV, "maybe"], r"set-backup: <org> --fleet <fleet> on\|off"),
        (["nope", "--fleet", PRIV, "on"], "no such org 'nope'"),
        (["Org-ops", "--fleet", "not-a-member", "on"], "fleet 'not-a-member' is not in org"),
    ):
        with pytest.raises(CctError, match=why):
            dbcli.cmd_org(cfg, ["set-backup", *rest])
    with pytest.raises(CctError, match="'backup' is a sandbox cell key"):
        isolation.refuse_generic("backup")
    assert isolation.guarded_verb("backup") == "cct org set-backup"


def test_bf_06_net_and_show_display_it(cfg, capsys):
    _set(cfg, "set-private", PRIV, "on")
    privacy.reset()
    capsys.readouterr()
    eb.command(cfg, "net", ["Org-ops"], False)
    assert "[backup off: private-fleet]" in capsys.readouterr().out
    eb.command(cfg, "net", ["Org-ops"], True, PRIV)
    assert json.loads(capsys.readouterr().out)["orgs"][0]["backup"] is False
    eb.command(cfg, "net", ["Org-ops"], False, PRIV)
    assert "[backup off]" in capsys.readouterr().out
    eb.command(cfg, "net", ["Org-ops"], False, NORM)
    assert "backup" not in capsys.readouterr().out
    assert dbcli.cmd_org(cfg, ["show", "Org-ops"]) == 0
    out = capsys.readouterr().out
    assert "fleet private-fleet: backup off" in out and "fleet ordinary: backup" not in out


def test_bf_07_backup_skips_an_off_fleets_files_and_keeps_the_sibling(cfg, iso, capsys):
    _file(cfg, U_PRIV, b"FAKE-TEXT priv\n")
    sub = _file(cfg, U_PRIV, b"FAKE-TEXT sub\n", sub=f"{U_PRIV}/subagents/agent-x.jsonl")
    norm = _file(cfg, U_NORM)
    assert len(tb.discover(cfg)) == 3
    _set(cfg, "set-private", PRIV, "on")
    privacy.reset()
    assert [r["local_path"] for r in tb.discover(cfg)] == [str(norm)]
    assert tb.command(cfg, ["backup", "--dry-run"]) == 0
    assert "1 transcripts" in capsys.readouterr().out
    assert tb.command(cfg, ["backup", "--dry-run"]) == 0
    assert "backup-off path(s) left out" in capsys.readouterr().out
    assert tb.command(cfg, ["backup"]) == 0
    assert "2 backup-off path(s) skipped" in capsys.readouterr().out
    dbq.drain(cfg, tb.STORE)
    assert [r["local_path"] for r in tb.records(cfg)] == [str(norm)]
    assert not any(str(sub.name) in str(p) for p in Path(cfg.transcripts_dest).rglob("*"))
    _set(cfg, "set-backup", PRIV, "on")  # the human turns it on again: they are backed up
    assert len(tb.discover(cfg)) == 3


def test_bf_08_an_old_record_of_a_now_off_fleet_is_not_republished_as_missing(cfg, capsys):
    p = _file(cfg, U_PRIV)
    assert tb.command(cfg, ["backup"]) == 0
    dbq.drain(cfg, tb.STORE)
    assert len(tb.records(cfg)) == 1
    p.unlink()
    _set(cfg, "set-private", PRIV, "on")
    privacy.reset()
    assert tb.command(cfg, ["backup"]) == 0
    assert dbq.pending(cfg, tb.STORE) == []  # no `missing` row was queued for it
    assert [r["state"] for r in tb.records(cfg)] == ["present"]


def _homes(tmp_path, cfg, monkeypatch, users):
    """Fake org homes with a prompt history each; the agents of each home are given."""
    for user in users:
        hist = tmp_path / "home" / user / "state" / ".local/state/opencode/prompt-history.jsonl"
        hist.parent.mkdir(parents=True)
        hist.write_text("FAKE-TEXT\n")
    cfg.env["CCT_ORG_STATE_GLOB"] = str(tmp_path / "home" / "cct-org-*" / "state")
    monkeypatch.setattr(tb, "container_agents", lambda c: {u: [u + "-agent"] for u in users})


def test_bf_09_a_home_shared_with_an_off_agent_is_not_read_or_snapshotted(
    cfg, tmp_path, monkeypatch, capsys
):
    _homes(tmp_path, cfg, monkeypatch, ["cct-org-secret", "cct-org-open"])
    monkeypatch.setattr(backupflag, "off_users", lambda c, f=None: frozenset({"cct-org-secret"}))
    monkeypatch.setattr(backupflag, "off_agents", lambda c, f=None: {"cct-test-priv": PRIV})
    snaps = []
    monkeypatch.setattr(tb, "snapshot_db", lambda c, state, **kw: snaps.append(state) or "")
    files = tb.discover(cfg, snapshot=True)
    assert [r["local_path"] for r in files if "cct-org-open" in r["local_path"]]
    assert not [r for r in files if "cct-org-secret" in r["local_path"]]
    assert [os.path.basename(os.path.dirname(s)) for s in snaps] == ["cct-org-open"]


def test_bf_10_off_users_follow_the_agents_cell(cfg, iso, monkeypatch):
    assert backupflag.off_users(cfg) == frozenset()  # nothing is off by default
    _set(cfg, "set-private", PRIV, "on")
    privacy.reset()
    assert backupflag.off_users(cfg) == frozenset()  # no container runner: not contained
    monkeypatch.setattr(containerrunner, "effective", lambda c, org, fleet="": "container")
    monkeypatch.setattr(isolation, "cell_fleet", lambda c, org, fleet: fleet)
    got = backupflag.off_users(cfg)
    assert len(got) == 1 and next(iter(got)).startswith("cct-org-")
    assert "--" in next(iter(got))  # the fleet's own cell user (org--fleet), not the org-wide one


def test_bf_11_exclusion_basics(cfg, iso):
    off = backupflag.Exclusion(cfg, {})
    assert not off and not off.record_off({"owner": "x", "engine": "claude", "local_path": "/a"})
    _set(cfg, "set-private", PRIV, "on")
    privacy.reset()
    on, priv = backupflag.Exclusion(cfg, tb._owners(cfg)), iso.name("priv")
    assert on and on.record_off({"owner": priv, "engine": "claude", "local_path": ""})
    assert on.record_off({"owner": "", "engine": "claude", "local_path": f"/x/{U_PRIV}/s.jsonl"})
    assert not on.record_off({"owner": "other"}) and not on.user_off("cct-org-x")


# ---- purge ----------------------------------------------------------------------------------


def _own_cell(cfg, fleet=PRIV):
    """The Linux user of the cell `fleet` has to itself."""
    return containerrunner._org_dirs(cfg, "Org-ops", fleet)[0]


def _db_row(cfg, owner):
    """This host's index row of the opencode.db in PRIV's own cell home."""
    user = _own_cell(cfg)
    return _row(
        cfg,
        host="sandbox",
        engine="opencode",
        engine_uuid=f"opencode.db@{user}",
        owner=owner,
        local_path=f"/home/{user}/state/.local/share/opencode/opencode.db",
        backup_path=f"{cfg.transcripts_dest}/sandbox/opencode/{user}/.generations/g1/opencode.db",
    )


def _backed_up(cfg, capsys):
    """Back both fleets' files up (the fleets are still on), drain the index."""
    _file(cfg, U_PRIV, b"FAKE-TEXT priv\n")
    _file(cfg, U_PRIV, b"FAKE-TEXT sub\n", sub=f"{U_PRIV}/subagents/agent-x.jsonl")
    _file(cfg, U_NORM, b"FAKE-TEXT norm\n")
    assert tb.command(cfg, ["backup"]) == 0
    dbq.drain(cfg, tb.STORE)
    capsys.readouterr()
    return {r["local_path"]: r for r in tb.records(cfg)}


def _purge(cfg, *rest):
    return tp.command(cfg, ["--fleet", f"Org-ops/{PRIV}", *rest])


def _rows(cfg):
    with contextlib.closing(db.open_read(cfg)) as con:
        return con.execute("SELECT count(*) FROM transcripts").fetchone()[0]


def test_bf_12_purge_refuses_while_backup_is_on_and_checks_its_scope(cfg):
    with pytest.raises(CctError) as e:
        _purge(cfg)
    assert e.value.exit_code == errors.EXIT_BLOCKED and "backup is ON" in str(e.value)
    for scope, why in (
        ("nofleet", r"purge: --fleet <org>/<fleet> \(e\.g\."),
        ("nope/x", "no such org 'nope'"),
        ("Org-ops/ghost", "fleet 'ghost' is not in org"),
        ("Org-ops/", r"purge: --fleet <org>/<fleet> \(e\.g\."),
    ):
        with pytest.raises(CctError, match=why):
            tp.command(cfg, ["--fleet", scope])
    with pytest.raises(CctError, match=r"<org>/<fleet> \(a dry run; --apply is switched off"):
        tp.command(cfg, [])


@pytest.mark.parametrize("bad", ["off", None, [], {}, {"on": "no"}, {"on": 1}])
def test_bf_12c_a_damaged_backup_row_is_off_and_never_permits_a_purge(
    cfg, capsys, monkeypatch, bad
):
    monkeypatch.setattr(settings, "_NOTED", set())
    files = Config.from_env({**cfg.env, "CCT_DB": "off"})
    for c in (files, cfg):  # the settings in a file, then in the database
        settings.set_value(c, "fleet", PRIV, "backup", bad)
        assert backupflag.is_off_fleet(c, PRIV) and backupflag.is_off_fleet(c, PRIV)
    err = capsys.readouterr().err
    assert err.count(f"the backup row of fleet {PRIV} is damaged and reads as backup off") == 1
    # private, so that `--apply` gets past its own gate: the damaged row alone refuses here
    _set(cfg, "set-private", PRIV, "on")
    settings.set_value(cfg, "fleet", PRIV, "backup", bad)  # (set-private had written a good one)
    for args in ((), ("--apply",)):
        with pytest.raises(CctError, match=r"backup row of .* is damaged") as e:
            _purge(cfg, *args)
        assert e.value.exit_code == errors.EXIT_BLOCKED
    _set(cfg, "set-backup", PRIV, "off")
    assert _purge(cfg) == 0  # a real flag: the dry run works again


def test_bf_13_dry_run_lists_everything_and_changes_nothing(cfg, capsys):
    recs = _backed_up(cfg, capsys)
    assert len(recs) == 3 and _rows(cfg) == 3
    _set(cfg, "set-private", PRIV, "on")
    privacy.reset()
    snap = Path(cfg.db_queue_dir, "transcript-snap", "cct-org-x")
    snap.mkdir(parents=True)
    (snap / "opencode.db").write_bytes(b"FAKE-TEXT")
    capsys.readouterr()
    assert _purge(cfg) == 0
    out = capsys.readouterr().out
    priv_copies = [r["backup_path"] for p, r in recs.items() if U_PRIV in p]
    assert len(priv_copies) == 2
    for copy in priv_copies:
        assert f"would remove {copy} (" in out
    assert "DB: 2 transcripts row(s)" in out and "dry run" in out and "nothing changed" in out
    assert recs[next(p for p in recs if U_NORM in p)]["backup_path"] not in out
    assert "FAKE-TEXT" not in out
    assert all(os.path.exists(c) for c in priv_copies) and _rows(cfg) == 3
    assert not os.path.exists(os.path.join(cfg.cct_dir, tp.AUDIT))


def test_bf_14_apply_removes_only_that_fleets_copies(cfg, capsys):
    recs = _backed_up(cfg, capsys)
    norm = recs[next(p for p in recs if U_NORM in p)]
    # a rewritten file leaves an older generation next to the current one
    _set(cfg, "set-private", PRIV, "on")
    privacy.reset()
    priv = next(r for p, r in recs.items() if p.endswith(f"{U_PRIV}.jsonl"))
    gens = Path(priv["backup_path"]).parents[1]
    old = gens / "oldgen" / Path(priv["backup_path"]).name
    old.parent.mkdir()
    old.write_bytes(b"FAKE-TEXT old")
    unrelated = gens / "oldgen" / "someone-else.jsonl"
    unrelated.write_bytes(b"x")
    snap = Path(cfg.db_queue_dir, "transcript-snap", _own_cell(cfg))
    snap.mkdir(parents=True)
    (snap / "opencode.db").write_bytes(b"FAKE-TEXT")
    _db_row(cfg, f"p,fleet:{PRIV}")
    capsys.readouterr()
    assert _purge(cfg, "--apply") == 0
    out = capsys.readouterr().out
    assert "removed " in out and "purged: Org-ops/private-fleet" in out
    for r in recs.values():
        gone = U_PRIV in r["local_path"]
        assert os.path.exists(r["backup_path"]) is not gone
    assert not old.exists() and unrelated.exists() and not snap.exists()
    assert Path(norm["backup_path"]).read_bytes() == b"FAKE-TEXT norm\n"
    assert _rows(cfg) == 1 and [r["owner"] for r in tb.records(cfg)] == [norm["owner"]]
    # the checkpoints of the off files are gone, the sibling's stays
    state = Path(cfg.db_queue_dir, "transcript-state")
    kept = [json.loads(p.read_text())["record"]["local_path"] for p in state.glob("*.json")]
    assert kept == [norm["local_path"]]
    # nothing is lost to `doctor --refs` and a second purge finds nothing
    with contextlib.closing(db.open_read(cfg)) as con:
        assert db.lost_versions(con, cfg) == []
    assert _purge(cfg) == 0 and "0 transcripts row(s)" in capsys.readouterr().out


def test_bf_15_the_audit_log_has_paths_and_counts_but_no_content(cfg, capsys):
    recs = _backed_up(cfg, capsys)
    _set(cfg, "set-private", PRIV, "on")
    privacy.reset()
    assert _purge(cfg, "--apply") == 0
    raw = Path(cfg.cct_dir, tp.AUDIT).read_text()
    assert "FAKE-TEXT" not in raw
    row = json.loads(raw.splitlines()[0])
    assert row["scope"] == f"Org-ops/{PRIV}" and row["rows"] == 2 and row["ops_emptied"] >= 2
    assert {Path(p["path"]).name for p in row["paths"]} >= {f"{U_PRIV}.jsonl"}
    assert all(isinstance(p["bytes"], int) for p in row["paths"])
    assert len(recs) == 3


def test_bf_16_superseded_versions_are_emptied_too(cfg, capsys):
    p = _file(cfg, U_PRIV, b"FAKE-TEXT 1\n")
    assert tb.command(cfg, ["backup"]) == 0
    dbq.drain(cfg, tb.STORE)
    p.write_bytes(b"FAKE-TEXT 1\nFAKE-TEXT 2\n")  # a second version of the same key
    assert tb.command(cfg, ["backup"]) == 0
    dbq.drain(cfg, tb.STORE)
    _set(cfg, "set-private", PRIV, "on")
    privacy.reset()
    capsys.readouterr()
    assert _purge(cfg) == 0
    assert "1 transcripts row(s); 2 op(s) emptied" in capsys.readouterr().out
    assert _purge(cfg, "--apply") == 0
    with contextlib.closing(db.open_read(cfg)) as con:
        args = [r[0] for r in con.execute("SELECT args FROM ops WHERE store = 'transcripts'")]
        assert args and all(json.loads(a) == {"_purged": True} for a in args)
        assert db.lost_versions(con, cfg) == []
        assert con.execute("SELECT count(*) FROM ops WHERE args LIKE '%FAKE%'").fetchone()[0] == 0


def test_bf_17_a_live_row_whose_previous_version_is_off_is_stripped_not_emptied(cfg, capsys):
    """Only the old version belongs to an off agent: the live op keeps its ref, loses `prev`."""
    p = _file(cfg, U_NORM, b"FAKE-TEXT 1\n")
    assert tb.command(cfg, ["backup"]) == 0
    dbq.drain(cfg, tb.STORE)
    p.write_bytes(b"FAKE-TEXT 1\nFAKE-TEXT 2\n")
    assert tb.command(cfg, ["backup"]) == 0
    dbq.drain(cfg, tb.STORE)

    class OldOnly:
        def record_off(self, rec, past=False):
            return rec["size"] == 12  # the first version only

    with contextlib.closing(db.open_read(cfg)) as con:
        live = con.execute("SELECT seq FROM transcripts").fetchone()[0]
        plan, _ = tp._db_plan(con, OldOnly())
    assert plan.strip == [live] and live not in plan.tombstone and plan.rows == []
    assert len(plan.tombstone) == 1  # the superseded first op, which only the strip kept alive


def test_bf_18_apply_needs_a_drained_queue_and_no_running_backup(cfg, capsys, monkeypatch):
    _backed_up(cfg, capsys)
    _set(cfg, "set-private", PRIV, "on")
    privacy.reset()
    with monkeypatch.context() as m:  # not undo(): that would drop the fixture's human too
        m.setattr(dbq, "pending", lambda c, s: [{"id": "x"}])
        with pytest.raises(CctError, match="db drain"):
            _purge(cfg, "--apply")
    import fcntl

    with open(os.path.join(cfg.db_queue_dir, ".transcripts.lock"), "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with pytest.raises(CctError, match="backup is running"):
            _purge(cfg, "--apply")


def test_bf_19_rows_stay_off_the_primary_and_the_exit_code_says_so(cfg, capsys, monkeypatch):
    import dataclasses

    recs = _backed_up(cfg, capsys)
    _set(cfg, "set-private", PRIV, "on")
    privacy.reset()
    replica = dataclasses.replace(cfg, db_primary="elsewhere")
    monkeypatch.setattr(
        db, "open_read", lambda c: db._connect_ro(db.primary_path(cfg), immutable=False)
    )
    assert _purge(replica) == 0  # a dry run only says it
    assert "not the DB primary" in capsys.readouterr().out
    assert _purge(replica, "--apply") == errors.EXIT_FAILED
    out = capsys.readouterr().out
    assert "left: 2 index row(s)" in out and "NOT fully purged (1 thing(s) left)" in out
    assert _rows(cfg) == 3  # nothing was rewritten off the primary
    assert [U_PRIV in p for p, r in recs.items() if os.path.exists(r["backup_path"])] == [False]
    # the rows were the last pointers: with the copies gone the primary drops them, rc 0
    assert _purge(cfg, "--apply") == 0 and _rows(cfg) == 1


def test_bf_20_purge_paths_stay_inside_the_destination_and_skip_symlink_escapes(
    cfg, capsys, tmp_path
):
    recs = _backed_up(cfg, capsys)
    _set(cfg, "set-private", PRIV, "on")
    privacy.reset()
    outside = tmp_path / "outside.jsonl"
    outside.write_text("FAKE-TEXT keep")
    victim = next(r for p, r in recs.items() if p.endswith(f"{U_PRIV}.jsonl"))
    os.remove(victim["backup_path"])
    os.symlink(outside, victim["backup_path"])
    assert _purge(cfg, "--apply") == 0
    assert outside.read_text() == "FAKE-TEXT keep"  # the link target outside the root is untouched


def test_bf_21_a_cell_homes_database_copy_goes_only_with_a_tagged_row(cfg, capsys):
    import dataclasses

    _backed_up(cfg, capsys)
    _set(cfg, "set-private", PRIV, "on")
    privacy.reset()
    dest = cfg.transcripts_dest
    tree = Path(cfg.transcripts_dest, "sandbox", "opencode", _own_cell(cfg))
    (tree / ".generations" / "g1").mkdir(parents=True)
    (tree / ".generations" / "g1" / "opencode.db").write_bytes(b"FAKE-TEXT")
    sibling = Path(cfg.transcripts_dest, "sandbox", "opencode", "cct-org-y")
    sibling.mkdir(parents=True)
    (sibling / "opencode.db").write_bytes(b"FAKE-TEXT")
    copy = tree / ".generations" / "g1" / "opencode.db"
    snap = Path(cfg.db_queue_dir, "transcript-snap", _own_cell(cfg))
    snap.mkdir(parents=True)
    assert _purge(cfg, "--apply") == errors.EXIT_FAILED  # the home's NAME proves nothing
    out = capsys.readouterr().out
    assert "opencode.db: no index row says whose it is" in out and copy.exists()
    assert f"left: {snap}: not known to be this fleet's alone" in out and snap.exists()
    _db_row(cfg, "p")  # nor does a row without a tag
    assert _purge(cfg, "--apply") == errors.EXIT_FAILED and copy.exists() and snap.exists()
    _db_row(cfg, f"p,fleet:{PRIV}")
    capsys.readouterr()
    assert _purge(cfg) == 0
    assert f"would remove {copy} (" in capsys.readouterr().out
    assert _purge(dataclasses.replace(cfg, transcripts_dest=f"local:{dest}"), "--apply") == 0
    assert not copy.parent.exists() and (sibling / "opencode.db").exists()


def test_bf_22_cli_wiring_and_usage(cfg, capsys):
    with pytest.raises(CctError, match="purge: --fleet"):
        tb.command(cfg, ["purge"])
    _set(cfg, "set-private", PRIV, "on")
    privacy.reset()
    assert tb.command(cfg, ["purge", "--fleet", f"Org-ops/{PRIV}"]) == 0
    assert "dry run" in capsys.readouterr().out


def test_bf_23_db_plan_on_a_fake_database(tmp_path):
    import sqlite3

    con = sqlite3.connect(":memory:")
    con.execute("PRAGMA user_version = 3")
    with pytest.raises(CctError, match="schema 4"):
        tp._db_plan(con, None)
    con.execute("PRAGMA user_version = 9")
    con.execute("CREATE TABLE transcripts(seq INTEGER, body TEXT)")
    con.execute("CREATE TABLE ops(seq INTEGER, store TEXT, args TEXT)")
    off = {"owner": "x"}
    keep = {"owner": "y"}
    con.execute("INSERT INTO transcripts VALUES (10, ?)", (json.dumps(keep),))
    con.executemany(
        "INSERT INTO ops VALUES (?, 'transcripts', ?)",
        [
            (1, json.dumps({"record": off})),  # a legacy op that still holds its record
            (2, json.dumps({"record": keep})),
            (10, json.dumps({"_ref": "transcripts", "prev": off})),  # prev off, no prev_seq
            (11, json.dumps({"_ref": "transcripts", "prev_seq": 5, "prev": off})),
            (12, json.dumps({"_ref": "transcripts"})),
        ],
    )

    class Off:
        def record_off(self, rec, past=False):
            return rec["owner"] == "x"

    plan, _ = tp._db_plan(con, Off())
    assert plan.rows == [] and plan.strip == [10] and plan.tombstone == [1, 5, 11]


def test_bf_24_an_off_fleet_without_agents(cfg, capsys):
    import dataclasses

    orgs.add_fleet(cfg, "Org-ops", "empty")
    _set(cfg, "set-backup", "empty", "off")
    with pytest.raises(CctError, match="is not private") as e:  # an archive is never deleted
        tp.command(cfg, ["--fleet", "Org-ops/empty", "--apply"])
    assert e.value.exit_code == errors.EXIT_BLOCKED
    _set(cfg, "set-private", "empty", "on")
    privacy.reset()
    bare = dataclasses.replace(cfg, transcripts_dest="")
    assert tp.command(bare, ["--fleet", "Org-ops/empty"]) == 0
    out = capsys.readouterr().out
    assert "no agent of fleet empty" in out and "left:" not in out  # nothing named, nothing left
    # a destination that is not there (an unmounted disk) is not a purged one
    assert tp.command(cfg, ["--fleet", "Org-ops/empty", "--apply"]) == errors.EXIT_FAILED
    assert "is not there" in capsys.readouterr().out
    os.makedirs(cfg.transcripts_dest)
    assert tp.command(cfg, ["--fleet", "Org-ops/empty", "--apply"]) == 0
    assert "purged: Org-ops/empty: 0 path(s)" in capsys.readouterr().out
    assert Path(cfg.cct_dir, tp.AUDIT).exists()


def test_bf_25_a_checkpoint_without_a_pending_generation_and_a_missing_primary(cfg, capsys):
    _backed_up(cfg, capsys)
    _set(cfg, "set-private", PRIV, "on")
    privacy.reset()
    for p in Path(cfg.db_queue_dir, "transcript-state").glob("*.json"):
        state = json.loads(p.read_text())
        state.pop("pending", None)
        p.write_text(json.dumps(state))
    assert _purge(cfg) == 0 and "2 transcripts row(s)" in capsys.readouterr().out
    os.remove(db.primary_path(cfg))
    with pytest.raises(CctError, match="no primary"):
        tp._rewrite_db(cfg, tp.Mine(cfg, tp._whose(cfg, PRIV), PRIV))


def test_bf_26_a_failed_rewrite_rolls_back_and_a_second_purge_is_a_no_op(cfg, capsys, monkeypatch):
    _backed_up(cfg, capsys)
    _set(cfg, "set-private", PRIV, "on")
    privacy.reset()
    real = db._now

    def boom(c):
        raise RuntimeError("disk full")

    monkeypatch.setattr(db, "_now", boom)
    with pytest.raises(RuntimeError):
        _purge(cfg, "--apply")
    monkeypatch.setattr(db, "_now", real)
    assert _rows(cfg) == 3  # the transaction rolled back
    assert _purge(cfg, "--apply") == 0 and _rows(cfg) == 1
    assert _purge(cfg, "--apply") == 0  # nothing left: no epoch bump, no error
    assert capsys.readouterr().out.count("purged: ") == 2


def test_bf_27_a_replaced_owner_keeps_the_live_row_and_loses_only_the_old_record(cfg, iso, capsys):
    p = _file(cfg, U_SUB, b"FAKE-TEXT 1\n")
    iso.write_mapping(iso.name("priv"), uuid=U_SUB, engine="claude", fleet=PRIV)
    assert tb.command(cfg, ["backup"]) == 0
    dbq.drain(cfg, tb.STORE)
    iso.write_mapping(iso.name("priv"), uuid=U_PRIV, engine="claude", fleet=PRIV)
    iso.write_mapping(iso.name("norm"), uuid=U_SUB, engine="claude", fleet=NORM)
    p.write_bytes(b"FAKE-TEXT 1\nFAKE-TEXT 2\n")  # the session moved to the ordinary agent
    assert tb.command(cfg, ["backup"]) == 0
    dbq.drain(cfg, tb.STORE)
    _set(cfg, "set-private", PRIV, "on")
    privacy.reset()
    assert _purge(cfg) == 0
    assert "0 transcripts row(s); 1 op(s) emptied, 1 op(s) lose" in capsys.readouterr().out
    assert _purge(cfg, "--apply") == errors.EXIT_FAILED  # the copy holds both fleets' text
    assert f"may also hold {NORM}; not removed" in capsys.readouterr().out
    with contextlib.closing(db.open_read(cfg)) as con:
        assert con.execute("SELECT count(*) FROM transcripts").fetchone()[0] == 1
        assert db.lost_versions(con, cfg) == []
        assert (
            con.execute("SELECT count(*) FROM ops WHERE args LIKE '%\"prev\"%'").fetchone()[0] == 0
        )


# ---- who may purge, and what -----------------------------------------------------------------


def _untouched(cfg, recs):
    """Every copy and row is still there, and no purge was recorded."""
    assert _rows(cfg) == len(recs) == 3
    assert all(os.path.exists(r["backup_path"]) for r in recs.values())
    assert not os.path.exists(os.path.join(cfg.cct_dir, tp.AUDIT))


def _purge_rows(cfg):
    return [r for r in _audit(cfg) if r["verb"] == "transcripts-purge"]


def test_bf_28_an_agent_may_not_apply_and_its_dry_run_is_free(cfg, capsys, monkeypatch):
    recs = _backed_up(cfg, capsys)
    _set(cfg, "set-private", PRIV, "on")
    _human(monkeypatch, "inside a cct session")
    with pytest.raises(CctError) as e:
        _purge(cfg, "--apply")
    assert e.value.exit_code == errors.EXIT_BLOCKED
    assert "a human must run this; only a private fleet can be purged" in str(e.value)
    assert "inside a cct session" in str(e.value) and "not private" not in str(e.value)
    _untouched(cfg, recs)
    assert [(r["by"], r["verdict"], r["why"]) for r in _purge_rows(cfg)] == [
        ("agent", "refused", ["inside a cct session"])
    ]
    assert _purge(cfg) == 0 and "dry run" in capsys.readouterr().out
    assert len(_purge_rows(cfg)) == 1  # the dry run asks nobody
    _untouched(cfg, recs)


def test_bf_29_the_human_may_purge_a_private_fleet(cfg, capsys):
    _backed_up(cfg, capsys)
    _set(cfg, "set-private", PRIV, "on")
    capsys.readouterr()
    assert _purge(cfg, "--apply") == 0
    got = capsys.readouterr()
    assert "purged: Org-ops/private-fleet" in got.out
    assert "transcripts purge --apply for Org-ops/private-fleet" in got.err  # not proven
    assert _rows(cfg) == 1
    (row,) = _purge_rows(cfg)
    assert (row["by"], row["verdict"]) == ("unverified", "ok") and "why" not in row


def test_bf_30_a_public_fleet_is_refused_even_for_the_human(cfg, capsys):
    recs = _backed_up(cfg, capsys)
    _set(cfg, "set-backup", PRIV, "off")  # backup off, but the fleet is not private
    with pytest.raises(CctError, match="the fleet is not private") as e:
        _purge(cfg, "--apply")
    assert e.value.exit_code == errors.EXIT_BLOCKED
    _untouched(cfg, recs)
    assert [r["verdict"] for r in _purge_rows(cfg)] == ["refused"]
    capsys.readouterr()
    assert _purge(cfg) == 0 and "dry run" in capsys.readouterr().out  # the dry run stays free


@pytest.mark.parametrize("value", [{"on": "yes"}, {"on": 1}, {}, "on"])
def test_bf_31_a_flag_that_is_not_plainly_on_is_not_private(cfg, capsys, value):
    from cct import settings

    recs = _backed_up(cfg, capsys)
    _set(cfg, "set-backup", PRIV, "off")
    settings.set_value(cfg, "fleet", PRIV, privacy.SETTING_KEY, value)
    with pytest.raises(CctError, match="the fleet is not private"):
        _purge(cfg, "--apply")
    _untouched(cfg, recs)


def test_bf_32_an_unreadable_flag_refuses_the_human(cfg, capsys, monkeypatch):
    recs = _backed_up(cfg, capsys)
    _set(cfg, "set-private", PRIV, "on")

    def unreadable(c):
        raise OSError("settings gone")

    with monkeypatch.context() as m:
        m.setattr(privacy, "private_fleets", unreadable)
        with pytest.raises(CctError, match="cannot tell whether the fleet is private") as e:
            _purge(cfg, "--apply")
    assert e.value.exit_code == errors.EXIT_BLOCKED and "settings gone" in str(e.value)
    _untouched(cfg, recs)


def test_bf_33_the_purge_does_not_trust_a_cached_private_flag(cfg, capsys):
    from cct import settings

    recs = _backed_up(cfg, capsys)
    _set(cfg, "set-private", PRIV, "on")
    assert privacy.is_private_fleet(cfg, PRIV)  # cached for CACHE_TTL_S from here
    settings.set_value(cfg, "fleet", PRIV, privacy.SETTING_KEY, {"on": False})
    # another process turned it public: the mirror no longer names it either
    (Path(cfg.cct_dir) / privacy.MIRROR).write_text('{"fleets": []}', encoding="utf-8")
    with pytest.raises(CctError, match="the fleet is not private"):
        _purge(cfg, "--apply")
    _untouched(cfg, recs)


# ---- B1: a purge reaches every place, or says what is left (sweep 2026-12-24) ----------------


def _private(cfg):
    _set(cfg, "set-private", PRIV, "on")
    privacy.reset()


def _forget_checkpoints(cfg):
    """This host did not make the backup: a checkpoint exists on the source only."""
    for p in Path(cfg.db_queue_dir, "transcript-state").glob("*.json"):
        p.unlink()


def _ssh(cfg, tmp_path):
    """`cfg` whose ssh runs the remote command here; `down` makes every host unreachable."""
    ssh, down = tmp_path / "fake-ssh", tmp_path / "down"
    ssh.write_text(
        f'#!/bin/sh\n[ -e {down} ] && exit 255\nfor arg do cmd="$arg"; done\n'
        'exec /bin/sh -c "$cmd"\n'
    )
    ssh.chmod(0o755)
    path = str(Path(REPO) / "bin") + os.pathsep + cfg.env["PATH"]
    return Config.from_env({**cfg.env, "CCT_SSH": str(ssh), "PATH": path}), down


def test_tp_01_the_sources_spelling_of_the_destination_is_followed(cfg, capsys):
    import dataclasses

    source = dataclasses.replace(cfg, transcripts_dest=f"sandbox:{cfg.transcripts_dest}")
    recs = _backed_up(source, capsys)
    copies = {p: Path(r["backup_path"].partition(":")[2]) for p, r in recs.items()}
    assert all(c.exists() for c in copies.values())
    _private(cfg)
    _forget_checkpoints(cfg)
    assert _purge(cfg, "--apply") == 0
    assert "purged: Org-ops/private-fleet: 2 path(s)" in capsys.readouterr().out
    assert [p for p, c in copies.items() if c.exists()] == [p for p in recs if U_NORM in p]
    assert _rows(cfg) == 1


def test_tp_02_a_host_without_the_fleets_mapping_still_finds_its_copies(cfg, iso, capsys):
    recs = _backed_up(cfg, capsys)
    _private(cfg)
    os.remove(iso.mapping_path(iso.name("priv")))
    _forget_checkpoints(cfg)
    assert _purge(cfg, "--apply") == 0
    left = [p for p, r in recs.items() if os.path.exists(r["backup_path"])]
    assert left == [p for p in recs if U_NORM in p] and _rows(cfg) == 1


def test_tp_03_an_unreachable_copy_keeps_its_row_and_checkpoint(cfg, tmp_path, capsys):
    far, down = _ssh(cfg, tmp_path)
    far = Config.from_env({**far.env, "CCT_TRANSCRIPTS_DEST": f"far:{cfg.transcripts_dest}"})
    recs = _backed_up(far, capsys)
    _private(far)
    down.touch()
    assert _purge(far, "--apply") == errors.EXIT_FAILED
    out = capsys.readouterr().out
    assert "far did not answer" in out and "left: 2 index row(s) of the copies above" in out
    assert "left: 2 checkpoint(s) of the copies above" in out
    assert _rows(cfg) == 3
    assert all(Path(r["backup_path"].partition(":")[2]).exists() for r in recs.values())
    down.unlink()  # the link is back: the worker there refuses by itself (its own process, not
    # opened by `purge_code`), so a cct that still asks for a removal gets none
    assert _purge(far, "--apply") == errors.EXIT_FAILED
    assert "NOT fully purged" in capsys.readouterr().out and _rows(cfg) == 3
    assert all(Path(r["backup_path"].partition(":")[2]).exists() for r in recs.values())


def test_tp_04_a_link_lost_during_the_removal_counts_every_copy_as_left(
    cfg, tmp_path, capsys, monkeypatch
):
    far, _ = _ssh(cfg, tmp_path)
    far = Config.from_env({**far.env, "CCT_TRANSCRIPTS_DEST": f"far:{cfg.transcripts_dest}"})
    _backed_up(far, capsys)
    _private(far)
    monkeypatch.setattr(ts.Store, "remove", lambda self, path: self.request("nonsense", path))
    assert _purge(far, "--apply") == errors.EXIT_FAILED
    out = capsys.readouterr().out
    assert "far did not answer" in out and "0 path(s)" in out and _rows(cfg) == 3


def test_tp_05_a_copy_that_cannot_be_unlinked_is_left(cfg, capsys, monkeypatch):
    recs = _backed_up(cfg, capsys)
    _private(cfg)

    def refuse(root, rel):
        raise PermissionError(rel)

    monkeypatch.setattr(ts, "remove", refuse)
    assert _purge(cfg, "--apply") == errors.EXIT_FAILED
    assert "not removed" in capsys.readouterr().out and _rows(cfg) == 3
    assert all(os.path.exists(r["backup_path"]) for r in recs.values())
    row = json.loads(Path(cfg.cct_dir, tp.AUDIT).read_text())
    assert row["left"] and row["paths"] == [] and row["rows"] == 0


def test_tp_06_a_transfer_that_never_reached_a_row_is_purged(cfg, iso, capsys, monkeypatch):
    _file(cfg, U_PRIV, b"FAKE-TEXT priv\n")

    def torn(self, path, fh, offset, size):
        full = Path(self.root, path)
        full.parent.mkdir(parents=True)
        full.write_bytes(fh.read(4))
        raise errors.failed("link lost")

    with monkeypatch.context() as m:
        m.setattr(ts.Store, "append", torn)
        with pytest.raises(CctError, match="link lost"):
            tb.command(cfg, ["backup"])
    (part,) = Path(cfg.transcripts_dest).rglob(f"{U_PRIV}.jsonl")
    (state,) = Path(cfg.db_queue_dir, "transcript-state").glob("*.json")
    _private(cfg)
    old = json.loads(state.read_text())
    assert old.pop("source")["owner"] == f"{iso.name('priv')},fleet:{PRIV}"
    whole = state.read_text()
    state.write_text(json.dumps(old))  # as a cct from before `source` left it: no tag, no proof
    assert _purge(cfg, "--apply") == errors.EXIT_FAILED and part.exists() and state.exists()
    capsys.readouterr()
    state.write_text(json.dumps({"record": {}}))  # names nothing: not a pointer
    assert _purge(cfg) == 0 and "0 path(s)" in capsys.readouterr().out
    state.write_text(whole)
    assert _purge(cfg, "--apply") == 0 and not part.exists() and not state.exists()


def _other_host(cfg, monkeypatch, *recs):
    """Mappings of the host `far`, as the DB replica holds them."""
    base = {"engine": "claude", "engine_uuid": "", "cwd": "/w/priv", "history": []}
    monkeypatch.setattr(
        backupflag, "_other_hosts", lambda c: [("far", {**base, **r}) for r in recs]
    )


def _row(cfg, **changes):
    """Index one more row, as the host it names would (its copy is never made)."""
    rec = {
        "v": 1,
        "host": "far",
        "engine": "claude",
        "engine_uuid": U_SUB,
        "owner": "",
        "local_path": f"/h/.claude/projects/-w-priv/{U_SUB}.jsonl",
        "size": 1,
        "mtime": 1.0,
        "synced_size": 1,
        "sha256": ts.EMPTY_SHA,
        "backup_path": f"sandbox:{cfg.transcripts_dest}/far/claude/x/-w-priv/{U_SUB}.jsonl",
        "last_synced": 1.0,
        "state": "present",
        **changes,
    }
    op = {**db.make_op(cfg, tb.STORE, "set", {"record": rec}, writer="t"), "host": rec["host"]}
    dbq.write_queued(cfg, [op])
    dbq.drain(cfg, tb.STORE)
    return rec


def test_tp_07_another_hosts_rows_are_judged_by_that_hosts_mappings(cfg, capsys, monkeypatch):
    os.makedirs(cfg.transcripts_dest)
    rec = _row(cfg)
    copy = Path(rec["backup_path"].partition(":")[2])
    copy.parent.mkdir(parents=True)
    copy.write_bytes(b"F")
    _private(cfg)
    # nothing says whose it is: it is named, not guessed, and nothing goes
    assert _purge(cfg, "--apply") == errors.EXIT_FAILED
    assert "whose fleet cannot be told on this host" in capsys.readouterr().out
    assert copy.exists() and _rows(cfg) == 1
    _other_host(cfg, monkeypatch, {"name": "far-priv", "fleet": PRIV, "history": [{"uuid": U_SUB}]})
    assert (
        _purge(cfg, "--apply") == errors.EXIT_FAILED and copy.exists()
    )  # its agent may have moved
    _row(cfg, owner=f"far-priv,fleet:{PRIV}")  # far's next backup says so itself
    capsys.readouterr()
    assert _purge(cfg, "--apply") == errors.EXIT_FAILED  # far's own checkpoints are out of sight
    out = capsys.readouterr().out
    assert "checkpoints and database snapshots on far" in out
    assert not copy.exists() and _rows(cfg) == 0
    assert _purge(cfg, "--apply") == 0


def test_tp_08_a_location_outside_the_layout_is_left_for_a_person(cfg, iso, capsys):
    os.makedirs(cfg.transcripts_dest)
    _row(cfg, host="far", owner=f"x,fleet:{PRIV}", backup_path="local:/odd/place.jsonl")
    _row(cfg, host="far", owner=f"y,fleet:{NORM}", local_path="/n", backup_path="/odd/norm.jsonl")
    _private(cfg)
    assert _purge(cfg, "--apply") == errors.EXIT_FAILED
    assert "left: local:/odd/place.jsonl: not a path this backup writes" in capsys.readouterr().out
    assert _rows(cfg) == 2


def test_tp_081_a_checkpoint_goes_only_with_what_it_names(cfg, iso, capsys):
    _file(cfg, U_PRIV, b"FAKE-TEXT priv\n")
    assert tb.command(cfg, ["backup"]) == 0
    dbq.drain(cfg, tb.STORE)
    (rec,) = tb.records(cfg)
    (state,) = Path(cfg.db_queue_dir, "transcript-state").glob("*.json")
    old = json.loads(state.read_text())
    _private(cfg)
    state.write_text(json.dumps({**old, "destination": "/", "pending": "odd"}))
    assert _purge(cfg, "--apply") == errors.EXIT_FAILED
    assert "left: /odd: not a path this backup writes" in capsys.readouterr().out
    assert state.exists() and not os.path.exists(rec["backup_path"])
    # the row names the ordinary agent, the checkpoint the private one: neither is believed
    norm = f"/p/{U_NORM}.jsonl"
    _row(
        cfg, host="sandbox", owner=iso.name("norm"), local_path=norm, backup_path=rec["backup_path"]
    )
    Path(rec["backup_path"]).parent.mkdir(parents=True)
    Path(rec["backup_path"]).write_bytes(b"F")
    state.write_text(json.dumps(old))
    assert _purge(cfg, "--apply") == errors.EXIT_FAILED
    assert "disagree on whose it is" in capsys.readouterr().out
    assert state.exists() and os.path.exists(rec["backup_path"])


def test_tp_09_the_mappings_of_other_hosts_come_from_the_db(cfg, tmp_path, monkeypatch):
    import sqlite3

    assert backupflag._other_hosts(cfg) == []  # the fixture DB holds none
    path = tmp_path / "fake.db"

    def fake(version):
        with contextlib.closing(sqlite3.connect(path)) as con, con:
            con.execute("CREATE TABLE IF NOT EXISTS mappings(host TEXT, body TEXT)")
            con.execute("INSERT INTO mappings VALUES ('far', '{\"name\": \"a\"}')")
            con.execute("INSERT INTO mappings VALUES (?, '{}')", (cfg.host_label,))
            con.execute(f"PRAGMA user_version = {version}")

    monkeypatch.setattr(db, "open_local", lambda c: sqlite3.connect(path))
    fake(1)
    assert backupflag._other_hosts(cfg) == []
    fake(99)
    assert backupflag._other_hosts(cfg) == [("far", {"name": "a"})] * 2
    monkeypatch.setattr(db, "open_local", lambda c: None)
    assert backupflag._other_hosts(cfg) == []


def test_tp_10_the_store_verbs_act_on_one_file_only(tmp_path):
    root = tmp_path / "root"
    with pytest.raises(CctError, match="is not there"):
        ts.copies(str(root), "h/claude/x/a.jsonl")
    old = root / "h/claude/x/.generations/g1/a.jsonl"
    old.parent.mkdir(parents=True)
    old.write_bytes(b"12")
    (old.parent / "b.jsonl").write_bytes(b"3")
    outside = tmp_path / "outside"
    outside.write_text("keep")
    (root / "h/claude/x/a.jsonl").symlink_to(outside)
    got = ts.copies(str(root), "h/claude/x/.generations/other/a.jsonl")
    assert [p for p, _ in got] == ["h/claude/x/a.jsonl", "h/claude/x/.generations/g1/a.jsonl"]
    asks = [{"op": "copies", "path": got[1][0]}, *({"op": "remove", "path": p} for p, _ in got)]
    out = io.BytesIO()
    ts.serve(str(root), io.BytesIO(b"".join(json.dumps(a).encode() + b"\n" for a in asks)), out)
    replies = [json.loads(x) for x in out.getvalue().splitlines()]
    assert replies == [{"copies": [list(g) for g in got]}, {"done": True}, {"done": True}]
    assert outside.read_text() == "keep" and ts.copies(str(root), "h/claude/x/a.jsonl") == []
    assert [p.name for p in old.parent.iterdir()] == ["b.jsonl"]  # another file's: it stays
    (root / "h/claude/y").symlink_to(tmp_path)
    with pytest.raises(CctError, match="escapes"):
        ts.remove(str(root), "h/claude/y/outside")


# ---- B2: a fleet with its own cell is filed under that cell ------------------------------------


def _cells(cfg, tmp_path, monkeypatch, own=(PRIV,)):
    """Contained fleets; those in `own` have their own cell. {user: its prompt history}."""
    monkeypatch.setattr(containerrunner, "effective", lambda c, org, fleet="": "container")
    monkeypatch.setattr(isolation, "cell_fleet", lambda c, org, f: f if f in own else "")
    out = {}
    for fleet in ("", PRIV):
        user = containerrunner._org_dirs(cfg, "Org-ops", fleet)[0]
        out[fleet] = tmp_path / "home" / user / "state" / ".local/state/opencode/history.jsonl"
        out[fleet].parent.mkdir(parents=True)
        out[fleet].write_text(f"FAKE-TEXT {user}\n")
    cfg.env["CCT_ORG_STATE_GLOB"] = str(tmp_path / "home" / "cct-org-*" / "state")
    return out


def test_tp_20_a_purge_of_one_fleet_never_touches_another_fleets_home(
    cfg, iso, tmp_path, monkeypatch, capsys
):
    homes = _cells(cfg, tmp_path, monkeypatch)
    agents = tb.container_agents(cfg)
    assert sorted(agents.values()) == [[iso.name("norm")], [iso.name("priv")]]
    assert tb.command(cfg, ["backup"]) == 0
    dbq.drain(cfg, tb.STORE)
    recs = {r["local_path"]: r for r in tb.records(cfg)}
    org, cell = recs[str(homes[""])], recs[str(homes[PRIV])]
    assert org["owner"] == f"{iso.name('norm')},fleet:{NORM}"
    assert cell["owner"] == f"{iso.name('priv')},fleet:{PRIV}"
    _private(cfg)
    assert _purge(cfg, "--apply") == 0
    assert Path(org["backup_path"]).read_text() == homes[""].read_text()
    assert not Path(cell["backup_path"]).exists()
    assert [r["local_path"] for r in tb.records(cfg)] == [str(homes[""])]


def test_tp_21_old_rows_filed_under_the_wrong_home_are_listed_and_kept(
    cfg, iso, tmp_path, monkeypatch, capsys
):
    """Rows from before the fix: the org home's names the private agent, the cell's names none."""
    homes = _cells(cfg, tmp_path, monkeypatch)
    org_user, cell_user = (homes[f].parents[4].name for f in ("", PRIV))
    both = [iso.name("norm"), iso.name("priv")]
    with monkeypatch.context() as m:
        m.setattr(tb, "container_agents", lambda c: {org_user: both})
        m.setattr(backupflag, "tagged", lambda names, fleets: ",".join(names))
        assert tb.command(cfg, ["backup"]) == 0
    dbq.drain(cfg, tb.STORE)
    recs = {r["local_path"]: r for r in tb.records(cfg)}
    assert recs[str(homes[PRIV])]["owner"] == "" and recs[str(homes[""])]["owner"] == ",".join(both)
    _private(cfg)
    assert _purge(cfg, "--apply") == errors.EXIT_FAILED
    assert "2 file(s) in the index whose fleet cannot be told" in capsys.readouterr().out
    assert all(Path(recs[str(h)]["backup_path"]).exists() for h in homes.values())
    assert cell_user != org_user


def test_tp_22_a_home_two_fleets_share_is_reported_and_kept(cfg, tmp_path, monkeypatch, capsys):
    homes = _cells(cfg, tmp_path, monkeypatch, own=())
    homes[PRIV].unlink()
    assert tb.command(cfg, ["backup"]) == 0
    dbq.drain(cfg, tb.STORE)
    (rec,) = tb.records(cfg)
    snap = Path(cfg.db_queue_dir, "transcript-snap", homes[""].parents[4].name)
    snap.mkdir(parents=True)
    _private(cfg)
    assert _purge(cfg, "--apply") == errors.EXIT_FAILED
    out = capsys.readouterr().out
    assert f"left: {rec['backup_path']}: may also hold {NORM}" in out
    assert f"left: {snap}: not known to be this fleet's alone" in out
    assert Path(rec["backup_path"]).exists() and snap.exists() and _rows(cfg) == 1
    snap.rmdir()  # no snapshot, nothing to say about one
    assert _purge(cfg) == 0 and "to be this fleet's alone" not in capsys.readouterr().out


# ---- B3: private by place, for a session no mapping knows ---------------------------------------


def _at(cfg, iso, name, folder, uuid, **fields):
    """An agent working in `<agent root>/<folder>`; returns claude's project folder for it."""
    cwd = os.path.join(cfg.agent_root, folder)
    iso.write_mapping(iso.name(name), uuid=uuid, cwd=cwd, **fields)
    return transcripts.encode(cwd)


def _in(cfg, project, uuid, text=b"FAKE-TEXT\n"):
    return _file(cfg, uuid, text, sub=f"../{project}/{uuid}.jsonl").resolve()


def test_tp_30_rolled_and_child_sessions_of_a_private_folder_are_not_backed_up(cfg, iso, capsys):
    secret = _at(cfg, iso, "priv", "org/secret", U_PRIV, fleet=PRIV)
    plain = _at(cfg, iso, "norm", "org/secret/plain", U_NORM, fleet=NORM)
    child, other, rolled, below = (f"{U_PRIV[:-2]}{n}" for n in ("e1", "e2", "e3", "e4"))
    _in(cfg, secret, child)
    _in(cfg, secret + "-sub", below)
    marker = {"type": "continued-in", "continuedInSessionId": rolled, "timestamp": "t"}
    _in(cfg, secret, U_PRIV, json.dumps(marker).encode() + b"\n")
    _in(cfg, "-elsewhere", rolled)  # rolled out of the folder: the chain still names its owner
    open_ = {str(_in(cfg, plain, other)), str(_in(cfg, "-elsewhere", other))}
    open_.add(str(_in(cfg, secret, U_NORM)))  # a known session of the ordinary agent, there
    assert len(tb.discover(cfg)) == 7
    _private(cfg)
    assert {r["local_path"] for r in tb.discover(cfg)} == open_
    # a copy made before the flag: the folder says whose it is, a folder below only suggests it
    _set(cfg, "set-backup", PRIV, "on")
    assert tb.command(cfg, ["backup"]) == 0
    dbq.drain(cfg, tb.STORE)
    _set(cfg, "set-backup", PRIV, "off")
    capsys.readouterr()
    assert _purge(cfg, "--apply") == errors.EXIT_FAILED
    assert "may also hold sessions of no known fleet" in capsys.readouterr().out
    left = {r["local_path"] for r in tb.records(cfg)}
    assert left - open_ == {str(Path(cfg.projects_dir).resolve() / f"{secret}-sub/{below}.jsonl")}


def _rollout(cfg, uuid, cwd):
    head = {"type": "session_meta", "payload": {"id": uuid, "cwd": cwd}}
    path = Path(cfg.codex_dir) / "sessions/2026/12/01" / f"rollout-2026-12-01-{uuid}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(head) + "\n" if cwd else "FAKE-TEXT\n")
    return str(path.resolve())


def test_tp_31_an_unknown_codex_rollout_is_placed_by_its_own_header(cfg, iso, capsys):
    _at(cfg, iso, "priv", "org/secret", U_PRIV, fleet=PRIV)
    _rollout(cfg, U_SUB, os.path.join(cfg.agent_root, "org/secret"))
    _rollout(cfg, U_NORM[:-1] + "9", "")  # no header: nobody can say, so it is not copied
    other = _rollout(cfg, U_NORM, "/somewhere/else")
    assert len(tb.discover(cfg)) == 3
    _private(cfg)
    assert [r["local_path"] for r in tb.discover(cfg)] == [other]
    assert tb.command(cfg, ["backup"]) == 0
    assert "2 backup-off path(s) skipped" in capsys.readouterr().out


def test_tp_32_an_agent_that_changed_fleets_is_not_guessed_about(cfg, iso):
    iso.write_mapping(iso.name("nowhere"), uuid=U_SUB, cwd="", fleet=NORM)  # it has no folder
    iso.write_mapping(iso.name("second"), fleet=NORM)  # one more agent in the same folder
    whose = backupflag.Whose(cfg, tb._owners(cfg))
    rec = {"engine": "claude", "local_path": "/x/s.jsonl", "owner": f"{iso.name('norm')},fleet:z"}
    # the name alone may be another agent's by now
    assert whose.fleets(rec) == {NORM, "z", backupflag.UNKNOWN}
    session = {**rec, "local_path": f"/x/{U_NORM}.jsonl"}  # known by its uuid: the tag still counts
    assert whose.fleets(session) == {NORM, "z", backupflag.UNKNOWN}
    renamed = {"engine": "claude", "local_path": f"/x/{U_NORM}.jsonl", "owner": "old-name"}
    assert whose.fleets(renamed) == {NORM}  # the session says who it is now
    reused = {**renamed, "owner": iso.name("priv")}  # ...and the old name is another fleet's
    assert whose.fleets(reused) == {NORM, PRIV} and whose.fleets(reused, past=True) == {PRIV}
    assert whose.fleets({**rec, "owner": "gone"}) == {backupflag.UNKNOWN}
    assert whose.home("far", "cct-org-x") == {backupflag.UNKNOWN}
    far = {"host": "far", "engine": "claude", "local_path": "/h/projects/p/s.jsonl"}
    assert whose.fleets(far) == {backupflag.UNKNOWN}
    home = {"engine": "opencode", "local_path": "/home/cct-org-x/state/.local/h.jsonl"}
    assert whose.fleets(home) == {""} and "z" in whose.fleets({**home, "owner": "fleet:z"})
    assert whose.fleets({**home, "engine": "claude"}) == {""}


# ---- B4: find and restore ----------------------------------------------------------------------


# ---- the review of #1544: privacy follows the conversation ---------------------------------------


def _asks(cfg, monkeypatch, *argv):
    """What an AGENT gets from find/restore: the exit code, refusals included."""
    with monkeypatch.context() as m:
        m.setattr(isolation, "_not_human", lambda c: "inside a cct session")
        try:
            return tb.command(cfg, list(argv))
        except CctError as e:
            return e.exit_code


def _index(cfg):
    assert tb.command(cfg, ["backup"]) == 0
    dbq.drain(cfg, tb.STORE)
    return {r["engine_uuid"]: r for r in tb.records(cfg)}


def _untagged(monkeypatch):
    """Rows as a cct from before the fleet tags wrote them."""
    monkeypatch.setattr(backupflag, "tagged", lambda names, fleets: ",".join(names))


def test_tp_50_a_private_conversation_stays_private_when_its_agent_leaves_the_fleet(
    cfg, iso, tmp_path, monkeypatch, capsys
):
    path = _file(cfg, U_PRIV)
    rec = _index(cfg)[U_PRIV]
    _private(cfg)
    fleetreq.relabel(cfg, World(cfg), iso.name("priv"), NORM)
    target = tmp_path / "leak.jsonl"
    assert _asks(cfg, monkeypatch, "restore", U_PRIV, "--to", str(target)) == privacy.EXIT_PRIVATE
    assert _asks(cfg, monkeypatch, "find", U_PRIV) == privacy.EXIT_PRIVATE and not target.exists()
    capsys.readouterr()
    assert _purge(cfg, "--apply") == errors.EXIT_FAILED  # two fleets have a claim to it
    assert f"left: {rec['backup_path']}: may also hold {NORM}" in capsys.readouterr().out
    assert os.path.exists(rec["backup_path"])
    path.write_bytes(b"FAKE-TEXT\nFAKE-TEXT more\n")
    assert _index(cfg)[U_PRIV] == rec  # nor is it uploaded, or retagged, as the new fleet's


def test_tp_51_a_conversation_that_was_never_uploaded_is_not_uploaded_after_the_move(
    cfg, iso, monkeypatch
):
    secret = _at(cfg, iso, "priv", "org/secret", U_PRIV, fleet=PRIV)
    child, later = (f"{U_PRIV[:-2]}{n}" for n in ("e1", "e2"))
    _private(cfg)
    _in(cfg, secret, U_PRIV)
    _in(cfg, secret, child)
    assert _index(cfg) == {}  # a run while it is private: held back, and remembered by id
    ledger = Path(cfg.cct_dir, backupflag.LEDGER)
    assert {json.loads(x)["fleet"] for x in ledger.read_text().splitlines()} == {PRIV}
    with ledger.open("a") as fh:
        fh.write("torn by a cra")
    before = ledger.read_bytes()
    assert _index(cfg) == {} and ledger.read_bytes() == before  # nothing new: nothing written
    elsewhere = os.path.join(cfg.agent_root, "org/new")
    mapping.set_fields(cfg, iso.name("priv"), fleet=NORM, cwd=elsewhere)
    _in(cfg, secret, later)  # its old folder stays private too
    _in(cfg, "-another-folder", child)  # and so does the id, wherever the file goes
    assert _index(cfg) == {}


def test_tp_52_leaving_is_recorded_by_the_mapping_write_itself(cfg, iso, monkeypatch):
    monkeypatch.setattr(containerrunner, "effective", lambda c, org, fleet="": "container")
    monkeypatch.setattr(isolation, "cell_fleet", lambda c, org, fleet: "")
    ledger = Path(cfg.cct_dir, backupflag.LEDGER)
    mapping.set_fields(cfg, iso.name("priv"), fleet=PRIV, cwd="/w")
    assert not ledger.exists()  # no fleet is private
    _private(cfg)
    mapping.set_fields(cfg, iso.name("norm"), fleet=PRIV)  # joining is not leaving
    mapping.set_fields(cfg, iso.name("priv"), fleet=PRIV)  # nor is a write that changes nothing
    assert not ledger.exists()
    mapping.upsert(cfg, iso.name("priv"), cwd="/w", uuid=U_PRIV, fleet=NORM)  # a respawn elsewhere
    rows = [json.loads(x) for x in ledger.read_text().splitlines()]
    assert [(r["kind"], r["id"], r["fleet"]) for r in rows] == [
        ("claude", U_PRIV, PRIV),
        ("home", _own_cell(cfg, ""), PRIV),
    ]
    whose = backupflag.Whose(cfg, tb._owners(cfg))
    assert whose.home("sandbox", _own_cell(cfg, "")) == {PRIV, NORM}  # its text is still in there


def test_tp_521_leaving_for_no_fleet_at_all_is_remembered_too(cfg, iso, monkeypatch):
    iso.write_mapping(iso.name("priv"), uuid=U_PRIV, engine="codex", fleet=PRIV, cwd="")
    _private(cfg)
    mapping.set_fields(cfg, iso.name("priv"), fleet="")
    (row,) = Path(cfg.cct_dir, backupflag.LEDGER).read_text().splitlines()
    assert {k: json.loads(row)[k] for k in ("kind", "id", "fleet")} == {
        "kind": "codex",
        "id": U_PRIV,
        "fleet": PRIV,
    }
    whose = backupflag.Whose(cfg, tb._owners(cfg))
    rollout = {"engine": "codex", "local_path": f"/x/sessions/rollout-{U_PRIV}.jsonl"}
    assert PRIV in whose.fleets(rollout)
    db = f"/home/{_own_cell(cfg, '')}/state/.local/share/opencode/opencode.db"
    assert backupflag._ids("opencode", db) == []  # one file for a whole home carries no id


def test_tp_53_a_renamed_fleet_without_a_record_is_reported_not_passed_over(
    cfg, iso, monkeypatch, capsys
):
    secret = _at(cfg, iso, "priv", "org/secret", U_PRIV, fleet=PRIV)
    child = U_PRIV[:-2] + "e1"
    _in(cfg, secret, U_PRIV)
    _in(cfg, secret, child)
    recs = _index(cfg)
    _private(cfg)
    orgs.add_fleet(cfg, "Org-ops", "newname")
    _set(cfg, "set-private", "newname", "on")
    privacy.reset()
    mapping.set_fields(cfg, iso.name("priv"), fleet="newname")
    capsys.readouterr()
    assert tp.command(cfg, ["--fleet", "Org-ops/newname", "--apply"]) == errors.EXIT_FAILED
    out = capsys.readouterr().out
    assert "cannot be told on this host" in out and recs[child]["local_path"] in out
    # a move from another private fleet looks the same, so not even its agent's session goes
    assert all(os.path.exists(r["backup_path"]) for r in recs.values())
    assert _asks(cfg, monkeypatch, "find", child) == privacy.EXIT_PRIVATE


def _no_box_here(monkeypatch):
    """The rename asks for the fleet's own Linux user: the host running the tests may have one."""
    monkeypatch.setattr(fleetcarry, "_provisioned", lambda cfg, org, fleet: "")


def test_tp_54_rename_fleet_records_the_new_name_and_purge_follows_it(
    cfg, iso, monkeypatch, capsys
):
    secret = _at(cfg, iso, "priv", "org/secret", U_PRIV, fleet=PRIV)
    child = U_PRIV[:-2] + "e1"
    _in(cfg, secret, U_PRIV)
    _in(cfg, secret, child)
    recs = _index(cfg)
    _private(cfg)
    _no_box_here(monkeypatch)
    assert rename.rename_fleet(cfg, World(cfg), PRIV, "newname") == 0
    assert _asks(cfg, monkeypatch, "find", child) == privacy.EXIT_PRIVATE  # before anything else
    _set(cfg, "set-private", "newname", "on")
    privacy.reset()
    assert _asks(cfg, monkeypatch, "find", child) == privacy.EXIT_PRIVATE
    capsys.readouterr()
    assert tp.command(cfg, ["--fleet", "Org-ops/newname", "--apply"]) == 0
    assert "purged: Org-ops/newname" in capsys.readouterr().out and _rows(cfg) == 0
    assert not any(os.path.exists(r["backup_path"]) for r in recs.values())
    mapping.set_fields(cfg, iso.name("priv"), fleet="between")
    backupflag.note_rename(cfg, "newname", PRIV)  # back again: the same fleet, no loop
    ids = backupflag.Ids(cfg)
    assert ids.holder(PRIV) == ids.holder("newname") == PRIV and ids.since(PRIV) == 0
    assert ids.now(PRIV) != PRIV and ids.now("newname") != "newname"
    with pytest.raises(CctError):
        isolation.refuse_generic(backupflag.IDENT_KEY)


@pytest.mark.parametrize("alias", ["sandbox", "box2"])
def test_tp_55_another_fleets_home_copy_is_kept_whatever_alias_names_it(
    cfg, iso, tmp_path, monkeypatch, capsys, alias
):
    """far's org home was the ordinary fleet's; no mapping of its agent is left."""
    homes = _cells(cfg, tmp_path, monkeypatch, own=())
    for hist in homes.values():
        hist.unlink()
    mapping.set_fields(cfg, iso.name("norm"), fleet="")
    user = _own_cell(cfg, "")
    rel = f"far/opencode/{user}/opencode.db"
    copy = Path(cfg.transcripts_dest, rel)
    copy.parent.mkdir(parents=True)
    copy.write_text("FAKE-TEXT norm")
    unindexed = Path(cfg.transcripts_dest, f"sandbox/opencode/{user}/opencode.db")
    unindexed.parent.mkdir(parents=True)
    unindexed.write_text("FAKE-TEXT no row names it")
    _row(
        cfg,
        engine="opencode",
        engine_uuid=f"opencode.db@{user}",
        owner=f"n1,fleet:{NORM}",
        local_path=f"/home/{user}/state/.local/share/opencode/opencode.db",
        backup_path=f"{alias}:{cfg.transcripts_dest}/{rel}",
    )
    _other_host(cfg, monkeypatch, {"name": "z", "fleet": "zz"})
    _private(cfg)
    assert _purge(cfg, "--apply") == 0  # nothing here is the private fleet's
    assert copy.exists() and unindexed.exists() and _rows(cfg) == 1


def test_tp_56_one_file_named_with_two_aliases_is_never_half_judged(cfg, iso, capsys):
    """The checkpoint calls it private, a row with another alias the ordinary fleet's."""
    _file(cfg, U_PRIV)
    rec = _index(cfg)[U_PRIV]
    path = rec["backup_path"]
    _row(
        cfg,
        host="sandbox",
        owner=iso.name("norm"),
        local_path="/p/s.jsonl",
        backup_path=f"box2:{path}",
    )
    _private(cfg)
    assert _purge(cfg, "--apply") == errors.EXIT_FAILED
    assert "disagree on whose it is" in capsys.readouterr().out and os.path.exists(path)


def test_tp_57_an_old_untagged_row_of_nobody_is_hidden_and_listed(cfg, iso, monkeypatch, capsys):
    secret = _at(cfg, iso, "priv", "org/secret", U_PRIV, fleet=PRIV)
    child = U_PRIV[:-2] + "e1"
    _in(cfg, secret, child)
    with monkeypatch.context() as m:
        _untagged(m)
        rec = _index(cfg)[child]
    assert rec["owner"] == ""
    mapping.set_fields(cfg, iso.name("priv"), cwd=os.path.join(cfg.agent_root, "org/new"))
    _private(cfg)
    assert _asks(cfg, monkeypatch, "find", child) == privacy.EXIT_PRIVATE
    capsys.readouterr()
    assert _purge(cfg, "--apply") == errors.EXIT_FAILED
    assert rec["local_path"] in capsys.readouterr().out and os.path.exists(rec["backup_path"])
    new = _in(cfg, "-nobodys", U_PRIV[:-2] + "e2")  # a row of today says when it is nobody's
    assert _index(cfg)[new.stem]["owner"] == "fleet:"
    assert _asks(cfg, monkeypatch, "find", new.stem) == 0


def test_tp_58_one_private_claimant_keeps_a_session_private(cfg, iso, monkeypatch):
    iso.write_mapping(iso.name("priv"), uuid=U_PRIV, fleet=PRIV, history=[{"uuid": U_SUB}])
    iso.write_mapping(iso.name("zz"), uuid=U_SUB, fleet=NORM)  # adopted later by an ordinary one
    _file(cfg, U_SUB)
    rec = _index(cfg)[U_SUB]
    fleets = ",".join(sorted((f"fleet:{PRIV}", f"fleet:{NORM}")))
    assert rec["owner"] == f"{iso.name('priv')},{iso.name('zz')},{fleets}"
    _private(cfg)
    assert tb.discover(cfg) == []
    assert _asks(cfg, monkeypatch, "restore", U_SUB, "--to", "/nope/x") == privacy.EXIT_PRIVATE
    assert _purge(cfg, "--apply") == errors.EXIT_FAILED and os.path.exists(rec["backup_path"])


def _kept(recs):
    return {u: os.path.exists(r["backup_path"]) for u, r in recs.items()}


def _purge_of(cfg, fleet):
    return tp.command(cfg, ["--fleet", f"Org-ops/{fleet}", "--apply"])


def test_tp_60_a_private_fleet_with_an_ordinary_fleets_old_name_never_owns_its_copies(
    cfg, iso, monkeypatch, capsys
):
    child = U_NORM[:-2] + "e1"
    plain = _at(cfg, iso, "norm", "org/plain", U_NORM, fleet=NORM)
    _in(cfg, plain, U_NORM)
    _in(cfg, plain, child)
    recs = _index(cfg)
    assert recs[child]["owner"] == f"fleet:{NORM}"
    assert rename.rename_fleet(cfg, World(cfg), NORM, "renamed") == 0
    orgs.add_fleet(cfg, "Org-ops", NORM)
    _set(cfg, "set-private", NORM, "on")
    privacy.reset()
    late = 2 * int(recs[child]["mtime"])  # the new fleet's agent, started after the rename
    fresh = _at(cfg, iso, "fresh", "org/x", U_SUB, fleet=NORM, started_at=late)
    _set(cfg, "set-backup", NORM, "on")
    _in(cfg, fresh, U_SUB)
    recs = _index(cfg)
    assert recs[U_SUB]["owner"].startswith(f"{iso.name('fresh')},fleet:{NORM}@")
    _set(cfg, "set-backup", NORM, "off")
    assert _purge_of(cfg, NORM) == 0  # its own copy goes, and nothing of the earlier fleet
    assert _kept(recs) == {U_NORM: True, child: True, U_SUB: False}
    assert _asks(cfg, monkeypatch, "find", child) == 0  # `renamed` is ordinary, and it is known


def test_tp_61_an_ordinary_fleet_with_a_private_fleets_old_name_keeps_its_copies(
    cfg, iso, monkeypatch, capsys
):
    secret = _at(cfg, iso, "priv", "org/secret", U_PRIV, fleet=PRIV)
    _in(cfg, secret, U_PRIV)
    _index(cfg)
    _private(cfg)
    _no_box_here(monkeypatch)
    assert rename.rename_fleet(cfg, World(cfg), PRIV, "newname") == 0
    _set(cfg, "set-private", "newname", "on")
    orgs.add_fleet(cfg, "Org-ops", PRIV)
    _set(cfg, "set-private", PRIV, "off")
    _set(cfg, "set-backup", PRIV, "on")
    privacy.reset()
    child = U_SUB[:-2] + "e1"
    late = 2 * mapping.load(cfg, iso.name("priv"))["started_at"]
    fresh = _at(cfg, iso, "second", "org/fresh", U_SUB, fleet=PRIV, started_at=late)
    _in(cfg, fresh, U_SUB)
    _in(cfg, fresh, child)
    recs = _index(cfg)
    assert _purge_of(cfg, "newname") == 0
    assert _kept(recs) == {U_PRIV: False, U_SUB: True, child: True}


def test_tp_62_a_removed_fleets_name_is_another_fleet_when_it_is_added_again(cfg, iso, monkeypatch):
    """The primary stamps the release, so the dash and every host count, not only this command."""
    env = {**cfg.env, "CCT_DB_STORES": "transcripts,orgs"}
    on = Config.from_env(env)
    orgs.add_fleet(on, "Org-ops", "x", create_org=True)
    assert backupflag.Ids(on).now("x") == "x"
    for _ in range(2):  # twice within one second: still two releases
        assert dbcli.cmd_org(on, ["remove-fleet", "x"]) == 0
        orgs.add_fleet(on, "Org-ops", "x")
    ids = backupflag.Ids(on)
    assert len(ids.every("x")) == 3 and ids.now("x") == ids.every("x")[-1]
    assert ids.holder("x") == "" and ids.holder(ids.now("x")) == "x"
    _file(on, U_SUB)
    iso.write_mapping(iso.name("x"), uuid=U_SUB, fleet="x", started_at=1)  # an agent from before
    rec = _index(on)[U_SUB]
    assert rec["owner"] == f"{iso.name('x')},fleet:?,fleet:{ids.now('x')}"  # and it says so
    dbcli.cmd_org(on, ["set-private", "Org-ops", "--fleet", "x", "on"])
    privacy.reset()
    assert _purge_of(on, "x") == errors.EXIT_FAILED and os.path.exists(rec["backup_path"])


def test_tp_63_an_earlier_private_fleet_of_the_name_stays_private(cfg, iso, monkeypatch):
    _file(cfg, U_PRIV)
    _index(cfg)
    _private(cfg)
    backupflag.note_rename(cfg, PRIV, "taken")
    mapping.set_fields(cfg, iso.name("priv"), fleet="taken")
    _set(cfg, "set-private", PRIV, "off")  # the name is an ordinary fleet's now
    privacy.reset()
    assert privacy.private_fleets(cfg) == frozenset()
    assert _asks(cfg, monkeypatch, "find", U_PRIV) == privacy.EXIT_PRIVATE
    assert tb.discover(cfg) == []  # nor is it uploaded again
    orgs.add_fleet(cfg, "Org-ops", "taken")
    for state in ("on", "off"):  # until the human says so for the fleet that has it
        _set(cfg, "set-private", "taken", state)
        privacy.reset()
    _set(cfg, "set-backup", "taken", "on")
    assert _asks(cfg, monkeypatch, "find", U_PRIV) == 0 and len(tb.discover(cfg)) == 1


def test_tp_64_a_name_released_twice_and_a_rename_onto_a_fleet_with_agents(cfg, iso):
    _private(cfg)
    backupflag.note_rename(cfg, PRIV, PRIV)
    backupflag.note_rename(cfg, PRIV, "x", dry_run=True)
    assert backupflag.Ids(cfg).rows == {}
    backupflag.note_rename(cfg, PRIV, NORM)  # two fleets never become one fleet's archive
    ids = backupflag.Ids(cfg)
    assert ids.of(NORM) == [NORM] and ids.holder(PRIV) == ""
    settings.set_value(cfg, "fleet", PRIV, backupflag.IDENT_KEY, {"gone": [5, 9]})
    ids = backupflag.Ids(cfg)
    assert ids.every(PRIV) == [PRIV, f"{PRIV}@5", f"{PRIV}@9"] and ids.since(PRIV) == 9
    started = [ids.then({"fleet": PRIV, "started_at": t}) for t in (0, 5, 6, 9, 10)]
    assert started == [PRIV, PRIV, f"{PRIV}@5", f"{PRIV}@5", f"{PRIV}@9"]
    settings.set_value(cfg, "fleet", PRIV, "private", {"on": True})
    privacy.reset()
    _set(cfg, "set-private", PRIV, "off")  # the earlier ones were not opened by this
    assert backupflag.Ids(cfg).private == {PRIV, f"{PRIV}@5"}


def test_tp_65_an_untagged_row_that_names_an_agent_is_hidden_and_listed(
    cfg, iso, monkeypatch, capsys
):
    """The agent left the private fleet before the tags and the ledger existed."""
    path = _file(cfg, U_PRIV)
    with monkeypatch.context() as m:
        _untagged(m)
        rec = _index(cfg)[U_PRIV]
    assert rec["owner"] == iso.name("priv")
    _private(cfg)
    iso.write_mapping(iso.name("priv"), uuid=U_PRIV, fleet=NORM)
    assert _asks(cfg, monkeypatch, "find", U_PRIV) == privacy.EXIT_PRIVATE
    capsys.readouterr()
    assert _purge(cfg, "--apply") == errors.EXIT_FAILED
    out = capsys.readouterr().out
    assert rec["local_path"] in out and "NOT fully purged" in out
    assert os.path.exists(rec["backup_path"])
    path.write_bytes(b"FAKE-TEXT\nFAKE-TEXT more\n")  # a new version does not wash it clean
    assert _index(cfg)[U_PRIV]["owner"] == f"{iso.name('priv')},fleet:?,fleet:{NORM}"
    assert _asks(cfg, monkeypatch, "find", U_PRIV) == privacy.EXIT_PRIVATE


@pytest.mark.parametrize("fleet", [PRIV, NORM])
def test_tp_66_an_untagged_row_of_another_host_is_hidden_wherever_its_agent_is(
    cfg, monkeypatch, fleet
):
    _row(cfg, owner="far-priv")
    _private(cfg)
    _other_host(cfg, monkeypatch, {"name": "far-priv", "engine_uuid": U_SUB, "fleet": fleet})
    assert _asks(cfg, monkeypatch, "find", U_SUB) == privacy.EXIT_PRIVATE
    assert _purge(cfg, "--apply") == errors.EXIT_FAILED and _rows(cfg) == 1


def test_tp_661_a_file_keeps_its_earlier_tags_and_its_doubt_while_text_is_private():
    old = ["a,fleet:x", "a", "a,fleet:?"]
    assert backupflag.still_tagged("b,fleet:y", old, doubt=True) == "b,fleet:?,fleet:x,fleet:y"
    assert backupflag.still_tagged("b,fleet:y", old, doubt=False) == "b,fleet:x,fleet:y"


def test_tp_67_a_conversation_of_two_private_fleets_is_listed_and_kept(cfg, iso, capsys):
    orgs.add_fleet(cfg, "Org-ops", "z")
    _in(cfg, _at(cfg, iso, "priv", "org/z", U_PRIV, fleet="z"), U_PRIV)
    rec = _index(cfg)[U_PRIV]
    _set(cfg, "set-private", "z", "on")
    _private(cfg)
    fleetreq.relabel(cfg, World(cfg), iso.name("priv"), PRIV)
    for fleet in (PRIV, "z"):
        capsys.readouterr()
        assert _purge_of(cfg, fleet) == errors.EXIT_FAILED
        assert "left: " in capsys.readouterr().out and os.path.exists(rec["backup_path"])


def test_tp_68_a_version_from_before_the_tags_goes_with_its_row(cfg, monkeypatch):
    path = _file(cfg, U_PRIV)
    with monkeypatch.context() as m:
        _untagged(m)
        _index(cfg)
    path.write_bytes(b"FAKE-TEXT\nFAKE-TEXT more\n")
    _index(cfg)  # no fleet was private yet: the new version has a tag and no doubt
    _private(cfg)
    assert _purge(cfg, "--apply") == 0
    with contextlib.closing(db.open_read(cfg)) as con:
        args = [r[0] for r in con.execute("SELECT args FROM ops WHERE store = 'transcripts'")]
    assert args and all(json.loads(a) == {"_purged": True} for a in args)


def test_tp_59_find_names_no_private_agent_of_a_shared_home(
    cfg, iso, tmp_path, monkeypatch, capsys
):
    homes = _cells(cfg, tmp_path, monkeypatch, own=())
    (homes[""].parents[3] / ".claude/projects").mkdir(parents=True)
    _private(cfg)
    capsys.readouterr()
    assert _asks(cfg, monkeypatch, "find", iso.name("norm")) == 0
    (row,) = json.loads(capsys.readouterr().out)
    assert row["shared_with"] == []


def test_tp_40_only_the_human_finds_or_restores_a_private_conversation(
    cfg, iso, tmp_path, capsys, monkeypatch
):
    _backed_up(cfg, capsys)
    target = tmp_path / "restored.jsonl"
    restore = ["restore", U_PRIV, "--to", str(target)]
    _human(monkeypatch, "inside a cct session")
    assert tb.command(cfg, ["find", iso.name("priv")]) == 0  # no fleet is private yet
    _private_as_human(cfg, monkeypatch)
    capsys.readouterr()
    for argv in (["find", U_PRIV], ["find", iso.name("priv")], restore, [*restore, "--dry-run"]):
        with pytest.raises(CctError, match="private agent") as e:
            tb.command(cfg, argv)
        assert e.value.exit_code == privacy.EXIT_PRIVATE
    assert capsys.readouterr().out == "" and not target.exists()
    assert tb.command(cfg, ["find", U_NORM]) == 0  # an ordinary fleet's is served as before
    assert tb.command(cfg, ["find", "nobody"]) == 1
    _human(monkeypatch)
    assert tb.command(cfg, restore) == 0 and target.read_bytes() == b"FAKE-TEXT priv\n"
    rows = [r for r in _audit(cfg) if r["verb"].startswith("transcripts ")]
    assert [r["verdict"] for r in rows] == ["refused"] * 4 + ["ok"]


def _private_as_human(cfg, monkeypatch):
    with monkeypatch.context() as m:
        m.setattr(isolation, "_not_human", lambda c: "")
        _private(cfg)


def test_tp_41_a_mixed_answer_shows_the_ordinary_rows_only(cfg, iso, capsys, monkeypatch):
    _backed_up(cfg, capsys)
    _row(cfg, owner=iso.name("norm"), local_path="/h/unknown.jsonl")  # a host we know nothing of
    _human(monkeypatch, "inside a cct session")
    _private_as_human(cfg, monkeypatch)
    capsys.readouterr()
    assert tb.command(cfg, ["find", iso.name("norm")]) == 0
    got = capsys.readouterr()
    assert [r["host"] for r in json.loads(got.out)] == ["sandbox"]
    assert "1 row(s) hidden" in got.err


@pytest.mark.parametrize("name", [f"{U_PRIV[:-2]}e1", "agent-1"])
def test_tp_42_restore_hides_a_private_copy_before_it_picks_one(
    cfg, iso, tmp_path, capsys, monkeypatch, name
):
    """The private copy is newer and longer: an agent gets the ordinary one, and no word of it."""
    secret = _at(cfg, iso, "priv", "org/secret", U_PRIV, fleet=PRIV)
    plain = _at(cfg, iso, "norm", "org/plain", U_NORM, fleet=NORM)
    theirs = _in(cfg, plain, name, b"FAKE-TEXT\n")
    hidden = _in(cfg, secret, name, b"FAKE-TEXT\nFAKE-TEXT private\n")
    os.utime(theirs, (1_000_000, 1_000_000))
    _index(cfg)
    _private_as_human(cfg, monkeypatch)
    _human(monkeypatch, "inside a cct session")
    capsys.readouterr()
    fetched = []
    fetch = ts.Store.restore
    monkeypatch.setattr(
        ts.Store, "restore", lambda s, rel, *a: fetched.append(rel) or fetch(s, rel, *a)
    )
    target = tmp_path / "restored.jsonl"
    restore = ["restore", name, "--to", str(target)]
    with pytest.raises(CctError, match=f"no backup for {name}$"):  # nor can it ask by path
        tb.command(cfg, [*restore, "--path", str(hidden)])
    assert tb.command(cfg, restore) == 0
    said = capsys.readouterr()
    assert target.read_bytes() == b"FAKE-TEXT\n" and len(fetched) == 1
    assert str(hidden) not in said.out + said.err and secret not in said.out + said.err
    _human(monkeypatch)
    chosen = tmp_path / "chosen.jsonl"
    argv = ["restore", name, "--to", str(chosen), "--path", str(hidden)]
    assert tb.command(cfg, argv) == 0 and chosen.read_bytes().endswith(b"private\n")


# ---- purge: what masters wrote for their voice clones --------------------------------------------


_SESSIONS = {"priv": U_PRIV, "norm": U_NORM}


def _clone(cfg, master, *rows, name="summary.jsonl"):
    """A clone folder with one row per (fleet, ts)."""
    folder = Path(cfg.cct_dir, "calls-clones", f"{master}-voice")
    folder.mkdir(parents=True, exist_ok=True)
    ids = {iso_name: uuid for iso_name, uuid in _SESSIONS.items() if master.endswith(iso_name)}
    sid = next(iter(ids.values()), "gone-session")
    body = "".join(
        json.dumps({"fleet": f, "ts": t, "master": sid, "text": "FAKE-TEXT"}) + "\n"
        for f, t in rows
    )
    (folder / name).write_text(body + "\n")
    return folder


def _now_private(cfg):
    # an empty destination that exists: nothing of the backup is left over to report
    Path(cfg.transcripts_dest).mkdir(parents=True, exist_ok=True)
    _set(cfg, "set-private", PRIV, "on")
    privacy.reset()


def test_bf_30_only_the_private_fleets_clones_are_purged(cfg, iso, capsys):
    ours = _clone(cfg, iso.name("priv"), (PRIV, 2000), (PRIV, 3000))
    _clone(cfg, iso.name("priv"), (PRIV, 2000), name="notes.jsonl")
    gone_master = _clone(cfg, "gone-master", (PRIV, 2000))
    public = _clone(cfg, iso.name("norm"), (NORM, 2000))
    nothing = _clone(cfg, "empty-master")
    _now_private(cfg)
    capsys.readouterr()
    assert _purge(cfg) == 0
    out = capsys.readouterr().out
    assert f"would remove {ours} (" in out and f"would remove {gone_master} (" in out
    assert str(public) not in out and str(nothing) not in out and "FAKE-TEXT" not in out
    assert ours.exists() and gone_master.exists()
    assert _purge(cfg, "--apply") == 0
    assert not ours.exists() and not gone_master.exists()
    assert public.joinpath("summary.jsonl").exists() and nothing.exists()


@pytest.mark.parametrize("other", [(NORM, 2000), ("", 2000), (PRIV, "soon"), None])
def test_bf_31_a_folder_with_other_text_is_left(cfg, iso, capsys, other):
    folder = _clone(cfg, iso.name("priv"), (PRIV, 2000))
    with open(folder / "summary.jsonl", "a") as f:
        row = {"fleet": other and other[0], "ts": other and other[1], "master": U_PRIV}
        line = "torn {" if other is None else json.dumps(row)
        f.write(line + "\n")
    before = (folder / "summary.jsonl").read_bytes()
    _now_private(cfg)
    capsys.readouterr()
    assert _purge(cfg, "--apply") == errors.EXIT_FAILED
    assert f"left: {folder}: also holds text" in capsys.readouterr().out
    assert (folder / "summary.jsonl").read_bytes() == before


def test_bf_32_a_master_that_is_public_now_keeps_its_clone(cfg, iso, capsys):
    folder = _clone(cfg, iso.name("norm"), (PRIV, 2000))
    _now_private(cfg)
    capsys.readouterr()
    assert _purge(cfg, "--apply") == errors.EXIT_FAILED
    assert f"its master is in fleet {NORM} now" in capsys.readouterr().out
    assert folder.joinpath("summary.jsonl").exists()


def test_bf_33_an_earlier_fleet_of_the_name_keeps_its_clones(cfg, iso):
    old = _clone(cfg, "old-master", (PRIV, 500))
    new = _clone(cfg, "new-master", (PRIV, 2000))
    backupflag._put_ident(cfg, backupflag.Ids(cfg), PRIV, gone=[1000])
    _now_private(cfg)
    assert _purge(cfg, "--apply") == 0
    assert old.joinpath("summary.jsonl").exists() and not new.exists()


def test_bf_34_what_cct_did_not_make_is_left(cfg, iso, capsys, tmp_path):
    stray = _clone(cfg, "stray-master", (PRIV, 2000))
    stray.joinpath("notes.txt").write_text("x")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    link = stray.parent / "link-master-voice"
    link.symlink_to(elsewhere)
    _now_private(cfg)
    capsys.readouterr()
    assert _purge(cfg, "--apply") == errors.EXIT_FAILED
    out = capsys.readouterr().out
    assert f"left: {link}: not a clone folder" in out and f"left: {stray}:" in out
    assert stray.exists() and link.is_symlink() and elsewhere.exists()


def test_bf_35_a_renamed_master_is_found_by_its_session(cfg, iso, capsys):
    folder = _clone(cfg, iso.name("priv"), (PRIV, 2000))
    os.unlink(mapping.path(cfg, iso.name("priv")))
    iso.write_mapping(iso.name("renamed"), uuid=U_PRIV, engine="claude", fleet=NORM)
    iso.write_mapping(iso.name("priv"), uuid=U_SUB, engine="claude", fleet=PRIV)
    _now_private(cfg)
    capsys.readouterr()
    assert _purge(cfg, "--apply") == errors.EXIT_FAILED
    assert f"its master is in fleet {NORM} now" in capsys.readouterr().out
    assert folder.joinpath("summary.jsonl").exists()


def test_bf_36_an_unreadable_mapping_keeps_every_clone(cfg, iso, capsys):
    folder = _clone(cfg, "gone-master", (PRIV, 2000))
    _now_private(cfg)
    Path(mapping.path(cfg, "broken")).write_text("{ not json")
    capsys.readouterr()
    assert _purge(cfg, "--apply") == errors.EXIT_FAILED
    assert "a mapping cannot be read" in capsys.readouterr().out and folder.exists()


@pytest.mark.parametrize(
    "rows",
    [[0], [1 << 40], [3000, 2000], [1000]],
    ids=["zero", "future", "backwards", "the-second-of-a-change"],
)
def test_bf_37_a_time_that_cannot_be_right_keeps_the_folder(cfg, iso, capsys, rows):
    folder = _clone(cfg, iso.name("priv"), *[(PRIV, t) for t in rows])
    backupflag._put_ident(cfg, backupflag.Ids(cfg), PRIV, gone=[1000])
    _now_private(cfg)
    capsys.readouterr()
    assert _purge(cfg, "--apply") == errors.EXIT_FAILED
    assert f"left: {folder}: also holds text" in capsys.readouterr().out and folder.exists()


def test_bf_38_links_names_and_unreadable_files_are_left(cfg, iso, capsys, tmp_path, monkeypatch):
    plain = _clone(cfg, "plain-master", (PRIV, 2000))
    notes = plain.parent / "notes"
    plain.rename(notes)
    locked = _clone(cfg, "locked-master", (PRIV, 2000))
    locked.joinpath("y.jsonl").write_text("")
    locked.joinpath("y.jsonl").chmod(0)
    sealed = _clone(cfg, "sealed-master", (PRIV, 2000))
    real = os.listdir

    def listdir(path):
        if str(path) == str(sealed):
            raise PermissionError(13, "Permission denied")
        return real(path)

    monkeypatch.setattr(os, "listdir", listdir)
    _now_private(cfg)
    capsys.readouterr()
    assert _purge(cfg, "--apply") == errors.EXIT_FAILED
    out = capsys.readouterr().out
    assert f"left: {notes}: not a clone folder" in out and f"left: {locked}:" in out
    assert f"left: {sealed}: cannot be read" in out
    assert notes.exists() and locked.exists() and sealed.exists()
    top = plain.parent
    top.rename(tmp_path / "moved")
    top.symlink_to(tmp_path / "moved")
    assert _purge(cfg, "--apply") == errors.EXIT_FAILED
    assert f"left: {top}: is a link" in capsys.readouterr().out
    assert (tmp_path / "moved" / "locked-master-voice").exists()


@pytest.mark.parametrize("how", ["a-public-line", "a-new-file", "an-error"])
def test_bf_39_the_folder_is_judged_again_at_the_removal(cfg, iso, capsys, monkeypatch, how):
    folder = _clone(cfg, iso.name("priv"), (PRIV, 2000))
    _now_private(cfg)
    real = tp._remove_copies

    def meanwhile(plan, reach):  # what happens between the plan and the removal
        real(plan, reach)
        if how == "a-public-line":
            with open(folder / "summary.jsonl", "a") as f:
                f.write(json.dumps({"fleet": NORM, "ts": 3000, "master": U_PRIV}) + "\n")
        elif how == "an-error":
            monkeypatch.setattr(os, "rmdir", _no_rmdir)
        else:
            monkeypatch.setattr(tp, "_judge", _adds_a_file(tp._judge, folder))

    monkeypatch.setattr(tp, "_remove_copies", meanwhile)
    capsys.readouterr()
    assert _purge(cfg, "--apply") == errors.EXIT_FAILED
    out = capsys.readouterr().out
    assert f"left: {folder}:" in out and f"removed {folder} " not in out
    assert folder.exists()


def _no_rmdir(path):
    raise OSError(39, "Directory not empty")


def _adds_a_file(judge, folder):
    def judged(*args):
        got = judge(*args)
        folder.joinpath("late.jsonl").write_text("")
        return got

    return judged


def _list_is_lost(cfg):
    """No source names a fleet any more: one was private, public again, then the store went."""
    _set(cfg, "set-private", PRIV, "on")
    _set(cfg, "set-private", PRIV, "off")
    settings_file = Path(cfg.cct_dir) / "settings.json"
    settings_file.unlink()
    privacy.reset()
    assert privacy.undecided(cfg) and not privacy.private_fleets(cfg)
    return settings_file


def test_tp_90_while_the_list_is_lost_only_the_human_finds_a_transcript(cfg, capsys, monkeypatch):
    _backed_up(cfg, capsys)
    assert _asks(cfg, monkeypatch, "find", U_NORM) == 0  # nothing is private
    _list_is_lost(cfg)
    assert _asks(cfg, monkeypatch, "find", U_NORM) == privacy.EXIT_PRIVATE
    monkeypatch.setattr(isolation, "_not_human", lambda cfg: "")
    assert tb.command(cfg, ["find", U_NORM]) == 0


def test_tp_91_a_conversation_that_leaves_a_fleet_while_the_list_is_lost_is_remembered(cfg, iso):
    _list_is_lost(cfg)
    mapping.set_fields(cfg, iso.name("priv"), fleet=NORM)
    assert ("claude", U_PRIV, PRIV) in backupflag._ledger(cfg)


@pytest.mark.parametrize("dry_run", [False, True])
def test_tp_92_no_fleet_is_renamed_while_the_list_is_lost(cfg, monkeypatch, dry_run):
    carried = []
    monkeypatch.setattr(fleetcarry, "protect", lambda *a, **k: carried.append(a))
    settings_file = _list_is_lost(cfg)
    with pytest.raises(CctError, match=f"whether fleet {PRIV} is private: restore it first"):
        rename.rename_fleet(cfg, World(cfg), PRIV, "newname", dry_run=dry_run)
    assert carried == []  # refused before the first write
    with pytest.raises(CctError, match="restore it first"):
        backupflag.note_rename(cfg, PRIV, "newname")
    assert not settings_file.exists()  # a new, empty store would name no fleet private


def _index_row(uuid, owner):
    path = f"/x/projects/project/{uuid}.jsonl"
    row = {"host": "sandbox", "engine": "claude", "engine_uuid": uuid, "owner": owner}
    return {**row, "local_path": path, "backup_path": "/bulk" + path, "state": "present"}


def _finds(cfg, monkeypatch, row):
    """True when `find` shows an AGENT with these settings `row`."""
    privacy.reset()
    with monkeypatch.context() as m:
        m.setattr(isolation, "_not_human", lambda c: "inside a cct session")
        try:
            return tb._readable(cfg, [row], "find") == [row]
        except CctError as e:
            assert e.exit_code == privacy.EXIT_PRIVATE  # noqa: PT017 -- any other is a bug
            return False


def test_tp_93_the_callers_own_registry_shows_no_private_row(cfg, iso, monkeypatch, tmp_path):
    """Its own CCT_DIR and CCT_MAP_DIR, the host's database, and planted orgs of both fleets."""
    mine = {"CCT_DIR": str(tmp_path / "cct"), "CCT_MAP_DIR": str(tmp_path / "map")}
    for path in mine.values():
        os.makedirs(path)
    caller = Config.from_env({**cfg.env, **mine, "CCT_DB_DIR": cfg.db_dir})
    orgs.add_fleet(caller, "X-Org", PRIV, create_org=True)
    orgs.add_fleet(caller, "X-Org", NORM)
    _set(cfg, "set-private", PRIV, "on")
    # tagged with an ordinary fleet, but the conversation is a private agent's now
    taken = _index_row(U_PRIV, f"{iso.name('priv')},fleet:{NORM}")
    assert not _finds(cfg, monkeypatch, taken) and not _finds(caller, monkeypatch, taken)
    # the fleet has a new name, and the human turned the old name's flag off
    backupflag.note_rename(cfg, PRIV, "hidden2")
    orgs.add_fleet(cfg, "Org-ops", "hidden2")
    mapping.set_fields(cfg, iso.name("priv"), fleet="hidden2")
    _set(cfg, "set-private", "hidden2", "on")
    _set(cfg, "set-private", PRIV, "off")
    old = _index_row(U_PRIV, f"{iso.name('priv')},fleet:{PRIV}")
    assert not _finds(cfg, monkeypatch, old) and not _finds(caller, monkeypatch, old)


def test_tp_94_an_ordinary_row_is_shown_on_a_host_configured_by_its_units(
    cfg, iso, monkeypatch, tmp_path
):
    """The account's empty profile knows no agent: its doubt says nothing."""
    _set(cfg, "set-private", PRIV, "on")
    row = _index_row(U_NORM, f"{iso.name('norm')},fleet:{NORM}")
    assert _finds(cfg, monkeypatch, row)
    as_host(monkeypatch, tmp_path / "account", {})
    assert _finds(cfg, monkeypatch, row)
    monkeypatch.setattr(hostcfg, "account_home", lambda: "")  # no view of its own at all
    assert not _finds(cfg, monkeypatch, row)
