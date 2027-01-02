"""The standalone pty HOLDER (cct/ptyholder.py): stdlib-only, started as `python3 -S -I`.

PURE: a temp dir, a unix socket, a forked `sleep`; no tmux, no systemd, nothing of the host's.
Pins what the slimming must keep (protocol, record, shutdown, loud record) and what it exists for
(no heavy cct module in the process, an anonymous-memory ceiling)."""

import ast
import contextlib
import json
import os
import re
import signal
import socket
import subprocess
import sys
import time

from cct import outbox, ptyholder, ptyhost
from cct.errors import EXIT_FAILED, EXIT_USAGE

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(ptyholder.__file__)))


def _wait(pred, timeout=10.0):
    end = time.monotonic() + timeout
    while not pred() and time.monotonic() < end:
        time.sleep(0.02)
    return pred()


def _reap(proc):
    """Kill the holder's process group if it is still there; always collect it."""
    with contextlib.suppress(ProcessLookupError):
        os.killpg(proc.pid, signal.SIGKILL)
    proc.wait()
    proc.stderr.close()


def _anon_kb(pid):
    with open(f"/proc/{pid}/status", encoding="utf-8") as fh:
        return int(re.search(r"RssAnon:\s+(\d+)", fh.read()).group(1))


def _alive(pid):
    """Running (a zombie awaiting its reaper does not count)."""
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8") as fh:
            return fh.read().rpartition(")")[2].split()[0] != "Z"
    except OSError:
        return False


def _start(tmp_path, ident="h1"):
    cct_dir = tmp_path / "cct"
    pty_dir = tmp_path / "pty"
    pty_dir.mkdir(exist_ok=True)
    env = {"HOME": str(tmp_path), "PATH": os.environ["PATH"], "CCT_DIR": str(cct_dir)}
    proc = subprocess.Popen(
        ptyholder.boot_argv(str(cct_dir), str(pty_dir), ident),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    path = ptyholder.holder_path(ptyholder.HolderFacts(str(pty_dir), str(cct_dir), env), ident)
    assert _wait(lambda: os.path.exists(path)), proc.stderr.read()
    return proc, path, str(pty_dir)


def _attach(path, ident, argv, launch="L1"):
    c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    c.settimeout(10)
    c.connect(path)
    req = {"op": "attach", "ident": ident, "launch": launch, "argv": argv, "cwd": "/tmp"}
    c.sendall(json.dumps({**req, "winsize": [24, 80], "face_pid": os.getpid()}).encode() + b"\n")
    msg, fds, _f, _a = socket.recv_fds(c, 65536, 1)
    return c, json.loads(msg.partition(b"\n")[0]), fds


def test_sbh_01_importing_it_loads_no_heavy_cct_module():
    code = (
        "import sys;sys.path.insert(0,sys.argv[1]);import cct.ptyholder;"
        "print(sorted(m for m in sys.modules if m.startswith('cct')));"
        "print('dataclasses' in sys.modules or 'inspect' in sys.modules);"
        "print('typing' in sys.modules)"
    )
    r = subprocess.run(
        [sys.executable, "-S", "-I", "-c", code, ROOT], capture_output=True, text=True, check=True
    )
    loaded, heavy_std, typing_loaded = r.stdout.strip().splitlines()
    assert json.loads(loaded.replace("'", '"')) == [
        "cct",
        "cct.errors",
        "cct.jsonio",
        "cct.privdirs",
        "cct.ptyholder",
    ]
    assert heavy_std == "False"  # dataclasses/inspect cost ~1 MB per process
    assert typing_loaded == "False"  # ~0.5 MB private per holder, for annotations only


def test_sbh_02_module_level_imports_are_stdlib_plus_errors_jsonio_and_privdirs():
    tree = ast.parse(open(ptyholder.__file__, encoding="utf-8").read())
    stdlib = {
        "__future__", "collections", "contextlib", "fcntl", "json", "os", "re", "select",
        "signal", "socket", "struct", "subprocess", "sys", "termios", "time",
    }  # fmt: skip
    for n in tree.body:  # module level only: function-level imports are the lazy rare path
        if isinstance(n, ast.Import):
            assert all(a.name.split(".")[0] in stdlib for a in n.names), ast.dump(n)
        elif isinstance(n, ast.ImportFrom) and n.level == 0:
            assert (n.module or "").split(".")[0] in stdlib, n.module
        elif isinstance(n, ast.ImportFrom):
            assert (n.module or n.names[0].name) in ("errors", "jsonio", "privdirs"), (
                f"module-level cct import: {n.module}"
            )
    lazy = {
        n.module or a.name
        for f in ast.walk(tree)
        if isinstance(f, ast.FunctionDef)
        for n in ast.walk(f)
        if isinstance(n, ast.ImportFrom) and n.level == 1
        for a in n.names
    }
    assert lazy >= {"bus", "orgs", "config"} and lazy <= {
        "bus",
        "orgs",
        "config",
        "log_message",
        "panegone",  # the engine-death record: the same incident path
        "privacy",  # ...which keeps no text of a private fleet
    }  # only the loud-incident path


def test_sbh_03_boot_argv_is_bare_python_with_a_greppable_name():
    argv = ptyholder.boot_argv("/c", "/c/pty", "id-1")
    plain = ptyholder.boot_argv("/c", "/c/pty", "id-1", isolate=False)  # the coverage gate's form
    assert plain[:2] == [sys.executable, "-c"] and plain[2:] == argv[4:]
    assert argv[:4] == [sys.executable, "-S", "-I", "-c"]
    assert "cct.ptyholder" in argv[4] and argv[5] == ROOT
    assert os.path.isfile(os.path.join(argv[5], "cct", "ptyholder.py"))
    assert argv[6:] == ["--cct-dir", "/c", "--pty-dir", "/c/pty", "id-1"]


def test_sbh_04_a_standalone_holder_attaches_runs_the_engine_and_ends_with_the_face(tmp_path):
    proc, path, pty_dir = _start(tmp_path)
    try:
        c, reply, fds = _attach(path, "h1", ["sh", "-c", "printf hello; sleep 60"])
        assert reply["ok"] and reply["reattach"] is False and len(fds) == 1
        eng = reply["engine_pid"]
        assert _alive(eng) and os.stat(f"/proc/{eng}").st_uid == os.getuid()
        with open(f"/proc/{eng}/stat") as fh:  # the holder is the engine's PARENT
            assert int(fh.read().rpartition(")")[2].split()[1]) == proc.pid
        with open(f"/proc/{proc.pid}/cmdline", "rb") as fh:
            assert b"cct.ptyholder" in fh.read()
        assert _anon_kb(proc.pid) < 8500, _anon_kb(proc.pid)  # was ~13000 as `cct _pty-holder`
        # the record names the engine before the reply ("starting"), the pane right after it
        read = lambda: json.load(open(os.path.join(pty_dir, "h1.json")))  # noqa: E731
        assert _wait(lambda: read()["state"] == "attached")
        rec = read()
        assert rec["holder_pid"] == proc.pid and rec["engine_pid"] == eng
        assert rec["state"] == "attached" and rec["holder_start"] == ptyholder._proc_start(proc.pid)
        os.set_blocking(fds[0], True)
        got = b""
        end = time.monotonic() + 5
        while b"hello" not in got and time.monotonic() < end:
            got += os.read(fds[0], 4096)
        assert b"hello" in got  # the engine writes to the inner pty the face was handed
        bad, rep2, _ = _attach(path, "other-ident", ["true"])
        assert rep2 == {"ok": False, "reason": "bad-request"}
        bad.close()
        c.close()  # the face is lost; no pane to wait for (no tmux): the holder ends the pen
        assert proc.wait(timeout=15) == 0
        assert _wait(lambda: not _alive(eng))
        assert not os.path.exists(path) and not os.path.exists(os.path.join(pty_dir, "h1.json"))
    finally:
        _reap(proc)


def test_sbh_05_sigterm_takes_the_engine_down_and_cleans_up(tmp_path):
    proc, path, pty_dir = _start(tmp_path, "h2")
    try:
        c, reply, _fds = _attach(path, "h2", ["sleep", "60"])
        eng = reply["engine_pid"]
        proc.send_signal(signal.SIGTERM)
        assert proc.wait(timeout=15) == 0
        assert _wait(lambda: not _alive(eng))
        assert not os.path.exists(path) and not os.path.exists(os.path.join(pty_dir, "h2.json"))
        c.close()
    finally:
        _reap(proc)


def test_sbh_06_it_refuses_without_cct_dir_and_on_a_bad_ident(tmp_path, capsys):
    assert ptyholder.main(["h1"]) == EXIT_FAILED
    assert "refuses to run without --cct-dir" in capsys.readouterr().err
    assert ptyholder.main(["--cct-dir", str(tmp_path)]) == EXIT_FAILED
    assert ptyholder.main(["--cct-dir", str(tmp_path), "a", "b"]) == EXIT_FAILED
    capsys.readouterr()
    assert ptyholder.main(["--cct-dir", str(tmp_path), "--pty-dir", str(tmp_path), "bad/id"]) != 0
    assert "ident 'bad/id' must be 1-128 chars" in capsys.readouterr().err


def test_sbh_07_pty_dir_derivation_matches_config(tmp_path, monkeypatch):
    from cct.config import Config

    home = tmp_path / "h"
    home.mkdir()
    for extra in ({}, {"CCT_PTY_DIR": "~/ptys"}, {"CCT_PTY_DIR": "$HOME/x"}):
        env = {"HOME": str(home), "CCT_DIR": str(tmp_path / "c"), **extra}
        monkeypatch.setenv("HOME", str(home))
        assert ptyholder.default_pty_dir(env, env["CCT_DIR"]) == Config.from_env(env).pty_dir


def test_sbh_08_the_two_start_time_readers_agree():
    me = os.getpid()
    assert ptyholder._proc_start(me) == outbox._proc_start(me) != ""
    assert ptyholder._proc_start(2**22 + 12345) == outbox._proc_start(2**22 + 12345) == ""


def test_sbh_09_a_loud_shutdown_loads_the_bus_only_then_and_writes_its_row(tmp_path):
    cct_dir = tmp_path / "cct"
    own = {"HOME": str(tmp_path), "CCT_PROFILE": str(tmp_path / "profile")}  # never the machine's
    env = {**own, "CCT_DIR": str(cct_dir), "PATH": os.environ["PATH"]}
    facts = ptyholder.HolderFacts(str(tmp_path / "pty"), str(cct_dir), env)
    h = ptyholder.Holder(facts, "h9")
    h.session = "agent-9"
    h._record("respawn-failed", "pty-host holder for 'agent-9' shut down: respawn-failed")
    rows = [json.loads(ln) for ln in open(cct_dir / "messages.jsonl") if ln.strip()]
    assert rows and rows[-1]["kind"] == "pty-host" and "agent-9" in rows[-1]["text"]
    broken = ptyholder.HolderFacts(str(tmp_path / "pty"), str(cct_dir), {**own, "CCT_DIR": "\0"})
    ptyholder.Holder(broken, "h8")._record("x", "never raises")  # a loud record cannot kill it


def test_sbh_10_ptyhost_keeps_its_names_and_starts_the_holder_through_boot_argv():
    import inspect

    for name in ("Holder", "DRAIN_KEEP", "FACE_REAP_GRACE", "RESPAWN_MAX", "RESPAWN_WINDOW"):
        assert getattr(ptyhost, name) is getattr(ptyholder, name)
    for name in ("_bind", "_peer_ok", "_read_line", "_send_json", "_alive", "ensure_dir"):
        assert getattr(ptyhost, name) is getattr(ptyholder, name)
    src = inspect.getsource(ptyhost.Face._spawn_holder)
    assert "boot_argv(" in src and "_pty-holder" not in src
    assert (
        "dataclasses" not in sys.modules.get("cct.ptyhost").__dict__
    )  # the face uses plain classes


def test_sbh_11_the_face_entry_never_imports_the_cli_nor_dataclasses(tmp_path):
    env = {**os.environ, "HOME": str(tmp_path), "CCT_DIR": str(tmp_path / "cct")}
    bin_cct = os.path.join(ROOT, "bin", "cct")
    traced = subprocess.run(
        [sys.executable, "-X", "importtime", bin_cct, "pty-host", "--ident", "x"],
        capture_output=True, text=True, env=env, check=False,
    )  # fmt: skip
    assert traced.returncode == EXIT_USAGE and "cct.ptyhost" in traced.stderr
    assert "| cct.cli" not in traced.stderr  # ptyentry (cct-17) keeps the CLI out of the face
    assert "| dataclasses" not in traced.stderr  # and the face uses plain classes


def test_sbh_12_writer_alive_agrees_with_outbox_and_the_face_does_not_import_outbox():
    me = os.getpid()
    start = ptyholder._proc_start(me)
    for pid, st in [(me, start), (me, "1"), (me, ""), (1, ""), (0, ""), (-3, ""), ("x", ""),
                    (2**22 + 12345, "")]:  # fmt: skip
        assert ptyholder.writer_alive(pid, st) == outbox.writer_alive(pid, st), (pid, st)
    code = (
        "import sys;sys.path.insert(0,sys.argv[1]);from cct import ptyhost;"
        "ptyhost._live_pid({'holder_pid': 1}, 'holder');"
        "sys.exit(1 if 'cct.outbox' in sys.modules else 0)"
    )
    assert subprocess.run([sys.executable, "-c", code, ROOT]).returncode == 0


def test_orphan_retarget_follows_the_face_and_refreshes_the_ttl(tmp_path):
    h = ptyholder.Holder(ptyholder.HolderFacts(str(tmp_path), str(tmp_path), {}), "id-1")
    assert h.ttl == ptyholder.ORPHAN_TTL_DEFAULT
    h.pane_id = "%1"
    h._retarget({"pane_id": "%9", "tmux_socket": "/s", "session": "n", "orphan_ttl": "30"})
    assert (h.pane_id, h.tmux_sock, h.session, h.ttl) == ("%9", "/s", "n", 30.0)
    h._retarget({})  # a request that names nothing keeps what the holder had
    assert (h.pane_id, h.ttl) == ("%9", 30.0)


def test_sbh_12b_a_process_we_may_not_signal_is_alive(monkeypatch):
    def denied(pid, sig):
        raise PermissionError

    me = os.getpid()
    start = ptyholder._proc_start(me)
    monkeypatch.setattr(os, "kill", denied)  # no process of another user needed
    assert ptyholder.writer_alive(me, start) and ptyhost._alive(me)
