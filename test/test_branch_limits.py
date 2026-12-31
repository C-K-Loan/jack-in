"""A fork and an account switch keep every limit of the agent they start from.

One regression per finding of the 2026-12-25 branch sweep (B1 to B15). Unit tier: a temp HOME and
CCT_DIR, a tmux that only records, made-up conversations. No agent, pane or container is started.
"""

from __future__ import annotations

import io
import json
import os
import shlex
import shutil
import stat
import time
import types

import pytest

from cct import branch as branch_mod
from cct import (
    cli,
    containerrunner,
    engines,
    hooks,
    isolation,
    lifecycle,
    mapping,
    monitor,
    orgs,
    ptyholder,
    ptyhost,
    resolve,
    runner,
    sandbox,
    settings,
    transcripts,
    ttl,
)
from cct.config import Config
from cct.errors import EXIT_BLOCKED, EXIT_FAILED, EXIT_NEEDS_LOGIN, EXIT_UNCONFIRMED, CctError
from cct.resolve import Resolution, SpawnArgs

OLD = "11111111-1111-4111-8111-111111111111"
NOW = "22222222-2222-4222-8222-222222222222"


class Tmux:
    """Records what would be started; `refuse` makes the next pane fail like tmux does."""

    def __init__(self):
        self.live, self.cmds, self.env, self.opts = set(), [], {}, {}
        self.refuse = ""
        self.screen = engines.ENGINES["claude"].ready_marker

    def has_session(self, name):
        return name in self.live

    def display(self, _name, _fmt):
        """`#{pane_start_command}`: tmux gives the whole command as one quoted word."""
        return shlex.quote(self.cmds[-1]) if self.cmds else "claude"

    def capture_pane(self, _name, scrollback=None):
        return self.screen

    def new_session_detached(self, name, _cwd, cmd, env_pass=None):
        if self.refuse:
            raise CctError(self.refuse, EXIT_FAILED)
        self.live.add(name)
        self.cmds.append(cmd)

    def respawn_pane(self, _name, cmd, cwd=""):
        self.cmds.append(cmd)

    def set_options(self, name, pairs):
        self.opts.setdefault(name, {}).update(pairs)

    def set_option(self, name, opt, val):
        self.set_options(name, [(opt, val)])

    def set_session_env(self, _name, key, val):
        self.env[key] = val


class World:
    def __init__(self, cfg):
        self.cfg, self.tmux = cfg, Tmux()

    def has_live(self, name):
        return self.tmux.has_session(name)

    def live_names(self):
        return sorted(self.tmux.live)

    def mapping(self, name):
        return mapping.load(self.cfg, name)


class Rig:
    def __init__(self, tmp_path, **env):
        home = tmp_path / "home"
        home.mkdir(exist_ok=True)
        engine = tmp_path / "bin" / "wrapped-claude"
        engine.parent.mkdir(exist_ok=True)
        engine.write_text("#!/bin/sh\n")
        engine.chmod(0o755)
        self.engine = str(engine)
        self.cfg = Config.from_env(
            {
                "HOME": str(home),
                "PATH": "/usr/bin:/bin",
                "CCT_TEST_MODE": "1",
                "CCT_DIR": str(home / ".cct"),
                "CCT_PTY_DEFAULT": "off",
                "CCT_READY_TIMEOUT": "1",
                **env,
            }
        )
        self.cfg.ensure_dirs()
        self.world = World(self.cfg)
        self.cwd = os.path.join(self.cfg.agent_root, "acme", "proj")
        os.makedirs(self.cwd)

    def agent(self, name="par", uuid=OLD, live=True, **kw):
        kw.setdefault("engine_cmd", self.engine)
        mapping.upsert(self.cfg, name, cwd=self.cwd, uuid=uuid, engine="claude", **kw)
        if live:
            self.world.tmux.live.add(name)
        return self.talk(uuid)

    def talk(self, uuid):
        """A made-up two-row conversation `uuid`; returns its path."""
        path = transcripts.transcript_path(self.cfg, self.cwd, uuid)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        rows = [
            {
                "type": "user",
                "sessionId": uuid,
                "uuid": f"r{i}",
                "cwd": self.cwd,
                "message": {"role": "user", "content": "made-up secret"},
            }
            for i in range(2)
        ]
        with open(path, "w", encoding="utf-8") as fh:
            fh.writelines(json.dumps(r) + "\n" for r in rows)
        return path

    def files(self):
        return set(
            os.listdir(os.path.dirname(transcripts.transcript_path(self.cfg, self.cwd, OLD)))
        )

    def fork(self, topic="t", **kw):
        kw.setdefault("parent", "par")
        kw.setdefault("out", io.StringIO())
        return branch_mod.branch(self.cfg, self.world, topic, "q", **kw)

    def switch(self, name="par", account="a"):
        return lifecycle.switch(self.cfg, self.world, name, account)


@pytest.fixture
def make(tmp_path, monkeypatch):
    """`make(**env)` -> a rig; the caller is a human in a shell, detached helpers are not run."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(lifecycle, "_spawn_detached", lambda *a, **k: None)
    monkeypatch.setattr(lifecycle, "_derive_spawner", lambda *a: "")
    monkeypatch.setattr(lifecycle, "self_session_id", lambda *a: ("", lifecycle.SELF_RESOLVED))
    return lambda **env: Rig(tmp_path, **env)


@pytest.fixture
def rig(make):
    return make()


def _account_b(rig, monkeypatch):
    """Account b exists; the made-up token store never refuses."""
    home = engines.ENGINES["claude"].account_dir(rig.cfg, "b")
    os.makedirs(home)
    creds = os.path.join(home, engines.ENGINES["claude"].creds_file)
    with open(creds, "w", encoding="utf-8") as fh:
        fh.write("{}")
    monkeypatch.setattr(lifecycle, "_auth_env", lambda *a: {})


# ── B1: an in-place switch runs the command a launch runs ─────────────────────
def test_bl_01_switch_keeps_the_org_sandbox_the_cgroup_scope_and_the_exit_record(make, monkeypatch):
    rig = make(CCT_CGROUP="on")
    orgs.add_org_file(rig.cfg, "acme")
    settings.set_value(rig.cfg, "org", "acme", "sandbox", {"mode": "on"})
    monkeypatch.setattr(sandbox, "probe", lambda *a, **k: {"ok": True})
    scope = types.SimpleNamespace(
        prepare=lambda *a: None, wrap=lambda argv, *a: ["made-up-scope", *argv]
    )
    monkeypatch.setattr(runner, "get_runner", lambda cfg: scope)
    rig.agent()
    assert rig.switch() == 0
    (cmd,) = rig.world.tmux.cmds
    assert "made-up-scope" in cmd and "--settings" in cmd and "_exit-wrap" in cmd
    assert rig.engine in cmd  # the recorded launch command, not the one this shell resolves


def test_bl_02_switch_refuses_a_sandbox_this_host_cannot_run_and_touches_nothing(rig, monkeypatch):
    orgs.add_org_file(rig.cfg, "acme")
    settings.set_value(rig.cfg, "org", "acme", "sandbox", {"mode": "on"})
    monkeypatch.setattr(sandbox, "probe", lambda *a, **k: {"ok": False, "reason": "no bwrap"})
    rig.agent(account="b")
    before = mapping.load(rig.cfg, "par")
    with pytest.raises(CctError, match="Not spawning an agent that would run unconfined"):
        rig.switch()
    assert rig.world.tmux.cmds == [] and rig.world.tmux.env == {}
    assert mapping.load(rig.cfg, "par") == before


def test_bl_03_a_recorded_engine_command_that_is_gone_refuses(rig):
    rig.agent(engine_cmd="/made-up/gone-claude --flag")
    with pytest.raises(CctError, match="cct switch: the recorded engine command"):
        rig.switch()
    with pytest.raises(CctError, match="cct branch: the recorded engine command"):
        rig.fork()
    assert rig.world.tmux.cmds == []
    for unreadable in ("  ", "claude 'half"):
        mapping.set_fields(rig.cfg, "par", engine_cmd=unreadable)
        with pytest.raises(CctError, match="cannot be run"):
            rig.switch()


# ── B2: the file the conversation is on now ───────────────────────────────────
def test_bl_04_switch_resumes_the_file_a_rolled_conversation_is_on(rig, monkeypatch, capsys):
    rig.agent()
    monkeypatch.setattr(transcripts, "terminal_uuid", lambda c, u, **k: (NOW, 1))
    assert rig.switch() == 0
    (cmd,) = rig.world.tmux.cmds
    assert NOW in cmd and OLD not in cmd
    assert NOW in capsys.readouterr().err


def _rolled_onto_a_live_rival(rig, monkeypatch, **par):
    """`par`'s conversation has rolled to file NOW, and `rival` is live on that file."""
    rig.agent(**par)
    rig.agent("rival", uuid=NOW)
    monkeypatch.setattr(
        transcripts, "terminal_uuid", lambda c, u, **k: (NOW, 1) if u == OLD else (u, 0)
    )
    return mapping.load(rig.cfg, "par")


def test_bl_52_a_live_switch_never_opens_a_second_writer(rig, monkeypatch):
    before = _rolled_onto_a_live_rival(rig, monkeypatch)
    with pytest.raises(CctError, match="ALREADY LIVE as 'rival'"):
        rig.switch()
    assert rig.world.tmux.cmds == [] and rig.world.tmux.env == {}
    assert mapping.load(rig.cfg, "par") == before


def test_bl_53_a_dormant_switch_refuses_a_second_writer_and_keeps_the_engine(rig, monkeypatch):
    before = _rolled_onto_a_live_rival(rig, monkeypatch, live=False, pty=True)
    stopped = _kept(rig, monkeypatch)
    with pytest.raises(CctError, match="ALREADY LIVE as 'rival'"):
        rig.switch()
    assert stopped == [] and rig.world.tmux.cmds == []
    assert mapping.load(rig.cfg, "par") == before


# ── B3, B4: a refused fork leaves nothing ─────────────────────────────────────
def test_bl_05_a_fork_refused_for_its_login_copies_nothing(rig, monkeypatch):
    rig.agent()
    before, copied = rig.files(), []
    monkeypatch.setattr(transcripts, "clone_for_fork", lambda *a, **k: copied.append(a))

    def refuse(*_a):
        raise CctError("cct: account needs a login", EXIT_NEEDS_LOGIN)

    monkeypatch.setattr(lifecycle, "_auth_env", refuse)
    with pytest.raises(CctError, match="needs a login"):
        rig.fork()
    assert copied == [] and rig.files() == before
    assert mapping.load(rig.cfg, "par-branch-t") is None


def test_bl_06_a_fork_refused_at_launch_removes_its_copy_and_frees_its_name(rig):
    parent = rig.agent()
    before = rig.files()
    rig.world.tmux.refuse = "tmux: no server"
    with pytest.raises(CctError, match="no server"):
        rig.fork()
    assert rig.files() == before and os.path.getsize(parent) > 0  # never the parent's
    assert mapping.load(rig.cfg, "par-branch-t") is None
    assert mapping.load(rig.cfg, "par")["uuid"] == OLD
    rig.world.tmux.refuse = ""
    assert rig.fork() == 0  # the retry is not told "already exists"
    assert mapping.load(rig.cfg, "par-branch-t")["is_branch"] is True


def test_bl_07_a_failed_mapping_write_leaves_no_copy_and_another_agents_record_alone(
    rig, monkeypatch
):
    rig.agent()
    before = rig.files()

    def taken(cfg, name, **_kw):
        real(cfg, name, cwd=rig.cwd, uuid=NOW, engine="claude")  # a rival got the name first
        raise CctError("cct: name taken", EXIT_FAILED)

    real = mapping.upsert
    monkeypatch.setattr(mapping, "upsert", taken)
    with pytest.raises(CctError, match="name taken"):
        rig.fork()
    assert rig.files() == before
    assert mapping.load(rig.cfg, "par-branch-t")["uuid"] == NOW


def test_bl_08_a_failure_after_the_pane_is_up_keeps_the_running_forks_files(rig, monkeypatch):
    rig.agent()
    before = rig.files()

    def options(*_a):
        raise CctError("cct: tmux option", EXIT_FAILED)

    monkeypatch.setattr(rig.world.tmux, "set_options", options)
    with pytest.raises(CctError, match="tmux option"):
        rig.fork()
    assert len(rig.files() - before) == 1 and mapping.load(rig.cfg, "par-branch-t")


def test_bl_09_a_clean_up_that_fails_says_so_and_keeps_the_refusal(rig, monkeypatch, capsys):
    rig.agent()
    rig.world.tmux.refuse = "tmux: no server"

    def locked(*_a, **_k):
        raise CctError("being spawned right now")

    monkeypatch.setattr(mapping, "archive_mapping", locked)
    with pytest.raises(CctError, match="no server"):
        rig.fork()
    assert "could not clean up the refused 'par-branch-t'" in capsys.readouterr().err


def test_bl_10_the_copy_is_private_from_its_first_byte(rig):
    rig.agent()
    old = os.umask(0o022)
    try:
        path, rows = transcripts.clone_for_fork(rig.cfg, OLD, NOW, rig.cwd)
    finally:
        os.umask(old)
    assert rows == 3 and stat.S_IMODE(os.stat(path).st_mode) == 0o600


def _cell(rig, monkeypatch, project=""):
    """The org acme runs in a (made-up) container; returns the list of boxes prepared."""
    monkeypatch.setattr(isolation, "_not_human", lambda cfg: "")
    orgs.add_org_file(rig.cfg, "acme")
    assert containerrunner.command(rig.cfg, "set-runner", ["acme", "container"], "", False) == 0
    monkeypatch.setattr(isolation, "project_dir", lambda *a: project)
    boxes = []
    box = containerrunner.ContainerRunner
    monkeypatch.setattr(box, "prepare", lambda self, org, fleet: boxes.append(org))
    monkeypatch.setattr(box, "keep_history", lambda self, org, fleet: None)
    monkeypatch.setattr(box, "wrap", lambda self, argv, *a: ["made-up-box", *argv])
    return boxes


def test_bl_11_a_cwd_outside_the_cell_refuses_before_anything_is_written(make, monkeypatch):
    rig = make(CCT_RUNNER_CONTAINER="on")
    _cell(rig, monkeypatch, project=os.path.join(rig.cfg.agent_root, "acme", "elsewhere"))
    rig.agent()
    before = rig.files()
    with pytest.raises(CctError, match="may only work inside its project folder"):
        rig.fork()
    assert rig.files() == before and mapping.load(rig.cfg, "par-branch-t") is None


# ── B12, B13: containers ──────────────────────────────────────────────────────
def test_bl_12_a_fork_of_a_cell_agent_starts_in_the_cell(make, monkeypatch):
    rig = make(CCT_RUNNER_CONTAINER="on")
    boxes = _cell(rig, monkeypatch)
    rig.agent()
    assert rig.fork() == 0
    assert boxes and set(boxes) == {"acme"} and "made-up-box" in rig.world.tmux.cmds[0]


def test_bl_13_a_fork_across_a_cell_wall_is_refused(make, monkeypatch, tmp_path):
    rig = make(CCT_RUNNER_CONTAINER="on")
    _cell(rig, monkeypatch)
    orgs.add_org_file(rig.cfg, "plain")
    rig.agent()
    outside = os.path.join(rig.cfg.agent_root, "plain", "proj")
    os.makedirs(outside)
    with pytest.raises(CctError, match="not in the same container cell"):
        rig.fork(cwd=outside)
    assert rig.world.tmux.cmds == [] and mapping.load(rig.cfg, "par-branch-t") is None


# ── B6, B7: who owns whom ─────────────────────────────────────────────────────
def test_bl_14_a_fork_belongs_to_the_agent_that_asked_for_it(rig, monkeypatch):
    from cct import children

    rig.agent("expert")
    rig.agent("manager", uuid=NOW)
    monkeypatch.setattr(lifecycle, "_derive_spawner", lambda *a: "manager")
    assert rig.fork(parent="expert", as_name="helper", force_new=True) == 0
    assert children.parent_of(rig.cfg, "helper") == "manager"
    assert [k["name"] for k in children.children_of(rig.cfg, "manager")] == ["helper"]
    assert children.children_of(rig.cfg, "expert") == []
    got = mapping.load(rig.cfg, "helper")
    assert got["parent_cct_uuid"] == mapping.load(rig.cfg, "expert")["cct_uuid"]  # forked FROM


def _launch(rig, name, mode, uuid):
    rig.world.tmux.live.discard(name)
    res = Resolution(name=name, mode=mode, uuid=uuid, cwd=rig.cwd)
    lifecycle.prepare_session(rig.cfg, rig.world, res, SpawnArgs(detach=True, force_new=True))()
    return mapping.load(rig.cfg, name)


def test_bl_15_a_fresh_conversation_has_its_own_spawner_and_no_fork_lineage(rig, monkeypatch):
    rig.agent("boss-a")
    rig.agent("boss-b", uuid=NOW)
    ids = {n: mapping.load(rig.cfg, n)["cct_uuid"] for n in ("boss-a", "boss-b")}
    who = ["boss-a"]
    monkeypatch.setattr(lifecycle, "_derive_spawner", lambda *a: who[0])
    assert rig.fork(parent="boss-b", as_name="w", force_new=True) == 0
    forked = mapping.load(rig.cfg, "w")
    assert forked["is_branch"] and forked["spawned_by"] == ids["boss-a"]
    who[0] = "boss-b"
    kept = _launch(rig, "w", "resume", forked["uuid"])  # a wake by somebody else changes nothing
    assert kept["is_branch"] and kept["spawned_by"] == ids["boss-a"]
    kept = _launch(rig, "w", "fresh", forked["uuid"])  # completing a half-made spawn: same agent
    assert kept["is_branch"] and kept["spawned_by"] == ids["boss-a"]
    fresh = _launch(rig, "w", "fresh", "")
    assert fresh["spawned_by"] == ids["boss-b"] and fresh["uuid"] != forked["uuid"]
    assert not fresh.get("is_branch") and not fresh.get("forked_from")
    assert not fresh.get("parent_cct_uuid")
    who[0] = ""  # a human's --new
    assert not _launch(rig, "w", "fresh", "").get("spawned_by")


# ── B8: model, tools and launch command ───────────────────────────────────────
def test_bl_16_a_fork_inherits_model_tools_and_launch_command(rig):
    rig.agent(model="opus", mcp=True)
    assert rig.fork() == 0
    (cmd,) = rig.world.tmux.cmds
    assert "--model opus" in cmd and "--mcp-config" in cmd and rig.engine in cmd
    got = mapping.load(rig.cfg, "par-branch-t")
    assert (got["model"], got["mcp"], got["engine_cmd"]) == ("opus", True, rig.engine)
    assert rig.world.tmux.opts["par-branch-t"]["@model"] == "opus"


def test_bl_32_a_fork_starts_in_the_permission_mode_a_spawn_would(rig, monkeypatch):
    rig.agent()
    monkeypatch.setattr(lifecycle, "yolo_forever", lambda cfg: True)
    assert rig.fork() == 0
    flags = engines.ENGINES["claude"].yolo_flags
    assert flags and all(f in rig.world.tmux.cmds[0] for f in flags)


def test_bl_33_the_world_asks_tmux_whether_a_pane_is_dead(rig, monkeypatch):
    world = resolve.World(rig.cfg)
    monkeypatch.setattr(world.tmux, "pane_dead", lambda name: name == "gone")
    assert world.pane_dead("gone") and not world.pane_dead("up")


def test_bl_17_a_parent_with_none_of_them_gives_none(rig):
    rig.agent(engine_cmd="")
    assert rig.fork() == 0
    (cmd,) = rig.world.tmux.cmds
    assert "--model" not in cmd and "--mcp-config" not in cmd and rig.engine not in cmd
    assert "mcp" not in mapping.load(rig.cfg, "par-branch-t")


# ── B9: TTL ───────────────────────────────────────────────────────────────────
def _ttl(rig, name):
    try:
        with open(ttl.record_path(rig.cfg, name), encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        return None


def test_bl_18_a_fork_does_not_outlive_a_time_boxed_parent(rig, capsys):
    rig.agent()
    ident = mapping.load(rig.cfg, "par")["cct_uuid"]
    ttl.record(rig.cfg, "par", OLD, 1800, "--ttl", ident=ident)
    assert rig.fork("probe") == 0
    rec = _ttl(rig, "par-branch-probe")
    assert rec["expires"] <= _ttl(rig, "par")["expires"] + 1
    assert rec["ident"] == mapping.load(rig.cfg, "par-branch-probe")["cct_uuid"]
    assert "fork of time-boxed par" in capsys.readouterr().err


@pytest.mark.parametrize("brake", ["off", "OFF", "0"])
def test_bl_18b_no_setting_of_the_caller_frees_a_fork_of_a_time_boxed_parent(make, brake):
    rig = make(CCT_TTL=brake)
    rig.agent()
    ident = mapping.load(rig.cfg, "par")["cct_uuid"]
    ttl.record(rig.cfg, "par", OLD, 1800, "--ttl", ident=ident)
    secs, why = ttl.for_fork(rig.cfg, "par", "probe")
    assert 1700 < secs <= 1800
    assert why == "fork of time-boxed par"
    assert rig.fork("probe") == 0
    assert _ttl(rig, "par-branch-probe")["expires"] <= _ttl(rig, "par")["expires"] + 1


def test_bl_19_only_the_part_of_the_name_the_maker_chose_is_a_test_name(make):
    rig = make()
    rig.agent("test-real-manager")  # a real agent with such a name has no TTL, nor has its fork
    ttl.record(rig.cfg, "test-real-manager-branch-help", OLD, 60, "stale")
    assert rig.fork("help", parent="test-real-manager") == 0
    assert _ttl(rig, "test-real-manager-branch-help") is None
    assert rig.fork("t", parent="test-real-manager", as_name="rig-test-9", force_new=True) == 0
    assert _ttl(rig, "rig-test-9")["why"] == "test-name"
    off = Config.from_env({**rig.cfg.env, "CCT_TTL": "off"})
    assert ttl.for_fork(off, "test-real-manager", "test") is None


def test_bl_20_a_parents_expired_or_foreign_record(rig):
    rig.agent()
    ident = mapping.load(rig.cfg, "par")["cct_uuid"]
    ttl.record(rig.cfg, "par", OLD, 5, "--ttl", now=time.time() - 60, ident=ident)
    assert ttl.for_fork(rig.cfg, "par", "x")[0] == 1.0
    ttl.record(rig.cfg, "par", OLD, 5, "--ttl", ident="somebody-else")
    assert ttl.for_fork(rig.cfg, "par", "x") is None


# ── B10: a kept engine ────────────────────────────────────────────────────────
def _kept(rig, monkeypatch, stops=True):
    """`par` is dormant with a kept engine; returns the names whose engine was stopped."""
    kept, stopped = [{"engine_pid": 7, "holder_pid": 8, "launch": "L"}], []

    def stop(_cfg, name, _ident, _orphan):
        stopped.append(name)
        if stops:
            kept.clear()

    monkeypatch.setattr(ptyholder, "orphan_record", lambda *a: kept[0] if kept else None)
    monkeypatch.setattr(lifecycle, "_stop_orphan", stop)
    return stopped


def test_bl_21_a_dormant_switch_ends_the_kept_engine_before_it_resumes(rig, monkeypatch, capsys):
    rig.agent(live=False, pty=True)
    stopped, order = _kept(rig, monkeypatch), []
    monkeypatch.setattr(lifecycle, "create_session", lambda *a: order.append(list(stopped)))
    assert rig.switch() == 0
    assert order == [["par"]] and "kept engine (pid 7)" in capsys.readouterr().err


def test_bl_22_a_kept_engine_that_does_not_stop_refuses_the_switch(rig, monkeypatch):
    rig.agent(live=False, pty=True, account="b")
    _kept(rig, monkeypatch, stops=False)
    started = []
    monkeypatch.setattr(lifecycle, "create_session", lambda *a: started.append(a))
    with pytest.raises(CctError, match="did not stop, so nothing was moved"):
        rig.switch()
    assert started == [] and mapping.load(rig.cfg, "par")["account"] == "b"


# ── B11: the dormant members of a fleet ───────────────────────────────────────
def test_bl_23_switch_fleet_moves_the_record_of_its_dormant_members(rig, monkeypatch):
    _account_b(rig, monkeypatch)
    rig.agent("asleep", live=False, fleet="f", account="a-old")
    rig.agent("there", uuid=NOW, live=False, fleet="f", account="b")
    rig.agent("other", uuid=OLD.replace("1", "3"), live=False, fleet="g", account="a-old")
    out = io.StringIO()
    assert lifecycle.switch_fleet(rig.cfg, rig.world, "f", "b", out=out) == 0
    got = {n: mapping.load(rig.cfg, n)["account"] for n in ("asleep", "there", "other")}
    assert got == {"asleep": "b", "there": "b", "other": "a-old"}
    assert "0 moved, 0 skipped, 0 failed; 1 dormant will wake on it" in out.getvalue()


def test_bl_24_switch_fleet_names_the_dormant_members_it_cannot_move(rig, monkeypatch):
    _account_b(rig, monkeypatch)
    rig.agent("par", live=False, fleet="f", account="a-old", pty=True)
    mapping.upsert(rig.cfg, "keyed", cwd=rig.cwd, uuid=NOW, engine="opencode", fleet="f")
    _kept(rig, monkeypatch)
    out = io.StringIO()
    assert lifecycle.switch_fleet(rig.cfg, rig.world, "f", "b", out=out) == 0
    assert "skip par: dormant with a kept engine" in out.getvalue()
    assert "skip keyed: dormant: cct: 'opencode' is a key-based engine" in out.getvalue()
    assert mapping.load(rig.cfg, "par")["account"] == "a-old"


# ── B15: small ones ───────────────────────────────────────────────────────────
def test_bl_25_a_switch_that_cannot_tell_who_asks_has_changed_nothing(rig, monkeypatch):
    rig.agent()
    monkeypatch.setattr(lifecycle, "self_session_id", lambda *a: ("", lifecycle.SELF_UNKNOWN))
    with pytest.raises(CctError, match="cannot determine whether"):
        rig.switch()
    assert rig.world.tmux.env == {} and rig.world.tmux.cmds == []


@pytest.mark.parametrize(
    ("state", "rc", "said"),
    [
        ("dead-pane", EXIT_FAILED, "its engine exited"),
        ("needs_login", EXIT_NEEDS_LOGIN, "needs a login"),
        ("blocked", EXIT_UNCONFIRMED, "stands at a dialog"),
        ("cooking", 0, "not at its prompt yet"),
    ],
)
def test_bl_26_switch_says_what_the_new_account_shows(make, monkeypatch, capsys, state, rc, said):
    rig = make(CCT_READY_TIMEOUT="0.01")
    rig.agent()
    rig.world.tmux.screen = "something else"
    monkeypatch.setattr(monitor, "classify", lambda *a: state)
    assert rig.switch() == rc
    assert said in capsys.readouterr().err


def test_bl_27_a_session_that_vanished_is_answered_at_once(rig):
    rig.world.tmux.screen = ""
    eng = engines.ENGINES["claude"]
    assert lifecycle._wait_ready_marker(rig.cfg, rig.world, eng, "nobody") == "dormant"


def test_bl_28_switch_fleet_counts_a_member_whose_engine_did_not_come_up_as_failed(
    rig, monkeypatch
):
    _account_b(rig, monkeypatch)
    rcs = {"m1": EXIT_NEEDS_LOGIN, "m2": EXIT_FAILED, "m3": EXIT_UNCONFIRMED}
    for i, name in enumerate(rcs):
        rig.agent(name, uuid=OLD.replace("1", str(4 + i)), fleet="f")
    monkeypatch.setattr(monitor, "classify", lambda *a: "idle")
    monkeypatch.setattr(lifecycle, "switch", lambda c, w, n, a: rcs[n])
    out = io.StringIO()
    assert lifecycle.switch_fleet(rig.cfg, rig.world, "f", "b", out=out) == 3
    assert "1 moved, 0 skipped, 2 failed" in out.getvalue()
    assert "FAIL m1: moved, but needs a login" in out.getvalue()
    assert "FAIL m2: moved, but its engine exited" in out.getvalue()


def test_bl_29_the_cli_says_a_running_turn_is_lost(rig, monkeypatch, capsys):
    rig.agent()
    monkeypatch.setattr(cli, "World", lambda cfg: rig.world)
    state = ["cooking"]
    monkeypatch.setattr(monitor, "classify", lambda *a: state[0])
    assert cli.cmd_switch(rig.cfg, ["par", "a"]) == 0
    assert "'par' is mid-turn: that turn is LOST" in capsys.readouterr().err
    assert cli.cmd_switch(rig.cfg, ["par", "a", "--dry-run"]) == 0
    assert "is mid-turn" not in capsys.readouterr().err
    state[0] = "idle"
    assert cli.cmd_switch(rig.cfg, ["par", "a"]) == 0
    monkeypatch.setattr(lifecycle, "self_session_id", lambda *a: ("par", "ok"))  # my own turn
    state[0] = "cooking"
    lifecycle.warn_mid_turn(rig.cfg, rig.world, "par")
    lifecycle.warn_mid_turn(rig.cfg, rig.world, "asleep")
    assert "mid-turn" not in capsys.readouterr().err


def test_bl_30_from_takes_a_name_as_every_other_verb_does(rig):
    rig.agent()
    assert rig.fork(parent="PAR") == 0


def test_bl_31_a_fork_is_a_spawn_to_a_plugin(rig, monkeypatch):
    seen = []
    monkeypatch.setitem(hooks._subscribers, "spawn", [lambda **ctx: seen.append(ctx)])
    rig.agent(model="opus")
    assert rig.fork() == 0
    ((name, mode, model),) = [(c["name"], c["mode"], c["model"]) for c in seen]
    assert (name, mode, model) == ("par-branch-t", "branch", "opus")


def test_bl_34_a_supervised_switch_starts_a_new_face_and_never_borrows_the_kept_engine(
    rig, monkeypatch
):
    rig.agent(pty=True)
    monkeypatch.setattr(ptyholder, "check_socket_room", lambda *a: None)
    borrowed = []
    monkeypatch.setattr(ptyholder, "orphan_record", lambda *a: {"launch": "L"})
    monkeypatch.setattr(ptyhost, "wrap_reattach", lambda *a: borrowed.append(a) or [])
    assert rig.switch() == 0
    (cmd,) = rig.world.tmux.cmds
    assert "pty-host" in cmd and rig.engine in cmd and borrowed == []


def test_bl_35_a_dormant_switch_with_no_kept_engine_just_resumes(rig, monkeypatch):
    rig.agent(live=False)
    started = []
    monkeypatch.setattr(lifecycle, "create_session", lambda c, w, res, sa: started.append(res.uuid))
    assert rig.switch() == 0 and started == [OLD]


def test_bl_36_a_fork_runs_on_and_shows_its_parents_account(rig, monkeypatch):
    _account_b(rig, monkeypatch)
    rig.agent(account="b")
    assert rig.fork() == 0
    assert mapping.load(rig.cfg, "par-branch-t")["account"] == "b"
    assert rig.world.tmux.opts["par-branch-t"]["@acct"] == "b"


def test_bl_37_a_revive_starts_the_recorded_command(rig):
    rig.agent(live=False, pty=False, engine_cmd="")
    res = Resolution(name="par", mode="resume", uuid=OLD, cwd=rig.cwd)
    sa = SpawnArgs(detach=True, engine_cmd=rig.engine)
    lifecycle.prepare_session(rig.cfg, rig.world, res, sa)()
    assert rig.engine in rig.world.tmux.cmds[0]


# ── the review of #1597 (rev-sec-1223) ────────────────────────────────────────
def test_bl_38_a_fork_does_not_leave_its_parents_sandbox_with_cwd(rig, monkeypatch):
    monkeypatch.setattr(sandbox, "probe", lambda *a, **k: {"ok": True})
    for org in ("acme", "plain"):
        orgs.add_org_file(rig.cfg, org)
    settings.set_value(rig.cfg, "org", "acme", "sandbox", {"mode": "on"})
    rig.agent()  # no fleet: its org, and so its sandbox, is that of the folder it works in
    outside = os.path.join(rig.cfg.agent_root, "plain", "proj")
    inside = os.path.join(rig.cfg.agent_root, "acme", "other")
    os.makedirs(outside)
    os.makedirs(inside)
    before = rig.files()
    with pytest.raises(CctError, match="would leave it: it is off there"):
        rig.fork(cwd=outside)
    assert rig.world.tmux.cmds == [] and rig.files() == before
    assert mapping.load(rig.cfg, "par-branch-t") is None
    assert rig.fork(cwd=inside) == 0
    assert "--settings" in rig.world.tmux.cmds[0]


@pytest.mark.parametrize(
    ("was", "now", "why"),
    [
        ({}, {}, ""),
        ({"mode": "off", "net": ["a"]}, {"mode": "off"}, ""),
        ({"mode": "on"}, {"mode": "on"}, ""),
        ({"mode": "on"}, {"mode": "on", "net": ["a"], "deny_read": ["~/x"]}, ""),
        ({"mode": "on"}, {}, "it is off there"),
        ({"mode": "on"}, {"mode": "on", "allow_write": ["/x"]}, "(allow_write)"),
        ({"mode": "on"}, {"mode": "on", "exclude": ["git *"]}, "(exclude)"),
        ({"mode": "on", "net": ["a"]}, {"mode": "on"}, "(net)"),
        ({"mode": "on", "net": ["a"]}, {"mode": "on", "net": ["a", "b"]}, "(net)"),
        ({"mode": "on", "net": ["a", "b"]}, {"mode": "on", "net": ["a"]}, ""),
        ({"mode": "on", "deny_read": ["~/x"]}, {"mode": "on"}, "(deny_read)"),
    ],
)
def test_bl_39_which_sandbox_is_looser(was, now, why):
    got = sandbox.looser(was, now)
    assert got.endswith(why) and bool(got) == bool(why)


@pytest.mark.parametrize("dry", [False, True])
def test_bl_40_a_dormant_switch_that_is_refused_stops_nothing(rig, monkeypatch, dry):
    orgs.add_org_file(rig.cfg, "acme")
    settings.set_value(rig.cfg, "org", "acme", "sandbox", {"mode": "on"})
    monkeypatch.setattr(sandbox, "probe", lambda *a, **k: {"ok": False, "reason": "no bwrap"})
    rig.agent(live=False, pty=True, account="b")
    before, stopped = mapping.load(rig.cfg, "par"), _kept(rig, monkeypatch)
    with pytest.raises(CctError, match="Not spawning an agent that would run unconfined"):
        lifecycle.switch(rig.cfg, rig.world, "par", "a", dry_run=dry)
    assert stopped == [] and rig.world.tmux.cmds == []
    assert mapping.load(rig.cfg, "par") == before


def test_bl_41_a_dry_run_does_not_start_the_cells_container(make, monkeypatch):
    rig = make(CCT_RUNNER_CONTAINER="on")
    boxes = _cell(rig, monkeypatch)
    rig.agent(live=False, pty=False)
    assert lifecycle.switch(rig.cfg, rig.world, "par", "a", dry_run=True) == 0
    assert boxes == []
    assert rig.switch() == 0
    assert boxes


def test_bl_42_the_loser_of_a_race_for_one_name_leaves_no_copy(rig, monkeypatch):
    rig.agent()
    before = rig.files()
    real = mapping.upsert

    def rival(cfg, name, **_kw):
        real(cfg, name, cwd=rig.cwd, uuid=NOW, engine="claude")
        rig.world.tmux.live.add(name)  # and its pane is already up
        raise CctError("cct: name taken", EXIT_FAILED)

    monkeypatch.setattr(mapping, "upsert", rival)
    with pytest.raises(CctError, match="name taken"):
        rig.fork()
    assert rig.files() == before and mapping.load(rig.cfg, "par-branch-t")["uuid"] == NOW


# ── a live switch keeps each limit, or refuses and names it ───────────────────
def _sandbox(rig, monkeypatch, mode="on"):
    orgs.add_org_file(rig.cfg, "acme")
    settings.set_value(rig.cfg, "org", "acme", "sandbox", {"mode": mode})
    monkeypatch.setattr(sandbox, "probe", lambda *a, **k: {"ok": True})


def _scope(monkeypatch):
    monkeypatch.setattr(runner.SystemdScopeRunner, "prepare", lambda *a: None)
    monkeypatch.setattr(
        runner,
        "get_runner",
        lambda c: (
            runner.SystemdScopeRunner("sd-run", c) if c.cgroup_enabled else runner.NullRunner()
        ),
    )


def _launched(rig, **kw):
    """`par`, started by the real launch path, so the pane command is the one a launch writes."""
    rig.agent(live=False, pty=False, **kw)
    _launch(rig, "par", "resume", OLD)


def _refused(rig, *named):
    before, cmds = mapping.load(rig.cfg, "par"), list(rig.world.tmux.cmds)
    env = dict(rig.world.tmux.env)
    with pytest.raises(CctError, match="Nothing was changed") as e:
        rig.switch()
    assert [w for w in ("its sandbox", "its cgroup limits") if w in str(e.value)] == list(named)
    assert mapping.load(rig.cfg, "par") == before
    assert (rig.world.tmux.cmds, rig.world.tmux.env) == (cmds, env)


def test_bl_43_a_live_switch_keeps_the_vendor_sandbox(rig, monkeypatch):
    _sandbox(rig, monkeypatch)
    _launched(rig)
    assert rig.switch() == 0
    profile = os.path.join(rig.cfg.cct_dir, "sandbox", "acme.claude.json")
    assert [f"--settings {profile}" in c for c in rig.world.tmux.cmds] == [True, True]


def test_bl_44_a_live_switch_keeps_the_cgroup_scope_and_its_slice(make, monkeypatch):
    rig = make(CCT_CGROUP="on")
    orgs.add_org_file(rig.cfg, "acme")
    _scope(monkeypatch)
    _launched(rig)
    assert rig.switch() == 0
    for cmd in rig.world.tmux.cmds:
        assert "--slice=cct-acme.slice" in cmd and "--unit=cct-a-par-" in cmd
    assert len(rig.world.tmux.cmds) == 2


def test_bl_45_a_switch_that_would_lose_the_sandbox_is_refused(rig, monkeypatch):
    _sandbox(rig, monkeypatch)
    _launched(rig)
    _sandbox(rig, monkeypatch, mode="off")
    _refused(rig, "its sandbox")


def test_bl_46_a_switch_that_would_lose_the_cgroup_limits_is_refused(make, monkeypatch):
    rig = make(CCT_CGROUP="on")
    _scope(monkeypatch)
    _launched(rig)
    rig.cfg = Config.from_env({**rig.cfg.env, "CCT_CGROUP": "off"})  # a launch would wrap nothing
    _refused(rig, "its cgroup limits")


def test_bl_47_a_supervised_engine_is_asked_itself_and_every_loss_is_named(rig, monkeypatch):
    from cct import ptyhost

    rig.agent(pty=True)  # its pane is a later face: a bare command
    profile = os.path.join(rig.cfg.cct_dir, "sandbox", "acme.claude.json")
    rec = {"engine_argv": ["claude", "--settings", profile]}
    monkeypatch.setattr(ptyhost, "read_record", lambda *a: rec)
    monkeypatch.setattr(ptyhost, "engine_pid", lambda *a: 7)
    monkeypatch.setattr(runner, "in_scope", lambda pid: pid == 7)
    _refused(rig, "its sandbox", "its cgroup limits")


def test_bl_48_what_counts_as_a_scope_and_as_a_sandbox(rig, monkeypatch, tmp_path):
    assert runner.in_scope(2**30) is False
    real, table = open, tmp_path / "cgroup"
    monkeypatch.setattr("builtins.open", lambda p, *a, **k: real(table, *a, **k))
    table.write_text("0::/user.slice/cct.slice/cct-acme.slice/cct-a-par-1f.scope\n")
    assert runner.in_scope(7) is True
    table.write_text("0::/user.slice/tmux.scope\n")
    assert runner.in_scope(7) is False
    assert sandbox.applied(rig.cfg, "codex", ["codex", "--sandbox", "workspace-write"])
    assert not sandbox.applied(rig.cfg, "codex", ["codex", "resume"])
    assert not sandbox.applied(rig.cfg, "claude", ["claude", "--settings", "/home/user/own.json"])


def _audit_rows(rig):
    with open(os.path.join(rig.cfg.cct_dir, "isolation-audit.jsonl"), encoding="utf-8") as fh:
        return [r for r in map(json.loads, fh) if r["verb"] == "switch-drop-limits"]


def test_bl_49_only_the_human_can_go_on_without_a_limit_and_it_leaves_a_row(
    rig, monkeypatch, capsys
):
    monkeypatch.setattr(cli, "World", lambda cfg: rig.world)
    monkeypatch.setattr(monitor, "classify", lambda *a: "idle")
    _sandbox(rig, monkeypatch)
    _launched(rig)
    _sandbox(rig, monkeypatch, mode="off")
    with pytest.raises(CctError, match="`cct switch par a --drop-limits`"):  # named in the refusal
        cli.cmd_switch(rig.cfg, ["par", "a"])
    monkeypatch.setattr(isolation, "_not_human", lambda cfg: "agent x")
    with pytest.raises(CctError, match="the human's call") as e:
        cli.cmd_switch(rig.cfg, ["par", "a", "--drop-limits"])
    assert e.value.exit_code == EXIT_BLOCKED and len(rig.world.tmux.cmds) == 1
    monkeypatch.setattr(isolation, "_not_human", lambda cfg: "")
    capsys.readouterr()
    assert cli.cmd_switch(rig.cfg, ["par", "a", "--drop-limits", "--dry-run"]) == 0
    assert cli.cmd_switch(rig.cfg, ["par", "a", "--drop-limits"]) == 0
    assert "goes on WITHOUT its sandbox" in capsys.readouterr().err
    assert "--settings" not in rig.world.tmux.cmds[1]
    assert [r["verdict"] for r in _audit_rows(rig)] == ["refused", "ok"]  # the dry run left none


def test_bl_50_the_flag_waives_no_whole_fleet_and_nothing_when_nothing_is_lost(rig, monkeypatch):
    with pytest.raises(CctError, match="never a whole --fleet"):
        cli.cmd_switch(rig.cfg, ["--fleet", "f", "a", "--drop-limits"])
    with pytest.raises(CctError, match="usage: cct switch --fleet"):
        cli.cmd_switch(rig.cfg, ["--fleet", "f"])
    asked = []
    monkeypatch.setattr(isolation, "_not_human", asked.append)
    rig.agent()
    assert lifecycle.switch(rig.cfg, rig.world, "par", "a", drop_limits=True) == 0
    assert asked == []


def test_bl_51_a_pane_tmux_cannot_report_is_refused_and_only_the_human_goes_on(rig, monkeypatch):
    rig.agent()
    before = mapping.load(rig.cfg, "par")
    for unreadable in ("", "claude 'half"):  # tmux gave no answer; an answer that does not parse
        monkeypatch.setattr(rig.world.tmux, "display", lambda *a, u=unreadable: u)
        with pytest.raises(CctError, match="cannot tell what runs in the pane of 'par'; refusing"):
            rig.switch()
    assert mapping.load(rig.cfg, "par") == before
    assert (rig.world.tmux.cmds, rig.world.tmux.env) == ([], {})
    monkeypatch.setattr(isolation, "_not_human", lambda cfg: "agent x")
    with pytest.raises(CctError, match="the human's call"):
        lifecycle.switch(rig.cfg, rig.world, "par", "a", drop_limits=True)
    monkeypatch.setattr(isolation, "_not_human", lambda cfg: "")
    assert lifecycle.switch(rig.cfg, rig.world, "par", "a", drop_limits=True) == 0
    assert [r["to"]["lost"] for r in _audit_rows(rig)] == [["unknown"], ["unknown"]]


@pytest.mark.parametrize("drop", [False, True])
@pytest.mark.parametrize("live", [True, False])
def test_bl_52_limits_this_host_cannot_set_refuse_a_switch_before_anything_is_written(
    make, monkeypatch, live, drop
):
    """The real runner, on a host whose systemd starts no scope: the flag waives nothing."""
    from cct import limits

    rig = make(CCT_CGROUP="on", CCT_TEST_SYSTEMD_RUN=shutil.which("false"))
    rig.agent(live=live)
    monkeypatch.setattr(isolation, "_not_human", lambda cfg: "")
    before, files = mapping.load(rig.cfg, "par"), rig.files()

    def refused(match):
        with pytest.raises(CctError, match=match):
            lifecycle.switch(rig.cfg, rig.world, "par", "a", drop_limits=drop)
        assert (mapping.load(rig.cfg, "par"), rig.files()) == (before, files)
        assert (rig.world.tmux.cmds, rig.world.tmux.env, rig.world.tmux.opts) == ([], {}, {})

    refused("started no scope: refusing to start an agent")
    # a scope would start, but its slice takes no limits
    monkeypatch.setattr(limits, "delegated_controllers", lambda *a: limits.REQUIRED)
    rig.cfg = Config.from_env(
        {
            **rig.cfg.env,
            "CCT_TEST_SYSTEMD_RUN": shutil.which("true"),
            "CCT_TEST_SYSTEMCTL": shutil.which("false"),
        }
    )
    refused("did not take the limits")
