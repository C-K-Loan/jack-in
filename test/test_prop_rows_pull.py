"""The incremental pull as a property (Fable lane 4, implicit invariants; theme: the row fetch).

`cct db pull` asks the primary for the rows newer than the replica's seq, applies them to a copy
and accepts the copy when every table's count and KEY digest equal the primary's. Every reader
of a replica (the identity facade above all) assumes the stronger thing: the replica IS the
primary as of its seq, whatever happened on the primary between two pulls. Stated against the
real `dbrows.rows_since`, `dbrows.fetch` and the real install (only the ssh transport is a
function), over generated programs of identity writes from the replica host (through the hop,
so the receipts overlay is in play), transcript-index writes on the primary (some stored the
way older code stored them, so a compaction has something to rewrite), `cct db compact`,
`cct db ops-archive` and pulls, with the small tables travelling whole (the default) or every
table with a `seq` travelling by seq (`CCT_DB_ROWS_WHOLE_MAX=0`, what a large primary does):

  I1  A ROWS PULL IS A FULL PULL. After every pull, accepted as rows or fallen back to a
      snapshot, every table of the replica holds exactly the primary's rows.
  I2  ACROSS A COMPACTION, NO ROWS. After a compaction that rewrote any op the next pull is a
      full snapshot, exactly one; the pull after it is rows again.
  I3  A PULL WITH NOTHING NEW is accepted as rows and changes no table.
  I4  THE HOST'S OWN VIEW SURVIVES A PULL. Before and after every pull the replica host shows
      the names and conversations the primary decided, and after it the identity files are the
      rows.

One counterexample, the last test (strict xfail: no fix PR yet; write-up in
reviews/FABLE-INVARIANTS-2026-12-23.md, section "Session 4"):

  X17 I1 rests on a rule nothing checks: a row that travels by seq is never edited in place.
      The digest covers keys and seq, not content, and no timer re-bases a replica, so a row
      changed under the same seq (a hand repair on the primary, a future handler that forgets
      the seq) is accepted as "equal" by every later pull and the replica stays different.
"""

import contextlib
import io
import itertools
import json
import os
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import proptest_gens  # noqa: F401  (registers and loads the gate / deep profile)
import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from cct import db, dbarchive, dbcompact, dbmappings, dbrows, ids, lifecycle, mapping, remote
from cct import transcriptbackup as tb
from cct.config import Config

_seq = itertools.count()
RECORD = json.loads(
    (Path(__file__).parent.parent / "contracts/fixtures/transcript-index.json").read_text()
)
NAME = st.sampled_from(["a", "b"])
STEP = st.one_of(
    st.tuples(
        st.just("spawn"), NAME, st.sampled_from(["", "11111111-1111-4111-8111-111111111111"])
    ),
    st.tuples(st.just("rename"), NAME, NAME),
    st.tuples(
        st.sampled_from(["index", "old-index"]), st.sampled_from(["/p/a", "/p/b"]), st.just("")
    ),
    st.tuples(
        st.sampled_from(["pull", "pull", "compact", "ops-archive"]), st.just(""), st.just("")
    ),
)
# three databases and several pulls per example: a third of the profile's examples
FEWER = settings(max_examples=max(8, settings.default.max_examples // 3))


@pytest.fixture(scope="module")
def home(tmp_path_factory):
    return tmp_path_factory.mktemp("rowspull")


def _worlds(home, by_seq):
    """(primary, a replica host of it, the same host as its own primary: the reference)."""
    d = home / f"w{next(_seq)}"
    env = {"HOME": str(d), "CCT_ROOT": str(d), "CCT_TEST_MODE": "1", "CCT_DB": "on"}
    env = {**env, "CCT_DB_STORES": "mappings,transcripts", "CCT_TRANSCRIPTS_DEST": str(d / "bulk")}
    env = {**env, "CCT_HOST": "replica", "CCT_DB_PRIMARY": "local"}
    if by_seq:
        env["CCT_DB_ROWS_WHOLE_MAX"] = "0"
    primary = Config.from_env({**env, "CCT_DIR": str(d / "p"), "CCT_HOST": "primary"})
    replica = Config.from_env({**env, "CCT_DIR": str(d / "r"), "CCT_DB_PRIMARY": "primaryhost"})
    reference = Config.from_env({**env, "CCT_DIR": str(d / "x")})
    db.init(primary)
    db.init(reference)
    return primary, replica, reference


def _hop(primary):
    """`remote.run_io` for an identity write: the primary applies it and answers."""

    def run_io(_cfg, _host, _argv, *, input, deadline):  # noqa: A002 - transport
        answer = db.apply_lines(primary, input.decode(), atomic=False, snapshot=False)
        return SimpleNamespace(returncode=0, stdout=answer.encode(), stderr=b"")

    return run_io


def _pull(replica, primary):
    """`db.pull` with its two ssh hops as functions: the changed rows, else the full snapshot."""

    def stream(_cfg, _host, args, *, deadline, sink):
        have = next(a[len(dbrows.HAVE_FLAG) :] for a in args if a.startswith(dbrows.HAVE_FLAG))
        head, body = dbrows.rows_since(primary, int(args[2]), dbrows.parse_have(have))
        sink(json.dumps(head).encode() + b"\n" + body)
        return 0, b""

    tmp = os.path.join(replica.db_dir, ".pull.test.sqlite")
    with mock.patch.object(remote, "run_io_stream", stream):
        header, extra = dbrows.fetch(replica, "primaryhost", 5.0, tmp)
    if header is None:
        body = db.snapshot_bytes(primary)
        db.install_replica(replica, body, db.snapshot_header(primary, body), out=io.StringIO())
        return "full"
    db._install_replica_tmp(
        replica,
        tmp,
        header,
        accept_rewind=False,
        force_mirror=False,
        out=io.StringIO(),
        extra=extra,
    )
    return "rows"


def _content(path):
    """Every table, every column, every row: what "is the primary" means."""
    with contextlib.closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as con:
        out = {"sqlite_sequence": sorted(map(repr, con.execute("SELECT * FROM sqlite_sequence")))}
        for table in dbrows._tables(con):
            out[table] = sorted(map(repr, con.execute(f'SELECT * FROM "{table}"')))  # noqa: S608
    return out


def _same(replica, primary):
    return _content(db.replica_path(replica)) == _content(db.primary_path(primary))


def _index(cfg, path, *, old):
    """One transcript-index write on a primary; `old`: stored as code before the single copy did."""
    record = {**RECORD, "host": cfg.host_label, "local_path": path, "mtime": float(next(_seq))}
    seq = db.apply(cfg, [db.make_op(cfg, tb.STORE, "set", {"record": record}, writer="t")])[0][
        "seq"
    ]
    if old:
        with contextlib.closing(db._connect_rw(db.primary_path(cfg))) as con:
            full = json.dumps(db.op_args(con, seq))
            con.execute("UPDATE ops SET args = ? WHERE seq = ?", (full, seq))


def _identity(cfg, verb, name, arg):
    """True when the identity write was accepted."""
    try:
        with contextlib.redirect_stderr(io.StringIO()):
            if verb == "spawn":
                mapping.upsert(cfg, name, cwd="/w", uuid=arg, engine="claude")
            else:
                mapping.rename_mapping(cfg, name, arg)
    except mapping.CctError:
        return False
    return True


def _names(cfg):
    return {n: mapping.load(cfg, n)["uuid"] for n in mapping.all_names(cfg)}


def _files_are_the_rows(cfg):
    disk = {cid: {**rec, "journal_seq": 0} for cid, rec in ids.iter_raw_records(cfg)}
    return disk == {r["cct_uuid"]: {**r, "journal_seq": 0} for r in dbmappings._records(cfg)}


@FEWER
@given(st.booleans(), st.lists(STEP, max_size=9))
@example(
    True,
    [("spawn", "a", ""), ("pull", "", ""), ("old-index", "/p/a", ""), ("index", "/p/b", ""),
     ("rename", "a", "b"), ("rename", "a", "b"), ("pull", "", ""), ("compact", "", ""),
     ("spawn", "a", ""), ("rename", "b", "a"), ("pull", "", ""), ("ops-archive", "", ""),
     ("compact", "", ""), ("pull", "", ""), ("old-index", "/p/a", ""), ("pull", "", "")],
)  # fmt: skip
def test_i1_to_i4_a_replica_is_the_primary_after_every_pull(home, by_seq, prog):
    primary, replica, reference = _worlds(home, by_seq)
    with (
        mock.patch.object(remote, "run_io", _hop(primary)),
        mock.patch.object(lifecycle, "_spawn_detached", return_value=None),  # no real drainer
    ):
        assert _pull(replica, primary) == "full" and _identity(replica, "spawn", "z", "")
        assert _identity(reference, "spawn", "z", "") and _pull(replica, primary) == "full"
        rewritten = False  # a compaction rewrote an op since the last pull
        for verb, name, arg in prog:
            if verb == "pull":
                mode = _pull(replica, primary)
                assert mode == ("full" if rewritten else mode), prog  # I2: exactly then ...
                assert _same(replica, primary), prog  # I1
                assert _pull(replica, primary) == "rows" and _same(replica, primary), prog  # I2, I3
                assert _files_are_the_rows(replica), prog  # I4
                rewritten = False
            elif verb == "compact":
                with contextlib.redirect_stderr(io.StringIO()):
                    done = dbcompact.compact(primary, apply=True, backup_root=str(home / "bk"))
                rewritten = rewritten or done["ops"] > 0
            elif verb == "ops-archive":
                dbarchive.archive(primary, days=0)
            elif verb in ("index", "old-index"):
                _index(primary, name, old=verb == "old-index")
            else:
                accepted = _identity(replica, verb, name, arg)
                assert _identity(reference, verb, name, arg) == accepted, prog
            assert _names(replica) == _names(reference), prog  # I4
    assert not rewritten or _pull(replica, primary) == "full"


@pytest.mark.xfail(strict=True, reason="X17: a row edited under its seq is not seen (no fix PR)")
def test_x17_a_pull_notices_a_row_that_changed_under_its_seq(home):
    primary, replica, _reference = _worlds(home, by_seq=True)
    _index(primary, "/p/a", old=False)
    first = _pull(replica, primary)
    with contextlib.closing(db._connect_rw(db.primary_path(primary))) as con:
        con.execute("UPDATE transcripts SET body = json_set(body, '$.size', 12345)")
    _index(primary, "/p/b", old=False)
    assert (first, _pull(replica, primary), _same(replica, primary)) == ("full", "rows", True)
