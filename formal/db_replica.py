"""Central DB: "a replica never claims more than it holds, and never moves backwards".

Two parts.

1. REAL CODE (`test_header_seq_comes_from_the_snapshot`): `db.snapshot_file` copies the primary
   (VACUUM INTO), then `db.snapshot_header_file` describes that copy. A write in between must
   not show in the header: it reads MAX(seq) from the snapshot file.

2. MODEL of what a header seq does to a replica, and of two pulls installing at once
   (`db._install_replica_tmp`: read meta, check rewind, replace the file, replace the meta: four
   steps, under one flock).
   State: the primary's seq P; the replica FILE (the set of seqs it holds); the replica META seq M;
   pullers that are mid-pull.
     full pull         snapshot (file := 1..P)  ->  header (seq := the SNAPSHOT's)  ->  install
     incremental pull  `rows-since M` (dbrows): ships rows with seq > M, sets M := P
   Properties:
     meta_is_honest   the file holds every seq up to M (else `rows-since M` skips rows for good)
     never_backwards  M never decreases (no pull ran with --accept-rewind in the model)

Run: python3 -m formal.db_replica
"""

from __future__ import annotations

import sqlite3
import tempfile
from typing import NamedTuple

from formal import mc

WRITES = 3


class Pull(NamedTuple):
    pc: str = "idle"  # idle | snapped | headed | checked | filed
    snap: int = 0  # the seq the snapshot file really holds
    seq: int = 0  # the seq its header claims


class St(NamedTuple):
    p: int = 1
    file: int = 1  # the replica file holds seqs 1..file ...
    hole: bool = False  # ... except that an incremental pull skipped some below M
    m: int = 1
    pulls: tuple = (Pull(), Pull())
    lock: int = -1  # install lock holder
    went_back: bool = False


def make_step(locked: bool = True, pullers: int = 2):
    def step(s: St):
        if s.p < WRITES + 1:
            yield "primary commits a write", s._replace(p=s.p + 1)
        for i in range(pullers):
            pl = s.pulls[i]

            def to(t: St, new: Pull, i=i) -> St:
                return t._replace(pulls=t.pulls[:i] + (new,) + t.pulls[i + 1 :])

            if pl.pc == "idle":
                yield f"pull{i}: VACUUM INTO (file holds 1..{s.p})", to(s, Pull("snapped", s.p, 0))
                if s.m < s.p and (not locked or s.lock == -1):
                    # rows-since M, applied to a copy and installed; atomic here (one puller view)
                    hole = s.hole or s.file < s.m
                    yield f"pull{i}: incremental rows-since {s.m}", s._replace(file=s.p, hole=hole, m=s.p)
            elif pl.pc == "snapped":
                yield f"pull{i}: header seq={pl.snap}", to(s, pl._replace(pc="headed", seq=pl.snap))
            elif pl.pc == "headed":
                if locked and s.lock != -1:
                    continue
                if pl.seq < s.m:
                    yield f"pull{i}: refused, seq went backwards", to(s, Pull())
                else:
                    yield f"pull{i}: rewind check ok (have {s.m})", to(s._replace(lock=i if locked else -1), pl._replace(pc="checked"))
            elif pl.pc == "checked":
                yield f"pull{i}: replace the replica file (1..{pl.snap})", to(s._replace(file=pl.snap, hole=False), pl._replace(pc="filed"))
            elif pl.pc == "filed":
                t = s._replace(m=pl.seq, went_back=s.went_back or pl.seq < s.m, lock=-1)
                yield f"pull{i}: write meta seq={pl.seq}", to(t, Pull())

    return step


def quiet(s: St) -> bool:
    return all(p.pc in ("idle", "snapped", "headed") for p in s.pulls)  # no install half done


def meta_is_honest(s: St) -> bool:
    return not quiet(s) or (s.file >= s.m and not s.hole)


def never_backwards(s: St) -> bool:
    return not s.went_back


PROPS = {"meta_is_honest": meta_is_honest, "never_backwards": never_backwards}


def test_header_seq_comes_from_the_snapshot() -> None:
    """PROOF on the real code (work order W8): header.seq == MAX(seq) in the snapshot."""
    from cct import db
    from cct.config import Config

    with tempfile.TemporaryDirectory(prefix="formal-db-") as tmp:
        cfg = Config.from_env(
            {"HOME": tmp, "CCT_DIR": tmp + "/cct", "CCT_PROFILE": tmp + "/none", "CCT_HOST": "box", "CCT_DB": "on", "CCT_DB_PRIMARY": "local"}
        )
        db.init(cfg)
        db.apply(cfg, [db.make_op(cfg, "orgs", "add", {"org": "A"}, writer="formal@box")])
        snap = db.snapshot_file(cfg)  # what `cct db snapshot --stdout` streams (dbcli.py:404)
        db.apply(cfg, [db.make_op(cfg, "orgs", "add", {"org": "B"}, writer="formal@box")])  # lands in between
        header = db.snapshot_header_file(cfg, snap)  # dbcli.py:406
        con = sqlite3.connect(snap)
        held = int(con.execute("SELECT COALESCE(MAX(seq), 0) FROM ops").fetchone()[0])
        con.close()
    assert header["seq"] == held, (header["seq"], held)
    print(f"db_replica real code: OK, the header says seq {header['seq']}, the snapshot holds up to {held}")


def test_fixed() -> None:
    """PROOF of both properties (3 writes, 2 concurrent pullers, any interleaving)."""
    mc.must_hold("db_replica", mc.check([St()], make_step(), PROPS))


def test_without_the_lock_the_model_sees_the_race() -> None:
    """Control: drop the install flock and two pullers break both properties."""
    for name, prop in PROPS.items():
        r = mc.check([St()], make_step(locked=False), {name: prop})
        mc.must_fail(f"db_replica without the install lock: {name}", r, name)
        print("   " + " ; ".join(label for label, _ in r.trace[1:]))


if __name__ == "__main__":
    test_header_seq_comes_from_the_snapshot()
    test_fixed()
    test_without_the_lock_the_model_sees_the_race()
