"""The engine's own transcript cleanup is off in every Claude config home cct makes."""

from __future__ import annotations

import dataclasses
import io
import json
import os
import stat
import subprocess
import sys

import pytest

from cct import accounts, historykeep, initcmd, orgs
from cct import containerrunner as cr
from cct.config import Config
from cct.engines import ENGINES
from cct.errors import CctError

WANT = {"cleanupPeriodDays": 3650}


@pytest.fixture
def cfg(tmp_path):
    """A config whose every lookup (homes, cells, state) is under tmp_path."""
    home = tmp_path / "home"
    home.mkdir()
    c = Config.from_env(
        {
            "HOME": str(home),
            "PATH": "/usr/bin:/bin",
            "CCT_TEST_MODE": "1",
            "CCT_RUNNER_CONTAINER": "on",
            "CCT_ORG_STATE_GLOB": str(tmp_path / "cells" / "*" / "state"),
        }
    )
    assert c.claude_dir == str(home / ".claude")
    return c


def put(home, text):
    os.makedirs(home, exist_ok=True)
    path = os.path.join(home, "settings.json")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)
    return path


def read(home):
    with open(os.path.join(home, "settings.json"), encoding="utf-8") as fh:
        return json.load(fh)


def logged_in(home):
    """A `<base>-<x>` counts as an account home only with a login or a store (accounts.homes)."""
    with open(os.path.join(home, ".credentials.json"), "w", encoding="utf-8") as fh:
        fh.write("{}")


# ── the merge ────────────────────────────────────────────────────────────────


def test_a_new_home_gets_a_private_file_and_a_second_run_writes_nothing(tmp_path):
    home = str(tmp_path / "new" / ".claude")
    assert historykeep.ensure(home) is True
    assert read(home) == WANT
    assert stat.S_IMODE(os.stat(os.path.join(home, "settings.json")).st_mode) == 0o600
    assert historykeep.ensure(home) is False
    assert os.listdir(home) == ["settings.json"]  # no temp file left


@pytest.mark.parametrize("old", ["", '"cleanupPeriodDays": 30,', '"cleanupPeriodDays": true,'])
def test_other_keys_order_and_mode_survive(tmp_path, old):
    home = str(tmp_path)
    path = put(home, "{" + old + '"model": "é", "hooks": {"Stop": [1]}}')
    os.chmod(path, 0o640)
    assert historykeep.ensure(home) is True
    assert read(home) == {"model": "é", "hooks": {"Stop": [1]}, **WANT}
    assert "é" in open(path, encoding="utf-8").read()
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o640


@pytest.mark.parametrize("days", [3650, 99999])
def test_an_equal_or_larger_value_leaves_the_bytes_alone(tmp_path, days):
    text = '{ "cleanupPeriodDays":%d}' % days
    path = put(str(tmp_path), text)
    assert historykeep.ensure(str(tmp_path)) is False
    assert open(path).read() == text


@pytest.mark.parametrize("text", ["", "{not json", "[]", '{"cleanupPeriodDays": Infinity}'])
def test_an_unparseable_file_is_refused_and_not_touched(tmp_path, text):
    path = put(str(tmp_path), text)
    with pytest.raises(historykeep.RefusedError, match=r"settings\.json"):
        historykeep.ensure(str(tmp_path))
    assert open(path).read() == text
    assert os.listdir(tmp_path) == ["settings.json"]


def test_a_failed_write_keeps_the_old_file_and_no_temp_file(tmp_path, monkeypatch):
    path = put(str(tmp_path), "{}")

    def boom(*_a):
        raise OSError("disk full")

    monkeypatch.setattr(historykeep.os, "replace", boom)
    with pytest.raises(historykeep.RefusedError, match=r"cannot write .*disk full"):
        historykeep.ensure(str(tmp_path))
    assert open(path).read() == "{}"
    assert os.listdir(tmp_path) == ["settings.json"]


@pytest.mark.parametrize("old", ['{"model": "old"}', None])
def test_a_save_by_another_program_during_ours_is_kept(tmp_path, monkeypatch, old):
    home = str(tmp_path)
    if old is not None:
        put(home, old)
    theirs = '{"model": "new", "hooks": {"Stop": []}}'
    fsync = os.fsync

    def save_in_between(fd):
        fsync(fd)
        other = put(str(tmp_path / "other"), theirs)
        os.replace(other, tmp_path / "settings.json")

    monkeypatch.setattr(historykeep.os, "fsync", save_in_between)
    with pytest.raises(historykeep.RefusedError, match="another program changed it"):
        historykeep.ensure(home)
    assert open(tmp_path / "settings.json").read() == theirs
    assert sorted(os.listdir(tmp_path)) == ["other", "settings.json"]  # no temp file


@pytest.mark.parametrize(
    "text",
    ['{"e": 1e400}', '{"e": ' + "[" * 2000 + "]" * 2000 + "}", "[" * 100000 + "]" * 100000],
    ids=["infinity", "deep", "deeper"],
)
def test_a_file_we_cannot_write_back_faithfully_is_refused(tmp_path, text):
    path = put(str(tmp_path), text)
    with pytest.raises(historykeep.RefusedError, match=r"settings\.json"):
        historykeep.ensure(str(tmp_path))
    assert open(path).read() == text
    assert os.listdir(tmp_path) == ["settings.json"]


def test_problem_reports_a_deep_file_and_prints_no_nested_value(tmp_path):
    put(str(tmp_path), "[" * 100000 + "]" * 100000)
    assert "cannot read" in historykeep.problem(str(tmp_path), follow=False)
    put(str(tmp_path), '{"cleanupPeriodDays": [[1]]}')
    assert "cleanupPeriodDays not a number, below" in historykeep.problem(str(tmp_path))


def test_a_linked_home_is_not_read_when_told(tmp_path):
    put(str(tmp_path / "real"), '{"cleanupPeriodDays": 7}')
    link = tmp_path / "l"
    link.symlink_to(tmp_path / "real")
    assert historykeep.problem(str(link), follow=False) == f"{link} is a link, not read"
    assert "below 3650" in historykeep.problem(str(link))


def test_a_linked_settings_file_stays_a_link(tmp_path):
    real = put(str(tmp_path / "dotfiles"), '{"a": 1}')
    home = tmp_path / "home"
    home.mkdir()
    (home / "settings.json").symlink_to(real)
    assert historykeep.ensure(str(home)) is True
    assert (home / "settings.json").is_symlink()
    assert json.load(open(real)) == {"a": 1, **WANT}


def test_problem_never_blocks_on_a_fifo_and_follows_no_link_when_told(tmp_path):
    fifo = tmp_path / "f"
    fifo.mkdir()
    os.mkfifo(fifo / "settings.json")
    assert "not a regular file" in historykeep.problem(str(fifo))
    good = put(str(tmp_path / "good"), json.dumps(WANT))
    link = tmp_path / "l"
    link.mkdir()
    (link / "settings.json").symlink_to(good)
    assert historykeep.problem(str(link)) == ""
    assert "cannot read" in historykeep.problem(str(link), follow=False)


# ── accounts ─────────────────────────────────────────────────────────────────


def test_account_add_sets_it_for_claude_only(cfg):
    out = io.StringIO()
    assert accounts.add(cfg, None, "b", out=out) == 0
    assert read(cfg.claude_dir + "-b") == WANT
    assert "cleanupPeriodDays set to 3650" in out.getvalue()
    assert not os.path.exists(os.path.join(cfg.claude_dir, "settings.json"))  # not the default one
    assert accounts.add(cfg, None, "b", engine="codex", out=out) == 0
    codex_home = ENGINES["codex"].account_dir(cfg, "b")
    assert "settings.json" not in os.listdir(codex_home)


def test_account_add_says_when_it_refuses(cfg):
    path = put(cfg.claude_dir + "-b", "{broken")
    out = io.StringIO()
    assert accounts.add(cfg, None, "b", out=out) == 3
    assert "left as it is" in out.getvalue() and accounts.KEEP_CMD in out.getvalue()
    assert open(path).read() == "{broken"


def test_keep_history_covers_every_home_and_refuses_other_engines(cfg, capsys):
    from cct import cli

    put(cfg.claude_dir, '{"model": "m"}')
    put(cfg.claude_dir + "-b", json.dumps({"cleanupPeriodDays": 9000}))
    logged_in(cfg.claude_dir + "-b")
    put(cfg.claude_dir + "-other-tool", "{}")  # no login, no store: some other tool's folder
    assert cli.cmd_account(cfg, ["keep-history"]) == 0
    assert read(cfg.claude_dir + "-other-tool") == {}
    assert read(cfg.claude_dir) == {"model": "m", **WANT}
    assert read(cfg.claude_dir + "-b") == {"cleanupPeriodDays": 9000}
    assert "already at least 3650" in capsys.readouterr().err
    with pytest.raises(CctError, match="no transcript cleanup setting for codex"):
        cli.cmd_account(cfg, ["keep-history", "--engine", "codex"])
    with pytest.raises(CctError, match="keep-history"):
        cli.cmd_account(cfg, ["keep-history", "stray"])


def test_account_ls_lists_the_default_once_and_each_extra_home(cfg):
    put(cfg.claude_dir, "{}")
    accounts.add(cfg, None, "b", out=io.StringIO())
    out = io.StringIO()
    assert accounts.ls(cfg, None, out=out) == 0
    lines = out.getvalue().splitlines()
    assert len(lines) == 3 and "a (default)" in lines[1]
    assert lines[2].split()[:2] == ["b", cfg.claude_dir + "-b"] and "projects:shared" in lines[2]


def test_homes_without_a_parent_folder_is_empty(cfg):
    gone = dataclasses.replace(cfg, claude_dir=os.path.join(cfg.home, "gone", ".claude"))
    assert accounts.homes(gone, ENGINES["claude"]) == []


# ── doctor ───────────────────────────────────────────────────────────────────


def rows(cfg):
    return [r for r in initcmd.checks(cfg) if r[0] == "history"]


def test_doctor_names_each_home_without_it_and_never_fails_for_it(cfg, tmp_path):
    assert rows(cfg) == []  # no Claude home at all: nothing to say
    put(cfg.claude_dir, json.dumps(WANT))
    cells = tmp_path / "cells"
    (cells / "opencode-only" / "state" / ".local").mkdir(parents=True)
    assert [r[1] for r in rows(cfg)] == [True]

    put(cfg.claude_dir + "-b", '{"cleanupPeriodDays": 30}')
    logged_in(cfg.claude_dir + "-b")
    cell = cells / "c1" / "state" / ".claude"
    cell.mkdir(parents=True)
    found = rows(cfg)
    assert [(ok, required) for _l, ok, _d, required in found] == [(False, False)] * 2
    account, box = (r[2] for r in found)
    assert "has cleanupPeriodDays 30, below 3650" in account and accounts.KEEP_CMD in account
    assert f"{cell}/settings.json has no cleanupPeriodDays" in box and "cct restart" in box
    assert not os.listdir(cell)  # doctor wrote nothing


def test_doctor_json(cfg, monkeypatch):
    put(cfg.claude_dir, "{}")
    note = rows(cfg)[0]
    for ok, rc in ((True, 0), (False, 1)):
        checks = [("tmux", ok, "3.4", True), note]
        monkeypatch.setattr(initcmd, "checks", lambda _c, got=checks: got)
        out = io.StringIO()
        assert initcmd.doctor(cfg, ["--json"], out) == rc
        doc = json.loads(out.getvalue())
        assert doc["ok"] is ok
        assert doc["checks"][1] == {
            "check": "history",
            "ok": False,
            "detail": note[2],
            "required": False,
        }


# ── cells ────────────────────────────────────────────────────────────────────


@pytest.fixture
def cell(cfg, tmp_path, monkeypatch):
    """Hops are recorded; the `podman exec` one runs its python here, with the cell's HOME."""
    state = tmp_path / "state"
    state.mkdir()
    hops = []

    def hop(_cfg, cmd, **kw):
        hops.append(cmd)
        if "--ensure" in cmd:
            return subprocess.CompletedProcess(cmd, 0, "", "")
        assert kw == {"stdin": subprocess.DEVNULL}
        inner = cmd[cmd.index("--") + 1 :]
        assert inner[0] == "python3"
        return subprocess.run(
            [sys.executable, *inner[1:]],
            env={"HOME": str(state)},
            cwd=state,
            capture_output=True,
            text=True,
            check=False,
        )

    monkeypatch.setattr(cr, "_exec", hop)
    monkeypatch.setattr("cct.egressbroker.ensure", lambda *_a: None)
    orgs.add_org_file(cfg, "acme")
    orgs.add_fleet(cfg, "acme", "f1")
    cr.command(cfg, "set-runner", ["acme", "container"], "", False)
    return state, hops


def launch(cfg, engine):
    import types

    from cct import lifecycle

    panes = []
    tmux = types.SimpleNamespace(
        new_session_detached=lambda _n, _cwd, cmd, env_pass=None: panes.append(cmd),
        set_options=lambda _n, _o: None,
    )
    lifecycle._launch_pane(
        cfg, types.SimpleNamespace(tmux=tmux), "ag", f"{cfg.agent_root}/acme/p", [engine],
        ENGINES[engine], {}, {}, "f1", "", "",
    )  # fmt: skip
    return panes


def test_a_claude_launch_in_a_fresh_cell_sets_it_before_the_pane(cfg, cell):
    state, hops = cell
    assert len(launch(cfg, "claude")) == 1
    assert read(state / ".claude") == WANT
    assert "--ensure" in hops[0] and len(hops) == 2


def test_an_opencode_launch_makes_no_claude_home(cfg, cell):
    state, hops = cell
    assert len(launch(cfg, "opencode")) == 1
    assert os.listdir(state) == [] and len(hops) == 1


def test_a_refusal_in_the_cell_is_loud_and_the_agent_still_starts(cfg, cell, capsys):
    state, _hops = cell
    path = put(state / ".claude", "{broken")
    assert len(launch(cfg, "claude")) == 1
    assert open(path).read() == "{broken"
    err = capsys.readouterr().err
    assert "WARNING: could not set cleanupPeriodDays" in err and "settings.json" in err


def test_main_reports_a_refusal(tmp_path, capsys):
    assert historykeep.main([str(tmp_path / "ok")]) == 0
    put(str(tmp_path / "bad"), "[]")
    assert historykeep.main([str(tmp_path / "bad")]) == 1
    assert "not a JSON object" in capsys.readouterr().err
