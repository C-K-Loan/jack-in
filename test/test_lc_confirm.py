"""Lifecycle verbs never report success for something that did not happen (sweep 12-24).

B1 the launch confirm on restart, self-restart, branch and relocate; B12 a dead cell pane;
B9 rename; B10 kill; B11 a contained branch's pty flag; B13 the small items.
"""

import contextlib
import dataclasses
import io
import json
import os
import signal
import time
from types import SimpleNamespace
from unittest import mock

import pytest
from conftest import FakeWorld, _FakeTmux, wait_for

from cct import (
    branch,
    containerrunner,
    envrefresh,
    lifecycle,
    mapping,
    panegone,
    ptyhost,
    relocate,
    rename,
    resolve,
    status,
    ttl,
)
from cct.errors import CctError

_BAD = {"CCT_ENGINE_CMD_CLAUDE": "false", "CCT_TEST_REVIVE_CONFIRM_S": "2.5"}
_UUID = "33333333-3333-4333-8333-333333333333"


class _Tmux(_FakeTmux):
    """Knobs for what tmux answers: live, dead pane, and refused kill or rename."""

    def __init__(self, *, live=True, dead=False, rename_ok=True, kill_ok=True):
        self.live, self.dead, self.rename_ok, self.kill_ok = live, dead, rename_ok, kill_ok
        self.options = []

    def pane_dead(self, name):
        return self.dead

    def set_option(self, name, key, value):
        self.options.append((name, key))

    # some are asked only by the old code these tests go red on: attributes, not defs
    has_session = lambda self, _n: self.live  # noqa: E731
    capture_pane = lambda self, _n, scrollback=None: "❯ "  # noqa: E731
    set_session_env = lambda self, *_a: None  # noqa: E731
    rename_session = lambda self, _o, _n: self.rename_ok  # noqa: E731
    kill_session = lambda self, _n: self.kill_ok  # noqa: E731


class _Panes(FakeWorld):
    def pane_dead(self, name):
        return self.tmux.pane_dead(name)


def _world(cfg, name, **knobs):
    world = _Panes(cfg, live={name})
    world.tmux = _Tmux(**knobs)
    return world


def _seed(iso, suffix, **fields):
    name = iso.name(suffix)
    mapping.upsert(iso.cfg, name, cwd=iso.agent_root, uuid=_UUID, **fields)
    return name


def _bus(iso, kind):
    return [r for r in map(json.loads, iso.bus_lines()) if r.get("kind") == kind]


# ── B1 ────────────────────────────────────────────────────────────────────
def test_restart_of_a_pane_that_dies_at_launch_is_reported(iso):
    name = iso.name("lc-rst")
    iso.run(name, "--detach", "--no-pty", check=0)
    iso.wait_ready(name)
    r = iso.run("restart", name, env=_BAD)
    assert r.returncode != 0
    assert "was stopped and NOT restarted" in r.stderr
    assert "did NOT come up" in r.stderr
    assert _bus(iso, "restart-failed")
    assert not _bus(iso, "restart")


@pytest.mark.parametrize(("account", "verb"), [("", "restart"), ("b", "switch")])
def test_self_restart_of_a_pane_that_dies_at_launch_reaches_the_bus(
    iso, monkeypatch, account, verb
):
    name = _seed(iso, "lc-self", pty=False)
    monkeypatch.setattr(lifecycle.time, "sleep", lambda _s: None)
    monkeypatch.setattr(lifecycle, "_resume_res", lambda *_a: None)
    monkeypatch.setattr(lifecycle, "prepare_session", lambda *_a, **_k: lambda: {"pty": False})
    monkeypatch.setattr(lifecycle, "_kill_and_wait", lambda *_a, **_k: True)
    with pytest.raises(CctError, match=f"cct {verb}: '{name}' was stopped and NOT restarted"):
        lifecycle.relaunch(iso.cfg, FakeWorld(iso.cfg), name, account)
    assert _bus(iso, "restart-failed")


@pytest.mark.parametrize("down", [False, True])
def test_a_launch_that_raises_is_reported_by_what_is_still_running(iso, down):
    def launch():
        raise CctError("tmux new-session failed", 3)

    world = FakeWorld(iso.cfg, live=set() if down else {"x"})
    with pytest.raises(CctError, match="NOT restarted — tmux new-session failed") as e:
        lifecycle._launch_confirmed(iso.cfg, world, "x", {}, launch, "restart")
    assert ("was stopped and" in str(e.value)) is down
    assert ("'x' is DOWN: `cct x` brings it back" in str(e.value)) is down


@pytest.mark.parametrize("no_brief", [False, True])
def test_branch_of_a_pane_that_dies_at_launch_is_reported(iso, no_brief):
    parent = iso.name("lc-par")
    iso.run(parent, "--detach", "--no-pty", check=0)
    iso.wait_ready(parent)
    # a fork starts the command its parent was started with, not the caller's (#1597)
    mapping.set_fields(iso.cfg, parent, engine_cmd="false")
    args = ["branch", "topic", "--from", parent, "--no-pty"]
    args += ["--no-brief"] if no_brief else ["a question"]
    r = iso.run(*args, env=_BAD)
    assert r.returncode != 0, r.stderr
    assert "did NOT come up" in r.stderr
    assert ("question was NOT delivered" in r.stderr) is not no_brief


def test_branch_without_its_own_transcript_says_a_retry_starts_without_context(iso, monkeypatch):
    parent = _seed(iso, "lc-nc", pty=False)
    monkeypatch.setattr(branch, "_full_history_clone", lambda *_a: ("", 0))
    monkeypatch.setattr(lifecycle, "_launch_pane", lambda *_a, **_k: None)
    ttl.record(iso.cfg, parent, _UUID, 600, "asked")
    world, kid = FakeWorld(iso.cfg, live={parent}), iso.name("lc-nc-kid")
    with pytest.raises(CctError, match="without the parent's context"):
        branch.branch(
            iso.cfg, _Parent(world, parent), "t", "q", parent=parent, as_name=kid, out=io.StringIO()
        )
    # the mapping stays for a retry, so the parent's time box holds it already
    assert mapping.load(iso.cfg, kid)["is_branch"] and os.path.exists(ttl.record_path(iso.cfg, kid))


class _Parent:
    """A world whose parent is live and whose fork never comes up."""

    def __init__(self, inner, parent):
        self.inner, self.parent = inner, parent

    def __getattr__(self, attr):
        return getattr(self.inner, attr)

    def has_live(self, name):
        return name == self.parent


def test_relocate_does_not_verify_a_dead_cell_pane(iso):
    name = _seed(iso, "lc-reloc", pty=False)
    group = relocate._Group(iso.agent_root, iso.agent_root, {name: {}}, [name], [])
    out = io.StringIO()
    world = _world(iso.cfg, name, dead=True)
    failed = relocate._resume_group(iso.cfg, world, group, out, {name: dict})
    assert failed == [name], out.getvalue()
    assert "did NOT come up" in out.getvalue()


# ── B12 ───────────────────────────────────────────────────────────────────
def test_the_launch_confirm_sees_a_dead_cell_pane(iso):
    world = _world(iso.cfg, "cell", dead=True)
    with pytest.raises(CctError, match="its pane is dead"):
        lifecycle.run_steps(lifecycle._confirm_steps(iso.cfg, world, "cell", {}))


def test_restore_buries_a_dead_cell_pane_and_resumes_it(iso, monkeypatch):
    name = _seed(iso, "lc-cell", fleet="lcfleet")
    world = _world(iso.cfg, name, dead=True)
    resumed = []

    def bury(_cfg, w, n):
        w.live.discard(n)
        return True

    monkeypatch.setattr(panegone, "bury", bury)
    monkeypatch.setattr(lifecycle, "_resume_res", lambda *_a: None)
    monkeypatch.setattr(lifecycle, "create_session", lambda *a: resumed.append(a))
    assert lifecycle.restore(iso.cfg, world, "lcfleet") == 0
    assert resumed


def test_a_dry_restore_buries_no_dead_cell_pane(iso, monkeypatch):
    name = _seed(iso, "lc-dry", fleet="lcfleet")
    buried = []
    monkeypatch.setattr(panegone, "bury", lambda *a: buried.append(a))
    world = _world(iso.cfg, name, dead=True)
    lifecycle.restore(iso.cfg, world, "lcfleet", dry_run=True)
    assert not buried and world.has_live(name)


# ── B9 ────────────────────────────────────────────────────────────────────
def test_rename_changes_nothing_when_tmux_refuses_the_pane(iso):
    old, new = _seed(iso, "lc-old"), iso.name("lc-new")
    with pytest.raises(CctError, match="nothing was changed"):
        rename.rename_session(
            iso.cfg, _world(iso.cfg, old, rename_ok=False), old, new, send_tui=False
        )
    assert mapping.load(iso.cfg, old)
    assert not mapping.load(iso.cfg, new)


def test_a_refused_pane_rename_after_the_db_commit_names_the_retry(iso):
    with pytest.raises(CctError, match="mapping committed"):
        rename._rename_pane(_world(iso.cfg, "a", rename_ok=False), "a", "b", committed=True)


def test_rename_fleet_says_which_members_it_could_not_rename(iso, monkeypatch):
    fleet = iso.name("lcf")
    member = fleet + "-dev"
    mapping.upsert(iso.cfg, member, cwd=iso.agent_root, uuid=_UUID, fleet=fleet)
    carried = []
    # #1662: a protected fleet is carried as `joined`, also when a member could not be renamed
    monkeypatch.setattr("cct.fleetcarry.protect", lambda *a, **k: True)
    monkeypatch.setattr("cct.fleetcarry.carry", lambda *a, **k: carried.append((a[4], k)))
    world = _world(iso.cfg, member, rename_ok=False)
    out = io.StringIO()
    assert rename.rename_fleet(iso.cfg, world, fleet, fleet + "2", out=out) == 3
    assert f"NOT renamed (fleet retagged): {member}" in out.getvalue()
    assert carried == [({}, {"joined": True})]
    assert (member, "@fleet") in world.tmux.options


# ── B10 ───────────────────────────────────────────────────────────────────
def test_kill_reports_a_refusal(iso, capsys):
    name = _seed(iso, "lc-kill")
    with pytest.raises(CctError, match="tmux refused to kill"):
        lifecycle.kill(iso.cfg, _world(iso.cfg, name, kill_ok=False), name)
    assert "killed host" not in capsys.readouterr().err
    assert not _bus(iso, "kill")


def test_the_self_kill_executor_puts_a_refusal_on_the_bus(iso, monkeypatch):
    name = _seed(iso, "lc-kx")
    monkeypatch.setattr(lifecycle.time, "sleep", lambda _s: None)
    assert lifecycle.kill_exec(iso.cfg, _world(iso.cfg, name, kill_ok=False), name) == 3
    assert _bus(iso, "kill-failed")
    assert not _bus(iso, "kill")


def test_a_grid_that_kills_itself_is_no_agent_that_stopped(iso, monkeypatch):
    name = _seed(iso, "lc-grid")  # mapped: KILL-06 refuses a grid without a mapping
    dropped = []
    monkeypatch.setattr(status, "drop", lambda *a: dropped.append(a))
    monkeypatch.setattr(lifecycle.time, "sleep", lambda _s: None)
    assert lifecycle.kill_exec(iso.cfg, _world(iso.cfg, name), name) == 0
    assert not dropped and not _bus(iso, "kill") and not _bus(iso, "kill-failed")


@pytest.mark.parametrize("executor", [False, True])
def test_a_stop_is_recorded_even_when_the_pty_engine_stays(iso, monkeypatch, executor):
    name = _seed(iso, "lc-kpty", pty=True)
    dropped = []
    monkeypatch.setattr(status, "drop", lambda _c, n, _u: dropped.append(n))
    monkeypatch.setattr(lifecycle.time, "sleep", lambda _s: None)
    monkeypatch.setattr(lifecycle, "_wait_pty_engine_gone", lambda *_a: False)
    world = _world(iso.cfg, name)
    if executor:
        assert lifecycle.kill_exec(iso.cfg, world, name) == 3
        assert "STILL RUNNING" in _bus(iso, "kill-failed")[0]["text"]
    else:
        with pytest.raises(CctError, match="is stopped but its pty engine is STILL RUNNING"):
            lifecycle.kill(iso.cfg, world, name)
    assert dropped == [name]  # `cct recover` must not list a stopped agent as crashed
    assert _bus(iso, "kill")


@pytest.mark.parametrize(("holder", "gone"), [(4242, True), (None, False)])
def test_a_second_kill_stops_or_reports_the_engine_that_stayed(
    iso, monkeypatch, capsys, holder, gone
):
    name = _seed(iso, "lc-k2", pty=True)
    stopped, dropped = [], []
    monkeypatch.setattr(status, "drop", lambda _c, n, u: dropped.append((n, u)))
    monkeypatch.setattr(ptyhost, "engine_pid", lambda *_a: 4343)
    monkeypatch.setattr(ptyhost, "holder_pid", lambda *_a: holder)
    monkeypatch.setattr(lifecycle, "_stop_orphan", lambda *a: stopped.append(a[3]))
    monkeypatch.setattr(lifecycle, "_wait_pty_engine_gone", lambda *_a: gone)
    world = FakeWorld(iso.cfg)
    assert lifecycle.kill(iso.cfg, world, name, dry_run=True) == 0
    assert "would stop the engine" in capsys.readouterr().out
    assert not dropped and not _bus(iso, "kill")  # a dry run records nothing
    if gone:
        assert lifecycle.kill(iso.cfg, world, name) == 0
        assert stopped == [{"holder_pid": 4242}]
    else:
        with pytest.raises(CctError, match="STILL RUNNING"):
            lifecycle.kill(iso.cfg, world, name)
        assert not stopped
    assert dropped == [(name, _UUID)]  # stopped on purpose: `cct recover` must not list it
    assert _bus(iso, "kill")


# ── callers of restart ────────────────────────────────────────────────────
def test_refresh_env_goes_on_past_a_member_that_fails_to_restart(iso, monkeypatch):
    rows = [{"name": n, "action": "restart", "vars": [], "why": []} for n in ("a", "b")]
    monkeypatch.setattr(envrefresh, "plan", lambda *_a: rows)
    monkeypatch.setattr(envrefresh, "judge", lambda *_a: ("restart", []))

    def restart(_c, _w, name):
        if name == "a":
            raise CctError("died at launch\nlast output", 3)
        return 0

    monkeypatch.setattr(lifecycle, "restart", restart)
    out = io.StringIO()
    assert envrefresh.run(iso.cfg, FakeWorld(iso.cfg), apply=True, out=out) == 1
    assert "restart failed: died at launch" in out.getvalue()
    assert "restarted" in out.getvalue()


@pytest.mark.parametrize(
    ("renames", "rc", "said"),
    [(True, 0, "WARN: then failed"), (False, 3, "left with the OLD pane name")],
)
def test_rename_fleet_judges_a_late_error_by_what_moved(iso, monkeypatch, renames, rc, said):
    fleet = iso.name("lcm")
    member = fleet + "-dev"
    mapping.upsert(iso.cfg, member, cwd=iso.agent_root, uuid=_UUID, fleet=fleet)
    carried = []
    monkeypatch.setattr("cct.fleetcarry.carry", lambda *a, **k: carried.append(a[4]))

    def late(cfg, world, old, new):
        mapping.rename_mapping(cfg, old, new)
        if renames:  # a DB rename can commit the mapping while tmux refuses the pane
            world.live = {new}
        raise CctError("title step failed", 3)

    monkeypatch.setattr(rename, "rename_session", late)
    out = io.StringIO()
    world = _world(iso.cfg, member)
    assert rename.rename_fleet(iso.cfg, world, fleet, fleet + "2", out=out) == rc
    assert said in out.getvalue()
    assert "NOT renamed" not in out.getvalue()
    assert carried == [{member: fleet + "2-dev"}]


# ── B11 ───────────────────────────────────────────────────────────────────
def test_a_contained_branch_records_no_pty(iso, monkeypatch):
    parent = _seed(iso, "lc-box", pty=False)
    monkeypatch.setattr(containerrunner, "refusal", lambda *_a: "")
    monkeypatch.setattr(containerrunner, "wanted", lambda *_a: True)
    monkeypatch.setattr(lifecycle, "_launch_pane", lambda *_a, **_k: None)
    monkeypatch.setattr(lifecycle, "launch_preflight", lambda *_a, **_k: None)  # no real cell
    monkeypatch.setattr(branch, "confirm_launch", lambda *_a: None, raising=False)
    monkeypatch.setattr(lifecycle, "_spawn_detached", lambda *_a: None)
    world = _Parent(FakeWorld(iso.cfg, live={parent}), parent)
    branch.branch(
        iso.cfg,
        world,
        "t",
        "q",
        parent=parent,
        pty=True,
        as_name=iso.name("lc-kid"),
        out=io.StringIO(),
    )
    assert mapping.load(iso.cfg, iso.name("lc-kid"))["pty"] is False


# ── B13 ───────────────────────────────────────────────────────────────────
def test_a_refused_project_directory_leaves_no_mapping(iso, monkeypatch):
    def refuse(*_a):
        raise CctError("EACCES", 3)

    monkeypatch.setattr(lifecycle, "_ensure_repo_dir", refuse)
    name = iso.name("lc-dir")
    res = resolve.Resolution(name=name, mode="fresh", cwd=iso.agent_root, uuid=_UUID)
    with pytest.raises(CctError, match="EACCES"):
        lifecycle.create_session(
            iso.cfg, FakeWorld(iso.cfg), res, resolve.SpawnArgs(detach=True, project="lcp")
        )
    assert not mapping.load(iso.cfg, name)


@pytest.mark.parametrize("made", [True, False])
def test_a_spawn_with_its_own_cwd_starts_without_a_project_directory(iso, monkeypatch, made):
    def directory(*_a, **_k):
        if not made:
            raise CctError("EACCES", 3)

    registered, world = [], FakeWorld(iso.cfg)
    monkeypatch.setattr(lifecycle, "_ensure_repo_dir", directory)
    monkeypatch.setattr(lifecycle, "_preregister", lambda *a: registered.append(a))
    monkeypatch.setattr(lifecycle, "_launch_pane", lambda *_a, **_k: world.live.add(name))
    monkeypatch.setattr(lifecycle, "_spawn_titler", lambda *_a, **_k: None)
    name = iso.name("lc-cwd")
    res = resolve.Resolution(name=name, mode="fresh", cwd=iso.agent_root, uuid=_UUID)
    sa = resolve.SpawnArgs(detach=True, project="lcp", cwd=iso.agent_root)
    lifecycle.create_session(iso.cfg, world, res, sa)
    assert world.has_live(name) and mapping.load(iso.cfg, name)
    assert bool(registered) is made


def test_a_registry_error_after_the_launch_keeps_the_brief(iso, monkeypatch):
    def broken(*_a):
        raise OSError("registry")

    kept = []
    monkeypatch.setattr(lifecycle, "_preregister", broken)
    monkeypatch.setattr(lifecycle, "_launch_pane", lambda *_a, **_k: None)
    monkeypatch.setattr(lifecycle, "_spawn_titler", lambda *_a, **_k: None)
    monkeypatch.setattr(lifecycle, "_write_brief", lambda *a: kept.append(a))
    res = resolve.Resolution(name=iso.name("lc-reg"), mode="fresh", cwd=iso.agent_root, uuid=_UUID)
    sa = resolve.SpawnArgs(detach=True, brief="b", project="lc-proj")  # a project: registered
    with pytest.raises(OSError, match="registry"):
        lifecycle.create_session(iso.cfg, FakeWorld(iso.cfg), res, sa)
    assert kept


def test_a_second_undelivered_brief_does_not_replace_the_first(iso):
    m = {"cct_uuid": "IDENT-LC", "cwd": iso.agent_root}
    for text in ("first", "second"):
        bp = lifecycle.brief_path_for(iso.cfg, "IDENT-LC")
        os.makedirs(os.path.dirname(bp), exist_ok=True)
        with open(bp, "w", encoding="utf-8") as fh:
            fh.write(text)
        lifecycle._brief_not_delivered(iso.cfg, "lc", m, "test")
    kept = os.path.join(iso.cct_dir, "briefs")
    texts = []
    for f in sorted(os.listdir(kept)):
        with open(os.path.join(kept, f), encoding="utf-8") as fh:
            texts.append(fh.read())
    assert sorted(texts) == ["first", "second"]


@pytest.mark.parametrize("no_brief", [False, True])
def test_a_branch_writes_a_brief_only_when_it_has_one(iso, monkeypatch, no_brief):
    parent = _seed(iso, "lc-q", pty=False)
    monkeypatch.setattr(lifecycle, "_launch_pane", lambda *_a, **_k: None)
    monkeypatch.setattr(lifecycle, "launch_preflight", lambda *_a, **_k: None)
    monkeypatch.setattr(branch, "confirm_launch", lambda *_a: None, raising=False)
    monkeypatch.setattr(lifecycle, "_spawn_detached", lambda *_a: None)
    written = []
    monkeypatch.setattr(lifecycle, "write_brief_file", lambda *a: written.append(a[3]))
    world = _Parent(FakeWorld(iso.cfg, live={parent}), parent)
    branch.branch(
        iso.cfg,
        world,
        "t",
        "" if no_brief else "q",
        parent=parent,
        no_brief=no_brief,
        as_name=iso.name("lc-q-kid"),
        out=io.StringIO(),
    )
    assert written == ([] if no_brief else ["q"])


# ── the window ends early once the engine's input box is drawn ────────────────────────

_BAR = "─" * 40
_CLAUDE_BOX = f"welcome\n{_BAR}\n❯ \n{_BAR}\n  ? for shortcuts\n"


class _Pane:
    """A World whose pane shows `screens` one per read (the last one stays)."""

    def __init__(self, *screens):
        self.screens = list(screens)
        self.tmux = self

    def has_live(self, _name):
        return True

    def capture_pane(self, _name):
        screen = self.screens.pop(0) if len(self.screens) > 1 else self.screens[0]
        if isinstance(screen, Exception):
            raise screen
        return screen


def _polls(world, engine="claude", pty=True, limit=50, engine_pid=4242):
    """How many pauses the confirm asks for before it is satisfied (never slept here)."""
    cfg = SimpleNamespace(test_hook=lambda k: "3600" if k == "CCT_TEST_REVIVE_CONFIRM_S" else "")
    m = {"engine": engine, "uuid": "u", "pty": pty}
    with mock.patch.object(ptyhost, "engine_pid", return_value=engine_pid):
        n = 0
        for pause in lifecycle._confirm_steps(cfg, world, "n", m):
            assert pause == lifecycle._CONFIRM_POLL_S
            n += 1
            if n >= limit:
                break
    return n


def test_a_drawn_input_box_ends_the_window_after_two_polls():
    assert _polls(_Pane(_CLAUDE_BOX)) == 1  # seen, paused, seen again
    assert _polls(_Pane("", "", _CLAUDE_BOX)) == 3


def test_one_sighting_that_goes_away_does_not_count():
    assert _polls(_Pane(_CLAUDE_BOX, "starting…")) == 50
    assert _polls(_Pane(_CLAUDE_BOX, "starting…", _CLAUDE_BOX)) == 3


@pytest.mark.parametrize(
    "screen",
    [
        "",
        "❯ \n",  # a bare glyph, no frame
        _CLAUDE_BOX + "bash: claude: command not found\n$ \n",  # an old box above a shell error
        " Do you trust the files in this folder?\n ❯ 1. Yes, proceed\n   2. No, exit\n",
        OSError("unreadable"),
        CctError("tmux refused"),
    ],
)
def test_without_a_drawn_box_the_window_runs_in_full(screen):
    assert _polls(_Pane(screen)) == 50


@pytest.mark.parametrize("engine", ["vibe", "dummy", "", None, "no-such-engine"])
def test_only_claude_and_codex_by_name_can_end_it(engine):
    assert _polls(_Pane(_CLAUDE_BOX), engine=engine) == 50


def test_a_plain_pane_or_a_cell_keeps_the_full_window():
    assert _polls(_Pane(_CLAUDE_BOX), pty=False) == 50


def test_a_box_without_a_running_engine_does_not_end_it():
    assert _polls(_Pane(_CLAUDE_BOX), engine_pid=None) == 50


def test_the_engine_pid_must_be_the_same_on_both_polls():
    cfg = SimpleNamespace(test_hook=lambda k: "3600" if k == "CCT_TEST_REVIVE_CONFIRM_S" else "")
    m = {"engine": "claude", "uuid": "u", "pty": True}
    with mock.patch.object(ptyhost, "engine_pid", side_effect=[1, 2, 3, 3, 3]):
        assert len(list(lifecycle._confirm_steps(cfg, _Pane(_CLAUDE_BOX), "n", m))) == 3


def test_several_names_recovered_together_cost_one_pause_each():
    assert [_polls(_Pane(_CLAUDE_BOX)) for _ in range(3)] == [1, 1, 1]


def test_a_pane_that_dies_after_drawing_its_box_is_still_a_failure(iso, monkeypatch):
    lives = iter([True, True])
    monkeypatch.setattr(ptyhost, "engine_pid", lambda *_a: 4242)

    class Dies(_Pane):
        def has_live(self, _name):
            return next(lives, False)

    with pytest.raises(CctError, match="pane died at launch"):
        lifecycle.run_steps(
            lifecycle._confirm_steps(
                dataclasses.replace(
                    iso.cfg, env={**iso.cfg.env, "CCT_TEST_REVIVE_CONFIRM_S": "30"}
                ),
                Dies(_CLAUDE_BOX),
                "n",
                {"engine": "claude", "pty": True, "uuid": "u"},
            )
        )


def test_an_engine_that_dies_after_the_early_up_is_recorded_with_its_exit(iso):
    """Real tmux, the fake engine drawing claude's box: a 60 s window is not waited out, and the
    death that follows is written by the pty holder."""
    name = iso.name("fastup")
    env = {
        "CCT_PTY_DEFAULT": "on",
        "CCT_TEST_REVIVE_CONFIRM_S": "60",
        "CCT_TEST_FORWARD_ENV": iso.env["CCT_TEST_FORWARD_ENV"] + ",DUMMY_RULED",
        "DUMMY_RULED": "1",
    }
    t0 = time.monotonic()
    iso.run(name, "--detach", "--new", env=env, cwd=iso.agent_root, timeout=90)
    assert time.monotonic() - t0 < 45
    ident = mapping.session_ident(iso.read_mapping(name), name)
    pid = ptyhost.engine_pid(iso.cfg, ident)
    os.kill(pid, signal.SIGKILL)  # this test's own fake engine
    harness = os.path.join(iso.cfg.cct_dir, "harness.jsonl")

    def row():
        with contextlib.suppress(OSError), open(harness, encoding="utf-8") as fh:
            rows = [json.loads(ln) for ln in fh]
            return [r for r in rows if (r["event"], r.get("agent")) == ("pane-gone", name)]

    said = wait_for(row, timeout=30, desc="the holder's death row")
    assert said[0]["source"] == "holder" and said[0]["exit_code"] is not None, said
