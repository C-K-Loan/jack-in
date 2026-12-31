"""Refused-op tombstones are DB history: a prune moves them aside, whatever runs next to it."""

import json
import os
import subprocess
import sys
import time

import pytest

from cct import bus, dbq
from cct.config import Config

OLD = 90_000  # seconds: past the 24 h TTL


@pytest.fixture
def cfg(tmp_path):
    env = {"HOME": str(tmp_path), "CCT_DIR": str(tmp_path / "cct"), "CCT_TEST_MODE": "1"}
    env |= {"CCT_PROFILE": "/nonexistent/refused-kept", "CCT_ROOT": str(tmp_path / "root")}
    c = Config.from_env(env)
    c.ensure_dirs()
    os.makedirs(c.db_queue_dir)
    return c


def _line(ident, age):
    return json.dumps({"id": ident, "t": time.time() - age}).encode() + b"\n"


def _write(cfg, *lines):
    with open(dbq.refused_path(cfg), "ab") as fh:
        fh.writelines(lines)


def _archived(cfg):
    """{archive file name: its bytes}."""
    d = dbq.refused_archive_dir(cfg)
    out = {}
    for name in sorted(os.listdir(d)) if os.path.isdir(d) else []:
        with open(os.path.join(d, name), "rb") as fh:
            out[name] = fh.read()
    return out


def _ids(raw):
    return [json.loads(x)["id"] for x in raw.splitlines()]


def _refuse(cfg, ident):
    op = {"op_id": ident, "store": "orgs", "op": "add", "args": {}, "writer": "w@h"}
    with open(os.devnull, "w") as out:
        dbq._tombstone(cfg, op, {"detail": "no"}, out)


def test_rk_01_old_tombstones_and_junk_move_aside_byte_for_byte(cfg):
    assert dbq.prune_refused(cfg) == 0  # no file at all
    new, old, junk = _line("new", 0), _line("old", OLD), b"torn {\n[]\n"
    _write(cfg, new, junk)
    assert dbq.prune_refused(cfg) == 0 and _archived(cfg) == {}  # nothing is due
    _write(cfg, old)
    assert dbq.prune_refused(cfg) == 1
    assert list(_archived(cfg).values()) == [junk + old]
    assert [r["id"] for r in dbq.refused_rows(cfg)] == ["new"]  # live readers skip the archive
    assert dbq.stores(cfg) == []


def test_rk_02_two_prunes_in_one_second_never_share_a_file(cfg, monkeypatch):
    frozen = time.gmtime(0)
    monkeypatch.setattr(dbq.time, "gmtime", lambda *_a: frozen)
    for n in range(3):
        _write(cfg, _line(f"t{n}", OLD))
        assert dbq.prune_refused(cfg) == 1
        assert not os.path.exists(dbq.refused_path(cfg))
    got = {name: _ids(raw) for name, raw in _archived(cfg).items()}
    assert got == {
        "refused.19700101T000000Z.jsonl": ["t0"],
        "refused.19700101T000000Z-2.jsonl": ["t1"],
        "refused.19700101T000000Z-3.jsonl": ["t2"],
    }


def test_rk_03_an_archive_that_cannot_be_written_leaves_the_live_file(cfg):
    _write(cfg, _line("old", OLD))
    with open(dbq.refused_archive_dir(cfg), "w"):
        pass  # a file where the folder goes
    with pytest.raises(OSError, match="refused-archive"):
        dbq.prune_refused(cfg)
    assert [r["id"] for r in dbq.refused_rows(cfg)] == ["old"]


def test_rk_04_a_refusal_that_waited_for_a_prune_lands_in_the_new_file(cfg, monkeypatch):
    monkeypatch.setattr(bus, "log_message", lambda *_a, **_k: None)
    _write(cfg, _line("old", OLD))
    real, looks = dbq._same_inode, []

    def pruned_while_waiting(fd, p):
        looks.append(p)
        if len(looks) == 1:  # the prune had the lock first and took the file away
            os.rename(p, p + ".gone")
        return real(fd, p)

    monkeypatch.setattr(dbq, "_same_inode", pruned_while_waiting)
    _refuse(cfg, "late")
    assert [r["id"] for r in dbq.refused_rows(cfg)] == ["late"] and len(looks) == 2


# three processes record refusals (their clock 25 h back, so each is due at once), three prune
WORKER = """
import contextlib, json, os, sys, time
from cct import bus, dbq
from cct.config import Config
cfg = Config.from_env(dict(os.environ))
bus.log_message = lambda *a, **k: None
who, n, moved = sys.argv[1], 200, 0
real = time.time
print("ready", flush=True)
sys.stdin.readline()
for i in range(n):
    if who.startswith("w"):
        time.time = lambda: real() - 90000
        op = {"op_id": f"{who}-{i}", "store": "orgs", "op": "add", "args": {}, "writer": "w@h"}
        dbq._tombstone(cfg, op, {"detail": "no"}, sys.stderr)
    else:
        moved += dbq.prune_refused(cfg)
print(moved)
"""


def test_rk_05_parallel_prunes_and_refusals_lose_and_double_nothing(cfg):
    _write(cfg, *(_line(f"seed-{n}", OLD) for n in range(200)))
    repo = os.path.dirname(os.path.dirname(os.path.abspath(dbq.__file__)))
    env = {**cfg.env, "PATH": os.environ["PATH"], "PYTHONPATH": repo}
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", WORKER, who],
            cwd=repo,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        for who in ("w0", "w1", "w2", "p0", "p1", "p2")
    ]
    for p in procs:
        assert p.stdout.readline() == b"ready\n"
    for p in procs:
        p.stdin.write(b"go\n")
        p.stdin.flush()
    moved = sum(int(p.communicate(timeout=90)[0]) for p in procs)
    want = [f"seed-{n}" for n in range(200)] + [f"w{w}-{n}" for w in range(3) for n in range(200)]
    kept = [i for raw in _archived(cfg).values() for i in _ids(raw)]
    live = [r["id"] for r in dbq.refused_rows(cfg)]
    lost = set(want) - set(kept + live)
    assert not lost, f"{len(lost)} of {len(want)} tombstones lost"
    assert sorted(kept + live) == sorted(want) and moved == len(kept) > 0
