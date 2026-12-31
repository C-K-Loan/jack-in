"""DB-01..32 — the central source-of-truth DB (#122) and its pilot store, the org registry (#121).

DESIGN-DB.md §10 is the case list; every pin here has a fix-revert arm in test/mutations/db-*.json
that goes RED for the EXPECTED reason. Layer A (no sshd): `_fake_ssh` stands in for ssh — it
records every hop (argv + stdin bytes + the local queue journal's rows AT THAT MOMENT), then runs
the remote command string under a SECOND sandbox that is the primary (`CCT_DB_PRIMARY=local`), so
apply / snapshot round-trip end to end through the real CLI with no network. Layer B (`rmt`):
the real `ssh` hop against the harness sshd (DB-26).
"""

from __future__ import annotations

import ast
import base64
import contextlib
import fcntl
import hashlib
import importlib.util
import io
import json
import math
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import threading
import time
import types

import pytest
from conftest import CCT_BIN, REPO, X07, FakeWorld, assert_sandboxed, wait_for

from cct import db, dbcli, dbq, isolation, modelswitch, orgs, settings
from cct.config import Config
from cct.errors import CctError

FIX = os.path.join(REPO, "test", "fixtures", "db")
LIVE_ORGS = os.path.join(FIX, "orgs-synthetic.json")
LIVE_ASSIGN = os.path.join(FIX, "dash-org-assign-synthetic.json")
PRIMARY_HOST = "db-primary"  # the alias the fake ssh answers for
LIVE_OPS = 21  # 4 add + 7 add-fleet + 4 prefix-add + 3 hide + 3 overlay moves
LIVE_FLEET_ROWS = 10  # 7 in the file + 3 overlay fleets the file never listed


# ── harness ─────────────────────────────────────────────────────────────────────────────
_REAL_SYSTEMCTL, _REAL_JOURNALCTL = db._systemctl, db._journalctl  # before conftest fakes them


def _primary_env(iso):
    """A SECOND sandbox under the test's state dir: the primary host's cct."""
    d = os.path.join(iso.state_dir, "primary")
    return {
        **iso.env,
        "CCT_DIR": os.path.join(d, "cct"),
        "CCT_DB": "on",
        "CCT_DB_PRIMARY": "local",
    }


def _pcfg(iso):
    return Config.from_env(_primary_env(iso))


def _on_env(iso, ssh="", primary=PRIMARY_HOST, **more):
    """The LOCAL (replica) side: DB on, primary = the fake-ssh alias."""
    env = {**iso.env, "CCT_DB": "on", "CCT_DB_PRIMARY": primary, **more}
    if ssh:
        env["CCT_SSH"] = ssh
    return env


def _lcfg(iso, ssh="", **more):
    return Config.from_env(_on_env(iso, ssh, **more))


def _hop_bin(iso, bindir):
    """A dir whose `cct` is the checkout's, with `db apply` accepting this harness as an ssh hop.

    The real rule needs a ROOT-owned sshd above the process, which no harness has; the rule
    itself is tested against the real check (test_db_apply_gate_*).
    """
    os.makedirs(bindir, exist_ok=True)
    path = os.path.join(bindir, "cct")
    with contextlib.suppress(FileNotFoundError):
        os.unlink(path)  # may be the rmt rbin's symlink to the checkout
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(
            "#!/usr/bin/env python3\nimport runpy, sys\n"
            f"sys.path.insert(0, {os.path.dirname(os.path.dirname(CCT_BIN))!r})\n"
            "from cct import dbcli\n"
            "dbcli._raw_ops_refusal = lambda cfg: ''\n"
            f"runpy.run_path({CCT_BIN!r}, run_name='__main__')\n"
        )
    os.chmod(path, 0o755)
    return bindir


def _run_trusted(iso, *args, env, check):
    """`iso.run` for a verb only the human runs (`db restore` / `db drain`): the `_hop_bin` cct."""
    cct = os.path.join(_hop_bin(iso, os.path.join(iso.state_dir, "hop-bin")), "cct")
    r = subprocess.run(
        [cct, *args],
        capture_output=True,
        text=True,
        cwd=iso.agent_root,
        env={**iso.env, **env},
        timeout=30,
        check=False,
    )
    assert r.returncode == check, r.stderr
    return r


def _fake_ssh(iso, *, dead=(), hang=0.0, garbage=False, gate=None):
    """Layer A: an `ssh` whose remote is the primary sandbox.

    Records argv, stdin and the local queue journal's rows as they stand when the hop fires
    (DB-19's ordering proof). `dead` hosts exit 255 like a refused connection; `hang` sleeps
    before running the command (a stalled hop); `gate` holds the hop until that file exists (so a
    caller that returns first provably did not wait for it); `garbage` answers nonsense with rc 0.
    Each variant has its OWN path: a detached drainer spawned under one stub must still hit that
    stub after the test has created another (the first host-b run found the dead one overwritten).
    """
    penv = _primary_env(iso)
    tag = "-".join(
        [
            x
            for x in (
                ("dead" if dead else ""),
                (f"hang{hang:g}" if hang else ""),
                ("garbage" if garbage else ""),
                ("gate" if gate else ""),
            )
            if x
        ]
    )
    stub = os.path.join(iso.state_dir, f"fake-ssh-{tag or 'ok'}")  # one path per VARIANT
    log = os.path.join(iso.state_dir, "ssh-hops.jsonl")
    queue = dbq.path(iso.cfg, "orgs")
    bindir = _hop_bin(iso, os.path.join(iso.state_dir, "hop-bin"))
    script = f"""#!/usr/bin/env python3
import json, os, subprocess, sys, time
argv = sys.argv[1:]
host, cmd = argv[-2], argv[-1]
data = sys.stdin.buffer.read()
rows = []
try:
    with open({queue!r}) as fh:
        rows = [json.loads(l)["op"] + ":" + json.loads(l)["id"] for l in fh if l.strip()]
except OSError:
    pass
with open({log!r}, "a") as fh:
    fh.write(json.dumps({{"host": host, "cmd": cmd, "stdin": data.decode("utf-8", "replace"),
                          "queue": rows}}) + "\\n")
end = time.monotonic() + 120  # never leave a stub behind a failed test
while {gate!r} and not os.path.exists({gate!r}) and time.monotonic() < end:
    time.sleep(0.02)
if host in {list(dead)!r}:
    sys.stderr.write("ssh: connect to host " + host + " port 22: No route to host\\n")
    sys.exit(255)
if {garbage!r}:
    sys.stdout.write("nonsense\\n")
    sys.exit(0)
if {hang!r}:
    time.sleep({hang!r})
env = dict(os.environ)
env.update({penv!r})
env["PATH"] = {bindir!r} + os.pathsep + env.get("PATH", "")
r = subprocess.run(["/bin/sh", "-c", cmd], input=data, env=env)
sys.exit(r.returncode)
"""
    with open(stub, "w", encoding="utf-8") as fh:
        fh.write(script)
    os.chmod(stub, 0o755)
    iso.db_hop_log = log
    return stub


def _hops(iso):
    p = getattr(iso, "db_hop_log", "")
    if not p or not os.path.exists(p):
        return []
    with open(p, encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


def _apply_hops(iso):
    return [h for h in _hops(iso) if h["cmd"].startswith("cct db apply")]


def _wait_hops(iso, n):
    """Block until more than `n` hops are logged (a detached drainer fired). The limit only ends a
    broken run: a cold `cct` start took longer than 8 s on a loaded gate."""
    wait_for(lambda: len(_hops(iso)) > n, timeout=120, desc="no hop fired")


def _wait_drainers(cfg):
    """Return once no detached drainer holds the queue lock (take it blocking, let it go)."""
    os.makedirs(cfg.db_queue_dir, exist_ok=True)
    with open(os.path.join(cfg.db_queue_dir, ".drain.lock"), "a") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _hold_lock(cfg):
    os.makedirs(cfg.db_queue_dir, exist_ok=True)
    fh = open(os.path.join(cfg.db_queue_dir, ".drain.lock"), "a")  # held by the caller
    fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
    return fh


def _release(fh):
    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    fh.close()


def _op(cfg, op, **args):
    return db.make_op(cfg, "orgs", op, args, writer="tester@here")


def _seed(iso, **fleets_by_org):
    """init the primary and put each org (with its fleets) in it; return its Config."""
    cfg = _pcfg(iso)
    db.init(cfg)
    ops = []
    for org, fleets in fleets_by_org.items():
        ops.append(_op(cfg, "add", org=org, mission=f"{org} mission"))
        ops.extend(_op(cfg, "add-fleet", org=org, fleet=f) for f in fleets)
    if ops:
        res = db.apply(cfg, ops)
        assert all(r["outcome"] == "applied" for r in res[:-1]), res
    return cfg


def _q(cfg, sql, *params):
    con = sqlite3.connect(f"file:{db.primary_path(cfg)}?mode=ro", uri=True)
    try:
        return con.execute(sql, params).fetchall()
    finally:
        con.close()


def _fleets_by_seq(cfg):
    rows = _q(cfg, "SELECT json_extract(args, '$.fleet') FROM ops WHERE op != 'add' ORDER BY seq")
    return [r[0] for r in rows]


def _replica_from(iso, pcfg, **more):
    """Install the primary's current snapshot as the local replica, no network."""
    lcfg = _lcfg(iso, **more)
    body = db.snapshot_bytes(pcfg)
    meta = db.install_replica(lcfg, body, db.snapshot_header(pcfg, body), out=io.StringIO())
    return lcfg, meta


def _sha(path):
    with open(path, "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()


def _read(path):
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def _dump(path, doc, **kw):
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, **kw)


def _bus(iso, kind):
    return [r for r in (json.loads(line) for line in iso.bus_lines()) if r["kind"] == kind]


def _contract_check():
    spec = importlib.util.spec_from_file_location(
        "contracts_db_check", os.path.join(REPO, "contracts", "check.py")
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


# ── DB-01 .. DB-07: the primary ─────────────────────────────────────────────────────────
def test_db_01_init_creates_the_primary_and_is_idempotent_unless_wiped(iso):
    penv = _primary_env(iso)
    r = iso.run("db", "init", env=penv, check=0)
    cfg = _pcfg(iso)
    p = db.primary_path(cfg)
    assert p in r.stderr and os.path.isfile(p)
    assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(cfg.db_dir).st_mode) == 0o700
    con = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
    try:
        assert con.execute("PRAGMA journal_mode").fetchone()[0] == "wal"  # persistent in the file
        assert con.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"meta", "ops", "orgs", "org_fleets", "org_agent_prefixes", "hidden"} <= tables
    finally:
        con.close()
    db.apply(cfg, [_op(cfg, "add", org="A")])
    iso.run("db", "init", env=penv, check=0)  # a second init is a noop
    assert _q(cfg, "SELECT COUNT(*) FROM ops") == [(1,)]
    iso.run("db", "migrate", env=penv, check=0)  # migrate is the same noop on a current primary
    assert _q(cfg, "SELECT COUNT(*) FROM ops") == [(1,)]
    iso.run("db", "init", "--wipe", env=penv, check=0)  # only the flag wipes
    assert _q(cfg, "SELECT COUNT(*) FROM ops") == [(0,)]
    # not the primary: refused, naming the alias this host points at
    r = iso.run("db", "init", env=_on_env(iso), check=1)
    assert "not the DB primary" in r.stderr and PRIMARY_HOST in r.stderr
    assert not os.path.exists(db.primary_path(_lcfg(iso)))


def test_db_02_apply_runs_on_the_primary_only_and_pull_on_a_replica_only(iso):
    lcfg = _lcfg(iso)
    with pytest.raises(CctError, match=f"not the DB primary.*{PRIMARY_HOST}") as e:
        db.apply(lcfg, [])
    assert e.value.exit_code == 1
    pcfg = _seed(iso)
    with pytest.raises(CctError, match="IS the primary"):
        db.pull(pcfg)
    assert iso.run("db", "pull", env=_primary_env(iso), check=1).returncode == 1
    # snapshot / restore are primary-only too
    with pytest.raises(CctError, match="not the DB primary"):
        db.snapshot_bytes(lcfg)
    with pytest.raises(CctError, match="not the DB primary"):
        db.restore_from_file(lcfg, "/nonexistent")
    # apply / snapshot on a primary host that never ran init name the fix
    fresh_env = {**_primary_env(iso), "CCT_DB_DIR": os.path.join(iso.state_dir, "nodb")}
    fresh = Config.from_env(fresh_env)
    with pytest.raises(CctError, match="cct db init"):
        db.apply(fresh, [])
    with pytest.raises(CctError, match="cct db init"):
        db.snapshot_bytes(fresh)
    with pytest.raises(CctError, match="cct db init"):
        db.open_read(fresh)
    # the stream flags are mandatory, and refused before stdin is read or stdout written
    r = iso.run("db", "apply", env=_primary_env(iso), check=1)
    assert "pass --stdin" in r.stderr
    r = iso.run("db", "snapshot", env=_primary_env(iso), check=1)
    assert "pass --stdout" in r.stderr and r.stdout == ""


def test_db_03_add_fleet_noop_refused_and_move_fleet_is_one_row_in_one_org_always(iso):
    cfg = _seed(iso, A=["f1"], B=[])
    res = db.apply(cfg, [_op(cfg, "add-fleet", org="A", fleet="f1")])
    assert res[0]["outcome"] == "noop"
    res = db.apply(cfg, [_op(cfg, "add-fleet", org="B", fleet="f1")])
    assert res[0]["outcome"] == "refused"
    assert "in org 'A'" in res[0]["detail"] and "move-fleet f1 B" in res[0]["detail"]
    # move: one op, one ops row, one org_fleets row, in B
    before = _q(cfg, "SELECT COUNT(*) FROM ops")[0][0]
    res = db.apply(cfg, [_op(cfg, "move-fleet", org="B", fleet="f1")])
    assert res[0]["outcome"] == "applied"
    assert _q(cfg, "SELECT COUNT(*) FROM ops")[0][0] == before + 1
    assert _q(cfg, "SELECT org FROM org_fleets WHERE fleet='f1'") == [("B",)]
    # a reader on a concurrent mode=ro connection never sees zero or two rows mid-batch
    seen: set[int] = set()
    stop = threading.Event()

    def reader():
        con = sqlite3.connect(f"file:{db.primary_path(cfg)}?mode=ro", uri=True)
        try:
            while not stop.is_set():
                n = con.execute("SELECT COUNT(*) FROM org_fleets WHERE fleet='f1'").fetchone()[0]
                seen.add(n)
        finally:
            con.close()

    t = threading.Thread(target=reader)
    t.start()
    try:
        for i in range(60):
            db.apply(cfg, [_op(cfg, "move-fleet", org="AB"[i % 2], fleet="f1")])
    finally:
        stop.set()
        t.join()
    assert seen == {1}
    # move into the org it is in: noop; move an unknown fleet into an org: a plain insert
    assert db.apply(cfg, [_op(cfg, "move-fleet", org="B", fleet="f1")])[0]["outcome"] == "noop"
    res = db.apply(cfg, [_op(cfg, "move-fleet", org="A", fleet="new")])
    assert res[0]["outcome"] == "applied"
    assert _q(cfg, "SELECT org FROM org_fleets WHERE fleet='new'") == [("A",)]
    # remove-fleet: applied once, noop after
    assert db.apply(cfg, [_op(cfg, "remove-fleet", fleet="new")])[0]["outcome"] == "applied"
    assert db.apply(cfg, [_op(cfg, "remove-fleet", fleet="new")])[0]["outcome"] == "noop"


def _one(cfg, op, **args):
    return db.apply(cfg, [_op(cfg, op, **args)])[0]


def test_db_04_org_names_are_case_insensitive_and_keep_their_authored_spelling(iso):
    cfg = _seed(iso, AcmeOS=[])
    res = _one(cfg, "add", org="Acmeos")
    assert res["outcome"] == "refused" and "'AcmeOS' already exists" in res["detail"]
    assert _one(cfg, "add", org="AcmeOS")["outcome"] == "noop"
    assert _one(cfg, "add-fleet", org="acmeos", fleet="x")["outcome"] == "applied"
    assert _q(cfg, "SELECT org FROM org_fleets WHERE fleet='x'") == [("AcmeOS",)]
    # set-mission / rm / prefixes / hidden resolve the same way
    assert _one(cfg, "set-mission", org="ACMEOS", mission="m")["outcome"] == "applied"
    assert _one(cfg, "set-mission", org="ACMEOS", mission="m")["outcome"] == "noop"
    assert _q(cfg, "SELECT mission FROM orgs") == [("m",)]
    res = _one(cfg, "rm", org="acmeos")
    assert res["outcome"] == "refused" and "still has 1 fleet(s)" in res["detail"]
    _one(cfg, "remove-fleet", fleet="x")
    assert _one(cfg, "prefix-add", org="acmeos", prefix="gl-")["outcome"] == "applied"
    assert _one(cfg, "prefix-add", org="acmeos", prefix="gl-")["outcome"] == "noop"
    _one(cfg, "add", org="Other")
    res = _one(cfg, "prefix-add", org="Other", prefix="gl-")
    assert res["outcome"] == "refused" and "already names org 'AcmeOS'" in res["detail"]
    res = _one(cfg, "rm", org="acmeos")
    assert res["outcome"] == "refused" and "1 prefix(es)" in res["detail"]
    assert _one(cfg, "prefix-rm", prefix="gl-")["outcome"] == "applied"
    assert _one(cfg, "prefix-rm", prefix="gl-")["outcome"] == "noop"
    assert _one(cfg, "rm", org="acmeos")["outcome"] == "applied"
    assert _one(cfg, "rm", org="acmeos")["outcome"] == "refused"  # gone: no such org
    assert _one(cfg, "hide", kind="fleet", pattern="old*")["outcome"] == "applied"
    assert _one(cfg, "hide", kind="fleet", pattern="old*")["outcome"] == "noop"
    assert _one(cfg, "unhide", kind="fleet", pattern="old*")["outcome"] == "applied"
    assert _one(cfg, "unhide", kind="fleet", pattern="old*")["outcome"] == "noop"
    res = _one(cfg, "hide", kind="nope", pattern="x")
    assert res["outcome"] == "refused" and "fleet' or 'agent_prefix" in res["detail"]
    res = _one(cfg, "hide", kind="fleet", pattern="  ")
    assert res["outcome"] == "refused" and "non-empty string 'pattern'" in res["detail"]


def test_db_05_the_ddl_belt_refuses_on_its_own_without_the_validators(iso):
    cfg = _seed(iso, A=["f1"], B=[])
    con = sqlite3.connect(db.primary_path(cfg))
    try:
        con.execute("PRAGMA foreign_keys = ON")
        bad = [
            "INSERT INTO org_fleets(fleet, org, pos) VALUES ('f1', 'B', 0)",  # one fleet, 2 orgs
            "INSERT INTO org_fleets(fleet, org, pos) VALUES ('Fleet', 'B', 0)",  # uppercase
            "INSERT INTO org_fleets(fleet, org, pos) VALUES ('ok', 'Nope', 0)",  # no such org
            "INSERT INTO orgs(org, org_key, mission, pos) VALUES ('a:b', 'a:b', '', 9)",  # ':'
            "INSERT INTO orgs(org, org_key, mission, pos) VALUES ('a2', 'a', '', 9)",  # casefold
            "INSERT INTO hidden(kind, pattern, pos) VALUES ('agent_prefix', 'x*', 0)",  # glob
            "INSERT INTO hidden(kind, pattern, pos) VALUES ('fleet', 'a*b', 0)",  # inner star
            "DELETE FROM orgs WHERE org = 'A'",  # still has a fleet
            "INSERT INTO ops(op_id, store, op, args, writer, host, writer_t, applied_at, outcome)"
            " VALUES ('x', 's', 'o', '{}', 'w', 'h', 0, 0, 'maybe')",  # outcome vocabulary
        ]
        for sql in bad:
            with pytest.raises(sqlite3.IntegrityError):
                con.execute(sql)
        con.execute("INSERT INTO hidden(kind, pattern, pos) VALUES ('fleet', 'ab*', 0)")  # ok
    finally:
        con.close()
    rw = db._connect_rw(db.primary_path(cfg))
    assert rw.execute("PRAGMA foreign_keys").fetchone()[0] == 1  # the belt is ON for apply
    rw.close()
    # and the belt is reached THROUGH apply as a refusal, never a crash: an uppercase fleet
    res = _one(cfg, "add-fleet", org="A", fleet="Bad")
    assert res["outcome"] == "refused" and res["detail"].startswith("constraint:")


def test_db_06_an_op_id_is_applied_once_and_found_forever_after(iso):
    cfg = _seed(iso, A=[])
    op = _op(cfg, "add-fleet", org="A", fleet="f")
    first = db.apply(cfg, [op])[0]
    assert first == {"op_id": op["op_id"], "outcome": "applied", "seq": first["seq"]}
    again = db.apply(cfg, [op])[0]
    assert again == {
        "op_id": op["op_id"],
        "outcome": "found",
        "seq": first["seq"],
        "first_outcome": "applied",
    }
    assert _q(cfg, "SELECT COUNT(*) FROM ops WHERE op_id = ?", op["op_id"]) == [(1,)]
    assert _q(cfg, "SELECT COUNT(*) FROM org_fleets") == [(1,)]
    bad = _op(cfg, "add-fleet", org="Nope", fleet="g")
    r1 = db.apply(cfg, [bad])[0]
    assert r1["outcome"] == "refused"
    r2 = db.apply(cfg, [bad])[0]
    assert r2["outcome"] == "found" and r2["first_outcome"] == "refused"
    assert r2["seq"] == r1["seq"] and "no org 'Nope'" in r2["detail"]
    # the same op twice IN ONE batch: the second is found too
    op2 = _op(cfg, "add-fleet", org="A", fleet="h")
    res = db.apply(cfg, [op2, op2])
    assert [r["outcome"] for r in res[:-1]] == ["applied", "found"]


def test_db_07_refusals_are_recorded_and_atomic_rolls_the_whole_batch_back(iso):
    cfg = _seed(iso, A=[])
    good = _op(cfg, "add-fleet", org="A", fleet="f")
    bad = _op(cfg, "add-fleet", org="Nope", fleet="g")
    res = db.apply(cfg, [bad])
    assert res[0]["outcome"] == "refused"
    row = _q(
        cfg,
        "SELECT outcome, detail, writer, host, store, op FROM ops WHERE op_id = ?",
        bad["op_id"],
    )
    assert row[0][0] == "refused" and "no org 'Nope'" in row[0][1]
    assert row[0][2:] == ("tester@here", cfg.host_label, "orgs", "add-fleet")
    before = _q(cfg, "SELECT COUNT(*) FROM ops")[0][0]
    with pytest.raises(CctError, match="nothing applied") as e:
        db.apply(cfg, [good, _op(cfg, "add-fleet", org="Nope", fleet="h")], atomic=True)
    assert e.value.exit_code == 1
    assert _q(cfg, "SELECT COUNT(*) FROM ops")[0][0] == before  # neither the good nor the bad
    assert _q(cfg, "SELECT COUNT(*) FROM org_fleets") == [(0,)]
    # the same batch without --atomic: good applied, bad refused, both recorded
    res = db.apply(cfg, [good, _op(cfg, "add-fleet", org="Nope", fleet="h")])
    assert [r["outcome"] for r in res[:-1]] == ["applied", "refused"]
    assert res[-1]["trailer"] == 1 and res[-1]["seq"] == before + 2
    # apply_lines: the stdin face, and its refusal of a non-object line
    text = json.dumps(_op(cfg, "add", org="B")) + "\n\n"
    out = db.apply_lines(cfg, text, atomic=False, snapshot=True)
    lines = [json.loads(line) for line in out.splitlines()]
    assert lines[0]["outcome"] == "applied" and "snapshot_b64" in lines[-1]
    with pytest.raises(CctError, match="one JSON object per line"):
        db.apply_lines(cfg, "[1, 2]\n", atomic=False, snapshot=False)
    with pytest.raises(CctError, match="one JSON object per line"):
        db.apply_lines(cfg, "{not json\n", atomic=False, snapshot=False)


# ── DB-08 / DB-09: import ───────────────────────────────────────────────────────────────
def _expected_after_overlay(doc, assign):
    """The file with the dash's click-assignments applied: every live overlay fleet is one the
    file never listed (LIVE_FLEET_ROWS = 7 + 3), so an assignment is a plain append.
    """
    exp = json.loads(json.dumps({k: v for k, v in doc.items() if k != "_what"}))
    by = {o["org"]: o for o in exp["orgs"]}
    listed = {f for o in exp["orgs"] for f in o["fleets"]}
    for fleet, org in assign.items():
        assert fleet not in listed, fleet
        by[org]["fleets"].append(fleet)
    return exp


def test_db_07b_apply_builds_no_snapshot_it_could_never_inline(iso, monkeypatch):
    """A replica's registry/telemetry hop asks for an inline snapshot. A primary far past the
    inline cap used to build it (`VACUUM INTO` of the whole file, read back into memory) and
    then drop it: 263 MB written and 1.2 CPU-s per hop on the fleet primary."""
    cfg = _seed(iso, A=[])
    built = []
    real = db.snapshot_bytes
    monkeypatch.setattr(db, "snapshot_bytes", lambda c: (built.append(1), real(c))[1])

    def trailer(name):
        return db.apply(cfg, [_op(cfg, "add", org=name)], snapshot=True)[-1]

    # small primary: built, measured, inlined (the read-your-writes path, unchanged)
    t = trailer("B")
    body = base64.b64decode(t["snapshot_b64"])
    assert built == [1] and body.startswith(b"SQLite format 3") and len(body) == len(real(cfg))
    live = _q(
        cfg,
        "SELECT page_count * page_size FROM pragma_page_count(), pragma_page_size()",
    )[0][0]
    # within the probe factor but over the cap: built and measured as before, not inlined
    monkeypatch.setattr(db, "INLINE_SNAPSHOT_MAX", len(body) - 1)
    assert live <= db.INLINE_PROBE_FACTOR * db.INLINE_SNAPSHOT_MAX
    t = trailer("C")
    assert built == [1, 1] and "snapshot_b64" not in t and t["trailer"] == 1
    # far past the cap: NOT BUILT at all, and the trailer is the same snapshot-less one
    monkeypatch.setattr(db, "INLINE_SNAPSHOT_MAX", live // db.INLINE_PROBE_FACTOR - 1)
    t = trailer("D")
    assert built == [1, 1] and "snapshot_b64" not in t
    assert set(t) == {"trailer", "seq", "now", "user_version"}
    assert _q(cfg, "SELECT COUNT(*) FROM orgs WHERE org = 'D'") == [(1,)]  # the write stands
    # exactly AT the factor the snapshot is still built (the next write may add a page: retry)
    # free pages are left in the file so the next write REUSES one: page_count cannot move, which
    # makes "exactly at the factor" deterministic (no retry loop whose second turn never runs)
    pad = sqlite3.connect(db.primary_path(cfg))
    pad.execute("CREATE TABLE pad (b BLOB)")
    pad.execute("INSERT INTO pad VALUES (randomblob(65536))")
    pad.execute("DELETE FROM pad")
    pad.commit()
    pad.close()
    live = _q(cfg, "SELECT page_count * page_size FROM pragma_page_count(), pragma_page_size()")
    assert live[0][0] % db.INLINE_PROBE_FACTOR == 0
    monkeypatch.setattr(db, "INLINE_SNAPSHOT_MAX", live[0][0] // db.INLINE_PROBE_FACTOR)
    n = len(built)
    trailer("E")
    after = _q(cfg, "SELECT page_count * page_size FROM pragma_page_count(), pragma_page_size()")
    assert after == live and len(built) == n + 1
    # not asked for: never built, whatever the size
    monkeypatch.setattr(db, "INLINE_SNAPSHOT_MAX", 1 << 30)
    n = len(built)
    assert "snapshot_b64" not in db.apply(cfg, [_op(cfg, "add", org="F")])[-1]
    assert len(built) == n


def test_db_08_the_live_registry_round_trips_through_import_and_export(iso):
    penv = _primary_env(iso)
    cfg = _pcfg(iso)
    db.init(cfg)
    argv = ("org", "import", LIVE_ORGS, "--overlay", LIVE_ASSIGN)
    r = iso.run(*argv, "--dry-run", env=penv, check=0)
    ops = [line for line in r.stdout.splitlines() if line.startswith("  ")]
    assert len(ops) == LIVE_OPS and f"{LIVE_OPS} op(s), nothing written" in r.stderr
    assert sum(1 for line in ops if line.startswith("  move-fleet")) == 3
    assert _q(cfg, "SELECT COUNT(*) FROM ops") == [(0,)]
    r = iso.run(*argv, env=penv, check=0)
    assert f"{LIVE_OPS} applied, 0 already so" in r.stderr
    assert _q(cfg, "SELECT COUNT(*) FROM orgs") == [(4,)]
    assert _q(cfg, "SELECT COUNT(*) FROM org_fleets") == [(LIVE_FLEET_ROWS,)]
    assign = json.loads(_read(LIVE_ASSIGN))["assign"]
    exp = _expected_after_overlay(json.loads(_read(LIVE_ORGS)), assign)
    r = iso.run("org", "export", env=penv, check=0)
    got = json.loads(r.stdout)
    assert got["_what"] == db.MIRROR_WHAT
    got.pop("_what")
    assert json.dumps(got, indent=2) == json.dumps(exp, indent=2)  # byte-equal modulo `_what`
    assert json.loads(_read(orgs.path(cfg)))["orgs"] == got["orgs"]  # the primary's own mirror
    # a second import of the same file + overlay is a no-op
    r = iso.run(*argv, env=penv, check=0)
    assert "nothing to do" in r.stderr
    # export --out writes the file; ls --json and show agree with it
    out = os.path.join(iso.state_dir, "export.json")
    iso.run("org", "export", "--out", out, env=penv, check=0)
    assert json.loads(_read(out))["orgs"] == got["orgs"]
    r = iso.run("org", "show", "org-b", "--json", env=penv, check=0)
    shown = json.loads(r.stdout)
    assert shown["org"] == "org-b" and "x-two" in shown["fleets"]
    r = iso.run("org", "ls", env=penv, check=0)
    assert "org-c" in r.stdout and "x-three" in r.stdout
    assert f"read from the primary at seq {LIVE_OPS}" in r.stderr


def test_db_09_import_dry_run_warns_and_writes_nothing_and_replace_is_opt_in(iso):
    penv = _primary_env(iso)
    cfg = _seed(iso, Old=["keep"], Gone=["x"])
    doc = {
        "v": 1,
        "orgs": [
            {"org": "Old", "mission": "new mission", "fleets": ["keep", "lib-native-contrib"]},
            {
                "org": "New",
                "mission": "",
                "fleets": ["lib-nativ-contrib"],
                "agent_prefixes": ["n-"],
            },
        ],
        "hidden": {"fleets": ["h*"], "agent_prefixes": ["hp"]},
    }
    f = os.path.join(iso.state_dir, "doc.json")
    _dump(f, doc)
    ov = os.path.join(iso.state_dir, "ov.json")
    _dump(ov, {"v": 1, "assign": {"x": "Nowhere", "keep": "@orgless", "ghost": "@orgless"}})
    before = _q(cfg, "SELECT COUNT(*) FROM ops")[0][0]
    r = iso.run("org", "import", f, "--overlay", ov, "--dry-run", env=penv, check=0)
    assert "near-duplicate fleets 'lib-nativ-contrib' and 'lib-native-contrib'" in r.stderr
    assert "overlay: 'x' -> unknown org 'Nowhere'" in r.stderr
    assert _q(cfg, "SELECT COUNT(*) FROM ops")[0][0] == before  # nothing written
    assert r.stdout.count("  remove-fleet") == 1  # keep goes; ghost is nowhere -> nothing
    assert "  set-mission" in r.stdout and "  rm " not in r.stdout
    # default import: merge; Gone (omitted by the file) stays
    iso.run("org", "import", f, "--overlay", ov, env=penv, check=0)
    assert _q(cfg, "SELECT org FROM orgs ORDER BY org") == [("Gone",), ("New",), ("Old",)]
    assert _q(cfg, "SELECT mission FROM orgs WHERE org='Old'") == [("new mission",)]
    assert _q(cfg, "SELECT fleet FROM org_fleets WHERE org='Old'") == [("lib-native-contrib",)]
    hidden = _q(cfg, "SELECT kind, pattern FROM hidden ORDER BY kind")
    assert hidden == [("agent_prefix", "hp"), ("fleet", "h*")]
    # --replace: what the file omits goes (Gone's fleet, then Gone; a prefix and a hidden row too)
    db.apply(cfg, [_op(cfg, "prefix-add", org="Gone", prefix="g-")])
    r = iso.run("org", "show", "gone", env=penv, check=0)
    assert r.stdout == "Gone: Gone mission\n  fleets: x\n  agent prefixes: g-\n"
    db.apply(cfg, [_op(cfg, "hide", kind="fleet", pattern="zz")])
    iso.run("org", "import", f, "--replace", env=penv, check=0)
    assert _q(cfg, "SELECT org FROM orgs ORDER BY org") == [("New",), ("Old",)]
    assert _q(cfg, "SELECT COUNT(*) FROM org_agent_prefixes WHERE prefix='g-'") == [(0,)]
    assert _q(cfg, "SELECT COUNT(*) FROM hidden WHERE pattern='zz'") == [(0,)]
    # a prefix moving between orgs is rm + add; a malformed document is refused
    doc["orgs"][0]["agent_prefixes"] = ["n-"]
    doc["orgs"][1]["agent_prefixes"] = []
    _dump(f, doc)
    r = iso.run("org", "import", f, "--dry-run", env=penv, check=0)
    assert "  prefix-rm" in r.stdout and "  prefix-add" in r.stdout
    # entries that are not non-empty strings are skipped; a fleet the file lists under another
    # org than the one it is in moves there (the dash's rule: the FIRST org naming it wins)
    doc["orgs"][0]["fleets"] = ["lib-native-contrib"]  # Old no longer names keep...
    doc["orgs"][1]["fleets"] = ["lib-nativ-contrib", "", 7, "keep"]  # ...New does: a move
    doc["orgs"][1]["agent_prefixes"] = ["", 3]
    _dump(f, doc)
    r = iso.run("org", "import", f, "--dry-run", env=penv, check=0)
    planned = [ln.strip() for ln in r.stdout.splitlines() if ln.startswith("  ")]
    assert 'move-fleet {"fleet": "keep", "org": "New"}' in planned
    assert not [p for p in planned if '""' in p or ": 7" in p or ": 3" in p]
    _dump(f, {"v": 2})
    assert "not a v1 orgs document" in iso.run("org", "import", f, env=penv, check=1).stderr
    _dump(f, {"v": 1, "orgs": [{"org": ""}]})
    assert "malformed org entry" in iso.run("org", "import", f, env=penv, check=1).stderr
    _dump(ov, {"v": 1})
    r = iso.run("org", "import", LIVE_ORGS, "--overlay", ov, env=penv, check=1)
    assert "not a dash assignment file" in r.stderr
    r = iso.run("org", "import", "/nonexistent.json", env=penv, check=1)
    assert "cannot read" in r.stderr
    assert "wrong arguments" in iso.run("org", "import", env=penv, check=1).stderr
    # an import that the primary refuses as a whole: atomic, nothing applied
    _dump(f, {"v": 1, "orgs": [{"org": "Up", "fleets": ["BadFleet"]}]})
    before = _q(cfg, "SELECT COUNT(*) FROM ops")[0][0]
    r = iso.run("org", "import", f, env=penv, check=1)
    assert "nothing applied" in r.stderr and _q(cfg, "SELECT COUNT(*) FROM ops")[0][0] == before


# ── DB-10 .. DB-14: reads, bootstrap, pull ──────────────────────────────────────────────
def test_db_10_reads_never_touch_the_network_and_say_their_age(iso):
    ssh = _fake_ssh(iso)
    pcfg = _seed(iso, A=["f"])
    _replica_from(iso, pcfg, CCT_SSH=ssh)
    env = _on_env(iso, ssh)
    r = iso.run("org", "ls", env=env, check=0)
    assert r.stdout == "A  — A mission\n  fleets: f\n" and _hops(iso) == []
    assert "read from the replica at seq" in r.stderr and "note" not in r.stderr
    meta = db.replica_meta(_lcfg(iso))
    stale = {**env, "CCT_TEST_DB_NOW": str(meta["pulled_at"] + 1000)}
    r = iso.run("org", "ls", "--json", env=stale, check=0)
    assert _hops(iso) == []  # still no network
    assert "note — this replica is 16m40s old" in r.stderr and "cct db pull" in r.stderr
    j = json.loads(r.stdout)
    assert j["read"]["role"] == "replica" and 999 < j["read"]["replica_age_s"] < 1001
    assert j["read"]["seq"] == meta["seq"] and j["orgs"][0]["org"] == "A"
    r = iso.run("org", "show", "a", env=stale, check=0)
    assert "A: A mission" in r.stdout and "note" in r.stderr
    assert "no org 'zz'" in iso.run("org", "show", "zz", env=env, check=1).stderr
    # a bigger TTL silences the note
    r = iso.run("org", "ls", env={**stale, "CCT_DB_TTL": "100000"}, check=0)
    assert "note" not in r.stderr
    # OFF on this same host reads the FILE, which is the mirror the replica exported (DB-15)
    doc, facts = orgs.registry_doc(iso.cfg)
    assert [o["org"] for o in doc["orgs"]] == ["A"] and doc["_what"] == db.MIRROR_WHAT
    assert facts == {"role": "file", "seq": None, "replica_age_s": None}


def test_db_11_bootstrap_pulls_exactly_once_or_refuses_naming_pull(iso):
    pcfg = _seed(iso, A=["f"])
    dead = _fake_ssh(iso, dead=(PRIMARY_HOST,))
    r = iso.run("org", "ls", env=_on_env(iso, dead), check=3)
    assert "served no snapshot" in r.stderr and "cct db pull" in r.stderr
    assert PRIMARY_HOST in r.stderr
    assert len(_hops(iso)) == 1 and not os.path.exists(db.replica_path(_lcfg(iso)))
    # a primary that does not answer within the bootstrap's 3 s: said, with the knob's name absent
    slow = _fake_ssh(iso, hang=6.0)
    t0 = time.monotonic()
    r = iso.run("org", "ls", env=_on_env(iso, slow), check=3)
    assert time.monotonic() - t0 < 5.5
    assert "no replica yet and the primary" in r.stderr and "did not answer within 3s" in r.stderr
    # an explicit pull honours CCT_DB_DEADLINE and names it
    r = iso.run("db", "pull", env=_on_env(iso, slow, CCT_DB_DEADLINE="1"), check=3)
    assert "within 1s (CCT_DB_DEADLINE)" in r.stderr
    ssh = _fake_ssh(iso)  # the primary answers now
    n = len(_hops(iso))
    r = iso.run("org", "ls", env=_on_env(iso, ssh), check=0)
    assert "A" in r.stdout
    hops = _hops(iso)[n:]
    assert len(hops) == 1 and hops[0]["cmd"] == "cct db snapshot --stdout --gzip"
    assert os.path.isfile(db.replica_path(_lcfg(iso)))
    iso.run("org", "ls", env=_on_env(iso, ssh), check=0)
    assert len(_hops(iso)) == n + 1  # the second read pulled nothing
    r = iso.run("db", "pull", env=_on_env(iso, ssh, CCT_DB_DEADLINE="0"), check=0)  # 0: unbounded
    assert "replica at seq" in r.stderr
    # a primary host that answers but has no primary: rc 3 naming init; nothing installed
    lcfg = _lcfg(iso)
    os.remove(db.replica_path(lcfg))
    os.remove(os.path.join(lcfg.db_dir, "replica.meta.json"))
    os.rename(db.primary_path(pcfg), db.primary_path(pcfg) + ".away")
    r = iso.run("org", "ls", env=_on_env(iso, ssh), check=3)
    assert "served no snapshot" in r.stderr and "cct db init" in r.stderr
    assert not os.path.exists(db.replica_path(lcfg))


def test_db_12_a_bad_snapshot_never_replaces_the_replica(iso):
    pcfg = _seed(iso, A=["f"])
    lcfg, meta = _replica_from(iso, pcfg)
    rp = db.replica_path(lcfg)
    ino, sha = os.stat(rp).st_ino, _sha(rp)
    body = db.snapshot_bytes(pcfg)
    hdr = db.snapshot_header(pcfg, body)
    with pytest.raises(CctError, match=r"sha256 mismatch.*keeping the current replica"):
        db.install_replica(lcfg, body[:-1] + bytes([body[-1] ^ 1]), hdr)
    with pytest.raises(CctError, match=r"bytes, header says.*keeping the current replica"):
        db.install_replica(lcfg, body + b"x", hdr)

    def with_sha(b):
        return dict(hdr, sha256=hashlib.sha256(b).hexdigest(), bytes=len(b))

    garbage = b"not a database at all" * 100
    with pytest.raises(CctError, match=r"not a readable database.*keeping the current replica"):
        db.install_replica(lcfg, garbage, with_sha(garbage))
    # a REAL database that fails quick_check: the header claims 5 freelist pages, there are none
    broken = bytearray(body)
    broken[36:40] = (5).to_bytes(4, "big")
    with pytest.raises(
        CctError, match=r"(?i)fails quick_check.*freelist.*keeping the current replica"
    ):
        db.install_replica(lcfg, bytes(broken), with_sha(bytes(broken)))
    assert os.stat(rp).st_ino == ino and _sha(rp) == sha and db.replica_meta(lcfg) == meta
    assert not [f for f in os.listdir(lcfg.db_dir) if f.startswith(".pull.")]  # no debris
    # a newer schema is forward-refused, not installed; and never read once on disk
    con = sqlite3.connect(db.primary_path(pcfg))
    con.execute(f"PRAGMA user_version = {db.SCHEMA_VERSION + 1}")
    con.close()
    nb = db.snapshot_bytes(pcfg)
    newer = (
        f"schema {db.SCHEMA_VERSION + 1}, but this cct understands only up to schema "
        f"{db.SCHEMA_VERSION}"
    )
    with pytest.raises(CctError, match=f"replica is {newer}"):
        db.install_replica(lcfg, nb, db.snapshot_header(pcfg, nb))
    assert _sha(rp) == sha
    with pytest.raises(CctError, match=f"primary is {newer}"):
        db.apply(pcfg, [])
    with pytest.raises(CctError, match=f"primary is {newer}"):
        db.init(pcfg)
    con = sqlite3.connect(rp)
    con.execute(f"PRAGMA user_version = {db.SCHEMA_VERSION + 1}")
    con.close()
    with pytest.raises(CctError, match=f"replica is {newer}"):
        db.open_read(lcfg)
    # the CLI pull with an unreadable header
    garbage_ssh = _fake_ssh(iso, garbage=True)
    r = iso.run("db", "pull", env=_on_env(iso, garbage_ssh), check=3)
    assert "unreadable snapshot header — keeping the current replica" in r.stderr
    assert os.stat(rp).st_ino == ino


def _alert_rows(cfg, status):
    rows = [json.loads(x) for x in open(cfg.bus).read().splitlines() if x.strip()]
    return [r for r in rows if r.get("status") == status]


def test_db_13g_an_ordinary_write_never_migrates_an_old_schema(iso):
    """D3: only `cct db init` moves the primary's schema; a write on an old one fails loudly."""
    env = {**_primary_env(iso), "CCT_ALERT_TARGET": "ops-agent", "CCT_TEST_DB_NOW": "1000000"}
    cfg = Config.from_env(env)
    db.init(cfg)
    con = sqlite3.connect(db.primary_path(cfg))
    con.execute(f"PRAGMA user_version = {db.SCHEMA_VERSION - 1}")
    con.commit()
    con.close()
    with pytest.raises(CctError, match="run `cct db init`") as e:
        db.apply(cfg, [_op(cfg, "add", org="A")])
    assert e.value.exit_code != 0 and f"schema {db.SCHEMA_VERSION - 1}" in str(e.value)
    con = sqlite3.connect(db.primary_path(cfg))
    assert con.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION - 1
    assert con.execute("SELECT count(*) FROM ops").fetchone()[0] == 0  # nothing was written
    con.close()
    rows = _alert_rows(cfg, "schema-old")
    assert len(rows) == 1 and "run `cct db init` on the primary" in rows[0]["text"]
    with pytest.raises(
        CctError, match="the primary is schema"
    ):  # a second failure within the hour does not alert again
        db.apply(cfg, [_op(cfg, "add", org="A")])
    assert len(_alert_rows(cfg, "schema-old")) == 1
    quiet = Config.from_env({**env, "CCT_ALERT_TARGET": "human", "CCT_TEST_DB_NOW": "9000000"})
    with pytest.raises(
        CctError, match="the primary is schema"
    ):  # no operator target: silent, still fails
        db.apply(quiet, [_op(quiet, "add", org="A")])
    assert len(_alert_rows(cfg, "schema-old")) == 1
    later = Config.from_env({**env, "CCT_TEST_DB_NOW": "1003700"})  # an hour later: alerts again
    with pytest.raises(CctError, match="the primary is schema"):
        db.apply(later, [_op(later, "add", org="A")])
    assert len(_alert_rows(cfg, "schema-old")) == 2
    db.init(cfg)  # the operator moves it
    assert db.apply(cfg, [_op(cfg, "add", org="A")])[0]["outcome"] == "applied"


def test_db_13_a_seq_that_goes_backwards_is_refused_unless_accepted(iso):
    pcfg = _seed(iso, A=["f"])
    for i in range(5):
        db.apply(pcfg, [_op(pcfg, "add-fleet", org="A", fleet=f"g{i}")])
    lcfg, meta = _replica_from(iso, pcfg)
    have = meta["seq"]
    assert have == 7
    older = db.snapshot_bytes(pcfg)
    hdr = dict(db.snapshot_header(pcfg, older), seq=3)  # a primary restored from an older copy
    back = re.escape(f"seq went BACKWARDS (this replica holds {have}, the primary offers 3)")
    with pytest.raises(CctError, match=back) as e:
        db.install_replica(lcfg, older, hdr)
    assert e.value.exit_code == 3 and db.replica_meta(lcfg)["seq"] == have
    out = io.StringIO()
    m = db.install_replica(lcfg, older, hdr, accept_rewind=True, out=out)
    assert m["seq"] == 3
    assert f"took an OLDER primary state knowingly (seq {have} -> 3)" in out.getvalue()
    # the CLI flag reaches it: the primary loses rows, the replica remembers a higher seq
    ssh = _fake_ssh(iso)
    con = sqlite3.connect(db.primary_path(pcfg))
    con.execute("DELETE FROM ops WHERE seq > 2")
    con.commit()
    con.close()
    mp = os.path.join(lcfg.db_dir, "replica.meta.json")
    _dump(mp, dict(json.loads(_read(mp)), seq=have))
    r = iso.run("db", "pull", env=_on_env(iso, ssh), check=3)
    assert "BACKWARDS" in r.stderr and "--accept-rewind" in r.stderr
    r = iso.run("db", "pull", "--accept-rewind", env=_on_env(iso, ssh), check=0)
    assert "replica at seq 2" in r.stderr and db.replica_meta(lcfg)["seq"] == 2
    # restore --from-replica on the primary: moved aside, WAL re-enabled, seq from the file
    penv = _primary_env(iso)
    r = _run_trusted(
        iso, "db", "restore", "--from-replica", db.replica_path(lcfg), env=penv, check=0
    )
    assert "primary replaced" in r.stderr and "previous moved to" in r.stderr
    con = sqlite3.connect(f"file:{db.primary_path(pcfg)}?mode=ro", uri=True)
    assert con.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert con.execute("SELECT MAX(seq) FROM ops").fetchone()[0] == 2
    con.close()
    assert [f for f in os.listdir(pcfg.db_dir) if ".pre-restore." in f]
    r = _run_trusted(iso, "db", "restore", "--from-replica", "/nope", env=penv, check=1)
    assert "no such file" in r.stderr
    assert "exactly one of" in _run_trusted(iso, "db", "restore", env=penv, check=1).stderr
    junk = os.path.join(iso.state_dir, "junk.sqlite")
    with open(junk, "wb") as fh:
        fh.write(b"junk" * 1000)
    r = _run_trusted(iso, "db", "restore", "--from-replica", junk, env=penv, check=3)
    assert "the live primary is untouched" in r.stderr
    assert _q(pcfg, "SELECT MAX(seq) FROM ops") == [(2,)]
    assert not [f for f in os.listdir(pcfg.db_dir) if f.startswith(".restore.")]


def test_db_13b_restore_from_litestream_runs_the_tool_and_installs_its_output(iso):
    pcfg = _seed(iso, A=["f"])
    penv = _primary_env(iso)
    src = os.path.join(iso.state_dir, "ls-restore.sqlite")
    with open(src, "wb") as fh:
        fh.write(db.snapshot_bytes(pcfg))
    bindir = os.path.join(iso.state_dir, "lsbin")
    os.makedirs(bindir)
    fake = os.path.join(bindir, "litestream")
    with open(fake, "w", encoding="utf-8") as fh:
        fh.write(
            "#!/bin/sh\n"
            f'echo "$@" > {iso.state_dir}/ls-argv\n'
            'out=""; ts=""\n'
            'while [ $# -gt 0 ]; do [ "$1" = -o ] && out=$2; '
            '[ "$1" = -timestamp ] && ts=$2; shift; done\n'
            'case "$ts" in FAIL) echo boom >&2; exit 1;; JUNK) echo junk > "$out"; exit 0;; esac\n'
            f'cp {src} "$out"\n'
        )
    os.chmod(fake, 0o755)
    env = {**penv, "PATH": bindir + os.pathsep + penv["PATH"]}
    db.apply(pcfg, [_op(pcfg, "add-fleet", org="A", fleet="later")])
    r = _run_trusted(iso,
        "db", "restore", "--from-litestream", "--timestamp", "2026-01-01T00:00:00Z",
        "--config", "/c.yml", env=env, check=0,
    )  # fmt: skip
    assert "primary replaced (previous moved to" in r.stderr
    assert [x for x in os.listdir(pcfg.db_dir) if ".pre-restore." in x]  # the old primary is kept
    argv = _read(os.path.join(iso.state_dir, "ls-argv")).split()
    assert argv[:2] == ["restore", "-o"] and argv[-1] == db.primary_path(pcfg)
    assert argv[3:7] == ["-config", "/c.yml", "-timestamp", "2026-01-01T00:00:00Z"]
    assert _q(pcfg, "SELECT COUNT(*) FROM org_fleets") == [(1,)]  # `later` is gone: older copy
    r = _run_trusted(
        iso, "db", "restore", "--from-litestream", "--timestamp", "FAIL", env=env, check=3
    )
    assert "litestream restore failed (rc 1): boom" in r.stderr
    # the tool "succeeds" with junk: refused, the live primary untouched, no temp file left
    r = _run_trusted(
        iso, "db", "restore", "--from-litestream", "--timestamp", "JUNK", env=env, check=3
    )
    assert "not a readable database" in r.stderr and "the live primary is untouched" in r.stderr
    assert _q(pcfg, "SELECT COUNT(*) FROM org_fleets") == [(1,)]
    assert not [x for x in os.listdir(pcfg.db_dir) if x.startswith(".restore.")]
    # a host with no primary yet: the file simply becomes it (nothing to move aside)
    fresh = {**penv, "CCT_DIR": os.path.join(iso.state_dir, "fresh", "cct")}
    os.makedirs(fresh["CCT_DIR"])
    r = _run_trusted(iso, "db", "restore", "--from-replica", src, env=fresh, check=0)
    assert "primary replaced;" in r.stderr and "previous moved" not in r.stderr
    assert _q(Config.from_env(fresh), "SELECT COUNT(*) FROM org_fleets") == [(1,)]
    # no litestream on PATH at all (a PATH with only the interpreter cct itself needs)
    nols = os.path.join(iso.state_dir, "nols")
    os.makedirs(nols)
    os.symlink(sys.executable, os.path.join(nols, "python3"))
    r = _run_trusted(iso, "db", "restore", "--from-litestream", env={**penv, "PATH": nols}, check=3)
    assert "cannot run litestream" in r.stderr
    assert not [f for f in os.listdir(pcfg.db_dir) if f.startswith(".restore.")]


def test_db_14_readers_are_immutable_and_only_db_py_opens_sqlite_writable(iso):
    pcfg = _seed(iso, A=["f"])
    lcfg, _ = _replica_from(iso, pcfg)
    rp = db.replica_path(lcfg)
    con = db.open_read(lcfg)
    assert con.execute("SELECT COUNT(*) FROM org_fleets").fetchone()[0] == 1
    with pytest.raises(sqlite3.OperationalError):  # mode=ro: no writes through a reader
        con.execute("INSERT INTO orgs(org, org_key, pos) VALUES ('x', 'x', 9)")
    ino = os.stat(rp).st_ino
    db.apply(pcfg, [_op(pcfg, "add-fleet", org="A", fleet="g")])
    _replica_from(iso, pcfg)
    assert os.stat(rp).st_ino != ino  # replaced, never rewritten in place
    assert con.execute("SELECT COUNT(*) FROM org_fleets").fetchone()[0] == 1  # old inode, intact
    con.close()
    fresh = db.open_read(lcfg)
    assert fresh.execute("SELECT COUNT(*) FROM org_fleets").fetchone()[0] == 2
    fresh.close()
    # immutable=1: the reader takes NO lock, so even an EXCLUSIVE holder cannot stall it
    holder = sqlite3.connect(rp)
    holder.execute("BEGIN EXCLUSIVE")
    try:
        t0 = time.monotonic()
        ro = db.open_read(lcfg)
        assert ro.execute("SELECT COUNT(*) FROM org_fleets").fetchone()[0] == 2
        ro.close()
        assert time.monotonic() - t0 < 2.0
    finally:
        holder.rollback()
        holder.close()
    # the primary host reads its primary ro, age 0; no replica age there
    pcon = db.open_read(pcfg)
    assert db.read_facts(pcfg, pcon)["replica_age_s"] == 0.0 and db.replica_age(pcfg) is None
    pcon.close()
    # AST: every sqlite3.connect outside db.py is a `mode=ro` URI; db.py has ONE writable open
    writable = []
    for name in sorted(n for n in os.listdir(os.path.join(REPO, "cct")) if n.endswith(".py")):
        tree = ast.parse(_read(os.path.join(REPO, "cct", name)))
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
                continue
            if node.func.attr != "connect" or getattr(node.func.value, "id", "") != "sqlite3":
                continue
            src = ast.unparse(node.args[0])  # every connect in cct/ names its target
            if "mode=ro" not in src and ":memory:" not in src:
                writable.append(name)
    assert writable == ["db.py"]


# ── DB-15 .. DB-18: the mirror, the switch ──────────────────────────────────────────────
def test_db_15_the_mirror_is_the_orgs_contract_and_the_dash_reads_it(iso):
    pcfg = _seed(iso, **{"Web-App": ["web-app", "web-app-physical"]})
    db.apply(pcfg, [_op(pcfg, "prefix-add", org="Web-App", prefix="tf-")])
    db.apply(pcfg, [_op(pcfg, "hide", kind="fleet", pattern="retired*")])
    lcfg, meta = _replica_from(iso, pcfg)
    mirror = orgs.path(lcfg)
    text = _read(mirror)
    doc = json.loads(text)
    chk = _contract_check()
    chk.check(doc, "orgs")
    assert list(doc) == ["v", "_what", "orgs", "hidden"]
    assert list(doc["orgs"][0]) == ["org", "mission", "fleets", "agent_prefixes"]
    assert meta["mirrors"]["orgs.json"] == hashlib.sha256(text.encode()).hexdigest()
    assert text == json.dumps(doc, indent=2)  # the frozen write_json_atomic indent=2 bytes
    # the dash's own loader, on the export, sees what `cct org ls --json` says
    code = "import json, app; print(json.dumps(app.load_orgs()))"
    r = subprocess.run(
        [sys.executable, "-c", code],
        cwd=os.path.join(REPO, "dash"),
        env={**iso.env, "CCT_DASH_ORGS": mirror},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert r.returncode == 0, r.stderr
    rows = json.loads(r.stdout)
    assert [(o["org"], o["fleets"], o["agent_prefixes"]) for o in rows] == [
        ("Web-App", ["web-app", "web-app-physical"], ["tf-"])
    ]
    # the op line is a contract too: the fixture and a live op both validate
    chk.check(chk.load_fixture("db-op"), "db-op")
    chk.check(_op(pcfg, "add-fleet", org="A", fleet="f"), "db-op")
    with pytest.raises(AssertionError):
        chk.check(dict(_op(pcfg, "add", org="A"), op_id="short"), "db-op")


def test_db_16_a_hand_edited_mirror_is_never_overwritten_until_adopted_or_forced(iso):
    ssh = _fake_ssh(iso)
    pcfg = _seed(iso, A=["f"])
    lcfg, _ = _replica_from(iso, pcfg, CCT_SSH=ssh)
    env = _on_env(iso, ssh)
    mirror = orgs.path(lcfg)
    db.apply(pcfg, [_op(pcfg, "add-fleet", org="A", fleet="g")])
    r = iso.run("db", "pull", env=env, check=0)  # our own last export is not a hand edit
    assert "NOT overwritten" not in r.stderr and not os.path.exists(mirror + ".db-export")
    assert json.loads(_read(mirror))["orgs"][0]["fleets"] == ["f", "g"]
    doc = json.loads(_read(mirror))
    doc["orgs"].append({"org": "Hand", "mission": "typed in", "fleets": ["hand-fleet"]})
    _dump(mirror, doc)
    edited = _sha(mirror)
    r = iso.run("db", "pull", env=env, check=0)
    assert "edited by hand since the last export — NOT overwritten" in r.stderr
    assert _sha(mirror) == edited and os.path.isfile(mirror + ".db-export")
    assert [o["org"] for o in json.loads(_read(mirror + ".db-export"))["orgs"]] == ["A"]
    assert [(b["to"], b["status"]) for b in _bus(iso, "db")] == [
        ("cct-architect", "mirror-diverged")
    ]
    assert "MIRROR DIVERGED" in iso.run("db", "status", env=env, check=0).stdout
    st = json.loads(iso.run("db", "status", "--json", env=env, check=0).stdout)
    assert st["mirror_diverged"] is True
    # adopt: import the edited mirror -> the primary gains Hand -> the next export matches it
    r = iso.run("org", "import", mirror, env=env, check=0)
    assert "2 applied" in r.stderr
    assert _q(pcfg, "SELECT org FROM org_fleets WHERE fleet='hand-fleet'") == [("Hand",)]
    r = iso.run("db", "pull", env=env, check=0)
    assert "NOT overwritten" not in r.stderr and not os.path.exists(mirror + ".db-export")
    assert [o["org"] for o in json.loads(_read(mirror))["orgs"]] == ["A", "Hand"]
    st = json.loads(iso.run("db", "status", "--json", env=env, check=0).stdout)
    assert st["mirror_diverged"] is False
    # a hand edit that changes nothing semantically (re-indented) is adopted quietly
    doc = json.loads(_read(mirror))
    _dump(mirror, doc, indent=4)
    r = iso.run("db", "pull", env=env, check=0)
    assert "NOT overwritten" not in r.stderr
    assert _read(mirror) == json.dumps(doc, indent=2)
    # discard: --force-mirror overwrites a real edit
    doc["orgs"][0]["mission"] = "changed by hand"
    _dump(mirror, doc)
    r = iso.run("db", "pull", "--force-mirror", env=env, check=0)
    assert json.loads(_read(mirror))["orgs"][0]["mission"] == "A mission"
    # an unreadable mirror counts as diverged (never overwritten), a missing one as not
    with open(mirror, "w", encoding="utf-8") as fh:
        fh.write("{ not json")
    assert db.mirror_diverged(lcfg) is True
    os.remove(mirror)
    assert db.mirror_diverged(lcfg) is False
    assert db.export_orgs(lcfg, db.replica_meta(lcfg)) == "written"
    assert os.path.isfile(mirror)
    assert db.export_orgs(lcfg, db.replica_meta(lcfg)) == "unchanged"
    # a mirror that is not even an object is a hand edit too: judged, never crashed on
    _dump(mirror, [1, 2])
    assert db.mirror_diverged(lcfg) is True


def test_db_17_off_is_byte_identical_to_the_file_store_and_db_verbs_refuse(iso):
    r = iso.run("org", "add-fleet", "Team", "unit-fleet", check=0)
    assert r.stdout == "cct org: unit-fleet added to Team\n"
    want = {"v": 1, "orgs": [{"org": "Team", "mission": "", "fleets": ["unit-fleet"]}]}
    assert _read(orgs.path(iso.cfg)) == json.dumps(want, indent=2)
    assert "already in Team" in iso.run("org", "add-fleet", "Team", "unit-fleet", check=0).stdout
    assert not os.path.exists(iso.cfg.db_dir) and not os.path.exists(iso.cfg.db_queue_dir)
    r = iso.run("org", "add-fleet", "Team", "x", "--queue", check=1)  # a DB-only flag under OFF
    assert "usage: cct org add-fleet <org> <fleet>" in r.stderr
    assert iso.run("org", "add-fleet", "Team", check=1).returncode == 1
    for argv in (
        ["db", "status"],
        ["db", "pull"],
        ["db", "drain"],
        ["org", "move-fleet", "a", "B"],
    ):
        r = iso.run(*argv, check=1)
        assert "CCT_DB is off" in r.stderr and "CCT_DB=on" in r.stderr, argv
    # reads work on the file under OFF
    j = json.loads(iso.run("org", "ls", "--json", check=0).stdout)
    assert j["orgs"][0]["fleets"] == ["unit-fleet"] and j["read"]["role"] == "file"
    assert "Team" in iso.run("org", "show", "team", check=0).stdout
    assert json.loads(iso.run("org", "export", check=0).stdout)["orgs"][0]["org"] == "Team"
    r = iso.run("org", "ls", check=0)  # the text form reads the file: no read note on stderr
    assert r.stdout == "Team\n  fleets: unit-fleet\n" and r.stderr == ""
    # `org add` is a file write under OFF since #70; only --queue still needs the DB
    r = iso.run("org", "add", "X", "--mission", "m", check=0)
    assert r.stdout == "cct org: X created\n"
    assert "already exists" in iso.run("org", "add", "x", check=0).stdout  # case-insensitive
    r = iso.run("org", "add", "Y", "--queue", check=1)
    assert "--queue needs the DB" in r.stderr
    assert not os.path.exists(iso.cfg.db_dir) and not os.path.exists(iso.cfg.db_queue_dir)
    doc = json.loads(_read(orgs.path(iso.cfg)))
    assert {o["org"]: o["mission"] for o in doc["orgs"]} == {"Team": "", "X": "m"}
    # --create-org under OFF is accepted and changes nothing (orgs auto-create anyway)
    r = iso.run("org", "add-fleet", "New", "nf", "--create-org", check=0)
    assert "added to New" in r.stdout
    # unknown subverbs / usage
    assert "unknown subcommand" in iso.run("org", "bogus", env=_on_env(iso), check=1).stderr
    assert "usage: cct org" in iso.run("org", check=1).stderr
    assert "usage: cct db" in iso.run("db", check=1).stderr
    assert "unknown subcommand" in iso.run("db", "bogus", env=_on_env(iso), check=1).stderr
    r = iso.run("db", "pull", "junk", env=_on_env(iso), check=1)
    assert "cct db pull: unexpected junk" in r.stderr
    r = iso.run("org", "add", "X", "--mission", env=_on_env(iso), check=1)
    assert "needs a value" in r.stderr
    # the config knobs: defaults, parsing, fallback on garbage
    cfg = iso.cfg
    assert (cfg.db_enabled, cfg.db_primary, cfg.db_ttl, cfg.db_deadline) == (False, "", 300.0, 10.0)
    assert cfg.db_dir == os.path.join(cfg.cct_dir, "db")
    assert cfg.db_queue_dir == os.path.join(cfg.cct_dir, "dbq")
    c2 = Config.from_env(
        {
            **iso.env,
            "CCT_DB": " ON ",
            "CCT_DB_PRIMARY": " host-b ",
            "CCT_DB_TTL": "garbage",
            "CCT_DB_DEADLINE": "-1",
        }
    )
    assert (c2.db_enabled, c2.db_primary, c2.db_ttl, c2.db_deadline) == (
        True,
        "host-b",
        300.0,
        10.0,
    )
    c3 = Config.from_env({**iso.env, "CCT_DB": "yes", "CCT_DB_TTL": "0", "CCT_DB_DEADLINE": "2.5"})
    assert (c3.db_enabled, c3.db_ttl, c3.db_deadline) == (False, 0.0, 2.5)


def test_db_18_on_without_a_primary_refuses_naming_the_profile_line(iso):
    env = {**iso.env, "CCT_DB": "on"}
    for argv in (["org", "add-fleet", "A", "f"], ["db", "pull"], ["org", "ls"]):
        r = iso.run(*argv, env=env, check=1)
        assert "CCT_DB_PRIMARY is unset" in r.stderr and "CCT_DB_PRIMARY=<ssh alias" in r.stderr
        assert "~/.cct/config" in r.stderr, argv
    assert not os.path.exists(Config.from_env(env).db_dir)


# ── DB-19 .. DB-23: the write queue ─────────────────────────────────────────────────────
def test_db_19_queue_rows_open_before_the_hop_sent_before_it_closed_after(iso):
    ssh = _fake_ssh(iso)
    pcfg = _seed(iso, A=[])
    lcfg, _ = _replica_from(iso, pcfg, CCT_SSH=ssh)
    r = iso.run("org", "add-fleet", "A", "f", env=_on_env(iso, ssh), check=0)
    assert r.stdout == "cct org: f added to A\n"
    (hop,) = _hops(iso)
    assert hop["cmd"] == "cct db apply --stdin --snapshot"
    op = json.loads(hop["stdin"].splitlines()[0])
    assert op["dbq"] == 1 and op["store"] == "orgs" and op["op"] == "add-fleet"
    assert op["args"] == {"org": "A", "fleet": "f"} and op["host"] == lcfg.host_label
    assert "@" in op["writer"]
    # AT the hop: the row was open AND sent (both written before any ssh ran); after: closed
    assert hop["queue"] == ["open:" + op["op_id"], "sent:" + op["op_id"]]
    assert not os.path.exists(dbq.path(lcfg, "orgs"))  # closed and compacted away
    assert _q(pcfg, "SELECT op FROM ops WHERE op != 'add'") == [("add-fleet",)]
    # read-your-writes: the replica was refreshed inline by the trailer snapshot
    r = iso.run("org", "ls", env=_on_env(iso, ssh), check=0)
    assert r.stdout == "A  — A mission\n  fleets: f\n" and len(_hops(iso)) == 1
    assert dbq.write_through(lcfg, [], out=io.StringIO()) == [] and len(_hops(iso)) == 1
    # journal semantics in-process: last-op-wins, compaction keeps in-flight rows, unlinks empty
    a, b = _op(lcfg, "add", org="B"), _op(lcfg, "add", org="C")
    dbq._open(lcfg, a, dbq.MODE_QUEUE)
    dbq._open(lcfg, b, dbq.MODE_QUEUE)
    dbq._sent(lcfg, "orgs", [b["op_id"]])
    rows = dbq.inflight(lcfg, "orgs")
    assert [(x["id"], x["state"]) for x in rows] == [(a["op_id"], "open"), (b["op_id"], "sent")]
    dbq._close(lcfg, "orgs", a["op_id"], "applied", 7)
    dbq._compact(lcfg, "orgs")
    kept = [json.loads(line) for line in _read(dbq.path(lcfg, "orgs")).splitlines() if line]
    assert [(k["op"], k["id"]) for k in kept] == [("open", b["op_id"]), ("sent", b["op_id"])]
    dbq._close(lcfg, "orgs", b["op_id"], "noop")
    dbq._compact(lcfg, "orgs")
    assert not os.path.exists(dbq.path(lcfg, "orgs"))
    dbq._compact(lcfg, "orgs")  # nothing there: a no-op
    gone = Config.from_env(
        {**_on_env(iso, ssh), "CCT_DB_QUEUE_DIR": os.path.join(iso.state_dir, "gone", "dbq")}
    )
    dbq._compact(gone, "orgs")  # a queue dir that does not exist: nothing to compact, no raise
    assert not os.path.exists(os.path.dirname(gone.db_queue_dir))
    # a verdict for an op this batch never sent is the primary's line, not ours: ignored
    c = _op(lcfg, "add", org="D")
    dbq._open(lcfg, c, dbq.MODE_QUEUE)
    verdicts = [
        {"op_id": "nope", "outcome": "applied"},
        {"op_id": c["op_id"], "outcome": "applied", "seq": 9},
    ]
    dbq._settle(lcfg, [c], verdicts, replay=False, out=io.StringIO())
    assert dbq.inflight(lcfg, "orgs") == [] and not os.path.exists(dbq.path(lcfg, "orgs"))
    # torn / foreign lines are skipped; a newer journal is forward-refused
    os.makedirs(lcfg.db_queue_dir, exist_ok=True)
    with open(dbq.path(lcfg, "orgs"), "w", encoding="utf-8") as fh:
        fh.write('{"op": "open", "id": "x", "line": {"op_id"\n[1]\n')
        fh.write(json.dumps({"op": "sent", "id": "ghost"}) + "\n")
        fh.write(json.dumps({"op": "open", "id": "noline"}) + "\n")
    assert dbq.inflight(lcfg, "orgs") == [] and dbq.pending_count(lcfg) == 0
    with open(dbq.path(lcfg, "orgs"), "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"op": "open", "id": "n", "schema": 2, "line": {}}) + "\n")
    with pytest.raises(CctError, match="dbq artifact is schema 2"):
        dbq.inflight(lcfg, "orgs")
    assert dbq._rows(lcfg, "absent") == []


def test_db_19d_queue_compaction_syncs_its_temp_file_before_the_rename(iso, monkeypatch):
    ssh = _fake_ssh(iso)
    pcfg = _seed(iso, A=[])
    lcfg, _ = _replica_from(iso, pcfg, CCT_SSH=ssh)
    a, b = _op(lcfg, "add", org="B"), _op(lcfg, "add", org="C")
    dbq._open(lcfg, a, dbq.MODE_QUEUE)
    dbq._open(lcfg, b, dbq.MODE_QUEUE)
    events = []
    real_fsync, real_replace = os.fsync, os.replace
    monkeypatch.setattr(os, "fsync", lambda fd: (events.append("fsync"), real_fsync(fd))[1])
    monkeypatch.setattr(os, "replace", lambda *x: (events.append("replace"), real_replace(*x))[1])
    dbq._close(lcfg, "orgs", a["op_id"], "applied", 7)
    events.clear()
    dbq._compact(lcfg, "orgs")
    assert events == ["fsync", "replace"]  # a row of b is still in flight: the rewrite ran


def test_db_01b_init_wipe_moves_the_primary_and_its_wal_aside(iso):
    import glob

    pcfg = _seed(iso, A=["f"])
    old_ops = _q(pcfg, "SELECT COUNT(*) FROM ops")[0][0]
    assert old_ops > 0
    db.init(pcfg, wipe=True)
    asides = [
        x
        for x in glob.glob(db.primary_path(pcfg) + ".pre-wipe.*")
        if not x.endswith(("-wal", "-shm"))
    ]
    assert len(asides) == 1  # nothing was deleted: the old primary sits beside the new one
    con = sqlite3.connect(f"file:{asides[0]}?mode=ro", uri=True)
    try:
        assert con.execute("SELECT COUNT(*) FROM ops").fetchone()[0] == old_ops
    finally:
        con.close()
    assert _q(pcfg, "SELECT COUNT(*) FROM ops")[0][0] < old_ops


def test_db_19b_an_appender_that_finds_the_inode_replaced_reopens_the_new_file(iso, monkeypatch):
    lcfg = _lcfg(iso)
    a = _op(lcfg, "add", org="A")
    dbq._open(lcfg, a, dbq.MODE_QUEUE)
    dbq._close(lcfg, "orgs", a["op_id"], "applied")
    dbq._compact(lcfg, "orgs")
    real = dbq._same_inode
    flips = iter([False])

    def once_stale(fd, p):
        return next(flips, True) and real(fd, p)

    monkeypatch.setattr(dbq, "_same_inode", once_stale)
    b = _op(lcfg, "add", org="B")
    dbq._open(lcfg, b, dbq.MODE_QUEUE)
    assert [r["id"] for r in dbq.inflight(lcfg, "orgs")] == [b["op_id"]]  # exactly one row
    monkeypatch.undo()
    assert dbq._same_inode(0, os.path.join(iso.state_dir, "no-such-file")) is False
    p = dbq.path(lcfg, "orgs")
    ino = os.stat(p).st_ino
    monkeypatch.setattr(dbq, "_same_inode", lambda fd, p: False)
    dbq._compact(lcfg, "orgs")  # someone else compacted meanwhile: their result stands
    monkeypatch.undo()
    assert os.stat(p).st_ino == ino  # untouched: no rewrite under a lost race
    assert [r["id"] for r in dbq.inflight(lcfg, "orgs")] == [b["op_id"]]
    # the race itself: a compactor replaces the inode while this appender waits on the lock
    real_flock = fcntl.flock
    raced = []

    def racing_flock(fd, op):
        real_flock(fd, op)
        if op == fcntl.LOCK_EX and not raced:
            raced.append(1)
            shutil.copyfile(p, p + ".race")
            os.replace(p + ".race", p)  # the compactor won the lock first and rewrote the file

    monkeypatch.setattr(fcntl, "flock", racing_flock)
    d = _op(lcfg, "add", org="D")
    dbq._open(lcfg, d, dbq.MODE_QUEUE)
    monkeypatch.undo()
    assert raced and [r["id"] for r in dbq.inflight(lcfg, "orgs")] == [b["op_id"], d["op_id"]]
    dbq._close(lcfg, "orgs", d["op_id"], "noop")
    dbq._compact(lcfg, "orgs")
    # a dead writer's through-mode row is PENDING; a live writer's is not; a queue row always is
    c = _op(lcfg, "add", org="C")
    dbq._open(lcfg, c, dbq.MODE_THROUGH)
    assert [r["id"] for r in dbq.pending(lcfg, "orgs")] == [b["op_id"]]  # c's writer is alive
    assert [r["id"] for r in dbq.pending(lcfg, "orgs", exclude=frozenset({b["op_id"]}))] == []
    lines = [json.loads(line) for line in _read(p).splitlines() if line]
    for line in lines:
        if line.get("op") == "open" and line["id"] == c["op_id"]:
            line["pid"] = 2**22 - 1  # a pid nobody holds
    with open(p, "w", encoding="utf-8") as fh:
        fh.writelines(json.dumps(line) + "\n" for line in lines)
    assert [r["id"] for r in dbq.pending(lcfg, "orgs")] == [b["op_id"], c["op_id"]]
    assert dbq.stores(lcfg) == ["orgs"] and dbq.pending_count(lcfg) == 2


def test_db_19b_one_op_this_cct_cannot_ship_does_not_block_the_queue(iso):
    """A row from a rollback (unknown op) is tombstoned; the good rows behind it still ship."""
    ssh = _fake_ssh(iso)
    pcfg = _seed(iso, A=[])
    lcfg, _ = _replica_from(iso, pcfg, CCT_SSH=ssh)
    bad = _op(lcfg, "add-fleet", org="A", fleet="x")
    bad["op"] = "from-a-newer-cct"
    newer = _op(lcfg, "add-fleet", org="A", fleet="y")
    newer["contract"] = "v9"
    good = _op(lcfg, "add-fleet", org="A", fleet="z")
    for op in (bad, newer, good):
        dbq._open(lcfg, op, dbq.MODE_QUEUE)
    assert dbq.drain(lcfg, out=io.StringIO()) == 1  # only the good row shipped
    assert _fleets_by_seq(pcfg) == ["z"]
    assert [r["id"] for r in dbq.refused_rows(lcfg)] == [bad["op_id"]]
    # the other-contract row waits for an upgrade; the bad one is closed for good
    assert [r["id"] for r in dbq.inflight(lcfg, "orgs")] == [newer["op_id"]]


def test_db_19c_a_row_journaled_during_a_drain_ships_in_the_same_drain(iso, monkeypatch):
    ssh = _fake_ssh(iso)
    pcfg = _seed(iso, A=[])
    lcfg, _ = _replica_from(iso, pcfg, CCT_SSH=ssh)
    first = _op(lcfg, "add-fleet", org="A", fleet="first")
    late = _op(lcfg, "add-fleet", org="A", fleet="late")
    dbq._open(lcfg, first, dbq.MODE_QUEUE)
    real = dbq._ship
    calls = []

    def ship(cfg, ops, **kw):
        if not calls:  # the late writer journals while this drainer holds the lock
            dbq._open(lcfg, late, dbq.MODE_QUEUE)
        calls.append(len(ops))
        return real(cfg, ops, **kw)

    monkeypatch.setattr(dbq, "_ship", ship)
    assert dbq.drain(lcfg, out=io.StringIO()) == 2
    assert dbq.pending_count(lcfg) == 0 and _fleets_by_seq(pcfg) == ["first", "late"]


def test_db_19e_a_drain_that_keeps_finding_rows_stops_after_drain_rounds(iso, monkeypatch):
    lcfg, _ = _replica_from(iso, _seed(iso, A=[]), CCT_SSH=_fake_ssh(iso))
    calls = []

    def endless(cfg, store, out, exclude, **_kw):
        calls.append(frozenset(exclude))
        return {f"id{len(calls)}"}  # every round ships something new

    monkeypatch.setattr(dbq, "_drain_round", endless)
    assert dbq.drain(lcfg, out=io.StringIO()) == dbq.DRAIN_ROUNDS
    assert len(calls) == dbq.DRAIN_ROUNDS  # bounded: the loop ran out instead of breaking
    assert calls[-1] == {f"id{i}" for i in range(1, dbq.DRAIN_ROUNDS)}  # earlier ids excluded


def test_db_20_through_unreachable_is_rc3_and_queue_returns_at_once(iso, monkeypatch):
    dead = _fake_ssh(iso, dead=(PRIMARY_HOST,))
    pcfg = _seed(iso, A=[])
    # only the deadline case below may run into CCT_DB_DEADLINE: a loaded host is slow, not down
    wide = {"CCT_DB_DEADLINE": "60"}
    lcfg, _ = _replica_from(iso, pcfg, CCT_SSH=dead, **wide)
    r = iso.run("org", "add-fleet", "A", "f", env=_on_env(iso, dead, **wide), check=3)
    assert "unreachable or refused the hop (rc 255" in r.stderr and "--queue" in r.stderr
    assert dbq.pending_count(lcfg) == 0 and not os.path.exists(dbq.path(lcfg, "orgs"))
    assert _q(pcfg, "SELECT COUNT(*) FROM org_fleets") == [(0,)]
    # the row's last op before compaction is `close closed-unreachable`
    monkeypatch.setattr(dbq, "_compact", lambda cfg, store: None)
    with pytest.raises(CctError) as e:
        dbq.write_through(lcfg, [_op(lcfg, "add-fleet", org="A", fleet="g")], out=io.StringIO())
    assert e.value.exit_code == 3
    journal = [json.loads(line) for line in _read(dbq.path(lcfg, "orgs")).splitlines() if line]
    assert [o["op"] for o in journal] == ["open", "sent", "close"]
    assert journal[0]["mode"] == "through" and journal[-1]["outcome"] == dbq.CLOSED_UNREACHABLE
    monkeypatch.undo()
    os.remove(dbq.path(lcfg, "orgs"))
    # a hop that hangs past CCT_DB_DEADLINE: rc 9 naming the knob, and the row is kept. The stub
    # never answers, so only the deadline can end this verb (without one iso.run times out)
    never = os.path.join(iso.state_dir, "never-released")
    slow = _fake_ssh(iso, gate=never)
    r = iso.run("org", "add-fleet", "A", "h", env=_on_env(iso, slow, CCT_DB_DEADLINE="1"), check=9)
    assert "within 1s (CCT_DB_DEADLINE)" in r.stderr
    assert "QUEUED" in r.stderr and "Do NOT repeat" in r.stderr  # W3/D2: a lost answer is queued
    assert _q(pcfg, "SELECT COUNT(*) FROM org_fleets") == [(0,)]
    (kept,) = dbq.pending(lcfg, "orgs")  # the row stays `sent`: a drain replays the SAME op id
    assert kept["line"]["args"] == {"org": "A", "fleet": "h"}
    # let the drainer that verb woke finish its own try, so it cannot hold the lock below
    wait_for(
        lambda: _read(dbq.path(lcfg, "orgs")).count('"sent"') >= 2,
        timeout=120,
        desc="the orphan drainer never tried the row",
    )
    _wait_drainers(lcfg)
    os.remove(dbq.path(lcfg, "orgs"))
    # --queue with a dead primary: rc 0 while the hop is still held open, so the verb did not wait
    # for it (a verb that hopped itself would run into iso.run's timeout); the row stays pending
    n = len(_hops(iso))
    release = os.path.join(iso.state_dir, "release-hop")
    held = _fake_ssh(iso, dead=(PRIMARY_HOST,), gate=release)
    env = _on_env(iso, held, CCT_DB_DEADLINE="600")
    r = iso.run("org", "add-fleet", "A", "q", "--queue", env=env, check=0)
    assert "queued" in r.stdout
    _wait_hops(iso, n)  # the detached drainer tried the hop...
    assert dbq._drain_lock(lcfg) is None  # ...and is still inside it, after the verb returned
    with open(release, "w"):
        pass
    _wait_drainers(lcfg)
    (row,) = dbq.pending(lcfg, "orgs")
    assert row["mode"] == "queue" and row["line"]["args"] == {"org": "A", "fleet": "q"}  # ...left
    # the primary comes back: a through-write drains the pending row FIRST, then its own op
    ssh = _fake_ssh(iso)
    r = iso.run("org", "add-fleet", "A", "r", env=_on_env(iso, ssh, **wide), check=0)
    assert _fleets_by_seq(pcfg) == ["q", "r"]
    assert dbq.pending_count(lcfg) == 0
    # the drainer lock: one holder; a second `_dbq-drain` exits 0 at once, the row stays
    lock = _hold_lock(lcfg)
    try:
        dbq._open(lcfg, _op(lcfg, "add-fleet", org="A", fleet="s"), dbq.MODE_QUEUE)
        assert dbq.pending_count(lcfg) == 1
        r = iso.run("_dbq-drain", "--cct-dir", lcfg.cct_dir, env=_on_env(iso, ssh, **wide), check=0)
        assert dbq.pending_count(lcfg) == 1  # not drained: the lock was held
        assert dbq.drain(lcfg) == 0
    finally:
        _release(lock)
    r = iso.run("_dbq-drain", "--cct-dir", lcfg.cct_dir, env=_on_env(iso, ssh, **wide), check=0)
    assert dbq.pending_count(lcfg) == 0 and _fleets_by_seq(pcfg) == ["q", "r", "s"]
    # the pinned child refuses without --cct-dir, with an argument, and when the DB is off
    r = iso.run("_dbq-drain", env=_on_env(iso, ssh, **wide), check=3)
    assert "refuses to run without --cct-dir" in r.stderr
    r = iso.run(
        "_dbq-drain", "--cct-dir", lcfg.cct_dir, "x", env=_on_env(iso, ssh, **wide), check=1
    )
    assert "takes no arguments" in r.stderr
    assert iso.run("_dbq-drain", "--cct-dir", lcfg.cct_dir, check=1).returncode == 1
    # a drain whose hop dies: rc 3, rows stay; `cct db drain <store>` ships them later
    dbq._open(lcfg, _op(lcfg, "add-fleet", org="A", fleet="t"), dbq.MODE_QUEUE)
    r = iso.run("_dbq-drain", "--cct-dir", lcfg.cct_dir, env=_on_env(iso, dead, **wide), check=3)
    assert "unreachable" in r.stderr and dbq.pending_count(lcfg) == 1
    r = _run_trusted(iso, "db", "drain", "orgs", env=_on_env(iso, ssh, **wide), check=0)
    assert "shipped 1 queued op(s)" in r.stderr and dbq.pending_count(lcfg) == 0
    r = _run_trusted(iso, "db", "drain", "a", "b", env=_on_env(iso, ssh, **wide), check=1)
    assert "at most one store" in r.stderr


def test_db_21_drain_ships_in_file_order_and_a_through_write_drains_first(iso, monkeypatch):
    ssh = _fake_ssh(iso)
    pcfg = _seed(iso, A=[])
    lcfg, _ = _replica_from(iso, pcfg, CCT_SSH=ssh)
    for f in ("one", "two", "three"):
        dbq._open(lcfg, _op(lcfg, "add-fleet", org="A", fleet=f), dbq.MODE_QUEUE)
    queued = [r["line"]["args"]["fleet"] for r in dbq.pending(lcfg, "orgs")]
    assert queued == ["one", "two", "three"]
    r = _run_trusted(iso, "db", "drain", env=_on_env(iso, ssh), check=0)
    assert "shipped 3 queued op(s)" in r.stderr
    assert _fleets_by_seq(pcfg) == ["one", "two", "three"]
    # queued rows go before a through-write's own op; the hop that carried them is one batch
    for f in ("four", "five"):
        dbq._open(lcfg, _op(lcfg, "add-fleet", org="A", fleet=f), dbq.MODE_QUEUE)
    n = len(_apply_hops(iso))
    iso.run("org", "add-fleet", "A", "six", env=_on_env(iso, ssh), check=0)
    assert [len(h["stdin"].splitlines()) for h in _apply_hops(iso)[n:]] == [2, 1]
    assert _fleets_by_seq(pcfg) == ["one", "two", "three", "four", "five", "six"]
    # batches: 300 queued rows ship as 256 + 44, all in ONE pass (a later pass would hide a pass
    # that stops after its first hop)
    monkeypatch.setattr(dbq, "DRAIN_ROUNDS", 1)
    for i in range(300):
        dbq._open(lcfg, _op(lcfg, "add-fleet", org="A", fleet=f"b{i}"), dbq.MODE_QUEUE)
    n = len(_apply_hops(iso))
    assert dbq.drain(lcfg, out=io.StringIO()) == 300
    assert [len(h["stdin"].splitlines()) for h in _apply_hops(iso)[n:]] == [256, 44]
    assert _q(pcfg, "SELECT COUNT(*) FROM org_fleets") == [(306,)]
    assert _fleets_by_seq(pcfg)[6:9] == ["b0", "b1", "b2"]


def test_db_22_a_sent_row_whose_drainer_died_is_resent_and_found_never_doubled(iso):
    ssh = _fake_ssh(iso)
    pcfg = _seed(iso, A=[])
    lcfg, _ = _replica_from(iso, pcfg, CCT_SSH=ssh)
    reached = _op(lcfg, "add-fleet", org="A", fleet="reached")
    lost = _op(lcfg, "add-fleet", org="A", fleet="lost")
    for op in (reached, lost):
        dbq._open(lcfg, op, dbq.MODE_QUEUE)
    dbq._sent(lcfg, "orgs", [reached["op_id"], lost["op_id"]])
    db.apply(pcfg, [reached])  # the hop reached the primary, then the drainer was SIGKILLed
    assert [r["state"] for r in dbq.pending(lcfg, "orgs")] == ["sent", "sent"]
    out = io.StringIO()
    assert dbq.drain(lcfg, out=out) == 2
    assert _q(pcfg, "SELECT COUNT(*) FROM ops WHERE op_id = ?", reached["op_id"]) == [(1,)]
    assert _fleets_by_seq(pcfg) == ["reached", "lost"]
    assert dbq.pending_count(lcfg) == 0 and not os.path.exists(dbq.path(lcfg, "orgs"))
    assert "REFUSED" not in out.getvalue() and dbq.refused_rows(lcfg) == []
    # a real SIGKILL between `sent` and `close`: the hop is slow, the drainer dies mid-hop
    slow = _fake_ssh(iso, hang=2.0)
    late = _op(lcfg, "add-fleet", org="A", fleet="late")
    dbq._open(lcfg, late, dbq.MODE_QUEUE)
    n = len(_hops(iso))
    proc = subprocess.Popen(
        [CCT_BIN, "_dbq-drain", "--cct-dir", lcfg.cct_dir],
        env=_on_env(iso, slow),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        _wait_hops(iso, n)
    finally:
        proc.kill()
        proc.wait()
    # the stub finishes the hop on its own (after its 2 s hang plus the apply, which under load
    # takes seconds more than a fixed 2.5 s sleep allowed): wait for the primary to HAVE the op
    from conftest import wait_for

    wait_for(
        lambda: _q(pcfg, "SELECT COUNT(*) FROM org_fleets WHERE fleet='late'") == [(1,)],
        timeout=60,
        desc="the orphaned hop reached the primary",
    )
    (row,) = dbq.pending(lcfg, "orgs")
    assert row["state"] == "sent" and row["id"] == late["op_id"]
    assert dbq.drain(lcfg, out=io.StringIO()) == 1
    assert _q(pcfg, "SELECT COUNT(*) FROM org_fleets WHERE fleet='late'") == [(1,)]
    assert _q(pcfg, "SELECT COUNT(*) FROM ops WHERE op_id = ?", late["op_id"]) == [(1,)]
    assert dbq.pending_count(lcfg) == 0


def test_db_23_a_replayed_op_the_primary_refuses_leaves_a_tombstone_and_a_bus_row(iso):
    ssh = _fake_ssh(iso)
    pcfg = _seed(iso, A=[], B=[])
    lcfg, _ = _replica_from(iso, pcfg, CCT_SSH=ssh)
    stale = db.make_op(lcfg, "orgs", "add-fleet", {"org": "B", "fleet": "f"}, writer="cct-dev@pop")
    dbq._open(lcfg, stale, dbq.MODE_QUEUE)
    db.apply(pcfg, [_op(pcfg, "add-fleet", org="A", fleet="f")])  # meanwhile: f joined A
    out = io.StringIO()
    assert dbq.drain(lcfg, out=out) == 1
    assert "queued op REFUSED by the primary for cct-dev:" in out.getvalue()
    assert "orgs.add-fleet" in out.getvalue() and "in org 'A'" in out.getvalue()
    (tomb,) = dbq.refused_rows(lcfg)
    assert tomb["id"] == stale["op_id"] and tomb["writer"] == "cct-dev@pop"
    assert "in org 'A'" in tomb["detail"]
    (bus_row,) = _bus(iso, "db")
    assert bus_row["to"] == "cct-dev" and bus_row["status"] == "refused"
    assert "add-fleet" in bus_row["text"]
    assert dbq.pending_count(lcfg) == 0
    r = iso.run("db", "status", env=_on_env(iso, ssh), check=0)
    assert "queue: 0 pending, 1 refused" in r.stdout
    # prune: only tombstones older than 24 h go
    old = dict(tomb, t=time.time() - 90000, id="old")
    with open(dbq.refused_path(lcfg), "a", encoding="utf-8") as fh:
        fh.write(json.dumps(old) + "\n" + "torn {\n" + "[]\n" + '"str"\n')  # torn / non-object
    assert len(dbq.refused_rows(lcfg)) == 2
    r = iso.run("db", "status", "--prune-refused", env=_on_env(iso, ssh), check=0)
    assert "pruned 1 refused tombstone(s)" in r.stderr and "1 refused" in r.stdout
    assert f"kept in {dbq.refused_archive_dir(lcfg)}" in r.stderr
    assert [t["id"] for t in dbq.refused_rows(lcfg)] == [stale["op_id"]]
    assert dbq.prune_refused(lcfg) == 0
    assert dbq.prune_refused(lcfg, max_age=0.0) == 1
    assert not os.path.exists(dbq.refused_path(lcfg))
    assert dbq.prune_refused(lcfg) == 0
    # a through-write's own refusal is rc 1 with the detail and NOT a tombstone (the caller owns it)
    r = iso.run("org", "add-fleet", "B", "f", env=_on_env(iso, ssh), check=1)
    assert "in org 'A'; use `cct org move-fleet f B`" in r.stderr
    assert dbq.refused_rows(lcfg) == [] and dbq.pending_count(lcfg) == 0
    # An absent writer addresses the operator.
    weird = db.make_op(lcfg, "orgs", "add-fleet", {"org": "Nope", "fleet": "z"}, writer="")
    dbq._open(lcfg, weird, dbq.MODE_QUEUE)
    dbq.drain(lcfg, out=io.StringIO())
    assert _bus(iso, "db")[-1]["to"] == "cct-architect"


def test_db_24_a_class_b_store_upserts_last_in_file_order_wins(iso):
    pcfg = _seed(iso)
    a = db.make_op(pcfg, "_test", "set", {"key": "k", "value": "v1"}, writer="w@h")
    a["t"] = 1000.0
    b = db.make_op(pcfg, "_test", "set", {"key": "k", "value": "v2"}, writer="w@h")
    b["t"] = 2000.0
    before = time.time()
    res = db.apply(pcfg, [a, b])
    assert [r["outcome"] for r in res[:-1]] == ["applied", "applied"]
    (row,) = _q(pcfg, "SELECT value, writer_t, applied_at FROM test_kv")
    assert row[0] == "v2" and row[1] == 2000.0 and before <= row[2] <= time.time()
    assert _q(pcfg, "SELECT writer_t FROM ops WHERE op_id = ?", a["op_id"]) == [(1000.0,)]
    bad = db.make_op(pcfg, "_test", "set", {"key": "", "value": "x"}, writer="w@h")
    assert db.apply(pcfg, [bad])[0]["outcome"] == "refused"
    prod_env = {k: v for k, v in _primary_env(iso).items() if k != "CCT_TEST_MODE"}
    prod = Config.from_env(prod_env)
    assert "_test" not in db.vocabulary(prod) and "_test" in db.vocabulary(pcfg)
    with pytest.raises(CctError, match=r"unknown op _test\.set"):
        db.apply(prod, [a])


def test_db_25_a_foreign_contract_or_a_newer_op_format_is_refused_hard(iso, monkeypatch):
    pcfg = _seed(iso, A=[])
    ssh = _fake_ssh(iso)
    lcfg, _ = _replica_from(iso, pcfg, CCT_SSH=ssh)
    op = _op(pcfg, "add-fleet", org="A", fleet="f")
    hard = r"speaks integration contract v9, this cct speaks v?1.*hard stop"
    with pytest.raises(CctError, match=hard) as e:
        db.apply(pcfg, [dict(op, contract="v9")])
    assert e.value.exit_code == 3
    newer = r"dbq artifact is schema 2, but this cct understands only up to schema 1"
    with pytest.raises(CctError, match=newer):
        db.apply(pcfg, [dict(op, dbq=2)])
    with pytest.raises(CctError, match="32-char op_id"):
        db.apply(pcfg, [dict(op, op_id="short")])
    with pytest.raises(CctError, match=r"unknown op orgs\.explode"):
        db.apply(pcfg, [dict(op, op="explode")])
    with pytest.raises(CctError, match=r"unknown op nope\.add-fleet"):
        db.apply(pcfg, [dict(op, store="nope")])
    with pytest.raises(CctError, match="no args object"):
        db.apply(pcfg, [dict(op, args=[])])
    assert _q(pcfg, "SELECT COUNT(*) FROM ops WHERE op != 'add'") == [(0,)]  # none recorded
    # the client refuses the same op before it leaves: rc 3, row closed, no tombstone
    with pytest.raises(CctError, match=hard) as e:
        dbq.write_through(lcfg, [dict(op, contract="v9")], out=io.StringIO())
    assert e.value.exit_code == 3 and not os.path.exists(dbq.path(lcfg, "orgs"))
    assert _apply_hops(iso) == []
    # a client on another contract that lets it through: the PRIMARY's hard stop crosses the hop
    # verbatim, rc 3 (not the generic unreachable text)
    monkeypatch.setattr(db, "validate_op", lambda op, vocab: None)
    with pytest.raises(CctError, match=hard) as e:
        dbq.write_through(lcfg, [dict(op, contract="v9")], out=io.StringIO())
    monkeypatch.undo()
    assert e.value.exit_code == 3 and len(_apply_hops(iso)) == 1
    assert "unreachable" not in str(e.value)
    # the primary's rc-1 refusal of an --atomic batch crosses the hop as rc 1, its own words
    bad = os.path.join(iso.state_dir, "bad.json")
    _dump(bad, {"v": 1, "orgs": [{"org": "Up", "fleets": ["BadFleet"]}]})
    r = iso.run("org", "import", bad, env=_on_env(iso, ssh), check=1)
    assert "nothing applied" in r.stderr and "unreachable" not in r.stderr
    assert _q(pcfg, "SELECT COUNT(*) FROM orgs") == [(1,)]
    # ...and the client closes those rows `refused` (the caller owns the retry), not unreachable
    monkeypatch.setattr(dbq, "_compact", lambda cfg, store: None)
    with pytest.raises(CctError) as e:
        dbq.write_through(
            lcfg, [_op(lcfg, "add-fleet", org="Nope", fleet="x")], atomic=True, out=io.StringIO()
        )
    monkeypatch.undo()
    assert e.value.exit_code == 1
    journal = [json.loads(line) for line in _read(dbq.path(lcfg, "orgs")).splitlines() if line]
    assert journal[-1]["op"] == "close" and journal[-1]["outcome"] == db.REFUSED
    os.remove(dbq.path(lcfg, "orgs"))
    # a hop that answers nonsense with rc 0 is UNCONFIRMED: rc 9 (W3/D2: queued, never "retry"),
    # the rows stay journaled as sent
    nonsense = _fake_ssh(iso, garbage=True)
    r = iso.run("org", "add-fleet", "A", "g", env=_on_env(iso, nonsense), check=9)
    assert "answered 0 of 1 ops with no trailer" in r.stderr and "UNCONFIRMED" in r.stderr
    assert len(dbq.pending(lcfg, "orgs")) == 1
    os.remove(dbq.path(lcfg, "orgs"))
    # a primary over 1 MiB rides no inline snapshot: the write lands, the replica waits for a pull
    ssh = _fake_ssh(iso)
    seq = db.replica_meta(lcfg)["seq"]
    big = {"org": "Huge", "mission": "m" * (1 << 20)}
    huge = db.make_op(lcfg, "orgs", "add", big, writer="t@h")
    results = dbq.write_through(lcfg, [huge], out=io.StringIO())
    assert results[0]["outcome"] == "applied"
    assert db.replica_meta(lcfg)["seq"] == seq  # not refreshed inline
    assert db.pull(lcfg, out=io.StringIO())["seq"] == seq + 1
    # a client whose preflight has nothing to read lets the primary decide
    dead = _fake_ssh(iso, dead=(PRIMARY_HOST,))
    empty = {**_on_env(iso, dead), "CCT_DB_DIR": os.path.join(iso.state_dir, "empty")}
    assert db.preflight(Config.from_env(empty), [op]) == []


# ── DB-26: Layer B, the real ssh hop ────────────────────────────────────────────────────
def test_db_26_the_real_ssh_hop_carries_a_300_op_batch_and_a_binary_snapshot(iso, rmt):
    client = os.path.join(rmt.dir, "client_config")
    _hop_bin(iso, rmt.rbin)
    rcct = os.path.join(rmt.rbin, "cct")
    r = subprocess.run(
        ["ssh", "-F", client, "rmt-ok", f"{rcct} db init"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert r.returncode == 0, r.stderr
    rprimary = os.path.join(rmt.remote, "cct", "db", "primary.sqlite")
    assert os.path.isfile(rprimary)
    lenv = _on_env(iso, rmt.cct_ssh, primary="rmt-ok")
    lcfg = Config.from_env(lenv)
    ops = [db.make_op(lcfg, "orgs", "add", {"org": "Big"}, writer="t@l")]
    ops += [
        db.make_op(lcfg, "orgs", "add-fleet", {"org": "Big", "fleet": f"f{i:03d}"}, writer="t@l")
        for i in range(299)
    ]
    t0 = time.monotonic()
    results = dbq.write_through(lcfg, ops, out=io.StringIO())
    assert time.monotonic() - t0 < lcfg.db_deadline
    assert len(results) == 300 and all(r["outcome"] == "applied" for r in results)
    con = sqlite3.connect(f"file:{rprimary}?mode=ro", uri=True)
    assert con.execute("SELECT COUNT(*) FROM org_fleets").fetchone()[0] == 299
    con.close()
    # the inline snapshot refreshed the local replica in the same hop
    assert db.replica_meta(lcfg)["seq"] == 300
    # an explicit pull: binary-safe, sha verified
    os.remove(db.replica_path(lcfg))
    r = iso.run("db", "pull", env=lenv, check=0)
    assert "replica at seq 300 from rmt-ok" in r.stderr
    meta = db.replica_meta(lcfg)
    assert _sha(db.replica_path(lcfg)) == meta["sha256"] and meta["source_host"] == "rmt-ok"
    r = iso.run("org", "ls", "--json", env=lenv, check=0)
    assert len(json.loads(r.stdout)["orgs"][0]["fleets"]) == 299
    # a dead host over the real transport: rc 3, replica kept
    r = iso.run("db", "pull", env={**lenv, "CCT_DB_PRIMARY": "rmt-dead"}, check=3)
    assert "served no snapshot" in r.stderr and db.replica_meta(lcfg)["seq"] == 300
    # `cct register --org` end to end across the hop
    name = iso.name("db-reg")
    iso.write_mapping(name, uuid="", engine="codex", fleet="reg-fleet", cwd="/w")
    iso.run(
        "register", "--name", name, "--project", "reg-project", "--fleet", "reg-fleet",
        "--org", "Big", env=lenv, check=0,
    )  # fmt: skip
    con = sqlite3.connect(f"file:{rprimary}?mode=ro", uri=True)
    assert con.execute("SELECT org FROM org_fleets WHERE fleet='reg-fleet'").fetchone()[0] == "Big"
    con.close()


# ── DB-27 .. DB-32 ──────────────────────────────────────────────────────────────────────
def test_db_27_the_return_direction_is_said_and_the_file_is_never_clobbered(iso):
    ssh = _fake_ssh(iso)
    pcfg = _seed(iso, A=["f"])
    lcfg, _ = _replica_from(iso, pcfg, CCT_SSH=ssh)
    env = _on_env(iso, ssh)
    # OFF: the file is the store again; a legacy write edits it
    r = iso.run("org", "add-fleet", "Back", "to-the-file", check=0)
    assert "added to Back" in r.stdout
    # ON again: status says the mirror postdates the replica and names import; pull keeps the file
    r = iso.run("db", "status", env=env, check=0)
    assert "MIRROR DIVERGED" in r.stdout and "cct org import" in r.stdout
    before = _sha(orgs.path(lcfg))
    r = iso.run("db", "pull", env=env, check=0)
    assert "NOT overwritten" in r.stderr and _sha(orgs.path(lcfg)) == before
    iso.run("org", "import", orgs.path(lcfg), env=env, check=0)
    assert _q(pcfg, "SELECT org FROM org_fleets WHERE fleet='to-the-file'") == [("Back",)]
    iso.run("db", "pull", env=env, check=0)
    assert "MIRROR DIVERGED" not in iso.run("db", "status", env=env, check=0).stdout


def test_db_28_register_org_refuses_an_unknown_org_before_and_after_the_roster(iso):
    from cct import registry

    ssh = _fake_ssh(iso)
    pcfg = _seed(iso, Team=[])
    lcfg, _ = _replica_from(iso, pcfg, CCT_SSH=ssh)
    env = _on_env(iso, ssh)
    name = iso.name("org-register")
    iso.write_mapping(name, uuid="", engine="codex", fleet="register-fleet", cwd="/w")
    reg = ("register", "--name", name, "--project", "org-project", "--fleet", "register-fleet")
    # arm 1: the replica says Nope does not exist -> refused on pre-flight, no roster row, no hop
    r = iso.run(*reg, "--org", "Nope", env=env, check=1)
    assert "no org 'Nope'" in r.stderr and "cct org add 'Nope'" in r.stderr
    assert not (registry.load(iso.cfg, "org-project") or {}).get("agents")
    assert _apply_hops(iso) == []
    # --create-org: the escape hatch creates it in the same batch
    iso.run(*reg, "--org", "Nope", "--create-org", env=env, check=0)
    assert _q(pcfg, "SELECT org FROM org_fleets WHERE fleet='register-fleet'") == [("Nope",)]
    assert len(_apply_hops(iso)) == 1  # written once, before the roster
    assert (registry.load(iso.cfg, "org-project") or {}).get("agents")
    # arm 2: the replica is STALE (Team still there) but the primary dropped it -> the primary
    # refuses, rc 1, and no roster row was written for a fresh agent
    db.apply(pcfg, [_op(pcfg, "rm", org="Team")])
    other = iso.name("org-stale")
    iso.write_mapping(other, uuid="", engine="codex", fleet="stale-fleet", cwd="/w")
    r = iso.run(
        "register", "--name", other, "--project", "stale-project", "--fleet", "stale-fleet",
        "--org", "Team", env=env, check=1,
    )  # fmt: skip
    assert "no org 'Team'" in r.stderr
    assert not (registry.load(iso.cfg, "stale-project") or {}).get("agents")
    # `cct org add-fleet` has the same two shapes
    r = iso.run("org", "add-fleet", "Ghost", "g", env=env, check=1)
    assert "no org 'Ghost'" in r.stderr
    assert _q(pcfg, "SELECT COUNT(*) FROM org_fleets WHERE fleet='g'") == [(0,)]
    r = iso.run("org", "add-fleet", "Ghost", "g", "--create-org", env=env, check=0)
    assert r.stdout == "cct org: g added to Ghost\n"
    assert "already in Ghost" in iso.run("org", "add-fleet", "ghost", "g", env=env, check=0).stdout
    # the bus row for a membership change is written in ON mode too (parity with OFF)
    assert any("added fleet g to org Ghost" in b["text"] for b in _bus(iso, "org"))
    # a queued add-fleet from the CLI
    n = len(_hops(iso))
    r = iso.run("org", "add-fleet", "Ghost", "qq", "--queue", env=env, check=0)
    assert "queued" in r.stdout
    _wait_hops(iso, n)
    _wait_drainers(lcfg)
    assert _q(pcfg, "SELECT org FROM org_fleets WHERE fleet='qq'") == [("Ghost",)]
    # the other org verbs through the CLI, end to end
    assert "done (seq" in iso.run("org", "add", "New", "--mission", "m", env=env, check=0).stdout
    assert "already so" in iso.run("org", "add", "New", env=env, check=0).stdout
    assert "done" in iso.run("org", "set-mission", "New", "m2", env=env, check=0).stdout
    assert "done" in iso.run("org", "move-fleet", "g", "New", env=env, check=0).stdout
    assert "done" in iso.run("org", "remove-fleet", "g", env=env, check=0).stdout
    assert "done" in iso.run("org", "prefix", "add", "New", "n-", env=env, check=0).stdout
    assert "done" in iso.run("org", "prefix", "rm", "New", "n-", env=env, check=0).stdout
    assert "add|rm" in iso.run("org", "prefix", "mv", "New", "n-", env=env, check=1).stderr
    assert "done" in iso.run("org", "hide", "fleet", "old*", env=env, check=0).stdout
    assert "done" in iso.run("org", "hide", "agent-prefix", "old-", env=env, check=0).stdout
    assert "done" in iso.run("org", "unhide", "fleet", "old*", env=env, check=0).stdout
    assert "fleet|agent-prefix" in iso.run("org", "hide", "thing", "x", env=env, check=1).stderr
    assert "done" in iso.run("org", "rm", "New", env=env, check=0).stdout
    assert "still has" in iso.run("org", "rm", "Ghost", env=env, check=1).stderr
    n = len(_hops(iso))
    r = iso.run("org", "add", "Queued", "--queue", env=env, check=0)
    assert "queued" in r.stdout
    _wait_hops(iso, n)
    _wait_drainers(lcfg)
    assert _q(pcfg, "SELECT COUNT(*) FROM orgs WHERE org='Queued'") == [(1,)]
    assert "wrong arguments" in iso.run("org", "add", env=env, check=1).stderr
    # `cct org --help` is the registry's one-liner, not a mutation
    assert "cct org" in iso.run("org", "--help", check=0).stdout


def test_db_29_backup_carries_the_db_dirs_but_never_a_lock_and_the_sandbox_gate_covers_them(iso):
    ssh = _fake_ssh(iso)
    pcfg = _seed(iso, A=["f"])
    lcfg, _ = _replica_from(iso, pcfg, CCT_SSH=ssh)
    dbq._open(lcfg, _op(lcfg, "add", org="Q"), dbq.MODE_QUEUE)
    with open(os.path.join(lcfg.db_queue_dir, ".drain.lock"), "a"):
        pass
    stamp = {"CCT_TEST_BACKUP_STAMP": "20260101-000000"}
    iso.run("backup", env={**_on_env(iso, ssh), **stamp}, check=0)
    snap = os.path.join(iso.cct_dir, "backups", "snap-20260101-000000")
    assert os.path.isfile(os.path.join(snap, "db", "replica.sqlite"))
    assert os.path.isfile(os.path.join(snap, "db", "replica.meta.json"))
    assert os.path.isfile(os.path.join(snap, "dbq", "orgs.jsonl"))
    assert not os.path.exists(os.path.join(snap, "dbq", ".drain.lock"))
    # the primary host's snapshot carries the primary
    iso.run("backup", env={**_primary_env(iso), **stamp}, check=0)
    psnap = os.path.join(pcfg.cct_dir, "backups", "snap-20260101-000000")
    assert os.path.isfile(os.path.join(psnap, "db", "primary.sqlite"))
    # assert_sandboxed: a DB dir outside the sandbox is a problem it names
    bad = {**iso.env, "CCT_DB_DIR": "/tmp/outside-db", "CCT_DB_QUEUE_DIR": "/tmp/outside-dbq"}
    problems = assert_sandboxed(bad, X07.roots, X07.protected)
    assert any(p.startswith("DB_DIR=/tmp/outside-db") for p in problems)
    assert any(p.startswith("DB_QUEUE_DIR=/tmp/outside-dbq") for p in problems)
    assert assert_sandboxed(iso.env, X07.roots, X07.protected) == []


def test_db_30_a_clock_skew_is_noted_once_a_day_and_never_refused(iso):
    pcfg = _seed(iso, A=["f"])
    body = db.snapshot_bytes(pcfg)
    hdr = db.snapshot_header(pcfg, body)
    small = _lcfg(iso, CCT_TEST_DB_NOW=str(hdr["now"] + 10))
    out = io.StringIO()
    db.install_replica(small, body, hdr, out=out)
    assert out.getvalue() == ""  # 10 s is inside the band: nothing said, nothing marked
    assert not os.path.exists(os.path.join(small.db_dir, "skew-note.json"))
    lcfg = _lcfg(iso, CCT_TEST_DB_NOW=str(hdr["now"] + 100))  # we are 100 s AHEAD of the primary
    out = io.StringIO()
    meta = db.install_replica(lcfg, body, hdr, out=out)
    assert "the primary's clock is -100s from this host's" in out.getvalue()
    assert meta["skew_s"] == -100.0
    out = io.StringIO()
    db.install_replica(lcfg, body, hdr, out=out)
    assert out.getvalue() == ""  # once per host per day
    tomorrow = _lcfg(iso, CCT_TEST_DB_NOW=str(hdr["now"] + 100 + 86400))
    out = io.StringIO()
    db.install_replica(tomorrow, body, hdr, out=out)
    assert "clock" in out.getvalue()
    # the replica age is on the LOCAL clock, so a skewed primary does not age it
    assert db.replica_age(small) == 0.0


def test_db_31_status_reports_role_seq_age_queue_and_hard_findings(iso):
    ssh = _fake_ssh(iso)
    penv = _primary_env(iso)
    pcfg = _seed(iso, A=["f"])
    st = json.loads(iso.run("db", "status", "--json", env=penv, check=0).stdout)
    assert (st["role"], st["seq"], st["orgs"], st["org_fleets"]) == ("primary", 2, 1, 1)
    assert (st["pending"], st["refused"], st["litestream_age_s"], st["hard"]) == (0, 0, None, [])
    assert st["enabled"] is True and st["schema"] == 1
    r = iso.run("db", "status", env=penv, check=0)
    assert "role=primary" in r.stdout and "litestream: not configured" in r.stdout
    # litestream age from a replica dir: fresh is fine, stale is HARD (rc 3), empty is unknown
    lsroot = os.path.join(iso.state_dir, "ls-replica")
    lsdir = os.path.join(lsroot, "generations", "x", "wal")
    os.makedirs(lsdir)
    wal = os.path.join(lsdir, "0001.wal.lz4")
    with open(wal, "w", encoding="utf-8") as fh:
        fh.write("x")
    lsenv = {**penv, "CCT_DB_LITESTREAM_DIR": lsroot}
    r = iso.run("db", "status", env=lsenv, check=0)
    assert "since last write" in r.stdout and "HARD" not in r.stdout
    old = time.time() - 600
    os.utime(wal, (old, old))
    st = json.loads(iso.run("db", "status", "--json", env=lsenv, check=3).stdout)
    assert 590 < st["litestream_age_s"] < 700 and "cct-litestream.service" in st["hard"][0]
    empty = os.path.join(iso.state_dir, "ls-empty")
    os.makedirs(empty)
    lsenv = {**penv, "CCT_DB_LITESTREAM_DIR": empty}
    st = json.loads(iso.run("db", "status", "--json", env=lsenv, check=0).stdout)
    assert st["litestream_age_s"] is None
    # the replica side: age, seq, pending
    lcfg, _ = _replica_from(iso, pcfg, CCT_SSH=ssh)
    dbq._open(lcfg, _op(lcfg, "add", org="Q"), dbq.MODE_QUEUE)
    st = json.loads(iso.run("db", "status", "--json", env=_on_env(iso, ssh), check=0).stdout)
    assert st["role"] == "replica" and st["seq"] == 2 and st["pending"] == 1
    assert st["replica_age_s"] < 60 and st["replica_meta"]["seq"] == 2
    assert st["mirror_diverged"] is False
    assert "role=replica" in iso.run("db", "status", env=_on_env(iso, ssh), check=0).stdout
    # a replica host with no replica yet
    never = {**_on_env(iso, ssh), "CCT_DB_DIR": os.path.join(iso.state_dir, "never")}
    r = iso.run("db", "status", env=never, check=0)
    assert "no database yet" in r.stdout and "never pulled" in r.stdout
    # HARD: a stray primary.sqlite on a non-primary host
    stray = {**_on_env(iso, ssh), "CCT_DB_DIR": pcfg.db_dir}
    r = iso.run("db", "status", env=stray, check=3)
    assert "HARD: a primary.sqlite exists on a NON-primary host" in r.stdout
    assert json.loads(iso.run("db", "status", "--json", env=stray, check=3).stdout)["hard"]


def test_db_31b_the_monitor_sweep_drains_the_queue_and_refreshes_a_stale_replica(iso):
    from cct import monitor

    ssh = _fake_ssh(iso)
    pcfg = _seed(iso, A=["f"])
    lcfg, meta = _replica_from(iso, pcfg, CCT_SSH=ssh)
    dbq._open(lcfg, _op(lcfg, "add-fleet", org="A", fleet="swept"), dbq.MODE_QUEUE)
    db.apply(pcfg, [_op(pcfg, "add-fleet", org="A", fleet="meanwhile")])
    out = io.StringIO()
    stale_env = {**_on_env(iso, ssh), "CCT_TEST_DB_NOW": str(meta["pulled_at"] + 1000)}
    stale = Config.from_env(stale_env)
    monitor.monitor_pass(stale, FakeWorld(stale), out=out)
    text = out.getvalue()
    assert "db: drained 1 queued op(s)" in text and "refreshed" not in text  # inline snapshot did
    assert _q(pcfg, "SELECT COUNT(*) FROM org_fleets") == [(3,)]
    assert db.replica_meta(lcfg)["seq"] == 4
    # a stale replica with nothing queued: the sweep pulls and says the seq
    db.apply(pcfg, [_op(pcfg, "add-fleet", org="A", fleet="later")])
    later = db.replica_meta(lcfg)["pulled_at"] + 1000
    stale2 = Config.from_env({**_on_env(iso, ssh), "CCT_TEST_DB_NOW": str(later)})
    out = io.StringIO()
    monitor.monitor_pass(stale2, FakeWorld(stale2), out=out)
    assert "db: replica refreshed to seq 5" in out.getvalue() and "drained" not in out.getvalue()
    # fresh replica, empty queue: the sweep does nothing and says nothing
    out = io.StringIO()
    monitor.monitor_pass(lcfg, FakeWorld(lcfg), out=out)
    assert "db:" not in out.getvalue()
    # OFF: the sweep never reaches the DB code. On a host that has never seen it nothing is said
    # and no db/ or dbq/ dir appears (a drain would create the lock's dir); a dead primary: said
    off_dir = os.path.join(iso.state_dir, "off-host", "cct")
    os.makedirs(off_dir)
    off = Config.from_env({**iso.env, "CCT_DIR": off_dir})
    assert not off.db_enabled and off.db_queue_dir.startswith(off_dir)
    out = io.StringIO()
    monitor.monitor_pass(off, FakeWorld(off), out=out)
    assert "db:" not in out.getvalue()
    assert not os.path.exists(off.db_queue_dir) and not os.path.exists(off.db_dir)
    dead_env = {
        **_on_env(iso, _fake_ssh(iso, dead=(PRIMARY_HOST,))),
        "CCT_TEST_DB_NOW": str(meta["pulled_at"] + 5000),
    }
    dead = Config.from_env(dead_env)
    out = io.StringIO()
    monitor.monitor_pass(dead, FakeWorld(dead), out=out)
    assert "db: cct db pull" in out.getvalue() and "served no snapshot" in out.getvalue()


def test_db_31c_a_database_error_in_the_db_sweep_does_not_end_the_sweep(iso, monkeypatch):
    from cct import monitor

    lcfg, _ = _replica_from(iso, _seed(iso, A=["f"]), CCT_SSH=_fake_ssh(iso))
    ran = []
    monkeypatch.setattr(monitor, "_ttl_sweep", lambda *a: ran.append("ttl"))
    for exc in (sqlite3.OperationalError("database is locked"), OSError(28, "No space left")):

        def boom(*a, _exc=exc, **kw):
            raise _exc

        monkeypatch.setattr(dbq, "drain", boom)
        out = io.StringIO()
        monitor.monitor_pass(lcfg, FakeWorld(lcfg), out=out)
        assert "db:" in out.getvalue()
    assert ran == ["ttl", "ttl"]  # the TTL sweep after the db sweep still ran both times


def test_db_32_the_registry_help_and_dispatch_cover_org_and_db(iso):
    from cct import cli, commands

    assert {"org", "db"} <= set(commands.known_subcommands())
    assert {"org", "db"} <= set(cli._DISPATCH) and "_dbq-drain" in cli._DISPATCH
    assert "_dbq-drain" in cli._PINNED
    rendered = commands.render_subcommands()
    assert "cct org " in rendered and "cct db " in rendered and "_dbq-drain" not in rendered
    assert "cct db " in iso.run("--help", check=0).stdout
    r = iso.run("db", "--help", check=0)
    assert "cct db" in r.stdout and "status" in r.stdout
    # the typo guard knows the new verb: a near-miss is refused, never spawned
    r = iso.run("dbb", "status")
    assert r.returncode != 0 and "db" in r.stderr


# ── cct-db (a): a pull streams, it never holds the snapshot ─────────────────────────────
def _pad_primary(pcfg, mib):
    """Make the primary `mib` MiB bigger with an extra table (quick_check still ok)."""
    con = sqlite3.connect(db.primary_path(pcfg))
    try:
        con.execute("CREATE TABLE pad (b BLOB)")
        con.execute("INSERT INTO pad VALUES (randomblob(?))", (mib << 20,))
        con.commit()
    finally:
        con.close()


def test_dbs_01_a_streamed_pull_installs_byte_identical_content(iso):
    pcfg = _seed(iso, A=["f", "g"], B=["h"])
    _pad_primary(pcfg, 3)
    lcfg = _lcfg(iso, _fake_ssh(iso))
    meta = db.pull(lcfg, out=io.StringIO())
    want = db.snapshot_bytes(pcfg)  # what the old in-memory path installed
    got = open(db.replica_path(lcfg), "rb").read()
    assert len(got) >= 3 << 20
    assert hashlib.sha256(got).hexdigest() == hashlib.sha256(want).hexdigest() == meta["sha256"]
    assert got == want  # byte-for-byte
    con = sqlite3.connect(f"file:{db.replica_path(lcfg)}?mode=ro", uri=True)
    try:
        assert con.execute("SELECT org FROM orgs ORDER BY org").fetchall() == [("A",), ("B",)]
    finally:
        con.close()
    assert [f for f in os.listdir(lcfg.db_dir) if f.startswith(".pull.")] == []  # no temp left


def test_dbs_02_neither_end_holds_the_snapshot_in_memory(iso, monkeypatch):
    import tracemalloc

    pcfg = _seed(iso, A=["f"])
    _pad_primary(pcfg, 24)
    size = os.path.getsize(db.primary_path(pcfg))

    class Sink:  # stdout.buffer that only counts
        n = 0

        def write(self, b):
            self.n += len(b)

        def flush(self):
            pass

    out = Sink()
    monkeypatch.setattr(sys, "stdout", types.SimpleNamespace(buffer=out, flush=lambda: None))
    tracemalloc.start()
    assert dbcli._db_snapshot(pcfg, {"--stdout": True}) == 0
    primary_peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    monkeypatch.undo()
    assert out.n > 24 << 20 and size > 24 << 20
    assert primary_peak < 8 << 20, primary_peak  # was ~ the whole snapshot (>24 MiB, twice)
    lcfg = _lcfg(iso, _fake_ssh(iso))
    tracemalloc.start()
    db.pull(lcfg, out=io.StringIO())
    replica_peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    assert os.path.getsize(db.replica_path(lcfg)) >= 24 << 20
    assert replica_peak < 8 << 20, replica_peak


def test_dbs_03_the_sink_refuses_garbage_and_truncation(iso, monkeypatch):
    from cct import remote

    monkeypatch.setattr(db, "FULL_BACKOFF_S", 0.0)  # this test fails many pulls in a row
    pcfg = _seed(iso, A=["f"])
    lcfg = _lcfg(iso, _fake_ssh(iso))
    good = db.snapshot_bytes(pcfg)
    hdr = db.snapshot_header(pcfg, good)

    def stream(chunks, rc=0, err=b""):
        def run(cfg, host, args, *, deadline, sink):
            for c in chunks:
                sink(c)
            return rc, err

        monkeypatch.setattr(remote, "run_io_stream", run)

    def pull_err(**kw):
        with pytest.raises(CctError) as e:
            db.pull(lcfg, out=io.StringIO(), **kw)
        return str(e.value)

    stream([b"x" * 70000])  # no newline inside 64 KiB, then more
    assert "unreadable snapshot header" in pull_err()
    stream([b"not json\n", b"body"])
    assert "unreadable snapshot header" in pull_err()
    stream([b'["a list"]\n', b"body"])
    assert "unreadable snapshot header" in pull_err()
    h = json.dumps(hdr).encode() + b"\n"
    stream([h, good[:-10]])  # truncated body
    assert "bytes, header says" in pull_err()
    stream([h, b"\x00" + good[1:]])  # same size, wrong content
    assert "sha256 mismatch" in pull_err()
    stream([h[:5], h[5:], good[:100], good[100:]])  # header and body split across chunks: fine
    assert db.pull(lcfg, out=io.StringIO())["sha256"] == hdr["sha256"]
    stream([], rc=3, err=b"boom\nlast line\n")
    assert "served no snapshot (last line)" in pull_err()
    stream([], rc=3)
    assert "served no snapshot (rc 3)" in pull_err()
    stream([], rc=3)
    assert "cct db pull` once it is reachable" in pull_err(bootstrap=True)
    assert [f for f in os.listdir(lcfg.db_dir) if f.startswith(".pull.")] == []

    def hang(cfg, host, args, *, deadline, sink):
        raise CctError("slow", 3)

    monkeypatch.setattr(remote, "run_io_stream", hang)
    assert "no replica yet and the primary" in pull_err(bootstrap=True)
    assert "slow" in pull_err()


def test_dbs_04_run_io_stream_chunks_deadline_and_stderr(iso, monkeypatch):
    from cct import remote

    cfg = _lcfg(iso)

    def fake(cmd):
        monkeypatch.setattr(remote, "ssh_argv", lambda c, h, a: [sys.executable, "-c", cmd])

    got = []
    fake(
        "import sys; sys.stdout.buffer.write(b'a' * 3000000); "
        "sys.stderr.write('E' * 70000 + 'tail'); sys.exit(7)"
    )
    rc, err = remote.run_io_stream(cfg, "h", ["x"], deadline=30, sink=got.append)
    assert rc == 7 and sum(map(len, got)) == 3000000 and len(got) >= 2  # chunked
    assert len(err) <= 65536 and err.endswith(b"tail")
    fake("import time; time.sleep(30)")
    t0 = time.monotonic()
    with pytest.raises(CctError, match=r"gave no answer.*within 1s \(CCT_DB_DEADLINE\)"):
        remote.run_io_stream(cfg, "h", ["x"], deadline=1, sink=got.append)
    assert time.monotonic() - t0 < 10
    fake("print('hi')")
    assert (
        remote.run_io_stream(cfg, "h", ["x"], deadline=0, sink=got.append)[0] == 0
    )  # 0 = unbounded

    def boom(b):
        raise RuntimeError("sink died")

    fake("import time; print('x', flush=True); time.sleep(30)")
    t0 = time.monotonic()
    with pytest.raises(RuntimeError, match="sink died"):
        remote.run_io_stream(cfg, "h", ["x"], deadline=0, sink=boom)
    assert time.monotonic() - t0 < 10  # the child was killed, not waited for


def test_dbs_05_a_failed_vacuum_leaves_no_snapshot_file(iso, monkeypatch):
    pcfg = _seed(iso, A=["f"])
    tmp = os.path.join(pcfg.db_dir, f".snap.{os.getpid()}.sqlite")

    class Con:
        def execute(self, sql, params):
            open(params[0], "wb").write(b"half")
            raise sqlite3.OperationalError("disk full")

        def close(self):
            pass

    monkeypatch.setattr(db, "_connect_ro", lambda *a, **k: Con())
    with pytest.raises(sqlite3.OperationalError, match="disk full"):
        db.snapshot_file(pcfg)
    assert not os.path.exists(tmp)


def test_dbs_05_a_failed_full_pull_backs_off_exponentially_and_a_success_clears_it(
    iso, monkeypatch
):
    from cct import remote

    pcfg = _seed(iso, A=["f"])
    ssh = _fake_ssh(iso)
    lcfg = _lcfg(iso, ssh)
    db.pull(lcfg, out=io.StringIO())
    clock = [db._now(lcfg)]
    monkeypatch.setattr(db, "_now", lambda _c: clock[0])
    real = remote.run_io_stream
    calls = []

    def dead(cfg, host, args, *, deadline, sink):
        calls.append(args)
        raise CctError("slow", 3)

    monkeypatch.setattr(remote, "run_io_stream", dead)
    opts = {"out": io.StringIO()}
    with pytest.raises(CctError, match="slow"):  # 1st full fails (a bootstrap-free forced full)
        db._full_with_backoff(lcfg, "h", 1.0, "/nonexistent/x", False)
    rec = json.loads(open(db._backoff_path(lcfg)).read())
    assert rec["fails"] == 1 and rec["until"] == clock[0] + db.FULL_BACKOFF_S
    # a pull whose incremental cannot help (digest mismatch -> full) is now refused, no network
    monkeypatch.setitem(lcfg.env, "CCT_DB_FULL_EVERY_S", "1")
    clock[0] += 100
    before = len(calls)
    with pytest.raises(CctError, match="backing off"):
        db.pull(lcfg, **opts)
    assert len(calls) == before  # not even the incremental hop: eligible() said no, backoff said no
    with pytest.raises(CctError, match="slow"):  # --full overrides the backoff, fails again
        db.pull(lcfg, force_full=True, **opts)
    assert json.loads(open(db._backoff_path(lcfg)).read())["fails"] == 2
    assert (
        json.loads(open(db._backoff_path(lcfg)).read())["until"] == clock[0] + 2 * db.FULL_BACKOFF_S
    )
    for _ in range(12):  # capped
        with pytest.raises(CctError, match="slow"):
            db.pull(lcfg, force_full=True, **opts)
    assert json.loads(open(db._backoff_path(lcfg)).read())["until"] == (
        clock[0] + db.FULL_BACKOFF_MAX_S
    )
    monkeypatch.setattr(remote, "run_io_stream", real)
    clock[0] += db.FULL_BACKOFF_MAX_S + 1  # backoff over: the full runs, succeeds, clears it
    db.pull(lcfg, **opts)
    assert not os.path.exists(db._backoff_path(lcfg))


def test_dbs_06_the_full_snapshot_travels_gzipped_and_installs_identically(iso, monkeypatch):
    import zlib

    from cct import remote

    pcfg = _seed(iso, A=["f"])
    lcfg = _lcfg(iso, _fake_ssh(iso))
    meta = db.pull(lcfg, out=io.StringIO())  # the real hop: `db snapshot --stdout --gzip`
    assert any(h["cmd"].endswith("snapshot --stdout --gzip") for h in _hops(iso))
    assert meta["sha256"] == db.snapshot_header(pcfg, db.snapshot_bytes(pcfg))["sha256"]
    con = sqlite3.connect(db.replica_path(lcfg))
    assert con.execute("SELECT COUNT(*) FROM org_fleets").fetchone()[0] >= 1
    con.close()
    # synthetic streams: gzip body (split anywhere), corrupt gzip, truncated gzip, wire < file
    good = db.snapshot_bytes(pcfg)
    hdr = db.snapshot_header(pcfg, good) | {"encoding": "gzip"}
    comp = zlib.compressobj(3, zlib.DEFLATED, 31)
    gz = comp.compress(good) + comp.flush()
    assert len(gz) < len(good)
    h = json.dumps(hdr).encode() + b"\n"

    def stream(chunks):
        def run(cfg, host, args, *, deadline, sink):
            for c in chunks:
                sink(c)
            return 0, b""

        monkeypatch.setattr(remote, "run_io_stream", run)

    def pull_err():
        with pytest.raises(CctError) as e:
            db.pull(lcfg, out=io.StringIO(), force_full=True)
        return str(e.value)

    stream([h + gz[:7], gz[7:50], gz[50:]])
    assert db.pull(lcfg, out=io.StringIO(), force_full=True)["sha256"] == hdr["sha256"]
    stream([h, gz[:-20]])  # killed mid-stream: fewer bytes than the header says
    assert "bytes, header says" in pull_err()
    stream([h, b"\x00" * 64 + gz])  # not a gzip stream at all
    assert "bytes, header says" in pull_err()
    stream([h, good])  # header says gzip, body is plain: refused, never installed
    assert "bytes, header says" in pull_err()
    assert [f for f in os.listdir(lcfg.db_dir) if f.startswith(".pull.")] == []


def test_dbs_07_the_snapshot_verb_answers_plain_without_the_flag(iso, capsysbinary):
    import hashlib

    from cct import dbcli

    pcfg = _seed(iso, A=["f"])
    assert dbcli.cmd_db(pcfg, ["snapshot", "--stdout"]) == 0
    head, _, body = capsysbinary.readouterr().out.partition(b"\n")
    hdr = json.loads(head)
    assert "encoding" not in hdr and hdr["bytes"] == len(body)
    assert hashlib.sha256(body).hexdigest() == hdr["sha256"]


def _cut_after(monkeypatch, n):
    """Make the next full-pull hops die (like a deadline kill) after n bytes of stream."""
    from cct import remote

    real = remote.run_io_stream

    def run(cfg, host, args, *, deadline, sink):
        got = [0]

        def limited(chunk):
            take = chunk[: max(0, n - got[0])]
            got[0] += len(take)
            sink(take)  # an empty chunk is a no-op for the sink
            if len(take) < len(chunk):
                raise CctError("slow", 3)  # the deadline fired mid-stream

        return real(cfg, host, args, deadline=deadline, sink=limited)

    monkeypatch.setattr(remote, "run_io_stream", run)
    return real


def test_dbs_08_a_killed_full_pull_resumes_instead_of_restarting(iso, monkeypatch):
    from cct import remote

    pcfg = _seed(iso, A=["f"] + [f"g{i}" for i in range(40)])
    ssh = _fake_ssh(iso)
    lcfg = _lcfg(iso, ssh)
    db.pull(lcfg, out=io.StringIO())  # a replica exists: failed fulls back off
    real = _cut_after(monkeypatch, 1500)  # header + a few hundred compressed bytes, then killed
    with pytest.raises(CctError, match="slow"):
        db.pull(lcfg, out=io.StringIO(), force_full=True)
    tok, have = db._partial(lcfg)
    assert 0 < have < 1500 and len(tok) == 32
    assert os.path.exists(db._backoff_path(lcfg))  # the failure backs off, the partial is exempt
    seen, wire = [], []

    def spy(cfg, host, args, *, deadline, sink):
        seen.append(args)

        def count(chunk):
            wire.append(len(chunk))
            sink(chunk)

        return real(cfg, host, args, deadline=deadline, sink=count)

    monkeypatch.setattr(remote, "run_io_stream", spy)
    # no --full, no incremental (so a full is needed): a partial is never held by the backoff
    meta = db.pull(_lcfg(iso, ssh, CCT_DB_PULL_INCREMENTAL="0"), out=io.StringIO())
    snap = [a for a in seen if "snapshot" in a][0]  # (the rows-since hop ran first, as always)
    assert snap[-4:] == ["--resume", tok, "--offset", str(have)]
    assert sum(wire) < len(db.snapshot_bytes(pcfg))  # the rest of the compressed bytes only
    assert meta["sha256"] and db._partial(lcfg) is None
    con = sqlite3.connect(db.replica_path(lcfg))
    assert con.execute("SELECT COUNT(*) FROM org_fleets").fetchone()[0] >= 41
    con.close()
    assert not [f for f in os.listdir(lcfg.db_dir) if f.startswith(".snapshot-partial")]
    _cut_after(monkeypatch, 1 << 40)  # a limit the stream never reaches: it just passes through
    assert db.pull(lcfg, out=io.StringIO(), force_full=True)["sha256"]


def test_dbs_09_a_resume_the_primary_cannot_honour_restarts_cleanly(iso, monkeypatch, capsysbinary):
    from cct import dbcli, remote

    pcfg = _seed(iso, A=["f"])
    lcfg = _lcfg(iso, _fake_ssh(iso))
    real = _cut_after(monkeypatch, 1200)
    with pytest.raises(CctError, match=r"^slow$"):
        db.pull(lcfg, out=io.StringIO(), force_full=True)
    assert db._partial(lcfg) is not None
    pdir = os.path.dirname(db.primary_path(pcfg))
    for f in os.listdir(pdir):  # the primary lost its stage (restart / expiry)
        if f.startswith(".snapstage-"):
            os.unlink(os.path.join(pdir, f))
    monkeypatch.setattr(remote, "run_io_stream", real)
    assert db.pull(lcfg, out=io.StringIO())["sha256"]  # restarts from zero, installs
    assert db._partial(lcfg) is None
    assert db.staged(pcfg, "not-a-token") is None and db.staged(pcfg, "0" * 32) is None
    # a partial older than the replica's TTL is not used
    gz, meta = db._partial_paths(lcfg)
    with open(gz, "wb") as fh:
        fh.write(b"\x00" * 50)
    with open(meta, "w") as fh:
        json.dump({"token": "a" * 32}, fh)
    assert db._partial(lcfg) is not None
    os.utime(gz, (1, 1))
    assert db._partial(lcfg) is None
    os.utime(gz, None)
    assert db.pull(lcfg, out=io.StringIO(), force_full=True)["sha256"]  # unknown token: fresh
    assert db._partial(lcfg) is None
    # saved bytes that do not inflate are dropped, never resumed again
    token, _h = db.stage_snapshot(pcfg)
    with open(gz, "wb") as fh:
        fh.write(b"\x00" * 50)
    with open(meta, "w") as fh:
        json.dump({"token": token}, fh)
    with pytest.raises(CctError, match="bytes, header says"):
        db.pull(lcfg, out=io.StringIO(), force_full=True)
    assert db._partial(lcfg) is None
    # an offset past the staged file is not served: a fresh snapshot instead
    args = ["snapshot", "--stdout", "--gzip", "--resume", token, "--offset", "999999999"]
    assert dbcli.cmd_db(pcfg, args) == 0
    capsysbinary.readouterr()
    # a valid token + offset serves exactly the rest of the staged file, same header otherwise
    assert dbcli.cmd_db(pcfg, ["snapshot", "--stdout", "--gzip", "--resume", token]) == 0
    whole = capsysbinary.readouterr().out
    assert (
        dbcli.cmd_db(pcfg, ["snapshot", "--stdout", "--gzip", "--resume", token, "--offset", "7"])
        == 0
    )
    rest = capsysbinary.readouterr().out
    h1, _, b1 = whole.partition(b"\n")
    h2, _, b2 = rest.partition(b"\n")
    assert json.loads(h1)["offset"] == 0 and json.loads(h2)["offset"] == 7
    assert json.loads(h1)["token"] == json.loads(h2)["token"] == token and b2 == b1[7:]
    # an expired stage is not served and the next stage reaps it
    gz, meta_p = db._stage_paths(pcfg, token)
    os.utime(gz, (1, 1))
    os.utime(meta_p, (1, 1))
    assert db.staged(pcfg, token) is None
    db.stage_snapshot(pcfg)
    assert not os.path.exists(gz) and not os.path.exists(meta_p)
    assert os.path.isfile(os.path.join(pdir, db.STAGE_ARCHIVE, os.path.basename(gz).lstrip(".")))


def test_dbs_10_replicas_share_a_fresh_stage_and_expired_ones_are_moved_not_deleted(iso):
    """Fable review 4 #10: N replicas falling back at once cost ONE staged snapshot."""
    pcfg = _seed(iso, A=["f"])
    pdir = os.path.dirname(db.primary_path(pcfg))
    t1, h1 = db.stage_snapshot(pcfg)
    t2, h2 = db.stage_snapshot(pcfg)
    assert t1 == t2 and h1 == h2  # same primary state, young: served again, no second file
    stages = [f for f in os.listdir(pdir) if f.startswith(".snapstage-") and f.endswith(".gz")]
    assert len(stages) == 1
    db.apply(
        pcfg, [_op(pcfg, "add-fleet", org="A", fleet="n1")]
    )  # the primary moved on: a stale stage is never served
    t3, h3 = db.stage_snapshot(pcfg)
    assert t3 != t1 and h3["seq"] > h1["seq"]
    gz1, js1 = db._stage_paths(pcfg, t1)  # t1 is now stale but not yet old
    os.utime(gz1, (1, 1))  # expired: the next stage MOVES it to the archive directory
    os.utime(js1, (1, 1))
    db.apply(pcfg, [_op(pcfg, "add-fleet", org="A", fleet="n2")])
    t4, _h4 = db.stage_snapshot(pcfg)
    assert t4 not in (t1, t3)
    assert not os.path.exists(gz1)
    kept = os.path.join(pdir, db.STAGE_ARCHIVE, os.path.basename(gz1).lstrip("."))
    assert os.path.getsize(kept) == h1["wire_bytes"]  # the bytes are all still there
    # an old stage is not reused even when the primary has not moved
    gz4, js4 = db._stage_paths(pcfg, t4)
    os.utime(gz4, (time.time() - db.STAGE_REUSE_S - 5,) * 2)
    t5, _h5 = db.stage_snapshot(pcfg)
    assert t5 != t4
    # an unreadable db dir is not a reason to fail the verb
    cfg_bad = Config.from_env({**_primary_env(iso), "CCT_DIR": os.path.join(iso.cct_dir, "none")})
    assert db._reusable_stage(cfg_bad) is None


def test_db_wal_size_limit_a_bloated_wal_shrinks_once_it_is_restarted(iso, monkeypatch):
    """Measured on the fleet primary: a 301 MB WAL file holding 81 live frames. The checkpoint
    (Litestream's job) resets the WAL but SQLite keeps its size unless `journal_size_limit` says
    otherwise. The writer connection sets it, so the next commit after a reset truncates the file.
    A manual checkpoint is never run by cct (Litestream owns it); the test plays Litestream."""
    limit = 128 * 1024
    cfg = _seed(iso, A=[])
    wal = db.primary_path(cfg) + "-wal"
    keeper = sqlite3.connect(db.primary_path(cfg))  # holds the WAL open, as Litestream does
    keeper.execute("PRAGMA wal_autocheckpoint = 0")
    keeper.execute("CREATE TABLE pad (b BLOB)")
    for _ in range(40):
        keeper.execute("INSERT INTO pad VALUES (randomblob(65536))")
        keeper.commit()
    keeper.execute("DELETE FROM pad")
    keeper.commit()
    assert os.path.getsize(wal) > 8 * limit  # bloated: ~2.6 MB of WAL
    # control: no limit (SQLite's default) - checkpoint, restart by a write: the file stays big
    monkeypatch.setattr(db, "WAL_SIZE_LIMIT", -1)
    keeper.execute("PRAGMA wal_checkpoint(PASSIVE)")
    db.apply(cfg, [_op(cfg, "add", org="Y")])
    assert os.path.getsize(wal) > 8 * limit
    # with the limit: the same sequence ends with the file trimmed, and every write stands
    monkeypatch.setattr(db, "WAL_SIZE_LIMIT", limit)
    keeper.execute("PRAGMA wal_checkpoint(PASSIVE)")
    db.apply(cfg, [_op(cfg, "add", org="Z")])
    assert os.path.getsize(wal) <= limit
    assert _q(cfg, "SELECT COUNT(*) FROM orgs WHERE org IN ('Y', 'Z')") == [(2,)]
    keeper.close()


def test_db_13c_restore_keeps_the_wal_with_the_primary_it_moves_aside(iso):
    """Fable review 2026-12-08: the aside copy is the safety net, and it lost every commit since
    the last checkpoint (Litestream owns checkpointing, so up to WAL_SIZE_LIMIT of them): the
    main file was renamed and its `-wal` deleted. The WAL now goes aside with it."""
    pcfg = _pcfg(iso)
    p = db.init(pcfg)
    add = lambda org: db.make_op(pcfg, "orgs", "add", {"org": org}, writer="t@h")  # noqa: E731
    db.apply(pcfg, [add("A")])
    older = os.path.join(iso.state_dir, "older.sqlite")
    with open(older, "wb") as fh:
        fh.write(db.snapshot_bytes(pcfg))  # seq 1: the state the restore goes back to
    hold = sqlite3.connect(p)  # Litestream's stand-in: a reader that keeps the WAL un-checkpointed
    try:
        hold.execute("PRAGMA wal_autocheckpoint = 0")
        hold.execute("BEGIN")
        hold.execute("SELECT COUNT(*) FROM ops").fetchone()
        for i in range(5):
            db.apply(pcfg, [add(f"B{i}")])
        assert os.path.getsize(p + "-wal") > 0
        aside = db.restore_from_file(pcfg, older)
    finally:
        hold.close()
    assert os.path.isfile(aside + "-wal") and not os.path.exists(aside + "-shm")
    con = sqlite3.connect(f"file:{aside}?mode=ro", uri=True)
    try:
        assert con.execute("SELECT MAX(seq) FROM ops").fetchone()[0] == 6  # all six commits kept
    finally:
        con.close()
    con = db.open_read(pcfg)
    try:
        assert db._max_seq(con) == 1  # and the restored primary is the older state, WAL mode
        assert con.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    finally:
        con.close()


@pytest.fixture(autouse=True)
def _no_litestream_confirm_wait(monkeypatch):
    """A restarted fake unit writes nothing: do not wait out the confirm window in these tests."""
    monkeypatch.setattr(db, "LITESTREAM_CONFIRM_S", 0.0)


def test_db_13e_restore_stops_and_restarts_the_litestream_unit_when_it_runs(iso, monkeypatch):
    """The unit file promises it; the code never touched it, so Litestream kept the old inode."""
    pcfg = Config.from_env({**_primary_env(iso), "CCT_DB_LITESTREAM_DIR": iso.state_dir})
    p = db.init(pcfg)
    older = os.path.join(iso.state_dir, "older13e.sqlite")
    with open(older, "wb") as fh:
        fh.write(db.snapshot_bytes(pcfg))
    calls = []

    def fake(*args):
        calls.append((args[0], os.path.exists(p)))
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(db, "_systemctl", fake)
    db.restore_from_file(pcfg, older)
    assert [c[0] for c in calls] == ["is-active", "stop", "start"]
    # a unit that is not active is left alone
    calls.clear()

    def idle(*a):
        calls.append(a[0])
        return subprocess.CompletedProcess(a, 3, "", "")

    monkeypatch.setattr(db, "_systemctl", idle)
    db.restore_from_file(pcfg, older)
    assert calls == ["is-active"]
    # active but cannot be stopped: refuse before touching the primary
    before = open(p, "rb").read()

    def stuck(*a):
        return subprocess.CompletedProcess(a, 0 if a[0] == "is-active" else 1, "", "busy")

    monkeypatch.setattr(db, "_systemctl", stuck)
    with pytest.raises(CctError, match=r"cannot stop cct-litestream\.service"):
        db.restore_from_file(pcfg, older)
    assert open(p, "rb").read() == before
    # no Litestream configured on this host: systemctl is never asked
    plain = _pcfg(iso)
    monkeypatch.setattr(db, "_systemctl", lambda *a: pytest.fail("asked systemctl"))
    db.restore_from_file(plain, older)


def test_db_13f_litestream_pause_edges(iso, monkeypatch, capsys):
    """The systemctl wrapper, a missing systemctl, and a unit that does not start again."""
    ran = []
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda argv, **kw: ran.append(argv) or subprocess.CompletedProcess(argv, 0, "", ""),
    )
    monkeypatch.setattr(db, "_systemctl", _REAL_SYSTEMCTL)  # conftest fakes it for every test
    monkeypatch.setattr(db, "_journalctl", _REAL_JOURNALCTL)
    assert db._systemctl("is-active", "x").returncode == 0
    assert ran == [["systemctl", "--user", "is-active", "x"]]
    assert db._journalctl("-u", "x").returncode == 0
    assert ran[-1] == ["journalctl", "--user", "-u", "x"]
    pcfg = Config.from_env({**_primary_env(iso), "CCT_DB_LITESTREAM_DIR": iso.state_dir})

    def no_systemctl(*a):
        raise FileNotFoundError("systemctl")

    monkeypatch.setattr(db, "_systemctl", no_systemctl)
    with db._litestream_paused(pcfg):  # nothing to pause: the body still runs
        pass
    calls = []

    def start_fails(*a):
        calls.append(a[0])
        return subprocess.CompletedProcess(a, 1 if a[0] == "start" else 0, "", "")

    monkeypatch.setattr(db, "_systemctl", start_fails)
    with db._litestream_paused(pcfg):
        pass
    assert calls == ["is-active", "stop", "start"]
    assert "did not start again" in capsys.readouterr().err

    def start_raises(*a):
        if a[0] == "start":
            raise OSError("no bus")
        return subprocess.CompletedProcess(a, 0, "", "")

    monkeypatch.setattr(db, "_systemctl", start_raises)
    with db._litestream_paused(pcfg):
        pass
    assert "cannot start cct-litestream.service: no bus" in capsys.readouterr().err
    # a restore onto a host with no primary yet moves nothing aside
    src = os.path.join(iso.state_dir, "seed13f.sqlite")
    db.init(pcfg)
    with open(src, "wb") as fh:
        fh.write(db.snapshot_bytes(pcfg))
    for suffix in ("", "-wal", "-shm"):
        with contextlib.suppress(FileNotFoundError):
            os.unlink(db.primary_path(pcfg) + suffix)
    assert db.restore_from_file(pcfg, src) == ""


def test_db_13d_restore_from_litestream_finds_the_documented_config_by_itself(iso):
    """Fable review 2026-12-08: without --config litestream reads only /etc/litestream.yml, and
    the install doc puts ours at ~/.config/cct/litestream.yml: the documented restore failed
    "config file not found" on the live primary host. The verb now passes that file when it is
    there; an explicit --config still wins, and with neither nothing is passed (as before)."""
    pcfg = _seed(iso, A=["f"])
    penv = _primary_env(iso)
    src = os.path.join(iso.state_dir, "ls-restore.sqlite")
    with open(src, "wb") as fh:
        fh.write(db.snapshot_bytes(pcfg))
    bindir = os.path.join(iso.state_dir, "lsbin")
    os.makedirs(bindir)
    fake = os.path.join(bindir, "litestream")
    with open(fake, "w", encoding="utf-8") as fh:
        fh.write(
            "#!/bin/sh\n"
            f'echo "$@" > {iso.state_dir}/ls-argv\n'
            'out=""\nwhile [ $# -gt 0 ]; do [ "$1" = -o ] && out=$2; shift; done\n'
            f'cp {src} "$out"\n'
        )
    os.chmod(fake, 0o755)
    env = {**penv, "PATH": bindir + os.pathsep + penv["PATH"]}
    argv = lambda: _read(os.path.join(iso.state_dir, "ls-argv")).split()  # noqa: E731
    _run_trusted(iso, "db", "restore", "--from-litestream", env=env, check=0)
    assert "-config" not in argv()  # no config anywhere: litestream's own default, as before
    yml = os.path.join(pcfg.home, ".config", "cct", "litestream.yml")
    os.makedirs(os.path.dirname(yml))
    with open(yml, "w", encoding="utf-8") as fh:
        fh.write("dbs: []\n")
    _run_trusted(iso, "db", "restore", "--from-litestream", env=env, check=0)
    assert argv()[3:5] == ["-config", yml]
    _run_trusted(iso, "db", "restore", "--from-litestream", "--config", "/c.yml", env=env, check=0)
    assert argv()[3:5] == ["-config", "/c.yml"]


def test_db_26_a_lost_answer_hands_its_row_to_a_drainer_while_the_writer_lives(iso):
    """W3 (c): the rows stay `sent` and rc 9 is raised by a process that is STILL ALIVE, so
    `pending` (which skips live writers' rows) would hide them. They are marked orphan and a
    drain with a working ssh closes them: exactly one row on the primary, not two."""
    pcfg = _seed(iso, A=[])
    slow = _fake_ssh(iso, hang=3.0)
    lcfg, _ = _replica_from(iso, pcfg, CCT_SSH=slow, CCT_DB_DEADLINE="1")
    op = _op(lcfg, "add-fleet", org="A", fleet="lost")
    with pytest.raises(CctError) as e:
        dbq.write_through(lcfg, [op], out=io.StringIO())
    assert e.value.exit_code == 9
    (row,) = dbq.pending(lcfg, "orgs")  # THIS process is alive: only the orphan mark exposes it
    assert row["id"] == op["op_id"] and row["orphan"] is True
    ok = _fake_ssh(iso)
    _wait_drainers(lcfg)  # the detached drainer woken by the orphan mark finishes first
    dbq.drain(Config.from_env(_on_env(iso, ok)), out=io.StringIO())
    assert dbq.pending_count(lcfg) == 0
    assert _q(pcfg, "SELECT COUNT(*) FROM org_fleets WHERE fleet='lost'") == [(1,)]


# ── `db apply` is the human's (raw ops skip every verb's gate) ──────────────────────────
_SETTINGS_ON = {"CCT_DB_STORES": "orgs,settings"}  # off, a refusal would prove nothing


def _raw_ops(cfg):
    """A fleet move out of a capped org, and that org's pids limit raised."""
    limit = {"scope_kind": "org", "scope": "A", "key": "limits", "value": {"pids": 9000}}
    return [
        _op(cfg, "move-fleet", fleet="f1", org="B"),
        db.make_op(cfg, "settings", "set", limit, writer="tester@here"),
    ]


def _state(cfg):
    fleets = _q(cfg, "SELECT fleet, org FROM org_fleets")
    return ([tuple(r) for r in fleets], _q(cfg, "SELECT COUNT(*) FROM ops")[0][0])


@pytest.mark.parametrize("extra", [{}, {"CCT_ROUTED": "1"}])
@pytest.mark.parametrize(("n", "said"), [(1, "only the human runs this"), (2, "'limits' past")])
def test_db_apply_gate_an_agent_is_refused_and_nothing_changes(iso, extra, n, said):
    cfg = _seed(iso, A=["f1"], B=[])
    before = _state(cfg)
    text = "".join(json.dumps(op) + "\n" for op in _raw_ops(cfg)[:n])
    env = {**_primary_env(iso), **_SETTINGS_ON, "CLAUDECODE": "1", **extra}
    r = subprocess.run(
        [CCT_BIN, "db", "apply", "--stdin"],
        input=text,
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
        check=False,
    )
    assert r.returncode == 2 and said in r.stderr, r.stderr
    assert r.stdout == "" and _state(cfg) == before
    audit = os.path.join(cfg.cct_dir, "isolation-audit.jsonl")
    assert os.path.exists(audit) is (n == 2)  # the gated setting's refusal is on record


def test_db_apply_gate_the_human_applies(iso, monkeypatch, capsys, human_caller):
    cfg = _seed(iso, A=["f1"], B=[])
    text = "".join(json.dumps(op) + "\n" for op in _raw_ops(cfg))
    monkeypatch.setattr("sys.stdin", io.StringIO(text))
    cfg = Config.from_env({**_primary_env(iso), **_SETTINGS_ON})
    assert dbcli._db_apply(cfg, {"--stdin": True}) == 0
    out = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [r.get("outcome") for r in out[:-1]] == ["applied", "applied"]
    assert _state(cfg)[0] == [("f1", "B")]
    assert "9000" in str([tuple(r) for r in _q(cfg, "SELECT body FROM settings")])


@pytest.mark.parametrize("hop_verdict", ["", "not a hop"])
def test_db_apply_gate_only_the_relayed_rule_admits_a_hop(iso, monkeypatch, hop_verdict):
    seen = []
    monkeypatch.setattr(isolation, "_not_human", lambda cfg: "no terminal")
    monkeypatch.setattr(
        modelswitch,
        "_not_human",
        lambda cfg, world: seen.append(cfg.env.get("CCT_ROUTED")) or hop_verdict,
    )
    who = dbcli._raw_ops_refusal(_pcfg(iso))
    assert who == ("no terminal" if hop_verdict else "") and seen == ["1"]


@pytest.mark.parametrize("verb", ["drain", "_dbq-drain", "restore"])
def test_db_apply_gate_an_agent_cannot_ship_a_queue_or_a_file(iso, verb):
    cfg = _seed(iso, A=["f1"], B=[])
    env = {**_primary_env(iso), **_SETTINGS_ON, "CLAUDECODE": "1"}
    pcfg = Config.from_env(env)
    for op in _raw_ops(pcfg):  # rows written by hand, as a dead writer's
        dbq._open(pcfg, op, dbq.MODE_QUEUE)
    before = _state(cfg)
    copy = os.path.join(iso.state_dir, "edited.sqlite")
    shutil.copy(db.primary_path(cfg), copy)
    argv = {"drain": ["db", "drain"], "_dbq-drain": ["_dbq-drain", "--cct-dir", pcfg.cct_dir]}
    r = subprocess.run(
        [CCT_BIN, *argv.get(verb, ["db", "restore", "--from-replica", copy])],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
        check=False,
    )
    assert r.returncode == (0 if verb == "_dbq-drain" else 2), r.stderr
    assert ("held" if verb == "_dbq-drain" else "only the human runs this") in r.stderr
    assert _state(cfg) == before and dbq.pending_count(pcfg) == 2
    assert not [x for x in os.listdir(pcfg.db_dir) if "pre-restore" in x]


def test_db_apply_gate_a_queued_settings_import_in_its_text_form_is_held(iso):
    cfg = _seed(iso, A=["f1"])
    env = {**_primary_env(iso), **_SETTINGS_ON, "CLAUDECODE": "1"}
    pcfg = Config.from_env(env)
    row = {"scope_kind": "org", "scope": "A", "key": "limits", "value": {"pids": 9000}}
    body = json.dumps({"v": 1, "settings": [row]})
    dbq._open(pcfg, db.make_op(pcfg, "settings", "import", {"body": body}, writer="t@h"), "queue")
    r = iso.run("_dbq-drain", "--cct-dir", pcfg.cct_dir, env=env, check=0)
    assert "held" in r.stderr and dbq.pending_count(pcfg) == 1
    assert _q(cfg, "SELECT COUNT(*) FROM settings") == [(0,)]


def test_db_apply_gate_only_the_humans_flag_ships_the_held_rows(iso, human_caller, capsys):
    cfg = Config.from_env({**_primary_env(iso), **_SETTINGS_ON})
    _seed(iso, A=["f1"], B=[])
    move, limit = _raw_ops(cfg)
    for op in (move, limit, _op(cfg, "add-fleet", org="A", fleet="f2")):
        dbq._open(cfg, op, dbq.MODE_QUEUE)
    # the human's own next writes drain both stores first: what an agent wrote there stays held
    orgs.add_fleet(cfg, "A", "f3")
    settings.set_value(cfg, "org", "A", "theme", {"on": True})
    assert dbq.pending_count(cfg) == 2
    capsys.readouterr()
    assert dbcli.cmd_db(cfg, ["drain"]) == 0
    err = capsys.readouterr().err
    assert '  held: ["orgs", "move-fleet", {"fleet": "f1", "org": "B"}] by "' in err
    assert '"key": "limits", "value": {"pids": 9000}}] by "tester@here", 0 s old' in err
    assert "shipped 0 queued" in err and "cct db drain --guarded" in err
    assert sorted(_state(cfg)[0]) == [("f1", "A"), ("f2", "A"), ("f3", "A")]
    assert settings.stored(cfg, "org", "A", "limits") == {}
    assert dbcli.cmd_db(cfg, ["drain", "orgs", "--guarded"]) == 0  # one store at a time, or all
    assert dbq.pending_count(cfg) == 1 and ("f1", "B") in _state(cfg)[0]
    capsys.readouterr()
    assert dbcli.cmd_db(cfg, ["drain", "--guarded"]) == 0
    err = capsys.readouterr().err
    assert 'cct db: shipping: ["settings", "set"' in err and "shipped 1 queued" in err
    assert settings.stored(cfg, "org", "A", "limits") == {"pids": 9000}


def test_db_apply_gate_the_flag_on_an_ssh_hop_is_still_judged(iso, monkeypatch, capsys):
    """`--guarded` from a caller let in as a hop is not the human: the raw row is refused."""
    cfg = Config.from_env({**_primary_env(iso), **_SETTINGS_ON})
    _seed(iso, A=["f1"], B=[])
    dbq._open(cfg, _raw_ops(cfg)[1], dbq.MODE_QUEUE)
    monkeypatch.setattr(isolation, "_not_human", lambda c: "an agent pane")
    monkeypatch.setattr(dbcli, "_raw_ops_refusal", lambda c: "")
    assert dbcli.cmd_db(cfg, ["drain", "--guarded"]) == 0
    assert "judged it by other settings" in capsys.readouterr().err
    assert settings.stored(cfg, "org", "A", "limits") == {}


def test_db_apply_gate_a_held_line_shows_the_whole_batch_and_no_control_character(iso):
    cfg = _seed(iso, A=["f1"], B=[])
    ops = [_op(cfg, "move-fleet", fleet="f1", org="B"), _op(cfg, "add-fleet", org="A", fleet="f2")]
    for op in ops:
        dbq._open(cfg, {**op, "writer": "x\x1b[2K"}, dbq.MODE_QUEUE, {"batch": "b", "batch_n": 2})
    dbq._open(cfg, _op(cfg, "add-fleet", org="A", fleet="f3"), dbq.MODE_QUEUE)  # not held
    dbq._open(cfg, {**ops[0], "op_id": "short"}, dbq.MODE_QUEUE)  # never ships
    lines = dbq.held(cfg)
    assert [json.loads(x.split(" by ")[0])[1] for x in lines] == ["move-fleet", "add-fleet"]
    assert "\\u001b[2K" in lines[0] and "\x1b" not in "".join(lines)


def test_db_apply_gate_a_bad_journal_row_does_not_stop_the_list_or_the_flag(
    iso, capsys, human_caller
):
    cfg = _seed(iso, A=["f1"], B=[])
    hostile = [{"t": t} for t in ("x", math.nan, math.inf, 10**400)] + [{"batch": [1]}]
    for i, bad in enumerate(hostile):
        row = {"op": "open", "t": 1, "mode": "queue", "id": f"{i:032x}"}
        op = {**_op(cfg, "move-fleet", fleet="f1", org="A"), "op_id": row["id"]}
        dbq._append(cfg, "orgs", {**row, "line": op, **bad}, sync=False)
    dbq._open(cfg, _op(cfg, "move-fleet", fleet="f1", org="B"), dbq.MODE_QUEUE)
    assert dbcli.cmd_db(cfg, ["drain"]) == 0
    err = capsys.readouterr().err
    assert err.count("  held: ") == 6 and err.count("age unknown") == 4
    assert '  held: ["orgs", "move-fleet", {"fleet": "f1", "org": "B"}] by "' in err
    assert dbcli.cmd_db(cfg, ["drain", "--guarded"]) == 0
    assert (
        'shipping: ["orgs", "move-fleet", {"fleet": "f1", "org": "B"}]' in capsys.readouterr().err
    )
    assert _state(cfg)[0] == [("f1", "B")]


def test_db_apply_gate_the_flag_names_a_row_added_while_it_drains(
    iso, monkeypatch, capsys, human_caller
):
    cfg = _seed(iso, A=["f1"], B=[])
    cfg = Config.from_env({**_primary_env(iso), **_SETTINGS_ON})
    move, limit = _raw_ops(cfg)
    dbq._open(cfg, move, dbq.MODE_QUEUE)
    late, real = [limit], dbq._ship

    def ship(*a, **kw):
        while late:
            dbq._open(cfg, late.pop(), dbq.MODE_QUEUE)
        return real(*a, **kw)

    monkeypatch.setattr(dbq, "_ship", ship)
    assert dbcli.cmd_db(cfg, ["drain", "--guarded"]) == 0
    err = capsys.readouterr().err
    assert 'shipping: ["orgs", "move-fleet"' in err and 'shipping: ["settings", "set"' in err
    assert "shipped 2 queued" in err and dbq.pending_count(cfg) == 0


def test_db_apply_gate_a_lost_guarded_write_names_the_flag(iso, monkeypatch):
    cfg = _seed(iso, A=["f1"], B=[])
    lost = CctError("no answer", 3)
    lost.lost_answer = True
    monkeypatch.setattr(dbq, "_orphan", lambda c, ops: None)
    for op, hint in ((_raw_ops(cfg)[0], "drain --guarded`"), (_op(cfg, "add"), "drain`")):
        with pytest.raises(CctError, match=f"`cct db {hint} settles it"):
            dbq._close_failed_hop(cfg, [op], lost)


@pytest.mark.parametrize("order", [(0, 1), (1, 0)])
def test_db_apply_gate_a_guarded_row_holds_its_whole_batch(iso, order):
    """A `batch` field in a hand-written row is no way round the hold, and no batch is split."""
    cfg = _seed(iso, A=["f1"], B=[])
    ops = [_op(cfg, "move-fleet", fleet="f1", org="B"), _op(cfg, "add-fleet", org="A", fleet="f2")]
    for i in order:
        dbq._open(cfg, ops[i], dbq.MODE_QUEUE, {"batch": "b" * 32, "batch_n": 2})
    dbq._open(cfg, _op(cfg, "add-fleet", org="A", fleet="f3"), dbq.MODE_QUEUE)
    out = io.StringIO()
    assert dbq.drain(cfg, out=out) == 1 and "1 queued op(s)" in out.getvalue()
    assert sorted(_state(cfg)[0]) == [("f1", "A"), ("f3", "A")]  # the free row went past it
    assert [r["state"] for r in dbq.pending(cfg, "orgs")] == ["open", "open"]
    assert dbq.drain(cfg, out=io.StringIO(), guarded=True) == 2
    assert dbq.pending(cfg, "orgs") == []
    assert sorted(_state(cfg)[0]) == [("f1", "B"), ("f2", "A"), ("f3", "A")]


@pytest.mark.parametrize(
    ("store", "args", "held"),
    [
        ("orgs", ("add-fleet", {}), False),
        ("orgs", ("remove-fleet", {}), True),
        ("orgs", ("set-folder", {}), True),
        ("bus", ("append", {}), False),
        ("settings", ("set", {"key": "theme"}), False),
        ("settings", ("set", {"key": "isolation@dev"}), True),
        ("settings", ("set", {"key": "limits", "body": '{"settings": []}'}), True),
        ("settings", ("import", {"body": '{"settings": [{"key": "theme"}]}'}), False),
        ("settings", ("import", {"body": '{"settings": [{"key": "net"}]}'}), True),
        ("settings", ("import", {"body": '{"settings": 1}'}), True),
        ("settings", ("import", {"body": '{"settings": [1]}'}), True),
        ("settings", ("import", {"body": "not json"}), True),
        ("settings", ("import", {"body": {"settings": []}}), True),  # not text: never the primary's
        ("settings", ("import", {}), True),
    ],
)
def test_db_apply_gate_which_queued_rows_are_held(store, args, held):
    assert dbq._guarded({"store": store, "op": args[0], "args": args[1]}) is held
