"""TOPX — `cct top` at fleet scale (issue #15).

Every snapshot was a roster read, a `list-panes` per live session, the 36k-file unowned-
transcript walk and a serial ssh per host -- and the loop took one on EVERY keystroke as well
as every tick. Now: one `list-panes -a` per snapshot, the unmanaged walk on its own 30 s clock,
remote rows on a daemon thread the screen never waits for, and a keystroke redraws from the
rows already held. RSS falls back to `ps` where there is no /proc (macOS).
"""

from __future__ import annotations

import os
import threading
import time
import types

from conftest import FakeWorld, wait_for
from test_cov_top import _Pad, _row, nocurses  # noqa: F401 — fixture re-export

from cct import picker, top


def _run(stdout, rc=0):
    return types.SimpleNamespace(stdout=stdout, returncode=rc)


def test_topx_01_a_snapshot_asks_tmux_for_pane_pids_once(iso, monkeypatch):
    names = [iso.name(f"topx{i}") for i in range(3)]
    for n in names:
        iso.write_mapping(n, uuid=f"u-{n}", engine="claude", cwd="/w")
    monkeypatch.setattr(top.monitor, "classify", lambda cfg, world, name: "idle")
    world = FakeWorld(iso.cfg, live=set(names))
    calls = []

    def run(*a, **k):
        calls.append(a)
        return _run("".join(f"{n}\t{100 + i}\n" for i, n in enumerate(names)))

    world.tmux.run = run
    rows = top.snapshot(iso.cfg, world, unmanaged=[])
    assert [a[:2] for a in calls] == [("list-panes", "-a")]  # ONE call for three live rows
    assert sorted(r["pid"] for r in rows if r["kind"] == "live") == [100, 101, 102]
    calls.clear()
    top.snapshot(iso.cfg, FakeWorld(iso.cfg), unmanaged=[])  # no live rows -> no tmux at all
    assert calls == []


def test_topx_02_rss_falls_back_to_ps_only_where_there_is_no_proc(tmp_path, monkeypatch):
    spawned = []

    def fake_run(argv, **kw):
        spawned.append(argv)
        return types.SimpleNamespace(stdout=" 123456\n", returncode=0)

    monkeypatch.setattr(top.subprocess, "run", fake_run)
    # no /proc (macOS): ps answers, in KiB
    assert top._rss_kb(os.getpid(), proc=str(tmp_path / "no-proc")) == 123456
    assert spawned and spawned[0][:3] == ["ps", "-o", "rss="]
    spawned.clear()
    # a /proc that exists but has no such pid (Linux, dead pid): None and NO ps spawn per row
    os.makedirs(tmp_path / "proc")
    assert top._rss_kb(2**22 + 1, proc=str(tmp_path / "proc")) is None
    assert spawned == []
    # ps failing is '-', never a traceback
    monkeypatch.setattr(top.subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(OSError()))
    assert top._rss_kb(1, proc=str(tmp_path / "no-proc")) is None
    assert isinstance(top._rss_kb(os.getpid()), int)  # the Linux /proc path is unchanged


def test_topx_03_keystrokes_redraw_and_only_the_timer_re_snapshots(iso, monkeypatch, nocurses):  # noqa: F811
    snaps, walks, clock = [], [], [1000.0]
    monkeypatch.setattr(top.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(top, "snapshot", lambda *a, **k: snaps.append(k) or [_row("api")])
    monkeypatch.setattr(picker, "unmanaged_rows", lambda cfg: walks.append(1) or [])

    class _Clocked(_Pad):
        """Each getch advances the clock by `step` before answering, like real time passing."""

        def __init__(self, keys, step):
            super().__init__(keys=keys)
            self.step = step

        def getch(self):
            clock[0] += self.step
            return super().getch()

    # five keystrokes inside one interval: ONE snapshot, one unmanaged walk
    pad = _Clocked([ord("s"), ord("a"), ord("p"), 127, ord("i"), ord("q")], step=0.1)
    top._ui(pad, iso.cfg, FakeWorld(iso.cfg), 2.0, {"fleet": "", "tags": []})
    assert len(snaps) == 1 and len(walks) == 1
    assert snaps[0]["unmanaged"] == [] and snaps[0]["remote"] is None
    # ticks (-1) spaced past the interval re-snapshot; the unmanaged walk keeps its own clock
    snaps.clear(), walks.clear()
    pad = _Clocked([-1, -1, -1, ord("q")], step=2.5)
    top._ui(pad, iso.cfg, FakeWorld(iso.cfg), 2.0, {"fleet": "", "tags": []})
    assert len(snaps) == 4  # the first draw + three elapsed ticks
    assert len(walks) == 1  # 7.5 s elapsed: the 30 s walk clock has not come round


def test_topx_04_remote_rows_come_from_a_thread_the_screen_never_waits_on(iso, monkeypatch):
    gate = []

    def slow(cfg, hosts):
        wait_for(lambda: gate, timeout=10, desc="fetch released")
        return [{**top._BLANK_ROW, "name": "(h1)", "host": hosts[0], "state": "idle"}]

    monkeypatch.setattr(top, "_remote_rows", slow)
    f = top._RemoteFetcher(iso.cfg, ["h1"], 60.0)
    try:
        assert f.rows == [] and f.fetched_at == 0.0  # nothing yet, and nothing blocked
        t0 = time.monotonic()
        rows = top.snapshot(iso.cfg, FakeWorld(iso.cfg), hosts=["h1"], unmanaged=[], remote=f.rows)
        assert (
            time.monotonic() - t0 < 1.0 and rows == []
        )  # the ssh in flight cost the screen nothing
        gate.append(1)
        wait_for(lambda: f.rows, timeout=10, desc="remote rows landed")
        assert f.rows[0]["host"] == "h1" and f.fetched_at > 0
    finally:
        f.stop()


def test_topx_05_the_loop_hands_the_fetchers_rows_to_snapshot_and_says_their_age(
    iso,
    monkeypatch,
    nocurses,  # noqa: F811
):
    seen, drawn = [], []
    monkeypatch.setattr(top, "snapshot", lambda *a, **k: seen.append(k) or [])
    monkeypatch.setattr(top, "_draw", lambda scr, rows, st: drawn.append(dict(st)) or [])

    class _F:
        def __init__(self, cfg, hosts, interval):
            self.rows, self.fetched_at, self.stopped = [{"name": "(h1)"}], 0.0, False

        def stop(self):
            self.stopped = True

    monkeypatch.setattr(top, "_RemoteFetcher", _F)
    pad = _Pad(keys=[ord("q")])
    top._ui(pad, iso.cfg, FakeWorld(iso.cfg), 2.0, {"fleet": "", "tags": [], "hosts": ["h1"]})
    assert "hosts" not in seen[0] and seen[0]["remote"] == [{"name": "(h1)"}]  # never inline ssh
    assert "fetching" in drawn[0]["remote_note"]
    # --json and the plain table still fold remote rows SYNCHRONOUSLY (unchanged contract)
    monkeypatch.undo()
    monkeypatch.setattr(
        top, "_remote_rows", lambda cfg, hosts: [{**top._BLANK_ROW, "host": hosts[0]}]
    )
    assert top.snapshot(iso.cfg, FakeWorld(iso.cfg), hosts=["h9"])[-1]["host"] == "h9"


def test_topx_05b_the_fetcher_thread_exits_when_stopped_mid_fetch(iso, monkeypatch):
    """stop() while an ssh round is IN FLIGHT: the round finishes, the loop condition then sees
    the stop and the thread ends (the `while` exit branch). Deterministic: the fetch is held on an
    event, stop() is called, the event is released, the thread is joined; no timing, no refetch."""
    started, gate, calls = threading.Event(), threading.Event(), []

    def held(cfg, hosts):
        calls.append(1)
        started.set()
        assert gate.wait(10)
        return [{**top._BLANK_ROW, "name": "(h1)", "host": hosts[0], "state": "idle"}]

    monkeypatch.setattr(top, "_remote_rows", held)
    f = top._RemoteFetcher(
        iso.cfg, ["h1"], 0.0
    )  # interval 0: without the stop it would refetch at once
    assert started.wait(10)
    f.stop()
    gate.set()
    f._thread.join(10)
    assert not f._thread.is_alive()
    assert (
        calls == [1] and f.rows[0]["host"] == "h1" and f.fetched_at > 0
    )  # the round in flight was kept, no second round started


def test_topx_06_an_unmoved_pane_is_not_reclassified_until_the_memo_ages(iso, monkeypatch):
    """An idle pane (same window_activity) reuses its state instead of 4-5 tmux spawns per tick."""
    n = iso.name("topx-memo")
    iso.write_mapping(n, uuid=f"u-{n}", engine="claude", cwd="/w")
    seen = []
    monkeypatch.setattr(
        top.monitor, "classify", lambda cfg, world, name: seen.append(name) or "idle"
    )
    world = FakeWorld(iso.cfg, live={n})
    act = ["100"]
    world.tmux.run = lambda *a, **k: _run(f"{n}\t7\t{act[0]}\n")
    memo = {}

    def snap():
        return top.snapshot(iso.cfg, world, unmanaged=[], memo=memo)

    assert [r["state"] for r in snap() if r["kind"] == "live"] == ["idle"] and len(seen) == 1
    snap()
    assert len(seen) == 1  # same activity: reused
    act[0] = "101"
    snap()
    assert (
        len(seen) == 1
    )  # the pane moved, but the row was read under _CLASSIFY_MIN_AGE ago: reused
    memo[n] = (act[0], "idle", time.monotonic() - top._CLASSIFY_MIN_AGE - 1)
    act[0] = "102"
    snap()
    assert len(seen) == 2  # moved and past the floor: read again
    memo[n] = (act[0], "idle", time.monotonic() - top._CLASSIFY_MAX_AGE - 1)
    snap()
    assert len(seen) == 3  # unmoved but the memo is old: re-judged (time-driven states)
    world.tmux.run = lambda *a, **k: _run(f"{n}\t7\n")  # no activity reported -> never cached on
    memo[n] = ("", "idle", time.monotonic() - top._CLASSIFY_MIN_AGE - 1)
    snap()
    memo[n] = ("", "idle", time.monotonic() - top._CLASSIFY_MIN_AGE - 1)
    snap()
    assert len(seen) == 5  # activity '' never matches: past the floor it is read every time
    top.snapshot(iso.cfg, world, unmanaged=[])  # no memo at all: classifies, caches nothing
    assert len(seen) == 6
