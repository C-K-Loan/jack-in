"""Where a codex conversation lives, and who looks there (Fable lane 4, theme 24).

cct reads codex's own store in five places: the id capture (which rollout does this pane's
process hold open), the rollout lookup behind peek, delivery evidence and `cct move`, the adopt
offer list, and the transcript backup. Each of them looks under ONE folder, `cfg.codex_dir`
(`~/.codex`). cct itself starts a codex agent of a non-default account with
`CODEX_HOME=~/.codex-<account>` (`lifecycle._account_env`), and codex keeps `sessions/`,
`history.jsonl` and its login under CODEX_HOME. Claude has `transcripts.account_roots` for the
same thing; codex has no counterpart.

Over generated worlds of codex agents and loose rollouts (fake files; the holder of a rollout is
a child process of this test, and only that one pid's descriptors are read):

  H1  THE LOOKUP FINDS EVERY ROLLOUT of the default home by its id, and none that is not there.
  H2  THE CAPTURE READS THE ID of the rollout a pane's process holds open.
  H3  ADOPT OFFERS EXACTLY THE ROLLOUTS NO MAPPING STORES.
  H4  THE BACKUP LISTS EVERY ROLLOUT, with the agent that owns it; one of no agent is tagged
      with the fleet as far as the run can tell (unknown until it reads the file, then none).
  H5  A MOVE PLANS THE ROLLOUT to the same place under the target's home.
  H6  A non-default account is launched with CODEX_HOME = `<codex_dir>-<account>`, the default
      account with nothing.

One counterexample, the last test, one case per reader (strict xfail; write-up in
reviews/FABLE-INVARIANTS-2026-12-23.md, section "Session 7"):

  X31 H1 to H5 for an agent of a non-default account. Its rollout is under
      `~/.codex-<account>/sessions`, where none of the five looks: the id is never captured
      (so `cct restart` refuses the agent and a resume has no id to name), the lookup finds no
      conversation (peek has no transcript, `cct move` says "nothing to resume"), adopt does
      not offer a loose rollout there, and the backup never copies it.

Not run here: a real codex (lane rule); that codex writes under CODEX_HOME is its documented
behaviour and what cct's own launch relies on for the login file.
"""

import itertools
import json
import os
import subprocess
import sys

import proptest_gens  # noqa: F401  (registers and loads the gate / deep profile)
import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from cct import (
    adopt,
    backupflag,
    codexid,
    engines,
    lifecycle,
    mapping,
    transcriptbackup,
    transcripts,
)
from cct import move as M
from cct.config import Config
from cct.resolve import World

_seq = itertools.count()
CODEX = engines.ENGINES["codex"]
READERS = ("lookup", "capture", "adopt", "backup", "move")
# a rollout: (the day it was begun, a mapping stores its id)
WORLD = st.lists(st.tuples(st.integers(1, 3), st.booleans()), min_size=1, max_size=4)
FEWER = settings(max_examples=max(8, settings.default.max_examples // 3))
HOLD = "import sys, time; f = open(sys.argv[1], 'a'); print('up', flush=True); time.sleep(600)"


@pytest.fixture(scope="module")
def home(tmp_path_factory):
    return tmp_path_factory.mktemp("codexhome")


class _World(World):
    """A host on which nothing runs."""

    def __init__(self, cfg):
        self.cfg = cfg

    def has_live(self, _name):
        return False


def _host(home, account, rollouts):
    """(cfg, {id: (rollout file, agent name or "")}) with every rollout under the account's home."""
    d = home / f"w{next(_seq)}"
    env = {"HOME": str(d), "CCT_ROOT": str(d / "Agent"), "CCT_DIR": str(d / "cct")}
    cfg = Config.from_env({**env, "CCT_TEST_MODE": "1", "PATH": os.environ["PATH"]})
    base = CODEX.account_dir(cfg, account) if account else CODEX.account_base(cfg)
    made = {}
    for n, (day, managed) in enumerate(rollouts):
        uuid, name = f"{n + 1}" * 8 + "-1111-4111-8111-111111111111", f"cx{n}" * managed
        cwd = os.path.join(str(d), "work", f"p{n}")
        jf = os.path.join(base, "sessions", "2026", "10", f"0{day}")
        jf = os.path.join(jf, f"rollout-2026-10-0{day}T00-00-00-{uuid}.jsonl")
        os.makedirs(cwd)
        os.makedirs(os.path.dirname(jf), exist_ok=True)
        with open(jf, "w") as fh:
            fh.write(json.dumps({"type": "session_meta", "payload": {"id": uuid, "cwd": cwd}}))
        if managed:
            fields = {"account": account} if account else {}
            mapping.upsert(cfg, name, cwd=cwd, uuid=uuid, engine="codex", **fields)
        made[uuid] = (jf, name)
    transcripts.invalidate_path_index()
    return cfg, made


def _held(cfg, jf):
    """The id the capture reads for a pane whose process holds `jf` open."""
    with subprocess.Popen([sys.executable, "-c", HOLD, jf], stdout=subprocess.PIPE) as holder:
        holder.stdout.readline()  # it has the file open
        try:
            parents = {holder.pid: (os.getpid(), "codex")}
            return codexid.session_id_for_pane(cfg, holder.pid, parents=parents)
        finally:
            holder.kill()


def _read(reader, cfg, made):
    """What one reader says about this host's codex conversations."""
    if reader == "lookup":
        return {u: transcripts.codex_rollout(cfg, u) for u in made}
    if reader == "capture":
        return {u: _held(cfg, jf) for u, (jf, _) in made.items()}
    if reader == "adopt":
        rows = adopt.unmanaged_all(cfg, unscoped=True)
        return sorted(r["uuid"] for r in rows if r["engine"] == "codex")
    if reader == "backup":
        return _listed(cfg)
    home, there, plans = cfg.env["HOME"], "/home/other", {}
    for name in mapping.all_names(cfg):
        p = M._plan(cfg, _World(cfg), name, home, there, force=False, host="box-b")
        plans[p["uuid"]] = (p["jf"], [os.path.relpath(dst, there) for dst in p["jf_dsts"]])
    return plans


def _listed(cfg, **run):
    """(id, owner) of every codex file the backup lists; `snapshot=True` is a real backup run."""
    found = transcriptbackup.discover(cfg, **run)
    return sorted((r["engine_uuid"], r["owner"]) for r in found if r["engine"] == "codex")


def _owned(made, loose):
    """The index owner of each rollout: its agent, else the tag `loose` of a file of no agent."""
    return sorted((u, name or backupflag.FLEET_TAG + loose) for u, (_, name) in made.items())


def _right(reader, cfg, made):
    """What that reader has to say."""
    if reader == "lookup":
        return {u: jf for u, (jf, _) in made.items()}
    if reader == "capture":
        return {u: u for u in made}
    if reader == "adopt":
        return sorted(u for u, (_, name) in made.items() if not name)
    if reader == "backup":
        # a listing that opens no file cannot tell whose a loose codex rollout is (#1544)
        return _owned(made, backupflag.UNKNOWN)
    home = cfg.env["HOME"]
    return {u: (jf, [os.path.relpath(jf, home)]) for u, (jf, name) in made.items() if name}


@FEWER
@given(WORLD)
@example([(1, True), (1, False), (3, True)])
def test_h1_to_h5_every_reader_finds_the_default_home(home, rollouts):
    cfg, made = _host(home, "", rollouts)
    for reader in READERS:
        assert _read(reader, cfg, made) == _right(reader, cfg, made), reader
    # a real backup run reads the rollout's first line: a folder no agent has is of no fleet
    assert _listed(cfg, snapshot=True) == _owned(made, "")
    assert transcripts.codex_rollout(cfg, "9" * 8 + "-1111-4111-8111-111111111111") is None


def test_h6_an_account_is_another_codex_home(home):
    cfg, _ = _host(home, "", [(1, False)])
    there = CODEX.account_dir(cfg, "zz")
    os.makedirs(there)
    with open(os.path.join(there, CODEX.creds_file), "w") as fh:
        fh.write("{}")  # a made-up login file: only its presence is asked
    assert lifecycle._account_env(cfg, CODEX, "zz") == ({"CODEX_HOME": there}, "zz")
    assert lifecycle._account_env(cfg, CODEX, "") == ({}, "")
    assert there == cfg.codex_dir + "-zz" and not there.startswith(cfg.codex_dir + os.sep)


@pytest.mark.xfail(strict=True, reason="X31: codex readers look under the default home only")
@pytest.mark.parametrize("reader", READERS)
def test_x31_every_reader_finds_an_account_home(home, reader):
    cfg, made = _host(home, "zz", [(1, True), (2, False)])
    assert _read(reader, cfg, made) == _right(reader, cfg, made)
