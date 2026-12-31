"""RUN — `cct run` (#55): a headless engine run registered under a fleet, contract `run`.

The record exists BEFORE the command starts and is closed with its exit code; claude gets the
minted uuid as --session-id so its transcript joins to the lane; `cct ls --all --json` carries
the join keys under the additive `runs` list; the child sends as the lane (CCT_SEND_ORIGIN).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

from cct import registry, remotels, runs
from cct.display import human_name
from cct.errors import EXIT_USAGE, CctError
from cct.jsonio import write_json_atomic
from cct.procutil import proc_start
from cct.resolve import World

_ECHO_SRC = (
    "import json,os,sys; print(json.dumps([sys.argv[1:], os.environ.get('CCT_SEND_ORIGIN'), "
    "os.environ.get('CCT_RUN_UUID')]))"
)
ECHO = [sys.executable, "-c", _ECHO_SRC]


def _records(iso):
    return runs.rows(iso.cfg)


def test_run_01_the_record_brackets_the_command_and_the_exit_code_is_ours(iso):
    r = iso.run(
        "run",
        "--fleet",
        "bench",
        "--name",
        "lane-7",
        "--project",
        "p",
        "--",
        *ECHO,
        "a",
        "-x",
        check=0,
    )
    argv, origin, run_uuid = json.loads(r.stdout)
    (rec,) = _records(iso)
    assert rec["uuid"] == run_uuid and rec["name"] == "lane-7" and rec["fleet"] == "bench"
    assert argv == ["a", "-x"] and origin == "lane-7"  # the child sends as the lane
    assert rec["project"] == "p" and rec["engine"] == "" and rec["argv"][-2:] == ["a", "-x"]
    assert rec["cwd"] == iso.agent_root and rec["pid"] > 0 and rec["host"] and rec["owner"] == ""
    assert rec["ended_at"] and rec["rc"] == 0 and f"cct run: {run_uuid}" in r.stderr
    assert list(rec) == [
        "v", "uuid", "name", "fleet", "project", "engine", "owner", "host", "argv", "cwd", "pid",
        "pid_start",
        "pid_ticks",
        "started_at", "ended_at", "rc",
    ]  # fmt: skip
    # the command's exit code is cct's; a command that cannot start is 127, recorded too
    r = iso.run(
        "run",
        "--fleet",
        "bench",
        "--name",
        "lane-8",
        "--",
        sys.executable,
        "-c",
        "raise SystemExit(3)",
        check=None,
    )
    assert r.returncode == 3 and [x["rc"] for x in _records(iso) if x["name"] == "lane-8"] == [3]
    r = iso.run("run", "--fleet", "bench", "--name", "lane-9", "--", "/no/such/binary", check=None)
    assert r.returncode == 127 and "cannot start" in r.stderr
    assert [x["rc"] for x in _records(iso) if x["name"] == "lane-9"] == [127]


def test_run_02_claude_gets_the_minted_uuid_as_session_id_others_do_not(iso):
    r = iso.run("run", "--fleet", "f", "--name", "c1", "--engine", "claude", "--", *ECHO, check=0)
    argv, _o, run_uuid = json.loads(r.stdout)
    assert argv == ["--session-id", run_uuid]
    rec = next(x for x in _records(iso) if x["name"] == "c1")
    assert rec["engine"] == "claude" and rec["argv"][-1] == run_uuid
    # an explicit --session-id in the command is respected, not doubled
    r = iso.run(
        "run",
        "--fleet",
        "f",
        "--name",
        "c2",
        "--engine",
        "claude",
        "--",
        *ECHO,
        "--session-id",
        "mine",
        check=0,
    )
    assert json.loads(r.stdout)[0] == ["--session-id", "mine"]
    # codex (no --session-id at spawn) and a plain command: untouched argv; engine from argv[0]
    r = iso.run(
        "run", "--fleet", "f", "--name", "c3", "--engine", "codex", "--", *ECHO, "exec", check=0
    )
    assert json.loads(r.stdout)[0] == ["exec"]
    assert (
        runs.start(iso.cfg, World(iso.cfg), name="c4", fleet="f", argv=["codex", "exec"])["engine"]
        == "codex"
    )
    assert (
        runs.start(iso.cfg, World(iso.cfg), name="c5", fleet="f", argv=["/usr/bin/claude", "-p"])[
            "argv"
        ][-2]
        == "--session-id"
    )


def test_run_03_ls_and_the_ls_json_runs_list_carry_the_join_keys(iso):
    iso.run("run", "--fleet", "alpha", "--name", "one", "--", "true", check=0)
    iso.run("run", "--fleet", "beta", "--name", "two", "--", "true", check=0)
    open_rec = runs.start(iso.cfg, World(iso.cfg), name="three", fleet="beta", argv=["sleep", "0"])
    out = iso.run("run", "ls", check=0).stdout
    assert "alpha/one" in out and "beta/two" in out and "running" in out and "rc=0" in out
    beta = json.loads(iso.run("run", "ls", "--fleet", "beta", "--json", check=0).stdout)
    assert sorted(x["name"] for x in beta) == ["three", "two"]
    assert [
        x["name"] for x in json.loads(iso.run("run", "ls", "--open", "--json", check=0).stdout)
    ] == ["three"]
    lsj = json.loads(iso.run("ls", "--all", "--json", check=0).stdout)
    row = next(x for x in lsj["runs"] if x["name"] == "three")
    assert row == {
        "name": "three",
        "fleet": "beta",
        "uuid": open_rec["uuid"],
        "engine": "",
        "started_at": open_rec["started_at"],
        "ended_at": "",
        "rc": None,
    }
    assert runs.finish(iso.cfg, open_rec["uuid"], 0)["rc"] == 0
    assert runs.finish(iso.cfg, "00000000-0000-4000-8000-000000000000", 1) is None
    # corrupt and foreign files are skipped; an absent dir is empty
    with open(os.path.join(iso.cfg.run_dir, "junk.json"), "w") as fh:
        fh.write("[]")
    with open(os.path.join(iso.cfg.run_dir, "notes.txt"), "w") as fh:
        fh.write("x")
    assert len(runs.rows(iso.cfg)) == 3 and runs.render([]) == ""
    gone = iso.cfg.__class__(**{**iso.cfg.__dict__, "run_dir": os.path.join(iso.state_dir, "none")})
    assert (
        runs.rows(gone) == []
        and "cct run: none" in iso.run("run", "ls", "--fleet", "nope", check=0).stdout
    )


def test_run_04_refusals_leave_no_record(iso):
    for argv in (
        ["run"],
        ["run", "--fleet", "f", "--name", "n"],  # no --
        ["run", "--fleet", "f", "--", "true"],  # no name
        ["run", "--name", "n", "--", "true"],  # no fleet
        ["run", "--fleet", "f", "--name", "Bad Name", "--", "true"],
        ["run", "--fleet", "bad fleet", "--name", "n", "--", "true"],
        ["run", "--fleet", "f", "--name", "n", "stray", "--", "true"],
        ["run", "--fleet", "f", "--name", "n", "--"],  # nothing after --
        ["run", "ls", "stray"],
    ):
        r = iso.run(*argv, check=None)
        assert r.returncode == EXIT_USAGE and "Traceback" not in r.stderr, (argv, r.stderr)
    assert runs.rows(iso.cfg) == []


def test_run_05_an_interrupt_closes_the_record_as_130_and_a_vanished_cwd_is_not_a_fit(
    iso, monkeypatch
):
    """A Ctrl-C through `cct run` still closes the record (rc 130, the shell's convention);
    `origin_fit` with an unreadable cwd is simply 'not checkable', never a crash."""
    import types

    from cct import provenance

    def interrupted(*_a, **_k):
        raise KeyboardInterrupt

    # the module's own `subprocess` name is replaced, never the global: the harness runs cct
    # through subprocess.run itself
    monkeypatch.setattr(runs, "subprocess", types.SimpleNamespace(run=interrupted))
    monkeypatch.setattr(runs, "_ps_lstart", lambda _pid: "ps-is-the-same-subprocess-name")
    rc = runs.run(iso.cfg, World(iso.cfg), name="lane-int", fleet="f", argv=["true"])
    (rec,) = [x for x in runs.rows(iso.cfg) if x["name"] == "lane-int"]
    assert rc == 130 and rec["rc"] == 130 and rec["ended_at"]
    me = iso.name("fit-gone")
    iso.write_mapping(me, uuid="u-gone", cwd=os.getcwd())

    def gone():
        raise OSError("cwd unlinked")

    monkeypatch.setattr(provenance.os, "getcwd", gone)
    assert provenance.origin_fit(iso.cfg, me) == ("", "")


def test_run_06_a_lane_cannot_take_a_name_that_already_sends(iso):
    mapped, gone, listed = iso.name("mapped"), iso.name("gone"), iso.name("listed")
    iso.write_mapping(mapped, fleet="f")
    iso.write_mapping(gone, fleet="f", archived=True)
    registry.upsert(iso.cfg, "p", listed)
    for name in (mapped, gone, listed, human_name(iso.cfg), "unknown-agent"):
        r = iso.run("run", "--fleet", "f", "--name", name, "--", "true", check=EXIT_USAGE)
        assert "a lane sends under its name" in r.stderr
    assert not _records(iso)


def test_run_07_an_agent_files_runs_under_its_own_fleet_only(iso):
    me = iso.name("runner")
    iso.raw_session(me)
    iso.write_mapping(me, fleet="mine")
    argv = ("--name", "lane-own", "--", "true")
    r = iso.run_in(me, "run", "--fleet", "other", *argv, check=EXIT_USAGE)
    assert f"'{me}' is in fleet mine" in r.stderr and not _records(iso)
    iso.run_in(me, "run", "--fleet", "mine", *argv, check=0)
    (rec,) = _records(iso)
    assert rec["fleet"] == "mine" and rec["owner"] == me
    # an agent runtime nothing can name may not pick a fleet either; a human at a terminal may
    r = iso.run("run", "--fleet", "other", *argv, env={"CLAUDECODE": "1"}, check=EXIT_USAGE)
    assert "the caller is unproven" in r.stderr
    iso.run_as_human("run", "--fleet", "other", "--name", "lane-h", "--", "true", check=0, human="")


def test_run_08_the_fleet_of_a_caller_and_the_lane_it_runs_inside(iso):
    listed = iso.name("listed")
    registry.upsert(iso.cfg, "p", listed)
    assert runs._fleet_of(iso.cfg, listed) == "p"
    assert runs._fleet_of(iso.cfg, "nobody") is None
    rec = runs.start(iso.cfg, World(iso.cfg), name="lane-in", fleet="f", argv=["true"])
    assert runs._fleet_of(iso.cfg, "lane-in") == "f"
    assert runs.inside_lane(iso.cfg, "lane-in")  # the record's pid is this very process
    assert not runs.inside_lane(iso.cfg, "nobody")
    path = os.path.join(iso.cfg.run_dir, rec["uuid"] + ".json")
    other = subprocess.Popen(["sleep", "30"])
    try:
        write_json_atomic(
            path, {**rec, "pid": other.pid, "pid_start": "", "pid_ticks": proc_start(other.pid)}
        )
        assert not runs.inside_lane(iso.cfg, "lane-in")  # alive, but not our ancestor
    finally:
        other.kill()
        other.wait()


def test_run_09_a_lane_name_is_the_callers_own_or_free(iso, monkeypatch):
    me = iso.name("runner")
    iso.raw_session(me)
    iso.write_mapping(me, fleet="mine")
    iso.run_in(me, "run", "--fleet", "mine", "--name", me, "--", "true", check=0)
    assert [r["name"] for r in _records(iso)] == [me]
    # the sender written for a human without CCT_HUMAN
    r = iso.run("run", "--fleet", "f", "--name", "human-cli", "--", "true", check=EXIT_USAGE)
    assert "reserved sender" in r.stderr
    # an agent of another host, as the replica lists it
    far = iso.name("far")
    monkeypatch.setattr(
        remotels, "remote_agents", lambda cfg, name="": [{"name": far}] if name == far else []
    )
    with pytest.raises(CctError, match="on another host"):
        runs.start(iso.cfg, World(iso.cfg), name=far, fleet="f", argv=["true"])
    # another caller's open lane
    iso.run_in(me, "run", "--fleet", "mine", "--name", "lane-mine", "--", "true", check=0)
    rec = next(r for r in _records(iso) if r["name"] == "lane-mine")
    path = os.path.join(iso.cfg.run_dir, rec["uuid"] + ".json")
    write_json_atomic(
        path,
        {
            **rec,
            "ended_at": "",
            "pid": os.getpid(),
            "pid_start": "",
            "pid_ticks": proc_start(os.getpid()),
        },
    )
    with pytest.raises(CctError, match="an open lane"):
        runs.start(iso.cfg, World(iso.cfg), name="lane-mine", fleet="f", argv=["true"])


def test_run_10_no_new_name_has_the_form_of_a_uuid(iso):
    posing = "0f8fad5b-d9cb-469f-a165-70867728950e"
    old = iso.name("plain")
    iso.raw_session(old)
    iso.write_mapping(old)
    for argv in (
        (posing, "--detach"),
        ("rename", old, posing),
        ("run", "--fleet", "f", "--name", posing, "--", "true"),
    ):
        r = iso.run(*argv, check=None)
        assert r.returncode != 0 and ("form of a" in r.stderr or "reserved sender" in r.stderr)
    assert iso.read_mapping(old) and not _records(iso)
