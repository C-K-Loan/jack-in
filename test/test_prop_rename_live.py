"""Renaming a live session (Fable lane 4, implicit invariants; theme: the pane and the mapping).

A live session has two names that must agree: the tmux session's and the mapping's. Every verb
finds the pane through the mapping's name and the mapping through the pane's (`cct <name>`
attaches when a pane has that name, and resumes the mapping otherwise; the guard against a second
engine on one conversation, `resolve.live_owner_of_uuid`, reads the mapping of each live pane).
`cct rename` moves the two in two steps: file mode the pane first, DB mode the mapping first (the
primary decides) and the pane after the answer. Nothing says what holds when the verb stops
between them. Stated against the real `rename.rename_session` on a replica host (real `dbq`,
`dbmappingmirror`, `db.apply_lines` on an in-process primary; the ssh transport is a function and
tmux is a dict), with the same program on a file-mode host as the oracle, over generated programs
of spawns, stops, pulls and renames, each rename with one generated mishap of its hop:

  M1  THE TWO MODES RENAME ALIKE. The same program is accepted or refused at the same steps and
      shows the same panes, names and conversations.
  M2  THE PANE IS THE MAPPING. After every step each live pane has a mapping under its own name,
      and the live owner of its conversation is that pane.
  M3  AN UNREACHED PRIMARY RENAMES NOTHING: the pane and the mapping keep the old name.
  M4  SAID AGAIN, IT IS FINISHED. Whatever the hop did (dropped once or twice past the commit,
      answer lost, writer killed after the commit): one drain, one pull and the same rename once
      more leave the pane and the mapping under the new name, and what the pane sends is
      attributed to the new name.

Two counterexamples, the last two tests (strict xfail: no fix PR yet; write-up with the repro in
reviews/FABLE-INVARIANTS-2026-12-23.md, section "Session 5"):

  X20 A conversation that runs in a pane is never started a second time: FALSE in DB mode once a
      rename committed on the primary and never reached the pane (answer lost: rc 9 "do NOT
      repeat it"; link dropped twice: rc 3; writer killed). The pane keeps the old name, the
      mapping has the new one, nothing but a repeated `cct rename` heals it, and `cct <new>`
      launches a second engine on the conversation.
  X21 A rename that stopped half way can be said again or taken back: FALSE in file mode. Killed
      between the pane and the mapping, both `cct rename <old> <new>` and `cct rename <new> <old>`
      are refused from then on.

Not covered here: the in-TUI title (`set_title`), a self-rename, fleets, a rename onto an archived
name (refused before either step in both modes).
"""

import contextlib
import io
import itertools
from types import SimpleNamespace
from unittest import mock

import proptest_gens  # noqa: F401  (registers and loads the gate / deep profile)
import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from cct import cli, db, dbq, lifecycle, mapping, outbox, remote, rename, transcripts
from cct.config import Config
from cct.errors import CctError
from cct.resolve import World, live_owner_of_uuid

_seq = itertools.count()
UUIDS = [f"{n}{n}{n}{n}{n}{n}{n}{n}-1111-4111-8111-111111111111" for n in (1, 2)]
NAME = st.sampled_from(["a", "b", "c"])
STEP = st.one_of(
    st.tuples(st.just("spawn"), NAME, st.sampled_from(UUIDS)),
    st.tuples(st.just("rename"), NAME, NAME),
    st.tuples(st.sampled_from(["stop", "pull"]), NAME, st.just("")),
)
# what the link does on each try of the rename's hop; `kill` ends the writer after the commit
LINK = {"drop": ["drop"], "lost": ["lost", "lost"], "drop2": ["drop", "drop"], "kill": ["kill"]}
LINK["down"] = ["down", "down"]
HOW = st.sampled_from(["", *LINK])
# two worlds per example, one of them with two databases: a third of the profile's examples
FEWER = settings(max_examples=max(8, settings.default.max_examples // 3))


@pytest.fixture(scope="module")
def home(tmp_path_factory):
    return tmp_path_factory.mktemp("renamelive")


class _Link:
    """The ssh hop to the primary as a function, with the mishaps planned for the next tries."""

    def __init__(self, primary):
        self.primary, self.plan = primary, []

    def run_io(self, _cfg, _host, _argv, *, input, deadline):  # noqa: A002 - transport
        mishap = self.plan.pop(0) if self.plan else ""
        if mishap == "down":
            return SimpleNamespace(returncode=255, stdout=b"", stderr=b"connect refused")
        answer = db.apply_lines(self.primary, input.decode(), atomic=False, snapshot=False)
        if mishap == "kill":
            raise SystemExit("the writer was killed after the primary committed")
        if mishap == "lost":
            raise remote._lost_answer("no answer within the deadline")
        if mishap == "drop":
            return SimpleNamespace(returncode=255, stdout=b"", stderr=b"connection reset")
        return SimpleNamespace(returncode=0, stdout=answer.encode(), stderr=b"")


class _Tmux:
    """tmux as a dict: session name -> the pane it holds; `origin` is CCT_SEND_ORIGIN."""

    def __init__(self):
        self.panes, self.origin = {}, {}

    def has_session(self, name):
        return name in self.panes

    def list_session_names(self):
        return sorted(self.panes)

    def rename_session(self, old, new):
        self.panes[new] = self.panes.pop(old)
        return True

    def set_session_env(self, name, _key, value):
        self.origin[name] = value

    def display(self, name, _fmt):
        return self.panes.get(name, "")


class _World(World):
    """The real world over the dict tmux."""

    def __init__(self, cfg):
        self.cfg, self.tmux = cfg, _Tmux()


def _env(d):
    return {"HOME": str(d), "CCT_ROOT": str(d), "CCT_TEST_MODE": "1", "CCT_PTY_DEFAULT": "off"}


def _file_host(home):
    d = home / f"w{next(_seq)}"
    d.mkdir()
    return _World(Config.from_env({**_env(d), "CCT_DIR": str(d / "cct")}))


def _replica_host(home):
    """(the primary, a replica host of it with its world)."""
    d = home / f"w{next(_seq)}"
    d.mkdir()
    env = {**_env(d), "CCT_DB": "on", "CCT_DB_STORES": "mappings"}
    primary = Config.from_env(
        {**env, "CCT_DIR": str(d / "p"), "CCT_HOST": "primary", "CCT_DB_PRIMARY": "local"}
    )
    replica = Config.from_env(
        {**env, "CCT_DIR": str(d / "r"), "CCT_HOST": "replica", "CCT_DB_PRIMARY": "primaryhost"}
    )
    db.init(primary)
    _pull(primary, replica)
    return primary, _World(replica)


def _pull(primary, replica):
    body = db.snapshot_bytes(primary)
    db.install_replica(replica, body, db.snapshot_header(primary, body), out=io.StringIO())


def _spawn(world, name, conv):
    """`cct <name> --id <conv>`: the mapping, then a pane that runs the conversation."""
    mapping.upsert(world.cfg, name, cwd=world.cfg.env["HOME"], uuid=conv, engine="claude")
    world.tmux.panes[name] = f"pane of {conv}"


def _rename(world, old, new):
    rename.rename_session(world.cfg, world, old, new, send_tui=False)


def _answer(fn, *args):
    """ "ok", "killed" or "refused"."""
    try:
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            fn(*args)
    except SystemExit:
        return "killed"
    except CctError:
        return "refused"
    return "ok"


def _settle(primary, world):
    """What a host does on its own after a mishap: the next drain, the next pull."""
    with mock.patch.object(outbox, "writer_alive", return_value=False):
        dbq.drain(world.cfg, "mappings", out=io.StringIO())
    _pull(primary, world.cfg)


def _state(world):
    """(the live panes, each name's conversation)."""
    names = mapping.all_names(world.cfg)
    return dict(world.tmux.panes), {n: mapping.load(world.cfg, n)["uuid"] for n in names}


def _the_pane_is_the_mapping(world):
    panes, names = _state(world)
    return all(n in names and live_owner_of_uuid(world, names[n]) == n for n in panes)


@FEWER
@given(st.lists(st.tuples(STEP, HOW), max_size=9))
@example(
    [(("spawn", "a", UUIDS[0]), ""), (("rename", "a", "b"), "lost"), (("rename", "b", "b"), ""),
     (("spawn", "c", UUIDS[0]), ""), (("spawn", "c", UUIDS[1]), ""), (("spawn", "c", UUIDS[1]), ""),
     (("rename", "c", "b"), "kill"), (("rename", "c", "a"), "drop2"), (("stop", "a", ""), ""),
     (("rename", "a", "c"), "kill"), (("rename", "b", "a"), "down"), (("pull", "a", ""), ""),
     (("rename", "b", "a"), "drop"), (("rename", "b", "c"), ""), (("rename", "c", "b"), "lost")],
)  # fmt: skip
def test_m1_to_m4_a_live_rename_moves_pane_and_mapping_together_in_both_modes(home, prog):
    files = _file_host(home)
    primary, replica = _replica_host(home)
    link = _Link(primary)
    with (
        mock.patch.object(remote, "run_io", link.run_io),
        mock.patch.object(lifecycle, "_spawn_detached", return_value=None),  # no real drainer
        mock.patch.object(lifecycle, "self_session_name", return_value=""),
    ):
        for (verb, name, arg), how in prog:
            if verb == "pull":
                _pull(primary, replica.cfg)
            elif verb == "stop":  # the pane ends; the mapping stays (dormant)
                files.tmux.panes.pop(name, None)
                replica.tmux.panes.pop(name, None)
            elif verb == "spawn" and name not in files.tmux.panes:
                assert _answer(_spawn, replica, name, arg) == _answer(_spawn, files, name, arg)
            elif verb == "rename" and name != arg and mapping.load(files.cfg, name):
                want = _answer(_rename, files, name, arg)
                before = _state(replica)
                link.plan = list(LINK.get(how, []))
                got = _answer(_rename, replica, name, arg)
                link.plan = []
                if how == "down":
                    assert (got, _state(replica)) == ("refused", before), (name, arg)  # M3
                if got != want:  # M4: settle, and say it again
                    _settle(primary, replica)
                    got = _answer(_rename, replica, name, arg)
                assert got == want, (name, arg, how)  # M1 ...
                if got == "ok" and arg in replica.tmux.panes:
                    assert replica.tmux.origin[arg] == files.tmux.origin[arg] == arg  # M4
            assert _state(replica) == _state(files), (verb, name, arg, how)  # ... M1
            assert _the_pane_is_the_mapping(files) and _the_pane_is_the_mapping(replica)  # M2


@pytest.mark.xfail(strict=True, reason="X20: the mapping renamed, the pane not: a second engine")
@given(st.sampled_from(["lost", "drop2", "kill"]))
def test_x20_a_conversation_that_runs_in_a_pane_is_never_started_a_second_time(home, how):
    primary, world = _replica_host(home)
    link = _Link(primary)
    jf = transcripts.transcript_path(world.cfg, world.cfg.env["HOME"], UUIDS[0])
    rows = '{"type": "user", "sessionId": "%s"}\n{"type": "assistant"}\n' % UUIDS[0]
    with (
        mock.patch.object(remote, "run_io", link.run_io),
        mock.patch.object(lifecycle, "_spawn_detached", return_value=None),
        mock.patch.object(lifecycle, "self_session_name", return_value=""),
        mock.patch.object(lifecycle, "_launch_pane") as engine_started,
        mock.patch.object(lifecycle, "_confirm_steps", return_value=iter(())),
        mock.patch.object(lifecycle, "_spawn_titler", return_value=None),
        mock.patch.object(cli, "_spawned_detached", return_value=0),
        mock.patch.object(cli, "World", return_value=world),
    ):
        _spawn(world, "a", UUIDS[0])
        mapping.set_fields(world.cfg, "a", resume_status="resumed")
        transcripts.privdirs.makedirs(jf.rpartition("/")[0])
        with open(jf, "w") as fh:
            fh.write(rows)
        link.plan = list(LINK[how])
        assert _answer(_rename, world, "a", "b") != "ok"  # rc 9 / rc 3 / killed
        _settle(primary, world)
        assert _state(world) == ({"a": f"pane of {UUIDS[0]}"}, {"b": UUIDS[0]})
        _answer(cli.cmd_spawn, world.cfg, ["b", "--detach"])  # `cct b`: attach, or refuse
        assert not engine_started.called


@pytest.mark.xfail(strict=True, reason="X21: a file-mode rename killed half way is a dead end")
def test_x21_a_rename_that_stopped_half_way_can_be_said_again_or_taken_back(home):
    world = _file_host(home)
    _spawn(world, "a", UUIDS[0])
    with (
        mock.patch.object(lifecycle, "self_session_name", return_value=""),
        mock.patch.object(mapping, "rename_mapping", side_effect=SystemExit),
    ):
        assert _answer(_rename, world, "a", "b") == "killed"  # the pane is `b`, the mapping `a`
    with mock.patch.object(lifecycle, "self_session_name", return_value=""):
        assert "ok" in (_answer(_rename, world, "a", "b"), _answer(_rename, world, "b", "a"))
