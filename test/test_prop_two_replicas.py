"""Two replica hosts on one primary (Fable lane 4, implicit invariants; theme: across hosts).

The mappings table holds every host's identities. A host reads only the rows that carry its own
label (`dbmappings.read_rows`), decides what it can from those, and the primary decides the rest
(`dbmappings._claims`): an ACTIVE name is one agent on the whole cluster, an archived name and a
conversation are reserved per host. The earlier themes ran one replica host. With a second one
next to it, neither pulling unless the program says so, each running the real `cct.mapping`
facade through the hop (real `dbq`, `dbmappingmirror`, `db.apply_lines` on an in-process primary;
the ssh transport is a function), and each host alone on a database of its own as the oracle:

  S1  A HOST DECIDES AS IF ALONE, except that a name active on the other host cannot become
      active here (spawn, rename target, unarchive, a move coming back): that step is refused
      and changes nothing, however stale this host's copy of the other host's rows is.
  S2  AN ACTIVE NAME IS ONE AGENT: the primary never holds two active rows with one name.
  S3  A HOST WRITES ONLY ITS OWN ROWS: no verb of the facade on one host changes a row of the
      other (the reach of X12, where a hand-built op does: none through the product's own verbs).
  S4  A HOST SEES ITS OWN: after every step its names, conversations and tombstones are what it
      would have alone, and after a pull its files are its rows.

One counterexample, the last test (strict xfail: no fix PR yet; write-up with the repro in
reviews/FABLE-INVARIANTS-2026-12-23.md, section "Session 5"):

  X22 A host label is one machine. Nothing checks it: the label defaults to the hostname, and a
      second machine with the same one reads the first machine's agents as its own after a pull
      and renames, rewrites and archives them.

Not covered here: hop mishaps (the replica-host properties run them on one host), a forced new
identity (two writes: the two-intents properties), routing a bare name to the host that has it
(test_where.py), and the import of file identities.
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

from cct import db, dbmappings, ids, journal, lifecycle, mapping, remote
from cct.config import Config
from cct.errors import CctError

_seq = itertools.count()
UUIDS = [f"{n}{n}{n}{n}{n}{n}{n}{n}-1111-4111-8111-111111111111" for n in (1, 2)]
NAME = st.sampled_from(["a", "b"])
VERB = st.one_of(
    st.tuples(st.sampled_from(["spawn", "fields"]), NAME, st.sampled_from(["", *UUIDS])),
    st.tuples(st.just("rename"), NAME, NAME),
    st.tuples(st.just("archive"), NAME, st.sampled_from(["", "elsewhere"])),
    st.tuples(st.sampled_from(["unarchive", "pull"]), NAME, st.just("")),
)
STEP = st.tuples(st.sampled_from([0, 1]), VERB)  # which host says it
# five databases per example: a third of the profile's examples, with long programs
FEWER = settings(max_examples=max(8, settings.default.max_examples // 3))


@pytest.fixture(scope="module")
def home(tmp_path_factory):
    return tmp_path_factory.mktemp("tworeplicas")


def _hop(primary):
    """The ssh hop to the primary as a function."""

    def run_io(_cfg, _host, _argv, *, input, deadline):  # noqa: A002 - transport
        answer = db.apply_lines(primary, input.decode(), atomic=False, snapshot=False)
        return SimpleNamespace(returncode=0, stdout=answer.encode(), stderr=b"")

    return run_io


def _worlds(home, labels=("hosta", "hostb")):
    """(primary, its two replica hosts, the same two hosts each alone on its own database)."""
    d = home / f"w{next(_seq)}"
    env = {"HOME": str(d), "CCT_ROOT": str(d), "CCT_TEST_MODE": "1", "CCT_DB": "on"}
    env = {**env, "CCT_DB_STORES": "mappings", "CCT_DB_PRIMARY": "local"}
    primary = Config.from_env({**env, "CCT_DIR": str(d / "p"), "CCT_HOST": "primary"})
    db.init(primary)
    hosts, alone = [], []
    for n, label in enumerate(labels):
        host = {**env, "CCT_DIR": str(d / f"r{n}"), "CCT_HOST": label}
        hosts.append(Config.from_env({**host, "CCT_DB_PRIMARY": "primaryhost"}))
        _pull(primary, hosts[n])
        alone.append(Config.from_env({**host, "CCT_DIR": str(d / f"x{n}")}))
        db.init(alone[n])
    return primary, hosts, alone


def _pull(primary, replica):
    body = db.snapshot_bytes(primary)
    db.install_replica(replica, body, db.snapshot_header(primary, body), out=io.StringIO())


def _do(cfg, step):
    """One verb the way its caller runs it (lifecycle asks the archive guard, then writes)."""
    verb, name, arg = step
    if verb == "spawn":  # `cct <name> [--id <uuid>]`
        mapping.refuse_archived(cfg, name, ident=arg)
        back = mapping.comes_back(cfg, name, arg)
        mapping.upsert(cfg, name, cwd="/w", uuid=arg, engine="claude", allow_archived=back)
    elif verb == "fields":
        mapping.set_fields(cfg, name, **({"uuid": arg} if arg else {"model": "m"}))
    elif verb == "rename":
        mapping.rename_mapping(cfg, name, arg)
    else:  # archive (arg: the host of a move, or "") and unarchive
        mapping.archive_mapping(
            cfg, name, restore=verb == "unarchive", moved_to=arg, check=lambda _m: None
        )


def _accepted(cfg, step):
    try:
        with contextlib.redirect_stderr(io.StringIO()):
            _do(cfg, step)
    except CctError:
        return False
    return True


def _view(cfg):
    """What a user can see: names with their conversation, archived names with where they went."""
    active = {n: mapping.load(cfg, n)["uuid"] for n in mapping.all_names(cfg)}
    archived = sorted(
        (n, m["uuid"], m["archive"].get("moved_to", ""))
        for n in mapping.archived_names(cfg)
        for m in [mapping.load_archived(cfg, n)]
    )
    return active, archived


def _rows(primary, label):
    """The primary's rows of one host, as stored."""
    query = "SELECT cct_uuid, body, seq FROM mappings WHERE host = ? ORDER BY cct_uuid"
    with contextlib.closing(db.open_local(primary)) as con:
        return [tuple(r) for r in con.execute(query, (label,))]


def _names_active_twice(primary):
    query = "SELECT name FROM mappings WHERE archived = 0 GROUP BY name HAVING COUNT(*) > 1"
    with contextlib.closing(db.open_local(primary)) as con:
        return [r[0] for r in con.execute(query)]


def _files_are_the_rows(cfg):
    disk = dict(ids.iter_raw_records(cfg))
    rows = {r["cct_uuid"]: r for r in dbmappings._records(cfg) if not mapping.is_archived(r)}
    return journal.replay(cfg) == disk and {
        cid: {**rec, "journal_seq": 0} for cid, rec in disk.items()
    } == {cid: {**rec, "journal_seq": 0} for cid, rec in rows.items()}


@FEWER
@given(st.lists(STEP, max_size=10))
@example(
    [(0, ("spawn", "a", UUIDS[0])), (1, ("spawn", "a", UUIDS[0])), (1, ("spawn", "b", UUIDS[0])),
     (1, ("rename", "b", "a")), (1, ("fields", "b", UUIDS[1])), (1, ("archive", "b", "")),
     (0, ("rename", "a", "b")), (1, ("unarchive", "b", "")), (1, ("pull", "a", "")),
     (0, ("archive", "b", "elsewhere")), (1, ("unarchive", "b", "")), (0, ("spawn", "b", UUIDS[0])),
     (0, ("pull", "b", "")), (1, ("archive", "b", "elsewhere")), (0, ("spawn", "b", UUIDS[0])),
     (1, ("spawn", "b", UUIDS[1])), (0, ("fields", "a", "")), (0, ("rename", "b", "b"))],
)  # fmt: skip
def test_s1_to_s4_two_hosts_share_active_names_and_nothing_else(home, prog):
    primary, hosts, alone = _worlds(home)
    with (
        mock.patch.object(remote, "run_io", _hop(primary)),
        mock.patch.object(lifecycle, "_spawn_detached", return_value=None),  # no real drainer
    ):
        for h, step in prog:
            verb, name, arg = step
            me, other = hosts[h], hosts[1 - h]
            if verb == "pull":
                _pull(primary, me)
                assert _files_are_the_rows(me), (h, step)  # S4
                continue
            theirs, seen = _rows(primary, other.host_label), _view(me)
            target = arg if verb == "rename" else name
            claims = verb in ("spawn", "unarchive") or (
                verb == "rename" and name != arg and mapping.load(me, name)
            )
            if claims and not mapping.load(me, target) and mapping.load(alone[1 - h], target):
                assert not _accepted(me, step), (h, step)  # S1: the other host has that name
                assert _view(me) == seen, (h, step)
            else:
                assert _accepted(me, step) == _accepted(alone[h], step), (h, step)  # S1
            assert _view(me) == _view(alone[h]), (h, step)  # S4
            assert _rows(primary, other.host_label) == theirs, (h, step)  # S3
            assert _names_active_twice(primary) == [], (h, step)  # S2


@pytest.mark.xfail(strict=True, reason="X22: two machines with one host label share identities")
@given(st.sampled_from([("fields", "a", ""), ("rename", "a", "b"), ("archive", "a", "")]))
def test_x22_a_host_label_is_one_machine(home, step):
    """The two "machines" differ in their CCT_DIR only. A fix needs something that tells two
    machines apart (the label does not); this test must then give the second machine another."""
    primary, (first, second), _ = _worlds(home, labels=("box-a", "box-a"))
    with (
        mock.patch.object(remote, "run_io", _hop(primary)),
        mock.patch.object(lifecycle, "_spawn_detached", return_value=None),
    ):
        _do(first, ("spawn", "a", UUIDS[0]))  # the first machine's agent
        mine = _rows(primary, "box-a")
        _pull(primary, second)
        said = _accepted(second, step)  # the second machine, about a name it never spawned
    assert (said, _rows(primary, "box-a")) == (False, mine)
