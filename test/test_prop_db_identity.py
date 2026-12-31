"""Identity in DB mode, run against file mode (Fable lane 4, implicit invariants; theme: identity).

With `CCT_DB_STORES=mappings` every identity write is an intent the primary decides
(`dbmappings.apply_op`) and the files are a projection of its answer. The earlier themes of this
lane read that code and wrote "DB mode: not affected (read, not run)" next to five file-mode
counterexamples. This file runs it: the real `cct.mapping` facade on the DB primary
host, with the same generated programs of spawns, forced new identities, field writes, renames,
archives (plain and moved) and unarchives that the file-mode properties use.

  E1  THE TWO MODES DECIDE ALIKE. The same program run in file mode and in DB mode is accepted
      or refused at the same steps and shows the same names, conversations and move tombstones,
      apart from the steps where file mode is known to be wrong (masked, each with its X number).
  E2  THE FILES ARE THE ROWS. After every DB-mode step the identity records on disk are exactly
      the primary's active rows of this host, and replaying the local journal gives the same.
  E3  THE PRIMARY HOLDS WHAT FILE MODE BREAKS. In DB mode a conversation uuid owned by another
      name is refused on a field write too (X5), a field a spawn does not name survives it
      (X6), a field write never creates a name (X7), a moved conversation comes back (X9),
      archiving an archived name changes nothing (X11), and a second identity set aside under
      one name in the same second gets its own name (X13).

The last test pins a counterexample this lane found, now fixed (write-up with the repro in
reviews/FABLE-INVARIANTS-2026-12-23.md, section "Session 3"):

  X12 Only the owner host changes an identity. It held for spawn, rename, archive and unarchive;
      a field, tag or cwd write from another host that named the identity was applied, the
      conversation uuid included.

Not covered here: a replica host's side (the hop, the receipts overlay), the import of file
identities into the DB (test_dbmappings.py), and X8 (in DB mode an unknown journal op is stored
as `repoint`, so the replay has nothing to skip).
"""

import itertools
import re
from unittest import mock

import proptest_gens  # noqa: F401  (registers and loads the gate / deep profile)
import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from cct import db, dbmappings, ids, journal, mapping
from cct.config import Config
from cct.errors import CctError

_seq = itertools.count()
UUIDS = [f"{n}{n}{n}{n}{n}{n}{n}{n}-1111-4111-8111-111111111111" for n in (1, 2)]
NAME = st.sampled_from(["a", "b"])
CONV = st.sampled_from(["", *UUIDS])
STEP = st.one_of(
    st.tuples(st.sampled_from(["spawn", "new", "fields"]), NAME, CONV),
    st.tuples(st.just("rename"), NAME, NAME),
    st.tuples(st.just("archive"), NAME, st.sampled_from(["", "hostb"])),
    st.tuples(st.just("unarchive"), NAME, st.just("")),
)
ASIDE = re.compile(r"-archived-\w+(-\d+)?$")  # `<name>-archived-<UTC time>[-<n>]`, set aside
# a primary per example costs a database: a third of the profile's examples, with long programs
FEWER = settings(max_examples=max(8, settings.default.max_examples // 3))


@pytest.fixture(scope="module")
def home(tmp_path_factory):
    return tmp_path_factory.mktemp("dbidentity")


def _cfg(home, *, db_mode):
    d = home / f"w{next(_seq)}"
    env = {"HOME": str(d), "CCT_DIR": str(d / "cct"), "CCT_ROOT": str(d), "CCT_TEST_MODE": "1"}
    if not db_mode:
        return Config.from_env(env)
    on = {"CCT_DB": "on", "CCT_DB_PRIMARY": "local", "CCT_DB_STORES": "mappings"}
    cfg = Config.from_env({**env, **on, "CCT_DB_DIR": str(d / "db")})
    db.init(cfg)
    return cfg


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
        mapping.set_fields(cfg, name, **({"uuid": arg} if arg else {"model": "m"}))
    elif verb == "rename":
        mapping.rename_mapping(cfg, name, arg)
    else:  # archive (arg: the host of a move, or "") and unarchive
        mapping.archive_mapping(
            cfg, name, restore=verb == "unarchive", moved_to=arg, check=lambda _m: None
        )


def _try(cfg, step):
    """True when the step was accepted."""
    try:
        _do(cfg, step)
    except CctError:
        return False
    return True


def _view(cfg):
    """What a user can see: names with their conversation, archived names with where they went."""
    active = {n: mapping.load(cfg, n)["uuid"] for n in mapping.all_names(cfg)}
    archived = sorted(
        (ASIDE.sub("-archived-<time>", n), m["uuid"], m["archive"].get("moved_to"))
        for n in mapping.archived_names(cfg)
        for m in [mapping.load_archived(cfg, n)]
    )
    return active, archived


def _file_mode_is_known_wrong(cfg, step):
    """The steps E1 leaves out: `cfg` is the DB-mode world, which is the reference there."""
    verb, name, arg = step
    absent, held = mapping.load(cfg, name) is None, mapping.archived_names(cfg)
    return (
        (verb == "fields" and absent)  # X7: file mode creates the name
        or (verb == "fields" and bool(mapping.uuid_owner(cfg, arg, exclude=name)))  # X5
        or (verb == "spawn" and mapping.comes_back(cfg, name, arg))  # X9
        or (verb == "archive" and absent)  # X11: a second archive (or nothing there at all)
        or (verb == "new" and absent and any(ASIDE.sub("", n) == name for n in held))  # X13
        # not a bug: DB mode answers a repeated rename with the finished one, file mode refuses
        or (verb == "rename" and (absent or name == arg))
    )


@FEWER
@given(st.lists(STEP, max_size=7))
@example(
    [("fields", "a", ""), ("spawn", "a", UUIDS[0]), ("spawn", "b", ""), ("fields", "b", UUIDS[0]),
     ("fields", "b", UUIDS[1]), ("rename", "b", "a"), ("archive", "a", "hostb"),
     ("archive", "a", ""), ("spawn", "a", ""), ("spawn", "a", UUIDS[0]), ("fields", "a", ""),
     ("new", "a", ""), ("rename", "a", "a"), ("rename", "a", "b"), ("archive", "a", ""),
     ("new", "a", UUIDS[1]), ("unarchive", "a", ""), ("archive", "b", ""), ("unarchive", "b", "")]
)  # fmt: skip
def test_e1_e2_db_mode_and_file_mode_decide_alike_and_the_files_are_the_rows(home, steps):
    files, base = _cfg(home, db_mode=False), _cfg(home, db_mode=True)
    for step in steps:
        if _file_mode_is_known_wrong(base, step):
            continue
        assert _try(base, step) == _try(files, step), step  # E1: the same decision ...
        assert _view(base) == _view(files), step  # ... and the same visible state

        disk = dict(ids.iter_raw_records(base))  # E2
        rows = {r["cct_uuid"]: r for r in dbmappings._records(base) if not mapping.is_archived(r)}
        assert {cid: {**rec, "journal_seq": 0} for cid, rec in disk.items()} == {
            cid: {**rec, "journal_seq": 0} for cid, rec in rows.items()
        }
        assert journal.replay(base) == disk


def test_e3_the_primary_holds_what_file_mode_breaks(home):
    cfg = _cfg(home, db_mode=True)
    cwd = cfg.env["HOME"]
    for step in [("spawn", "a", UUIDS[0]), ("spawn", "b", ""), ("fields", "a", "")]:
        _do(cfg, step)
    seen = _view(cfg)
    assert not _try(cfg, ("fields", "b", UUIDS[0]))  # X5: a's conversation, on a field write
    assert not _try(cfg, ("fields", "c", UUIDS[1]))  # X7: no such name, and none is made
    assert not _try(cfg, ("fields", "c", ""))
    assert _view(cfg) == seen

    mapping.set_fields(cfg, "a", history=[{"uuid": "older"}])  # X6: a rider of the roll repoint
    mapping.upsert(cfg, "a", cwd=cwd, resume_status="ok")
    assert mapping.load(cfg, "a")["history"] == [{"uuid": "older"}]

    _do(cfg, ("archive", "a", "hostb"))
    tombstone = mapping.load_archived(cfg, "a")
    _do(cfg, ("archive", "a", ""))  # X11: asked again, nothing is rewritten
    assert mapping.load_archived(cfg, "a") == tombstone
    assert not _try(cfg, ("spawn", "a", UUIDS[1]))  # another conversation: still reserved
    _do(cfg, ("spawn", "a", UUIDS[0]))  # X9: the conversation that moved away comes back
    back = mapping.load(cfg, "a")
    assert (back["uuid"], back["cct_uuid"]) == (UUIDS[0], tombstone["cct_uuid"])
    assert back["history"] == [{"uuid": "older"}]
    assert back["archive_history"] == [tombstone["archive"]]  # the tombstone is in the audit

    with mock.patch.object(mapping.time, "strftime", return_value="20261223T000000Z"):
        for _ in range(2):  # X13: two identities set aside under one name in one second
            _do(cfg, ("archive", "b", ""))
            _do(cfg, ("new", "b", ""))
    assert [n for n in mapping.archived_names(cfg) if n.startswith("b-")] == [
        "b-archived-20261223T000000Z",
        "b-archived-20261223T000000Z-2",
    ]


@given(st.sampled_from(["cwd", "fields", "tags"]))
@example("cwd")
@example("fields")
@example("tags")
def test_x12_only_the_owner_host_changes_an_identity(home, verb):
    cfg = _cfg(home, db_mode=True)
    mapping.upsert(cfg, "a", cwd="/w", uuid=UUIDS[0], engine="claude")
    mine = mapping.load(cfg, "a")
    args = {
        "cwd": {"old": "/w", "new": "/elsewhere"},
        "fields": {"fields": {"uuid": UUIDS[1]}},
        "tags": {"ops": ["+theirs"]},
    }[verb]
    args = {"name": "a", "cct_uuid": mine["cct_uuid"], **args}
    op = db.make_op(cfg, dbmappings.STORE, verb, args, writer="w@otherhost")
    op["host"] = "otherhost"  # what the primary reads as the asking host
    result = db.apply(cfg, [op])[0]
    assert result["outcome"] == db.REFUSED
    assert f"belongs to {cfg.host_label}:a; requested by otherhost:a" in result["detail"]
    assert mapping.load(cfg, "a") == mine
    op = db.make_op(cfg, dbmappings.STORE, verb, args, writer="w@here")
    assert db.apply(cfg, [op])[0]["outcome"] == db.APPLIED  # the same write from the owner


def test_x12_another_host_cannot_plant_an_identity_under_an_owner(home):
    """An import only adds rows, but a planted one would block the owner's name or conversation."""
    cfg = _cfg(home, db_mode=True)

    def imported(cid, uuid, *, owner, asking):
        rec = ids.from_legacy(f"n-{cid}", {"engine": "claude", "uuid": uuid}, cid)
        args = {"bodies": [rec], "owner": owner}
        op = db.make_op(cfg, dbmappings.STORE, "import", args, writer=f"w@{asking}")
        return db.apply(cfg, [{**op, "host": asking}])[0]

    here = cfg.host_label
    planted = imported("c1", UUIDS[0], owner=here, asking="otherhost")
    assert planted["outcome"] == db.REFUSED
    assert f"import for {here} requested by otherhost" in planted["detail"]
    assert imported("c2", UUIDS[0], owner="third", asking="otherhost")["outcome"] == db.REFUSED
    assert mapping.all_names(cfg) == []
    mapping.upsert(cfg, "a", cwd="/w", uuid=UUIDS[0], engine="claude")  # nothing is blocked
    assert imported("c3", UUIDS[1], owner="otherhost", asking="otherhost")["outcome"] == db.APPLIED
    # the staged import, run on the primary for an owner that cannot do it itself
    assert imported("c4", "", owner="third", asking=here)["outcome"] == db.APPLIED
