"""GRW — growth and leaks (issue #22).

Four leaks that only show on a long-lived host (dashboard, monitor, top) or a long-lived fleet:
  * detached helpers were never waited on, so every finished titler/relauncher/kill executor
    stayed a zombie until the caller died                    -> lifecycle._spawn_detached
  * a killed or reaped agent left its status record behind, so `cct inbox --all` carried ghost
    items forever                                            -> status.drop on kill + reap
  * ControlChannel buffered the whole %output stream and never reaped a killed client
                                                             -> bounded tails, wait after kill
  * `cct log` / `cct peek` parsed the ENTIRE append-only bus to show its last five rows
                                                             -> peek._iter_bus_reversed
Unit by default; the two integration legs prove the kill and reap paths through the real verbs.
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import time

import pytest
from conftest import wait_for
from test_cov_snd import _bare_channel as _bare

from cct import peek, status
from cct.control import _KEEP, ControlChannel
from cct.errors import CctError
from cct.lifecycle import _spawn_detached
from cct.resolve import World


# ── _spawn_detached ────────────────────────────────────────────────────────
def test_grw_01_a_detached_helper_is_reaped_when_it_exits():
    proc = _spawn_detached([sys.executable, "-c", "pass"], dict(os.environ))
    wait_for(lambda: proc.returncode is not None, timeout=10, desc="reaper thread waited")
    # Already reaped by the daemon thread: the kernel knows no such child any more.
    with pytest.raises(ChildProcessError):
        os.waitpid(proc.pid, os.WNOHANG)


def test_grw_01b_a_detached_helper_runs_in_its_own_session_with_no_fds():
    proc = _spawn_detached([sys.executable, "-c", "import time; time.sleep(30)"], dict(os.environ))
    try:
        assert os.getsid(proc.pid) == proc.pid  # start_new_session: a tmux/ctrl-c cannot reach it
        assert proc.stdin is None and proc.stdout is None and proc.stderr is None
    finally:
        proc.kill()
    wait_for(lambda: proc.returncode is not None, timeout=10, desc="killed helper reaped")


# ── ControlChannel ─────────────────────────────────────────────────────────
def test_grw_02_output_and_meta_keep_a_bounded_tail(tmp_path):
    ch = _bare(tmp_path)
    try:
        ch._handle("%output %1 " + "a" * (_KEEP - 10))
        ch._handle("%output %1 " + "b" * 100)
        assert len(ch.output) == _KEEP
        assert ch.output.endswith("b" * 100)  # the NEWEST bytes survive, the oldest go
        assert ch.output.startswith("a")
        for _ in range(3):
            ch._handle("%begin " + "m" * (_KEEP // 2))
        assert len(ch._meta) == _KEEP
        assert ch._meta.endswith("m" * 10 + "\n")
    finally:
        os.close(ch.fd)


def test_grw_02b_close_reaps_a_client_it_had_to_kill():
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )
    ch = ControlChannel.__new__(ControlChannel)
    ch.proc, ch._stdin, ch._stdout = proc, proc.stdin, proc.stdout
    ch.fd, ch._raw, ch.output, ch._meta = proc.stdout.fileno(), b"", "", ""
    # detach-client is swallowed by a sleep, so close() times out, kills -- and must then WAIT.
    t0 = time.monotonic()
    ch.close()
    assert time.monotonic() - t0 < 10
    assert proc.returncode is not None  # reaped inside close(), not left as a zombie
    with pytest.raises(ChildProcessError):
        os.waitpid(proc.pid, os.WNOHANG)


# ── status.drop + inbox --all ──────────────────────────────────────────────
def _rec(iso, ident, who, reason, updated_at):
    status._write(
        iso.cfg,
        ident,
        {
            "session_name": who,
            "identifier": ident,
            "state": "working",
            "reason": reason,
            "updated_at": updated_at,
        },
    )


def _inbox_all(iso):
    buf = io.StringIO()
    assert status.inbox(iso.cfg, World(iso.cfg), show_all=True, out=buf) == 0
    return buf.getvalue()


def test_grw_03_drop_removes_both_keys_and_tolerates_absence(iso):
    _rec(iso, "u-1", "agent-a", "Q: by uuid?", "2026-01-01T00:00:00Z")
    _rec(iso, "agent-a", "agent-a", "Q: by name?", "2026-01-01T00:00:00Z")
    status.drop(iso.cfg, "agent-a", "u-1")
    assert sorted(os.listdir(iso.cfg.status_dir)) == []
    status.drop(iso.cfg, "agent-a", "u-1")  # missing is success
    status.drop(iso.cfg, "agent-b")  # no uuid known: only the name key is tried
    assert "no open items" in _inbox_all(iso)


def test_grw_03b_a_self_kill_drops_the_record_so_recover_does_not_revive_it(
    iso, monkeypatch, tmp_path
):
    """`kill` dropped the record; the detached side of a SELF-kill (`kill_exec`) did not."""
    from cct import lifecycle, recover

    name = iso.name("selfkilled")
    iso.write_mapping(name, cwd=str(tmp_path), uuid="u-selfkill")
    _rec(
        iso,
        "u-selfkill",
        name,
        "Q: still open?",
        time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    )
    world = World(iso.cfg)
    killed = []
    monkeypatch.setattr(world.tmux, "kill_session", killed.append)
    monkeypatch.setattr(lifecycle.time, "sleep", lambda s: None)
    # the premise: an unhosted mapping with a fresh record is what recover calls "was live"
    assert [e["name"] for e in recover.plan(iso.cfg, world)["was_live"]] == [name]
    assert "still open?" in _inbox_all(iso)
    assert lifecycle.kill_exec(iso.cfg, world, name) == 0
    assert killed == [name]
    assert os.listdir(iso.cfg.status_dir) == []
    assert recover.plan(iso.cfg, world)["was_live"] == []
    assert "no open items" in _inbox_all(iso)
    # KILL-06: a -grid viewer has no mapping, so the executor refuses it and changes nothing
    grid = iso.name("view-grid")
    _rec(iso, grid, grid, "Q: viewer?", "2026-01-01T00:00:00Z")
    with pytest.raises(CctError, match="no cct mapping"):
        lifecycle.kill_exec(iso.cfg, world, grid)
    assert killed == [name]
    assert os.listdir(iso.cfg.status_dir) == [grid + ".json"]
    # a mapped -grid name is killed, and its record stays (and it gets no member log)
    iso.write_mapping(grid, cwd=str(tmp_path), uuid="u-grid")
    assert lifecycle.kill_exec(iso.cfg, world, grid) == 0
    assert killed == [name, grid]
    assert os.listdir(iso.cfg.status_dir) == [grid + ".json"]


def test_grw_04_inbox_all_shows_one_row_per_agent_the_newest(iso):
    # a repoint leaves the uuid-keyed record beside the legacy name-keyed one; the path order
    # (sorted glob) puts the OLDER record last here, so a last-wins scan would show the stale item
    _rec(iso, "a-agent", "agent-x", "Q: the NEW question?", "2026-01-02T00:00:00Z")
    _rec(iso, "z-uuid", "agent-x", "Q: the OLD question?", "2026-01-01T00:00:00Z")
    _rec(iso, "other", "agent-y", "HARD: unrelated", "2026-01-01T00:00:00Z")
    out = _inbox_all(iso)
    assert "the NEW question?" in out and "the OLD question?" not in out, out
    assert "unrelated" in out
    assert "2 open item(s) across 2 agent(s)" in out, out
    # and the other order on disk gives the same answer
    for f in os.listdir(iso.cfg.status_dir):
        os.unlink(os.path.join(iso.cfg.status_dir, f))
    _rec(iso, "a-agent", "agent-x", "Q: the OLD question?", "2026-01-01T00:00:00Z")
    _rec(iso, "z-uuid", "agent-x", "Q: the NEW question?", "2026-01-02T00:00:00Z")
    out = _inbox_all(iso)
    assert "the NEW question?" in out and "the OLD question?" not in out, out


# ── bus tail reads ─────────────────────────────────────────────────────────
def _row(i, frm="a", to="b", project="px"):
    return {
        "ts": f"t{i:06d}",
        "from": frm,
        "to": to,
        "project": project,
        "priority": "normal",
        "kind": "send",
        "text": f"msg {i} " + "x" * 50,
    }


def _seed_bus(iso, rows):
    os.makedirs(iso.cct_dir, exist_ok=True)
    with open(iso.cfg.bus, "w", encoding="utf-8") as fh:
        for r in rows:
            fh.write((r if isinstance(r, str) else json.dumps(r)) + "\n")


def test_grw_05_chunks_from_end_walks_backwards_without_overlap(tmp_path):
    p = tmp_path / "f"
    p.write_bytes(b"0123456789")
    with open(p, "rb") as fh:
        assert list(peek._chunks_from_end(fh, 4)) == [b"6789", b"2345", b"01"]
    p.write_bytes(b"")
    with open(p, "rb") as fh:
        assert list(peek._chunks_from_end(fh, 4)) == []


def test_grw_05b_reversed_reader_matches_the_forward_reader_across_chunk_seams(iso):
    # ~4 chunks' worth of rows, so lines straddle every seam; plus corruption and blanks
    rows = [_row(i) for i in range(4000)]
    rows[1000] = "{ CORRUPT"
    rows[2000] = ""
    bad = 2  # the corrupt row and the blank one are skipped by the reader
    _seed_bus(iso, rows)
    assert os.path.getsize(iso.cfg.bus) > 3 * peek._CHUNK
    fwd = list(peek._iter_bus(iso.cfg))
    rev = list(peek._iter_bus_reversed(iso.cfg))
    assert len(fwd) == len(rows) - bad
    assert rev == fwd[::-1]


def test_grw_05d_recent_for_checks_the_raw_line_first_and_stops_at_4_mb(iso, monkeypatch):
    """WO-7: an absent name parses almost nothing; rows past the scan budget are not recent."""
    rows = [_row(i, frm="a", to="b") for i in range(30000)]
    rows[29990] = _row(29990, frm="who", to="b")
    rows[29995] = _row(29995, frm="a", to="who")
    rows[29993] = _row(
        29993, frm="a", to="b", project="who"
    )  # the raw test passes, the parse says no
    _seed_bus(iso, rows)
    loads = []
    real = json.loads
    monkeypatch.setattr(peek.json, "loads", lambda t, *a, **k: loads.append(1) or real(t, *a, **k))
    assert peek._recent_for(iso.cfg, "nobody", 5) == []
    assert len(loads) < 100, f"{len(loads)} json.loads for a name that is not on the bus"
    loads.clear()
    hits = peek._recent_for(iso.cfg, "who", 5)
    assert [h["ts"] for h in hits] == ["t029990", "t029995"]  # oldest first
    assert len(loads) < 100
    # the scan budget: a row older than the budget is not found, one inside it is
    rows = [_row(0, frm="old", to="b")] + [_row(i, frm="a", to="b") for i in range(1, 6000)]
    _seed_bus(iso, rows)
    size = os.path.getsize(iso.cfg.bus)
    assert size > 3 * peek._CHUNK
    assert [h["ts"] for h in peek._recent_for(iso.cfg, "old", 5)] != []
    monkeypatch.setattr(peek, "RECENT_SCAN_BYTES", 2 * peek._CHUNK)
    assert peek._recent_for(iso.cfg, "old", 5) == []
    assert peek._recent_for(iso.cfg, "a", 2) != []


def test_grw_05c_recent_for_and_log_stop_at_n_from_the_tail(iso, monkeypatch):
    rows = [_row(i, frm="who" if i % 7 == 0 else "a", to="b") for i in range(6000)]
    _seed_bus(iso, rows)
    seen: list[int] = []
    real = peek._chunks_from_end

    def counting(fh, size):
        for c in real(fh, size):
            seen.append(len(c))
            yield c

    monkeypatch.setattr(peek, "_chunks_from_end", counting)
    hits = peek._recent_for(iso.cfg, "who", 3)
    assert [h["text"].split()[1] for h in hits] == ["5985", "5992", "5999"]  # oldest first
    assert len(seen) == 1, f"read {len(seen)} chunks for 3 rows -- the tail read is not a tail read"
    seen.clear()
    buf = io.StringIO()
    assert peek.log(iso.cfg, World(iso.cfg), n=2, as_json=True, out=buf) == 0
    assert [r["ts"] for r in json.loads(buf.getvalue())] == ["t005998", "t005999"]
    assert len(seen) == 1
    # a project filter still walks only as far as it must, and prints oldest-first
    rows[0]["project"] = "py"
    rows[-1]["project"] = "py"
    _seed_bus(iso, rows)
    buf = io.StringIO()
    assert peek.log(iso.cfg, World(iso.cfg), n=5, project="py", out=buf) == 0
    lines = buf.getvalue().splitlines()
    assert len(lines) == 2 and "msg 0 " in lines[0] and "msg 5999 " in lines[1]


def test_grw_05d_missing_bus_and_a_single_torn_line(iso):
    assert list(peek._iter_bus_reversed(iso.cfg)) == []
    assert peek._recent_for(iso.cfg, "x", 3) == []
    _seed_bus(iso, ["not json at all"])
    with open(iso.cfg.bus, "ab") as fh:
        fh.write(b'{"ts": "t1", "from": "x", "to": "y"}')  # no trailing newline
    assert [r["ts"] for r in peek._iter_bus_reversed(iso.cfg)] == ["t1"]
    assert peek._recent_for(iso.cfg, "x", 3) == [{"ts": "t1", "from": "x", "to": "y"}]
    # COR x GRW: a bare scalar is skipped on both the chunk path and the carried first line
    _seed_bus(iso, ['{"ts": "t2", "from": "x", "to": "y"}', "12345"])
    with open(iso.cfg.bus, "ab") as fh:
        fh.write(b"[1, 2]")  # torn last line that parses to a list
    assert [r["ts"] for r in peek._iter_bus_reversed(iso.cfg)] == ["t2"]
    _seed_bus(iso, ["7"])  # the whole file is one scalar line (the carry path alone)
    assert list(peek._iter_bus_reversed(iso.cfg)) == []
    _seed_bus(iso, ["7", '{"ts": "t3", "from": "x", "to": "y"}'])  # a scalar FIRST line is carried
    assert [r["ts"] for r in peek._iter_bus_reversed(iso.cfg)] == ["t3"]
    _seed_bus(iso, [])  # an empty bus: no chunks, an empty carry, nothing yielded
    assert list(peek._iter_bus_reversed(iso.cfg)) == []


# ── integration: the verbs that must drop the record ───────────────────────
@pytest.mark.integration
def test_grw_06_kill_drops_the_agents_status_record(iso):
    name = iso.name("grwkill")
    iso.run(name, "--detach", "--new", check=0)
    iso.wait_ready(name)
    wait_for(lambda: "Renamed to:" in iso.pane_text(name), desc="titler")
    uuid = iso.read_mapping(name)["uuid"]
    iso.run("agent-status", "--name", name, "blocked", "HARD: ghost me", check=0)
    assert os.path.isfile(os.path.join(iso.cfg.status_dir, uuid + ".json"))
    assert "ghost me" in iso.run("inbox", "--all", check=0).stdout
    iso.run("kill", name, check=0)
    assert name not in iso.live_sessions()
    assert not os.path.exists(os.path.join(iso.cfg.status_dir, uuid + ".json"))
    assert "no open items" in iso.run("inbox", "--all", check=0).stdout
    assert os.path.isfile(iso.mapping_path(name))  # the mapping (resumability) is untouched
