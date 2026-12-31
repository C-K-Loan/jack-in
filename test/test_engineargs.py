"""`cct engine-args`: the Remote Control flag, human-only, re-applied on every resume.

The engine is a fake that records the argv it was started with and becomes the dummy engine.
"""

from __future__ import annotations

import glob
import io
import json
import os
import socket

import pytest
from conftest import DUMMY, wait_for

from cct import cli, engineargs, lifecycle, mapping, privacy
from cct.errors import EXIT_BLOCKED, EXIT_FAILED, EXIT_OK, EXIT_USAGE, CctError
from cct.resolve import Resolution, SpawnArgs, World, resolve

FAKE = """#!/usr/bin/env python3
import json, os, sys
with open({log!r}, "a") as fh:
    fh.write(json.dumps(sys.argv[1:]) + "\\n")
os.execv({dummy!r}, [{dummy!r}, *sys.argv[1:]])
"""


def recording(iso):
    """Make iso's claude the argv recorder; returns a reader of the argvs so far."""
    log = os.path.join(iso.state_dir, "argv.jsonl")
    fake = os.path.join(iso.state_dir, "fake-claude")
    with open(fake, "w") as fh:
        fh.write(FAKE.format(log=log, dummy=DUMMY))
    os.chmod(fake, 0o755)
    iso.env["CCT_ENGINE_CMD_CLAUDE"] = fake

    def argvs():
        if not os.path.exists(log):
            return []
        with open(log) as fh:
            return [json.loads(line) for line in fh]

    return argvs


def next_launch(argvs, seen):
    wait_for(lambda: len(argvs()) > seen, desc="the engine to start")
    return argvs()[-1]


def flags(argv):
    return [a for a in argv if a.startswith("--remote-control")]


def verb(iso, *args):
    out = io.StringIO()
    rc = engineargs.command(iso.cfg, World(iso.cfg), list(args), out)
    return rc, out.getvalue()


def agent(iso, suffix="rc"):
    name = iso.name(suffix)
    iso.run(name, "--detach", check=0)
    iso.wait_ready(name)
    return name


def test_ea_01_the_flag_comes_back_with_every_resume_on_the_same_conversation(iso, human_caller):
    argvs = recording(iso)
    name = agent(iso)
    uuid = mapping.load(iso.cfg, name)["uuid"]
    assert flags(argvs()[-1]) == []
    rc, said = verb(iso, name, "--set", "--remote-control")
    assert rc == EXIT_OK and "next restart on" in said and len(argvs()) == 1  # restarts nothing
    assert verb(iso, name) == (EXIT_OK, "--remote-control\n")

    def resumed(*how):
        seen = len(argvs())
        iso.run(*how, check=0)
        argv = next_launch(argvs, seen)
        iso.wait_ready(name)
        assert argv[argv.index("--resume") + 1] == uuid
        return flags(argv)

    wanted = [f"--remote-control={name}"]
    assert resumed("restart", name) == wanted
    iso.run("kill", name, check=0)
    assert resumed(name, "--detach") == wanted
    iso.kill_server()  # the crash or reboot: nothing of the session is left
    assert resumed(name, "--detach") == wanted

    fork = iso.name("fork")  # a fork never gets it
    seen = len(argvs())
    iso.run("branch", "t", "--from", name, "--as", fork, "--no-brief", check=0)
    assert flags(next_launch(argvs, seen)) == []
    assert not engineargs.record(mapping.load(iso.cfg, fork))

    new = iso.name("moved")  # no name given: the agent's present name
    iso.run("rename", name, new, check=0)
    seen = len(argvs())
    iso.run("restart", new, check=0)
    assert flags(next_launch(argvs, seen)) == [f"--remote-control={new}"]


def test_ea_02_an_agent_can_neither_set_nor_clear_it(iso):
    recording(iso)
    name = agent(iso)
    refused = iso.run("engine-args", name, "--set", "--remote-control")
    assert refused.returncode == EXIT_BLOCKED and "only the human" in refused.stderr
    assert iso.run("engine-args", name, "--clear").returncode == EXIT_BLOCKED
    other = iso.name("child")
    spawned = iso.run(other, "--new", "--detach", "--engine-arg=--remote-control")
    assert spawned.returncode == EXIT_BLOCKED and mapping.load(iso.cfg, other) is None
    assert not engineargs.record(mapping.load(iso.cfg, name))
    shown = iso.run("engine-args", name, check=0)
    assert shown.stdout == "(none)\n"
    with open(os.path.join(iso.cct_dir, "isolation-audit.jsonl")) as fh:
        assert [json.loads(x)["verdict"] for x in fh] == ["refused"] * 3


def test_ea_03_the_human_spawns_with_it_and_a_new_conversation_drops_it(
    iso, human_caller, monkeypatch, capsys
):
    argvs = recording(iso)
    monkeypatch.setattr(lifecycle, "_spawn_detached", lambda *a, **k: None)
    cfg, name = iso.cfg, iso.name("born")

    def spawn(**kw):
        sa = SpawnArgs(positionals=[name], detach=True, **kw)
        world = World(cfg)
        lifecycle.create_session(cfg, world, resolve(cfg, world, sa), sa)

    spawn(force_new=True, engine_arg="--remote-control=voice-master", cwd=iso.agent_root)
    assert flags(next_launch(argvs, 0)) == ["--remote-control=voice-master"]
    rec = engineargs.record(mapping.load(cfg, name))
    assert rec == {
        "flag": "--remote-control=voice-master",
        "account": "a",
        "host": socket.gethostname(),
        "private": False,
    }
    iso.wait_ready(name)
    capsys.readouterr()
    for argv, rows in ((["ls"], 1), (["ls", "--table"], 1), (["ls", "--plain"], 1)):
        assert iso.run(*argv, check=0).stdout.count("[remote-control]") == rows, argv
    live = json.loads(iso.run("ls", "--json", check=0).stdout)["live"]
    assert live[0]["engine_args"] == "--remote-control=voice-master"

    iso.run("kill", name, check=0)
    with pytest.raises(CctError, match="is for a new agent"):
        spawn(engine_arg="--remote-control")
    for argv in (["ls"], ["ls", "--table"]):
        assert "[remote-control]" in iso.run(*argv, check=0).stdout, argv
    dormant = json.loads(iso.run("ls", "--json", check=0).stdout)["dormant"]
    assert dormant[0]["engine_args"] == "--remote-control=voice-master"

    seen = len(argvs())
    iso.run("restart", name, "--fresh", check=0)  # a new engine on the same conversation
    assert flags(next_launch(argvs, seen)) == ["--remote-control=voice-master"]
    iso.run("kill", name, check=0)
    for path in glob.glob(f"{iso.projects_dir}/*/*.jsonl"):
        os.remove(path)  # the sandbox's own: a record whose conversation is gone
    seen = len(argvs())
    iso.run(name, "--new", "--detach", check=0)  # a new conversation under the old name
    assert flags(next_launch(argvs, seen)) == []
    assert not engineargs.record(mapping.load(cfg, name))


def test_ea_04_clear_and_a_switch_that_stays_in_place(iso, human_caller, monkeypatch):
    recording(iso)
    name = agent(iso)
    verb(iso, name, "--set", "--remote-control")
    asked = []
    monkeypatch.setattr(engineargs, "launch", lambda cfg, rec, **kw: asked.append(rec) or [])
    lifecycle.switch(iso.cfg, World(iso.cfg), name, "a", dry_run=True)
    assert [r["flag"] for r in asked] == ["--remote-control"]
    assert verb(iso, name, "--clear")[0] == EXIT_OK
    assert verb(iso, name) == (EXIT_OK, "(none)\n")
    with open(os.path.join(iso.cct_dir, "messages.jsonl")) as fh:
        rows = [json.loads(x) for x in fh]
    said = [r["text"] for r in rows if r.get("kind") == "engine-args"]
    assert said == ["engine flag: --remote-control", "engine flag: cleared"]


@pytest.mark.parametrize(
    "value",
    [
        "--dangerously-skip-permissions",
        "--settings=/tmp/x.json",
        "--remote-controlx",
        "--remote-control=",
        "--remote-control=-p",
        "--remote-control=a b",
        "--remote-control=a --model=x",
        "remote-control",
    ],
)
def test_ea_05_anything_else_is_refused(value):
    with pytest.raises(CctError) as e:
        engineargs.parse(value)
    assert e.value.exit_code == EXIT_USAGE


def launched(iso, rec, **over):
    kw = {"name": "n", "engine": "claude", "fleet": "f", "cwd": "", "account": "", **over}
    return engineargs.launch(iso.cfg, rec, **kw)


def stored(**over):
    return {
        "flag": "--remote-control",
        "account": "a",
        "host": socket.gethostname(),
        "private": False,
        **over,
    }


def test_ea_06_what_a_launch_leaves_out_it_says(iso, monkeypatch, capsys):
    ok = ["--remote-control=n"]
    assert launched(iso, stored()) == ok and launched(iso, {}) == []
    assert capsys.readouterr().err == ""

    def left_out(why, rec, **over):
        assert launched(iso, rec, **over) == []
        err = capsys.readouterr().err
        assert "starts WITHOUT --remote-control" in err and why in err, err

    left_out("not allowed", stored(flag="--dangerously-skip-permissions"))
    left_out("name", stored(flag="--remote-control=-p"))
    left_out("runs codex", stored(), engine="codex")
    left_out("not 'b'", stored(), account="b")
    left_out("on host 'elsewhere'", stored(host="elsewhere"))
    monkeypatch.setattr(engineargs, "_in_cell", lambda *a: True)
    left_out("cell agent", stored())
    monkeypatch.setattr(engineargs, "_in_cell", lambda *a: False)
    monkeypatch.setattr(privacy, "undecided", lambda cfg: True)  # a lost private list
    left_out("private now", stored())
    assert launched(iso, stored(private=True)) == ok


def test_ea_08_another_conversation_under_the_name_is_a_new_one():
    res, prev = Resolution("n", "resume"), {"uuid": "u1"}
    assert not lifecycle._other_conversation(res, SpawnArgs(), prev)
    assert not lifecycle._other_conversation(res, SpawnArgs(id_uuid="u1"), prev)
    assert lifecycle._other_conversation(res, SpawnArgs(id_uuid="u2"), prev)
    assert lifecycle._other_conversation(Resolution("n", "fresh"), SpawnArgs(), prev)


def test_ea_07_the_verb_refuses_what_it_cannot_read(iso, human_caller):
    for bad in ([], ["--clear"], ["h:n"], ["n", "--set"], ["n", "--what"]):
        with pytest.raises(CctError) as e:
            verb(iso, *bad)
        assert e.value.exit_code == EXIT_USAGE, bad
    with pytest.raises(CctError) as e:
        verb(iso, iso.name("nobody"))
    assert e.value.exit_code == EXIT_FAILED
    two = cli.parse_spawn_args(["x", "--engine-arg", "--remote-control=a"])
    one = cli.parse_spawn_args(["x", "--engine-arg=--remote-control=a"])
    assert one.engine_arg == two.engine_arg == "--remote-control=a"
    assert engineargs.record(None) == {} and engineargs.record({"engine_args": ["x"]}) == {}
