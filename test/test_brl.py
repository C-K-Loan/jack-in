"""BRL — the fork launches through THE ONE launch path (issue #19).

`branch()` re-implemented the tmux launch and had drifted from `create_session` by four
things: the #40 immunity `unset` (a fork could inherit a stale tmux-global token),
`CCT_SEND_ORIGIN` (descendants of a fork mis-attributed), the @fleet/@acct pills and mouse,
and the cwd pre-trust (the trust dialog could park a fork). Every launch now goes through
`lifecycle._launch_pane`, and the two steps that can refuse or write engine config run before
the fork's mapping is written, as they do for a spawn.
"""

from __future__ import annotations

import json
import os

import pytest
from conftest import wait_for
from test_auth import FAKE1, TOKEN_KEY, launch_env, put_token
from test_br import fork_launch

from cct import trust
from cct.engines import ENGINES
from cct.errors import CctError

pytestmark = pytest.mark.integration


def _spawn(iso, suffix, *args):
    name = iso.name(suffix)
    iso.run(name, "--detach", "--new", *args, check=0)
    iso.wait_ready(name)
    wait_for(lambda: "Renamed to:" in iso.pane_text(name), desc="titler")
    return name


def _branch(iso, parent, topic, *args):
    n = len(fork_launch(iso))
    iso.run_in(parent, "branch", topic, "a question?", *args, check=0)
    bname = f"{parent}-branch-{topic}"
    wait_for(lambda: len(fork_launch(iso)) > n, desc="branch launch recorded")
    assert bname in iso.live_sessions()
    return bname


def _opt(iso, name, opt):
    return iso.tmux("show-options", "-v", "-t", name, opt).stdout.strip()


def test_brl_01_a_fork_never_inherits_the_tmux_global_token(iso):
    """AUTH-12 for forks. FIX-REVERT: launch the fork without the `unset` -> the planted
    token reaches the branch -> RED."""
    parent = _spawn(iso, "brlimm")
    planted = "sk-ant-oat01-FAKE-PLANTED-FOR-A-FORK"
    assert iso.tmux("set-environment", "-g", TOKEN_KEY, planted).returncode == 0
    assert iso.tmux("set-environment", "-g", "CLAUDE_CONFIG_DIR", "/tmp/planted").returncode == 0
    _branch(iso, parent, "immune")
    env = launch_env(iso)
    assert "--resume" in iso.dummy_launches()[-1]["argv"]  # the fork's own launch
    assert TOKEN_KEY not in env, env.get(TOKEN_KEY)
    assert "CLAUDE_CONFIG_DIR" not in env
    put_token(iso, "a", FAKE1)
    _branch(iso, parent, "ours", "--new")
    assert launch_env(iso).get(TOKEN_KEY) == FAKE1  # with a token on disk, OURS, not the plant


def test_brl_02_a_fork_carries_its_own_send_origin_and_the_pills(iso):
    parent = _spawn(iso, "brlpill", "--fleet", "brlfleet")
    bname = _branch(iso, parent, "pills")
    senv = iso.tmux("show-environment", "-t", "=" + bname).stdout
    assert f"CCT_SEND_ORIGIN={bname}" in senv  # the fork's descendants attribute to the FORK
    assert launch_env(iso).get("CCT_SEND_ORIGIN") == bname
    assert _opt(iso, bname, "@fleet") == "brlfleet"  # inherited AND painted on the pane
    assert _opt(iso, bname, "mouse") == "on"
    assert _opt(iso, bname, "window-size") == "latest"
    assert iso.read_mapping(bname)["fleet"] == "brlfleet"


def test_brl_03_a_fork_into_a_new_cwd_is_pre_trusted(iso):
    """Build order H pre-trusted spawns so claude's trust dialog cannot park them; the fork
    never got it. FIX-REVERT: drop _pretrust_cwd from branch() -> no trust entry -> RED."""
    parent = _spawn(iso, "brltrust")
    other = iso.repo("brlother")
    cf = trust.config_file(iso.cfg, ENGINES["claude"], {})
    key = trust.trust_key(other)
    before = json.load(open(cf)) if os.path.isfile(cf) else {}
    assert key not in (before.get("projects") or {})
    bname = _branch(iso, parent, "moved", "--cwd", other)
    assert iso.read_mapping(bname)["cwd"] == other
    after = json.load(open(cf))
    assert after["projects"][key][trust.TRUST_KEY] is True


def test_brl_04_a_refused_auth_env_leaves_no_orphan_fork_mapping(iso, monkeypatch):
    """The auth-env resolution can REFUSE (no token and no creds for the resolved account);
    branch() resolved it AFTER the mapping write, so a refused fork left a dormant branch
    mapping with a uuid that has no live session -- the PR-07 orphan class, for forks.
    FIX-REVERT: resolve auth after upsert -> the mapping exists after the refusal -> RED."""
    from cct import branch as branch_mod
    from cct import lifecycle
    from cct.resolve import World

    parent = _spawn(iso, "brlorph")

    def refuse(cfg, eng, account):
        raise CctError("cct: no token for account 'x' and no creds", 1)

    monkeypatch.setattr(lifecycle, "_auth_env", refuse)
    with pytest.raises(CctError, match="no token for account 'x'"):
        branch_mod.branch(iso.cfg, World(iso.cfg), "orphan", "q?", parent=parent)
    bname = f"{parent}-branch-orphan"
    assert not os.path.exists(iso.mapping_path(bname))
    assert bname not in iso.live_sessions()
