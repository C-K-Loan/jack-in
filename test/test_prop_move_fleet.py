"""`cct move --many` / `--fleet` end to end on two file-mode hosts (Fable lane 4, theme 22).

One run moves several agents: "a failure on one is reported and the rest still go" (`move.run`),
members that share a folder share ONE copy of it (`_shared_copy`), and the run ends with a
summary line per agent. Until now a run of several was tested with the single move stubbed out.
Here the real `move.run` runs whole between two hosts that are two home folders (the hop is a
function that runs the TARGET's own `cct` spawn in this process, a shell command for the target
runs under the target's HOME, rsync is the real rsync through an ssh that runs locally; only the
pane, the launch confirm and the titler are stubbed).

Over generated fleets (up to four members in two folders, some running, some that the target
cannot take because it holds that name archived for another conversation, a name that does not
exist, the names given in any order or read from the fleet, `--dormant`, `--set-fleet`):

  F1  THE SUMMARY IS WHAT THE HOSTS HOLD: a member reported "moved" is active on the target with
      its conversation, a tombstone here that names the target, running there exactly when the
      run was not `--dormant`; a member reported "NOT moved" is on both hosts as it was. The
      exit code is 0 exactly when every member moved.
  F2  THE REST STILL GO: a member moves exactly when it would move alone (it is here and the
      target can take its name), whatever happened to the members before it.
  F3  ONE COPY OF A SHARED FOLDER: after the run the target folder holds the file of every
      member of that folder, nothing on the target was moved aside, nothing here was deleted.
  F4  ONE CONVERSATION, ONE HOST, at the end of every run.
  F5  A `--dormant` run with a running member is refused whole: nothing changes, nobody stops.
  F6  `--set-fleet` puts every moved member into that fleet on the target; without it each keeps
      its own.

Two counterexamples, the last two tests (strict xfail; write-up with the runs in
reviews/FABLE-INVARIANTS-2026-12-23.md, section "Session 7"):

  X28 The first member of a folder is refused by the target AFTER its folder was copied. The run
      only remembers a copy once its member has landed, so every later member of that folder is
      refused too: "already exists and it already holds files ... rsync over it would mix the
      two". One bad member stops its whole folder.
  X29 A member whose folder is INSIDE another member's folder, moved first (`--fleet` sorts by
      name), creates the parent folder on the target; the parent's member is then refused for
      the same reason. The same two names in the other order both move.

The generated fleets leave both out (no nested folders; a member the target cannot take is never
the first of a folder that others share).
"""

import contextlib
import io
import itertools
import json
import os
import subprocess
from unittest import mock

import proptest_gens  # noqa: F401  (registers and loads the gate / deep profile)
import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from cct import cli, lifecycle, mapping, remote, transcripts
from cct import move as M
from cct.config import Config
from cct.errors import CctError
from cct.resolve import World

CP = subprocess.CompletedProcess
_seq = itertools.count()
NAMES = ("m1", "m2", "m3", "m4")
UUIDS = {n: f"{n[1] * 8}-1111-4111-8111-111111111111" for n in NAMES}
# a member: (folder, runs, the target holds its name archived)
MEMBER = st.tuples(st.sampled_from(["s", "t"]), st.booleans(), st.booleans())
FLEET = st.tuples(
    st.lists(MEMBER, min_size=1, max_size=4),
    st.permutations([*NAMES, "ghost"]),  # the order the names are given in
    st.sampled_from(["many", "fleet", "dormant", "set-fleet"]),
)
FEWER = settings(max_examples=max(8, settings.default.max_examples // 3))


@pytest.fixture(scope="module")
def home(tmp_path_factory):
    return tmp_path_factory.mktemp("fleet")


class _Tmux:
    """tmux as a set of live names: nobody is attached, no pane can be asked who it is."""

    def __init__(self, live):
        self.live = live

    def list_session_names(self):
        return sorted(self.live)

    def has_human_client(self, _name):
        return False

    def display(self, _name, _fmt):
        return ""

    def run(self, *argv, **_kw):
        return CP(argv, 1, "", "")


class _World(World):
    """The real world of one host over that set."""

    def __init__(self, cfg):
        self.cfg, self.tmux = cfg, _Tmux(cfg.live)

    def has_live(self, name):
        return name in self.cfg.live


class _Net:
    """box-a (where the fleet is), box-b (where it goes) and the wire between them."""

    def __init__(self, home):
        root = home / f"w{next(_seq)}"
        self.kills, self.said = [], ""
        for label in ("box-a", "box-b"):
            d = root / label
            (d / "work").mkdir(parents=True)
            env = {"HOME": str(d), "CCT_ROOT": str(d / "Agent"), "CCT_DIR": str(d / "cct")}
            env |= {"CCT_TEST_MODE": "1", "CCT_PTY_DEFAULT": "off", "PATH": os.environ["PATH"]}
            cfg = Config.from_env(env)
            object.__setattr__(cfg, "live", set())
            setattr(self, label[-1], cfg)
        self.ssh = root / "ssh"
        self.ssh.write_text('#!/bin/sh\nshift\nexec "$@"\n')
        self.ssh.chmod(0o755)

    def agent(self, cfg, name, uuid, folder, **fields):
        """A stopped agent in work/<folder> with a file of its own and one turn of conversation."""
        cwd = os.path.join(cfg.env["HOME"], "work", folder)
        os.makedirs(cwd, exist_ok=True)
        with open(os.path.join(cwd, f"{name}.txt"), "w") as fh:
            fh.write(f"{name}\n")
        jf = transcripts.transcript_path(cfg, cwd, uuid)
        os.makedirs(os.path.dirname(jf), exist_ok=True)
        with open(jf, "w") as fh:
            row = {"type": "user", "sessionId": uuid, "cwd": cwd, "timestamp": "2026-10-04T00"}
            fh.write(json.dumps(row) + "\n")
        mapping.upsert(cfg, name, cwd=cwd, uuid=uuid, engine="claude", **fields)

    def taken(self, name):
        """box-b holds `name` archived, for a conversation of its own: it will refuse the name."""
        self.agent(self.b, name, "9" + UUIDS[name][1:], f"own-{name}")
        mapping.archive_mapping(self.b, name, check=lambda _m: None)

    def run(self, _cfg, _host, args, **_kw):
        """`cct <args>` on box-b: the spawn is the target's real one, the rest reads `live`."""
        cfg = self.b
        if args[0] in ("--version", "db"):  # `db pull` on a file-mode host: nothing to pull
            return CP(args, 0, "cct 9.9.9\n", "")
        if args[0] == "ls":
            return CP(args, 0, "\n".join({*mapping.all_names(cfg), *cfg.live}) + "\n", "")
        if args[0] in ("peek", "kill", "send"):
            name = args[args.index("--") + 1]
            up = name in cfg.live
            if args[0] == "kill":
                cfg.live.discard(name)
            return CP(args, 0 if up else 1, "", "")
        err = io.StringIO()
        try:
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
                rc = cli.cmd_spawn(cfg, list(args))
        except CctError as e:
            return CP(args, e.exit_code, "", err.getvalue() + str(e))
        return CP(args, rc, "", err.getvalue())

    def sh(self, _cfg, _host, script, **_kw):
        """A shell command on box-b: this machine, with the target's HOME and its name."""
        env = {**os.environ, "HOME": self.b.env["HOME"]}
        script = script.replace("hostname;", "echo box-b;")
        return subprocess.run(
            ["bash", "-c", script], capture_output=True, text=True, check=False, env=env
        )

    def kill(self, cfg, _world, name):
        self.kills.append(name)
        cfg.live.discard(name)
        return 0

    def move(self, names, **flags):
        """`cct move --many <names> box-b --apply` said on box-a: its exit code."""

        def pane(cfg, _world, launched, *_a, **_k):
            cfg.live.add(launched)

        quiet = io.StringIO()
        with (
            mock.patch.object(remote, "run", self.run),
            mock.patch.object(remote, "ssh_prefix", return_value=[str(self.ssh)]),
            mock.patch.object(M, "_sh", self.sh),
            mock.patch.object(M, "remote_kill", self.kill),
            mock.patch.object(M.monitor, "classify", return_value="idle"),
            mock.patch.object(cli, "World", _World),
            mock.patch.object(cli, "_spawned_detached", return_value=0),
            mock.patch.object(lifecycle, "_launch_pane", pane),
            mock.patch.object(lifecycle, "_confirm_steps", return_value=iter(())),
            mock.patch.object(lifecycle, "_spawn_titler", return_value=None),
            contextlib.redirect_stdout(quiet),
            contextlib.redirect_stderr(quiet),
        ):
            try:
                rc = M.run(
                    self.a, _World(self.a), names, "box-b", apply=True, sleep=lambda _s: None,
                    out=quiet, **flags,
                )  # fmt: skip
            except CctError as e:
                rc = e.exit_code
        self.said = quiet.getvalue()
        return rc

    def view(self):
        """Per host: active names, tombstones with where they point, and what runs."""
        out = []
        for cfg in (self.a, self.b):
            active = {n: mapping.load(cfg, n)["uuid"] for n in mapping.all_names(cfg)}
            gone = {}
            for n in mapping.archived_names(cfg):
                m = mapping.load_archived(cfg, n)
                gone[n] = (m["uuid"], m["archive"].get("moved_to", ""))
            out.append((active, gone, sorted(cfg.live)))
        return out

    def summary(self):
        """The run's own last word on each agent: {name: moved?}."""
        lines = self.said.split("cct move: summary for ")[-1].splitlines()[1:-1]
        return {ln.split(":")[0].strip(): ln.split(": ")[1] == "moved" for ln in lines}

    def folder(self, cfg, folder):
        """The names in work/<folder> on a host, an aside folder next to it included."""
        work = os.path.join(cfg.env["HOME"], "work")
        aside = [d for d in os.listdir(work) if d.startswith(f"{folder}.")]
        return sorted(os.listdir(os.path.join(work, folder))), aside


def _first_of_a_shared_folder(members, order, name):
    """X28's ground: nobody of `name`'s folder was given before it, somebody is given after."""
    mine = [n for n in order if n in members and members[n][0] == members[name][0]]
    return mine[0] == name and len(mine) > 1


@FEWER
@given(FLEET)
@example(([("s", False, False), ("s", True, True), ("t", False, True), ("s", True, False)],
          ["m1", "ghost", "m2", "m3", "m4"], "many"))  # fmt: skip
@example(([("s", False, False), ("t", False, False)], ["m2", "m1", "ghost", "m3", "m4"], "fleet"))
@example(([("s", True, False), ("s", False, False)], ["m2", "m1", "ghost", "m3", "m4"], "dormant"))
@example(([("s", False, False), ("s", False, True)], ["m1", "m2", "ghost", "m3", "m4"], "dormant"))
@example(([("t", True, False), ("s", False, True)], ["m1", "m2", "ghost", "m3", "m4"], "set-fleet"))
@example(([("s", False, True), ("s", False, False)], ["m1", "m2", "ghost", "m3", "m4"], "many"))
@example(([("t", False, False)], ["m1", "m2", "ghost", "m3", "m4"], "fleet"))
def test_f1_to_f6_a_run_of_several_moves_each_member_on_its_own(home, fleet):
    made, order, how = fleet
    members = dict(zip(NAMES, made, strict=False))
    names = [n for n in order if n in members or n == "ghost"]
    names = sorted(members) if how == "fleet" else names  # `--fleet f`: its members, sorted
    if any(m[2] and _first_of_a_shared_folder(members, names, n) for n, m in members.items()):
        return  # X28, the xfail test below
    net = _Net(home)
    for name, (folder, runs, bad) in members.items():
        net.agent(net.a, name, UUIDS[name], folder, fleet="f")
        net.a.live.update({name} if runs else ())
        if bad:
            net.taken(name)
    before, flags = net.view(), {"dormant": how == "dormant"}
    flags |= {"set_fleet": "g"} if how == "set-fleet" else {}
    assert how != "fleet" or M.fleet_members(net.a, "f") == names, fleet
    rc = net.move(names, **flags)
    after = net.view()
    if how == "dormant" and before[0][2]:
        assert (rc, after, net.kills) == (1, before, []), fleet  # F5
        return
    want = {n: n in members and not members[n][2] for n in names}  # F2: as if alone
    told = net.summary() if len(names) > 1 else {names[0]: rc == 0}
    assert (told, rc == 0) == (want, all(want.values())), (fleet, net.said)  # F1, F2
    assert not set(after[0][0].values()) & set(after[1][0].values()), fleet  # F4
    for name, (folder, runs, _) in members.items():
        m = mapping.load(net.b, name) or {}
        if not want[name]:
            was = (before[0][0][name], name in before[0][2], before[1][1].get(name))
            assert (after[0][0].get(name), name in after[0][2], after[1][1].get(name)) == was
            assert not m and (name not in net.kills or runs), fleet  # F1: as it was
            continue
        uuid = before[0][0][name]
        assert (after[0][1][name], m["uuid"]) == ((uuid, "box-b"), uuid), fleet  # F1
        assert (name in after[1][2], name in after[0][2]) == (how != "dormant", False), fleet
        assert m["fleet"] == ("g" if how == "set-fleet" else "f"), fleet  # F6
        there, aside = net.folder(net.b, folder)
        here = [f"{n}.txt" for n in members if members[n][0] == folder]
        assert (there, aside, net.folder(net.a, folder)[0]) == (here, [], here), fleet  # F3


@pytest.mark.xfail(strict=True, reason="X28: a refused first member stops its whole folder")
@pytest.mark.parametrize("runs", [False, True])
def test_x28_a_member_the_target_refuses_does_not_stop_its_folder(home, runs):
    net = _Net(home)
    for name in ("m1", "m2", "m3"):
        net.agent(net.a, name, UUIDS[name], "s")
    net.taken("m1")
    net.a.live.update({"m1"} if runs else ())
    rc = net.move(["m1", "m2", "m3"])
    assert (rc != 0, net.summary()) == (True, {"m1": False, "m2": True, "m3": True})


@pytest.mark.xfail(
    strict=True, reason="X29: a member in a subfolder, moved first, blocks its parent"
)
def test_x29_the_order_of_the_names_does_not_decide_who_moves(home):
    said = []
    for order in (["m2", "m1"], ["m1", "m2"]):
        net = _Net(home)
        net.agent(net.a, "m1", UUIDS["m1"], "s/inner")
        net.agent(net.a, "m2", UUIDS["m2"], "s")
        said.append((net.move(order), net.summary()))
    assert said == [(0, {"m1": True, "m2": True})] * 2
