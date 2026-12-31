"""W9 on the REAL cct: many `cct x`, wakes and `cct archive x` of ONE name at the same moment.

formal/identity.py proves the spawn lock on a model. This file races the real commands in the
test sandbox (own tmux socket, dummy engine, file mode) and checks the model's two properties on
what is actually on disk and in tmux afterwards:
  one_session    a name has at most one tmux session and one engine launch per round
  uuid_agrees    the running engine was launched with the uuid the mapping names
  live_is_owned  a live session has an active mapping and is not in the archive
  honest         every command answered 0, or refused with a reason (never a traceback)
DEEP only (real tmux, about 60 cct runs): `python3 -m formal` runs `run()`, which starts pytest
on this file with the suite's own sandbox fixtures. Never part of the PR gate.

Run: python3 -m formal.spawn_chaos
"""

from __future__ import annotations

import os
import random
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

ROUNDS = int(os.environ.get("CCT_FORMAL_CHAOS_ROUNDS", "6"))
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _race(iso, calls, seed):
    """Start every call at (almost) the same moment; a seeded stagger of 0 to 40 ms moves the
    interleaving from round to round."""
    rng = random.Random(seed)
    delays = [rng.choice((0.0, 0.0, 0.005, 0.02, 0.04)) for _ in calls]

    def one(args, delay):
        import time

        time.sleep(delay)
        return iso.run(*args, timeout=120)

    with ThreadPoolExecutor(max_workers=len(calls)) as pool:
        return [f.result() for f in [pool.submit(one, c, d) for c, d in zip(calls, delays)]]


def _check(iso, name, results, launches_before):
    said = [(r.args[1:], r.returncode, r.stderr.strip()[-300:]) for r in results]
    for r in results:
        assert "Traceback" not in r.stderr, said
        assert r.returncode == 0 or r.stderr.strip(), said  # honest: a refusal says why
    live = iso.live_sessions().count(name)
    assert live <= 1, said  # one_session
    new = [x["sid"] for x in iso.dummy_launches()][launches_before:]
    assert len(new) <= 1, (new, said)  # one engine start per round, whoever won
    m = iso.read_mapping(name) if os.path.isfile(iso.mapping_path(name)) else None
    from cct import mapping

    archived = name in mapping.archived_names(iso.cfg)
    if live:
        assert m and not archived, ("live_is_owned", m, archived, said)
        if new:
            assert m.get("uuid") == new[0], ("uuid_agrees", m.get("uuid"), new, said)
    return live, archived, said


def test_chaos_fresh_spawns(iso):
    """Four `cct x` of a FREE name at once: one starts it, three join it, the uuid is one."""
    for k in range(ROUNDS):
        name = iso.name(f"w9cf{k}")
        before = len(iso.dummy_launches())
        rs = _race(iso, [(name, "--new", "--detach")] * 4, seed=k)
        live, _archived, said = _check(iso, name, rs, before)
        assert live == 1 and [r.returncode for r in rs] == [0] * 4, said


def test_chaos_wakes_against_archive(iso):
    """Two wakes and one archive of a DORMANT name at once. Either the archive won (not live, both
    wakes refused "archived") or a wake won (live, active mapping, archive refused)."""
    won = {"archive": 0, "wake": 0}
    for k in range(ROUNDS):
        name = iso.name(f"w9ca{k}")
        assert iso.run(name, "--new", "--detach", check=0)
        iso.tmux("kill-session", "-t", "=" + name)
        before = len(iso.dummy_launches())
        rs = _race(iso, [(name, "--detach"), ("archive", name), (name, "--detach")], seed=100 + k)
        live, archived, said = _check(iso, name, rs, before)
        assert live != archived, said  # exactly one of the two happened
        won["wake" if live else "archive"] += 1
        arc = rs[1].returncode
        assert (arc == 0) == archived, said
    print(f"spawn_chaos: wake vs archive over {ROUNDS} rounds: {won}")


def run() -> None:
    """The DEEP entry: pytest on this file with test/conftest.py as a plugin (its sandbox gate,
    tmux socket and reaper are the suite's own, so nothing here can touch a real agent)."""
    env = dict(os.environ, PYTHONPATH=os.pathsep.join([ROOT, os.path.join(ROOT, "test")]))
    py = os.environ.get("CCT_FORMAL_PY", sys.executable)
    has = subprocess.run([py, "-c", "import pytest"], capture_output=True)
    assert has.returncode == 0, f"spawn_chaos needs pytest: {py} has none (make deep PY=<the gate python>, or CCT_FORMAL_PY)"
    cmd = [py, "-m", "pytest", os.path.abspath(__file__), "-p", "conftest", "-o", "addopts=", "-q", "-s", "--no-header", "-p", "no:cacheprovider"]
    r = subprocess.run(cmd, cwd=ROOT, env=env, capture_output=True, text=True, timeout=900)
    tail = (r.stdout + r.stderr).strip().splitlines()[-25:]
    print("\n".join("   " + line for line in tail))
    assert r.returncode == 0, "spawn_chaos: the real cct broke a W9 property (see above)"


if __name__ == "__main__":
    run()
