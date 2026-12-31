"""P1: the pane launcher records the engine's exit status, so a tmux that loses it costs nothing."""

import json
import os
import signal
import subprocess
import sys
import threading
import types

from test_opencode_resume import _cfg, _DeadPane

from cct import exitwrap, mapping, panegone


def _run(tmp_path, *cmd, name="ag"):
    file = exitwrap.path(str(tmp_path), name)
    return exitwrap.main(["--file", file, "--", *cmd]), exitwrap.read(str(tmp_path), name)


def test_xw_01_exit_zero_and_three_are_recorded_and_returned(tmp_path):
    rc, rec = _run(tmp_path, "sh", "-c", "exit 0")
    assert rc == 0 and rec["code"] == 0 and rec["signal"] is None and rec["end"] >= rec["start"]
    rc, rec = _run(tmp_path, "sh", "-c", "exit 3")
    assert rc == 3 and rec["code"] == 3 and isinstance(rec["pid"], int)


def test_xw_02_a_signal_death_is_recorded_as_the_signal(tmp_path):
    rc, rec = _run(tmp_path, "sh", "-c", "kill -9 $$")
    assert rc == 128 + 9 and rec["code"] is None and rec["signal"] == 9


def test_xw_03_a_state_dir_that_cannot_be_made_never_stops_the_engine(tmp_path):
    (tmp_path / "exit").write_text("a file where the dir should be")  # makedirs fails
    rc, rec = _run(tmp_path, "sh", "-c", "exit 4")
    assert rc == 4 and rec == {}
    target = os.path.join(str(tmp_path), "other", "dd.json")
    os.makedirs(target)  # the final rename fails too: the temp file is removed again
    assert exitwrap.main(["--file", target, "--", "sh", "-c", "exit 5"]) == 5
    assert os.listdir(os.path.dirname(target)) == ["dd.json"]


def test_xw_04_a_command_that_cannot_run_says_so_like_a_shell(tmp_path, capsys):
    rc, rec = _run(tmp_path, "/nonexistent/engine")
    assert rc == 127 and rec["code"] == 127 and "cannot run" in capsys.readouterr().err
    script = tmp_path / "noexec"
    script.write_text("#!/bin/sh\n")
    rc, rec = _run(tmp_path, str(script))
    assert rc == 126 and rec["code"] == 126


def test_xw_05_usage_and_the_record_readers(tmp_path, capsys):
    assert exitwrap.main(["--file", "x"]) == 2 and "_exit-wrap" in capsys.readouterr().err
    assert exitwrap.read(str(tmp_path), "none") == {}
    exitwrap.clear(str(tmp_path), "none")  # nothing to clear: no error
    p = exitwrap.path(str(tmp_path), "bad")
    os.makedirs(os.path.dirname(p))
    for body in ("{not json", "[1]"):
        open(p, "w").write(body)
        assert exitwrap.read(str(tmp_path), "bad") == {}
    open(p, "w").write("{}")
    exitwrap.clear(str(tmp_path), "bad")
    assert not os.path.exists(p)


def test_xw_06_a_hangup_reaches_the_engine_through_the_launcher(tmp_path):
    old = signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGHUP)
    timer = threading.Timer(0.5, os.kill, (os.getpid(), signal.SIGTERM))
    timer.start()
    try:
        rc, rec = _run(tmp_path, "sleep", "30")
    finally:
        timer.cancel()
        signal.signal(signal.SIGTERM, old[0])
        signal.signal(signal.SIGHUP, old[1])
    assert rec["signal"] == signal.SIGTERM and rc == 128 + signal.SIGTERM


def test_xw_07_wrap_keeps_argv_env_and_cwd_for_the_engine(tmp_path):
    argv = exitwrap.wrap_argv(["/x/cct"], str(tmp_path), "ag", ["sh", "-c", 'echo "$PWD $FOO $0"'])
    assert argv[:3] == ["/x/cct", "_exit-wrap", "--file"] and argv[4] == "--"
    repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    argv[0:1] = [sys.executable, os.path.join(repo, "bin", "cct")]
    work = tmp_path / "w"
    work.mkdir()
    r = subprocess.run(
        [*argv, "arg one"], cwd=work, env={**os.environ, "FOO": "bar"}, capture_output=True,
        text=True, check=False,
    )  # fmt: skip
    assert r.stdout.strip() == f"{work} bar arg one", r.stderr
    assert exitwrap.read(str(tmp_path), "ag")["code"] == 0


def test_xw_08_bury_prefers_the_launchers_record_over_a_blank_tmux(tmp_path):
    cfg = _cfg(tmp_path)
    mapping.upsert(cfg, "ag", cwd="/w", uuid="ses_x", engine="opencode")
    exitwrap.main(["--file", exitwrap.path(cfg.cct_dir, "ag"), "--", "sh", "-c", "exit 3"])
    assert panegone.bury(cfg, types.SimpleNamespace(tmux=_DeadPane(status="")), "ag") is True
    row = [json.loads(x) for x in open(os.path.join(cfg.cct_dir, "harness.jsonl"))][-1]
    assert row["exit_code"] == 3 and row["source"] == "dead-pane"
    exitwrap.main(["--file", exitwrap.path(cfg.cct_dir, "ag"), "--", "sh", "-c", "kill -9 $$"])
    assert panegone.bury(cfg, types.SimpleNamespace(tmux=_DeadPane(status="")), "ag") is True
    row = [json.loads(x) for x in open(os.path.join(cfg.cct_dir, "harness.jsonl"))][-1]
    assert row["exit_code"] is None and row["source"] == "dead-pane signal=9"


def test_xw_09_the_sweep_reads_the_record_of_a_vanished_host_pane(tmp_path):
    cfg = _cfg(tmp_path)
    exitwrap.main(["--file", exitwrap.path(cfg.cct_dir, "ag"), "--", "sh", "-c", "exit 7"])
    panegone._record(cfg, "ag", {"tail": ["x"], "ts": 1}, 2.0)
    row = [json.loads(x) for x in open(os.path.join(cfg.cct_dir, "harness.jsonl"))][-1]
    assert row["exit_code"] == 7 and row["source"] == "sweep"
    exitwrap.main(["--file", exitwrap.path(cfg.cct_dir, "ag"), "--", "sh", "-c", "kill -9 $$"])
    panegone._record(cfg, "ag", {"tail": ["x"], "ts": 1}, 2.0)
    row = [json.loads(x) for x in open(os.path.join(cfg.cct_dir, "harness.jsonl"))][-1]
    assert row["exit_code"] is None and row["source"] == "sweep signal=9"


def test_xw_10_a_launch_wraps_host_and_cell_panes_but_not_a_pty_face(tmp_path, monkeypatch):
    from cct import containerrunner, lifecycle
    from cct.config import Config
    from cct.engines import ENGINES

    cfg = Config.from_env({"HOME": str(tmp_path), "CCT_TEST_MODE": "1"})
    started = []
    tmux = types.SimpleNamespace(
        new_session_detached=lambda n, cwd, cmd, env_pass=None: started.append(cmd),
        set_options=lambda n, o: None,
    )
    world = types.SimpleNamespace(tmux=tmux)
    old = exitwrap.path(cfg.cct_dir, "ag")
    os.makedirs(os.path.dirname(old))
    open(old, "w").write('{"code": 9}')  # the last launch's death must not be read by this one
    args = (cfg, world, "ag", str(tmp_path), ["claude", "-x"], ENGINES["claude"], {}, {}, "", "")
    lifecycle._launch_pane(*args)
    assert "_exit-wrap --file " + old + " -- claude -x" in started[-1]
    assert exitwrap.read(cfg.cct_dir, "ag") == {}
    lifecycle._launch_pane(*args, "ident")  # a pty face: its holder records the death itself
    assert "_exit-wrap" not in started[-1] and "pty-host" in started[-1]

    class _Box:
        def __init__(self, cfg):
            pass

        def confine(self, org, fleet, cwd):
            pass

        def prepare(self, org, fleet):
            pass

        def keep_history(self, org, fleet):
            pass

        def wrap(self, argv, name, org, fleet, cwd):
            return ["sudo", "-n", "cct-enter", name, "--", *argv]

    monkeypatch.setattr(containerrunner, "wanted", lambda *a: True)
    monkeypatch.setattr(containerrunner, "ContainerRunner", _Box)
    lifecycle._launch_pane(*args, "ident")  # a cell: the host side of the hop is wrapped
    assert "_exit-wrap --file " + old + " -- sudo -n cct-enter ag -- claude -x" in started[-1]


class _Child:
    """A stand-in for the engine: `wait` runs the test's script, signals are only recorded."""

    pid = 4242

    def __init__(self, during):
        self.during, self.got = during, []

    def send_signal(self, sig):
        self.got.append(sig)

    def wait(self):
        self.during()
        return 0


def test_xw_11_an_interrupt_never_ends_the_launcher_and_the_record_is_written(
    tmp_path, monkeypatch
):
    """B10: a Ctrl-C in a cooked pane goes to the engine too; only the engine decides."""
    before = {s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGQUIT, signal.SIGTERM)}
    seen = []

    def during():
        for sig in (signal.SIGINT, signal.SIGQUIT, signal.SIGTERM):
            handler = signal.getsignal(sig)
            seen.append(handler)
            handler(sig, None)

    child = _Child(during)
    monkeypatch.setattr(exitwrap.subprocess, "Popen", lambda cmd: child)
    rc, rec = _run(tmp_path, "engine")
    assert rc == 0 and rec["code"] == 0 and rec["pid"] == 4242
    assert child.got == [signal.SIGTERM]  # the interrupt is not doubled, the hangup is passed on
    # SIG_IGN would be inherited by the engine, whose Ctrl-C would then be dead
    assert signal.SIG_IGN not in seen and before == {s: signal.getsignal(s) for s in before}


def test_xw_12_a_hangup_while_the_engine_starts_is_passed_on(tmp_path, monkeypatch):
    child = _Child(lambda: None)

    def popen(cmd):
        signal.getsignal(signal.SIGHUP)(signal.SIGHUP, None)
        return child

    monkeypatch.setattr(exitwrap.subprocess, "Popen", popen)
    rc, rec = _run(tmp_path, "engine")
    assert child.got == [signal.SIGHUP] and rc == 0 and rec["code"] == 0


def test_xw_13_the_record_follows_a_rename_and_never_touches_the_names_next_owner(
    tmp_path, monkeypatch
):
    """B11: the engine of `old` dies after `cct rename old new` and a fresh launch as `old`."""
    d = str(tmp_path)
    os.makedirs(tmp_path / "exit")
    open(exitwrap.path(d, "new"), "w").write('{"code": 9}')  # an earlier `new`

    def during():
        assert exitwrap.read(d, "old") == {}  # still running: no record yet
        exitwrap.renamed(d, "old", "new")
        assert exitwrap.read(d, "new") == {}
        open(exitwrap.path(d, "old"), "w").write('{"code": 1}')  # the next `old`

    monkeypatch.setattr(exitwrap.subprocess, "Popen", lambda cmd: _Child(during))
    assert exitwrap.main(["--file", exitwrap.path(d, "old"), "--", "engine"]) == 0
    assert exitwrap.read(d, "new")["pid"] == 4242
    assert exitwrap.read(d, "old") == {"code": 1}


def test_xw_14_a_rename_moves_the_exit_record(tmp_path):
    from cct import rename

    cfg = _cfg(tmp_path)
    os.makedirs(os.path.join(cfg.cct_dir, "exit"), exist_ok=True)
    open(exitwrap.path(cfg.cct_dir, "old"), "w").write('{"code": 3}')
    rename._sweep_satellites(cfg, "old", "new")
    assert exitwrap.read(cfg.cct_dir, "new") == {"code": 3}
    assert exitwrap.read(cfg.cct_dir, "old") == {}
