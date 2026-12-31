"""ENVR: `cct refresh-env` restarts only idle, unattached, quiet claude agents (stale SSH env)."""

from __future__ import annotations

import io
import json
import os
import time
import types

import pytest

from cct import cli, clip, dbenv, envrefresh, lifecycle, monitor, transcripts
from cct.config import Config
from cct.errors import CctError

IDLE = "work done\n\n❯ \n"
DRAFT = "work done\n\n❯ half typed\n"


class Tmux:
    def __init__(self, panes, attached=()):
        self.panes, self.attached, self.mute = panes, set(attached), set()

    def display(self, name, fmt):
        assert fmt == "#{session_attached}"
        return "" if name in self.mute else str(int(name in self.attached))

    def capture_pane(self, name, scrollback=None):
        return self.panes[name]


@pytest.fixture
def rig(tmp_path, monkeypatch):
    cfg = Config.from_env(
        {"HOME": str(tmp_path), "CCT_TEST_MODE": "1", "CCT_DIR": str(tmp_path / ".cct")}
    )
    old = tmp_path / "old.jsonl"
    old.write_text("{}\n")
    os.utime(old, (time.time() - 3600,) * 2)
    fresh = tmp_path / "fresh.jsonl"
    fresh.write_text("{}\n")
    r = types.SimpleNamespace(
        cfg=cfg,
        states={},
        envs={},
        files={},
        old=str(old),
        fresh=str(fresh),
        restarted=[],
        rc=0,
        recs={},
    )
    monkeypatch.setattr(
        monitor,
        "classify_with_pane",
        lambda c, w, n: (r.states.get(n, "idle"), w.tmux.capture_pane(n)),
    )
    monkeypatch.setattr(dbenv, "_engine_pids", lambda c, w, n, rec: [hash(n) % 10000 + 1])
    monkeypatch.setattr(clip, "_read_environ", lambda pid: r.envs.get(pid, {}))
    monkeypatch.setattr(transcripts, "locate", lambda c, rec: r.files.get(rec.get("uuid")))
    monkeypatch.setattr(lifecycle, "self_session_id", lambda c, w: ("me", "resolved"))
    monkeypatch.setattr(lifecycle, "restart", lambda c, w, n: (r.restarted.append(n), r.rc)[1])

    def add(
        name,
        *,
        ssh=("SSH_CONNECTION",),
        pane=IDLE,
        engine="claude",
        uuid=None,
        quiet=True,
        state="idle",
    ):
        uuid = uuid if uuid is not None else f"u-{name}"
        r.recs[name] = {"engine": engine, "uuid": uuid} if uuid else {"engine": engine}
        r.files[uuid] = r.old if quiet else r.fresh
        r.states[name] = state
        r.envs[hash(name) % 10000 + 1] = dict.fromkeys(("HOME", *ssh), "x")
        r.panes[name] = pane

    r.panes = {}
    r.add = add
    r.world = lambda attached=(): types.SimpleNamespace(
        tmux=Tmux(r.panes, attached),
        live_names=lambda: list(r.recs),
        mapping=r.recs.get,
    )
    return r


def row(rows, name):
    return next(x for x in rows if x["name"] == name)


def test_envr_01_only_a_clean_idle_quiet_session_with_ssh_vars_is_a_candidate(rig):
    rig.add("ok", ssh=("SSH_CLIENT", "SSH_TTY"))
    rig.add("busy", state="cooking")
    rig.add("dlg", state="blocked")
    rig.add("draft", pane=DRAFT)
    rig.add("fresh", quiet=False)
    rig.add("clean", ssh=())
    rig.add("codex", engine="codex")
    rig.add("nouuid", uuid="")
    rows = envrefresh.plan(rig.cfg, rig.world())
    assert row(rows, "ok") == {
        "name": "ok",
        "action": "restart",
        "vars": ["SSH_CLIENT", "SSH_TTY"],
        "why": [],
    }
    for n in ("busy", "dlg", "draft", "fresh"):
        assert row(rows, n)["action"] == "skip" and row(rows, n)["why"], n
    assert {x["name"] for x in rows} == {
        "ok",
        "busy",
        "dlg",
        "draft",
        "fresh",
    }  # clean/codex/no-uuid: not listed


def test_envr_02_an_attached_session_and_my_own_session_are_never_candidates(rig):
    rig.add("watched")
    rig.add("me")
    rows = envrefresh.plan(rig.cfg, rig.world(attached={"watched"}))
    assert "a client is attached" in row(rows, "watched")["why"]
    assert "this is the session running the command" in row(rows, "me")["why"]


def test_envr_03_the_default_is_a_dry_run_that_restarts_nothing(rig):
    rig.add("a")
    out = io.StringIO()
    assert envrefresh.run(rig.cfg, rig.world(), out=out) == 0
    assert rig.restarted == []
    assert "WOULD restart" in out.getvalue() and "--apply restarts up to 3" in out.getvalue()


def test_envr_04_apply_restarts_candidates_up_to_max_and_rechecks_each(rig, monkeypatch):
    for n in ("a", "b", "c"):
        rig.add(n)
    out = io.StringIO()
    assert envrefresh.run(rig.cfg, rig.world(), apply=True, limit=2, out=out) == 0
    assert rig.restarted == ["a", "b"]
    assert "restarted" in out.getvalue()
    # the session got busy between the list and the restart: it is left alone
    rig.restarted.clear()
    real = envrefresh.judge
    calls = []

    def judge(cfg, world, name, me, now):
        calls.append(name)
        if len(calls) > 3:  # the re-check pass (after the 3 listing calls)
            rig.states[name] = "cooking"
        return real(cfg, world, name, me, now)

    monkeypatch.setattr(envrefresh, "judge", judge)
    out = io.StringIO()
    envrefresh.run(rig.cfg, rig.world(), apply=True, out=out)
    assert rig.restarted == [] and "no longer a candidate" in out.getvalue()


def test_envr_05_a_failed_restart_is_rc_1_and_json_has_the_rows(rig):
    rig.add("a")
    rig.rc = 4
    out = io.StringIO()
    assert envrefresh.run(rig.cfg, rig.world(), apply=True, as_json=True, out=out) == 1
    got = json.loads(out.getvalue())
    assert got["done"] == {"a": "restart failed rc=4"} and got["rows"][0]["name"] == "a"


def test_envr_06_nothing_stale_says_so_and_parse_rejects_junk(rig):
    out = io.StringIO()
    envrefresh.run(rig.cfg, rig.world(), out=out)
    assert "no session carries a stale SSH env" in out.getvalue()
    assert envrefresh.parse(["--apply", "--max", "5", "--json"]) == {
        "apply": True,
        "limit": 5,
        "as_json": True,
    }
    for bad, why in (
        (["--bogus"], "unknown arg '--bogus'"),
        (["--max"], "unknown arg '--max'"),
        (["--max", "x"], "unknown arg '--max'"),
    ):
        with pytest.raises(CctError, match=why):
            envrefresh.parse(bad)


def test_envr_07_unreadable_transcript_is_not_quiet_and_grid_panes_are_ignored(rig):
    rig.add("a")
    rig.files["u-a"] = "/nonexistent/x.jsonl"
    rig.add("w-grid")
    assert "(or is unreadable)" in row(envrefresh.plan(rig.cfg, rig.world()), "a")["why"][0]


def test_envr_08_the_cli_dispatch_runs_it(rig, monkeypatch, capsys):
    rig.add("a")
    monkeypatch.setattr(cli, "World", lambda cfg: rig.world())
    assert cli.cmd_refresh_env(rig.cfg, []) == 0
    assert "WOULD restart" in capsys.readouterr().out


@pytest.mark.parametrize("pane", ["", None, "Do you want to proceed?\n❯ 1. Yes\n  2. No\n"])
def test_envr_09_an_unreadable_input_box_is_not_empty_and_is_never_restarted(rig, pane):
    rig.add("a", pane=pane)
    out = io.StringIO()
    assert envrefresh.run(rig.cfg, rig.world(), apply=True, out=out) == 0
    assert rig.restarted == []
    assert out.getvalue().count("\na ") == 0 and out.getvalue().startswith("a ")
    assert "the input box cannot be read" in out.getvalue()


def test_envr_10_a_failed_attach_query_skips_the_session(rig):
    rig.add("a")
    world = rig.world()
    world.tmux.mute.add("a")
    assert row(envrefresh.plan(rig.cfg, world), "a")["why"] == [
        "cannot tell whether a client is attached"
    ]


def test_envr_11_an_unreadable_env_is_listed_and_not_clean(rig, monkeypatch):
    rig.add("a")
    rig.envs.clear()  # /proc environ denied
    out = io.StringIO()
    envrefresh.run(rig.cfg, rig.world(), apply=True, out=out)
    assert "unreadable" in out.getvalue() and "no session carries" not in out.getvalue()
    monkeypatch.setattr(dbenv, "_engine_pids", lambda c, w, n, rec: [])  # no engine process
    assert row(envrefresh.plan(rig.cfg, rig.world()), "a")["action"] == "unreadable"
    assert rig.restarted == []


def test_envr_12_a_candidate_dropped_by_the_recheck_does_not_use_up_max(rig, monkeypatch):
    for n in ("a", "b", "c"):
        rig.add(n)
    real, seen = envrefresh.judge, []

    def judge(cfg, world, name, me, now):
        seen.append(name)
        if seen.count("a") > 1:
            rig.states["a"] = "cooking"
        return real(cfg, world, name, me, now)

    monkeypatch.setattr(envrefresh, "judge", judge)
    envrefresh.run(rig.cfg, rig.world(), apply=True, limit=1, out=io.StringIO())
    assert rig.restarted == ["b"]
