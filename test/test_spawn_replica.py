"""P2 spawn: an explicit --cwd needs no fleet folder; a replica pulls before unknown fleet.

The primary is a second sandbox behind `test_db`'s fake ssh; no real host or database is touched.
"""

import os
from types import SimpleNamespace

import pytest
from test_db import PRIMARY_HOST, _fake_ssh, _hops, _lcfg, _op, _replica_from, _seed

from cct import containerrunner, db, fleetreq, lifecycle, orgs, resolve
from cct.config import Config
from cct.errors import EXIT_FAILED, EXIT_USAGE, CctError

BEHIND = "may be behind, the pull failed"


@pytest.fixture
def locked_root(iso):
    """The agent root as prod has it (chmod a-w), with one org folder made beforehand."""
    os.makedirs(os.path.join(iso.agent_root, "lateorg"))
    os.chmod(iso.agent_root, 0o555)
    yield os.path.join(iso.agent_root, "lateorg")
    os.chmod(iso.agent_root, 0o755)


def _behind(iso, *, dead=False):
    """A replica taken BEFORE the primary learned org Late (fleet `late`, folder `lateorg`)."""
    pcfg = _seed(iso, Early=["early"])
    ssh = _fake_ssh(iso, dead=(PRIMARY_HOST,) if dead else ())
    cfg, _meta = _replica_from(iso, pcfg, CCT_SSH=ssh)
    res = db.apply(
        pcfg,
        [
            _op(pcfg, "add", org="Late", mission=""),
            _op(pcfg, "add-fleet", org="Late", fleet="late"),
            _op(pcfg, "set-folder", org="Late", folder="lateorg"),
        ],
    )
    assert [r["outcome"] for r in res[:3]] == ["applied"] * 3, res
    return cfg


def test_spr_01_a_spawn_with_an_explicit_cwd_needs_no_fleet_folder(iso, locked_root):
    name = iso.name("cwd-only")
    r = iso.run(name, "--new", "--fleet", "nobody", "--cwd", locked_root, "--detach", check=0)
    assert "not pre-registered" in r.stderr
    m = iso.read_mapping(name)
    assert m["cwd"] == locked_root and m["fleet"] == "nobody"
    assert not os.path.exists(os.path.join(iso.agent_root, "nobody"))


@pytest.mark.integration
def test_spr_15_the_launch_path_keeps_going_with_cwd_and_skips_registration(
    iso, locked_root, monkeypatch, capsys
):
    monkeypatch.setattr(lifecycle, "_spawn_detached", lambda argv, env: None)
    name = iso.name("inproc")
    cfg = Config.from_env(iso.env)
    res = resolve.Resolution(name=name, mode="fresh", cwd=locked_root)
    args = resolve.SpawnArgs(detach=True, fleet="nobody", cwd=locked_root)
    lifecycle.create_session(cfg, resolve.World(cfg), res, args)
    err = capsys.readouterr().err
    assert "not pre-registered" in err and "cct: pre-registered" not in err
    assert iso.read_mapping(name)["cwd"] == locked_root


def test_spr_02_without_cwd_the_locked_root_still_refuses_the_project_dir(iso, locked_root):
    with pytest.raises(CctError, match="cannot create the project directory") as e:
        lifecycle._ensure_repo_dir(iso.cfg, "nobody", "nobody")
    assert e.value.exit_code == EXIT_FAILED and BEHIND not in str(e.value)


def test_spr_03_try_repo_dir_says_whether_the_directory_is_there(iso, locked_root, capsys):
    assert lifecycle._try_repo_dir(iso.cfg, "nobody", "nobody") is False
    assert "using --cwd" in capsys.readouterr().err
    assert lifecycle._try_repo_dir(iso.cfg, "lateorg", "nobody") is True


def test_spr_04_a_replica_pulls_and_creates_the_project_dir(iso, locked_root):
    cfg = _behind(iso)
    assert orgs.org_of_fleet(cfg, "late") is None
    assert lifecycle._ensure_repo_dir(cfg, "late", "late") == os.path.join(locked_root, "late")
    assert os.path.isdir(os.path.join(locked_root, "late")) and _hops(iso)


def test_spr_05_a_replica_that_cannot_reach_its_primary_refuses_and_says_so(iso, locked_root):
    cfg = _behind(iso, dead=True)
    with pytest.raises(CctError, match="cannot create the project directory") as e:
        lifecycle._ensure_repo_dir(cfg, "late", "late")
    assert BEHIND in str(e.value) and "cct db pull" in str(e.value)


def test_spr_06_require_fleet_pulls_before_refusing_an_unknown_fleet(iso):
    cfg = _behind(iso)
    assert fleetreq.settle(cfg, "a", "late", iso.agent_root) == "late"


def test_spr_07_require_fleet_pulls_before_refusing_an_underivable_cwd(iso):
    cfg = _behind(iso)
    cwd = os.path.join(iso.agent_root, "lateorg")
    os.makedirs(cwd)
    assert fleetreq.settle(cfg, "late-dev", "", cwd) == "late"


def test_spr_08_require_fleet_with_a_dead_primary_refuses_as_before_plus_the_note(iso):
    cfg = _behind(iso, dead=True)
    with pytest.raises(CctError, match="belongs to no org") as e:
        fleetreq.settle(cfg, "a", "late", iso.agent_root)
    assert e.value.exit_code == EXIT_USAGE and BEHIND in str(e.value)
    with pytest.raises(CctError, match="needs a fleet and an org") as e:
        fleetreq.settle(cfg, "a", "", iso.agent_root)
    assert BEHIND in str(e.value)
    with pytest.raises(CctError, match="bench sub-fleet") as e:
        fleetreq.bench_fleet(cfg, "late")
    assert BEHIND in str(e.value)


def test_spr_09_a_fleet_unknown_to_the_primary_too_refuses_without_the_note(iso):
    cfg = _behind(iso)
    with pytest.raises(CctError, match="belongs to no org") as e:
        fleetreq.settle(cfg, "a", "never-filed", iso.agent_root)
    assert BEHIND not in str(e.value)


def test_spr_10_the_container_gate_pulls_before_refusing_an_unknown_org(iso, monkeypatch):
    cfg = _behind(iso)
    monkeypatch.setattr(containerrunner, "_any_container", lambda _c: True)
    assert containerrunner.launch_org(cfg, "late") == "Late"


def test_spr_11_the_container_gate_with_a_dead_primary_stays_closed(iso, monkeypatch):
    cfg = _behind(iso, dead=True)
    monkeypatch.setattr(containerrunner, "_any_container", lambda _c: True)
    with pytest.raises(CctError, match="cannot tell which org") as e:
        containerrunner.launch_org(cfg, "late")
    assert BEHIND in str(e.value)


def test_spr_12_project_cwd_pulls_before_refusing_to_place_a_project(iso):
    cfg = _behind(iso)
    want = os.path.join(iso.agent_root, "lateorg", "proj")
    assert resolve._project_cwd(cfg, "proj", "late") == want


def test_spr_13_project_cwd_with_a_dead_primary_keeps_the_refusal_and_adds_the_note(iso):
    cfg = _behind(iso, dead=True)
    with pytest.raises(CctError, match="cannot place project") as e:
        resolve._project_cwd(cfg, "proj", "late")
    assert e.value.exit_code == EXIT_USAGE and BEHIND in str(e.value)


def test_spr_14_only_a_replica_pulls(iso):
    on_primary = _seed(iso, Early=["early"])
    assert orgs.after_pull(on_primary, lambda: None) == (None, "")
    assert orgs.after_pull(iso.cfg, lambda: None) == (None, "")  # DB off
    assert orgs.after_pull(_lcfg(iso), lambda: "known") == ("known", "")
    assert _hops(iso) == []


@pytest.mark.parametrize("folder", ["earlyorg", "lateorg", "/elsewhere"])
@pytest.mark.parametrize("dead", [False, True])
def test_spr_16_a_named_fleet_a_replica_lacks_never_takes_the_folders_org(
    iso, monkeypatch, folder, dead
):
    """rev-sec-1224 #1501: the stale replica has neither the fleet nor its `container` row."""
    cfg = _behind(iso, dead=dead)
    monkeypatch.setattr(containerrunner, "_any_container", lambda _c: False)
    monkeypatch.setattr(containerrunner, "_org_of_cwd", lambda _c, _d: "Early")
    cwd = os.path.join(iso.agent_root, folder)
    if not dead:
        assert containerrunner.launch_org(cfg, "late", cwd) == "Late"
        return
    with pytest.raises(CctError, match="cannot tell which org") as e:
        containerrunner.launch_org(cfg, "late", cwd)
    assert BEHIND in str(e.value)


def test_spr_17_a_fleet_nobody_filed_takes_no_folder_org_while_anything_is_contained(
    iso, monkeypatch
):
    cfg = _behind(iso)
    monkeypatch.setattr(containerrunner, "_org_of_cwd", lambda _c, _d: "Early")
    monkeypatch.setattr(containerrunner, "_any_container", lambda _c: True)
    with pytest.raises(CctError, match="cannot tell which org"):
        containerrunner.launch_org(cfg, "never-filed", iso.agent_root)
    monkeypatch.setattr(containerrunner, "_any_container", lambda _c: False)
    assert containerrunner.launch_org(cfg, "never-filed", iso.agent_root) == "Early"


def test_spr_18_without_a_fleet_the_folders_org_is_looked_up_again_after_a_pull(iso, monkeypatch):
    cfg = _behind(iso)
    monkeypatch.setattr(containerrunner, "_any_container", lambda _c: True)
    cwd = os.path.join(iso.agent_root, "lateorg")
    assert containerrunner.launch_org(cfg, "", cwd) == "Late"


@pytest.mark.parametrize(
    ("fleet", "cwd", "made", "registered"),
    [
        ("f", "", True, True),
        ("f", "/w", True, True),
        ("f", "/w", False, False),
        ("", "", True, False),
    ],
)
def test_spr_19_the_launch_makes_the_project_dir_and_registers_only_when_it_is_there(
    iso, monkeypatch, fleet, cwd, made, registered
):
    """`_launch_prepared` with every side effect faked: no tmux, so it runs in every tier."""
    calls = []

    def fake(obj, attr, result=None):
        monkeypatch.setattr(obj, attr, lambda *a, **k: calls.append(attr) or result)

    fake(lifecycle, "_ensure_repo_dir")
    fake(lifecycle, "_try_repo_dir", made)
    fake(lifecycle, "_launch_pane")
    fake(lifecycle, "_spawner_uuid", "")  # who spawns: not asked of this process
    fake(lifecycle, "_preregister")
    fake(lifecycle, "_write_brief")
    fake(lifecycle, "_spawn_titler")
    fake(lifecycle.codexstart, "clear_verdict")
    fake(lifecycle.hooks, "emit")
    eng = SimpleNamespace(name="claude", override=lambda _cfg: "")
    prepared = ({}, "/w", eng, "", "", "f", "", False, False, "u", "none", [], {}, "", {}, None)
    out = lifecycle._launch_prepared(
        iso.cfg,
        None,
        resolve.Resolution(name="a", mode="fresh", cwd="/w"),
        resolve.SpawnArgs(fleet=fleet, cwd=cwd),
        prepared,
        force_title=False,
        before_pane=None,
        committed={"uuid": "u"},
    )
    assert out == {"uuid": "u"}
    assert ("_ensure_repo_dir" in calls) is bool(fleet and not cwd)
    assert ("_try_repo_dir" in calls) is bool(fleet and cwd)
    assert ("_preregister" in calls) is registered


def test_spr_20_without_a_fleet_an_unreachable_primary_leaves_the_refusal(iso, monkeypatch):
    cfg = _behind(iso, dead=True)
    monkeypatch.setattr(containerrunner, "_any_container", lambda _c: True)
    with pytest.raises(CctError, match="cannot tell which org") as e:
        containerrunner.launch_org(cfg, "", "/elsewhere")
    assert BEHIND in str(e.value)
