"""SWEEP: `cct sweep` reaps leaked dmypy, test orphans and test tmux servers (fake /proc)."""

import json
import os
import signal
import subprocess

import pytest

from cct import cli
from cct import sweep as S
from cct.config import Config
from cct.errors import CctError

TCK = os.sysconf("SC_CLK_TCK")
NOW = 2_000_000.0
BOOT = 1_000_000
H = 3600
BOOT_ARG = (
    "import sys;sys.path.insert(0,sys.argv[1]);"
    "from cct.ptyholder import main;raise SystemExit(main(sys.argv[2:]))"
)
DUMMY = ["python3", "/x/test/dummy-engine/dummy-engine", "--session-id", "u-1", "--model", "sonnet"]
SANDBOX = "/tmp/cctt-sandbox-aaaaaa-xyz/t1/cct"


@pytest.fixture
def world(tmp_path):
    root = tmp_path / "proc"
    root.mkdir()
    (root / "stat").write_text(f"cpu 1 2 3\nbtime {BOOT}\n")
    cfg = Config.from_env({"HOME": str(tmp_path), "CCT_DIR": str(tmp_path / "cct")})

    class W:
        pass

    w = W()
    w.root, w.cfg, w.tmp = root, cfg, tmp_path

    def add(pid, ppid, argv, age, cwd=None):
        d = root / str(pid)
        d.mkdir()
        start = int((NOW - age - BOOT) * TCK)
        (d / "stat").write_text(f"{pid} (a b) S {ppid} " + "0 " * 17 + f"{start}\n")
        (d / "cmdline").write_bytes(b"\0".join(a.encode() for a in argv) + b"\0")
        if cwd:
            os.symlink(cwd, d / "cwd")

    w.add = add
    w.plan = lambda **kw: S.plan(cfg, S.scan(str(root), now=NOW), NOW, **kw)
    return w


def kinds(rows):
    return sorted((r.cls, r.pid) for r in rows)


def test_scan_skips_foreign_unreadable_and_kernel_threads(world):
    world.add(10, 1, ["a"], 5)
    world.add(11, 1, [], 5)  # kernel thread: empty cmdline
    (world.root / "12").mkdir()  # no stat file
    (world.root / "self").mkdir()
    (world.root / "13").mkdir()
    (world.root / "13" / "stat").write_text("13 (a) S x\n")  # unparsable
    assert [p.pid for p in S.scan(str(world.root), now=NOW)] == [10]
    assert S.scan(str(world.root), uid=os.getuid() + 1, now=NOW) == []
    (world.root / "stat").write_text("cpu 1\n")  # no btime line: ages are meaningless, but no crash
    assert [p.pid for p in S.scan(str(world.root))] == [10]
    (world.root / "stat").unlink()
    assert S.scan(str(world.root)) == []


def test_scan_default_clock_and_real_proc():
    mine = {p.pid for p in S.scan()}
    assert os.getpid() in mine


def test_dmypy_idle_old_daemon_of_a_worktree(world):
    wt = world.tmp / "cct-wt-x"
    wt.mkdir()
    for n, cwd, age in (
        (1, wt, 3 * H),  # old, no status file at all -> idle by process age
        (2, world.tmp / "cct-prod", 3 * H),  # prod checkout: untouchable
        (3, world.tmp / "cct-train3" / "sub", 3 * H),  # train checkout
        (4, wt, H),  # young
    ):
        cwd.mkdir(parents=True, exist_ok=True)
        world.add(
            100 + n,
            1,
            ["/v/python", "/v/bin/dmypy", "--status-file", ".dmypy.json", "run"],
            age,
            str(cwd),
        )
    assert kinds(world.plan()) == [("dmypy", 101)]


def test_dmypy_recent_cache_activity_keeps_it_and_live_parent_keeps_it(world):
    busy, quiet = world.tmp / "busy", world.tmp / "quiet"
    busy.mkdir()
    quiet.mkdir()
    (busy / ".dmypy.json").write_text("{}")
    os.utime(busy / ".dmypy.json", (NOW - 60, NOW - 60))  # touched a minute ago
    (quiet / ".mypy_cache").mkdir()
    os.utime(quiet / ".mypy_cache", (NOW - 5 * H, NOW - 5 * H))
    dm = ["/v/python", "/v/bin/dmypy", "run"]
    world.add(1, 1, ["bash"], 9 * H)
    world.add(200, 1, dm, 3 * H, str(busy))
    world.add(201, 1, dm, 3 * H, str(quiet))
    world.add(202, 1, ["bash"], 9 * H)
    world.add(203, 1, dm, 3 * H)  # no cwd readable
    world.add(204, 1, ["python", "-m", "mypy"], 3 * H, str(quiet))  # not a dmypy shape
    world.add(205, 202, dm, 3 * H, str(quiet))  # a live shell still owns it
    assert kinds(world.plan()) == [("dmypy", 201)]


def test_test_orphans_dummy_engine_and_holder_shapes(world):
    world.add(300, 1, ["systemd", "--user"], 9 * H)
    world.add(301, 1, ["bash"], 9 * H)
    world.add(310, 1, DUMMY, 2 * H)  # ppid 1
    world.add(311, 300, DUMMY, 2 * H)  # systemd --user parent
    world.add(312, 999, DUMMY, 2 * H)  # parent gone
    world.add(313, 301, DUMMY, 2 * H)  # live shell parent
    world.add(314, 1, DUMMY, H // 2)  # young
    world.add(
        315, 1, ["python3", "/x/test/dummy-engine/dummy-engine", "--help"], 2 * H
    )  # no session
    world.add(316, 1, ["python3", "-c", "import time"], 2 * H)  # a bare python -c
    world.add(317, 1, ["python3", "/x/test/dummy-engine/dummy-engine", "--resume", "u"], 2 * H)
    world.add(318, 301, ["systemd", "--system"], 9 * H)
    world.add(319, 318, DUMMY, 2 * H)  # parent is a non-user systemd
    world.add(320, 1, ["python3"], 2 * H)  # no dummy-engine path
    holder = [
        "/v/python3",
        "-S",
        "-I",
        "-c",
        BOOT_ARG,
        "/root",
        "--cct-dir",
        SANDBOX,
        "--pty-dir",
        "/p",
    ]
    world.add(330, 1, holder, 2 * H)
    world.add(331, 1, [holder[0], "-c", *holder[4:]], 2 * H)  # no -S -I
    world.add(332, 1, [holder[0], "-c", BOOT_ARG, "/r", "--cct-dir", "/home/u/.cct"], 2 * H)  # PROD
    world.add(333, 1, [holder[0], "-S", "-x", "-c", BOOT_ARG, "--cct-dir", SANDBOX], 2 * H)
    world.add(334, 1, [holder[0], "-c", "import os", "--cct-dir", SANDBOX], 2 * H)
    world.add(335, 1, ["/bin/sh", "-c", BOOT_ARG, "--cct-dir", SANDBOX], 2 * H)
    world.add(336, 1, [holder[0], "-S", "-I", "-c"], 2 * H)  # -c with nothing after
    assert kinds(world.plan()) == [("orphan", n) for n in (310, 311, 312, 317, 330, 331)]


def test_live_session_registry_protects_pids_and_descendants(world):
    pty = world.tmp / "cct" / "pty"
    pty.mkdir(parents=True)
    (pty / "a.json").write_text(json.dumps({"holder_pid": 400, "engine_pid": "x", "face_pid": 401}))
    (pty / "a.modes.json").write_text(json.dumps({"holder_pid": 410}))
    (pty / "b.json").write_text("[1]")
    (pty / "c.holder").write_text("")
    holder = ["/v/python3", "-c", BOOT_ARG, "/r", "--cct-dir", SANDBOX]
    world.add(400, 1, holder, 3 * H)  # registered holder
    world.add(402, 400, DUMMY, 3 * H)  # its child (also protected: parent is registered)
    world.add(410, 1, DUMMY, 3 * H)  # only named in a modes file: NOT a registry pid
    assert kinds(world.plan()) == [("orphan", 410)]
    assert S.protected(world.cfg, S.scan(str(world.root), now=NOW)) == {400, 401, 402}
    os.rename(world.tmp / "cct" / "pty", world.tmp / "cct" / "gone")
    assert S.protected(world.cfg, []) == set()


def test_tmux_servers_only_test_sockets_and_old(world):
    tm = lambda sock, *rest: ["tmux", "-L", sock, "new-session", *rest]  # noqa: E731
    world.add(500, 1, tm("cct-test-aaaaaa-5"), 3 * H)
    world.add(501, 1, tm("cct-test-aaaaaa-6"), H)  # young
    world.add(502, 1, tm("default"), 9 * H)  # a real socket name
    world.add(503, 1, ["tmux", "new-session", "-d"], 9 * H)  # the DEFAULT server: no -L
    world.add(504, 1, tm("rmt-abc123"), 3 * H)
    world.add(505, 1, tm("rmt-notahex"), 3 * H)
    world.add(506, 1, ["tmux", "-L"], 3 * H)  # -L with no value
    rows = world.plan()
    assert kinds(rows) == [("tmux", 500), ("tmux", 504)]
    assert {r.sock for r in rows} == {"cct-test-aaaaaa-5", "rmt-abc123"}


def test_dead_test_sockets_are_listed_when_old_and_unanswered(world):
    sd = world.tmp / "socks"
    sd.mkdir()
    for n, age in (
        ("cct-test-aaaaaa-1", 3 * H),  # dead + old
        ("cct-test-aaaaaa-2", 3 * H),  # answers
        ("cct-test-aaaaaa-3", H),  # young
        ("cct-test-aaaaaa-4", 3 * H),  # has a live server process
        ("default", 9 * H),  # not a test name
    ):
        (sd / n).write_text("")
        os.utime(sd / n, (NOW - age, NOW - age))
    world.add(600, 1, ["tmux", "-L", "cct-test-aaaaaa-4", "new-session"], H)
    rows = world.plan(sockdir=str(sd), tmux_alive=lambda s: s.endswith("-2"))
    assert [(r.cls, r.sock) for r in rows] == [("socket", "cct-test-aaaaaa-1")]
    assert world.plan(sockdir=str(world.tmp / "nope"), tmux_alive=lambda s: False) == []
    assert world.plan(sockdir=str(sd)) == []  # no probe given: sockets are never judged


def test_socket_that_vanishes_during_the_listing_is_skipped(world, monkeypatch):
    monkeypatch.setattr(os, "listdir", lambda d: ["cct-test-aaaaaa-9"])
    assert world.plan(sockdir="/s", tmux_alive=lambda s: False) == []


def test_apply_kills_exact_pids_logs_and_skips_recycled_pids(world):
    world.add(700, 1, DUMMY, 2 * H)
    world.add(701, 1, DUMMY, 2 * H)
    world.add(702, 1, DUMMY, 2 * H)
    rows = world.plan()
    # 701's pid was recycled, 702 vanished, 700 stays as planned
    (world.root / "701" / "stat").write_text("701 (a) S 1 " + "0 " * 17 + "5\n")
    os.rename(world.root / "702", world.tmp / "702")
    sent = []
    res = S.apply(
        world.cfg, rows, NOW, proc_root=str(world.root), kill=lambda p, s: sent.append((p, s))
    )
    assert {r.pid: o for r, o in res} == {700: "killed", 701: "gone", 702: "gone"}
    assert sent == [(700, signal.SIGTERM)]
    log = open(os.path.join(world.cfg.cct_dir, "reaper.log")).read().splitlines()
    assert (
        len(log) == 1
        and "| killed | orphan | pid 700 | age 7200s | python3 /x/test/dummy-engine" in log[0]
    )


def test_apply_reports_a_kill_that_fails(world):
    world.add(710, 1, DUMMY, 2 * H)

    def boom(p, s):
        raise PermissionError

    res = S.apply(world.cfg, world.plan(), NOW, proc_root=str(world.root), kill=boom)
    assert [o for _, o in res] == ["failed"]


def test_apply_kills_tmux_server_then_moves_its_socket_to_trash(world):
    sd = world.tmp / "socks"
    sd.mkdir()
    (sd / "cct-test-aaaaaa-5").write_text("s")
    (sd / "cct-test-aaaaaa-6").write_text("s")
    (sd / "cct-test-aaaaaa-7").write_text("s")
    world.add(720, 1, ["tmux", "-L", "cct-test-aaaaaa-5", "new-session"], 3 * H)
    world.add(721, 1, ["tmux", "-L", "cct-test-aaaaaa-6", "new-session"], 3 * H)
    rows = world.plan()
    calls = []

    def tmux(args):
        calls.append(args)
        return 0 if "cct-test-aaaaaa-5" in args else 1

    def boom(pid, sig):
        raise OSError

    res = S.apply(
        world.cfg, rows, NOW, proc_root=str(world.root), sockdir=str(sd), tmux=tmux, kill=boom
    )
    assert {r.pid: o for r, o in res} == {720: "killed", 721: "failed"}
    assert sorted(calls) == [
        ["-L", "cct-test-aaaaaa-5", "kill-server"],
        ["-L", "cct-test-aaaaaa-6", "kill-server"],
    ]
    assert not (sd / "cct-test-aaaaaa-5").exists() and (sd / "cct-test-aaaaaa-6").exists()
    moved = list(
        (tmp_trash := __import__("pathlib").Path(world.cfg.cct_dir) / "trash").rglob(
            "cct-test-aaaaaa-5"
        )
    )
    assert len(moved) == 1
    # a socket row of a server that is already dead is moved; one that cannot be moved is `failed`
    dead = [
        S.Row("socket", 0, 3 * H, "cct-test-aaaaaa-7", "cct-test-aaaaaa-7"),
        S.Row("socket", 0, 3 * H, "cct-test-aaaaaa-8", "cct-test-aaaaaa-8"),
    ]
    res = S.apply(world.cfg, dead, NOW, sockdir=str(sd))
    assert [o for _, o in res] == ["moved", "failed"]
    # a tmux row with no socket dir still kills the server and just leaves the file alone
    one = [S.Row("tmux", 720, 1, "x", "cct-test-aaaaaa-5", rows[0].start)]
    assert [
        o for _, o in S.apply(world.cfg, one, NOW, proc_root=str(world.root), tmux=lambda a: 0)
    ] == ["killed"]
    assert (
        S.apply(world.cfg, [S.Row("socket", 0, 1, "h", "s")], NOW)[0][1] == "failed"
    )  # no sockdir


def test_tmux_runner_and_probe(tmp_path, monkeypatch):
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    (bin_ / "tmux").write_text('#!/bin/sh\n[ "$2" = ok ] && exit 0\nexit 1\n')
    os.chmod(bin_ / "tmux", 0o755)
    monkeypatch.setenv("PATH", str(bin_))
    assert S.tmux_alive("ok") is True and S.tmux_alive("dead") is False
    monkeypatch.setenv("PATH", str(tmp_path))  # no tmux binary at all
    assert S.tmux_alive("ok") is False

    def slow(*a, **k):
        raise subprocess.TimeoutExpired("tmux", 10)

    monkeypatch.setattr(subprocess, "run", slow)
    assert S._tmux_run(["x"]) == 1


def test_cmd_sweep_dry_run_apply_and_json(world, monkeypatch, capsys):
    rows = [
        S.Row("orphan", 1, 2 * H, "dummy-engine", start=1),
        S.Row("tmux", 2, 3 * 86400, "tmux -L cct-test-a", "cct-test-a"),
    ]
    monkeypatch.setattr(S, "scan", list)
    monkeypatch.setattr(S, "plan", lambda *a, **k: rows)
    monkeypatch.setattr(S, "apply", lambda cfg, r, now, **k: [(r[0], "killed"), (r[1], "failed")])
    assert cli.cmd_sweep(world.cfg, []) == 0
    out = capsys.readouterr().out
    assert "would reap" in out and "1 orphan, 1 tmux" in out and "dry run" in out
    assert cli.cmd_sweep(world.cfg, ["--apply"]) == 0
    out = capsys.readouterr().out
    assert "killed" in out and "failed" in out and "dry run" not in out
    assert cli.cmd_sweep(world.cfg, ["--json"]) == 0
    assert [r["result"] for r in json.loads(capsys.readouterr().out)] == ["dry-run", "dry-run"]
    assert cli.cmd_sweep(world.cfg, ["--json", "--apply"]) == 0
    assert [r["result"] for r in json.loads(capsys.readouterr().out)] == ["killed", "failed"]
    with pytest.raises(CctError, match="sweep: unknown arg '--nope'"):
        cli.cmd_sweep(world.cfg, ["--nope"])


def _row(world, pid, sock):
    p = next(p for p in S.scan(str(world.root), now=NOW) if p.pid == pid)
    return S.Row("tmux", pid, p.age, "x", sock, p.start)


def test_socketless_test_tmux_server_is_stopped_by_exact_pid(world):
    sd = world.tmp / "socks"
    sd.mkdir()
    (sd / "cct-test-aaaaaa-9").write_text("s")
    world.add(730, 1, ["tmux", "-L", "cct-test-aaaaaa-9", "new-session"], 3 * H)  # socket present
    world.add(731, 1, ["tmux", "-L", "cct-test-aaaaaa-a", "new-session"], 3 * H)  # socket gone
    rows = world.plan()
    calls, killed = [], []
    kw = {"proc_root": str(world.root), "sockdir": str(sd)}

    def tmux(args):
        calls.append(args)
        return 0

    res = S.apply(world.cfg, rows, NOW, tmux=tmux, kill=lambda p, s: killed.append((p, s)), **kw)
    assert {r.pid: o for r, o in res} == {730: "killed", 731: "killed (socket gone)"}
    assert [c[1] for c in calls] == ["cct-test-aaaaaa-9"]  # no kill-server for a gone socket
    assert killed == [(731, signal.SIGTERM)]
    log = open(os.path.join(world.cfg.cct_dir, "reaper.log")).read()
    assert "| killed (socket gone) | tmux | pid 731 |" in log

    # kill-server failing with the socket present falls back to SIGTERM too; a dead pid is failed
    (sd / "cct-test-aaaaaa-9").write_text("s")
    one = [_row(world, 730, "cct-test-aaaaaa-9")]
    killed.clear()
    res = S.apply(world.cfg, one, NOW, tmux=lambda a: 1, kill=lambda p, s: killed.append(p), **kw)
    assert [o for _, o in res] == ["killed (socket gone)"] and killed == [730]

    def boom(pid, sig):
        raise OSError

    assert [o for _, o in S.apply(world.cfg, one, NOW, tmux=lambda a: 1, kill=boom, **kw)] == [
        "failed"
    ]


def test_socketless_fallback_rechecks_the_live_process(world):
    sd = world.tmp / "socks"
    sd.mkdir()
    world.add(740, 1, ["tmux", "-L", "cct-test-aaaaaa-c", "new-session"], 3 * H)
    world.add(741, 1, ["tmux", "-L", "other", "new-session"], 3 * H)  # -L differs from the row
    world.add(742, 1, ["sleep", "-L", "cct-test-aaaaaa-d"], 3 * H)  # not tmux any more
    world.add(743, 1, ["tmux", "-L", "cct-test-aaaaaa-e"], H)  # younger than TMUX_AGE
    world.add(744, 1, ["tmux", "-L", "prod-sock"], 3 * H)  # not a test prefix
    rows = [
        _row(world, 740, "cct-test-aaaaaa-c"),
        _row(world, 741, "cct-test-aaaaaa-c"),
        _row(world, 742, "cct-test-aaaaaa-d"),
        _row(world, 743, "cct-test-aaaaaa-e"),
        _row(world, 744, "prod-sock"),
    ]
    killed = []
    kw = {"proc_root": str(world.root), "sockdir": str(sd), "kill": lambda p, s: killed.append(p)}
    res = S.apply(world.cfg, rows, NOW, tmux=lambda a: 1, **kw)
    want = ["killed (socket gone)", "skipped", "skipped", "skipped", "skipped"]
    assert [o for _, o in res] == want and killed == [740]
    # start-time mismatch (recycled pid): gone, never signalled
    stale = [S.Row("tmux", 740, 3 * H, "x", "cct-test-aaaaaa-c", 1)]
    assert [o for _, o in S.apply(world.cfg, stale, NOW, tmux=lambda a: 1, **kw)] == ["gone"]
    assert killed == [740]
