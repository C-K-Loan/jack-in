"""Bug-class properties: a fleet REGISTRY row is the field-by-field fold of what was registered.

`registry.upsert` is replayed over a generated history of registrations of ONE agent (the real
function, a registry file in the sandbox) and compared with a ten-line model of its own
docstring: a non-empty value wins, an empty one falls back to what the row held.

  R1  the row's key never changes (always registered by name, or always with its session id):
      every field equals the fold, and a fallback default never replaces a stored value (#642:
      the mapping's default model overwrote the model the registry held on a bare re-register)
  R2  the key changes (registered before its session id is known and again once it is, or the
      reverse): there is still ONE row for the agent, and fleet, engine, model and tags follow
      the fold (F6 / FLT-03: a re-register under a new key lost them)
  N2  the key changes: role, cwd, working_on and session id follow the fold too (#1443: they were
      read from the NEW key's empty row and forgotten)
"""

import itertools
import os

import proptest_gens as g
import pytest
from conftest import Iso
from hypothesis import example, given
from hypothesis import strategies as st

from cct import registry

REPO = "propreg"
R2_FIELDS = ("fleet", "engine", "model", "tags")
N2_FIELDS = ("role", "cwd", "working_on", "session_id")
_agent = itertools.count()

STEP = st.fixed_dictionaries(
    {
        "sid": st.booleans(),
        "fleet": st.sampled_from(["", "fa", "fb"]),
        "engine": st.sampled_from(["", "claude", "codex"]),
        "model": st.sampled_from(["", "opus", "sonnet-x"]),
        "model_default": st.sampled_from(["", "sonnet"]),
        "cwd": st.sampled_from(["", "/w/a", "/w/b"]),
        "role": st.sampled_from(["", "master", "dev"]),
        "working_on": st.sampled_from([None, "", "task A", "task B"]),
        "tags": st.sampled_from([None, [], ["red"], ["red", "blue"]]),
    }
)
HISTORY = st.lists(STEP, min_size=1, max_size=6)
BARE = {
    "sid": False,
    "fleet": "",
    "engine": "",
    "model": "",
    "model_default": "",
    "cwd": "",
    "role": "",
    "working_on": None,
    "tags": None,
}


@pytest.fixture(scope="module")
def cfg():
    box = Iso()
    os.makedirs(os.path.join(box.agent_root, REPO))  # one registry file, whatever fleet is named
    yield box.cfg
    box.kill_server()


def _play(cfg, history):
    """(the row upsert returned last, the fold of the history, the agent's rows in the file)."""
    n = next(_agent)
    name = f"prop-a{n}"
    want = {"session_id": "", "role": f"a{n}", "fleet": REPO, "engine": "claude", "model": ""}
    want.update(cwd="", working_on="", tags=[])
    got = {}
    for step in history:
        kw = dict(step, session_id=f"11111111-1111-4111-8111-{n:012d}" if step["sid"] else "")
        del kw["sid"]
        got = registry.upsert(cfg, REPO, name, **kw)
        for field in ("session_id", "role", "fleet", "engine", "cwd"):
            want[field] = kw[field] or want[field]
        want["model"] = kw["model"] or want["model"] or kw["model_default"]
        for field in ("working_on", "tags"):
            want[field] = want[field] if kw[field] is None else kw[field]
    rows = [r for r in registry.load(cfg, REPO)["agents"].values() if r["name"] == name]
    return dict(got, tags=got.get("tags", [])), want, rows


def _only(row, fields):
    return {f: row[f] for f in fields}


@g.BUGPROP
@given(HISTORY, st.booleans())
@example([{**BARE, "model": "sonnet-x"}, {**BARE, "model_default": "sonnet"}], False)  # 642
@example([{**BARE, "model_default": "sonnet"}, {**BARE, "model": "opus"}, BARE], True)
def test_r1_a_row_under_one_key_is_the_fold_of_its_registrations(cfg, history, keyed_by_sid):
    got, want, rows = _play(cfg, [dict(step, sid=keyed_by_sid) for step in history])
    assert _only(got, want) == want
    assert len(rows) == 1


@g.BUGPROP
@given(HISTORY)
@example(
    [
        {**BARE, "fleet": "fa", "engine": "codex", "model": "opus", "tags": ["red"]},
        {**BARE, "sid": True},
        BARE,
    ]
)
def test_r2_a_key_change_leaves_one_row_with_its_fleet_engine_model_and_tags(cfg, history):
    got, want, rows = _play(cfg, history)
    assert _only(got, R2_FIELDS) == _only(want, R2_FIELDS)
    assert len(rows) == 1


@g.BUGPROP
@given(HISTORY)
@example([{**BARE, "role": "master", "cwd": "/w/a", "working_on": "task A"}, {**BARE, "sid": True}])
@example([{**BARE, "sid": True}, BARE])
def test_n2_a_key_change_keeps_role_cwd_working_on_and_session_id(cfg, history):
    got, want, _rows = _play(cfg, history)
    assert _only(got, N2_FIELDS) == _only(want, N2_FIELDS)
