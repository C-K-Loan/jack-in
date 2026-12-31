"""An export interrupted between the mirror file and its hash record must not park the mirror.

Seen live: two fleet reports and a task file held an OLDER DB version that
the export had written, while replica.meta.json recorded an even older hash — so every later pull
took the file for a hand edit and left the DB's version in `.db-export` for good.
"""

import io
import json
import os

import pytest
from test_db import _fake_ssh, _lcfg, _op, _seed
from test_dbreports import _import_op, _report

from cct import db, dbreports, fleetreport, orgs
from cct.config import Config


class _Killed(Exception):
    pass


def _setup(iso):
    iso.env["CCT_DB_STORES"] = "orgs,fleet_reports"
    pcfg = _seed(iso, A=["f"])
    db.apply(pcfg, [_import_op(pcfg, _report("f"))])
    lcfg = _lcfg(iso, _fake_ssh(iso), CCT_DB_STORES="orgs,fleet_reports")
    db.pull(lcfg, out=io.StringIO())
    return pcfg, lcfg


def _advance(pcfg, n):
    rep = _report("f")
    rep["cooking"] = f"version {n}"
    rep["ts"] = f"2026-11-10T10:0{n}:00Z"
    db.apply(pcfg, [_import_op(pcfg, rep)])
    db.apply(pcfg, [_op(pcfg, "add-fleet", org="A", fleet=f"g{n}")])


def _pull_killed(lcfg, monkeypatch, when, target):
    """Run a pull that dies `when` ('before-file' / 'after-file') around the mirror write."""
    real = db.write_json_atomic
    targets = (fleetreport.report_path(lcfg, "f") if target == "report" else orgs.path(lcfg),)

    def wrapped(path, *a, **kw):
        if when == "before-file" and path in targets:
            raise _Killed(path)
        real(path, *a, **kw)
        if when == "after-file" and path in targets:
            raise _Killed(path)

    for mod in (db, dbreports):
        monkeypatch.setattr(mod, "write_json_atomic", wrapped)
    with pytest.raises(_Killed):
        db.pull(lcfg, out=io.StringIO())
    monkeypatch.undo()


@pytest.mark.parametrize("target", ["report", "orgs"])
@pytest.mark.parametrize("when", ["before-file", "after-file"])
def test_dbo_01_a_killed_export_does_not_park_the_mirror(iso, monkeypatch, when, target):
    pcfg, lcfg = _setup(iso)
    path = fleetreport.report_path(lcfg, "f")
    _advance(pcfg, 1)
    _pull_killed(lcfg, monkeypatch, when, target)
    _advance(pcfg, 2)
    out = io.StringIO()
    db.pull(lcfg, out=out)
    assert "mirror-diverged" not in out.getvalue() and "hand" not in out.getvalue()
    assert not os.path.exists(path + ".db-export") and not dbreports.diverged(lcfg)
    assert json.load(open(path))["cooking"] == "version 2"  # the DB's newest, not parked
    assert not db.mirror_diverged(lcfg)
    assert json.load(open(orgs.path(lcfg)))["orgs"][0]["fleets"][-1] == "g2"


def test_dbo_02_a_real_hand_edit_is_still_parked(iso):
    pcfg, lcfg = _setup(iso)
    path = fleetreport.report_path(lcfg, "f")
    edited = json.load(open(path))
    edited["cooking"] = "typed by hand"
    json.dump(edited, open(path, "w"), indent=2)
    _advance(pcfg, 1)
    out = io.StringIO()
    db.pull(lcfg, out=out)
    assert "mirror-diverged" in out.getvalue()
    assert json.load(open(path))["cooking"] == "typed by hand"  # never overwritten
    assert os.path.exists(path + ".db-export") and dbreports.diverged(lcfg) == [
        "fleet-reports/f.json"
    ]
    # an orgs.json hand edit is parked too
    op = orgs.path(lcfg)
    doc = json.load(open(op))
    doc["orgs"][0]["mission"] = "hand"
    json.dump(doc, open(op, "w"), indent=2)
    _advance(pcfg, 2)
    db.pull(lcfg, out=io.StringIO())
    assert db.mirror_diverged(lcfg)


def test_dbo_03_the_stamp_keeps_the_previous_hash_and_is_idempotent(iso):
    cfg = Config.from_env(iso.env)
    meta = {"mirrors": {"k": "a"}}
    assert db.mirror_is_ours(meta, "k", "a") and not db.mirror_is_ours(meta, "k", "b")
    assert not db.mirror_is_ours(meta, "k", None)
    os.makedirs(cfg.db_dir, exist_ok=True)
    db.mirror_stamp(cfg, meta, "k", "b")
    assert meta["mirrors"]["k"] == "b" and meta["mirrors_prev"]["k"] == "a"
    assert db.mirror_is_ours(meta, "k", "a") and db.mirror_is_ours(meta, "k", "b")
    db.mirror_stamp(cfg, meta, "k", "b")  # same hash: nothing moves
    assert meta["mirrors_prev"]["k"] == "a"
    assert json.load(open(os.path.join(cfg.db_dir, "replica.meta.json")))["mirrors"]["k"] == "b"


@pytest.mark.parametrize("when", ["before-file", "after-file"])
def test_dbo_04_a_killed_small_store_export_does_not_park_the_mirror(iso, monkeypatch, when):
    from pathlib import Path

    from test_db import _on_env, _primary_env

    from cct import dbsmall

    local = Path(iso.state_dir, "local-repos.json")
    iso.env.update(
        CCT_DB_STORES="fleet_repos", CCT_DASH_FLEET_REPOS=str(Path(iso.state_dir, "p-repos.json"))
    )
    pcfg = Config.from_env(_primary_env(iso))
    db.init(pcfg)
    lcfg = Config.from_env(_on_env(iso, _fake_ssh(iso), CCT_DASH_FLEET_REPOS=str(local)))
    dbsmall.write(lcfg, "fleet_repos", "edit", {"action": "put", "key": "k", "value": 1})
    real = dbsmall.write_json_atomic

    def wrapped(
        path, *a, **kw
    ):  # the store's one mirror file is the only thing dbsmall writes here
        assert path == str(local)
        if when == "after-file":
            real(path, *a, **kw)
        raise _Killed(path)

    dbsmall.write(pcfg, "fleet_repos", "edit", {"action": "put", "key": "k", "value": 2})
    monkeypatch.setattr(dbsmall, "write_json_atomic", wrapped)
    with pytest.raises(_Killed):
        db.pull(lcfg, out=io.StringIO())
    monkeypatch.undo()
    assert not dbsmall.diverged(lcfg)  # status right after the kill: the file is ours either way
    dbsmall.write(pcfg, "fleet_repos", "edit", {"action": "put", "key": "k", "value": 3})
    out = io.StringIO()
    db.pull(lcfg, out=out)
    assert "mirror-diverged" not in out.getvalue()
    assert json.loads(local.read_text())["k"] == 3 and not Path(str(local) + ".db-export").exists()
    assert not dbsmall.diverged(lcfg)
