"""Bug-class property: a cleanup that loses a write, or takes a file its writer still holds (#1448).

The db folder collects `*.tmp` files of atomic writes that were killed half way, and whole
snapshots of pulls that were. A sweep clears them. Until #1448 it deleted, and it judged by age
alone; the fix states the rule: a killed write is MOVED to `tmp-archive/<day>/` and never over
an earlier one, a file whose name carries a running writer's pid is left alone however old it
is, a name without a pid waits a day, and only the rebuildable snapshots are deleted.

Generated: a folder of files (kinds of name, a live or a dead writer's pid or none, ages on
both sides of ten minutes and of a day), swept over several rounds in which the same names
come back with new content, as a writer that is killed again leaves them.

  S1  no write is lost: after every round each body ever written under a name that is not a
      snapshot is still on disk, once, at its own path or in the archive
  S2  the sweep takes exactly what the rule names: old snapshots are gone, old leftovers of a
      dead writer (or, without a pid, older than a day) are in today's archive folder, and
      every other file is at its path with its content; the count it returns says so
"""

import os
import tempfile
import time

from hypothesis import example, given, settings
from hypothesis import strategies as st

from cct import db

BUGPROP = settings(derandomize=True, database=None, deadline=None, max_examples=120)

GONE = 999999999  # above every kernel's pid_max: a writer that cannot be running
LIVE = os.getpid()
# name shape -> (is a snapshot, carries a pid, is a leftover the sweep looks at)
SHAPES = {
    "{stem}.json.{pid}.7.tmp": (False, True, True),
    "{stem}.jsonl.{pid}.tmp": (False, True, True),
    "{stem}.meta.json.{pid}.3.tmp": (False, True, True),
    "{stem}.json.tmp": (False, False, True),
    ".pull.{pid}.sqlite": (True, True, True),
    ".snap.{pid}.sqlite": (True, True, True),
    "{stem}.json": (False, False, False),
    "{stem}.{pid}.sqlite": (False, True, False),
    # DB history, which no sweep may touch however old it is: the primary and its WAL, the
    # asides of a wipe and of a restore, a restore in flight
    "primary.sqlite": (False, False, False),
    "primary.sqlite-wal": (False, False, False),
    "primary.sqlite.pre-wipe.20261224-0101{stem}": (False, False, False),
    "primary.sqlite.pre-restore.20261224-0101{stem}": (False, False, False),
    "primary.sqlite.pre-restore.20261224-0101{stem}-wal": (False, False, False),
    ".restore.{pid}.sqlite": (False, True, False),
}
AGES = [60, 3600, 90000]  # under ten minutes, over it, over a day
FILE = st.tuples(
    st.sampled_from(sorted(SHAPES)),
    st.sampled_from(["a", "b"]),
    st.sampled_from([GONE, LIVE]),
    st.sampled_from(AGES),
)


def _fate(shape, pid, age):
    """What the rule says happens to one file: 'stays', 'archived' or 'deleted'."""
    snapshot, has_pid, looked_at = SHAPES[shape]
    dead = (pid == GONE) if has_pid else age > 86400
    taken = looked_at and age > 600 and (snapshot or dead)
    return ("deleted" if snapshot else "archived") if taken else "stays"


def _bodies(top):
    """Every file under `top`: [(path from top, content)]."""
    found = []
    for folder, _, names in os.walk(top):
        for name in names:
            with open(os.path.join(folder, name), encoding="utf-8") as fh:
                found.append((os.path.relpath(os.path.join(folder, name), top), fh.read()))
    return sorted(found)


@BUGPROP
@given(
    st.lists(FILE, min_size=1, max_size=7, unique_by=lambda f: (f[0], f[1], f[2])),
    st.integers(1, 3),
)
@example([("{stem}.json.{pid}.7.tmp", "a", GONE, 3600)], 3)
@example(
    [
        ("primary.sqlite", "a", GONE, 90000),
        ("primary.sqlite-wal", "a", GONE, 90000),
        ("primary.sqlite.pre-wipe.20261224-0101{stem}", "a", GONE, 90000),
        ("primary.sqlite.pre-restore.20261224-0101{stem}", "b", GONE, 90000),
        ("primary.sqlite.pre-restore.20261224-0101{stem}-wal", "b", GONE, 90000),
        (".restore.{pid}.sqlite", "a", GONE, 90000),
    ],
    2,
)
@example(
    [
        ("{stem}.json.{pid}.7.tmp", "a", LIVE, 90000),
        ("{stem}.json.tmp", "a", GONE, 3600),
        ("{stem}.json.tmp", "b", LIVE, 90000),
        (".pull.{pid}.sqlite", "a", GONE, 3600),
        (".snap.{pid}.sqlite", "a", LIVE, 60),
        ("{stem}.json", "a", GONE, 90000),
    ],
    2,
)
def test_s1_s2_a_sweep_moves_killed_writes_and_takes_nothing_else(files, rounds):
    named = {shape.format(stem=stem, pid=pid): (shape, pid, age) for shape, stem, pid, age in files}
    fates = {name: _fate(*spec) for name, spec in named.items()}
    with tempfile.TemporaryDirectory(prefix="sw-") as top:
        written = []
        for rnd in range(rounds):
            for name, (_, _, age) in named.items():
                with open(os.path.join(top, name), "w", encoding="utf-8") as fh:
                    fh.write(f"{name} round {rnd}")
                os.utime(os.path.join(top, name), (time.time() - age,) * 2)
            took = db._sweep_pull_tmp(top)
            written += [f"{n} round {rnd}" for n in named if fates[n] == "archived"]
            now = _bodies(top)
            here = {rel: body for rel, body in now if os.sep not in rel}
            stays = {n: f"{n} round {rnd}" for n in named if fates[n] == "stays"}
            # S1 (a file that stays was written again by this round, as its writer would)
            assert sorted(body for _, body in now) == sorted([*written, *stays.values()]), now
            # S2
            assert here == stays, (files, rnd, here)
            assert took == len(named) - len(stays), (files, rnd, took)
            # the archive: one folder a day, each taken name once a round, under its own name
            away = [rel.split(os.sep) for rel, _ in now if os.sep in rel]
            assert {(top_, len(d)) for top_, d, _ in away} <= {(db.TMP_ARCHIVE, 10)}, (files, now)
            kept = {
                n: sum(f == n or f.startswith(f"{n}.") for _, _, f in away)
                for n in named
                if fates[n] == "archived"
            }
            assert kept == dict.fromkeys(kept, rnd + 1) and len(away) == sum(kept.values()), now
