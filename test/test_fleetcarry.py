"""FCY: `cct rename-fleet` carries the tmux @fleet option, the report card and the org."""

import io
import json
import os
import types

import pytest

from cct import (
    db,
    fleetcarry,
    fleetreport,
    orgs,
)
from cct.jsonio import read_json, write_json_atomic


class _Tmux:
    def __init__(self, fleets):
        self.fleets = fleets
        self.set = []

    def list_session_names(self):
        return list(self.fleets)

    def run(self, *args):
        name = args[args.index("-t") + 1].removeprefix("=").removesuffix(":")  # the exact form
        val = self.fleets[name]
        return types.SimpleNamespace(returncode=0 if val is not None else 1, stdout=f"{val}\n")

    def set_option(self, name, opt, val):
        self.set.append((name, opt, val))


def _world(**fleets):
    return types.SimpleNamespace(tmux=_Tmux(fleets))


def _seed(iso):
    os.makedirs(iso.cfg.fleet_report_dir, exist_ok=True)
    with open(os.path.join(iso.cfg.fleet_report_dir, "kb.json"), "w") as fh:
        json.dump({"v": 1, "fleet": "kb", "manager": "notes-master", "cooking": "x"}, fh)
    os.makedirs(os.path.dirname(orgs.path(iso.cfg)), exist_ok=True)
    with open(orgs.path(iso.cfg), "w") as fh:
        json.dump({"v": 1, "orgs": [{"org": "cct", "fleets": ["a", "kb", "z"]}, "junk"]}, fh)


def test_fcy_01_everything_moves(iso):
    _seed(iso)
    world = _world(**{"notes-master": "kb", "other": "x", "dead": None})
    out = io.StringIO()
    fleetcarry.carry(iso.cfg, world, "kb", "know", {"notes-master": "know-master"}, out)
    assert world.tmux.set == [("notes-master", "@fleet", "know")]
    rd = iso.cfg.fleet_report_dir
    card = json.load(open(os.path.join(rd, "know.json")))
    assert card["fleet"] == "know" and card["manager"] == "know-master" and card["cooking"] == "x"
    assert not os.path.exists(os.path.join(rd, "kb.json"))
    assert os.path.exists(os.path.join(rd, "renamed", "kb.json"))  # history kept
    doc = json.load(open(orgs.path(iso.cfg)))
    assert doc["orgs"][0]["fleets"] == ["a", "know", "z"]  # same position
    assert "org: kb -> know in cct" in out.getvalue()


def test_fcy_02_nothing_to_carry_and_refusals(iso):
    out = io.StringIO()
    fleetcarry.carry(iso.cfg, _world(), "kb", "know", {}, out)  # no card, no org, no pane
    text = out.getvalue()
    assert "no pane" in text and "none to move" in text and "in no org" in text
    _seed(iso)
    open(os.path.join(iso.cfg.fleet_report_dir, "know.json"), "w").write("{}")
    with open(orgs.path(iso.cfg)) as fh:
        doc = json.load(fh)
    doc["orgs"].append({"org": "other", "fleets": ["know"]})
    json.dump(doc, open(orgs.path(iso.cfg), "w"))
    out = io.StringIO()
    fleetcarry.carry(iso.cfg, _world(), "kb", "know", {}, out)
    assert "already exists" in out.getvalue() and "already belongs" in out.getvalue()
    assert os.path.exists(os.path.join(iso.cfg.fleet_report_dir, "kb.json"))  # untouched


def test_fcy_03_switch_off_and_same_name(iso):
    _seed(iso)
    from cct.config import Config

    off = Config.from_env({**iso.env, "CCT_RENAME_CARRY": "off"})
    assert not fleetcarry.enabled(off) and fleetcarry.enabled(iso.cfg)
    world = _world(a="kb")
    out = io.StringIO()
    fleetcarry.carry(off, world, "kb", "know", {}, out)
    fleetcarry.carry(iso.cfg, world, "kb", "kb", {}, out)
    assert out.getvalue() == "" and world.tmux.set == []


def test_fcy_04_a_failing_step_warns_and_the_rest_run(iso, monkeypatch):
    _seed(iso)

    def boom(*a):
        raise OSError("disk")

    monkeypatch.setattr(fleetcarry, "move_card", boom)
    out = io.StringIO()
    fleetcarry.carry(iso.cfg, _world(), "kb", "know", {}, out)
    assert "WARN: card carry failed: disk" in out.getvalue()
    assert "org: kb -> know" in out.getvalue()


def test_fcy_05_db_mode_ops(iso, monkeypatch):
    _seed(iso)
    monkeypatch.setattr(db, "enabled", lambda cfg, store=None: True)
    monkeypatch.setattr(orgs, "_org_of_fleet", lambda cfg, f: "cct" if f == "kb" else None)
    sent = []
    monkeypatch.setattr(orgs, "write_ops", lambda cfg, verb, ops, **k: sent.append((verb, ops, k)))
    monkeypatch.setattr(db, "make_op", lambda cfg, store, op, args, writer: (store, op, args))
    monkeypatch.setattr(fleetcarry.dbq, "writer_label", lambda cfg: "w")
    assert "DB mode" in fleetcarry.move_card(iso.cfg, "kb", "know", {})
    assert fleetcarry.move_org(iso.cfg, "kb", "know") == "org: kb -> know in cct"
    assert sent[0][1] == [
        ("orgs", "remove-fleet", {"fleet": "kb"}),
        ("orgs", "add-fleet", {"org": "cct", "fleet": "know"}),
    ]
    assert sent[0][2] == {"atomic": True}


def test_fcy_06_rename_fleet_calls_the_carry(iso, monkeypatch):
    from conftest import FakeWorld

    from cct import rename

    seen = []
    monkeypatch.setattr(fleetcarry, "carry", lambda *a, **_k: seen.append(a[2:5]))
    old, new = iso.name("kbx"), iso.name("knx")
    iso.write_mapping(old + "-dev", fleet=old, uuid="22222222-2222-4222-8222-222222222222")
    rename.rename_fleet(iso.cfg, FakeWorld(iso.cfg), old, new, out=io.StringIO())
    assert seen == [(old, new, {old + "-dev": new + "-dev"})]


@pytest.mark.parametrize(
    ("by", "want"), [("kb-worker", "know-worker"), ("notes-master", None), ("", None)]
)
def test_fcy_move_card_renames_or_drops_the_last_writer(iso, by, want):
    src = fleetreport.report_path(iso.cfg, "kb")
    os.makedirs(iso.cfg.fleet_report_dir, exist_ok=True)
    card = {"v": 1, "fleet": "kb", "manager": "notes-master", "ts": "2026-01-01T00:00:00Z"}
    write_json_atomic(src, {**card, **({"updated_by": by} if by else {})}, indent=2)
    renames = {"notes-master": "know-master", "kb-worker": "know-worker"}
    fleetcarry.move_card(iso.cfg, "kb", "know", renames)
    assert read_json(fleetreport.report_path(iso.cfg, "know")).get("updated_by") == want
