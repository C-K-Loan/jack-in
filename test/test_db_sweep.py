"""The db sweep of 2026-12-24 (B1, B2, B4-B7): one test or more per confirmed defect."""

from __future__ import annotations

import fcntl
import io
import json
import os
import sqlite3
import threading
import time

import pytest
from test_db import _fake_ssh, _hops, _lcfg, _op, _pcfg, _seed

from cct import db, dbalerts, dbq, remote
from cct.errors import CctError

GONE = 999999999  # above every kernel's pid_max: a writer that cannot be running


def _ledger(cfg):
    return os.path.join(cfg.db_dir, "mirror-alerts.json")


def _count_writes(monkeypatch):
    writes = []
    real = dbalerts.write_json_atomic
    monkeypatch.setattr(
        dbalerts, "write_json_atomic", lambda p, doc: (writes.append(p), real(p, doc))[1]
    )
    return writes


# ── B1: the alert ledger and the leftovers ──────────────────────────────────────────────
def test_dsw_01_a_pass_over_clean_mirrors_never_writes_the_ledger(iso, monkeypatch):
    cfg = iso.cfg
    dbalerts.mirror(cfg, "/m/standing", "A")
    writes = _count_writes(monkeypatch)
    before = os.stat(_ledger(cfg)).st_ino
    with dbalerts.mirror_pass(cfg):
        for i in range(50):
            dbalerts.mirror(cfg, f"/m/{i}", None)
    dbalerts.mirror(cfg, "/m/1", None)  # outside a pass too
    assert writes == [] and os.stat(_ledger(cfg)).st_ino == before


def test_dsw_02_a_pass_clears_many_alerts_in_one_write_and_an_empty_ledger_goes(iso, monkeypatch):
    cfg = iso.cfg
    for p in ("a", "b", "c"):
        dbalerts.mirror(cfg, p, "X")
    writes = _count_writes(monkeypatch)
    with dbalerts.mirror_pass(cfg):
        dbalerts.mirror(cfg, "a", None)
        dbalerts.mirror(cfg, "b", None)
        assert writes == []
    assert writes == [_ledger(cfg)]
    assert json.loads(open(_ledger(cfg)).read()) == {"c": "X"}
    dbalerts.mirror(cfg, "c", None)
    assert not os.path.exists(_ledger(cfg)) and len(writes) == 1


def test_dsw_03_an_apply_exports_inside_one_pass_and_sweeps_the_leftovers(iso, monkeypatch):
    pcfg = _seed(iso, A=["f"])
    dbalerts.mirror(pcfg, "/m/standing", "A")
    left = os.path.join(pcfg.db_dir, f"mirror-alerts.json.{GONE}.8.tmp")
    with open(left, "w") as fh:
        fh.write("{}")
    os.utime(left, (time.time() - 3600,) * 2)
    writes = _count_writes(monkeypatch)
    db.apply(pcfg, [_op(pcfg, "add", org="B")])
    assert writes == []
    assert not os.path.exists(left)
    days = os.listdir(os.path.join(pcfg.db_dir, db.TMP_ARCHIVE))
    assert len(days) == 1
    kept = os.path.join(pcfg.db_dir, db.TMP_ARCHIVE, days[0], os.path.basename(left))
    assert open(kept).read() == "{}"


def test_dsw_04_the_sweep_keeps_young_files_and_never_replaces_an_archived_one(tmp_path):
    d = str(tmp_path)
    past = time.time() - 3600
    for body in ("one", "two"):
        (tmp_path / f"x.json.{GONE}.2.tmp").write_text(body)
        os.utime(tmp_path / f"x.json.{GONE}.2.tmp", (past, past))
        (tmp_path / "young.tmp").write_text("live")
        assert db._sweep_pull_tmp(d) == 1
    assert (tmp_path / "young.tmp").read_text() == "live"
    kept = [p for p in (tmp_path / db.TMP_ARCHIVE).rglob("*") if p.is_file()]
    assert sorted(p.read_text() for p in kept) == ["one", "two"]


def test_dsw_18_the_sweep_leaves_a_live_writers_tmp_and_waits_a_day_without_a_pid(tmp_path):
    ages = {
        f"a.json.{os.getpid()}.5.tmp": 90000,  # this very process: alive, however old
        f"b.jsonl.{os.getpid()}.tmp": 3600,
        "c.json.tmp": 3600,  # no pid in the name: too young
        f"d.jsonl.{GONE}.tmp": 3600,
        "e.json.tmp": 90000,
    }
    for name, age in ages.items():
        (tmp_path / name).write_text(name)
        os.utime(tmp_path / name, (time.time() - age,) * 2)
    assert db._sweep_pull_tmp(str(tmp_path)) == 2
    kept = sorted(p.name for p in tmp_path.iterdir() if p.is_file())
    assert kept == sorted(ages)[:3]
    moved = [p.name for p in (tmp_path / db.TMP_ARCHIVE).rglob("*.tmp")]
    assert sorted(moved) == sorted(ages)[3:]


# ── B2: the full-pull backoff ───────────────────────────────────────────────────────────
def test_dsw_05_an_unreachable_primary_makes_one_hop_and_arms_no_backoff(iso):
    _seed(iso, A=["f"])
    db.pull(_lcfg(iso, _fake_ssh(iso)), out=io.StringIO())
    dead = _lcfg(iso, _fake_ssh(iso, dead=("db-primary",)))
    n = len(_hops(iso))
    with pytest.raises(CctError, match=r"served no snapshot \(ssh: connect .* No route to host\)"):
        db.pull(dead, out=io.StringIO())
    assert len(_hops(iso)) == n + 1
    assert not os.path.exists(db._backoff_path(dead))


def test_dsw_06_a_silent_255_is_named_and_a_link_that_broke_midway_still_takes_the_full(
    iso, monkeypatch
):
    _seed(iso, A=["f"])
    lcfg = _lcfg(iso, _fake_ssh(iso))
    db.pull(lcfg, out=io.StringIO())
    real = remote.run_io_stream
    monkeypatch.setattr(remote, "run_io_stream", lambda *a, **kw: (255, b""))
    with pytest.raises(CctError, match="ssh rc 255"):
        db.pull(lcfg, out=io.StringIO())

    def midway(cfg, host, args, *, deadline, sink):
        if args[1] == "rows-since":
            sink(b"{")
            return 255, b""
        return real(cfg, host, args, deadline=deadline, sink=sink)

    monkeypatch.setattr(remote, "run_io_stream", midway)
    assert db.pull(lcfg, out=io.StringIO())["last_pull"]["mode"] == "full"


@pytest.mark.parametrize("how", ["rows", "inline"])
def test_dsw_07_any_successful_refresh_clears_the_backoff(iso, how):
    pcfg = _seed(iso, A=["f"])
    lcfg = _lcfg(iso, _fake_ssh(iso))
    db.pull(lcfg, out=io.StringIO())
    with open(db._backoff_path(lcfg), "w") as fh:
        json.dump({"fails": 3, "until": time.time() + 9999}, fh)
    if how == "rows":
        assert db.pull(lcfg, out=io.StringIO())["last_pull"]["mode"] == "rows"
    else:
        trailer = db.apply(pcfg, [_op(pcfg, "add", org="B")], snapshot=True)[-1]
        assert db.install_inline(lcfg, trailer, out=io.StringIO())
    assert not os.path.exists(db._backoff_path(lcfg))


# ── B4: restore keeps the source's WAL ──────────────────────────────────────────────────
def test_dsw_08_restore_brings_back_commits_that_live_only_in_the_wal(iso):
    pcfg = _seed(iso, A=["f"])
    p = db.primary_path(pcfg)
    older = os.path.join(iso.state_dir, "older #1?.sqlite")  # a name a file: URI must quote
    with open(older, "wb") as fh:
        fh.write(db.snapshot_bytes(pcfg))
    hold = sqlite3.connect(p)  # a reader that keeps the WAL from being checkpointed
    try:
        hold.execute("BEGIN")
        hold.execute("SELECT COUNT(*) FROM ops").fetchone()
        db.apply(pcfg, [_op(pcfg, "add", org="WalOnly")])
        aside = db.restore_from_file(pcfg, older)
    finally:
        hold.close()
    assert os.path.getsize(aside + "-wal") > 0
    query = "SELECT COUNT(*) FROM orgs WHERE org = 'WalOnly'"
    con = db.open_read(pcfg)
    assert con.execute(query).fetchone()[0] == 0
    con.close()
    db.restore_from_file(pcfg, aside)  # undo the restore
    con = db.open_read(pcfg)
    assert con.execute(query).fetchone()[0] == 1
    con.close()
    assert [f for f in os.listdir(pcfg.db_dir) if f.startswith(".restore.")] == []


def test_dsw_17_restore_refuses_a_file_that_is_no_database_and_leaves_no_debris(iso):
    pcfg = _seed(iso, A=["f"])
    junk = os.path.join(iso.state_dir, "junk.sqlite")
    with open(junk, "w") as fh:
        fh.write("not a database " * 400)
    before = open(db.primary_path(pcfg), "rb").read()
    with pytest.raises(CctError, match=r"not a readable database .* live primary is untouched"):
        db.restore_from_file(pcfg, junk)
    assert open(db.primary_path(pcfg), "rb").read() == before
    assert [f for f in os.listdir(pcfg.db_dir) if f.startswith(".restore.")] == []


# ── B5: an import can remove a sub-fleet link ───────────────────────────────────────────
def _linked(iso):
    pcfg = _seed(iso, A=["par", "sub", "solo"], B=["other"])
    db.apply(pcfg, [_op(pcfg, "set-fleet-parent", fleet="sub", parent="par", kind="bench")])
    return pcfg


def _import(pcfg, a, b, links=None, **kw):
    """Import a two-org document atomically; the resulting (fleet -> org, fleet -> parent)."""
    rows = [{"org": "A", "fleets": a}, {"org": "B", "fleets": b}]
    for row in rows:
        own = {f: p for f, p in (links or {}).items() if f in row["fleets"]}
        row.update({"fleet_parents": own} if own else {})
    ops, _ = db.import_ops(pcfg, {"v": 1, "orgs": rows}, writer="t@h", **kw)
    db.apply(pcfg, ops, atomic=True)
    con = db.open_read(pcfg)
    got = con.execute("SELECT fleet, org, parent FROM org_fleets").fetchall()
    con.close()
    return {r[0]: r[1] for r in got}, {r[0]: r[2] for r in got if r[2]}


def test_dsw_09_replace_drops_an_omitted_link_and_a_merge_keeps_it(iso):
    pcfg = _linked(iso)
    a, b = ["par", "sub", "solo"], ["other"]
    assert _import(pcfg, a, b)[1] == {"sub": "par"}
    assert _import(pcfg, a, b, replace=True)[1] == {}


def test_dsw_10_a_moved_sub_fleet_loses_its_link_and_a_moved_pair_keeps_it(iso):
    pcfg = _linked(iso)
    orgs_, links = _import(pcfg, ["solo"], ["other", "par", "sub"], {"sub": "par"})
    assert (orgs_["par"], orgs_["sub"], links) == ("B", "B", {"sub": "par"})
    orgs_, links = _import(pcfg, ["solo", "sub"], ["other", "par"])
    assert (orgs_["par"], orgs_["sub"], links) == ("B", "A", {})


def test_dsw_11_a_link_can_be_turned_around(iso):
    pcfg = _linked(iso)
    assert _import(pcfg, ["par", "sub", "solo"], ["other"], {"par": "sub"})[1] == {"par": "sub"}


def test_dsw_12_a_merge_never_unlinks_a_fleet_the_file_does_not_mention(iso):
    pcfg = _linked(iso)
    with pytest.raises(CctError, match="part of a parent/sub-fleet pair"):
        _import(pcfg, ["solo"], ["other", "par"])
    orgs_, links = _import(pcfg, ["solo"], ["other", "par"], replace=True)
    assert orgs_ == {"solo": "A", "other": "B", "par": "B"} and links == {}


# ── B6: a through-write does not overtake older queued rows ─────────────────────────────
def test_dsw_13_a_through_write_waits_for_the_running_drainer(iso, monkeypatch):
    pcfg = _seed(iso, A=["f"])
    dbq.write_queued(pcfg, [_op(pcfg, "add-fleet", org="A", fleet="f1")], wake=False)
    lock = dbq._drain_lock(pcfg)
    waiting = threading.Event()
    real = dbq.pending

    def seen(*a, **kw):
        waiting.set()
        return real(*a, **kw)

    monkeypatch.setattr(dbq, "pending", seen)
    got = []
    remove = _op(pcfg, "remove-fleet", fleet="f1")
    t = threading.Thread(
        target=lambda: got.extend(dbq.write_through(pcfg, [remove], out=io.StringIO()))
    )
    t.start()
    assert waiting.wait(30)
    fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
    lock.close()
    t.join(30)
    assert [r["outcome"] for r in got] == [db.APPLIED]
    con = db.open_read(pcfg)
    names = [r[0] for r in con.execute("SELECT op FROM ops ORDER BY seq DESC LIMIT 2")]
    con.close()
    assert names == ["remove-fleet", "add-fleet"]


def test_dsw_14_the_wait_is_bounded_and_needs_an_older_row(iso, monkeypatch):
    pcfg = _seed(iso, A=["f"])
    naps = []
    clock = [0.0]

    def nap(s):
        naps.append(s)
        clock[0] += s

    monkeypatch.setattr(dbq.time, "sleep", nap)
    monkeypatch.setattr(dbq.time, "monotonic", lambda: clock[0])
    lock = dbq._drain_lock(pcfg)
    try:
        assert dbq.drain(pcfg, "orgs", out=io.StringIO(), wait=5.0) == 0
        assert naps == []  # nothing older is queued: no reason to wait
        dbq.write_queued(pcfg, [_op(pcfg, "add-fleet", org="A", fleet="f1")], wake=False)
        assert dbq.drain(pcfg, "orgs", out=io.StringIO()) == 0
        assert naps == []  # a plain drainer still leaves at once
        assert dbq.drain(pcfg, "orgs", out=io.StringIO(), wait=5.0) == 0
        assert 5.0 <= clock[0] < 5.2
    finally:
        lock.close()


# ── B7: a malformed op time ─────────────────────────────────────────────────────────────
@pytest.mark.parametrize("t", ["yesterday", float("nan"), float("inf"), 10**400, True, [1]])
def test_dsw_15_a_t_that_is_no_number_is_refused_alone(iso, t):
    pcfg = _seed(iso, A=["f"])
    bad = {**_op(pcfg, "add", org="Bad"), "t": t}
    with pytest.raises(CctError, match="t that is not a number"):
        db.apply(pcfg, [bad])
    dbq.write_queued(pcfg, [bad, _op(pcfg, "add", org="Good")], wake=False)
    assert dbq.drain(pcfg, "orgs", out=io.StringIO()) == 1
    con = db.open_read(pcfg)
    assert [r[0] for r in con.execute("SELECT org FROM orgs ORDER BY org")] == ["A", "Good"]
    con.close()
    assert [r["id"] for r in dbq.refused_rows(pcfg)] == [bad["op_id"]]


def test_dsw_16_an_op_without_a_time_still_applies(iso):
    pcfg = _pcfg(iso)
    db.init(pcfg)
    op = _op(pcfg, "add", org="A")
    del op["t"]
    assert db.apply(pcfg, [op])[0]["outcome"] == db.APPLIED
