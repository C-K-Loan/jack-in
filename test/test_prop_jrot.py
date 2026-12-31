"""Bug-class properties: no order of journal writers, rotations and compacts breaks the chain.

The bug: a writer read the last seal, a rotation sealed the segment and renamed it, and the writer
then numbered its line from the OLD seal. One seq was issued twice, and `cct verify chain` said a
sealed segment was missing, for good.

  R1  every seq is issued once, with no hole, across all segments
  R2  every event that was appended is in exactly one segment
  R3  `verify chain --deep` finds nothing, now and after one more append and rotation
  R4  replay gives each agent its last event

The threads run one at a time and stop only at the seams `_Turns` patches (a flock, a seal or
checkpoint just read, a segment renamed but not yet reopened), so a schedule is one exact order of
steps: no sleeps, and the same result on every run.
"""

import fcntl
import itertools
import json
import tempfile
import threading
import types

import proptest_gens as g
import pytest
from hypothesis import example, given
from hypothesis import strategies as st

from cct import journal, verify

DONE = "done"


def _cfg(root, **env):
    return types.SimpleNamespace(env=env, journal_dir=f"{root}/journal")


class _Turns:
    """Run named jobs as threads, one step at a time; a step ends at a seam or at the job's end."""

    def __init__(self, mp, jobs):
        self.at = dict.fromkeys(jobs, "start")
        self.result = {}
        self._go = {name: threading.Semaphore(0) for name in jobs}
        self._back = threading.Semaphore(0)
        self._patch(mp)
        for name, job in jobs.items():
            threading.Thread(target=self._body, args=(name, job), name=name, daemon=True).start()

    def _body(self, name, job):
        self._go[name].acquire()
        try:
            self.result[name] = job()
        finally:
            self.at[name] = DONE
            self._back.release()

    def _pause(self, seam):
        name = threading.current_thread().name
        self.at[name] = seam
        self._back.release()
        self._go[name].acquire()

    def _patch(self, mp):
        flock, open_segment = fcntl.flock, journal._open_segment

        def turn_flock(fh, op):
            if op != fcntl.LOCK_EX:
                return flock(fh, op)
            self._pause("lock")
            while True:
                try:
                    return flock(fh, op | fcntl.LOCK_NB)
                except BlockingIOError:
                    self._pause("blocked")

        def turn_open(*a):
            self._pause("renamed")
            return open_segment(*a)

        def stops_after(real, seam):
            def read(cfg):
                got = real(cfg)
                self._pause(seam)
                return got

            return read

        mp.setattr(fcntl, "flock", turn_flock)
        mp.setattr(journal, "_open_segment", turn_open)
        mp.setattr(journal, "_last_seal", stops_after(journal._last_seal, "seal"))
        mp.setattr(journal, "_checkpoint", stops_after(journal._checkpoint, "checkpoint"))

    def step(self, name):
        assert self.at[name] != DONE, f"{name} ended before the seam the test waits for"
        self._go[name].release()
        assert self._back.acquire(timeout=60), f"{name} is stuck after {self.at[name]!r}"
        return self.at[name]

    def until(self, name, *seams):
        while self.step(name) not in seams:
            pass

    def play(self, schedule):
        """Step the jobs in the drawn order, then in turn until all have ended."""
        picks = itertools.chain(schedule, itertools.count())
        while left := [name for name, seam in self.at.items() if seam != DONE]:
            self.step(left[next(picks) % len(left)])


def _writer(cfg, who, n):
    def job():
        return [journal.append_event(cfg, "spawn", who, {"name": who, "i": i}) for i in range(n)]

    return job


def _rotator(cfg, n):
    return lambda: [journal.rotate(cfg, force=True) for _ in range(n)]


def _lines(cfg):
    """Every line of every segment, oldest segment first."""
    paths = [journal.segment_path(cfg, s["segment"]) for s in journal.read_seals(cfg)]
    paths.append(journal.journal_path(cfg))
    return [json.loads(raw) for p in paths for raw in journal.physical_lines(p)]


def _check(cfg, wrote):
    """R1-R4, where `wrote` is the number of events each agent appended."""
    for again in (False, True):
        if again:  # the damage used to become permanent here
            journal.append_annotation(cfg, "kill", "late")
            assert journal.rotate(cfg, force=True)
        lines = _lines(cfg)
        assert [r["seq"] for r in lines] == list(range(1, len(lines) + 1))  # R1
        events = [(r["cct_uuid"], r["post_image"]["i"]) for r in lines if r["op"] == "spawn"]
        assert sorted(events) == sorted((w, i) for w, n in wrote.items() for i in range(n))  # R2
        assert verify.seal_findings(cfg, deep=True)[0] == []  # R3
    assert {w: r["i"] for w, r in journal.replay(cfg).items()} == {  # R4
        w: n - 1 for w, n in wrote.items()
    }


@pytest.mark.parametrize("sealed", [0, 1])
@pytest.mark.parametrize("read", [1, 2, 3])
def test_a_rotation_right_after_a_writer_read_the_seal(tmp_path, monkeypatch, read, sealed):
    """The forced order: the writer stops after one of its three seal reads (for the header, for an
    interrupted seal, for the seq floor) and the rotation goes as far as it can."""
    cfg = _cfg(tmp_path)
    _writer(cfg, "old", 3)()
    _rotator(cfg, sealed)()
    with monkeypatch.context() as mp:
        turns = _Turns(mp, {"writer": _writer(cfg, "w", 1), "rotator": _rotator(cfg, 1)})
        for _ in range(read):
            turns.until("writer", "seal")
        turns.until("rotator", "renamed", "blocked")
        turns.until("writer", DONE)
        turns.until("rotator", DONE)
    assert turns.result["rotator"] == [True]
    _check(cfg, {"old": 3, "w": 1})


def test_a_writer_waiting_while_a_rotation_crashes_finishes_the_seal_first(tmp_path, monkeypatch):
    """The rotation dies between the seal line and the rename while a writer waits for its lock. The
    writer must look for the interrupted seal after its wait: a line added to the sealed bytes makes
    the seal match nothing, and the segment is then never moved to its name."""
    cfg = _cfg(tmp_path)
    _writer(cfg, "old", 3)()

    def crashing_rotation():
        with pytest.raises(OSError, match="crashed"):
            journal.rotate(cfg, force=True)

    with monkeypatch.context() as mp:
        finish_seal = journal._finish_seal

        def crash_once(*a):
            mp.setattr(journal, "_finish_seal", finish_seal)
            raise OSError("crashed before the rename")

        mp.setattr(journal, "_finish_seal", crash_once)
        turns = _Turns(mp, {"rotator": crashing_rotation, "writer": _writer(cfg, "w", 1)})
        turns.until("rotator", "seal")  # it holds the lock now
        turns.until("writer", "blocked")
        turns.until("rotator", DONE)
        turns.until("writer", DONE)
    assert set(turns.result) == {"rotator", "writer"}
    _check(cfg, {"old": 3, "w": 1})


def test_a_rotation_inside_a_compact_drops_no_record(tmp_path, monkeypatch):
    """compact read the old checkpoint, the rotation took the segment away, and compact then wrote a
    checkpoint that claimed to cover the sealed events without their records."""
    cfg = _cfg(tmp_path)
    _writer(cfg, "old", 3)()
    with monkeypatch.context() as mp:
        turns = _Turns(mp, {"compact": lambda: journal.compact(cfg), "rotator": _rotator(cfg, 1)})
        turns.until("compact", "checkpoint")
        turns.until("rotator", DONE, "blocked")
        turns.until("compact", DONE)
        turns.play([])
    _check(cfg, {"old": 3})


@g.BUGPROP
@given(
    st.lists(st.integers(1, 3), min_size=1, max_size=3),
    st.lists(st.integers(1, 2), min_size=1, max_size=2),
    st.sampled_from(["400", "1000000"]),
    st.lists(st.integers(0, 11), max_size=80),
)
@example([1], [1], "1000000", [])
@example([2, 2], [2, 1], "400", [0, 1, 2, 3] * 10)
def test_r1_r2_r3_r4_any_order_of_writers_and_rotations_verifies(writers, rotators, cap, schedule):
    with tempfile.TemporaryDirectory() as root, pytest.MonkeyPatch.context() as mp:
        cfg = _cfg(root, CCT_JOURNAL_MAX_BYTES=cap)
        jobs = {f"w{k}": _writer(cfg, f"w{k}", n) for k, n in enumerate(writers)}
        jobs |= {f"r{k}": _rotator(cfg, n) for k, n in enumerate(rotators)}
        jobs["compact"] = lambda: journal.compact(cfg)
        turns = _Turns(mp, jobs)
        turns.play(schedule)
        mp.undo()
        assert set(turns.result) == set(jobs)
        seqs = [s for name in jobs if name[0] == "w" for s in turns.result[name]]
        assert len(seqs) == len(set(seqs))
        _check(cfg, {f"w{k}": n for k, n in enumerate(writers)})
