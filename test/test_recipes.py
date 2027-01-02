"""The bundled starter recipes (`cct <name> --new --role <recipe>`): parse, list, spawn."""

from __future__ import annotations

import io
import json
import os

import pytest
from conftest import wait_for

from cct import mcp, roles
from cct.config import Config


def _cfg(tmp_path, user=None):
    cct_dir = tmp_path / ".cct"
    cct_dir.mkdir()
    if user is not None:
        (cct_dir / "roles.json").write_text(json.dumps(user))
    return Config.from_env({"HOME": str(tmp_path), "CCT_DIR": str(cct_dir)})


@pytest.mark.parametrize("recipe", roles.RECIPES)
def test_rcp_01_every_recipe_parses_and_is_short_and_neutral(recipe):
    path = roles.DEFAULTS[recipe][-1]
    assert os.path.basename(path) == f"{recipe}.md"
    with open(path, encoding="utf-8") as fh:
        text = fh.read()
    assert text.startswith("# Recipe: ") and "\n1. " in text and len(text) < 1200
    assert "~/" not in text and "/home/" not in text and "@" not in text


def test_rcp_02_cct_roles_lists_them(tmp_path):
    out = io.StringIO()
    roles.show(_cfg(tmp_path), out)
    for recipe in roles.RECIPES:
        assert f"{recipe}:\n" in out.getvalue() and f"{recipe}.md" in out.getvalue()
    assert "MISSING" not in out.getvalue()


def test_rcp_03_a_site_dev_list_applies_and_a_site_recipe_replaces(tmp_path):
    p = roles.profiles(_cfg(tmp_path, {"dev": ["~/site.md"], "fix-a-bug": ["~/own.md"]}))
    assert p["fix-a-bug"] == ["~/own.md"]
    assert p["review-a-pr"] == ["~/site.md", roles.DEFAULTS["review-a-pr"][-1]]


def test_rcp_04_the_mcp_spawn_tool_accepts_them():
    spawn = next(t for t in mcp.TOOLS if t["name"] == "spawn")
    assert set(roles.RECIPES) <= set(spawn["inputSchema"]["properties"]["role"]["enum"])


@pytest.mark.integration
@pytest.mark.parametrize("recipe", [*roles.RECIPES, roles.ORCHESTRATOR_ROLE])
def test_rcp_05_every_recipe_spawns_and_reaches_the_dummy_engine(iso, recipe):
    name = iso.name(recipe)
    iso.run(name, "--detach", "--new", "--role", recipe, "--brief", "the task", check=0)
    mapping = iso.read_mapping(name)
    assert f"role-{recipe}" in mapping["tags"]
    path = roles.DEFAULTS[recipe][-1]
    sid = mapping["uuid"]

    def arrived():  # the engine reads line by line: the kickoff, then the task
        got = [rec["text"] for rec in iso.dummy_received(sid)]
        return any(path in line for line in got) and "the task" in got

    wait_for(arrived, timeout=30, desc=f"the {recipe} kickoff and task at the dummy engine")
