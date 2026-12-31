"""Schema bumps across a primary and a replica (Fable lane 4, implicit invariants; theme: DB).

`db.py` says in one comment line how a schema bump is rolled out: "Deploy order: replicas first,
the primary host last", and "replicas carry [the user_version] along". Several things lean on
what that implies and nobody states: a replica host can always read what it holds, whatever
order the code and the schema really moved in; the schema a replica shows is one the primary has
reached (writers read it to decide what the primary accepts, `dbmappings.spawned_by_ok`); and a
write never moves the schema. Stated against the real `cct.db` with two configs in one process
(a primary and a replica; a pull is the primary's snapshot handed to `install_replica`), where
"this host runs the code of schema N" is `db.SCHEMA_VERSION` patched to N for that host's call.
Over generated orders of code deploys on either host (the documented order and the wrong one),
`cct db init`, an init by older code, writes, pulls (the header's `user_version` may lie) and
reads:

  V1  A NEWER SCHEMA IS REFUSED AND NOTHING IS TOUCHED. A pull whose snapshot is newer than the
      replica host's code is refused and the replica file and its meta stay byte for byte; an
      init by code older than the primary's schema is refused and the schema stays.
  V2  THE META DESCRIBES THE FILE. After every install the meta's `user_version` and `seq` are
      the installed file's own, whatever the header claimed.
  V3  ONLY INIT MOVES THE SCHEMA, ONLY FORWARD. A write is applied exactly when the primary's
      schema is the code's; otherwise it is refused, records nothing and migrates nothing.
  V4  THE REPLICA IS NEVER AHEAD. Its schema and seq are ones the primary has reached, so a
      writer that reads "schema >= 11" off its replica is right about the primary.
  V5  READS SURVIVE EVERY ORDER. Once a replica is installed no deploy, bump or refused pull
      takes reading it away: what it holds is never newer than the code beside it.
  V6  NO ROW-BY-ROW PULL ACROSS A SCHEMA DIFFERENCE. An incremental pull is only tried when the
      replica's schema is exactly this code's.

No counterexample. One cost that follows from V6 and the documented order is written up in
reviews/FABLE-INVARIANTS-2026-12-23.md ("Session 3"): from the replica deploy until the primary
is migrated, every pull on that host is a full snapshot.

Not covered here: the ssh hop and the row fetch itself (test_dbrows.py), restore on the primary,
and the header seq race of W8 (#1429).
"""

import contextlib
import hashlib
import io
import itertools
import os
import sqlite3
from unittest import mock

import proptest_gens  # noqa: F401  (registers and loads the gate / deep profile)
import pytest
from hypothesis import example, given
from hypothesis import strategies as st

from cct import db, dbmappings, dbrows
from cct.config import Config
from cct.errors import CctError

_seq = itertools.count()
LOW, HIGH = db.SCHEMA_VERSION - 1, db.SCHEMA_VERSION + 1  # the code versions a host may run
STEP = st.one_of(
    st.tuples(st.just("deploy"), st.sampled_from(["p", "r"])),
    st.tuples(st.sampled_from(["init", "old-init", "write", "read"]), st.just("")),
    st.tuples(st.just("pull"), st.sampled_from([0, 0, 1, -1])),  # what the header adds to the truth
)


@pytest.fixture(scope="module")
def home(tmp_path_factory):
    return tmp_path_factory.mktemp("schemaorder")


def _hosts(home):
    d = home / f"w{next(_seq)}"
    base = {"HOME": str(d), "CCT_TEST_MODE": "1", "CCT_DB": "on"}
    primary = {"CCT_DIR": str(d / "p"), "CCT_DB_DIR": str(d / "pdb"), "CCT_DB_PRIMARY": "local"}
    replica = {"CCT_DIR": str(d / "r"), "CCT_DB_DIR": str(d / "rdb"), "CCT_DB_PRIMARY": "prim"}
    return Config.from_env({**base, **primary}), Config.from_env({**base, **replica})


def _code(n):
    """This host runs the code of schema `n`."""
    return mock.patch.object(db, "SCHEMA_VERSION", n)


def _facts(path):
    """(user_version, highest seq) of a database file, read with plain sqlite."""
    with contextlib.closing(sqlite3.connect(path)) as con:
        uv = con.execute("PRAGMA user_version").fetchone()[0]
        return uv, con.execute("SELECT COALESCE(MAX(seq), 0) FROM ops").fetchone()[0]


def _replica(cfg):
    """The replica as it is on disk: (file hash, meta), or None before the first install."""
    if not os.path.isfile(db.replica_path(cfg)):
        return None
    with open(db.replica_path(cfg), "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest(), db.replica_meta(cfg)


def _do(primary, replica, code, step, n):
    verb, arg = step
    if verb == "deploy":
        code[arg] = min(code[arg] + 1, HIGH)
    elif verb == "init":  # `cct db init` on the primary host
        with _code(code["p"]):
            db.init(primary)
    elif verb == "old-init":  # the same, run by code one schema behind the file
        with _code(_facts(db.primary_path(primary))[0] - 1):
            db.init(primary)
    elif verb == "write":
        with _code(code["p"]):
            op = db.make_op(primary, db.TEST_STORE, "set", {"key": "k", "value": n}, writer="w")
            assert db.apply(primary, [op])[0]["outcome"] == db.APPLIED
    elif verb == "pull":
        with _code(code["p"]):
            body = db.snapshot_bytes(primary)
            header = db.snapshot_header(primary, body)
        header["user_version"] += arg
        with _code(code["r"]):
            db.install_replica(replica, body, header, out=io.StringIO())
    else:  # a read on the replica host
        with _code(code["r"]):
            db.open_read(replica, bootstrap=False).close()


@given(st.lists(STEP, max_size=8))
@example(
    [
        ("read", ""),
        ("write", ""),
        ("pull", 1),
        ("read", ""),
        ("deploy", "r"),
        ("deploy", "p"),
        ("write", ""),
        ("pull", 0),
        ("init", ""),
        ("old-init", ""),
        ("write", ""),
        ("pull", -1),
        ("read", ""),
        ("deploy", "p"),
        ("init", ""),
        ("pull", 0),
        ("read", ""),
        ("deploy", "r"),
        ("pull", 0),
        ("read", ""),
    ]
)  # fmt: skip  (both deploy orders: replica first, then the primary first)
def test_v1_v6_a_schema_bump_in_any_order_leaves_the_replica_readable_and_behind(home, steps):
    primary, replica = _hosts(home)
    code = {"p": LOW, "r": LOW}
    with _code(LOW):
        db.init(primary)
    for n, step in enumerate(steps):
        verb, _arg = step
        was, (p_uv, p_seq) = _replica(replica), _facts(db.primary_path(primary))
        refused = False
        try:
            _do(primary, replica, code, step, str(n))
        except CctError:
            refused = True
        now, (uv, seq) = _replica(replica), _facts(db.primary_path(primary))

        assert uv == (code["p"] if verb == "init" else p_uv)  # V3: only init moves it ...
        assert p_uv <= uv <= code["p"]  # ... only forward, never past the code that ran it
        assert seq == p_seq + (verb == "write" and not refused)
        assert (
            refused
            == {
                "deploy": False,
                "init": False,
                "old-init": True,  # V1: older code never rewrites a newer primary
                "write": code["p"] != p_uv,  # V3: a write never migrates
                "pull": p_uv > code["r"],  # V1: a snapshot newer than this host's code
                "read": was is None,  # V5: nothing but "no replica yet" stops a read
            }[verb]
        )
        assert now == was or (verb == "pull" and not refused)  # V1: a refusal touches nothing

        if now is not None:
            r_uv, r_seq = _facts(db.replica_path(replica))
            meta = now[1]
            assert (meta["user_version"], meta["seq"]) == (r_uv, r_seq)  # V2
            assert r_uv <= uv and r_seq <= seq  # V4: never ahead of the primary
            assert r_uv <= code["r"]  # V5: never newer than the code that reads it
            with _code(code["r"]):
                assert not dbmappings.spawned_by_ok(replica) or uv >= 11  # V4, as a writer uses it
                assert dbrows.eligible(replica) is None or r_uv == code["r"]  # V6
