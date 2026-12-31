"""Sub-fleets: a fleet may hang under ONE parent fleet of its org.

Pure: file-mode orgs.json in tmp, and the primary's op handlers on an in-memory sqlite.
"""

import json
import os
import sqlite3

import pytest

from cct import db, fleetreq, lifecycle, orgs
from cct.config import Config
from cct.errors import CctError

REG = {
    "v": 1,
    "orgs": [
        {"org": "Demo", "folder": "demo", "fleets": ["demo-benching", "demo-bench-runs", "g2"]},
        {"org": "Cct", "folder": "cct", "fleets": ["cct-experiments"]},
    ],
    "hidden": {"fleets": [], "agent_prefixes": []},
}


@pytest.fixture
def cfg(tmp_path):
    os.makedirs(tmp_path / "cct")
    (tmp_path / "cct" / "orgs.json").write_text(json.dumps(REG))
    return Config.from_env({"HOME": str(tmp_path), "CCT_DIR": str(tmp_path / "cct")})


@pytest.fixture
def con():
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.executescript(db._DDL)
    c.execute("PRAGMA user_version = 10")
    for i, o in enumerate(("Demo", "Cct")):
        c.execute("INSERT INTO orgs(org, org_key, pos) VALUES (?, ?, ?)", (o, o.lower(), i))
    for i, (f, o) in enumerate(
        [
            ("demo-benching", "Demo"),
            ("demo-bench-runs", "Demo"),
            ("cct-experiments", "Cct"),
            ("g2", "Demo"),
        ]
    ):
        c.execute("INSERT INTO org_fleets(fleet, org, pos) VALUES (?, ?, ?)", (f, o, i))
    return c


def op(fleet, parent="", kind=""):
    return {"args": {"fleet": fleet, "parent": parent, "kind": kind}}


def test_sub_01_file_mode_add_fleet_with_parent_writes_fleet_parents(cfg):
    orgs.add_fleet(cfg, "Demo", "demo-bench-runs", parent="demo-benching", kind="bench")
    row = orgs.registry_doc(cfg)[0]["orgs"][0]
    assert row["fleet_parents"] == {"demo-bench-runs": "demo-benching"}
    assert row["fleet_kinds"] == {"demo-bench-runs": "bench"}
    assert orgs.subfleets(cfg, "demo-benching") == ["demo-bench-runs"]
    assert orgs.bench_subfleets(cfg, "demo-benching") == ["demo-bench-runs"]
    assert orgs.set_parent(cfg, "demo-bench-runs", "demo-benching", "bench") is False  # no-op


def test_sub_02_file_mode_refuses_cross_org_two_hops_and_self(cfg):
    with pytest.raises(CctError, match="same org"):
        orgs.set_parent(cfg, "demo-bench-runs", "cct-experiments")
    orgs.set_parent(cfg, "demo-bench-runs", "demo-benching")
    with pytest.raises(CctError, match="one hop"):
        orgs.set_parent(cfg, "g2", "demo-bench-runs")
    with pytest.raises(CctError, match="already has sub-fleets"):
        orgs.set_parent(cfg, "demo-benching", "g2")
    with pytest.raises(CctError, match="own parent"):
        orgs.set_parent(cfg, "g2", "g2")
    assert orgs.set_parent(cfg, "demo-bench-runs") is True  # cleared
    assert orgs.subfleets(cfg, "demo-benching") == []


def test_sub_03_primary_op_rules(con):
    assert (
        db._op_set_fleet_parent(con, op("demo-bench-runs", "demo-benching", "bench")) == "applied"
    )
    assert db._op_set_fleet_parent(con, op("demo-bench-runs", "demo-benching", "bench")) == "noop"
    with pytest.raises(db.RefusedError, match="one hop deep"):
        db._op_set_fleet_parent(con, op("g2", "demo-bench-runs"))
    with pytest.raises(db.RefusedError, match="same org"):
        db._op_set_fleet_parent(con, op("demo-benching", "cct-experiments"))
    with pytest.raises(db.RefusedError, match="already has sub-fleets"):
        db._op_set_fleet_parent(con, op("demo-benching", "g2"))
    with pytest.raises(db.RefusedError, match="parent of"):
        db._op_remove_fleet(con, {"args": {"fleet": "demo-benching"}})
    with pytest.raises(db.RefusedError, match="parent/sub-fleet pair"):
        db._op_move_fleet(con, {"args": {"org": "Cct", "fleet": "demo-bench-runs"}})
    with pytest.raises(db.RefusedError, match="kind"):
        db._op_set_fleet_parent(con, op("demo-bench-runs", "demo-benching", "weird"))
    assert db._op_set_fleet_parent(con, op("demo-bench-runs")) == "applied"  # cleared


def test_sub_04_orgs_doc_and_import_roundtrip_the_dash_contract(con):
    db._op_set_fleet_parent(con, op("demo-bench-runs", "demo-benching", "bench"))
    doc = db.orgs_doc(con)
    demo = next(o for o in doc["orgs"] if o["org"] == "Demo")
    assert demo["fleet_parents"] == {"demo-bench-runs": "demo-benching"}  # cct-dash-cl's field
    assert "fleet_parents" not in next(o for o in doc["orgs"] if o["org"] == "Cct")
    assert db._doc_state(doc)["parents"] == {"demo-bench-runs": ("demo-benching", "bench")}
    assert db.import_unknown_keys(doc) == []  # not reported as an unsupported key


def test_sub_05_bench_picks_the_one_bench_sub_fleet_and_never_guesses(cfg):
    with pytest.raises(CctError, match="exactly one bench"):
        fleetreq.bench_fleet(cfg, "demo-benching")
    with pytest.raises(CctError, match="pass --fleet"):
        fleetreq.bench_fleet(cfg, "")
    orgs.set_parent(cfg, "demo-bench-runs", "demo-benching", "bench")
    assert fleetreq.bench_fleet(cfg, "demo-benching") == "demo-bench-runs"
    orgs.set_parent(cfg, "g2", "demo-benching", "bench")  # two benches: ambiguous again
    with pytest.raises(CctError, match="exactly one bench"):
        fleetreq.bench_fleet(cfg, "demo-benching")


def test_sub_06_ls_fleet_parent_includes_sub_fleet_members(cfg):
    from cct.lsfilter import LsFilter

    orgs.set_parent(cfg, "demo-bench-runs", "demo-benching", "bench")
    m = {"cwd": "", "role": ""}
    flt = LsFilter(cfg, fleet="demo-benching")
    assert flt.match_local("a", {**m, "fleet": "demo-bench-runs"}, live=True)
    assert flt.match_local("b", {**m, "fleet": "demo-benching"}, live=True)
    assert not flt.match_local("c", {**m, "fleet": "g2"}, live=True)
    hid = LsFilter(cfg, fleet="demo-benching", no_subfleets=True)
    assert not hid.match_local("a", {**m, "fleet": "demo-bench-runs"}, live=True)


def test_sub_07_wiring_pins():
    import inspect

    src = inspect.getsource(lifecycle)
    assert "fleetreq.bench_fleet(cfg" in src and "if sa.bench:" in src
    assert db.SCHEMA_VERSION >= 10  # sub-fleets arrived at 10; spawned_by moved the number to 11


def test_sub_08_primary_op_refuses_a_fleet_in_no_org_itself_as_parent_and_noops_a_clear(con):
    with pytest.raises(db.RefusedError, match="is in no org"):
        db._op_set_fleet_parent(con, op("nobody", "demo-benching"))
    assert db._op_set_fleet_parent(con, op("demo-bench-runs")) == "noop"  # nothing to clear
    with pytest.raises(db.RefusedError, match="its own parent"):
        db._op_set_fleet_parent(con, op("g2", "g2"))


def test_sub_09_a_sub_fleet_without_a_kind_has_parents_but_no_kinds_in_the_doc(con):
    db._op_set_fleet_parent(con, op("g2", "demo-benching"))  # kind ''
    demo = next(o for o in db.orgs_doc(con)["orgs"] if o["org"] == "Demo")
    assert demo["fleet_parents"] == {"g2": "demo-benching"} and "fleet_kinds" not in demo


def test_sub_10_an_import_adds_the_missing_parent_links_and_only_those(cfg):
    d = db._Diff(cfg, "w")
    want = {"parents": {"a": ("p", "bench"), "same": ("p", "")}}
    d.parents(want, {"parents": {"same": ("p", "")}})
    assert [(o["op"], o["args"]) for o in d.ops] == [
        ("set-fleet-parent", {"fleet": "a", "parent": "p", "kind": "bench"})
    ]


def test_sub_11_central_mode_set_parent_sends_one_op_and_reports_the_outcome(cfg, monkeypatch):
    sent = []

    def fake_write(_cfg, what, ops):
        sent.append((what, ops))
        return [{"outcome": db.APPLIED}]

    monkeypatch.setattr(db, "enabled", lambda *_a: True)
    monkeypatch.setattr(orgs, "write_ops", fake_write)
    assert orgs.set_parent(cfg, "g2", "demo-benching", "bench") is True
    what, ops = sent[0]
    assert what == "org set-parent" and len(ops) == 1 and ops[0]["op"] == "set-fleet-parent"
    assert ops[0]["args"] == {"fleet": "g2", "parent": "demo-benching", "kind": "bench"}


def test_sub_12_file_mode_refuses_a_bad_kind_and_a_fleet_in_no_org_and_links_survive_a_bad_doc(
    cfg, monkeypatch
):
    with pytest.raises(CctError, match="--kind is 'bench'"):
        orgs.set_parent(cfg, "g2", "demo-benching", "weird")
    with pytest.raises(CctError, match="is in no org"):
        orgs.set_parent(cfg, "nobody", "demo-benching")
    monkeypatch.setattr(orgs, "registry_doc", lambda _c: (_ for _ in ()).throw(RuntimeError("x")))
    assert orgs.fleet_links(cfg) == ({}, {})
    doc = {
        "orgs": ["junk", {"org": "A", "fleet_parents": {"s": "p"}, "fleet_kinds": {"s": "bench"}}]
    }
    monkeypatch.setattr(orgs, "registry_doc", lambda _c: (doc, {}))
    assert orgs.fleet_links(cfg) == ({"s": "p"}, {"s": "bench"})


def test_sub_13_the_org_cli_set_parent_verb(cfg, capsys):
    from cct import dbcli

    argv = ["set-parent", "demo-bench-runs", "--parent", "demo-benching", "--kind", "bench"]
    assert dbcli.cmd_org(cfg, argv) == 0
    assert "demo-bench-runs updated" in capsys.readouterr().out
    assert dbcli.cmd_org(cfg, argv) == 0
    assert "unchanged" in capsys.readouterr().out
    with pytest.raises(CctError, match="set-parent <fleet>"):
        dbcli.cmd_org(cfg, ["set-parent", "demo-bench-runs"])


def test_sub_14_spawned_by_is_not_ok_without_a_local_replica(cfg, monkeypatch):
    from cct import dbmappings

    monkeypatch.setattr(db, "open_local", lambda _c: None)
    assert dbmappings.spawned_by_ok(cfg) is False
