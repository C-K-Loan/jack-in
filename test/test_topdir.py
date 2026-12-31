"""NOORG-CWD: cct refuses a --cwd at ~/Agent/<name> when <name> is not an org folder."""

import json
import os

import pytest

from cct import branch as branch_mod
from cct import cli
from cct import orgs as orgs_mod
from cct.errors import CctError
from cct.resolve import SpawnArgs, _fresh_cwd


@pytest.fixture(autouse=True)
def _enforce(iso):
    """The sandbox sets the host override; these tests exercise the real rule."""
    iso.env.pop("CCT_ALLOW_TOPDIR", None)


def _mk(root, *parts):
    p = os.path.join(root, *parts)
    os.makedirs(p, exist_ok=True)
    return p


def test_topdir_refused_with_org_hint(iso):
    cfg = iso.cfg
    p = _mk(cfg.agent_root, "scratchproj")
    with pytest.raises(CctError) as e:
        _fresh_cwd(cfg, None, SpawnArgs(cwd=p), "")
    assert "scratchproj" in str(e.value) and f"{cfg.agent_root}/<org>/<project>" in str(e.value)
    assert "--allow-topdir" in str(e.value)
    # a deeper path under the same non-org is refused too
    with pytest.raises(CctError, match="'scratchproj' is not an org folder"):
        _fresh_cwd(cfg, None, SpawnArgs(cwd=_mk(cfg.agent_root, "scratchproj", "sub")), "")


def test_org_paths_and_outside_paths_allowed(iso, old_names, tmp_path):
    cfg = iso.cfg
    # an org known only by its fleet roster file
    org = _mk(cfg.agent_root, "rosterorg")
    with open(os.path.join(org, "cct-agents.json"), "w") as f:
        json.dump({}, f)
    proj = _mk(org, "p")
    assert _fresh_cwd(cfg, None, SpawnArgs(cwd=proj), "") == proj
    older = _mk(cfg.agent_root, "gorg")
    open(os.path.join(older, old_names["roster_files"][0]), "w").close()
    assert _fresh_cwd(cfg, None, SpawnArgs(cwd=older), "") == older
    # a registered org folder, no roster file
    reg = _mk(cfg.agent_root, "regorg", "q")
    orgs_mod.folders.cache_clear() if hasattr(orgs_mod.folders, "cache_clear") else None
    orig = orgs_mod.folders
    orgs_mod.folders = lambda c: frozenset({"regorg"})
    try:
        assert _fresh_cwd(cfg, None, SpawnArgs(cwd=reg), "") == reg
    finally:
        orgs_mod.folders = orig
    # outside the agent root: unchanged
    out = str(tmp_path)
    assert _fresh_cwd(cfg, None, SpawnArgs(cwd=out), "") == out
    # the root itself is left to the existing root logic
    assert _fresh_cwd(cfg, None, SpawnArgs(cwd=cfg.agent_root), "") == cfg.agent_root


def test_compat_symlink_into_org_allowed(iso):
    cfg = iso.cfg
    org = _mk(cfg.agent_root, "linkorg")
    open(os.path.join(org, "cct-agents.json"), "w").write("{}")
    real = _mk(org, "proj")
    os.symlink(real, os.path.join(cfg.agent_root, "proj"))
    assert _fresh_cwd(cfg, None, SpawnArgs(cwd=os.path.join(cfg.agent_root, "proj")), "")


def test_env_override_allows_topdir(iso):
    p = _mk(iso.cfg.agent_root, "envtop")
    iso.env["CCT_ALLOW_TOPDIR"] = "1"
    assert _fresh_cwd(iso.cfg, None, SpawnArgs(cwd=p), "") == p


def test_override_flag_allows_topdir(iso):
    cfg = iso.cfg
    p = _mk(cfg.agent_root, "humanonly")
    sa = cli.parse_spawn_args(["x", "--cwd", p, "--allow-topdir"])
    assert sa.allow_topdir
    assert _fresh_cwd(cfg, None, sa, "") == p
    assert not cli.parse_spawn_args(["x", "--cwd", p]).allow_topdir


def test_branch_cwd_refuses_and_override(iso):
    cfg = iso.cfg
    p = _mk(cfg.agent_root, "branchtop")
    with pytest.raises(CctError, match="'branchtop' is not an org folder"):
        branch_mod._branch_cwd(cfg, {}, p)
    assert branch_mod._branch_cwd(cfg, {}, p, "", True) == p
