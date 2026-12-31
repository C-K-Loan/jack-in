"""One cell's opencode.db snapshot runs in a child: a box that blocks it stops nothing else.

Fakes only: both cells, their databases and the backup destination are in the test's temp dir.
"""

import contextlib
import json
import math
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest
from conftest import REPO

from cct import beneath, db, dbq, lifecycle
from cct import transcriptbackup as tb
from cct import transcriptstore as ts
from cct.config import Config
from cct.errors import CctError

# the real child code, but a fifo takes the -journal's place after the check and before the open
SWAP = """
import os, sys
sys.path.insert(0, sys.argv[1])
from cct import beneath, transcriptbackup
real = beneath.sqlite3.connect
def connect(name, **kw):
    os.mkfifo(sys.argv[2] + "/" + transcriptbackup._OPENCODE_DB + "-journal")
    with open(sys.argv[4], "w") as fh:
        fh.write(str(os.getpid()))
    return real(name, **kw)
beneath.sqlite3.connect = connect
argv = ["--state", sys.argv[2], "--to", sys.argv[3], "--limit", sys.argv[5]]
sys.exit(transcriptbackup.cell_snapshot(argv))
"""


def _swap(state, target, pidfile, limit):
    return [sys.executable, "-c", SWAP, REPO, state, target, str(pidfile), str(limit)]


@pytest.fixture
def cells(iso, tmp_path, monkeypatch):
    """(cfg, state dir of the bad cell, state dir of the good one that is backed up after it)."""
    iso.env.update(
        CCT_DB="on",
        CCT_DB_PRIMARY="local",
        CCT_DB_STORES="transcripts",
        CCT_HOST="sandbox",
        CCT_TRANSCRIPTS_DEST=str(Path(iso.state_dir) / "bulk"),
        CCT_ORG_STATE_GLOB=str(tmp_path / "home" / "cct-org-*" / "state"),
    )
    cfg = Config.from_env(iso.env)
    db.init(cfg)
    monkeypatch.setattr(lifecycle, "_spawn_detached", lambda *a: None)
    monkeypatch.setattr(ts, "low_priority", lambda c: None)
    states = []
    for org in ("a-bad", "b-good"):
        live = tmp_path / "home" / f"cct-org-{org}" / "state" / tb._OPENCODE_DB
        live.parent.mkdir(parents=True)
        con = sqlite3.connect(live)
        con.execute("CREATE TABLE session(id TEXT)")
        con.execute("INSERT INTO session VALUES (?)", (org,))
        con.commit()
        con.close()
        states.append(str(tmp_path / "home" / f"cct-org-{org}" / "state"))
    assert tb.org_states(cfg) == states  # only the fake cells are looked at
    return cfg, *states


def test_snc_01_a_fifo_swapped_in_stops_only_that_cell(cells, tmp_path, monkeypatch, capsys):
    cfg, bad, good = cells
    pidfile = tmp_path / "child"
    real = tb._snapshot_argv

    def argv(state, target, limit):
        if state == bad:
            return _swap(state, target, pidfile, 60)
        return real(state, target, limit)

    monkeypatch.setattr(tb, "_snapshot_argv", argv)
    monkeypatch.setattr(tb, "_snapshot_limit", lambda state: 8 if state == bad else 60)
    start = time.monotonic()
    assert tb.backup(cfg) == 0
    assert time.monotonic() - start < 40
    err = capsys.readouterr().err
    assert err.count("not snapshotted") == 1
    assert f"{bad}/{tb._OPENCODE_DB}: not snapshotted (no answer in 8 s" in err
    with pytest.raises(ProcessLookupError):  # it had reached the open, and it is gone
        os.kill(int(pidfile.read_text()), 0)
    dbq.drain(cfg, tb.STORE)
    (row,) = tb.records(cfg)
    assert row["local_path"] == f"{good}/{tb._OPENCODE_DB}"
    copy = sqlite3.connect(row["backup_path"])
    assert copy.execute("SELECT id FROM session").fetchall() == [("b-good",)]
    copy.close()


def test_snc_02_the_limit_follows_the_bytes_on_disk(cells):
    _cfg, bad, _good = cells
    base = tb._snapshot_limit(bad)
    assert tb.SNAPSHOT_S < base < tb.SNAPSHOT_S + 1
    os.truncate(f"{bad}/{tb._OPENCODE_DB}", 1 << 40)  # sparse
    assert tb._snapshot_limit(bad) < tb.SNAPSHOT_S + 1
    Path(f"{bad}/{tb._OPENCODE_DB}-wal").write_bytes(b"x" * 10_000_000)
    assert tb._snapshot_limit(bad) >= tb.SNAPSHOT_S + 2


def test_snc_03_a_child_without_an_answer_is_named(cells, monkeypatch):
    cfg, bad, _good = cells
    monkeypatch.setattr(
        tb, "_snapshot_argv", lambda *a: [sys.executable, "-c", "raise SystemExit(7)"]
    )
    assert tb._snapshot_child(cfg, bad, "/nowhere", math.inf) == "its process failed, rc 7"
    monkeypatch.setattr(tb, "_snapshot_argv", lambda *a: ["/no/such/program"])
    assert "No such file" in tb._snapshot_child(cfg, bad, "/nowhere", math.inf)


def test_snc_04_the_child_verb(cells, iso, tmp_path, capsys):
    _cfg, _bad, good = cells
    full = ["--state", "/y", "--to", "/x", "--limit"]
    for argv in (
        [],
        ["--state", "rel", "--to", "/x", "--limit", "1"],
        ["--to", "/x", "--state", "/y", "--limit", "1"],
        [*full, "0"],
        [*full, "1.5"],
    ):
        with pytest.raises(CctError, match="_cell-snapshot"):
            tb.cell_snapshot(argv)
    before = signal.getsignal(signal.SIGALRM)
    ok = ["--limit", "60"]
    assert tb.cell_snapshot(["--state", good, "--to", str(tmp_path / "s"), *ok]) == 0
    assert signal.getsignal(signal.SIGALRM) == before  # the caller's own alarm is put back
    assert signal.getitimer(signal.ITIMER_REAL)[0] > 60
    assert json.loads(capsys.readouterr().out) == {"problem": ""}
    r = iso.run("_cell-snapshot", "--state", good, "--to", str(tmp_path / "t"), *ok, check=0)
    assert json.loads(r.stdout) == {"problem": ""}
    r = iso.run(
        "_cell-snapshot", "--state", str(tmp_path), "--to", str(tmp_path / "u"), *ok, check=0
    )
    assert "No such file" in json.loads(r.stdout)["problem"]


def test_snc_05_no_child_gets_more_than_the_cap(cells, monkeypatch):
    cfg, bad, _good = cells
    got = []

    def run(argv, **kw):
        got.append((argv[-1], kw["timeout"]))
        raise subprocess.TimeoutExpired(argv, kw["timeout"])

    monkeypatch.setattr(tb.subprocess, "run", run)
    monkeypatch.setattr(tb, "_snapshot_limit", lambda state: 1060.0)  # 5 GB allocated at once
    assert "no answer in 300 s" in tb._snapshot_child(cfg, bad, "/nowhere", math.inf)
    assert got == [("300", 300.0)]
    assert tb.SNAPSHOT_MAX_S < tb.SNAPSHOT_RUN_S < 14 * 60  # the unit's TimeoutStartSec


def test_snc_06_one_budget_for_all_cells_and_the_copy_still_runs(cells, monkeypatch, capsys):
    cfg, bad, good = cells
    hist = Path(bad) / ".local/state/opencode/prompt-history.jsonl"
    hist.parent.mkdir(parents=True)
    hist.write_text("FAKE-TEXT\n")
    monkeypatch.setattr(tb, "SNAPSHOT_RUN_S", 2.0)
    monkeypatch.setattr(
        tb, "_snapshot_argv", lambda *a: [sys.executable, "-c", "import time; time.sleep(60)"]
    )
    start = time.monotonic()
    assert tb.backup(cfg) == 0
    assert time.monotonic() - start < 40
    err = capsys.readouterr().err
    assert f"{bad}/{tb._OPENCODE_DB}: not snapshotted (no answer in 2 s" in err
    assert f"{good}/{tb._OPENCODE_DB}: not snapshotted (this run's 2 s for all" in err
    assert err.count("not snapshotted") == 2
    dbq.drain(cfg, tb.STORE)
    assert [r["local_path"] for r in tb.records(cfg)] == [str(hist)]


def test_snc_07_a_child_left_alone_ends_itself(cells, tmp_path):
    """The backup was killed by hand: nobody is left to stop the child in the blocked open."""
    cfg, bad, _good = cells
    pidfile = tmp_path / "child"
    start = time.monotonic()
    got = subprocess.run(
        _swap(bad, str(tmp_path / "s"), pidfile, 1),
        env=cfg.child_env(),
        stdout=subprocess.PIPE,
        timeout=60,
        check=False,
    )
    assert pidfile.exists()  # it had reached the open
    assert got.returncode == -signal.SIGALRM and got.stdout == b""
    assert time.monotonic() - start >= 5


def test_snc_08_a_file_from_1970_is_copied(cells):
    cfg, bad, _good = cells
    hist = Path(bad) / ".local/state/opencode/prompt-history.jsonl"
    hist.parent.mkdir(parents=True)
    hist.write_text("FAKE-TEXT\n")
    os.utime(hist, (0, 0))
    assert str(hist) in [r["local_path"] for r in tb.discover(cfg)]


def test_snc_09_the_next_run_starts_at_the_cell_that_was_cut(cells, tmp_path, monkeypatch, capsys):
    """Two stuck cells take their full limits, the good one behind them gets only the rest."""
    cfg, bad, good = cells
    other = str(tmp_path / "home" / "cct-org-a-bad2" / "state")
    shutil.copytree(bad, other)
    assert tb.org_states(cfg) == [bad, other, good]
    monkeypatch.setattr(tb, "SNAPSHOT_RUN_S", 6.0)
    monkeypatch.setattr(tb, "_snapshot_limit", lambda state: 60 if state == good else 2)
    hung = {bad, other, good}
    real = tb._snapshot_argv

    def argv(state, target, limit):
        if state in hung:
            return [sys.executable, "-c", "import time; time.sleep(60)"]
        return real(state, target, limit)

    monkeypatch.setattr(tb, "_snapshot_argv", argv)
    assert tb.backup(cfg) == 0
    assert f"{good}/{tb._OPENCODE_DB}: not snapshotted (" in capsys.readouterr().err
    assert tb._in_turn(cfg) == [good, bad, other]
    hung.remove(good)
    monkeypatch.setattr(tb, "SNAPSHOT_RUN_S", 60.0)  # a loaded host must not stop the real child
    assert tb.backup(cfg) == 0
    assert good not in capsys.readouterr().err
    dbq.drain(cfg, tb.STORE)
    assert f"{good}/{tb._OPENCODE_DB}" in [r["local_path"] for r in tb.records(cfg)]


def test_snc_10_only_a_full_turn_moves_the_order_on(cells, monkeypatch):
    cfg, bad, good = cells

    def run(argv, **kw):
        raise subprocess.TimeoutExpired(argv, kw["timeout"])

    monkeypatch.setattr(tb.subprocess, "run", run)
    monkeypatch.setattr(tb, "_snapshot_limit", lambda state: 60.0)
    tb._snapshot_child(cfg, bad, "/nowhere", math.inf)
    assert tb._in_turn(cfg) == [good, bad]
    tb._snapshot_child(cfg, good, "/nowhere", time.monotonic() + 10)  # cut: 10 s of its 60
    assert tb._in_turn(cfg) == [good, bad]
    tb._snapshot_child(cfg, good, "/nowhere", math.inf)
    assert tb._in_turn(cfg) == [bad, good]


def _wal(state, closed=True):
    """Make the fake cell's db a WAL one with a second row; its open writer unless `closed`."""
    con = sqlite3.connect(f"{state}/{tb._OPENCODE_DB}")
    assert con.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
    con.execute("INSERT INTO session VALUES ('second')")
    con.commit()
    if closed:
        con.close()
    return con


def _ids(path):
    with contextlib.closing(sqlite3.connect(path)) as con:
        return [i for (i,) in con.execute("SELECT id FROM session")]


@pytest.mark.parametrize("folder", [0o555, 0o755])
def test_snc_11_a_closed_wal_db_is_copied_and_nothing_is_written_beside_it(cells, folder):
    """The host user may not write a cell's folder: sqlite could not create the -shm there."""
    cfg, bad, _good = cells
    _wal(bad)
    live = Path(bad) / tb._OPENCODE_DB
    assert os.listdir(live.parent) == ["opencode.db"]  # closed: sqlite removed the side files
    before = live.read_bytes()
    live.parent.chmod(folder)
    try:
        snap = tb.snapshot_db(cfg, bad)
        assert os.listdir(live.parent) == ["opencode.db"]
    finally:
        live.parent.chmod(0o755)
    assert _ids(snap) == ["a-bad", "second"]
    assert live.read_bytes() == before


def test_snc_12_a_wal_db_in_use_is_copied_with_its_wal(cells):
    cfg, bad, _good = cells
    writer = _wal(bad, closed=False)
    live = Path(bad) / tb._OPENCODE_DB
    assert Path(f"{live}-wal").stat().st_size > 0  # the second row is only there
    live.parent.chmod(0o555)
    try:
        assert _ids(tb.snapshot_db(cfg, bad)) == ["a-bad", "second"]
        with beneath.snapshot_source(bad, tb._OPENCODE_DB) as src:  # the same, in this process
            assert src.execute("SELECT count(*) FROM session").fetchone() == (2,)
    finally:
        live.parent.chmod(0o755)
        writer.close()


def test_snc_13_a_closed_db_written_during_the_copy_is_no_snapshot(
    cells, tmp_path, monkeypatch, capsys
):
    _cfg, bad, _good = cells
    _wal(bad)
    real = db.backup_copy

    def copy(src, dest):
        got = real(src, dest)
        _wal(bad)  # opened, written and closed again: no side file tells
        return got

    argv = ["--state", bad, "--to", str(tmp_path / "s"), "--limit", "60"]
    monkeypatch.setattr(db, "backup_copy", copy)
    assert tb.cell_snapshot(argv) == 0
    assert "written to while it was copied" in json.loads(capsys.readouterr().out)["problem"]
    monkeypatch.setattr(db, "backup_copy", real)
    assert tb.cell_snapshot(argv) == 0
    assert json.loads(capsys.readouterr().out) == {"problem": ""}


def test_snc_14_a_failed_snapshot_keeps_the_last_good_one(cells, monkeypatch, capsys):
    cfg, bad, _good = cells
    snap = tb.snapshot_db(cfg, bad)
    _wal(bad)
    os.utime(f"{bad}/{tb._OPENCODE_DB}", (2e9, 2e9))
    monkeypatch.setattr(tb, "_snapshot_child", lambda *a: "it was written to")
    assert tb.snapshot_db(cfg, bad) == ""
    assert "not snapshotted (it was written to)" in capsys.readouterr().err
    assert _ids(snap) == ["a-bad"]


def test_snc_15_what_a_stopped_child_left_does_not_block_the_next_one(cells):
    """sqlite refuses to copy over a WAL file with another page size: also "readonly"."""
    cfg, bad, _good = cells
    tmp = Path(cfg.db_queue_dir) / "transcript-snap" / "cct-org-a-bad" / "opencode.db.tmp"
    tmp.parent.mkdir(parents=True)
    with contextlib.closing(sqlite3.connect(tmp)) as left:
        left.execute("PRAGMA page_size=8192")
        left.execute("PRAGMA journal_mode=WAL")
        left.execute("CREATE TABLE old(id TEXT)")
    Path(f"{tmp}-journal").write_text("cut off")
    assert _ids(tb.snapshot_db(cfg, bad)) == ["a-bad"]
    assert os.listdir(tmp.parent) == ["opencode.db"]


CRASH = """
import os, sqlite3, sys
con = sqlite3.connect(sys.argv[1])
con.execute("PRAGMA journal_mode=WAL")
con.execute("INSERT INTO session VALUES ('second')")
con.commit()
os._exit(0)
"""


def _crashed(state):
    """The fake cell's db as a killed engine leaves it: the second row only in the -wal."""
    live = Path(state) / tb._OPENCODE_DB
    subprocess.run([sys.executable, "-c", CRASH, str(live)], check=True, timeout=60)
    assert sorted(os.listdir(live.parent)) == [live.name, f"{live.name}-shm", f"{live.name}-wal"]
    with contextlib.closing(sqlite3.connect(f"file:{live}?immutable=1", uri=True)) as con:
        assert con.execute("SELECT id FROM session").fetchall() == [("a-bad",)]  # the stale read
    return live


def test_snc_16_the_wal_a_crashed_engine_left_is_in_the_copy(cells):
    cfg, bad, _good = cells
    live = _crashed(bad)
    wal = Path(f"{live}-wal").read_bytes()
    for f in live.parent.iterdir():
        f.chmod(0o444)
    live.parent.chmod(0o555)
    try:
        assert _ids(tb.snapshot_db(cfg, bad)) == ["a-bad", "second"]
    finally:
        live.parent.chmod(0o755)
    assert Path(f"{live}-wal").read_bytes() == wal


def test_snc_17_a_wal_without_its_shm_is_refused_never_copied_stale(cells, capsys):
    """sqlite cannot create the -shm in a folder the host user may not write."""
    cfg, bad, _good = cells
    snap = tb.snapshot_db(cfg, bad)
    live = _crashed(bad)
    os.utime(f"{live}-wal", (2e9, 2e9))
    Path(f"{live}-shm").unlink()
    live.parent.chmod(0o555)
    try:
        assert tb.snapshot_db(cfg, bad) == ""
    finally:
        live.parent.chmod(0o755)
    err = capsys.readouterr().err
    assert f"{live}: not snapshotted (unable to open database file)" in err
    assert _ids(snap) == ["a-bad"]  # the last good one stays
    assert sorted(os.listdir(live.parent)) == [live.name, f"{live.name}-wal"]
