"""Self-service organization membership."""

from __future__ import annotations

import json
import os

import pytest

from cct import mapping, orgs, registry
from cct.errors import CctError


def test_add_fleet_creates_org_and_preserves_hidden(iso):
    p = orgs.path(iso.cfg)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8") as fh:
        json.dump(
            {
                "v": 1,
                "orgs": [
                    {"org": "Web-App", "mission": "existing", "fleets": ["old", "shared"]},
                    {"org": "Other", "mission": "", "fleets": ["shared"]},
                ],
                "hidden": {"fleets": ["secret"], "agent_prefixes": ["old-agent"]},
            },
            fh,
        )
    assert orgs.add_fleet(iso.cfg, "Web-App", "new-fleet")
    assert not orgs.add_fleet(iso.cfg, "Web-App", "new-fleet")
    assert not orgs.add_fleet(iso.cfg, "Web-App", "shared")
    assert orgs.add_fleet(iso.cfg, "New Org", "another-fleet")
    saved = json.load(open(p, encoding="utf-8"))
    assert saved["orgs"][0]["fleets"] == ["old", "shared", "new-fleet"]
    assert saved["orgs"][2] == {"org": "New Org", "mission": "", "fleets": ["another-fleet"]}
    assert saved["hidden"] == {"fleets": ["secret"], "agent_prefixes": ["old-agent"]}


def test_add_fleet_refuses_invalid_or_conflicting_data(iso):
    p = orgs.path(iso.cfg)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with pytest.raises(CctError, match="invalid org name 'bad/org'"):
        orgs.add_fleet(iso.cfg, "Bad/Org", "fleet")
    with pytest.raises(CctError, match="invalid fleet name 'bad/fleet'"):
        orgs.add_fleet(iso.cfg, "Org", "bad/fleet")
    with open(p, "w", encoding="utf-8") as fh:
        json.dump({"v": 1, "orgs": [{"org": "A", "fleets": ["taken"]}]}, fh)
    with pytest.raises(CctError, match="already belongs"):
        orgs.add_fleet(iso.cfg, "B", "taken")
    with open(p, "w", encoding="utf-8") as fh:
        fh.write("{")
    with pytest.raises(CctError, match="unreadable or malformed"):
        orgs.add_fleet(iso.cfg, "Org", "fleet")
    with open(p, "w", encoding="utf-8") as fh:
        json.dump({"v": 2, "orgs": []}, fh)
    with pytest.raises(CctError, match="refusing malformed"):
        orgs.add_fleet(iso.cfg, "Org", "fleet")
    with open(p, "w", encoding="utf-8") as fh:
        json.dump({"v": 1, "orgs": [{"org": "A", "fleets": "bad"}]}, fh)
    with pytest.raises(CctError, match="malformed fleets"):
        orgs.add_fleet(iso.cfg, "A", "fleet")


def test_add_fleet_refuses_malformed_org_rows(iso):
    p = orgs.path(iso.cfg)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8") as fh:
        json.dump({"v": 1, "orgs": ["bad"]}, fh)
    with pytest.raises(CctError, match="malformed org entry"):
        orgs.add_fleet(iso.cfg, "A", "fleet")


def test_cli_add_fleet_and_register_org(iso):
    assert iso.run("org", check=1).returncode == 1
    added = iso.run("org", "add-fleet", "Team", "unit-fleet", check=0)
    assert "added to Team" in added.stdout
    assert "already in Team" in iso.run("org", "add-fleet", "Team", "unit-fleet", check=0).stdout

    name = iso.name("org-register")
    iso.write_mapping(name, uuid="", engine="codex", fleet="register-fleet", cwd="/w")
    result = iso.run(
        "register",
        "--name",
        name,
        "--project",
        "org-project",
        "--fleet",
        "register-fleet",
        "--org",
        "Team",
        check=0,
    )
    assert result.returncode == 0
    with open(os.path.join(iso.cfg.cct_dir, "orgs.json"), encoding="utf-8") as fh:
        saved = json.load(fh)
    assert "register-fleet" in next(row for row in saved["orgs"] if row["org"] == "Team")["fleets"]

    no_fleet = iso.name("org-no-fleet")
    iso.write_mapping(no_fleet, uuid="", engine="codex", cwd="/w")
    assert (
        iso.run(
            "register", "--name", no_fleet, "--project", "org-project", "--org", "Team", check=1
        ).returncode
        == 1
    )


def test_register_org_conflict_writes_no_roster_or_mapping_membership(iso):
    p = orgs.path(iso.cfg)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8") as fh:
        json.dump({"v": 1, "orgs": [{"org": "Other", "mission": "", "fleets": ["taken"]}]}, fh)
    name = iso.name("org-conflict")
    iso.write_mapping(name, uuid="", engine="codex", cwd="/w")
    result = iso.run(
        "register",
        "--name",
        name,
        "--project",
        "org-project",
        "--fleet",
        "taken",
        "--org",
        "Team",
        check=1,
    )
    assert "already belongs" in result.stderr
    assert not (registry.load(iso.cfg, "org-project") or {}).get("agents")
    assert not mapping.load(iso.cfg, name).get("fleet")


def test_org_contract_fixture():
    import importlib.util
    import sys

    root = os.path.dirname(os.path.dirname(__file__))
    spec = importlib.util.spec_from_file_location(
        "contracts_org_check", os.path.join(root, "contracts", "check.py")
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    module.check(module.load_fixture("orgs"), "orgs")


def _seed_ff(iso, extra=()):
    p = orgs.path(iso.cfg)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    rows = [
        {"org": "Salt&Pepper", "folder": "salt-pepper", "fleets": ["old"]},
        {"org": "USER-Study", "folder": "study", "fleets": []},
        *extra,
    ]
    with open(p, "w", encoding="utf-8") as fh:
        json.dump({"v": 1, "orgs": rows}, fh)


def test_org_resolve_accepts_exact_name_folder_slug_and_any_case(iso):
    _seed_ff(iso)
    cfg = iso.cfg
    for spelling in ("Salt&Pepper", "salt&pepper", "SALT&PEPPER", "salt-pepper"):
        assert orgs.resolve_org(cfg, spelling) == "Salt&Pepper", spelling
    assert orgs.resolve_org(cfg, "study") == "USER-Study"  # the folder, which is not the slug
    assert orgs.resolve_org(cfg, "user-study") == "USER-Study"
    assert orgs.resolve_org(cfg, "nobody") is None and orgs.resolve_org(cfg, "  ") is None


def test_org_resolve_is_none_when_ambiguous_or_unreadable(iso):
    _seed_ff(iso, extra=[{"org": "Salt Pepper", "fleets": []}])  # slug = the other's folder
    assert orgs.resolve_org(iso.cfg, "salt-pepper") is None
    with open(orgs.path(iso.cfg), "w", encoding="utf-8") as fh:
        fh.write("not json")
    assert orgs.resolve_org(iso.cfg, "Salt&Pepper") is None


def test_cli_org_add_fleet_and_show_take_any_spelling_of_an_org(iso):
    _seed_ff(iso)
    for i, spelling in enumerate(("Salt&Pepper", "salt-pepper", "SALT&pepper")):
        r = iso.run("org", "add-fleet", spelling, f"new-fleet-{i}", check=0)
        assert r.returncode == 0, (spelling, r.stderr)
        assert f"new-fleet-{i} added to Salt&Pepper" in r.stdout
    again = iso.run("org", "add-fleet", "salt-pepper", "new-fleet-0", check=0)
    assert "already in Salt&Pepper" in again.stdout
    assert "no org" not in again.stderr
    for spelling in ("salt-pepper", "Salt&Pepper", "salt&PEPPER"):
        shown = iso.run("org", "show", spelling, check=0)
        assert shown.returncode == 0 and "new-fleet-2" in shown.stdout, spelling
    assert iso.run("org", "show", "nope", check=1).returncode == 1


def test_org_add_works_without_the_db_and_keeps_the_rest_of_the_file(iso):
    """#70: `cct org add` creates an org in orgs.json while the orgs store is off."""
    p = orgs.path(iso.cfg)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8") as fh:
        json.dump({"v": 1, "orgs": [], "hidden": {"fleets": ["secret"]}}, fh)
    made = iso.run("org", "add", "New Org", "--mission", " ship it ", check=0)
    assert made.returncode == 0 and "New Org created" in made.stdout
    again = iso.run("org", "add", "new org", check=0)
    assert again.returncode == 0 and "already exists" in again.stdout
    saved = json.load(open(p, encoding="utf-8"))
    assert saved["orgs"] == [{"org": "New Org", "mission": "ship it", "fleets": []}]
    assert saved["hidden"] == {"fleets": ["secret"]}  # untouched
    assert orgs.add_fleet(iso.cfg, "New Org", "f1")  # and the org is usable at once
    # no registry yet: the file is created
    os.unlink(p)
    assert orgs.add_org_file(iso.cfg, "Fresh")
    assert json.load(open(p, encoding="utf-8"))["orgs"][0]["org"] == "Fresh"


def test_org_add_refusals_without_the_db(iso):
    assert iso.run("org", "add", check=1).returncode == 1  # no name
    queued = iso.run("org", "add", "Q", "--queue", check=1)
    assert queued.returncode == 1 and "needs the DB" in queued.stderr
    with pytest.raises(CctError, match="invalid org name 'bad/name'"):
        orgs.add_org_file(iso.cfg, "bad/name")
    assert not os.path.exists(orgs.path(iso.cfg))  # a refusal writes nothing
