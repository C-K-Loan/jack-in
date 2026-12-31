"""The `research` role profile: the name rule, the shipped doc, a site's own guide."""

from __future__ import annotations

import io
import json

import pytest

from cct import lifecycle, mcp, roles
from cct.config import Config
from cct.resolve import Resolution, SpawnArgs


def _cfg(tmp_path, user=None):
    cct_dir = tmp_path / ".cct"
    cct_dir.mkdir()
    if user is not None:
        (cct_dir / "roles.json").write_text(json.dumps(user))
    return Config.from_env({"HOME": str(tmp_path), "CCT_DIR": str(cct_dir)})


@pytest.mark.parametrize(
    ("name", "role"),
    [
        ("researcher", "research"),
        ("Researcher", "research"),
        ("gpu-research", "research"),
        ("research-gpu", "research"),
        ("scout", "research"),
        ("repo-scout", "research"),
        ("research", "dev"),
        ("my-researcher", "dev"),
        ("researcher-2", "dev"),
        ("scout-repo", "dev"),
        ("boyscout", "dev"),
        ("researching-x", "dev"),
        ("master", "dev"),
        ("demo-master", "master"),
        ("research-master", "master"),
        ("research-manager", "master"),
        ("research-co-manager", "master"),
        ("research-lead", "master"),
    ],
)
def test_res_01_the_name_picks_the_profile(name, role):
    assert roles.name_role(name) == role


def _spawn(cfg, name, **kw):
    sa = SpawnArgs(**kw)
    lifecycle._apply_role(cfg, name, sa, Resolution(name=name, mode="fresh", cwd="/"))
    return sa


def test_res_02_default_master_explicit_and_throwaway(tmp_path):
    cfg = _cfg(tmp_path)
    doc = roles.DEFAULTS["research"][-1]
    got = _spawn(cfg, "gpu-research", brief="task")
    assert "your role: research" in got.brief and doc in got.brief and got.brief.endswith("task")
    assert got.tags == []  # a default is never tagged
    assert "your role: master" in _spawn(cfg, "research-master").brief
    explicit = _spawn(cfg, "gpu-research", role="dev")
    assert "your role: dev" in explicit.brief and doc not in explicit.brief
    assert doc in _spawn(cfg, "plain-worker", role="research").brief
    assert _spawn(cfg, "gpu-research", bench=True).brief == ""


def test_res_03_the_shipped_doc_is_neutral_and_optional_about_the_guide(tmp_path):
    with open(roles.DEFAULTS["research"][-1], encoding="utf-8") as fh:
        text = fh.read()
    assert "if it fails, say so and go on. If it names none, skip this step." in text
    assert "~/" not in text and "/home/" not in text and "@" not in text
    assert roles.profiles(_cfg(tmp_path))["research"] == roles.DEFAULTS["research"]
    spawn = next(t for t in mcp.TOOLS if t["name"] == "spawn")
    assert "research" in spawn["inputSchema"]["properties"]["role"]["enum"]


def test_res_04_no_key_no_guide_line(tmp_path):
    cfg = _cfg(tmp_path)
    assert "Research guide command" not in _spawn(cfg, "gpu-research").brief


@pytest.mark.parametrize("docs", [True, False])
def test_res_06_the_key_names_the_guide_for_research_only(tmp_path, docs):
    cfg = _cfg(tmp_path, None if docs else {"research": []})
    (tmp_path / ".cct" / "config").write_text('CCT_RESEARCH_GUIDE_CMD="my-guide --all"\n')
    cfg = Config.from_env(dict(cfg.env))  # read from the profile file, as a host sets it
    got = _spawn(cfg, "gpu-research", brief="task").brief
    assert "if it fails, say so): my-guide --all" in got and got.endswith("task")
    assert ("your role: research" in got) is docs
    assert "my-guide" not in _spawn(cfg, "plain-worker").brief


def test_res_07_a_site_adds_docs_through_roles_json(tmp_path):
    more = tmp_path / "more.md"
    more.write_text("x")
    cfg = _cfg(tmp_path, {"research": [roles.DEFAULTS["research"][-1], str(more)]})
    assert str(more) in _spawn(cfg, "gpu-research").brief
    out = io.StringIO()
    roles.show(cfg, out)
    assert str(more) in out.getvalue() and "'research' by name" in out.getvalue()


def test_res_05_a_site_dev_list_applies_to_research(tmp_path):
    p = roles.profiles(_cfg(tmp_path, {"dev": ["~/site.md"]}))
    assert p["research"] == ["~/site.md", roles.DEFAULTS["research"][-1]]
