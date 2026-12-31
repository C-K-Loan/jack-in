"""Archive, unarchive and move tombstones in the identity journal (Fable lane 4, invariants).

`cct archive` retires an identity into a second store (`<map_dir>/archive`), `cct unarchive`
brings it back, `cct move` leaves an archive with `moved_to` behind (a tombstone), and
`--force-new-identity` sets an archived identity aside under another name. Everything else
assumes, without saying so, that an identity is in exactly ONE of the two stores at any time and
that the journal still tells the whole story. Stated against the real `cct.mapping` in file mode
with the ids store, over generated programs of spawns, field writes, renames, archives (plain and
moved), unarchives and forced new identities, refused ones included:

  R1  REPLAY IS THE ACTIVE STORE. After every step, replaying the journal gives exactly the
      records of the active store: an archived identity replays to "not here".
  R2  ONE STORE, ONE NAME, ONE CONVERSATION. Every identity ever minted is in exactly one store;
      a record carries the archived rider exactly when it is in the archive store; over BOTH
      stores a name holds one identity and a conversation that lives here has one owner (a
      move tombstone is not an owner); no step changes the conversation of an identity it did
      not spawn onto.
  R3  AN ARCHIVED NAME IS RESERVED. A field write, a rename from or onto it and a spawn (other
      than the same conversation coming back from a move) are refused; a refusal changes no
      active record, and outside a spawn it changes nothing and journals nothing.
  R4  THE AUDIT TRAIL ONLY GROWS. Archive and unarchive succeed exactly when the name is there
      to move, keep the cct id, and a move between the stores appends the previous audit entry
      to `archive_history`.
  R5  A SPLIT MOVE IS FINISHED BY ASKING AGAIN. Cut an archive or unarchive at any of its writes:
      the identity is still in exactly one store, the name cannot be spawned or written while
      the archived rider is on it, and repeating either verb ends in a whole state.

Three counterexamples, the last three tests (strict xfail: no fix PR yet; write-ups with the repros
in reviews/FABLE-INVARIANTS-2026-12-23.md, section "Session 3"):

  X9  A conversation that moved away cannot come back in file mode. The spawn guard sets the
      tombstone aside under `<name>-moved-<time>`, and the mapping write then refuses the uuid
      because that same tombstone still owns it.
  X11 Archiving a name that is already archived is not a no-op in file mode: it writes a new
      audit entry over the old one, so a move tombstone loses its `moved_to` (DB mode ignores
      the second archive).
  X13 `--force-new-identity` twice on one name within a second: the "two within one second"
      suffix looks for the earlier set-aside in the active store, never finds it, and the second
      spawn is refused by the rename.

Not covered here: DB mode (the primary restores the tombstone itself), the pane and pty checks
of `cct archive` (test_archive.py), and what a resume does to the audit rider (X6, #1415).
"""

import contextlib
import functools
import itertools
import os
from unittest import mock

import proptest_gens  # noqa: F401  (registers and loads the gate / deep profile)
import pytest
from hypothesis import example, given
from hypothesis import strategies as st

from cct import ids, journal, mapping
from cct.config import Config
from cct.errors import CctError

_seq = itertools.count()
UUIDS = [f"{n}{n}{n}{n}{n}{n}{n}{n}-1111-4111-8111-111111111111" for n in (1, 2)]
NAME = st.sampled_from(["a", "b"])
CONV = st.sampled_from(["", *UUIDS])
STEP = st.one_of(
    st.tuples(st.sampled_from(["spawn", "new"]), NAME, CONV),
    st.tuples(st.just("fields"), NAME, st.just("")),
    st.tuples(st.just("rename"), NAME, NAME),
    st.tuples(st.just("archive"), NAME, st.sampled_from(["", "hostb"])),
    st.tuples(st.just("unarchive"), NAME, st.just("")),
)


@pytest.fixture(scope="module")
def home(tmp_path_factory):
    return tmp_path_factory.mktemp("archjournal")


def _cfg(home):
    d = home / f"w{next(_seq)}"
    return Config.from_env({"HOME": str(d), "CCT_DIR": str(d / "cct"), "CCT_ROOT": str(d)})


def _stores(cfg):
    """(active, archived): the identity records on disk in each store, by cct id."""
    return dict(ids.iter_raw_records(cfg)), dict(ids.iter_raw_records(mapping.archive_config(cfg)))


def _events(cfg):
    return [e["seq"] for e in journal.read_events(cfg) if e.get("op") in journal.STORE_OPS]


def _named(store):
    return {r["name"]: r for r in store.values()}


def _trail(rec):
    """Every audit entry a record carries, oldest first."""
    return [*rec.get("archive_history", []), *filter(None, [rec.get("archive")])]


def _moved(rec):
    """A move tombstone: the conversation lives on another host (and may come back)."""
    return bool((rec.get("archive") or {}).get("moved_to"))


def _do(cfg, step):
    """One verb the way its caller runs it (lifecycle asks the archive guard, then writes)."""
    verb, name, arg = step
    cwd = cfg.env["HOME"]
    if verb == "spawn":  # `cct <name> [--id <uuid>]`
        mapping.refuse_archived(cfg, name, ident=arg)
        back = mapping.comes_back(cfg, name, arg)
        mapping.upsert(cfg, name, cwd=cwd, uuid=arg, engine="claude", allow_archived=back)
    elif verb == "new":  # `cct <name> --force-new-identity`
        mapping.refuse_archived(cfg, name, force_new=True, new_identity=True)
        mapping.upsert(cfg, name, cwd=cwd, uuid=arg, engine="claude", allow_archived=True)
    elif verb == "fields":
        mapping.set_fields(cfg, name, model="m")
    elif verb == "rename":
        mapping.rename_mapping(cfg, name, arg)
    else:  # archive (arg: the host of a move, or "") and unarchive
        mapping.archive_mapping(
            cfg, name, restore=verb == "unarchive", moved_to=arg, check=lambda _m: None
        )


@given(st.lists(STEP, max_size=9))
@example(
    [("spawn", "a", UUIDS[0]), ("archive", "a", ""), ("fields", "a", ""), ("spawn", "a", ""),
     ("rename", "a", "b"), ("spawn", "b", UUIDS[0]), ("spawn", "b", ""), ("rename", "b", "a"),
     ("unarchive", "a", ""), ("unarchive", "a", ""), ("archive", "a", "hostb"),
     ("archive", "b", ""), ("unarchive", "b", ""), ("new", "a", UUIDS[1]), ("archive", "a", ""),
     ("new", "a", ""), ("rename", "a", "a")]
)  # fmt: skip
@example(
    [("spawn", "a", UUIDS[0]), ("spawn", "b", UUIDS[1]), ("archive", "a", "hostb"),
     ("spawn", "a", UUIDS[0]), ("archive", "b", ""), ("new", "b", UUIDS[0]), ("fields", "a", "")]
)  # fmt: skip
def test_r1_r4_an_identity_is_in_one_store_and_the_journal_says_which(home, steps):
    cfg = _cfg(home)
    conv = {}  # every identity ever minted -> its conversation uuid
    for step in steps:
        verb, name, arg = step
        was_active, was_archived = _stores(cfg)
        was_events = _events(cfg)
        live, held = _named(was_active), _named(was_archived)
        back = mapping.comes_back(cfg, name, arg)
        refused = False
        try:
            _do(cfg, step)
        except CctError:
            refused = True
        active, archived = _stores(cfg)
        both = [*active.values(), *archived.values()]

        assert journal.replay(cfg) == active  # R1

        assert not set(active) & set(archived)  # R2: one store ...
        assert set(conv) <= set(active) | set(archived)  # ... and nothing is ever lost
        assert [mapping.is_archived(r) for r in both] == [False] * len(active) + [True] * len(
            archived
        )
        assert len({r["name"] for r in both}) == len(both)  # one identity per name
        owned = [r["engine_uuid"] for r in both if r["engine_uuid"] and not _moved(r)]
        assert len(set(owned)) == len(owned)  # one owner per conversation that lives here
        now = {r["cct_uuid"]: r["engine_uuid"] for r in both}
        spawned_onto = {r["cct_uuid"] for r in active.values() if r["name"] == name}
        moved = {cid for cid in conv if now[cid] != conv[cid]}
        assert moved <= (spawned_onto if verb in ("spawn", "new") and not refused else set())
        conv = now

        blocked = (
            (verb == "fields" and name in held)
            or (verb == "rename" and name != arg and (name in held or arg in held))
            or (verb == "spawn" and name in held and not back)
        )
        assert refused or not blocked  # R3: an archived name is reserved
        if refused:
            assert active == was_active
            assert verb in ("spawn", "new") or (archived, _events(cfg)) == (
                was_archived,
                was_events,
            )

        if verb in ("archive", "unarchive"):  # R4
            source = {**held, **(live if verb == "archive" else {})}
            assert refused == (name not in source)
            if not refused and (verb == "unarchive" or name in live):  # a real move (else X11)
                rec = (archived if verb == "archive" else active)[source[name]["cct_uuid"]]
                assert rec["archive_history"] == _trail(source[name])
                assert rec["archive"].get("moved_to", "") == arg


class _Cut(Exception):
    """The process died at this write."""


@contextlib.contextmanager
def _cut_at(k):
    """The k-th write of an archive move fails (journal row + record, mirror, one of the moves)."""
    n = itertools.count(1)

    def cut(real):
        def write(*a, **kw):
            if next(n) == k:
                raise _Cut
            return real(*a, **kw)

        return write

    with (
        mock.patch.object(mapping, "_journal_write", cut(mapping._journal_write)),
        mock.patch.object(mapping, "write_json_atomic", cut(mapping.write_json_atomic)),
        mock.patch.object(os, "rename", cut(os.rename)),
    ):
        yield


@given(st.booleans(), st.integers(1, 6), st.sampled_from(["archive", "unarchive"]))
@example(False, 1, "unarchive")  # cut before anything was written: still plainly active
@example(False, 2, "unarchive")  # the rider is on, nothing has moved
@example(False, 4, "archive")  # the record moved, the mirror did not
@example(True, 4, "archive")  # an unarchive cut between its two moves
@example(True, 6, "unarchive")  # the record is restored, the mirror still says archived
def test_r5_a_split_archive_move_is_finished_by_asking_again(home, restore, k, again):
    cfg = _cfg(home)
    cwd = cfg.env["HOME"]
    cid = mapping.upsert(cfg, "a", cwd=cwd, uuid=UUIDS[0], engine="claude")["cct_uuid"]
    for _ in range(restore):
        _do(cfg, ("archive", "a", ""))
    with pytest.raises(_Cut), _cut_at(min(k, 6 if restore else 4)):
        _do(cfg, ("unarchive" if restore else "archive", "a", ""))

    active, archived = _stores(cfg)
    assert [*active, *archived] == [cid]  # in exactly one store, wherever the cut fell
    rec = {**active, **archived}[cid]
    trail = _trail(rec)
    if mapping.is_archived(rec):  # the rider is on: the name is not usable, moved or not
        with pytest.raises(CctError):
            mapping.upsert(cfg, "a", cwd=cwd, engine="claude")
        with pytest.raises(CctError):
            mapping.set_fields(cfg, "a", model="m")
        assert _stores(cfg) == (active, archived)

    with contextlib.suppress(CctError):  # "no saved mapping": the unarchive had nothing left to do
        _do(cfg, (again, "a", ""))
    active, archived = _stores(cfg)
    assert [*active, *archived] == [cid]
    rec = {**active, **archived}[cid]
    assert (cid in archived) == mapping.is_archived(rec) == (again == "archive")
    assert journal.replay(cfg) == active
    assert _trail(rec)[: len(trail)] == trail  # the interrupted intent is kept too
    assert (mapping.load(cfg, "a") is None) == (again == "archive")
    assert (mapping.load(cfg, "a") or mapping.load_archived(cfg, "a"))["uuid"] == UUIDS[0]


@pytest.mark.xfail(strict=True, reason="X9: a moved conversation cannot come back (no fix PR yet)")
@given(NAME, st.sampled_from(UUIDS))
@example("a", UUIDS[0])
def test_x9_a_conversation_that_moved_away_can_come_back(home, name, uuid):
    cfg = _cfg(home)
    _do(cfg, ("spawn", name, uuid))
    _do(cfg, ("archive", name, "hostb"))  # `cct move <name> hostb` leaves this tombstone
    with contextlib.suppress(CctError):
        _do(cfg, ("spawn", name, uuid))  # the move back runs `cct <name> --id <uuid>` here
    assert [r["engine_uuid"] for r in _stores(cfg)[0].values()] == [uuid]


@pytest.mark.xfail(strict=True, reason="X11: a second archive rewrites the audit (no fix PR yet)")
@given(NAME, st.sampled_from(["", "hostb"]), st.sampled_from(["", "hostc"]))
@example("a", "hostb", "")
def test_x11_archiving_an_archived_identity_changes_nothing(home, name, moved_to, again):
    cfg = _cfg(home)
    _do(cfg, ("spawn", name, UUIDS[0]))
    _do(cfg, ("archive", name, moved_to))
    was = (_stores(cfg), _events(cfg))
    with contextlib.suppress(CctError):  # a fix may refuse the second archive or ignore it
        _do(cfg, ("archive", name, again))
    assert (_stores(cfg), _events(cfg)) == was


@pytest.mark.xfail(strict=True, reason="X13: a second set-aside in one second (no fix PR yet)")
@given(NAME)
@example("a")
def test_x13_two_identities_set_aside_in_one_second_each_get_a_name(home, name):
    cfg = _cfg(home)
    frozen = mock.patch.object(mapping.time, "strftime", return_value="20261223T000000Z")
    with contextlib.suppress(CctError), frozen:  # on main the third round is refused
        # each round retires the name for a new identity; no `for`: on main the loop never ends
        rounds = [
            (verb, name, arg)
            for conv in ["", *UUIDS]
            for verb, arg in (("new", conv), ("archive", ""))
        ]
        list(map(functools.partial(_do, cfg), rounds))
    assert len(_stores(cfg)[1]) == 3
