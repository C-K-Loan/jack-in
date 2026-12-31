"""W8 (formal/db_replica.py): a replica header never claims more than its snapshot holds, and one
install at a time runs from the meta read to the meta write."""

import contextlib
import fcntl
import io
import itertools
import sqlite3
import tempfile

import proptest_gens  # noqa: F401  (registers and loads the gate / deep profile)
from hypothesis import example, given, settings
from hypothesis import strategies as st

from cct import db
from cct.config import Config


def _primary(tmp):
    cfg = Config.from_env(
        {
            "HOME": tmp,
            "CCT_DIR": tmp + "/cct",
            "CCT_PROFILE": tmp + "/none",
            "CCT_HOST": "box",
            "CCT_DB": "on",
            "CCT_DB_PRIMARY": "local",
        }
    )
    db.init(cfg)
    return cfg


_ORGS = itertools.count()


def _write(cfg, n):
    for _ in range(n):
        org = f"o{next(_ORGS)}"
        db.apply(cfg, [db.make_op(cfg, "orgs", "add", {"org": org}, writer="prop@box")])


def _held(path):
    with contextlib.closing(sqlite3.connect(path)) as con:
        return con.execute("SELECT COALESCE(MAX(seq), 0) FROM ops").fetchone()[0]


@settings(max_examples=10)
@given(before=st.integers(0, 3), between=st.integers(0, 3))
@example(before=1, between=1)  # the 12-08 counterexample: header seq 2, snapshot 1
def test_the_header_seq_is_the_snapshots_own(before, between):
    with tempfile.TemporaryDirectory() as tmp:
        cfg = _primary(tmp)
        _write(cfg, before)
        snap = db.snapshot_file(cfg)
        held = _held(snap)
        with open(snap, "rb") as fh:
            body = fh.read()
        _write(cfg, between)
        assert db.snapshot_header_file(cfg, snap)["seq"] == held
        assert db.snapshot_header(cfg, body)["seq"] == held


def _is_locked(cfg):
    with open(db.replica_path(cfg) + ".lock", "a") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        return False


def test_the_install_lock_covers_the_meta_read_to_the_meta_write(monkeypatch):
    with tempfile.TemporaryDirectory() as tmp:
        cfg = _primary(tmp)
        body = db.snapshot_bytes(cfg)
        header = db.snapshot_header(cfg, body)
        held = []

        def probe(real):
            def run(*args, **kw):
                held.append(_is_locked(cfg))
                return real(*args, **kw)

            return run

        monkeypatch.setattr(db, "replica_meta", probe(db.replica_meta))
        monkeypatch.setattr(db, "write_json_atomic", probe(db.write_json_atomic))
        db.install_replica(cfg, body, header, out=io.StringIO())
        assert held and all(held), held
        assert not _is_locked(cfg)  # released once the install is done
