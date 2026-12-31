"""`cct move` end to end on two file-mode hosts (Fable lane 4, implicit invariants; theme 20).

A move is five steps on two machines: copy the folder and the transcript, stop the source, give
up the name here (a tombstone that says where it went), spawn there with `--id`, verify. Until
now only the pieces were run. Here the real `move.run` runs whole, between two hosts that are
two home folders: the hop (`remote.run`) is a function that runs the TARGET's own `cct` spawn in
this process, a shell command for the target runs under the target's HOME, and rsync is the real
rsync through an ssh that runs locally. Only the pane, the launch confirm and the titler are
stubbed, as everywhere in this lane; `ls`, `peek`, `kill` and `send` on the target answer from
the set of live names.

Over generated programs of moves (a live or a stopped source, verified by a reply or `--dormant`,
names that exist on one host, on the wrong host, or on both as two different agents):

  W1  AN ACCEPTED MOVE IS WHOLE: the name is active on the target with the same conversation
      and nowhere else; the source holds a tombstone that names the target; the transcript on
      the target has the bytes it had here; the folder's files are there. It runs on the target
      exactly when the move was not `--dormant`, and no longer here.
  W2  A REFUSED MOVE CHANGES NOTHING: both hosts show the names, conversations and running
      agents they showed before. When the target refuses the NAME, a running source is never
      stopped: the preflight asks before the kill.
  W3  ONE CONVERSATION, ONE HOST: at no step is a conversation active on both hosts, or running
      on a host where it is not active.
  W4  NOTHING IS DELETED: the source folder and the source transcript are still there.

Three counterexamples, the last three tests (strict xfail; write-up with the runs in
reviews/FABLE-INVARIANTS-2026-12-23.md, section "Session 6"):

  X9  (session 3, now run through `cct move` itself) A conversation that moved away cannot come
      back on a file-mode host: the target's preflight says yes, a running source is stopped,
      the target's spawn is refused by the tombstone its own guard has just set aside, and the
      source is started again. Every later try ends the same way.
  X24 The preflight asks the target about the NAME only. A target that cannot LAUNCH the agent
      (here: it does not have the agent's account) also answers yes, so a running agent is
      stopped for a move that cannot succeed, and started again.

  X25 A move onto a host that has ANOTHER agent of the same name is not refused unless both are
      running. The other agent stopped: its name is given the moved conversation and its own
      conversation has no name any more. The other agent running, the source stopped: the move
      reports success, sends its probe to the other agent, and the moved conversation is a
      tombstone here and no name there; with `--dormant` it also stops the other agent.

The programs leave out a move back (X9) and a move onto another agent's name unless both run
(X25). DB mode is not run here: it needs a primary next to the two hosts (session 5, theme 17,
has that harness for the identity verbs), and there a name is active on one host only.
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
HOSTS = ("box-a", "box-b")
UUIDS = [f"{n}{n}{n}{n}{n}{n}{n}{n}-1111-4111-8111-111111111111" for n in (1, 2, 3, 4)]
# who starts where: `a` on box-a, `b` on box-b, and two different agents named `c`
BORN = {("box-a", "a"): UUIDS[0], ("box-b", "b"): UUIDS[1],
        ("box-a", "c"): UUIDS[2], ("box-b", "c"): UUIDS[3]}  # fmt: skip
STEP = st.tuples(
    st.sampled_from(["a", "b", "c"]), st.sampled_from(HOSTS), st.booleans(), st.booleans()
)
FEWER = settings(max_examples=max(8, settings.default.max_examples // 3))


@pytest.fixture(scope="module")
def home(tmp_path_factory):
    return tmp_path_factory.mktemp("move")


class _Tmux:
    """tmux as a set of live names: nobody is attached, no pane can be asked who it is."""

    def __init__(self, live):
        self.live = live

    def has_human_client(self, _name):
        return False

    def display(self, _name, _fmt):
        return ""

    def has_session(self, name):
        return name in self.live

    def pane_dead(self, _name):
        return False

    def run(self, *argv, **_kw):
        return CP(argv, 1, "", "")


class _World(World):
    """The real world of one host over that set."""

    def __init__(self, cfg):
        self.cfg, self.tmux = cfg, _Tmux(cfg.live)

    def has_live(self, name):
        return name in self.cfg.live

    def live_names(self):
        return sorted(self.cfg.live)


class _Net:
    """Two hosts and the wire between them."""

    def __init__(self, home):
        root = home / f"w{next(_seq)}"
        self.hosts, self.kills = {}, []
        for label in HOSTS:
            d = root / label
            (d / "work").mkdir(parents=True)
            env = {"HOME": str(d), "CCT_ROOT": str(d / "Agent"), "CCT_DIR": str(d / "cct")}
            env |= {"CCT_TEST_MODE": "1", "CCT_PTY_DEFAULT": "off", "PATH": os.environ["PATH"]}
            cfg = Config.from_env(env)
            object.__setattr__(cfg, "live", set())
            self.hosts[label] = cfg
        self.ssh = root / "ssh"
        self.ssh.write_text('#!/bin/sh\nshift\nexec "$@"\n')
        self.ssh.chmod(0o755)

    def agent(self, label, name, uuid, **fields):
        """A stopped agent with a folder, a file in it and one turn of conversation."""
        cfg = self.hosts[label]
        cwd = os.path.join(cfg.env["HOME"], "work", f"{name}-{uuid[:2]}")
        os.makedirs(cwd)
        with open(os.path.join(cwd, "notes.txt"), "w") as fh:
            fh.write(f"{name} on {label}\n")
        jf = transcripts.transcript_path(cfg, cwd, uuid)
        os.makedirs(os.path.dirname(jf))
        with open(jf, "w") as fh:
            row = {"type": "user", "sessionId": uuid, "cwd": cwd, "timestamp": "2026-10-04T00"}
            fh.write(json.dumps(row) + "\n")
        mapping.upsert(cfg, name, cwd=cwd, uuid=uuid, engine="claude", **fields)

    def run(self, _cfg, host, args, **_kw):
        """`cct <args>` on `host`: the spawn is the target's real one, the rest reads `live`."""
        cfg = self.hosts[host]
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

    def sh(self, _cfg, host, script, **_kw):
        """A shell command on `host`: this machine, with the target's HOME and its name."""
        env = {**os.environ, "HOME": self.hosts[host].env["HOME"]}
        script = script.replace("hostname;", f"echo {host};")
        return subprocess.run(
            ["bash", "-c", script], capture_output=True, text=True, check=False, env=env
        )

    def kill(self, cfg, _world, name):
        self.kills.append(name)
        cfg.live.discard(name)
        return 0

    def move(self, src, name, *, live=False, **flags):
        """`cct move <name> <the other host> --apply` said on `src`. True: moved."""

        def pane(cfg, _world, launched, *_a, **_k):
            cfg.live.add(launched)

        cfg = self.hosts[src]
        cfg.live.symmetric_difference_update({name} if live != (name in cfg.live) else ())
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
                    cfg, _World(cfg), [name], _other(src), apply=True, sleep=lambda _s: None,
                    out=quiet, **flags,
                )  # fmt: skip
            except CctError:
                return False
        return rc == 0

    def view(self):
        """Per host: active names, tombstones with where they point, and what runs."""
        out = {}
        for label, cfg in self.hosts.items():
            active = {n: mapping.load(cfg, n)["uuid"] for n in mapping.all_names(cfg)}
            gone = {}
            for n in mapping.archived_names(cfg):
                m = mapping.load_archived(cfg, n)
                gone[n] = (m["uuid"], m["archive"].get("moved_to", ""))
            out[label] = (active, gone, sorted(cfg.live))
        return out


def _other(label):
    return HOSTS[1 - HOSTS.index(label)]


def _files(cfg, name):
    """What a host has of an agent: its folder's files and its transcript's bytes."""
    m = mapping.load(cfg, name) or mapping.load_archived(cfg, name)
    with open(transcripts.find_transcript(cfg, m["uuid"]), "rb") as fh:
        return sorted(os.listdir(m["cwd"])), fh.read()


def _one_host_each(view):
    """W3: no conversation is active on both hosts; what runs on a host is active there."""
    (a, _, live_a), (b, _, live_b) = view[HOSTS[0]], view[HOSTS[1]]
    return not set(a.values()) & set(b.values()) and set(live_a) <= set(a) and set(live_b) <= set(b)


@FEWER
@given(st.lists(STEP, max_size=5))
@example([("a", "box-b", True, False), ("a", "box-a", True, False), ("b", "box-b", False, True),
          ("c", "box-a", True, False), ("c", "box-a", False, False), ("a", "box-b", True, False),
          ("c", "box-a", True, True)])  # fmt: skip
def test_w1_to_w4_a_move_is_whole_or_changes_nothing(home, steps):
    net = _Net(home)
    for (label, name), uuid in BORN.items():
        net.agent(label, name, uuid)
    net.hosts["box-b"].live.add("c")
    for name, src, wake, dormant in steps:
        cfg, target = net.hosts[src], net.hosts[_other(src)]
        before = net.view()
        here = name in before[src][0]
        if here and name in before[_other(src)][1]:
            continue  # a move back: X9, the xfail test below
        live = wake and here
        clash = name in before[_other(src)][0]
        if here and clash and not (live and name in before[_other(src)][2]):
            continue  # onto another agent's name, not both running: X25, the xfail test below
        had = _files(cfg, name) if here else None
        net.kills.clear()
        moved = net.move(src, name, live=live, dormant=dormant)
        after = net.view()
        assert moved == (here and not clash and not (live and dormant)), (name, src)
        assert _one_host_each(after), (name, src)  # W3
        if not moved:
            ran = set(before[src][2])  # the step itself woke or stopped the source first
            before[src][2][:] = sorted(ran | {name} if live else ran - {name})
            assert (after, net.kills) == (before, []), (name, src)  # W2
            continue
        uuid = before[src][0][name]
        assert after[src][1][name] == (uuid, _other(src)), (name, src)  # W1: the tombstone
        assert name not in after[src][0] and after[_other(src)][0][name] == uuid
        assert (name in after[_other(src)][2], name in after[src][2]) == (not dormant, False)
        assert _files(target, name) == had == _files(cfg, name), (name, src)  # W1 and W4


@pytest.mark.xfail(strict=True, reason="X9: a file-mode host refuses the conversation it sent away")
@pytest.mark.parametrize("live", [False, True])
def test_x9_a_conversation_that_moved_away_can_move_back(home, live):
    net = _Net(home)
    net.agent("box-a", "a", UUIDS[0])
    assert net.move("box-a", "a", live=live)
    back = net.move("box-b", "a", live=live, merge=True)  # the folder is there already: --merge
    assert (back, net.kills.count("a")) == (True, 2 * live)


@pytest.mark.xfail(strict=True, reason="X24: the preflight does not ask what the launch needs")
def test_x24_a_running_agent_is_not_stopped_for_a_move_the_target_cannot_take(home):
    net = _Net(home)
    net.agent("box-a", "a", UUIDS[0], account="zz")
    creds = os.path.join(net.hosts["box-a"].env["HOME"], ".claude-zz", ".credentials.json")
    os.makedirs(os.path.dirname(creds))
    with open(creds, "w") as fh:  # box-a has the account, box-b does not
        fh.write("{}")
    before = net.view()
    moved = net.move("box-a", "a", live=True)
    before["box-a"][2][:] = ["a"]
    assert (moved, net.view(), net.kills) == (False, before, [])


@pytest.mark.xfail(strict=True, reason="X25: a move takes over another agent's name on the target")
@pytest.mark.parametrize(("dormant", "other_runs"), [(False, False), (False, True), (True, True)])
def test_x25_a_move_onto_another_agents_name_is_refused(home, dormant, other_runs):
    net = _Net(home)
    net.agent("box-a", "c", UUIDS[2])
    net.agent("box-b", "c", UUIDS[3])
    net.hosts["box-b"].live.update({"c"} if other_runs else ())
    before = net.view()
    moved = net.move("box-a", "c", dormant=dormant)
    assert (moved, net.view()) == (False, before)
