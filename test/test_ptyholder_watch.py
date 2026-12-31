"""What nobody tells a pty holder: a dead server, a closed pane, a face that never comes.

From the ptyholder sweep (2026-12-24). Fakes only: a socket file stands in for the tmux server, a
list of answers for tmux itself; no tmux, no agent, nothing of the host's.
"""

from __future__ import annotations

import contextlib
import json
import os
import socket
import subprocess
import time

import pytest
from conftest import wait_for

from cct import panegone, privacy, ptyholder, ptyhost
from cct.errors import EXIT_FAILED, CctError
from cct.jsonio import write_json_atomic


def _cp(rc=0, out=""):
    return subprocess.CompletedProcess(["tmux"], rc, stdout=out, stderr="")


class Rig:
    """A holder on a short temp dir, attached to pane %5 (process 42) of server 1:1."""

    def __init__(self, tmp_path, monkeypatch):
        self.dir = tmp_path
        env = {"HOME": str(tmp_path), "CCT_DIR": str(tmp_path), "CCT_PTY_ORPHAN_TTL": "600"}
        env["CCT_PROFILE"] = str(tmp_path / "no-profile")
        self.cfg = ptyholder.HolderFacts(str(tmp_path / "p"), str(tmp_path), env)
        ptyholder.ensure_dir(self.cfg)
        self.h = h = ptyholder.Holder(self.cfg, "i")
        h.session, h.pane_id, h.tmux_sock = "agent", "%5", str(tmp_path / "s")
        h.server_id, h.pane_pid, h.respawn_cmd, h.launch = "1:1", "42", "face", "tok"
        h._claim()
        self.server, self.pane, self.respawn_rc = "1:1", "42", 0
        self.dead = "1"
        self.calls = []
        self.shut = []
        monkeypatch.setattr(h, "_tmux_raw", self.tmux)
        monkeypatch.setattr(h, "_record", lambda *a: None)
        self.listener = None
        self.up()

    def tmux(self, *args):
        self.calls.append(args[0])
        fmt = args[-1]
        if self.server is None:
            return None
        if args[0] == "respawn-pane":
            return _cp(self.respawn_rc)
        if fmt == "#{pid}:#{start_time}":
            return _cp(0 if self.server else 1, self.server)
        if fmt == "#{pane_dead} #{pane_pid}":
            return _cp(0, f"{self.dead} {self.pane}\n")
        if fmt == "#{pane_pid}":
            return _cp(0, self.pane + "\n")
        return _cp(0, "TEXT OF THE PANE\n")

    def up(self):
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.listener.bind(self.h.tmux_sock)
        self.listener.listen(64)

    def down(self):
        self.listener.close()
        os.unlink(self.h.tmux_sock)

    def engine(self):
        self.h.engine_pid = os.spawnlp(os.P_NOWAIT, "sleep", "sleep", "60")  # noqa: S606
        self.h.engine_start = ptyholder._proc_start(self.h.engine_pid)
        return self.h.engine_pid

    def look(self):
        self.h._look_at = 0.0
        return self.h._watch()

    def late(self, seconds=ptyholder.FACE_WAIT + 1):
        self.h.unattached_at -= seconds

    def state(self):
        return (ptyhost.read_record(self.cfg, "i") or {}).get("state")

    def close(self):
        if self.h.engine_pid:
            self.h._shutdown("test over")
        self.h._cleanup_sockets()
        self.listener.close()


@pytest.fixture
def rig(tmp_path, monkeypatch):
    r = Rig(tmp_path, monkeypatch)
    yield r
    r.close()


# ── a holder without a face (items 2, 8) ────────────────────────────────────
def test_phw_01_a_server_that_dies_before_the_new_face_attaches_orphans_the_engine(rig):
    rig.engine()
    rig.h._face_lost()  # a plain face crash: the pane is respawned
    assert rig.state() == "unattached" and not rig.look()
    assert ptyholder.orphan_record(rig.cfg, "i") is None
    rig.down()
    assert not rig.look()  # not ended...
    assert rig.state() == "orphaned" and ptyholder.orphan_record(rig.cfg, "i")  # ...but kept
    n = len(rig.calls)
    assert not rig.look() and len(rig.calls) == n  # an orphan's TTL clock takes over


def test_phw_02_with_orphaning_off_a_dead_server_ends_the_engine(rig):
    pid = rig.engine()
    rig.h._face_lost()
    rig.down()
    rig.cfg.env["CCT_PTY_ORPHAN_TTL"] = "0"
    assert rig.look() and rig.h.reason == "pane-gone" and not ptyholder._alive(pid)


def test_phw_03_a_closed_pane_ends_the_pen_on_the_second_look(rig):
    rig.engine()
    rig.h._face_lost()
    rig.server = None
    monkey_gone = rig.h._server_gone
    rig.h._server_gone = lambda: False
    assert not rig.look() and rig.h.pane_misses == 0  # tmux did not answer: says nothing
    rig.h._server_gone = monkey_gone
    rig.server, rig.pane = "1:1", ""
    assert not rig.look()  # one odd answer is not a closed pane
    assert rig.look() and rig.h.reason == "pane-gone"


def test_phw_04_a_pane_relaunched_by_somebody_else_is_theirs(rig):
    rig.engine()
    rig.h._face_lost()
    assert not rig.look()
    rig.pane = "77"
    assert rig.look() and rig.h.reason == "superseded-pane-alive"


def test_phw_05_a_face_that_never_comes_is_tried_once_more_then_the_engine_is_kept(rig):
    rig.engine()
    rig.h._face_lost()
    rig.late()
    assert not rig.look() and rig.h.respawn_total == 2 and rig.state() == "unattached"
    rig.late()
    assert not rig.look() and rig.state() == "orphaned"
    assert "kill-pane" in rig.calls  # the dead pane no longer holds the name


@pytest.mark.parametrize("killed", [False, True])
def test_phw_26_a_deploy_hold_does_not_cost_the_engine_whose_face_never_comes(rig, killed):
    pid = rig.engine()
    open(panegone.hold_path(rig.cfg), "w").close()  # it speaks of the server, and that lives
    rig.h._face_lost()
    rig.late()
    assert not rig.look()  # the second try
    rig.late()
    if killed:  # this agent itself is being taken down: that still counts
        panegone.expect(rig.cfg, "agent")
        assert rig.look() and rig.h.reason == "no-face" and not ptyholder._alive(pid)
    else:
        assert not rig.look() and rig.state() == "orphaned" and ptyholder._alive(pid)


def test_phw_27_a_tmux_client_of_another_version_is_not_a_closed_pane(rig, monkeypatch):
    rig.engine()
    rig.h._face_lost()
    err = "protocol version mismatch (client 8, server 7)"
    answer = subprocess.CompletedProcess(["tmux"], 1, "", err)
    monkeypatch.setattr(rig.h, "_tmux_raw", lambda *a: answer)
    for _ in range(3):
        assert not rig.look()
    assert rig.h.pane_misses == 0 and rig.state() == "unattached"


def test_phw_06_a_face_that_never_comes_ends_the_pen_when_orphaning_is_off(rig):
    rig.engine()
    rig.cfg.env["CCT_PTY_ORPHAN_TTL"] = "0"
    rig.h._await_face()
    rig.h.respawn_cmd = ""  # and nothing to respawn with
    rig.late()
    assert rig.look() and rig.h.reason == "no-face" and "respawn-pane" not in rig.calls


@pytest.mark.parametrize("hold", [True, False])
def test_phw_07_no_pane_of_a_replaced_server_is_touched(rig, hold):
    rig.engine()
    if hold:
        open(panegone.hold_path(rig.cfg), "w").close()  # a deploy: no orphaning
    rig.server, rig.pane = "2:2", "99"  # pane %5 there is another agent's, and dead
    rig.h._face_lost()
    assert rig.h.reason == ("pane-gone" if hold else "")
    assert rig.state() == (None if hold else "orphaned")
    rig.h.orphaned_at = 0.0
    for verb in ("respawn-pane", "kill-pane", "capture-pane"):
        assert rig.h._tmux(verb, "-t", "%5") is None and verb not in rig.calls


def test_phw_08_a_server_that_dies_under_the_respawn_orphans(rig):
    rig.engine()
    rig.respawn_rc = 1
    gone = iter([False, True])
    rig.h._server_gone = lambda: next(gone)
    rig.h._face_lost()
    assert rig.state() == "orphaned" and rig.h.done is None


def test_phw_09_a_dead_pane_of_another_process_is_not_ours_to_respawn(rig):
    rig.h.server_id = ""  # never learnt: only the pane's process tells
    rig.pane = "99"
    rig.h._face_lost()
    assert rig.h.reason == "superseded-pane-alive" and "respawn-pane" not in rig.calls


# ── the server identity (item 4) ────────────────────────────────────────────
def test_phw_10_a_failed_identity_read_is_repeated_while_the_face_is_attached(rig):
    a, b = socket.socketpair()
    rig.h.face, rig.h.server_id, rig.h.pane_pid = a, "", ""
    rig.server = ""
    assert not rig.look() and rig.h.server_id == ""
    assert rig.h._look_at > time.monotonic() + 2  # tmux is slow: asked again later, not at once
    rig.server = "1:1"
    assert not rig.look() and (rig.h.server_id, rig.h.pane_pid) == ("1:1", "42")
    assert ptyhost.read_record(rig.cfg, "i")["server_id"] == "1:1"
    n = len(rig.calls)
    assert not rig.look() and len(rig.calls) == n  # known: tmux is left alone
    rig.h.face = None
    a.close()
    b.close()


def test_phw_11_a_dead_server_is_told_without_ever_knowing_its_identity(rig):
    rig.engine()
    rig.h.server_id = ""
    rig.down()
    rig.h._face_lost()
    assert rig.state() == "orphaned"


# ── attaches (items 7, 10) ──────────────────────────────────────────────────
def _knock(rig, req, fds=()):
    c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    c.settimeout(10)
    c.connect(ptyholder.holder_path(rig.cfg, "i"))
    line = req if isinstance(req, bytes) else json.dumps(req).encode() + b"\n"
    socket.send_fds(c, [line], list(fds))
    return c


def _attach_req(**kw):
    return {"op": "attach", "ident": "i", "launch": "tok", **kw}


def test_phw_12_a_reattach_with_a_wrong_token_is_refused_and_the_engine_lives(rig):
    pid = rig.engine()
    for launch in ("", "stale"):
        c = _knock(rig, _attach_req(launch=launch, reattach=True))
        rig.h._accept()
        assert json.loads(c.recv(999)) == {"ok": False, "reason": "wrong-launch"}
        c.close()
    assert rig.h.done is None and ptyholder._alive(pid)


def _fds():
    return len(os.listdir("/proc/self/fd"))


def test_phw_13_a_refused_request_leaks_no_fd(rig, monkeypatch):
    rig.engine()
    r, w = os.pipe()
    monkeypatch.setattr(ptyholder, "REQ_MAX", 10)
    big = b"x" * ptyholder._READ
    before = _fds()
    for req in (b"not json\n", {"op": "other"}, _attach_req(launch="x", reattach=True)):
        c = _knock(rig, req, [r])
        rig.h._accept()
        c.close()
    monkeypatch.setattr(
        ptyholder.socket, "recv_fds", lambda *a: (big, [os.dup(r)], 0, None)
    )  # a request over the limit, its fd already received
    with pytest.raises(CctError, match="exceeds"):
        ptyholder._recv_request(rig.h.srv, limit=10)
    assert _fds() == before
    os.close(r)
    os.close(w)


def _wake(h):
    h._wake_r, h._wake_w = os.pipe()
    os.set_blocking(h._wake_r, False)


def test_phw_14_a_silent_caller_does_not_stop_the_loop(rig):
    _wake(rig.h)
    quiet, talker = (_knock(rig, b"") for _ in range(2))
    t0 = time.monotonic()
    rig.h._accept()
    rig.h._accept()
    assert time.monotonic() - t0 < 2 and len(rig.h.callers) == 2
    assert not rig.look()  # somebody is at the door: nothing is decided now
    rig.h.orphaned_at, rig.h.orphaned_mono = 1.0, time.monotonic() - 10**6
    assert not rig.h._orphan_expired()
    rig.h.orphaned_at = 0.0
    talker.sendall(b'{"op": "attach", "ident": "i", "reattach": true}\n')
    rig.h._step()
    assert json.loads(talker.recv(999))["reason"] == "no-engine" and len(rig.h.callers) == 1
    conn, _until = rig.h.callers[0]
    rig.h.callers = [(conn, 0.0)]
    rig.h._step()
    assert quiet.recv(9) == b"" and not rig.h.callers  # its time is up
    for c in (quiet, talker):
        c.close()
    os.close(rig.h._wake_r)
    os.close(rig.h._wake_w)


def test_phw_15_callers_left_at_the_door_are_hung_up_on_when_the_pen_ends(rig):
    rig.engine()
    first, second = (_knock(rig, b"") for _ in range(2))
    rig.h._accept()
    rig.h._accept()
    first.sendall(json.dumps(_attach_req(launch="newer")).encode() + b"\n")
    rig.h._hear_callers([rig.h.callers[0][0].fileno()])  # superseded: the pen ends
    assert rig.h.reason == "superseded" and rig.h.callers == [] and second.recv(9) == b""
    first.close()
    second.close()


def test_phw_16_a_face_that_dies_at_the_door_leaves_an_engine_that_is_watched(rig):
    a, b = socket.socketpair()
    b.close()
    rig.h.server_id = ""
    rig.h._attach(a, _attach_req(argv=["sleep", "60"], pane_id="%5", tmux_socket=rig.h.tmux_sock))
    assert rig.h.face is None and rig.h.engine_pid and rig.state() == "unattached"
    rig.h._orphan("gone")
    a, b = socket.socketpair()
    b.close()
    rig.h._attach(a, _attach_req(reattach=True))
    assert rig.state() == "orphaned"  # an orphan stays one


def test_phw_17_the_record_names_the_engine_before_the_face_hears_of_it(rig, monkeypatch):
    states = []
    real = rig.h._write_record
    monkeypatch.setattr(rig.h, "_write_record", lambda s: (states.append(s), real(s)))
    a, b = socket.socketpair()
    rig.h._attach(a, _attach_req(argv=["sleep", "60"], pane_id="%5", tmux_socket=rig.h.tmux_sock))
    assert states == ["starting", "attached"]
    _msg, fds, _f, _a = socket.recv_fds(b, 9999, 1)
    os.close(fds[0])
    b.close()


# ── a holder with nothing to hold (items 9, 10) ─────────────────────────────
def test_phw_18_a_holder_nobody_gives_an_engine_ends(rig):
    assert not rig.look()
    rig.h.born -= ptyholder.ENGINE_WAIT + 1
    assert rig.look() and (rig.h.done, rig.h.reason) == (0, "no-engine")


@pytest.mark.parametrize("engine", [True, False])
def test_phw_19_a_holder_no_face_can_reach_ends_and_leaves_its_successor_alone(rig, engine):
    pid = rig.engine() if engine else 0
    path = ptyholder.holder_path(rig.cfg, "i")
    successor = ptyholder._bind(path)
    assert rig.look() and rig.h.reason == "socket-gone"
    assert not (pid and ptyholder._alive(pid))
    rig.h._cleanup_sockets()
    assert os.path.exists(path)
    ptyholder.write_json_atomic(ptyholder.record_path(rig.cfg, "i"), {"holder_pid": 1})
    rig.h._cleanup_record()  # nor its record
    assert ptyhost.read_record(rig.cfg, "i") == {"holder_pid": 1}
    os.unlink(ptyholder.record_path(rig.cfg, "i"))
    rig.h._cleanup_record()  # no record at all: nothing to drop
    successor.close()


def test_phw_20_a_second_holder_of_one_ident_ends_at_once(rig, capsys):
    path = ptyholder.holder_path(rig.cfg, "i")
    mine = ptyholder._file_id(path)
    argv = ["--cct-dir", str(rig.dir), "--pty-dir", rig.cfg.pty_dir, "i"]
    assert ptyholder.main(argv) == EXIT_FAILED
    assert "a live holder already serves 'i'" in capsys.readouterr().err
    assert ptyholder._file_id(path) == mine
    rig.h.srv.close()  # it died and left its socket file: the next one takes the path
    h2 = ptyholder.Holder(rig.cfg, "i")
    h2._claim()
    assert h2.srv is not None and h2._sock_id == ptyholder._file_id(path)
    h2._cleanup_sockets()
    assert not os.path.exists(path)


# ── how an engine ends (item 10) ────────────────────────────────────────────
def test_phw_21_an_engine_reaped_elsewhere_reads_as_a_crash(rig):
    rig.h.engine_pid = os.getpid()  # not our child: no status to collect
    assert rig.h._reap() and not rig.h.clean_exit
    rig.h.engine_pid = 0


def _rows(rig):
    with open(os.path.join(rig.cfg.cct_dir, "harness.jsonl"), encoding="utf-8") as fh:
        return [json.loads(ln) for ln in fh]


def test_phw_22_a_crash_is_announced_before_the_pane_is_read(rig):
    a, b = socket.socketpair()
    rig.h.face = a
    rig.h._engine_exited(3)
    said = [json.loads(ln) for ln in b.recv(999).splitlines()]
    assert said == [{"dying": 3}, {"exited": 3}]
    assert _rows(rig)[-1]["tail"] == ["TEXT OF THE PANE"]
    rig.h._record_death(3)
    assert len(_rows(rig)) == 1  # one death, one row
    b.close()


@pytest.mark.parametrize("why", ["private", "unknown"])
def test_phw_23_a_private_fleets_text_is_not_kept(rig, monkeypatch, why):
    """The holder has no check of its own: `panegone.record_exit` is the one door, and it counts."""
    sessions = os.path.join(rig.cfg.cct_dir, "sessions")
    os.makedirs(sessions)
    row = {"tmux": "agent", "cct_uuid": "i", "fleet": "hush"}
    write_json_atomic(os.path.join(sessions, "agent.json"), row)
    monkeypatch.setattr(
        privacy, "_fleets", lambda cfg: frozenset({"hush"}) if why == "private" else 1 / 0
    )
    rig.h._record_death(3)
    rig.h._record_death(3)
    (row,) = _rows(rig)  # one death, one row, also when its text is hidden
    assert row["agent"] == "agent" and row["tail"] == [] and row["exit_code"] == 3
    assert row["tail_hidden"] == 1
    panegone.started(rig.cfg, "agent", time.time())  # launched again: its next death is a new one
    rig.h._record_death(4)
    assert [(r["exit_code"], r["tail_hidden"]) for r in _rows(rig)] == [(3, 1), (4, 1)]
    for name in ("harness.jsonl", "errors.jsonl"):
        with open(os.path.join(rig.cfg.cct_dir, name), encoding="utf-8") as fh:
            assert "TEXT OF THE PANE" not in fh.read()


def test_phw_24_the_face_holds_the_pane_while_a_crash_is_read(iso, monkeypatch):
    f = ptyhost.Face(iso.cfg, ptyhost.FaceArgs("i", "t", ["e"]))
    a, b = socket.socketpair()
    f.holder = a
    f.to_engine = ptyhost.Lane(0, 1)
    f.from_engine = ptyhost.Lane(0, 1)
    f.from_engine.eof = True
    f._eof_since = time.monotonic() - 5
    b.sendall(b'{"dying": 1}\n')
    f._on_holder()
    f._check_ends()
    assert f.exit_code is None  # past the 2 s it gives a holder that says nothing
    f._eof_since -= ptyhost.DYING_WAIT
    monkeypatch.setattr(f, "_record", lambda *args: None)
    f._check_ends()
    assert f.exit_reason == "engine-gone-status-unknown"
    a.close()
    b.close()


def test_phw_25_a_real_holder_whose_dir_is_deleted_ends_by_itself(tmp_path):
    pty = tmp_path / "p"
    argv = ptyholder.boot_argv(str(tmp_path / "c"), str(pty), "i", isolate=False)
    env = {**os.environ, "HOME": str(tmp_path), "CCT_DIR": str(tmp_path / "c")}
    proc = subprocess.Popen(argv, env=env, stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        wait_for((pty / "i.holder").exists, desc="bound")
        (pty / "i.holder").unlink()
        assert proc.wait(timeout=30) == 0
    finally:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        proc.wait()
