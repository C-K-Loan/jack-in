"""Bug-class property: one source file that cannot be read never costs another file its backup.

`transcriptbackup.backup` is run for real in the sandbox (a local destination, the index through
the real write queue into a real primary) over a generated set of transcript files, any of which
may be unreadable (mode 000) on the first run. Files are taken in path order, so every position
of a bad file among good ones is generated.

  K1  every readable file is backed up byte for byte and indexed, wherever the unreadable ones
      sort (#755: the run stopped at the first source-side error, so a file that always failed
      blocked every later path on every run)
  K2  the run says so: rc 1 and each skipped path on stderr exactly when a file was skipped
  K3  nothing is invented for a skipped file (no index row, so it is never marked missing), and
      the next run, with the file readable again, backs it up and ends with rc 0
"""

import contextlib
import io
import itertools
from pathlib import Path

import proptest_gens as g
import pytest
from conftest import Iso
from hypothesis import example, given, settings
from hypothesis import strategies as st

from cct import db, dbq, lifecycle
from cct import transcriptbackup as tb
from cct import transcriptstore as ts
from cct.config import Config

_run = itertools.count()
FILES = st.lists(
    st.tuples(st.binary(min_size=1, max_size=40), st.booleans()), min_size=1, max_size=5
)


@pytest.fixture(scope="module")
def cfg():
    box = Iso()
    box.env.update(
        CCT_DB="on",
        CCT_DB_PRIMARY="local",
        CCT_DB_STORES="transcripts",
        CCT_HOST="sandbox",
        CCT_TRANSCRIPTS_DEST=str(Path(box.state_dir) / "bulk"),
    )
    cfg = Config.from_env(box.env)
    db.init(cfg)
    spawned = []
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(lifecycle, "_spawn_detached", lambda *argv: spawned.append(argv))  # no drainer
        mp.setattr(ts, "low_priority", spawned.append)  # the test process keeps its priority
        yield cfg
    box.kill_server()


def _backup(cfg):
    """(rc, stderr, {source path: index row}) of one backup run, the index drained."""
    err = io.StringIO()
    with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
        rc = tb.backup(cfg)
    dbq.drain(cfg, tb.STORE)
    return rc, err.getvalue(), {r["local_path"]: r for r in tb.records(cfg)}


def _backed_up(rows, path, body):
    row = rows[str(path)]
    return row["state"] == "present" and Path(row["backup_path"]).read_bytes() == body


@settings(g.BUGPROP, deadline=None, max_examples=25)
@given(FILES)
@example([(b"locked\n", True), (b"fine\n", False)])  # 755: the bad file sorts first
@example([(b"a\n", False), (b"b\n", True), (b"c\n", False), (b"d\n", True)])
def test_k1_k2_k3_an_unreadable_file_is_skipped_and_named_and_the_rest_is_backed_up(cfg, files):
    n, folder = next(_run), Path(cfg.codex_dir) / "sessions/2026/11/10"
    folder.mkdir(parents=True, exist_ok=True)
    good, bad = {}, {}
    for i, (body, unreadable) in enumerate(files):
        path = folder / f"rollout-2026-11-10-00000000-0000-4000-8{n:03d}-{i:012d}.jsonl"
        path.write_bytes(body)
        path.chmod(0o000 if unreadable else 0o600)
        (bad if unreadable else good)[path] = body

    rc, err, rows = _backup(cfg)
    assert all(_backed_up(rows, path, body) for path, body in good.items())  # K1
    assert rc == bool(bad)  # K2
    assert [str(p) in err for p in bad] == [True] * len(bad)
    assert (f"{len(bad)} file(s) skipped" in err) == bool(bad)
    assert not {str(p) for p in bad} & set(rows)  # K3

    for path in bad:
        path.chmod(0o600)
    rc, err, rows = _backup(cfg)
    assert (rc, err) == (0, "")
    assert all(_backed_up(rows, path, body) for path, body in {**good, **bad}.items())
