"""A hop that ends without an answer: what the writer may conclude, and what a replay does.

The primary here is a REAL `cct db apply` process on a throwaway DB that kills itself (SIGKILL) at
a chosen step: before COMMIT, after COMMIT but before the answer, after the answer. A crash after
COMMIT used to end with rc 1 and the writer closed applied rows as `refused`; an `--atomic` batch
whose answer was lost was replayed op by op, so half of it could land.
"""

import io
import json
import os
import sqlite3
import subprocess
import sys
from types import SimpleNamespace

import pytest
from conftest import REPO
from test_db import _fleets_by_seq, _lcfg, _op, _pcfg, _primary_env, _q, _seed

from cct import bus, db, dbmappingmirror, dbq, lifecycle, orgs, remote
from cct.errors import CctError

ROUTE = b"ssh: connect to host db-primary port 22: No route to host"
KILL = "os.kill(os.getpid(), signal.SIGKILL)"
STEPS = {
    # _max_seq is read for the trailer, after the ops and before the COMMIT
    "before-commit": f"db._max_seq = lambda *a: {KILL}",
    # the first thing apply does once the batch is committed
    "after-commit": f"db._after_commit = lambda *a: {KILL}",
    # the same place on a primary that still lets its post-commit steps raise: rc 1 + traceback
    "traceback": "db._after_commit = lambda *a: (_ for _ in ()).throw("
    "sqlite3.OperationalError('database is locked'))",
    "after-answer": f"real = dbcli._db_apply\ndbcli._db_apply = lambda *a: (real(*a), {KILL})",
}
CHILD = (
    "import os, signal, sqlite3, sys\nfrom cct import cli, db, dbcli\n"
    "dbcli._raw_ops_refusal = lambda cfg: ''\n"  # no root sshd here (test_db._hop_bin)
    "{}\nsys.exit(cli.main({!r}))"
)


@pytest.fixture
def woken(monkeypatch):
    """No detached child ever starts; the argv it would have had is kept."""
    argvs = []
    monkeypatch.setattr(lifecycle, "_spawn_detached", lambda argv, env: argvs.append(argv))
    return argvs


def _hop(iso, monkeypatch, *script):
    """Route the hop to a primary process per entry of `script`: a STEPS key, "ok" or "down"."""
    calls, todo = [], list(script)

    def run_io(cfg, host, argv, *, input, deadline):  # noqa: A002 -- transport signature
        step = todo.pop(0)
        calls.append((argv, [json.loads(line)["op_id"] for line in input.splitlines()]))
        if step == "down":
            return SimpleNamespace(returncode=255, stdout=b"", stderr=ROUTE)
        code = CHILD.format(STEPS.get(step, ""), argv)
        env = {**_primary_env(iso), "PYTHONPATH": REPO}
        return subprocess.run(
            [sys.executable, "-c", code], input=input, env=env, capture_output=True, check=False
        )

    monkeypatch.setattr(remote, "run_io", run_io)
    return calls


def _write(cfg, ops, *, atomic):
    return dbq.write_through(cfg, ops, atomic=atomic, out=io.StringIO())


def _drain(cfg):
    out = io.StringIO()
    return dbq.drain(cfg, out=out), out.getvalue()


def _two(cfg, second_org="A"):
    return [
        _op(cfg, "add-fleet", org="A", fleet="f1"),
        _op(cfg, "add-fleet", org=second_org, fleet="f2"),
    ]


def _die(cfg):
    """The writer of every journaled row is dead: a pid nobody holds."""
    p = dbq.path(cfg, "orgs")
    with open(p, encoding="utf-8") as fh:
        rows = [json.loads(line) for line in fh]
    with open(p, "w", encoding="utf-8") as fh:
        fh.writelines(json.dumps({**r, "pid": 2**22 - 1}) + "\n" for r in rows)


def _journal_batch(cfg, ops, n=None):
    for op in ops:
        dbq._open(cfg, op, dbq.MODE_THROUGH, {"batch": "b" * 32, "batch_n": n or len(ops)})


# ── the primary killed at each step ─────────────────────────────────────────────────────
@pytest.mark.parametrize("atomic", [False, True])
@pytest.mark.parametrize("step", STEPS)
def test_the_writer_asks_again_and_the_write_lands_once(iso, monkeypatch, woken, step, atomic):
    pcfg, cfg = _seed(iso, A=[]), _lcfg(iso)
    calls = _hop(iso, monkeypatch, step, "ok")
    ops = _two(cfg)
    results = _write(cfg, ops, atomic=atomic)
    want = db.APPLIED if step == "before-commit" else db.FOUND
    assert [r["outcome"] for r in results] == [want, want]
    assert calls[0] == calls[1] and ("--atomic" in calls[0][0]) is atomic  # the same question
    assert _fleets_by_seq(pcfg) == ["f1", "f2"] and _q(pcfg, "SELECT COUNT(*) FROM ops") == [(3,)]
    assert dbq.inflight(cfg, "orgs") == [] and dbq.refused_rows(cfg) == [] and woken == []


@pytest.mark.parametrize("atomic", [False, True])
@pytest.mark.parametrize("step", STEPS)
def test_an_unreachable_primary_does_not_settle_the_first_hop(
    iso, monkeypatch, woken, step, atomic
):
    pcfg, cfg = _seed(iso, A=[]), _lcfg(iso)
    calls = _hop(iso, monkeypatch, step, "down", "down", "ok")
    ops = _two(cfg)
    with pytest.raises(CctError, match=r"Do NOT repeat it.*UNCONFIRMED") as e:
        _write(cfg, ops, atomic=atomic)
    assert e.value.exit_code == 9 and len(woken) == 1
    assert [r["state"] for r in dbq.pending(cfg, "orgs")] == ["sent", "sent"]
    with pytest.raises(CctError, match="unreachable"):
        _drain(cfg)  # still down: the rows stay
    assert _drain(cfg)[0] == 2
    assert len(calls) == 4 and all(c == calls[0] or not atomic for c in calls)
    assert _fleets_by_seq(pcfg) == ["f1", "f2"] and _q(pcfg, "SELECT COUNT(*) FROM ops") == [(3,)]
    assert dbq.inflight(cfg, "orgs") == [] and dbq.refused_rows(cfg) == []


# ── what a failed hop proves ────────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    ("rc", "stderr", "exit_code", "lost"),
    [
        (1, "cct db apply: store orgs is off", 1, False),
        (1, db.ATOMIC_REFUSED + "x: no org — nothing applied", 1, False),
        (3, "cct db apply: the primary is schema 9", 3, False),
        (3, "cct: this dbq artifact is schema 2", 3, False),
        (3, "x speaks integration contract v9", 3, False),
        (1, "Traceback\nsqlite3.OperationalError: database is locked", 3, True),
        (1, "", 3, True),
        (3, "cct: filesystem error (No space left on device)", 3, True),
        (137, "cct db: words of a process killed later", 3, True),
        (255, "Connection to db-primary closed by remote host.", 3, True),
        (255, "ssh: Could not resolve hostname db-primary: Name or service not known", 3, False),
        (255, "u@db-primary: Permission denied (publickey).", 3, False),
        (127, "sh: 1: cct: not found", 3, False),
    ],
)
def test_what_a_failed_hop_proves(rc, stderr, exit_code, lost):
    e = dbq._hop_refused("p", SimpleNamespace(returncode=rc, stderr=stderr.encode()))
    assert (e.exit_code, getattr(e, "lost_answer", False)) == (exit_code, lost)
    assert ("UNCONFIRMED" in str(e)) is lost


def test_a_step_that_fails_after_commit_does_not_fail_the_batch(iso, monkeypatch, capsys):
    cfg = _seed(iso, A=[])

    def boom(*_a, **_k):
        raise KeyError("odd")

    monkeypatch.setattr(db, "snapshot_bytes", boom)
    monkeypatch.setattr(db, "_export_primary_mirror", boom)
    monkeypatch.setattr(db, "enabled", lambda *_a: True)
    monkeypatch.setattr(dbmappingmirror, "accept", boom)
    res = db.apply(cfg, [_op(cfg, "add-fleet", org="A", fleet="f")], snapshot=True)
    assert res[0]["outcome"] == db.APPLIED and "snapshot_b64" not in res[-1]
    err = capsys.readouterr().err.splitlines()
    assert [line.split(" failed: ")[0] for line in err] == [
        "cct: committed, but the inline snapshot",
        "cct: committed, but the mapping mirror",
        "cct: committed, but the mirror export",
    ]
    assert not any(line.startswith(dbq._SAID_NO) for line in err)


# ── an atomic batch ─────────────────────────────────────────────────────────────────────
def test_the_second_ask_may_refuse_the_batch_for_good(iso, monkeypatch, woken):
    pcfg, cfg = _seed(iso, A=[]), _lcfg(iso)
    _hop(iso, monkeypatch, "before-commit", "ok")
    ops = _two(cfg, "Nope")
    # killed on its way in (a refused batch never gets as far as the trailer)
    monkeypatch.setitem(STEPS, "before-commit", f"db._apply_one = lambda *a: {KILL}")
    with pytest.raises(CctError, match="nothing applied") as e:
        _write(cfg, ops, atomic=True)
    assert e.value.exit_code == 1 and woken == [] and dbq.inflight(cfg, "orgs") == []
    assert _fleets_by_seq(pcfg) == []


def test_a_refused_batch_replays_whole_and_tells_its_writer_once(iso, monkeypatch, woken):
    pcfg, cfg = _seed(iso, A=[]), _lcfg(iso)
    calls = _hop(iso, monkeypatch, "ok")
    told = []
    monkeypatch.setattr(bus, "log_message", lambda _c, _f, to, *a, **k: told.append((to, a[3])))
    ops = _two(cfg, "Nope")
    ops[0]["args"]["mission"] = "m" * dbq.TOLD_ARGS_MAX
    _journal_batch(cfg, ops)
    dbq._orphan(cfg, ops)  # the answer was lost before the primary saw the batch
    assert _drain(cfg)[0] == 2
    assert "--atomic" in calls[0][0] and _fleets_by_seq(pcfg) == []  # not even the good half
    assert _q(pcfg, "SELECT COUNT(*) FROM ops") == [(1,)] and dbq.inflight(cfg, "orgs") == []
    (tomb,) = dbq.refused_rows(cfg)
    assert [o["args"] for o in tomb["args"]["ops"]] == [op["args"] for op in ops]  # kept in full
    ((to, text),) = told
    assert to == "tester" and "no org 'Nope'" in text and dbq.refused_path(cfg) in text


def test_a_batch_waits_whole_for_a_primary_that_is_down(iso, monkeypatch, woken):
    pcfg, cfg = _seed(iso, A=[]), _lcfg(iso)
    _hop(iso, monkeypatch, "down", "ok")
    _journal_batch(cfg, _two(cfg))
    _die(cfg)
    with pytest.raises(CctError, match="unreachable"):
        _drain(cfg)
    assert len(dbq.pending(cfg, "orgs")) == 2
    assert _drain(cfg)[0] == 2 and _fleets_by_seq(pcfg) == ["f1", "f2"]


@pytest.mark.parametrize("answered", [False, True])
def test_part_of_a_batch_is_never_shipped(iso, monkeypatch, woken, answered):
    """The writer died while journaling the batch, or while closing the rows of an answered one."""
    cfg = _lcfg(iso)
    calls = _hop(iso, monkeypatch)
    ops = _two(cfg)
    _journal_batch(cfg, ops if answered else ops[:1], n=2)
    if answered:
        dbq._sent(cfg, "orgs", [op["op_id"] for op in ops])
        dbq._close(cfg, "orgs", ops[0]["op_id"], db.APPLIED)
    _die(cfg)
    n, said = _drain(cfg)
    assert n == 0 and calls == [] and "is not replayed: 1 of its rows" in said
    assert dbq.inflight(cfg, "orgs") == [] and dbq.refused_rows(cfg) == []


def test_a_batch_keeps_its_place_and_ships_once_when_other_rows_stand_in_it(
    iso, monkeypatch, woken
):
    pcfg, cfg = _seed(iso, A=[]), _lcfg(iso)
    calls = _hop(iso, monkeypatch, "ok", "ok", "ok")
    ops = _two(cfg)
    first, inside = (_op(cfg, "add-fleet", org="A", fleet=f) for f in ("first", "inside"))
    dbq._open(cfg, first, dbq.MODE_QUEUE)
    _journal_batch(cfg, ops[:1], n=2)
    dbq._open(cfg, inside, dbq.MODE_QUEUE)
    _journal_batch(cfg, ops[1:], n=2)
    _die(cfg)
    n, said = _drain(cfg)
    assert n == 4 and said == "" and [len(ids) for _argv, ids in calls] == [1, 2, 1]
    assert _fleets_by_seq(pcfg) == ["first", "f1", "f2", "inside"]


def test_one_op_this_cct_cannot_ship_holds_or_refuses_the_whole_batch(iso, monkeypatch, woken):
    cfg = _lcfg(iso)
    calls = _hop(iso, monkeypatch)
    monkeypatch.setattr(bus, "log_message", lambda *_a, **_k: None)
    held = _two(cfg)
    held[1]["contract"] = "v9"
    _journal_batch(cfg, held)
    _die(cfg)
    assert _drain(cfg)[0] == 0 and len(dbq.pending(cfg, "orgs")) == 2  # an upgrade fixes it
    os.remove(dbq.path(cfg, "orgs"))
    bad = _two(cfg)
    bad[1]["op"] = "from-a-newer-cct"
    _journal_batch(cfg, bad)
    _die(cfg)
    assert _drain(cfg)[0] == 0 and calls == [] and dbq.inflight(cfg, "orgs") == []
    (tomb,) = dbq.refused_rows(cfg)
    assert "from-a-newer-cct" in tomb["detail"] and len(tomb["args"]["ops"]) == 2


def test_the_primary_never_completes_a_batch_it_holds_a_refusal_of(iso):
    """An older drainer replayed the batch op by op: one op was refused then, so it stays that."""
    cfg = _seed(iso, A=[])
    good, bad = _two(cfg, "Nope")
    db.apply(cfg, [bad])
    with pytest.raises(CctError, match="nothing applied"):
        db.apply(cfg, [good, bad], atomic=True)
    assert _q(cfg, "SELECT COUNT(*) FROM org_fleets") == [(0,)]


def test_an_atomic_batch_stays_within_one_store(iso):
    cfg = _pcfg(iso)
    other = db.make_op(cfg, db.TEST_STORE, "set", {"key": "k", "value": "v"}, writer="t@h")
    with pytest.raises(CctError, match="within one store"):
        _write(cfg, [_op(cfg, "add", org="A"), other], atomic=True)
    assert dbq.stores(cfg) == []  # refused before anything was journaled


# ── a refusal is heard, whichever answer brings it ──────────────────────────────────────
@pytest.mark.parametrize("step", STEPS)
def test_a_refused_write_is_reported_refused_by_the_second_answer(iso, monkeypatch, woken, step):
    """The second ask is answered `found`, `first_outcome: refused`: that is not a success."""
    pcfg, cfg = _seed(iso, A=[]), _lcfg(iso)
    calls = _hop(iso, monkeypatch, step, "ok")
    op = _op(cfg, "add-fleet", org="Nope", fleet="f")
    with pytest.raises(CctError, match="org add-fleet: no org 'Nope'") as e:
        orgs.write_ops(cfg, "org add-fleet", [op])
    assert e.value.exit_code == 1 and len(calls) == 2
    assert _q(pcfg, "SELECT outcome FROM ops WHERE op_id = ?", op["op_id"]) == [(db.REFUSED,)]
    assert dbq.inflight(cfg, "orgs") == [] and woken == []


def test_an_op_the_primary_cannot_apply_is_refused_and_holds_nothing_up(iso, monkeypatch, woken):
    """A shell argument with one byte that is not UTF-8 used to kill the primary every time."""
    mission = "caf\udce9"
    pcfg, cfg = _seed(iso, A=[]), _lcfg(iso)
    calls = _hop(iso, monkeypatch, "ok", "ok")
    told = []
    monkeypatch.setattr(bus, "log_message", lambda _c, _f, to, *a, **k: told.append((to, a[3])))
    bad = _op(cfg, "set-mission", org="A", mission=mission)
    with pytest.raises(CctError, match="this op cannot be applied") as e:
        orgs.write_ops(cfg, "org set-mission", [bad])
    assert e.value.exit_code == 1 and dbq.inflight(cfg, "orgs") == []
    # queued, with a good row behind it: one drain settles both, and the writer hears why
    again = db.make_op(cfg, "orgs", "set-mission", bad["args"], writer="caf\udce9@here")
    good = _op(cfg, "add-fleet", org="A", fleet="behind")
    dbq.write_queued(cfg, [again, good], wake=False)
    assert _drain(cfg)[0] == 2 and len(calls) == 2
    assert _q(pcfg, "SELECT fleet FROM org_fleets") == [("behind",)]
    assert dbq.inflight(cfg, "orgs") == []
    (tomb,) = dbq.refused_rows(cfg)
    assert tomb["id"] == again["op_id"] and tomb["args"]["mission"] == mission  # kept as written
    ((_to, text),) = told
    assert "this op cannot be applied" in text


@pytest.mark.parametrize("error", db._OP_ERRORS)
def test_an_error_of_the_op_itself_is_recorded_as_its_refusal(iso, monkeypatch, error):
    cfg = _seed(iso, A=[])

    def half_done(con, _op):
        con.execute("UPDATE orgs SET mission = 'half'")
        raise error("odd caf\udce9")

    vocab = db.vocabulary(cfg)
    orgs_vocab = {**vocab["orgs"], "set-mission": half_done}
    monkeypatch.setattr(db, "vocabulary", lambda _c, **_k: {**vocab, "orgs": orgs_vocab})
    bad, good = _op(cfg, "set-mission", org="A"), _op(cfg, "add-fleet", org="A", fleet="f")
    res = db.apply(cfg, [bad, good])
    assert [x["outcome"] for x in res[:-1]] == [db.REFUSED, db.APPLIED]
    assert f"cannot be applied: {error.__name__}: " in res[0]["detail"]
    assert _q(cfg, "SELECT mission FROM orgs") == [("A mission",)]  # rolled back to its savepoint


def test_trouble_of_the_database_is_not_the_ops_refusal(iso, monkeypatch):
    cfg = _seed(iso, A=[])

    def locked(*_a):
        raise sqlite3.OperationalError("database is locked")

    vocab = db.vocabulary(cfg)
    monkeypatch.setattr(db, "vocabulary", lambda _c, **_k: {**vocab, "orgs": {"add-fleet": locked}})
    with pytest.raises(sqlite3.OperationalError):
        db.apply(cfg, [_op(cfg, "add-fleet", org="A", fleet="f")])
    assert _q(cfg, "SELECT COUNT(*) FROM ops") == [(1,)]  # nothing recorded: a retry may land
