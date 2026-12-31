"""Identity and its journal as properties (Fable lane 4, implicit invariants; theme: identity).

The identity journal is described as a write-ahead log: "replay converges on the ids records".
What everything else leans on is the stronger, unwritten reading: NOTHING about an identity (its
conversation uuid above all) changes without a journal row. Stated against the real
`cct.mapping` in file mode with the ids store, over generated programs of spawns and resumes,
field writes (a conversation repoint included) and renames, refused ones included:

  K1  REPLAY IS THE STORE. After every step, replaying the journal gives exactly the records on
      disk, field for field: no write goes around the journal.
  K2  ONE ROW PER CHANGE, NONE FOR A REFUSAL. A step that succeeds adds exactly one store event;
      a step that is refused adds none and leaves every record as it was.
  K3  A NAME IS ONE IDENTITY. Each name has one record; its cct id is minted when the name first
      appears, never reused, kept by every later spawn and field write, and moved (not copied)
      by a rename, which leaves no record behind under the old name.

The last two tests pin two counterexamples this lane found, now fixed (write-up with repros in
reviews/FABLE-INVARIANTS-2026-12-23.md, section "Session 2"; more in test_journal_ops.py):

  X7  A FIELD write to a name that has no mapping created one, with a fresh identity. Only
      `cct register --headless` means to do that; an id capture, a fleet fix or a tag that
      arrives after a rename left a ghost under the old name.
  X8  K1 was FALSE for the writes journaled as `codex-id`, `codex-id-drift`, `opencode-id` and
      `headless-register`: the event was in the journal, but not in `STORE_OPS`, so a replay
      (and the checkpoint `cct journal compact` builds from it) lost the captured conversation
      id, or the whole headless identity.

Not covered here: DB mode (the primary checks identity on every verb, test_dbmappings.py),
archive and adopt, and the uuid uniqueness of X5 (#1415).
"""

import contextlib
import itertools

import proptest_gens  # noqa: F401  (registers and loads the gate / deep profile)
import pytest
from hypothesis import example, given
from hypothesis import strategies as st

from cct import ids, journal, mapping
from cct.config import Config
from cct.errors import CctError

_seq = itertools.count()
NAMES = ("a", "b", "c")
UUIDS = [f"{n}{n}{n}{n}{n}{n}{n}{n}-1111-4111-8111-111111111111" for n in (1, 2, 3)]
NAME = st.sampled_from(NAMES)
STEP = st.one_of(
    st.tuples(st.just("spawn"), NAME, st.sampled_from(["", *UUIDS])),
    st.tuples(st.just("fields"), NAME, st.sampled_from(["", *UUIDS])),
    st.tuples(st.just("rename"), NAME, NAME),
)


@pytest.fixture(scope="module")
def home(tmp_path_factory):
    return tmp_path_factory.mktemp("idjournal")


def _cfg(home):
    d = home / f"w{next(_seq)}"
    return Config.from_env({"HOME": str(d), "CCT_DIR": str(d / "cct"), "CCT_ROOT": str(d)})


def _disk(cfg):
    return dict(ids.iter_raw_records(cfg))


def _store_events(cfg):
    return [e for e in journal.read_events(cfg) if e.get("op") in journal.STORE_OPS]


def _do(cfg, step, n):
    verb, name, arg = step
    if verb == "spawn":
        mapping.upsert(cfg, name, cwd=cfg.env["HOME"], uuid=arg, engine="claude")
    elif verb == "fields":
        mapping.set_fields(cfg, name, **({"uuid": arg} if arg else {"model": f"m{n}"}))
    else:
        mapping.rename_mapping(cfg, name, arg)


def _expect(model, step, cfg, minted):
    """The model after a step that succeeded (name -> cct id)."""
    verb, name, arg = step
    if verb == "rename":
        model[arg] = model.pop(name)
    elif name not in model:
        model[name] = mapping.load(cfg, name)["cct_uuid"]
        assert model[name] not in minted  # K3: an id is never reused
        minted.add(model[name])


@given(st.lists(STEP, max_size=9))
@example(
    [("spawn", "a", UUIDS[0]), ("spawn", "b", ""), ("spawn", "b", UUIDS[0]), ("rename", "a", "b"),
     ("fields", "a", UUIDS[1]), ("rename", "a", "c"), ("fields", "c", ""), ("spawn", "a", ""),
     ("fields", "b", UUIDS[0]), ("rename", "c", "c"), ("fields", "c", UUIDS[2])]
)  # fmt: skip
def test_k1_k2_k3_nothing_about_an_identity_changes_without_a_journal_row(home, steps):
    cfg = _cfg(home)
    model, minted = {}, set()
    for n, step in enumerate(steps):
        verb, name, arg = step
        if (verb != "spawn" and name not in model) or (verb == "rename" and name == arg):
            continue  # a field write or rename of a name that is not there: see X7 below
        before, events = _disk(cfg), len(_store_events(cfg))
        try:
            _do(cfg, step, n)
        except CctError:
            assert _disk(cfg) == before  # K2: a refusal changes nothing ...
            assert len(_store_events(cfg)) == events  # ... and journals nothing
        else:
            _expect(model, step, cfg, minted)
            assert len(_store_events(cfg)) == events + 1  # K2: one row per change
        disk = _disk(cfg)
        assert journal.replay(cfg) == disk  # K1
        assert sorted((r["name"], cid) for cid, r in disk.items()) == sorted(model.items())  # K3
        assert {n_: mapping.load(cfg, n_)["cct_uuid"] for n_ in model} == model


@given(NAME, st.sampled_from([{"uuid": UUIDS[0]}, {"fleet": "f"}, {"model": "m"}]))
@example("a", {"uuid": UUIDS[0]})
def test_x7_a_field_write_never_creates_a_name(home, name, fields):
    cfg = _cfg(home)
    with contextlib.suppress(CctError):  # the fix may refuse or ignore the write; both are fine
        mapping.set_fields(cfg, name, **fields)
    assert (mapping.load(cfg, name), _disk(cfg), _store_events(cfg)) == (None, {}, [])


@given(st.sampled_from(["codex-id", "codex-id-drift", "opencode-id", "headless-register"]))
@example("codex-id")
def test_x8_replay_is_the_store_for_every_journal_op_a_writer_uses(home, op):
    cfg = _cfg(home)
    mapping.upsert(cfg, "a", cwd=cfg.env["HOME"], engine="codex")
    mapping.set_fields(cfg, "a", journal_op=op, uuid=UUIDS[0])
    assert journal.replay(cfg) == _disk(cfg)
