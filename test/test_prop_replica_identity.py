"""Identity on a replica host (Fable lane 4, implicit invariants; theme: the replica side).

On every host but the DB primary an identity write is a hop: the intent travels to the primary,
the answer (a receipt with the committed row) comes back, is kept in a receipts file that reads
overlay on the local replica, and is projected onto the identity files. Nothing says what a
caller may assume when a piece of that goes missing. Stated against the real `cct.mapping`
facade on a replica host, the real `dbq` journal, `dbmappingmirror` and `db.apply_lines` on an
in-process primary (only the ssh transport is a function), over generated programs of spawns,
field writes, renames, archives, unarchives and pulls, each step with one generated mishap:

  H1  THE HOP DECIDES AS THE PRIMARY WOULD. The same program run on the primary itself (the
      differential oracle) is accepted or refused at the same steps and shows the same names,
      conversations and tombstones.
  H2  A HOST READS ITS OWN WRITES at once, before any pull, and still does when a pull that
      started before the write installs its older snapshot afterwards.
  H3  AT MOST ONCE. A link that drops after the commit is asked again with the same op id; two
      unanswered tries leave the write queued (rc 9) and ONE drain settles it; a writer killed
      after the commit is settled by the next drain. The primary's op log has one row per intent.
  H4  AN UNREACHED PRIMARY CHANGES NOTHING: no op, no row, no file, nothing left pending.
  H5  QUEUED MEANS NOT SEEN YET. Until that drain the host is behind by exactly the queued write.
  H6  THE FILES ARE THE ROWS. After every confirmed step the identity records on disk are this
      host's rows and the local journal replays to them. A projection cut at any of its three
      crash points, with more writes on top, is whole again after the next pull.

No counterexample. Not covered here: a forced new identity and a move back (two intents in one
verb, covered on the primary by the DB-mode identity properties), a second replica host (X12),
the incremental row fetch of a pull (its own theme), and what a caller does while its write is
queued.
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

from cct import db, dbmappings, dbq, ids, journal, lifecycle, mapping, outbox, remote
from cct.config import Config
from cct.errors import CctError

_seq = itertools.count()
UUIDS = [f"{n}{n}{n}{n}{n}{n}{n}{n}-1111-4111-8111-111111111111" for n in (1, 2)]
NAME = st.sampled_from(["a", "b"])
STEP = st.one_of(
    st.tuples(st.sampled_from(["spawn", "fields"]), NAME, st.sampled_from(["", *UUIDS])),
    st.tuples(st.just("rename"), NAME, NAME),
    st.tuples(st.sampled_from(["archive", "unarchive"]), NAME, st.just("")),
    st.tuples(st.just("pull"), st.just(""), st.just("")),
)
# what the link does on each try of the step's hop; `kill` ends the writer after the commit
LINK = {"drop": ["drop"], "lost": ["lost", "lost"], "drop2": ["drop", "drop"], "kill": ["kill"]}
LINK["down"] = ["down", "down"]
CRASH = ("append", "record", "mirror")  # the projection's crash points (`mapping._crash`)
HOW = st.sampled_from(["", "", "race", *LINK, *CRASH])
ASIDE = re.compile(r"-archived-\w+(-\d+)?$")  # `<name>-archived-<UTC time>[-<n>]`, set aside
# three databases per example: a third of the profile's examples, with long programs
FEWER = settings(max_examples=max(8, settings.default.max_examples // 3))


@pytest.fixture(scope="module")
def home(tmp_path_factory):
    return tmp_path_factory.mktemp("replica")


# what ssh itself prints when it never reached the host (any other failure may have committed)
NO_ROUTE = b"ssh: connect to host primaryhost port 22: Connection refused"


class _Link:
    """The ssh hop to the primary as a function, with the mishaps planned for the next tries."""

    def __init__(self, primary):
        self.primary, self.plan, self.tries = primary, [], 0

    def run_io(self, _cfg, _host, argv, *, input, deadline):  # noqa: A002 - transport
        self.tries += 1
        mishap = self.plan.pop(0) if self.plan else ""
        if mishap == "down":
            return SimpleNamespace(returncode=255, stdout=b"", stderr=NO_ROUTE)
        answer = db.apply_lines(self.primary, input.decode(), atomic=False, snapshot=False)
        if mishap == "kill":
            raise SystemExit("the writer was killed after the primary committed")
        if mishap == "lost":
            raise remote._lost_answer("no answer within the deadline")
        if mishap == "drop":
            return SimpleNamespace(returncode=255, stdout=b"", stderr=b"connection reset")
        assert argv[:3] == ["db", "apply", "--stdin"]
        return SimpleNamespace(returncode=0, stdout=answer.encode(), stderr=b"")


def _worlds(home):
    """(primary, a replica host of it, the same host as its own primary: the reference)."""
    d = home / f"w{next(_seq)}"
    env = {"HOME": str(d), "CCT_ROOT": str(d), "CCT_TEST_MODE": "1", "CCT_DB": "on"}
    env = {**env, "CCT_DB_STORES": "mappings", "CCT_HOST": "replica", "CCT_DB_PRIMARY": "local"}
    primary = Config.from_env({**env, "CCT_DIR": str(d / "p"), "CCT_HOST": "primary"})
    replica = Config.from_env({**env, "CCT_DIR": str(d / "r"), "CCT_DB_PRIMARY": "primaryhost"})
    reference = Config.from_env({**env, "CCT_DIR": str(d / "x")})
    db.init(primary)
    db.init(reference)
    _install(replica, _snapshot(primary))
    return primary, replica, reference


def _snapshot(primary):
    body = db.snapshot_bytes(primary)
    return body, db.snapshot_header(primary, body)


def _install(replica, snapshot):
    db.install_replica(replica, *snapshot, out=io.StringIO())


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
    else:  # archive and unarchive
        mapping.archive_mapping(cfg, name, restore=verb == "unarchive", check=lambda _m: None)


def _answer(cfg, step, crash=""):
    """ "ok", "killed", or the rc of the refusal, with the projection cut at `crash`."""

    def cut(_cfg, phase):
        if phase == crash:
            raise OSError("the projection was interrupted here")

    try:
        with mock.patch.object(mapping, "_crash", cut), contextlib.redirect_stderr(io.StringIO()):
            _do(cfg, step)
    except SystemExit:
        return "killed"
    except CctError as e:
        return f"rc{e.exit_code}"
    return "ok"


def _drain(cfg, *, writer_gone=False):
    alive = (lambda *_a: False) if writer_gone else outbox.writer_alive
    with mock.patch.object(outbox, "writer_alive", alive):
        dbq.drain(cfg, "mappings", out=io.StringIO())


def _view(cfg):
    """What a user can see: names with their conversation, archived names with where they went."""
    active = {n: mapping.load(cfg, n)["uuid"] for n in mapping.all_names(cfg)}
    archived = sorted(
        (ASIDE.sub("-archived-<time>", n), m["uuid"], m["archive"].get("moved_to"))
        for n in mapping.archived_names(cfg)
        for m in [mapping.load_archived(cfg, n)]
    )
    return active, archived


def _ops(cfg):
    """How many identity intents this primary has recorded."""
    with contextlib.closing(db.open_local(cfg)) as con:
        return con.execute("SELECT COUNT(*) FROM ops WHERE store = 'mappings'").fetchone()[0]


def _files_are_the_rows(cfg):
    disk = dict(ids.iter_raw_records(cfg))
    rows = {r["cct_uuid"]: r for r in dbmappings._records(cfg) if not mapping.is_archived(r)}
    return journal.replay(cfg) == disk and {
        cid: {**rec, "journal_seq": 0} for cid, rec in disk.items()
    } == {cid: {**rec, "journal_seq": 0} for cid, rec in rows.items()}


@FEWER
@given(st.lists(st.tuples(STEP, HOW), max_size=8))
@example(
    [(("spawn", "a", UUIDS[0]), "drop"), (("fields", "a", ""), "lost"),
     (("fields", "b", ""), "lost"), (("spawn", "b", ""), "down"), (("spawn", "b", ""), "race"),
     (("rename", "b", "a"), "append"), (("fields", "b", UUIDS[0]), "record"),
     (("fields", "b", UUIDS[1]), "mirror"), (("archive", "a", ""), "drop2"),
     (("spawn", "a", UUIDS[1]), ""), (("spawn", "a", UUIDS[0]), "kill"),
     (("fields", "c", ""), "kill"), (("pull", "", ""), ""), (("archive", "b", ""), "kill"),
     (("unarchive", "b", ""), "append"), (("rename", "b", "c"), "record"),
     (("fields", "c", ""), "drop2"), (("fields", "c", ""), "down")],
)  # fmt: skip
def test_h1_to_h6_a_replica_host_decides_and_reads_as_the_primary_would(home, prog):
    primary, replica, reference = _worlds(home)
    link = _Link(primary)
    whole = True  # False from a cut projection (or a killed writer) until the next pull
    with (
        mock.patch.object(remote, "run_io", link.run_io),
        mock.patch.object(lifecycle, "_spawn_detached", return_value=None),  # no real drainer
    ):
        for step, how in prog:
            if step[0] == "pull":
                _install(replica, _snapshot(primary))
                whole = True
                assert _files_are_the_rows(replica), step  # H6: a pull repairs
                continue
            raced = _snapshot(primary) if how == "race" else None
            before = _view(replica), _ops(primary), link.tries
            link.plan = list(LINK.get(how, []))
            got = _answer(replica, step, crash=how if how in CRASH else "")
            hopped, link.plan = link.tries > before[2], []
            if how == "down" or not hopped:  # H4 (and a step that is decided before any hop)
                assert (_view(replica), _ops(primary)) == before[:2], step
                assert got != "ok" if hopped else got == _answer(reference, step), step
                assert dbq.pending(replica, "mappings") == [], step
                continue
            want = _answer(reference, step)
            if how in ("lost", "drop2"):
                # H3, H5: queued, the host behind by exactly that write until one drain settles it
                assert got == "rc9" and _view(replica) == before[0], step
                _drain(replica)
            elif how == "kill":
                assert got == "killed", step
                _drain(replica, writer_gone=True)  # H3: the next drain finishes it
                whole = False
            else:
                assert (got == "ok") == (want == "ok"), step  # H1: the same decision
                whole = whole and how not in CRASH
            if raced:
                _install(replica, raced)  # H2: an older snapshot lands after the write
            assert _view(replica) == _view(reference), (step, how)  # H1, H2
            assert _ops(primary) == _ops(reference), (step, how)  # H3: one row per intent
            assert dbq.pending(replica, "mappings") == [], (step, how)
            assert not whole or _files_are_the_rows(replica), (step, how)  # H6
        _install(replica, _snapshot(primary))
    assert _files_are_the_rows(replica) and _view(replica) == _view(reference)  # H6
