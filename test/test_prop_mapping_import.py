"""File identities into the DB (Fable lane 4, implicit invariants; theme: `cct db import-mappings`).

A host that turns `CCT_DB_STORES=mappings` on stops reading its mapping files and reads the
primary's rows. `cct db import-mappings --apply` is the one step that carries what the files held
across, and from then on every verb is decided by the primary from the imported rows. The cutover
assumes three things nobody checks together: the import loses nothing, it can be run again, and
the host goes on deciding as it did. Stated against the real `dbmappingimport.run` over file-mode
worlds built by generated programs (spawns with and without a conversation, forced new
identities, field writes with a rider, renames, archives plain and moved, unarchives), with the
same program continued in file mode, and run from scratch in DB mode, as the two oracles:

  D1  NOTHING IS LOST. After the import every name, active and archived, loads with exactly the
      fields it had in the files (riders such as the roll `history` included).
  D2  THE DRY RUN TELLS AND TOUCHES NOTHING. It changes neither a row nor a file, and it accepts
      exactly when the apply does; a refused import (two names on one conversation, the X5
      state, which a cct before #1415 could write) commits no row at all.
  D3  AGAIN IS NOTHING. A second import commits no record and changes no row.
  D4  THE FILES ARE THE ROWS afterwards, and the local journal replays to them.
  D5  THE HOST DECIDES AS BEFORE. The rest of the program is accepted and refused at the same
      steps, with the same names, conversations and tombstones, as in file mode and as in a DB
      world that never had files (the known file-mode bugs masked, as in the DB-mode identity
      properties).
  D6  FROM A REPLICA HOST, THROUGH ANY MISHAP OF THE HOP (unreached, dropped twice past the
      commit, answer lost, writer killed): one drain, one pull and the import said again leave
      every identity on the primary once, and the host showing what its files held.

No counterexample. Not a bug, by the cutover order in DESIGN-DB.md: on a replica host the
imported identities are readable only after the next pull (an import writes no receipt), and a
record file mode accepted with a value the primary refuses (a non-integer `started_at`) stops the
whole import, which names the file.

Not covered here: a staged import for another owner on the primary (`--host`), legacy mappings
without an identity record ("reconcile first"), and the report of conflicting claims.
"""

import contextlib
import io
import itertools
import re
from types import SimpleNamespace
from unittest import mock

import proptest_gens  # noqa: F401  (registers and loads the gate / deep profile)
import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from cct import (
    db,
    dbmappingimport,
    dbmappings,
    dbq,
    ids,
    journal,
    lifecycle,
    mapping,
    outbox,
    remote,
)
from cct.config import Config
from cct.errors import CctError

_seq = itertools.count()
UUIDS = [f"{n}{n}{n}{n}{n}{n}{n}{n}-1111-4111-8111-111111111111" for n in (1, 2)]
NAME = st.sampled_from(["a", "b"])
STEP = st.one_of(
    st.tuples(st.sampled_from(["spawn", "new", "fields"]), NAME, st.sampled_from(["", *UUIDS])),
    st.tuples(st.just("rename"), NAME, NAME),
    st.tuples(st.just("archive"), NAME, st.sampled_from(["", "hostb"])),
    st.tuples(st.just("unarchive"), NAME, st.just("")),
)
PROGRAM = st.lists(STEP, max_size=8)
# what the link does on each try of the import's hop; `kill` ends the writer after the commit
LINK = {"": [], "lost": ["lost", "lost"], "drop2": ["drop", "drop"], "kill": ["kill"]}
LINK["down"] = ["down", "down"]
ASIDE = re.compile(r"-archived-\w+(-\d+)?$")  # `<name>-archived-<UTC time>[-<n>]`, set aside
ON = {"CCT_DB": "on", "CCT_DB_STORES": "mappings", "CCT_DB_PRIMARY": "local"}
# three worlds and two databases per example: a third of the profile's examples
FEWER = settings(max_examples=max(8, settings.default.max_examples // 3))


@pytest.fixture(scope="module")
def home(tmp_path_factory):
    return tmp_path_factory.mktemp("mappingimport")


def _env(home):
    d = home / f"w{next(_seq)}"
    return {"HOME": str(d), "CCT_DIR": str(d / "cct"), "CCT_ROOT": str(d), "CCT_TEST_MODE": "1"}


def _db_host(env, **more):
    """The host of `env` with its mappings in the database (its own, unless `more` says else)."""
    cfg = Config.from_env({**env, **ON, **more})
    cfg.ensure_dirs()
    return cfg


def _do(cfg, step):
    """One verb the way its caller runs it (lifecycle asks the archive guard, then writes)."""
    verb, name, arg = step
    if verb == "spawn":  # `cct <name> [--id <uuid>]`
        mapping.refuse_archived(cfg, name, ident=arg)
        back = mapping.comes_back(cfg, name, arg)
        mapping.upsert(cfg, name, cwd="/w", uuid=arg, engine="claude", allow_archived=back)
    elif verb == "new":  # `cct <name> --force-new-identity`
        mapping.refuse_archived(cfg, name, force_new=True, new_identity=True)
        mapping.upsert(cfg, name, cwd="/w", uuid=arg, engine="claude", allow_archived=True)
    elif verb == "fields":  # a conversation id, or a model and a rider no spawn names
        fields = {"uuid": arg} if arg else {"model": "m", "history": [{"uuid": "older"}]}
        mapping.set_fields(cfg, name, **fields)
    elif verb == "rename":
        mapping.rename_mapping(cfg, name, arg)
    else:  # archive (arg: the host of a move, or "") and unarchive
        mapping.archive_mapping(
            cfg, name, restore=verb == "unarchive", moved_to=arg, check=lambda _m: None
        )


def _accepted(cfg, step):
    try:
        _do(cfg, step)
    except CctError:
        return False
    return True


def _run(steps, reference, *worlds):
    """The program on every world; the steps file mode is known to get wrong are left out."""
    for step in steps:
        verb, name, arg = step
        absent, held = mapping.load(reference, name) is None, mapping.archived_names(reference)
        if (
            (verb == "fields" and absent)  # X7: file mode creates the name
            or (verb == "fields" and mapping.uuid_owner(reference, arg, exclude=name))  # X5
            or (verb == "spawn" and mapping.comes_back(reference, name, arg))  # X9
            or (verb == "archive" and absent)  # X11
            or (verb == "new" and absent and any(ASIDE.sub("", n) == name for n in held))  # X13
            or (verb == "rename" and (absent or name == arg))  # a repeated rename, not a bug
        ):
            continue
        said = _accepted(reference, step)
        for cfg in worlds:
            assert _accepted(cfg, step) == said, step  # D5 (and the file-mode twin of E1)
            assert _view(cfg) == _view(reference), step


def _view(cfg):
    """What a user can see: names with their conversation, archived names with where they went."""
    active = {n: mapping.load(cfg, n)["uuid"] for n in mapping.all_names(cfg)}
    archived = sorted(
        (ASIDE.sub("-archived-<time>", n), m["uuid"], m["archive"].get("moved_to", ""))
        for n in mapping.archived_names(cfg)
        for m in [mapping.load_archived(cfg, n)]
    )
    return active, archived


def _everything(cfg):
    """Every saved mapping, active and archived, with every field a reader is served."""
    saved = [mapping.load(cfg, n) for n in mapping.all_names(cfg)]
    saved += [mapping.load_archived(cfg, n) for n in mapping.archived_names(cfg)]
    return sorted(
        ({k: v for k, v in m.items() if k not in ("journal_seq", "schema")} for m in saved),
        key=lambda m: m["cct_uuid"],
    )


def _import(cfg, *, apply):
    """`cct db import-mappings [--apply]`: (accepted, what it printed)."""
    out = io.StringIO()
    try:
        with contextlib.redirect_stderr(io.StringIO()):
            dbmappingimport.run(cfg, apply=apply, out=out)
    except (CctError, SystemExit):
        return False, out.getvalue()
    return True, out.getvalue()


def _rows(primary):
    query = "SELECT cct_uuid, host, body FROM mappings ORDER BY cct_uuid"
    with contextlib.closing(db.open_local(primary)) as con:
        return [tuple(r) for r in con.execute(query)]


def _files_are_the_rows(cfg):
    disk = dict(ids.iter_raw_records(cfg))
    rows = {r["cct_uuid"]: r for r in dbmappings._records(cfg) if not mapping.is_archived(r)}
    return journal.replay(cfg) == disk and {
        cid: {**rec, "journal_seq": 0} for cid, rec in disk.items()
    } == {cid: {**rec, "journal_seq": 0} for cid, rec in rows.items()}


@FEWER
@given(PROGRAM, PROGRAM)
@example(
    [("spawn", "a", UUIDS[0]), ("fields", "a", ""), ("spawn", "b", ""), ("fields", "b", UUIDS[0]),
     ("fields", "c", ""), ("rename", "b", "c"), ("rename", "b", "b"), ("archive", "a", "hostb"),
     ("archive", "a", ""), ("spawn", "a", UUIDS[0]), ("spawn", "b", UUIDS[1]), ("archive", "b", ""),
     ("new", "b", ""), ("archive", "b", ""), ("new", "b", ""), ("unarchive", "a", "")],
    [("spawn", "a", ""), ("fields", "b", UUIDS[1]), ("archive", "b", ""), ("unarchive", "b", ""),
     ("rename", "a", "b"), ("new", "a", UUIDS[1]), ("archive", "a", "hostb")],
)  # fmt: skip
def test_d1_to_d5_an_import_loses_nothing_and_the_host_decides_as_before(home, before, after):
    files, env = Config.from_env(_env(home)), _env(home)
    moved, reference = Config.from_env(env), _db_host(_env(home))
    db.init(reference)
    with mock.patch.object(mapping.time, "strftime", return_value="20261223T000000Z"):
        _run(before, reference, files, moved)
    held = _everything(moved)
    moved = _db_host(env)  # the cutover: the same host, the store turned on
    db.init(moved)
    assert _import(moved, apply=False)[0] and _rows(moved) == []  # D2
    assert _import(moved, apply=True)[0]
    assert _everything(moved) == held  # D1
    rows = _rows(moved)
    assert "committed" not in _import(moved, apply=True)[1] and _rows(moved) == rows  # D3
    assert _files_are_the_rows(moved)  # D4
    with mock.patch.object(mapping.time, "strftime", return_value="20261224T000000Z"):
        _run(after, reference, files, moved)  # D5
    assert _files_are_the_rows(moved)


def test_d2_a_refused_import_commits_nothing_and_the_dry_run_says_so(home):
    env = _env(home)
    files = Config.from_env(env)
    # X5: files a cct from before #1415 wrote can hold two names on one conversation
    with mock.patch.object(mapping, "uuid_owner", return_value=None):
        for step in [("spawn", "a", UUIDS[0]), ("spawn", "b", ""), ("fields", "b", UUIDS[0])]:
            _do(files, step)
    moved = _db_host(env)
    db.init(moved)
    assert [_import(moved, apply=False)[0], _import(moved, apply=True)[0]] == [False, False]
    assert _rows(moved) == []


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


def _pull(primary, replica):
    body = db.snapshot_bytes(primary)
    db.install_replica(replica, body, db.snapshot_header(primary, body), out=io.StringIO())


@FEWER
@given(PROGRAM, st.sampled_from(sorted(LINK)))
@example([("spawn", "a", UUIDS[0]), ("archive", "a", "hostb"), ("spawn", "b", "")], "lost")
@example([("spawn", "a", UUIDS[0]), ("archive", "a", ""), ("new", "a", UUIDS[1])], "drop2")
@example([("spawn", "a", ""), ("fields", "a", "")], "kill")
@example([("spawn", "a", ""), ("spawn", "b", UUIDS[1])], "down")
@example([("spawn", "b", UUIDS[1]), ("rename", "b", "a")], "")
def test_d6_an_import_from_a_replica_host_survives_every_mishap_of_the_hop(home, steps, how):
    env = _env(home)
    files, reference = Config.from_env(env), _db_host(_env(home))
    primary = _db_host(_env(home), CCT_HOST="primary")
    db.init(reference)
    db.init(primary)
    _run(steps, reference, files)
    held = _everything(files)
    moved = _db_host(env, CCT_HOST="replica", CCT_DB_PRIMARY="primaryhost")
    _pull(primary, moved)
    link = _Link(primary)
    with (
        mock.patch.object(remote, "run_io", link.run_io),
        mock.patch.object(lifecycle, "_spawn_detached", return_value=None),  # no real drainer
    ):
        link.plan = list(LINK[how])
        said = _import(moved, apply=True)[0]
        link.plan = []
        assert said == (how == "") or not held, (how, said)  # with nothing to import no hop
        with mock.patch.object(outbox, "writer_alive", return_value=False):
            dbq.drain(moved, "mappings", out=io.StringIO())
        _pull(primary, moved)
        assert _import(moved, apply=True)[0]  # said again
        _pull(primary, moved)
    assert len(_rows(primary)) == len(held) and _everything(moved) == held
    assert dbq.pending(moved, "mappings") == []
