"""Bug-class properties: what `cct recover` says about an agent follows from the evidence on disk.

`recover.plan` is run over a generated fleet in the sandbox: real mapping files, real status
records, and for each agent any mix of the files a pty holder keeps (a process record naming dead
or running processes, socket, holder socket, modes file) and the clean-exit marker.

  V1  an agent with no pane and no surviving process, last seen live within the window, is listed;
      it reads as EXITED exactly when it is a pty agent whose holder left the clean-exit marker,
      and as CRASHED in every other case. The process record and the other pty files never
      change the verdict (#331: the verdict was "no process record", which is also what a
      SIGTERM, a reboot and an engine crash leave, so `--apply` revived no pty agent)
  V2  an agent with a pane is not listed, one whose recorded holder still runs is held and its
      files are never debris; debris is exactly the pty files of a record naming dead processes
  V3  clearing the debris (the first thing `--apply` does) changes no verdict (#331, review 3
      #2: a refused revive was demoted from crashed to exited on the next run)
  V4  an agent that stopped ITSELF leaves no status record, under its uuid or its name, so it is
      never listed as crashed (#246: the detached side of a self-kill kept the record and
      `--apply` revived an agent that had stopped on purpose)
"""

import itertools
import os
import time
from types import SimpleNamespace

import proptest_gens as g
import pytest
from conftest import FakeWorld, Iso
from hypothesis import example, given, settings
from hypothesis import strategies as st

from cct import lifecycle, procutil, ptyhost, recover, status
from cct.jsonio import write_json_atomic

HOUR = 3600
EXTRAS = (".sock", ".holder", ".modes.json")
_fleet = itertools.count()

AGENT = st.fixed_dictionaries(
    {
        "pty": st.booleans(),
        "uuid": st.booleans(),
        "state": st.sampled_from(["working", "waiting", "blocked", "idle", "done", ""]),
        "ago": st.sampled_from([60, 23 * HOUR, 25 * HOUR, 72 * HOUR]),
        "marker": st.booleans(),
        "record": st.sampled_from(["none", "dead", "running"]),
        "extras": st.sets(st.sampled_from(EXTRAS)),
        "pane": st.booleans(),
    }
)
CRASHED_PTY = {
    "pty": True,
    "uuid": True,
    "state": "idle",
    "ago": 60,
    "marker": False,
    "record": "none",
    "extras": set(),
    "pane": False,
}


@pytest.fixture(scope="module")
def box():
    box = Iso()
    yield box
    box.kill_server()


def _seed(box, agents):
    """Write the generated fleet; {name: (ident, agent)}."""
    cfg, n, fleet = box.cfg, next(_fleet), {}
    os.makedirs(cfg.pty_dir, exist_ok=True)
    me = os.getpid()
    pids = {"dead": (me, "1"), "running": (me, procutil.proc_start(me))}
    for i, agent in enumerate(agents):
        name = box.name(f"rv{n}x{i}")
        ident = f"u-rv{n}x{i}" if agent["uuid"] else name
        box.write_mapping(name, uuid=ident if agent["uuid"] else "", pty=agent["pty"])
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - agent["ago"]))
        status._write(cfg, ident, {"state": agent["state"], "updated_at": stamp})
        files = {*agent["extras"], *([".exited"] if agent["marker"] else [])}
        for suffix in sorted(files):
            open(os.path.join(cfg.pty_dir, ident + suffix), "w").close()
        if agent["record"] != "none":
            pid, start = pids[agent["record"]]
            rec = {"holder_pid": pid, "holder_start": start}
            write_json_atomic(ptyhost.record_path(cfg, ident), rec)
        fleet[name] = (ident, agent)
    return fleet


def _want(cfg, fleet):
    """(kind by listed name, held names, debris paths) by the rules in the module docstring."""
    kinds, held, debris = {}, set(), set()
    for name, (ident, a) in fleet.items():
        seen_live = bool(a["state"]) and a["state"] != "done" and a["ago"] < 24 * HOUR and a["uuid"]
        if a["record"] == "dead":
            debris |= {os.path.join(cfg.pty_dir, ident + s) for s in (".json", *a["extras"])}
        if a["pane"]:
            continue
        if a["record"] == "running":
            held |= {name} if seen_live else set()
        elif seen_live:
            kinds[name] = "exited" if a["pty"] and a["marker"] else "crashed"
    return kinds, held, debris


def _got(box, fleet):
    world = FakeWorld(box.cfg, live=[name for name, (_, a) in fleet.items() if a["pane"]])
    found = recover.plan(box.cfg, world)
    idents = {ident for ident, _ in fleet.values()}
    return (
        {e["name"]: e["kind"] for e in found["was_live"] if e["name"] in fleet},
        set(found["held"]) & set(fleet),
        {p for p in found["debris"] if os.path.basename(p).split(".")[0] in idents},
    )


@g.BUGPROP
@given(st.lists(AGENT, min_size=1, max_size=3))
@example([CRASHED_PTY, {**CRASHED_PTY, "marker": True}])  # 331: no record is not "exited"
@example([{**CRASHED_PTY, "record": "dead", "extras": {".sock"}}])  # review 3 #2
@example([{**CRASHED_PTY, "record": "running"}, {**CRASHED_PTY, "pane": True, "record": "dead"}])
def test_v1_v2_v3_the_verdict_follows_from_the_marker_and_survives_the_cleanup(box, agents):
    fleet = _seed(box, agents)
    kinds, held, debris = _want(box.cfg, fleet)
    assert _got(box, fleet) == (kinds, held, debris)  # V1, V2
    for path in debris:
        os.unlink(path)
    assert _got(box, fleet) == (kinds, held, set())  # V3


@settings(g.BUGPROP, max_examples=30)
@given(AGENT, st.booleans())
@example(CRASHED_PTY, False)  # 246
@example({**CRASHED_PTY, "uuid": False, "pty": False}, True)
def test_v4_an_agent_that_stopped_itself_leaves_no_record_to_revive(box, agent, legacy_record):
    fleet = _seed(box, [dict(agent, pane=False, record="none")])
    ((name, (ident, _)),) = fleet.items()
    if legacy_record:  # a record written before the mapping had its uuid
        status._write(box.cfg, name, {"state": "working", "updated_at": "2026-01-01T00:00:00Z"})
    world, killed = FakeWorld(box.cfg), []
    world.tmux = SimpleNamespace(kill_session=killed.append)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(lifecycle.time, "sleep", killed.append)  # the 0.3 s grace before the kill
        assert lifecycle.kill_exec(box.cfg, world, name) == 0
    assert killed == [0.3, name]
    assert status.record(box.cfg, name, ident) == {}
    assert _got(box, fleet)[0] == {}
