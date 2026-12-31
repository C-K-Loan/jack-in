"""USER: an isolated fleet is private. The isolation records are a source of `privacy`."""

from __future__ import annotations

import json
import os

import pytest

from cct import (
    backupflag,
    cli,
    hostcfg,
    isolation,
    membership,
    orgs,
    privacy,
    settings,
)
from cct import (
    mapping as mapping_mod,
)
from cct.config import Config
from cct.errors import CctError
from cct.jsonio import write_json_atomic

BOXED, ORDINARY, PRIV = "boxed", "ordinary", "private-fleet"


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    home = str(tmp_path)
    c = Config.from_env(
        {"HOME": home, "CCT_DIR": str(tmp_path / "cct"), "CCT_AGENT_ROOT": home + "/Agent"}
    )
    orgs.add_fleet(c, "Org-ops", PRIV, create_org=True)
    orgs.add_fleet(c, "Org-ops", ORDINARY)
    orgs.add_fleet(c, "Org-ops", BOXED)
    orgs.add_fleet(c, "Org-sandcheck", "st-one", create_org=True)
    orgs.add_fleet(c, "Org-sandcheck", "st-two")
    os.makedirs(home + "/Agent/org-sandcheck/x")
    os.makedirs(c.map_dir, exist_ok=True)
    for name, fleet, cwd in (
        ("b", BOXED, home),
        ("o", ORDINARY, home),
        ("loner", "", home + "/Agent/org-sandcheck/x"),
    ):
        _map(c, name, fleet, cwd)
    monkeypatch.setattr(isolation, "_not_human", lambda _c: "")
    privacy.reset()
    return c


def _map(cfg, name, fleet, cwd):
    write_json_atomic(
        mapping_mod.path(cfg, name),
        {"name": name, "fleet": fleet, "uuid": "u-" + name, "cwd": cwd},
    )


def _iso(cfg, kind, scope, state):
    settings.set_value(cfg, kind, scope, "isolation", {"state": state} if state else {})
    privacy.reset()


def _doc(cfg):
    with open(os.path.join(cfg.cct_dir, privacy.MIRROR), encoding="utf-8") as fh:
        return json.load(fh)


def test_iso_a_fleet_of_its_own_row_is_private_and_its_backup_off(cfg):
    assert not privacy.is_private_fleet(cfg, BOXED)
    _iso(cfg, "fleet", BOXED, "on")
    assert privacy.is_private(cfg, "b") and not privacy.is_private(cfg, "o")
    assert privacy.is_inferred(cfg, BOXED)  # nothing is ever deleted on it
    assert BOXED in backupflag.off_fleets(cfg)
    settings.set_value(cfg, "fleet", BOXED, "backup", {"on": True})
    assert BOXED not in backupflag.off_fleets(cfg)
    assert "stays on" in privacy.backup_notes(cfg, frozenset({BOXED}))[0]


def test_iso_an_org_row_covers_its_fleets_and_an_agent_without_one(cfg):
    _iso(cfg, "org", "Org-sandcheck", "on")
    _iso(cfg, "fleet", "st-two", "off")
    assert privacy.is_private_fleet(cfg, "st-one")
    assert not privacy.is_private_fleet(cfg, "st-two")
    assert privacy.is_private(cfg, "loner") and not privacy.is_private(cfg, "o")
    assert privacy.may_be_private(cfg, "loner")


def test_iso_the_legacy_sandbox_list_counts(cfg):
    cfg.env["CCT_SANDBOX_ORGS"] = "org-sandcheck"
    privacy.reset()
    assert privacy.is_private_fleet(cfg, "st-one")


def test_iso_a_damaged_row_and_an_org_nobody_can_list(cfg):
    settings.set_value(cfg, "fleet", ORDINARY, "isolation", "junk")
    privacy.reset()
    assert privacy.is_private_fleet(cfg, ORDINARY) and not privacy.undecided(cfg)
    _iso(cfg, "org", "Org-sandcheck", "on")
    os.remove(orgs.path(cfg))
    privacy.reset()
    assert privacy.undecided(cfg)
    privacy.refresh_mirror(cfg)  # writes nothing it cannot know


def test_iso_an_unreadable_registry_is_lost(cfg):
    _iso(cfg, "fleet", BOXED, "on")
    with open(orgs.path(cfg), "w", encoding="utf-8") as fh:
        fh.write("{")
    privacy.reset()
    assert privacy.undecided(cfg)


def test_iso_the_dash_file_follows_and_lets_go(cfg):
    privacy.refresh_mirror(cfg)
    assert not os.path.exists(os.path.join(cfg.cct_dir, privacy.MIRROR))
    _iso(cfg, "fleet", BOXED, "on")
    privacy.refresh_mirror(cfg)
    assert _doc(cfg) == {"v": 1, "fleets": [BOXED], "isolated": [BOXED]}
    privacy.refresh_mirror(cfg)
    _iso(cfg, "fleet", BOXED, "off")
    assert not privacy.is_private_fleet(cfg, BOXED)  # the file alone does not hold it
    privacy.refresh_mirror(cfg)
    assert _doc(cfg) == {"v": 1, "fleets": []}


def test_iso_only_the_human_hides_or_opens(cfg, monkeypatch, capsys):
    monkeypatch.setattr(isolation, "_not_human", lambda _c: "an agent")
    args = ["set-isolation", "Org-ops", "--fleet", BOXED]
    with pytest.raises(CctError, match="makes fleet boxed private"):
        cli.cmd_org(cfg, [*args, "on"])
    monkeypatch.setattr(isolation, "_not_human", lambda _c: "")
    assert cli.cmd_org(cfg, [*args, "on"]) == 0
    assert "backup of this fleet is off now" in capsys.readouterr().out
    assert _doc(cfg)["isolated"] == [BOXED]
    with pytest.raises(CctError, match="nothing stored"):
        cli.cmd_org(cfg, ["set-private", "Org-ops", "--fleet", BOXED, "off"])
    assert settings.stored(cfg, "fleet", BOXED, "private") == {}
    assert privacy.move_reasons(
        *privacy.isolation_moves(cfg, ("fleet", BOXED, "isolation"), {"state": "off"})
    ) == ["lets other agents read the text of fleet boxed"]


def test_iso_moving_a_fleet_in_or_out_is_judged(cfg, monkeypatch):
    _iso(cfg, "org", "Org-sandcheck", "on")
    monkeypatch.setattr(isolation, "_not_human", lambda _c: "an agent")
    move = [{"op": "move-fleet", "args": {"fleet": ORDINARY, "org": "Org-sandcheck"}}]
    with pytest.raises(CctError, match="makes fleet ordinary private"):
        membership.check_ops(cfg, "cct org move-fleet", move)
    out = [{"op": "move-fleet", "args": {"fleet": "st-one", "org": "Org-ops"}}]
    with pytest.raises(CctError, match="read the text of fleet st-one"):
        membership.check_ops(cfg, "cct org move-fleet", out)
    new = [{"op": "add-fleet", "args": {"fleet": "brand-new", "org": "Org-sandcheck"}}]
    membership.check_ops(cfg, "cct org add-fleet", new)  # hides nobody


def test_iso_every_reader_of_privacy_and_the_dash_see_it(cfg, monkeypatch):
    import importlib.util

    _iso(cfg, "fleet", BOXED, "on")
    assert privacy.hidden(cfg, ("b",), (), caller="o")
    assert privacy.row_hidden(cfg, {}, ("b",), (), caller="o")
    assert privacy.row_hidden(cfg, {}, (), (BOXED,), caller="o")
    privacy.refresh_mirror(cfg)
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    spec = importlib.util.spec_from_file_location("dp", root + "/dash/private.py")
    dash = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(dash)
    monkeypatch.setenv("CCT_DASH_PRIVATE", os.path.join(cfg.cct_dir, privacy.MIRROR))
    assert dash.is_private_row({"fleet": BOXED})


def test_iso_no_fleet_and_no_isolated_folder_is_nobody_s(cfg):
    _iso(cfg, "org", "Org-sandcheck", "on")
    _map(cfg, "elsewhere", "", cfg.home)
    _map(cfg, "nowhere", "", "")
    assert not privacy.is_private(cfg, "elsewhere") and not privacy.is_private(cfg, "nowhere")


def test_iso_carried_rows_and_a_broken_dash_file(cfg):
    path = os.path.join(cfg.cct_dir, privacy.MIRROR)
    privacy.mirror_carried(cfg, ORDINARY)  # not private: nothing written
    assert not os.path.exists(path)
    _iso(cfg, "fleet", BOXED, "on")
    privacy.mirror_carried(cfg, BOXED)
    assert _doc(cfg)["isolated"] == [BOXED]
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("{")
    privacy.refresh_mirror(cfg)  # cannot be read: left for set-private to rewrite
    with open(path, encoding="utf-8") as fh:
        assert fh.read() == "{"


def test_iso_a_failed_org_verb_writes_no_dash_file(cfg, monkeypatch):
    from cct import dbcli

    _iso(cfg, "fleet", BOXED, "on")
    monkeypatch.setattr(dbcli, "cmd_org", lambda _cfg, _argv: 1)
    assert cli.cmd_org(cfg, ["ls"]) == 1
    assert not os.path.exists(os.path.join(cfg.cct_dir, privacy.MIRROR))


def test_iso_a_refused_off_leaves_no_ok_row_behind(cfg):
    args = ["set-private", "Org-ops", "--fleet", BOXED]
    assert cli.cmd_org(cfg, [*args, "on"]) == 0
    _iso(cfg, "fleet", BOXED, "on")
    with pytest.raises(CctError, match="nothing stored"):
        cli.cmd_org(cfg, [*args, "off"])
    assert privacy._audited(cfg) == {BOXED: True}  # the settings row lost, it stays private


def test_iso_the_caller_s_variable_does_not_write_the_dash_file(tmp_path, monkeypatch):
    home = str(tmp_path)
    env = {"HOME": home, "CCT_DIR": home + "/.cct", "CCT_AGENT_ROOT": home + "/Agent"}
    monkeypatch.setattr(hostcfg, "account_home", lambda: home)
    host = Config.from_env(env)
    orgs.add_fleet(host, "Org-sandcheck", "st-one", create_org=True)
    orgs.add_fleet(host, "Org-ops", BOXED, create_org=True)
    _iso(host, "fleet", BOXED, "on")
    planted = Config.from_env({**env, "CCT_SANDBOX_ORGS": "org-sandcheck"})
    privacy.reset()
    assert privacy.is_private_fleet(planted, "st-one")  # in memory a caller may add
    privacy.refresh_mirror(planted)
    assert _doc(host)["fleets"] == [BOXED]


def test_iso_a_broken_registry_is_the_file_named(cfg, capsys):
    _iso(cfg, "fleet", BOXED, "on")
    with open(orgs.path(cfg), "w", encoding="utf-8") as fh:
        fh.write("{")
    privacy.reset()
    assert privacy.undecided(cfg)
    assert orgs.path(cfg) in capsys.readouterr().err


def test_iso_an_org_of_agents_without_a_fleet_is_hidden_too(cfg):
    orgs.add_org_file(cfg, "Lonely")
    os.makedirs(cfg.agent_root + "/lonely/x")
    _map(cfg, "single", "", cfg.agent_root + "/lonely/x")
    on = ("org", "Lonely", "isolation")
    hides, opens = privacy.isolation_moves(cfg, on, {"state": "on"})
    assert (hides, opens) == (frozenset({"org:lonely"}), frozenset())
    assert privacy.move_reasons(hides, opens) == [
        "makes the agents without a fleet in org folder lonely private (hidden from other agents)"
    ]
    assert privacy.backup_notes(cfg, hides) == []
    _iso(cfg, "org", "Lonely", "on")
    assert privacy.isolation_moves(cfg, on, {"state": "off"})[1] == {"org:lonely"}


def test_iso_the_registry_file_of_a_db_host(cfg, monkeypatch):
    monkeypatch.setattr(privacy.db, "enabled", lambda _c, _s: True)
    monkeypatch.setattr(privacy.db, "is_primary", lambda _c: True)
    assert privacy._registry_path(cfg) == privacy.db.primary_path(cfg)
    monkeypatch.setattr(privacy.db, "is_primary", lambda _c: False)
    assert privacy._registry_path(cfg) == privacy.db.replica_path(cfg)
