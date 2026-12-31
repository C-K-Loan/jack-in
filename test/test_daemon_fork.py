"""WO-6 -- the daemon forks one child per uncached request and merges identical ones in flight."""

import contextlib
import gc
import json
import os
import select
import signal
import socket
import sys
import threading
import time
import warnings

import pytest
from conftest import wait_for

from cct import daemon


def _env(home):
    return {"PATH": os.environ["PATH"], "HOME": str(home)}


def _raw(argv, home):
    return json.dumps(
        {"argv": argv, "cwd": str(home), "env": _env(home), "root": daemon.ROOT}
    ).encode()


def _connect(srv, argv, home):
    s = socket.socket(socket.AF_UNIX)
    s.connect(srv.path)
    s.sendall(_raw(argv, home))
    s.shutdown(socket.SHUT_WR)
    return s


def _read_all(s, timeout=10):
    s.settimeout(timeout)
    buf = bytearray()
    while chunk := s.recv(65536):
        buf += chunk
    s.close()
    return json.loads(buf)


def _ask(srv, argv, home):
    t0 = time.monotonic()
    rep = _read_all(_connect(srv, argv, home))
    return rep, time.monotonic() - t0


def _zombies():
    me, out = os.getpid(), []
    for d in os.listdir("/proc"):
        if d.isdigit():
            with contextlib.suppress(OSError, IndexError, ValueError):
                st = open(f"/proc/{d}/stat").read().rsplit(")", 1)[1].split()
                if st[0] == "Z" and int(st[1]) == me:
                    out.append(int(d))  # pragma: no cover  # defensive-unreachable: only on a leak
    return out


@pytest.fixture
def serve(tmp_path, monkeypatch):
    """A forking Server in a thread. The pytest process has threads, so the fork guard is told
    this one is the daemon's only (a real daemon is single-threaded: see test_fk_09)."""
    made = []
    real_stamp = daemon.source_stamp  # a mutation replay rewriting cct/*.py must not make it stale
    monkeypatch.setattr(
        daemon,
        "source_stamp",
        lambda root=daemon.ROOT: 1000.0 if root == daemon.ROOT else real_stamp(root),
    )
    warnings.filterwarnings(
        "ignore", message=".*multi-threaded, use of fork.*", category=DeprecationWarning
    )

    def start(run, ttl=0.0, max_children=daemon.MAX_CHILDREN):
        monkeypatch.setattr(daemon, "run_request", run)
        srv = daemon.Server(str(tmp_path), ttl, fork=True, max_children=max_children)
        srv._threads = lambda: 1
        sock = srv.bind()
        th = threading.Thread(target=srv.serve_forever, args=(sock,), daemon=True)
        th.start()
        made.append((srv, th))
        return srv

    yield start
    for srv, th in made:
        srv.stale = True
        with contextlib.suppress(OSError):
            socket.socket(socket.AF_UNIX).connect(srv.path)
        th.join(5)
    gc.unfreeze()


def _slow(secs=0.8):
    def run(req):
        if req["argv"][0] == "ls":  # pragma: no cover  # forked-child
            time.sleep(secs)  # pragma: no cover  # forked-child
        return {
            "rc": 0,
            "out": f"{req['argv'][0]} {os.getpid()}",
            "err": "",
        }  # pragma: no cover  # forked-child

    return run


def test_fk_01_a_fast_verb_does_not_wait_behind_a_slow_one(tmp_path, serve):
    srv = serve(_slow(1.5))
    slow = _connect(srv, ["ls", "--json"], tmp_path)
    time.sleep(0.1)
    rep, _ = _ask(srv, ["top", "--json"], tmp_path)
    assert rep["out"].startswith("top ")
    assert not select.select([slow], [], [], 0)[0]  # answered while the slow one was still running
    rep2 = _read_all(slow)
    assert rep2["out"].startswith("ls ") and rep2["rc"] == 0 and rep2["empty_ok"] is False
    assert rep2["out"] != rep["out"] and not srv.jobs


def test_fk_02_identical_requests_in_flight_share_one_child_and_peeks_do_not(tmp_path, serve):
    def run(req):
        time.sleep(0.4)  # pragma: no cover  # forked-child
        return {"rc": 0, "out": f"{os.getpid()}", "err": ""}  # pragma: no cover  # forked-child

    srv = serve(run)
    a = _connect(srv, ["ls", "--json"], tmp_path)
    b = _connect(srv, ["ls", "--json"], tmp_path)
    assert _read_all(a)["out"] == _read_all(b)["out"]
    p = _connect(srv, ["peek", "x"], tmp_path)
    q = _connect(srv, ["peek", "x"], tmp_path)
    assert _read_all(p)["out"] != _read_all(q)["out"]  # a live state: never merged


def test_fk_03_the_request_over_the_child_cap_gets_fallback(tmp_path, serve):
    srv = serve(_slow(0.6), max_children=2)
    held = [_connect(srv, ["ls", f"--x{i}"], tmp_path) for i in range(2)]
    time.sleep(0.1)
    assert _ask(srv, ["ls", "--x9"], tmp_path)[0] == {"fallback": True}
    joined = _connect(srv, ["ls", "--x0"], tmp_path)  # a joiner of a running key is not a new child
    assert all(_read_all(c)["rc"] == 0 for c in [*held, joined])


def test_fk_04_a_child_killed_mid_run_is_a_fallback_and_leaves_no_zombie(tmp_path, serve):
    def run(req):
        os.kill(os.getpid(), signal.SIGKILL)  # pragma: no cover  # forked-child

    srv = serve(run)
    assert _ask(srv, ["ls", "--json"], tmp_path)[0] == {"fallback": True}
    time.sleep(0.7)  # one poll tick reaps it
    assert not _zombies() and not srv.reaping and not srv.jobs


def test_fk_05_a_stalled_reader_does_not_delay_another_client(tmp_path, serve):
    big = "x" * 400_000

    def run(req):
        return {
            "rc": 0,
            "out": big if req["argv"][0] == "ls" else "small",
            "err": "",
        }  # pragma: no cover  # forked-child

    srv = serve(run)
    stall = socket.socket(socket.AF_UNIX)
    stall.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
    stall.connect(srv.path)
    stall.sendall(_raw(["ls", "--json"], tmp_path))
    stall.shutdown(socket.SHUT_WR)
    time.sleep(0.3)  # the reply is formed and half-sent; nobody is reading it
    rep, took = _ask(srv, ["top", "--json"], tmp_path)
    assert rep["out"] == "small" and took < 2.0, took
    assert _read_all(stall)["out"] == big  # and the slow reader still gets all of it


def test_fk_06_a_reply_nobody_takes_is_dropped_at_the_write_deadline(tmp_path, serve, monkeypatch):
    monkeypatch.setattr(daemon, "WRITE_DEADLINE", 0.3)
    srv = serve(lambda r: {"rc": 0, "out": "x" * 3_000_000, "err": ""})
    stall = socket.socket(socket.AF_UNIX)
    stall.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
    stall.connect(srv.path)
    stall.sendall(_raw(["ls", "--json"], tmp_path))
    stall.shutdown(socket.SHUT_WR)
    wait_for(lambda: srv.conns == [] and srv.jobs == {}, timeout=8, desc="conns and jobs drained")
    assert srv.conns == [] and srv.jobs == {}
    stall.close()


def test_fk_07_a_request_that_never_finishes_is_dropped_at_the_read_deadline(
    tmp_path, serve, monkeypatch
):
    monkeypatch.setattr(daemon, "READ_DEADLINE", 0.2)
    srv = serve(_slow())
    s = socket.socket(socket.AF_UNIX)
    s.connect(srv.path)
    s.sendall(b'{"argv"')  # and then silence
    s.settimeout(5)
    assert s.recv(10) == b""  # the daemon closed it
    s.close()
    assert srv.conns == []


def _client_process(srv, argv, home):
    """A client in its OWN process, so killing it really closes its socket (a forked test child
    would inherit a socket opened in the pytest process and keep it alive)."""
    import subprocess
    import sys

    code = (
        "import socket,sys,time;s=socket.socket(socket.AF_UNIX);s.connect(sys.argv[1]);"
        "s.sendall(sys.stdin.buffer.read());s.shutdown(socket.SHUT_WR);time.sleep(60)"
    )
    pr = subprocess.Popen(
        [sys.executable, "-c", code, srv.path], stdin=subprocess.PIPE, close_fds=True
    )
    pr.stdin.write(_raw(argv, home))
    pr.stdin.close()
    return pr


def test_fk_08_a_client_that_leaves_ends_an_uncached_child_but_not_a_cached_one(tmp_path, serve):
    def run(req):
        time.sleep(1.5)  # pragma: no cover  # forked-child
        return {"rc": 0, "out": "late", "err": ""}  # pragma: no cover  # forked-child

    srv = serve(run, ttl=5.0)
    p = _client_process(srv, ["peek", "x"], tmp_path)
    c = _client_process(srv, ["ls", "--json"], tmp_path)
    deadline = time.monotonic() + 5
    while len(srv.jobs) < 2 and time.monotonic() < deadline:
        time.sleep(0.02)
    assert len(srv.jobs) == 2
    p.kill()
    c.kill()
    p.wait()
    c.wait()
    time.sleep(0.2)
    assert [j.argv[0] for j in srv.jobs.values()] == ["ls"]  # the peek child is gone, ls runs on
    time.sleep(1.6)
    assert not srv.jobs and srv.cache  # and its reply was cached for the next asker
    assert _ask(srv, ["ls", "--json"], tmp_path)[0]["out"] == "late"


def test_fk_09_the_daemon_process_has_no_thread_and_the_guard_refuses_when_it_has_one(
    tmp_path, serve
):
    assert daemon.Server(str(tmp_path))._threads is threading.active_count
    srv = serve(_slow(0))
    srv._threads = lambda: 3
    assert _ask(srv, ["top", "--json"], tmp_path)[0] == {"fallback": True}
    assert "fork refused: 3 threads" in open(os.path.join(str(tmp_path), "cctd-client.log")).read()
    assert gc.get_freeze_count() > 0  # the parent's heap is frozen before it serves


def test_fk_10_the_other_refusals_work_on_the_fork_path_too(tmp_path, serve, monkeypatch):
    srv = serve(_slow(0))
    assert _ask(srv, ["send", "a", "b"], tmp_path)[0] == {"fallback": True}  # not allow-listed
    monkeypatch.setattr(daemon, "MAX_REQUEST", 100)
    assert _ask(srv, ["top", "--json", "--pad", "x" * 300], tmp_path)[0] == {"fallback": True}
    monkeypatch.setattr(daemon, "MAX_REQUEST", 1 << 20)
    monkeypatch.setattr(os, "getuid", lambda: 4242)
    assert _ask(srv, ["top", "--json"], tmp_path)[0] == {"fallback": True}  # not our uid
    monkeypatch.undo()
    srv.stamp = -1.0  # the sources changed: answer fallback, then the loop ends
    assert _ask(srv, ["top", "--json"], tmp_path)[0] == {"fallback": True}


def test_fk_11_a_cached_reply_is_answered_by_the_parent_without_a_child(tmp_path, serve):
    srv = serve(_slow(0), ttl=5.0)
    first = _ask(srv, ["top", "--json"], tmp_path)[0]
    assert _ask(srv, ["top", "--json"], tmp_path)[0] == first  # same pid in the text: no new run
    assert len(srv.cache) == 1


def test_fk_12_a_child_that_spawns_a_detached_grandchild_leaves_no_zombie(tmp_path, serve):
    import subprocess

    def run(req):
        subprocess.Popen(  # pragma: no cover  # forked-child
            ["sleep", "2"],
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return {"rc": 0, "out": "ok", "err": ""}  # pragma: no cover  # forked-child

    srv = serve(run)
    # the grandchild may still hold the pipe; the parent goes by the framed reply, not by EOF
    rep, took = _ask(srv, ["ls", "--json"], tmp_path)
    assert rep["out"] == "ok" and took < 1.5, took
    time.sleep(0.7)
    assert not _zombies()


# ------------------------------------------------------------- the pieces, without forking


def _bare(tmp_path):
    srv = daemon.Server(str(tmp_path), 0.0, fork=True)
    srv._threads = lambda: 1
    return srv


def test_fk_13_the_child_closes_the_parents_descriptors_and_writes_one_frame(tmp_path, monkeypatch):
    srv = _bare(tmp_path)
    r, w = os.pipe()
    other_r, other_w = os.pipe()
    exits = []
    srv._exit = exits.append
    srv.srv = socket.socket(socket.AF_UNIX)
    a, b = socket.socketpair()
    srv.conns.append(daemon._Conn(a, os.getuid(), 0.0))
    srv.jobs["k"] = daemon._Job(1, other_r, "k", ["ls"], "k", 0.0)
    monkeypatch.setattr(daemon, "run_request", lambda req: {"rc": 3, "out": "O", "err": "E"})
    srv._child({"argv": ["_hb-status", "x"]}, os.dup(r), w)
    assert exits == [0]
    n = int.from_bytes(os.read(r, 8), "big")
    assert json.loads(os.read(r, n)) == {"rc": 3, "out": "O", "err": "E", "empty_ok": True}
    assert srv.srv.fileno() == -1 and a.fileno() == -1  # the listener and the client are closed
    with pytest.raises(OSError):
        os.fstat(other_r)  # so is every other child's pipe
    b.close()
    os.close(other_w)


def test_fk_14_a_child_that_fails_exits_nonzero_without_a_frame(tmp_path, monkeypatch):
    srv = _bare(tmp_path)
    r, w = os.pipe()
    exits = []
    srv._exit = exits.append

    def boom(req):
        raise KeyboardInterrupt

    monkeypatch.setattr(daemon, "run_request", boom)
    srv._child({"argv": ["ls"]}, os.dup(r), w)
    assert exits == [1]
    os.close(w)
    assert os.read(r, 10) == b""


_NOPID = 2**22 + 77  # no such process: a fake job must never signal pid 0 (our own group)


class _Sock:
    """A stand-in client socket whose calls raise what a real one can."""

    def __init__(self, recv=None, creds=None, send=None):
        self._recv, self._creds, self._send = recv, creds, send
        self.closed = False

    def recv(self, n):
        raise self._recv

    def send(self, b):
        raise self._send

    def getsockopt(self, *a):
        raise self._creds

    def setblocking(self, flag):
        pass

    def fileno(self):
        return 99

    def close(self):
        self.closed = True


def _conn(sock=None):
    return daemon._Conn(sock or _Sock(), os.getuid(), time.monotonic())


def test_fk_15_dropping_is_idempotent_and_tolerates_a_client_without_a_job(tmp_path):
    srv = _bare(tmp_path)
    c = _conn()
    srv.conns.append(c)
    srv._drop(c)
    srv._drop(c)  # already closed: nothing happens
    assert c.sock.closed and srv.conns == []
    j = daemon._Job(_NOPID, -1, "k", ["peek"], "k", 0.0)
    c2 = _conn()
    c2.job = j  # claims a job that does not list it as a waiter
    srv.conns.append(c2)
    srv._drop(c2)
    assert j.waiters == []


def test_fk_16_reaping_forgets_pids_that_are_not_ours(tmp_path):
    srv = _bare(tmp_path)
    srv.reaping.append(2**22 + 5)  # no such child: ChildProcessError
    srv._reap()
    assert srv.reaping == []


def test_fk_17_spawn_survives_a_pipe_a_fork_or_a_child_branch(tmp_path, monkeypatch):
    srv = _bare(tmp_path)
    real_pipe = os.pipe
    monkeypatch.setattr(os, "pipe", lambda: (_ for _ in ()).throw(OSError("no fds")))
    assert srv._spawn({}, "k", ["ls"], "k") is None
    monkeypatch.setattr(os, "pipe", real_pipe)

    def no_fork():
        raise OSError("EAGAIN")

    srv._fork = no_fork
    assert srv._spawn({}, "k", ["ls"], "k") is None
    seen = []
    srv._fork = lambda: 0  # this process "is" the child
    srv._child = lambda req, r, w: seen.append((req, r is not None))
    assert srv._spawn({"a": 1}, "k", ["ls"], "k") is None
    assert seen == [({"a": 1}, True)]
    srv._fork = lambda: 4242  # a parent: a job over the read end
    srv._child = None
    job = srv._spawn({}, "k", ["ls"], "k")
    assert job.pid == 4242 and job.store == "k"
    os.close(job.rfd)


def test_fk_18_accept_and_read_errors_drop_the_connection_quietly(tmp_path):
    srv = _bare(tmp_path)
    ls = socket.socket(socket.AF_UNIX)
    ls.bind(str(tmp_path / "s"))
    ls.listen(1)
    ls.setblocking(False)
    srv._accept(ls)  # nothing waiting: accept raises, nothing is added
    assert srv.conns == []

    class Listener:
        def accept(self):
            return _Sock(creds=OSError("no creds")), None

    srv._accept(Listener())
    assert srv.conns == []
    for exc, left in ((BlockingIOError(), 1), (OSError("reset"), 0)):
        c = _conn(_Sock(recv=exc))
        srv.conns.append(c)
        srv._read_conn(c)
        assert len(srv.conns) == left
        srv.conns.clear()
    ls.close()


def test_fk_19_bad_child_replies_are_fallbacks(tmp_path, monkeypatch):
    srv = _bare(tmp_path)
    for payload in (b"not json", b"[1, 2]"):
        r, w = os.pipe()
        os.write(w, len(payload).to_bytes(8, "big") + payload)
        c = _conn()
        job = daemon._Job(_NOPID, r, "k", ["ls"], "k", 0.0)
        job.waiters.append(c)
        c.job = job
        srv.jobs["k"] = job
        replies = []
        srv._reply = lambda conn, rep, replies=replies: replies.append(rep)
        srv._read_job(job)
        assert replies == [{"fallback": True}] and "k" not in srv.jobs
        os.close(w)
    # a read that would block, and one that fails
    r, w = os.pipe()
    job = daemon._Job(_NOPID, r, "k", ["ls"], "k", 0.0)
    srv.jobs["k"] = job
    real_read = os.read
    monkeypatch.setattr(os, "read", lambda fd, n: (_ for _ in ()).throw(BlockingIOError()))
    srv._read_job(job)
    assert "k" in srv.jobs  # still waiting
    monkeypatch.setattr(os, "read", lambda fd, n: (_ for _ in ()).throw(OSError("EIO")))
    srv._read_job(job)
    assert "k" not in srv.jobs  # treated as EOF: no reply
    monkeypatch.setattr(os, "read", real_read)
    os.close(w)


def test_fk_20_events_deadlines_and_the_stale_loop(tmp_path, monkeypatch):
    srv = _bare(tmp_path)
    gone = _conn()
    gone.closed = True
    srv._event(gone, 0)  # a closed connection: ignored
    live = _conn()
    live.job = daemon._Job(_NOPID, -1, "k", ["ls"], "k", 0.0)
    srv.conns.append(live)
    srv._event(live, select.POLLIN)  # waiting, readable but no hangup: nothing to do
    assert srv.conns == [live]
    # a child past its deadline is ended with a fallback for its waiters
    r, w = os.pipe()
    job = daemon._Job(_NOPID, r, "old", ["ls"], "old", time.monotonic() - 1000)
    srv.jobs["old"] = job
    srv._expire()
    assert "old" not in srv.jobs
    os.close(w)
    # a stale server stops accepting; a job that finished earlier in the tick is skipped
    ls = socket.socket(socket.AF_UNIX)
    ls.bind(str(tmp_path / "s2"))
    ls.listen(1)
    srv.stale = True
    r2, w2 = os.pipe()
    ghost = daemon._Job(_NOPID, r2, "ghost", ["ls"], "ghost", time.monotonic())
    srv.jobs["ghost"] = ghost
    os.write(w2, b"x")
    real = srv._read_job
    seen = []
    srv._read_job = lambda j: seen.append(j) or srv.jobs.pop("ghost")
    srv._tick(ls)
    assert seen == [ghost]
    srv._tick(ls)  # nothing left to poll but the connection
    os.close(r2)
    os.close(w2)
    ls.close()
    srv._read_job = real


def test_fk_21_reap_children_without_the_remote_module(monkeypatch):
    monkeypatch.delitem(sys.modules, "cct.remote", raising=False)
    daemon.reap_children()  # a daemon that never hopped has nothing to reap


def test_fk_22_a_job_ended_by_its_clients_hangup_is_not_read_again_in_the_same_tick(tmp_path):
    srv = _bare(tmp_path)
    a, b = socket.socketpair()
    b.close()  # the client is gone
    r, w = os.pipe()
    os.write(w, b"x")  # and the child has output pending in the same poll batch
    job = daemon._Job(_NOPID, r, "peek#1", ["peek", "x"], "peek#1", time.monotonic())
    c = daemon._Conn(a, os.getuid(), time.monotonic())
    c.job = job
    job.waiters.append(c)
    srv.conns.append(c)
    srv.jobs["peek#1"] = job
    ls = socket.socket(socket.AF_UNIX)
    ls.bind(str(tmp_path / "s3"))
    ls.listen(1)
    srv.stale = True
    srv._tick(ls)
    assert srv.jobs == {} and srv.conns == []  # the peek child was ended, its pipe not re-read
    os.close(w)
    ls.close()


def test_fk_23_a_reply_that_cannot_be_sent_is_kept_or_dropped_not_lost(tmp_path):
    # the socket-buffer-full and client-reset arms of _flush, driven directly: whether a real
    # socket hits them depends on timing, so the suite must not rely on a race to cover them
    srv = _bare(tmp_path)
    for exc, left in ((BlockingIOError(), 1), (OSError("reset"), 0)):
        c = _conn(_Sock(send=exc))
        c.out = b"reply"
        srv.conns.append(c)
        srv._flush(c)
        assert len(srv.conns) == left and c.sent == 0
        srv.conns.clear()


def test_fk_24_a_stale_server_ends_every_job_and_reaps_before_it_returns(tmp_path):
    # the shutdown tail of _serve_poll with a job still running and one child already ended
    srv = _bare(tmp_path)
    srv.stale = True
    r, w = os.pipe()
    srv.jobs["j"] = daemon._Job(_NOPID, r, "j", ["ls"], "j", time.monotonic())
    srv.reaping.append(_NOPID + 1)  # not our child: waitpid says so, and it is forgotten
    live = _conn()
    srv.conns.append(live)
    srv._serve_poll(socket.socket(socket.AF_UNIX))
    os.close(w)
    assert srv.jobs == {} and srv.conns == [] and srv.reaping == [] and live.sock.closed
