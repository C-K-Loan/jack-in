"""M25: the ancestor chain comes from /proc on Linux and from `ps` for any doubt; never half."""

import os
import shutil
import subprocess
import sys

import pytest

from cct import lifecycle

linux_only = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="/proc fast path")


@linux_only
def test_chain_matches_ps_for_this_process():
    """PARITY: for our own chain the /proc read gives the ps answer, ppid AND tty, hop by hop."""
    fast = lifecycle._proc_chain(os.getpid())
    assert fast and os.getpid() in fast
    table = lifecycle._ps_scan()
    for pid, (ppid, tty) in fast.items():
        assert table[pid] == (ppid, tty), pid
    pid, seen = os.getpid(), set()  # the chain ends where ps's own walk ends
    while pid > 1 and pid not in seen:
        seen.add(pid)
        pid = table[pid][0]
    assert set(fast) == seen


def test_an_unnameable_tty_falls_back_whole(monkeypatch):
    """A tty major the ps spelling is not known for is a doubt: no partial chain."""
    import io

    # the walk opens exactly one file here (our own stat) and stops at the first doubt
    monkeypatch.setattr(
        "builtins.open",
        lambda path, *a, **k: io.StringIO(f"{os.getpid()} (x) S 1 1 1 {(9 << 8) | 3} 0\n"),
    )
    assert lifecycle._proc_chain(os.getpid()) is None


@linux_only
def test_a_vanished_ancestor_or_garbage_falls_back_whole(monkeypatch):
    real = open

    def broken(path, *a, **k):
        if (
            str(path).startswith("/proc/")
            and str(path).endswith("/stat")
            and str(os.getppid()) in str(path)
        ):
            raise FileNotFoundError(path)  # the parent exits mid-walk
        return real(path, *a, **k)

    monkeypatch.setattr("builtins.open", broken)
    assert lifecycle._proc_chain(os.getpid()) is None

    import io

    monkeypatch.setattr("builtins.open", lambda path, *a, **k: io.StringIO("no parens here"))
    assert lifecycle._proc_chain(os.getpid()) is None


def test_not_linux_is_a_fallback(monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    assert lifecycle._proc_chain(os.getpid()) is None


def test_the_helper_takes_the_whole_ps_table_when_the_fast_path_declines(monkeypatch):
    table = {1: (0, "?"), 7: (1, "pts/3"), 9: (7, "pts/3")}
    monkeypatch.setattr(lifecycle, "_proc_chain", lambda pid: None)
    monkeypatch.setattr(lifecycle, "_ps_parents", lambda: table)
    assert lifecycle._ancestor_parents(9) == table


@linux_only
def test_the_ancestry_walk_spawns_no_ps_on_linux(monkeypatch):
    """RED on main: `_self_by_ancestry` forked `ps -e` (~50 ms) on every send."""
    monkeypatch.setattr(lifecycle.subprocess, "run", None)  # any fork would raise TypeError
    assert lifecycle._ancestor_parents(os.getpid())


@linux_only
def test_self_by_ancestry_resolves_a_pane_parent_without_forking_ps(monkeypatch):
    """The send path itself: our parent is a pane's pid -> RESOLVED, and no `ps -e` was run."""
    import types

    class R:
        returncode = 0
        stderr = ""
        stdout = f"/dev/pts/999|{os.getppid()}|my-pane\n"

    world = types.SimpleNamespace(
        tmux=types.SimpleNamespace(run=lambda *a, **k: R(), trusted_panes=lambda name: R.stdout)
    )
    monkeypatch.setattr(lifecycle.subprocess, "run", None)  # any fork would raise TypeError
    assert lifecycle._self_by_ancestry(world) == ("my-pane", lifecycle.SELF_RESOLVED)


# ── the down-walk: codexid._proc_descendants ─────────────────────────────────────────────────
@pytest.fixture
def tree():
    """root `sh` -> (sleep, sh -> sleep): a real two-level tree."""
    p = subprocess.Popen(["sh", "-c", "sleep 30 & sh -c 'sleep 30 & wait' & wait"])
    from conftest import wait_for

    wait_for(lambda: len(_walk(p.pid) or ()) >= 4, desc="the two-level tree to exist")
    yield p
    import contextlib
    import signal

    for pid in _walk(p.pid) or {p.pid}:
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGKILL)
    p.wait()


def _walk(pid):
    from cct import codexid

    return codexid._proc_descendants(pid)


@linux_only
def test_down_walk_matches_ps_for_a_real_tree(tree):
    """PARITY: the /proc down-walk finds the same set the ps table gives."""
    from cct import codexid

    fast = _walk(tree.pid)
    via_ps = codexid._descendants(tree.pid, lifecycle._ps_scan())
    assert fast == via_ps and len(fast) >= 4


@linux_only
def test_down_walk_never_adds_a_pid_outside_the_tree(tree):
    """No wrong yes: every pid it returns IS under the root (ps agrees), and an unrelated live
    pid (ours) is never in the set."""
    fast = _walk(tree.pid)
    assert os.getpid() not in fast and os.getppid() not in fast
    table = lifecycle._ps_scan()
    for pid in fast - {tree.pid}:
        chain, p = set(), pid
        while p > 1 and p not in chain:
            chain.add(p)
            p = table[p][0]
        assert tree.pid in chain


@linux_only
def test_a_process_that_exits_mid_walk_is_left_out_not_invented(tree, monkeypatch):
    """The kernel's children files are not race-safe: a process that exits mid-walk loses its
    subtree, which for every reader means 'not trusted' (a smaller set), never a pid added."""
    full = _walk(tree.pid)
    table = lifecycle._ps_scan()
    parents_of_someone = {ppid for ppid, _ in table.values()}
    victim = sorted(p for p in full - {tree.pid} if p in parents_of_someone)[0]  # has children
    real_listdir, real_exists = os.listdir, os.path.exists

    def gone_listdir(path):
        if str(path) == f"/proc/{victim}/task":
            raise FileNotFoundError(path)
        return real_listdir(path)

    monkeypatch.setattr(os, "listdir", gone_listdir)
    monkeypatch.setattr(
        os.path, "exists", lambda p: False if str(p) == f"/proc/{victim}" else real_exists(p)
    )
    cut = _walk(tree.pid)
    assert cut is not None and victim in cut  # the victim itself was reached ...
    assert cut < full  # ... its subtree was not: a smaller set, never a bigger one


@linux_only
def test_a_live_process_that_loses_a_thread_mid_walk_asks_ps_whole(tree, monkeypatch):
    """Fable review #485 item 2: one thread exiting between listdir and open must not drop a LIVE
    process's whole subtree (its children may already sit under a sibling thread): ps decides."""
    full = _walk(tree.pid)
    victim = sorted(full - {tree.pid})[0]
    real_open = open

    def lost_thread(path, *a, **k):
        if str(path).startswith(f"/proc/{victim}/task/") and str(path).endswith("/children"):
            raise FileNotFoundError(path)  # the tid vanished; /proc/<victim> itself is alive
        return real_open(path, *a, **k)

    monkeypatch.setattr("builtins.open", lost_thread)
    assert _walk(tree.pid) is None


def test_an_unreadable_root_or_no_children_files_asks_ps(monkeypatch):
    from cct import codexid

    monkeypatch.setattr(
        codexid.os, "listdir", lambda p: (_ for _ in ()).throw(FileNotFoundError(p))
    )
    assert codexid._proc_descendants(os.getpid()) is None
    assert codexid._proc_descendants(2**30) is None  # a root that does not exist at all
    monkeypatch.setattr(codexid.os, "listdir", lambda p: (_ for _ in ()).throw(PermissionError(p)))
    assert codexid._proc_descendants(os.getpid()) is None
    monkeypatch.setattr(sys, "platform", "darwin")
    assert codexid._proc_descendants(os.getpid()) is None


def test_descendants_uses_the_ps_table_when_the_down_walk_declines(monkeypatch):
    from cct import codexid

    monkeypatch.setattr(codexid, "_proc_descendants", lambda pid: None)
    monkeypatch.setattr(lifecycle, "_ps_parents", lambda: {5: (1, "?"), 6: (5, "?"), 9: (1, "?")})
    assert codexid._descendants(5) == {5, 6}


def test_a_shared_table_is_still_used_when_given(monkeypatch):
    """`ls` passes ONE table for every pane: the down-walk must not override it."""
    from cct import codexid

    monkeypatch.setattr(codexid, "_proc_descendants", lambda pid: pytest.fail("down-walk used"))
    assert codexid._descendants(5, {5: (1, "?"), 6: (5, "?")}) == {5, 6}


@linux_only
def test_a_missed_pid_fails_closed_at_the_ipc_socket_check(tmp_path, monkeypatch, iso):
    """The socket-owner check: if the walk MISSES the engine's pid, its socket is not found (None,
    so the send falls back to the pane), never found for a pid outside the set."""
    import types

    from cct import codexid, ipc

    sockdir = tmp_path / "socks"
    sockdir.mkdir()
    import socket

    s = socket.socket(socket.AF_UNIX)
    s.bind(str(sockdir / "4242.sock"))  # the engine's socket, pid 4242
    monkeypatch.setattr(ipc, "socket_dirs", lambda cfg: [str(sockdir)])

    class R:
        returncode = 0
        stdout = "1000\n"

    world = types.SimpleNamespace(tmux=types.SimpleNamespace(run=lambda *a, **k: R()))
    monkeypatch.setattr(codexid, "_descendants", lambda pane, parents=None, **k: {1000, 4242})
    assert ipc.socket_for(iso.cfg, world, "x") == str(sockdir / "4242.sock")  # found when in set
    monkeypatch.setattr(
        codexid, "_descendants", lambda pane, parents=None, **k: {1000}
    )  # 4242 MISSED
    assert ipc.socket_for(iso.cfg, world, "x") is None  # fail closed
    s.close()


@linux_only
def test_descendants_forks_no_ps_on_linux(tree, monkeypatch):
    """RED on main: every send forked `ps -e` (~50 ms) just to list a pane's descendants."""
    from cct import codexid

    monkeypatch.setattr(lifecycle.subprocess, "run", None)  # any fork would raise TypeError
    assert len(codexid._descendants(tree.pid)) >= 4


@pytest.mark.parametrize(
    ("tty_nr", "name"),
    [(0, "?"), ((136 << 8) | 3, "pts/3"), ((137 << 8) | 5, "pts/261"), ((4 << 8) | 1, "tty1")],
)
def test_the_tty_is_named_the_way_ps_spells_it(monkeypatch, tty_nr, name):
    """tty_nr -> the same spelling `ps -o tty=` prints, for each kind of controlling terminal."""
    import io

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(
        "builtins.open",
        lambda path, *a, **k: io.StringIO(f"4321 (a b) c) S 1 4321 4321 {tty_nr} 0 0\n"),
    )
    assert lifecycle._proc_chain(4321) == {4321: (1, name)}  # comm holding spaces and ")" parses


def test_descendants_exact_always_takes_the_ps_table(monkeypatch):
    """Fable review #485 item 1: a reader that concludes from the set being COMPLETE must never
    see the down-walk's possibly-smaller set."""
    from cct import codexid

    monkeypatch.setattr(codexid, "_proc_descendants", lambda pid: pytest.fail("fast path used"))
    monkeypatch.setattr(lifecycle, "_ps_parents", lambda: {5: (1, "?"), 6: (5, "?"), 7: (6, "?")})
    assert codexid._descendants(5, exact=True) == {5, 6, 7}


def test_session_id_for_pane_never_uses_the_down_walk(iso, monkeypatch):
    """Two rollout holders must stay two: a down-walk that MISSED one would read as a confident
    single id. The id reader asks for the exact (ps) set, for the pane and for each extra root."""
    from cct import codexid

    seen = []

    def spy(pane, parents=None, **k):
        seen.append((pane, k))
        return {pane}

    monkeypatch.setattr(codexid, "_descendants", spy)
    monkeypatch.setattr(codexid, "_open_targets", lambda pid: [])
    codexid.session_id_for_pane(iso.cfg, 100, extra_roots=(200,))
    assert seen == [(100, {"exact": True}), (200, {"exact": True})]


def test_engine_pid_retries_a_missed_engine_against_the_ps_table(iso, monkeypatch):
    """Fable review #485 item 1b: a miss would silently mean 'default account dir', so the
    cheap walk is retried exactly once against the full table before giving up."""
    import types

    from cct import codexid, inbound, ptyhost

    monkeypatch.setattr(ptyhost, "extra_roots", lambda cfg, m, name: [])
    world = types.SimpleNamespace(tmux=types.SimpleNamespace(display=lambda n, f: "100"))
    calls = []

    def walk(pane, parents=None, *, exact=False):
        calls.append(exact)
        return {100, 101} if exact else {100}  # the fast walk MISSES the engine (101)

    monkeypatch.setattr(codexid, "_descendants", walk)
    monkeypatch.setattr(inbound, "_argv", lambda pid: ["claude"] if pid == 101 else ["bash"])
    assert inbound._engine_pid(iso.cfg, world, "x", {}) == 101
    assert calls == [False, True]
    monkeypatch.setattr(inbound, "_argv", lambda pid: ["bash"])
    calls.clear()
    assert inbound._engine_pid(iso.cfg, world, "x", {}) == 0 and calls == [False, True]


@linux_only
@pytest.mark.skipif(not shutil.which("setsid"), reason="setsid not installed")
def test_the_chain_matches_ps_under_a_real_controlling_pty():
    """PARITY under a REAL pts tty (pytest's own chain is usually tty '?'): the spelling
    `pts/N` the /proc path builds equals what `ps -o tty=` prints for the same process."""
    import pty

    master, slave = pty.openpty()
    code = (
        "import os, subprocess; from cct import lifecycle as l;"
        "c = l._proc_chain(os.getpid());"
        "cmd = ['ps', '-o', 'tty=', '-p', str(os.getpid())];"
        "ps = subprocess.run(cmd, capture_output=True, text=True).stdout.strip();"
        "print(c[os.getpid()][1], ps)"
    )
    env = dict(
        os.environ, PYTHONPATH=os.path.dirname(os.path.dirname(os.path.abspath(lifecycle.__file__)))
    )
    try:
        r = subprocess.run(
            ["setsid", "-c", sys.executable, "-c", code],
            stdin=slave,
            capture_output=True,
            text=True,
            env=env,
            timeout=30,
        )
    finally:
        os.close(master)
        os.close(slave)
    fast, ps_tty = r.stdout.split()
    assert fast.startswith("pts/") and fast == ps_tty, r.stdout + r.stderr


def test_engine_ancestor_reads_the_one_ancestry_helper(iso, monkeypatch):
    """workerid.engine_ancestor takes its chain from `_ancestor_parents(os.getpid())`."""
    import types

    from cct import workerid

    os.makedirs(iso.cfg.pty_dir, exist_ok=True)
    seen = []
    monkeypatch.setattr(
        lifecycle, "_ancestor_parents", lambda pid: seen.append(pid) or {pid: (1, "?")}
    )
    assert workerid.engine_ancestor(iso.cfg, types.SimpleNamespace()) == ""
    assert seen == [os.getpid()]
