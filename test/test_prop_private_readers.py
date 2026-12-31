"""Bug-class property: a reader that does not ask whether the agent is private (#1475).

A private fleet's rule is one sentence: no pane or transcript text of its agents is read, shown
or stored. One predicate decides (`privacy.is_private`), and every reader has to ask it. The bug
class is a reader that does not: `cct rollback` listed, and with `--json` printed, a private
agent's conversation until #1475, while peek and draft next to it refused.

So the readers are not tested one by one here. A world is generated (three fleets, each switched
private on and off by the real `cct org set-private`, four agents spread over them), and after
every switch EVERY reader is run on EVERY agent: peek (text and JSON), draft (three modes),
rollback (four modes) and the pane-death recorder (the sweep and the burial). Each agent has its
own words on its pane (new ones after every switch) and in its transcript.

  P1  for an agent of a private fleet every reader refuses with the private exit code, its pane
      is never read and its transcript never looked up, and its words are nowhere: not in an
      answer, not in an error, and not in any file under the home folder (what a reader
      stored while the fleet was not private is history and stays; nothing is added)
  P2  an agent that is not private is still read by every reader (the refusal is not the
      trivial one), and what is private follows the LAST switch at once, both ways
"""

import contextlib
import io
import json
import os
import tempfile
from types import SimpleNamespace
from unittest import mock

import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st
from test_privacy import FakeTmux

from cct import cli, dbcli, errors, isolation, orgs, panegone, peek, privacy, rollback, transcripts
from cct import mapping as mapping_mod
from cct.config import Config
from cct.errors import CctError
from cct.jsonio import write_json_atomic

BUGPROP = settings(derandomize=True, database=None, deadline=None, max_examples=40)

FLEETS = ["fa", "fb", "fc"]
AGENTS = ["ag-0", "ag-1", "ag-2", "ag-3"]
ROLLBACKS = [{}, {"n": 1}, {"as_json": True}, {"n": 1, "apply": True}]
DRAFTS = [[], ["--recover"], ["--restore"]]


def _call(fn):
    """Run one reader: (exit code, everything it said, on any channel)."""
    said = io.StringIO()
    with contextlib.redirect_stdout(said), contextlib.redirect_stderr(said):
        try:
            rc = fn(said)
        except CctError as e:
            rc = e.exit_code
            said.write(str(e))
    return rc, said.getvalue()


def _files(top):
    """Every file under `top` as one text: what the readers stored."""
    out = []
    for folder, _, names in os.walk(top):
        for name in names:
            with open(os.path.join(folder, name), "rb") as fh:
                out.append(fh.read().decode("utf-8", "replace"))
    return "\n".join(out)


def _world(tmp, where):
    """A home with three fleets and four agents; the transcripts lie outside the home."""
    cfg = Config.from_env({"HOME": f"{tmp}/home", "CCT_DIR": f"{tmp}/home/cct"})
    for fleet in FLEETS:
        orgs.add_fleet(cfg, "Acme", fleet, create_org=True)
    os.makedirs(f"{tmp}/src")
    for name, fleet in zip(AGENTS, where, strict=True):
        write_json_atomic(
            mapping_mod.path(cfg, name), {"name": name, "fleet": fleet, "uuid": f"u-{name}"}
        )
        row = {"type": "user", "uuid": "m1", "message": {"role": "user", "content": f"SAID-{name}"}}
        with open(f"{tmp}/src/u-{name}.jsonl", "w", encoding="utf-8") as fh:
            fh.write(json.dumps(row) + "\n")
    return cfg


def _read_all(cfg, tmp, name, tmux, looked):
    """Every reader on one agent: [(exit code, text)], the pane-death recorder apart."""
    world = SimpleNamespace(tmux=tmux, mapping=lambda n: mapping_mod.load_listing(cfg, n))
    no_pane = SimpleNamespace(  # a World with no live pane: the name is judged by its record
        tmux=SimpleNamespace(has_session=lambda n: False),
        has_live=lambda n: False,
        mapping=lambda n: mapping_mod.load_listing(cfg, n),
    )
    got = [
        _call(lambda out: peek.peek(cfg, world, name, out=out)),
        _call(lambda out: peek.peek(cfg, world, name, as_json=True, out=out)),
        _call(lambda out: peek.peek(cfg, world, name, full=True, out=out)),
        _call(lambda out: peek.peek(cfg, world, name, full=True, as_json=True, out=out)),
    ]
    with mock.patch("cct.resolve.World", return_value=no_pane):
        got += [_call(lambda out, f=flags: cli.cmd_draft(cfg, [name, *f])) for flags in DRAFTS]
    with (
        mock.patch.object(transcripts, "terminal_uuid", lambda c, u: (u, 0)),
        mock.patch.object(
            transcripts, "find_transcript", lambda c, u: looked.append(u) or f"{tmp}/src/{u}.jsonl"
        ),
    ):
        got.append(_call(lambda out: rollback.run(cfg, world, name, out=out)))
    return got


def _refused_all(cfg, name, tmux):
    """The rollback modes that change or print more, run only where a refusal is due."""
    world = SimpleNamespace(tmux=tmux, mapping=lambda n: mapping_mod.load_listing(cfg, n))
    return [
        _call(lambda out, kw=kw: rollback.run(cfg, world, name, out=out, **kw)) for kw in ROLLBACKS
    ]


@BUGPROP
@given(
    st.lists(st.sampled_from(["fa", "fb", "fc", "", "nobody"]), min_size=4, max_size=4),
    st.lists(st.tuples(st.sampled_from(FLEETS), st.booleans()), min_size=1, max_size=4),
)
@example(["fa", "fa", "fb", ""], [("fa", True)])
@example(["fa", "fb", "fc", "nobody"], [("fa", True), ("fb", True), ("fa", False), ("fa", False)])
def test_p1_p2_every_reader_asks_and_follows_the_last_switch(where, switches):
    with (
        tempfile.TemporaryDirectory(prefix="pv-") as tmp,
        mock.patch.object(isolation, "_not_human", return_value=""),
    ):
        cfg = _world(tmp, where)
        privacy.reset()
        private = set()
        for step, (fleet, on) in enumerate(switches):
            word = "on" if on else "off"
            switched = _call(
                lambda out, f=fleet, w=word: dbcli.cmd_org(
                    cfg, ["set-private", "Acme", "--fleet", f, w]
                )
            )
            assert switched[0] == 0, switched
            private = (private | {fleet}) if on else (private - {fleet})
            hidden = [n for n, f in zip(AGENTS, where, strict=True) if f in private]
            shown = [n for n in AGENTS if n not in hidden]
            tmux = FakeTmux({n: f"SCREEN-{n}-{step}\n❯\n" for n in AGENTS})
            tmux.pane_dead = lambda n: True
            tmux.display = lambda n, fmt: ""
            tmux.kill_session = lambda n: True
            looked = []
            got = {n: _read_all(cfg, tmp, n, tmux, looked) for n in AGENTS}
            more = {n: _refused_all(cfg, n, tmux) for n in hidden}
            panegone.sweep(cfg, SimpleNamespace(tmux=tmux), AGENTS, now=100.0 + 600 * step)
            with mock.patch.object(panegone.exitwrap, "read", return_value={}):
                buried = [panegone.bury(cfg, SimpleNamespace(tmux=tmux), n) for n in AGENTS]
            stored = _files(f"{tmp}/home")
            with open(f"{cfg.cct_dir}/monitor/panes-seen.json", encoding="utf-8") as fh:
                tails = fh.read()
            case = (where, switches[: step + 1])
            # P1
            for n in hidden:
                answers = got[n] + more[n]
                assert {rc for rc, _ in answers} == {privacy.EXIT_PRIVATE}, (case, n, answers)
                said = "".join(text for _, text in answers)
                # what was stored before the switch is history; nothing is added after it,
                # and the recorder's live copy of the screen is emptied
                assert f"SCREEN-{n}-{step}" not in said + stored, (case, n)
                assert f"SAID-{n}" not in said + stored and f"SCREEN-{n}" not in tails, (case, n)
            assert set(tmux.reads) == set(shown) and set(looked) == {f"u-{n}" for n in shown}, case
            # P2
            for n in shown:
                said_d, said_j, (p_rc, p_text), (j_rc, j_text), *drafts, (r_rc, r_text) = got[n]
                assert (said_d[0], said_j[0], p_rc, j_rc, r_rc) == (0, 0, 0, 0, 0), (
                    case,
                    n,
                    got[n],
                )
                # the default view is prose: never the screen; --full is the terminal
                assert f"SCREEN-{n}" not in said_d[1] + said_j[1], (case, n)
                assert f"SCREEN-{n}-{step}" in p_text and f"SCREEN-{n}-{step}" in j_text, (case, n)
                assert {rc for rc, _ in drafts} == {errors.EXIT_FAILED}, (case, n, drafts)
                assert f"SAID-{n}" in r_text and f"SCREEN-{n}-{step}" in stored, (case, n)
            assert buried == [True] * len(AGENTS), case
        privacy.reset()


def _unreadable(body):
    """A private agent whose mapping file holds `body`: (peek's answer, pane reads, leaked)."""
    with (
        tempfile.TemporaryDirectory(prefix="pv-") as tmp,
        mock.patch.object(isolation, "_not_human", return_value=""),
    ):
        cfg = _world(tmp, ["fa", "fa", "fb", ""])
        privacy.reset()
        on = _call(lambda out: dbcli.cmd_org(cfg, ["set-private", "Acme", "--fleet", "fa", "on"]))
        with open(mapping_mod.path(cfg, "ag-0"), "w", encoding="utf-8") as fh:
            fh.write(body)
        tmux = FakeTmux({n: f"SCREEN-{n}\n❯\n" for n in AGENTS})
        world = SimpleNamespace(tmux=tmux)
        peeked = _call(lambda out: peek.peek(cfg, world, "ag-0", out=out))
        _call(lambda out: panegone.sweep(cfg, world, AGENTS, now=100.0))
        stored = _files(f"{tmp}/home")
        privacy.reset()
    assert on[0] == 0 and tmux.reads.count("ag-1") == 0  # the readable private agent is safe
    return peeked[0], tmux.reads.count("ag-0"), "SCREEN-ag-0" in peeked[1] + stored


STAYS_PRIVATE = (privacy.EXIT_PRIVATE, 0, False)  # refused as private, pane not read, no words
N11 = "N11: an agent whose mapping cannot be read counts as not private (fails open): "


def test_n11_a_private_agent_with_a_torn_or_empty_mapping_stays_private():
    torn = _unreadable('{"name": "ag-0", "fleet": "fa", "uu')  # a torn write: half a record
    empty = _unreadable("")
    assert (torn, empty) == (STAYS_PRIVATE, STAYS_PRIVATE)


def test_n11_a_private_agent_with_a_newer_schema_mapping_stays_private():
    newer = {"name": "ag-0", "fleet": "fa", "uuid": "u-ag-0", "schema": 999}
    assert _unreadable(json.dumps(newer)) == STAYS_PRIVATE


@pytest.mark.xfail(strict=True, reason=N11 + "a record with nothing in it (until #1638)")
def test_n11_a_private_agent_with_an_empty_record_stays_private():
    assert _unreadable("{}") == STAYS_PRIVATE
