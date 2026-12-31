# ruff: noqa  -- deep-suite scratch tooling outside `make lint` (cct/ test/ scripts/ _scripts/); formatted, not linted
"""The write queue as a MODEL: drain, ship, settle and park behaviour (fable-proptests item 2).

The reader-level properties see the journal files only. The stored dbq defects live in what the
queue DOES: which rows a drain ships, in which order, what a lost answer leaves behind, who gets
a tombstone, what a through-write returns. So this drives the real `dbq` against a real primary
(sqlite, in this process; only the ssh hop is replaced by a function that can lose its answer) and
checks a tiny model of the contract after every random run of actions:

  * the primary applied every good op EXACTLY ONCE and in journal order (a lost answer is re-sent
    and answered `found`, never applied twice);
  * after a clean drain the only rows left in flight are the parked ones (another contract) and
    a LIVE writer's own through-row;
  * every queued op the primary refused, or this cct cannot even validate, has ONE tombstone and
    ONE bus row to its writer; a through-write's refusal has none (the caller heard it);
  * a through-write ships the store's pending rows first, returns rc 3 on a dead hop, rc 1 on
    the primary's own usage refusal, and the trailer's snapshot makes the write readable at once;
  * no hop carries more than BATCH ops; the journal file exists only while a row is in flight.

NOT in the PR gate on purpose: 25 examples take ~1.5 s (the limit for a gate smoke was 0.5 s), and
`proptests/` is outside `testpaths` and the coverage sources. Run it (nice, one file):

    PYTHONPATH=test PYTEST_ADDOPTS="-p conftest" python -m pytest proptests -p no:cacheprovider
    CCT_PROP_PROFILE=deep ...same...        # 3,000 examples, random seed
    N=100 PYTHONPATH=test PYTEST_ADDOPTS="-p conftest" python _scripts/prop_replay.py \\
        <throwaway worktree> proptests/test_prop_dbq_drain.py cct/dbq.py   # stored-defect replay

Stored-defect score on cct/dbq.py: 32 of 32 arms killed (the reader properties killed 1).
"""

import fcntl
import io
import json
import os
import shutil
import sqlite3
import subprocess
import time
import types

import proptest_gens  # noqa: F401  (registers and loads the hypothesis profile)
import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st
from test_db import _op, _q, _replica_from, _seed

from cct import bus, db, dbbus, dbq, lifecycle, remote
from cct.errors import CctError

BATCH = 2
KINDS = ("good", "good", "good", "refused", "unknown", "parked")
FAULTS = ("ok", "ok", "dead", "lost-answer", "usage", "contract")
DRAIN_FAULTS = (*FAULTS, "foreign")
SLOW = settings(
    suppress_health_check=list(HealthCheck),
    **({"max_examples": int(os.environ["N"])} if os.environ.get("N") else {}),
)


class Rig:
    """One primary + one replica sandbox, the fake hop, and the model's books."""

    def __init__(self, iso, monkeypatch):
        self.iso = iso
        self.pcfg = _seed(iso, A=[])
        self.lcfg = _replica_from(iso, self.pcfg)[0]
        self.hops = []  # (argv, [op_id, ...]) of every hop that fired
        self.fault = None  # the fault for the NEXT hop that carries a watched id
        self.watch = frozenset()
        self.bus_rows = []
        self.closes = []  # (id, outcome) of every _close
        self.spawned = []
        real_close, real_log = dbq._close, bus.log_message

        def close(cfg, store, op_id, outcome, seq=None):
            self.closes.append((op_id, outcome))
            real_close(cfg, store, op_id, outcome, seq)

        monkeypatch.setattr(dbq, "_close", close)
        monkeypatch.setattr(
            bus, "log_message", lambda cfg, frm, to, *a, **k: self.bus_rows.append((to, a, k))
        )
        self._real_log = real_log
        monkeypatch.setattr(dbq, "BATCH", BATCH)
        monkeypatch.setattr(remote, "run_io", self._hop)
        monkeypatch.setattr(lifecycle, "_spawn_detached", lambda *a, **k: self.spawned.append(a))
        self.n = 0
        self.reset()

    def reset(self):
        """Start an example clean: no queue files, no tombstones, an empty book."""
        for rec in dbq.inflight(self.lcfg, "orgs"):
            dbq._close(self.lcfg, "orgs", rec["id"], "test-tidy")
        for p in (dbq.path(self.lcfg, "orgs"), dbq.refused_path(self.lcfg)):
            if os.path.exists(p):
                os.unlink(p)
        self.rows = {}  # id -> {kind, mode}
        self.order = []  # journal order of every op id
        self.applied = []  # expected primary order
        self.tombs = []  # expected tombstones
        self.hops.clear()
        self.bus_rows.clear()
        self.closes.clear()
        self.fault, self.watch = None, frozenset()

    # -- the fake hop ----------------------------------------------------------------------
    def _hop(self, cfg, host, argv, *, input, deadline):  # noqa: A002
        ids = [json.loads(line)["op_id"] for line in input.decode().splitlines() if line.strip()]
        self.hops.append((list(argv), ids, bool(self.watch & set(ids))))
        states = {
            r["id"]: r["state"]
            for st_ in ("orgs", "bus", "mappings")
            for r in dbq.inflight(self.lcfg, st_)
        }
        assert all(states.get(i) == "sent" for i in ids), ("rows must be `sent` AT the hop", states)
        fault = "ok"
        if self.fault and (not self.watch or self.watch & set(ids)):
            fault, self.fault = self.fault, None
        if fault == "dead":
            return _done(255, b"", b"ssh: connect to host db-primary port 22: No route to host\n")
        if fault == "contract":
            return _done(3, b"", b"cct db: this cct is contract v1, the primary speaks v2\n")
        if fault == "usage":
            return _done(1, b"", b"cct db apply --atomic: nothing applied\n")
        try:
            text = db.apply_lines(
                self.pcfg, input.decode(), atomic="--atomic" in argv, snapshot="--snapshot" in argv
            )
        except CctError as e:  # pragma: no cover  # defensive-unreachable (a validated batch)
            return _done(e.exit_code, b"", str(e).encode())
        out = text.encode()
        if fault == "foreign":  # the first verdict names an op this batch never sent
            first, *rest = out.splitlines(keepends=True)
            rec = dict(json.loads(first), op_id="f0" * 16)
            out = (json.dumps(rec) + "\n").encode() + b"".join(rest)
        if fault == "lost-answer":  # the primary APPLIED the batch; its trailer never arrived
            out = b"".join(out.splitlines(keepends=True)[:-1])
        return _done(0, out, b"")

    # -- ops -------------------------------------------------------------------------------
    def make(self, kind):
        self.n += 1
        fleet = f"f{self.n}"
        op = _op(self.lcfg, "add-fleet", org="ZZ" if kind == "refused" else "A", fleet=fleet)
        if kind == "unknown":
            op["op"] = "from-a-newer-cct"
        if kind == "parked":
            op["contract"] = "v9"
        self.rows[op["op_id"]] = {"kind": kind, "fleet": fleet}
        self.order.append(op["op_id"])
        return op

    def primary_applied(self):
        rows = _q(self.pcfg, "SELECT op_id FROM ops WHERE outcome = 'applied' AND op = 'add-fleet'")
        order = {r[0]: i for i, r in enumerate(rows)}
        return [r[0] for r in rows], order

    def replica_fleets(self):
        con = sqlite3.connect(f"file:{db.replica_path(self.lcfg)}?mode=ro", uri=True)
        try:
            return {r[0] for r in con.execute("SELECT fleet FROM org_fleets")}
        finally:
            con.close()


def _done(rc, out, err):
    return types.SimpleNamespace(returncode=rc, stdout=out, stderr=err)


@pytest.fixture
def rig(iso, monkeypatch):
    return Rig(iso, monkeypatch)


# ── the model ──────────────────────────────────────────────────────────────────────────────
ACTION = st.one_of(
    st.tuples(st.just("queue"), st.sampled_from(KINDS)),
    st.tuples(st.just("drain"), st.sampled_from(DRAIN_FAULTS)),
    st.tuples(
        st.just("through"),
        st.lists(st.sampled_from(("good", "good", "refused")), min_size=0, max_size=3),
        st.sampled_from(FAULTS),
    ),
    st.tuples(st.just("dead-row")),
    st.tuples(st.just("live-row")),
)


def _model_pending(rig, state):
    """The queue-mode and dead-writer rows a drain ships, in journal order."""
    return [i for i in rig.order if state.get(i) in ("queue", "dead")]


def _ship_model(rig, state, ids, fault, *, replay):
    """The model of one hop over `ids`: returns whether the caller heard an answer."""
    if fault in ("dead", "contract", "usage"):
        return False
    for i in ids:
        if rig.rows[i]["kind"] == "good" and i not in rig.applied:
            rig.applied.append(i)
    if fault == "lost-answer":
        return False
    for i in ids[1 if fault == "foreign" else 0 :]:
        state[i] = "closed"
        if replay and rig.rows[i]["kind"] == "refused":
            rig.tombs.append(i)
    return True


def _drain_model(rig, state, fault):
    """Screen, then ship batches in file order. Returns True when the drain raised."""
    for i in _model_pending(rig, state):
        if rig.rows[i]["kind"] == "unknown":
            state[i] = "closed"
            rig.tombs.append(i)
    todo = [i for i in _model_pending(rig, state) if rig.rows[i]["kind"] != "parked"]
    for k in range(0, len(todo), BATCH):
        if not _ship_model(rig, state, todo[k : k + BATCH], fault, replay=True):
            return True
        fault = "ok"
    return False


def _run(rig, actions):
    state = {}
    live = []
    for act in actions:
        kind = act[0]
        if kind == "queue":
            op = rig.make(act[1])
            dbq._open(rig.lcfg, op, dbq.MODE_QUEUE)
            state[op["op_id"]] = "queue"
        elif kind == "dead-row":
            op = rig.make("good")
            dbq._open(rig.lcfg, op, dbq.MODE_THROUGH)
            _rewrite_writer(rig, op["op_id"], _dead_pid())
            state[op["op_id"]] = "dead"
        elif kind == "live-row":
            op = rig.make("good")
            dbq._open(rig.lcfg, op, dbq.MODE_THROUGH)
            live.append(op["op_id"])
            state[op["op_id"]] = "live"
        elif kind == "drain":
            rig.fault, rig.watch = act[1], frozenset()
            raised = _drain_model(rig, state, act[1])
            _drain_real(rig, raised)
        else:
            _through(rig, state, act[1], act[2])
    return state, live


def _drain_real(rig, expect_raise):
    out = io.StringIO()
    if expect_raise:
        with pytest.raises(CctError):
            dbq.drain(rig.lcfg, out=out)
    else:
        dbq.drain(rig.lcfg, out=out)
    rig.fault = None


def _through(rig, state, kinds, fault):
    ops = [rig.make(k) for k in kinds]
    for op in ops:
        state[op["op_id"]] = "own"
    ids = [op["op_id"] for op in ops]
    if not ids:
        before = len(rig.hops)
        assert dbq.write_through(rig.lcfg, [], out=io.StringIO()) == []
        assert len(rig.hops) == before, "an empty through-write shipped a hop"
        return
    # pending rows go first, over a clean hop: the model ships them before the own ops
    _drain_model(rig, state, "ok")
    rig.fault, rig.watch = fault, frozenset(ids)
    spawned = len(rig.spawned)
    if fault in ("dead", "contract", "lost-answer", "usage"):
        _ship_model(rig, state, ids, fault, replay=False)
        with pytest.raises(CctError) as ei:
            dbq.write_through(rig.lcfg, ops, out=io.StringIO())
        msg = str(ei.value)
        want_rc = {"usage": 1, "lost-answer": dbq.EXIT_QUEUED}.get(fault, 3)  # W3 (#975): lost = 9
        assert ei.value.exit_code == want_rc, (fault, msg)
        if fault == "usage":
            assert msg == "cct db apply --atomic: nothing applied", msg  # the primary's own words
        elif fault == "contract":
            assert "contract" in msg and "unreachable" not in msg, msg  # a hard stop, verbatim
        else:
            assert ("unreachable" in msg) == (fault == "dead") and ("UNCONFIRMED" in msg) == (
                fault == "lost-answer"
            ), msg
        if fault == "lost-answer":
            # the primary may have committed: the rows stay `sent`, are handed to a drainer now
            # (orphan, one spawn) and settle on the next drain, answered `found` (no double apply)
            assert [o for i, o in rig.closes if i in ids] == [], rig.closes
            assert len(rig.spawned) == spawned + 1, "no drainer was woken for the orphaned rows"
            for i in ids:
                state[i] = "queue"
        else:
            want = "refused" if fault == "usage" else dbq.CLOSED_UNREACHABLE
            assert [o for i, o in rig.closes if i in ids] == [want] * len(ids), rig.closes
            for i in ids:
                state[i] = "closed"
    else:
        res = dbq.write_through(rig.lcfg, ops, out=io.StringIO())
        _ship_model(rig, state, ids, "ok", replay=False)
        assert [r["outcome"] for r in res] == [
            "applied" if rig.rows[i]["kind"] == "good" else "refused" for i in ids
        ], res
        assert [o for i, o in rig.closes if i in ids] == [r["outcome"] for r in res]
        for i in ids:
            state[i] = "closed"
        good = {rig.rows[i]["fleet"] for i in ids if rig.rows[i]["kind"] == "good"}
        assert good <= rig.replica_fleets(), "the trailer's snapshot did not refresh the replica"
    rig.fault, rig.watch = None, frozenset()
    open_ids = {r["id"] for r in dbq.inflight(rig.lcfg, "orgs")}
    assert not open_ids & set(ids) or fault == "lost-answer", "a through-write left its rows open"


def _dead_pid():
    p = subprocess.Popen(["true"])
    p.wait()
    return p.pid


def _rewrite_writer(rig, op_id, pid):
    """Make a through-row look like one whose writer died: pid of a reaped process."""
    path = dbq.path(rig.lcfg, "orgs")
    with open(path, encoding="utf-8") as fh:
        rows = [json.loads(line) for line in fh]
    for r in rows:
        if r["id"] == op_id and r.get("op") == dbq.OP_OPEN:
            r["pid"], r["pid_start"] = pid, "gone"
    with open(path, "w", encoding="utf-8") as fh:
        fh.writelines(json.dumps(r) + "\n" for r in rows)


@SLOW
@example(actions=[("through", ["good"], "lost-answer")])  # W3 (#975): rc 9, rows stay `sent`
@example(actions=[("through", ["refused"], "lost-answer"), ("drain", "ok")])
@given(st.lists(ACTION, min_size=1, max_size=7))
def test_the_queue_matches_its_model(rig, actions):
    rig.reset()
    state, live = _run(rig, actions)
    for _ in range(3):  # a clean drain; two more for what the first left behind
        rig.fault = None
        try:
            dbq.drain(rig.lcfg, out=io.StringIO())
        except CctError as e:  # pragma: no cover  # defensive-unreachable
            raise AssertionError(f"a clean drain raised: {e}") from e
    _drain_model(rig, state, "ok")  # the model's own clean drain
    applied, order = rig.primary_applied()
    new = [i for i in applied if i in rig.rows]
    assert new == [i for i in rig.applied if i in order], ("primary order/dupes", new, rig.applied)
    assert len(applied) == len(set(applied))
    left = {r["id"] for r in dbq.inflight(rig.lcfg, "orgs")}
    parked = {i for i in rig.order if rig.rows[i]["kind"] == "parked" and state[i] != "closed"}
    assert left == parked | set(live), ("rows left in flight", left, parked, live)
    tombs = [t["id"] for t in dbq.refused_rows(rig.lcfg)]
    assert sorted(tombs) == sorted(set(rig.tombs)), ("tombstones", tombs, rig.tombs)
    assert [t for t, _a, _k in rig.bus_rows] == ["tester"] * len(tombs), rig.bus_rows
    assert all(k == {"status": "refused"} and a[2] == dbq.KIND_DB for _t, a, k in rig.bus_rows)
    assert os.path.exists(dbq.path(rig.lcfg, "orgs")) == bool(left), "journal vs rows in flight"
    for argv, ids, own in rig.hops:
        assert own or 0 < len(ids) <= BATCH, ("a hop over the batch cap", len(ids))
    for i in live:
        dbq._close(rig.lcfg, "orgs", i, "test-tidy")


def test_a_refusal_whose_answer_was_lost_still_reaches_its_writer(rig):
    """The primary refused a queued op, the answer was lost, the drain re-sent it: `found`
    (first_outcome refused) is not `refused`, so `_settle` writes no tombstone and the writer
    never hears. Found by the model above; fixed by settling on `first_outcome` too.
    """
    op = rig.make("refused")
    dbq._open(rig.lcfg, op, dbq.MODE_QUEUE)
    rig.fault = "lost-answer"
    with pytest.raises(CctError):
        dbq.drain(rig.lcfg, out=io.StringIO())
    dbq.drain(rig.lcfg, out=io.StringIO())
    assert [t["id"] for t in dbq.refused_rows(rig.lcfg)] == [op["op_id"]]


# ── focused properties for the behaviours the model does not randomise ────────────────────
@SLOW
@given(st.integers(0, 12))  # past BATCH x DRAIN_ROUNDS: one oversized batch strands rows
def test_a_drain_ships_the_backlog_in_batches_of_the_cap(rig, n):
    rig.reset()
    ids = []
    for _ in range(n):
        op = rig.make("good")
        dbq._open(rig.lcfg, op, dbq.MODE_QUEUE)
        ids.append(op["op_id"])
    assert dbq.drain(rig.lcfg, out=io.StringIO()) == n
    sizes = [len(i) for _a, i, _o in rig.hops]
    assert sizes == [BATCH] * (n // BATCH) + ([n % BATCH] if n % BATCH else []), sizes
    assert [i for _a, ids_, _o in rig.hops for i in ids_] == ids  # file order


def test_a_verdict_for_an_op_this_batch_never_sent_is_ignored(rig):
    ops = [rig.make("good"), rig.make("good")]
    for op in ops:
        dbq._open(rig.lcfg, op, dbq.MODE_QUEUE)
    rig.fault = "foreign"
    assert dbq.drain(rig.lcfg, out=io.StringIO()) == 2  # no crash, no stray close
    assert [r["id"] for r in dbq.inflight(rig.lcfg, "orgs")] == [ops[0]["op_id"]]  # its verdict
    assert dbq.drain(rig.lcfg, out=io.StringIO()) == 1  # went missing: re-sent, answered `found`
    assert dbq.inflight(rig.lcfg, "orgs") == []
    assert rig.primary_applied()[0] == [o["op_id"] for o in ops]  # applied once each


def test_a_second_drainer_stands_down_at_once(rig):
    op = rig.make("good")
    dbq._open(rig.lcfg, op, dbq.MODE_QUEUE)
    os.makedirs(rig.lcfg.db_queue_dir, exist_ok=True)
    with open(os.path.join(rig.lcfg.db_queue_dir, ".drain.lock"), "a") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        assert dbq.drain(rig.lcfg, out=io.StringIO()) == 0
        assert rig.hops == [] and len(dbq.pending(rig.lcfg, "orgs")) == 1
    assert dbq.drain(rig.lcfg, out=io.StringIO()) == 1


@SLOW
@given(st.booleans())
def test_only_a_queued_write_with_wake_spawns_a_drainer(rig, wake):
    rig.spawned.clear()
    dbq.write_queued(rig.lcfg, [rig.make("good")], wake=wake)
    assert len(rig.spawned) == (1 if wake else 0)
    rig.reset()


def _bus_op(rig, n):
    return dbbus.make_append(rig.lcfg, n, json.dumps({"ts": "t", "from": "a", "to": "b", "n": n}))


def test_bus_batches_ask_for_no_snapshot_and_orgs_batches_do(iso, monkeypatch):
    rig = Rig(iso, monkeypatch)
    for cfg in (rig.lcfg, rig.pcfg):
        object.__setattr__(cfg, "db_stores", frozenset({"orgs", "bus"}))
    dbq._open(rig.lcfg, _bus_op(rig, 1), dbq.MODE_QUEUE)
    assert dbq.drain(rig.lcfg, out=io.StringIO()) == 1
    ((argv, _ids, _own),) = rig.hops
    assert "--snapshot" not in argv, argv  # bus rows carry their own hot copy
    dbq._open(rig.lcfg, rig.make("good"), dbq.MODE_QUEUE)
    assert dbq.drain(rig.lcfg, out=io.StringIO()) == 1
    assert "--snapshot" in rig.hops[-1][0]


def test_a_store_that_is_off_is_never_drained(iso, monkeypatch):
    rig = Rig(iso, monkeypatch)
    object.__setattr__(rig.lcfg, "db_stores", frozenset({"orgs"}))  # bus is OFF here
    dbq._open(rig.lcfg, _bus_op(rig, 1), dbq.MODE_QUEUE)
    assert dbq.drain(rig.lcfg, out=io.StringIO()) == 0
    assert rig.hops == [] and len(dbq.pending(rig.lcfg, "bus")) == 1
    object.__setattr__(rig.lcfg, "db_stores", frozenset({"bus"}))  # and now orgs is off
    orgs_row = rig.make("good")
    dbq._open(rig.lcfg, orgs_row, dbq.MODE_QUEUE)
    object.__setattr__(rig.pcfg, "db_stores", frozenset({"orgs", "bus"}))
    assert dbq.drain(rig.lcfg, out=io.StringIO()) == 1  # the bus row ships, the orgs row waits
    assert [r["id"] for r in dbq.pending(rig.lcfg, "orgs")] == [orgs_row["op_id"]]


GARBAGE = st.sampled_from(["torn {", "[]", '"str"', "7", "null", "", '{"op": "open", "id": "x"}'])


@SLOW
@given(
    st.lists(
        st.one_of(
            st.tuples(st.just("row"), st.sampled_from(["good", "refused"])),
            st.tuples(st.just("junk"), GARBAGE),
            st.tuples(st.just("close"), st.integers(0, 9)),
        ),
        max_size=8,
    )
)
def test_garbage_never_hides_or_invents_a_row(rig, steps):
    rig.reset()
    live = []
    for kind, v in steps:
        if kind == "row":
            op = rig.make(v)
            dbq._open(rig.lcfg, op, dbq.MODE_QUEUE)
            live.append(op["op_id"])
        elif kind == "junk":
            os.makedirs(rig.lcfg.db_queue_dir, exist_ok=True)
            with open(dbq.path(rig.lcfg, "orgs"), "a", encoding="utf-8") as fh:
                fh.write(v + "\n")
        elif live:
            dbq._close(rig.lcfg, "orgs", live.pop(v % len(live)), "applied")
    assert [r["id"] for r in dbq.inflight(rig.lcfg, "orgs")] == live  # no op line, no row
    dbq._compact(rig.lcfg, "orgs")
    assert [r["id"] for r in dbq.inflight(rig.lcfg, "orgs")] == live
    assert os.path.exists(dbq.path(rig.lcfg, "orgs")) == bool(live)
    dbq._compact(rig.lcfg, "orgs")  # again, with the file maybe gone: never an error
    shutil.rmtree(rig.lcfg.db_queue_dir, ignore_errors=True)
    dbq._compact(rig.lcfg, "orgs")  # the directory itself gone: a no-op
    assert dbq.inflight(rig.lcfg, "orgs") == []


def test_a_journal_row_of_a_newer_schema_is_refused_not_read(rig):
    dbq._open(rig.lcfg, rig.make("good"), dbq.MODE_QUEUE)
    with open(dbq.path(rig.lcfg, "orgs"), "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"op": "open", "id": "n", "schema": 99, "line": {}}) + "\n")
    with pytest.raises(CctError):
        dbq.inflight(rig.lcfg, "orgs")


@SLOW
@given(st.lists(st.tuples(st.floats(0, 72), st.sampled_from(["row", "junk"])), max_size=8))
def test_prune_drops_only_the_old_tombstones_and_skips_junk(rig, items):
    rig.reset()
    os.makedirs(rig.lcfg.db_queue_dir, exist_ok=True)
    now, keep = time.time(), []
    with open(dbq.refused_path(rig.lcfg), "w", encoding="utf-8") as fh:
        for n, (hours, kind) in enumerate(items):
            if kind == "junk":
                fh.write(["[]", '"s"', "torn {"][n % 3] + "\n")
            else:
                fh.write(json.dumps({"id": f"t{n}", "t": now - hours * 3600}) + "\n")
                if hours * 3600 < dbq.REFUSED_TTL_S - 5:
                    keep.append(f"t{n}")
    rows = dbq.refused_rows(rig.lcfg)
    assert [r["id"] for r in rows] == [f"t{n}" for n, (_h, k) in enumerate(items) if k == "row"]
    gone = dbq.prune_refused(rig.lcfg)
    assert [r["id"] for r in dbq.refused_rows(rig.lcfg)] == [i for i in keep]
    assert gone == len(rows) - len(keep)


# ── the inode races (#99): forced by running the OTHER party inside the first one's lock wait ──
def _first_flock(monkeypatch, other):
    """On the first LOCK_EX of dbq, run `other()` before the real flock (the race's loser waits)."""
    real, fired = fcntl.flock, []

    def flock(fd, how):
        if how == fcntl.LOCK_EX and not fired:
            fired.append(1)
            other()
        return real(fd, how)

    monkeypatch.setattr(dbq.fcntl, "flock", flock)


def test_an_appender_that_lost_the_race_re_opens_the_new_file(rig, monkeypatch):
    a, b = rig.make("good"), rig.make("good")
    dbq._open(rig.lcfg, a, dbq.MODE_QUEUE)
    dbq._open(rig.lcfg, b, dbq.MODE_QUEUE)
    dbq._close(rig.lcfg, "orgs", a["op_id"], "applied")  # something for a compaction to drop
    c = rig.make("good")
    _first_flock(monkeypatch, lambda: dbq._compact(rig.lcfg, "orgs"))
    dbq._open(rig.lcfg, c, dbq.MODE_QUEUE)
    ids = [r["id"] for r in dbq.inflight(rig.lcfg, "orgs")]
    assert ids == [b["op_id"], c["op_id"]], ids  # c was NOT written into the replaced inode


def test_a_compactor_that_lost_the_race_stands_down(rig, monkeypatch):
    a, b = rig.make("good"), rig.make("good")
    dbq._open(rig.lcfg, a, dbq.MODE_QUEUE)
    dbq._open(rig.lcfg, b, dbq.MODE_QUEUE)
    dbq._close(rig.lcfg, "orgs", a["op_id"], "applied")
    seen, replaced = [], []
    real_replace = os.replace
    monkeypatch.setattr(dbq.os, "replace", lambda s_, d: (replaced.append(d), real_replace(s_, d)))

    def rival():  # a second compactor wins, and a row lands in ITS file before ours wakes
        dbq._compact(rig.lcfg, "orgs")
        dbq._open(rig.lcfg, rig.make("good"), dbq.MODE_QUEUE)
        seen.append(len(replaced))

    _first_flock(monkeypatch, rival)
    dbq._compact(rig.lcfg, "orgs")
    assert seen == [1] and len(replaced) == 1, replaced  # the loser rewrote nothing
    assert len(dbq.inflight(rig.lcfg, "orgs")) == 2


def test_a_mappings_write_whose_answer_was_lost_retries_once_for_its_receipt(iso, monkeypatch):
    from cct import ids

    rig = Rig(iso, monkeypatch)
    for cfg in (rig.lcfg, rig.pcfg):
        object.__setattr__(cfg, "db_stores", frozenset({"orgs", "mappings"}))
    body = ids.from_legacy("agentx", {"engine": "claude", "uuid": "engine-1"}, "cid1")
    op = db.make_op(
        rig.lcfg,
        "mappings",
        "import",
        {"bodies": [body], "owner": rig.lcfg.host_label},
        writer="test",
    )
    first = [True]
    real = rig._hop

    def hop(cfg, host, argv, *, input, deadline):  # noqa: A002
        r = real(cfg, host, argv, input=input, deadline=deadline)
        if first.pop() if first else False:
            return _done(255, b"", b"lost after commit")  # committed, answer gone
        return r

    monkeypatch.setattr(remote, "run_io", hop)
    res = dbq.write_through(rig.lcfg, [op], out=io.StringIO())  # the retry returns `found`
    assert [r["outcome"] for r in res] == ["found"] and len(rig.hops) == 2
