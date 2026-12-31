"""User hooks (parity gap 10): CCT_HOOK_STATE on a state change, CCT_HOOK_READY before ready.

Fakes only: the hook commands are tiny scripts under tmp_path, the cct home is the `iso` sandbox.
"""

import io
import json
import os
import subprocess
import sys
import time
import types

import pytest
from conftest import wait_for

from cct import (
    errlog,
    hooks,
    mapping,
    panegone,
    privacy,
    ptyholder,
    settings,
    status,
    tasks,
    userhooks,
)
from cct.errors import EXIT_BLOCKED, CctError
from cct.jsonio import write_json_atomic
from cct.resolve import World


@pytest.fixture(autouse=True)
def _clean_bus(monkeypatch):
    monkeypatch.setattr(hooks, "_subscribers", {})


def _script(tmp_path, body, name="hook.py"):
    p = tmp_path / name
    p.write_text(f"#!{sys.executable}\nimport sys, json, os\n" + body)
    p.chmod(0o700)
    return str(p)


def _recorder(tmp_path, rc=0, extra=""):
    out = tmp_path / "got.json"
    cmd = _script(
        tmp_path,
        f"d = json.load(sys.stdin)\nd['_env'] = sorted(os.environ)\nd['_argv'] = sys.argv[1:]\n"
        f"open({str(out)!r}, 'a').write(json.dumps(d) + '\\n')\n{extra}\nsys.exit({rc})\n",
    )
    return cmd, out


def _got(out):
    return [json.loads(x) for x in out.read_text().splitlines()] if out.exists() else []


def _cfg(iso, **keys):
    iso.env.update(keys)
    return iso.cfg


def _state(iso, cfg, state, reason=""):
    status.agent_status(cfg, World(cfg), state, reason, name=iso.name("uh-a"), out=io.StringIO())


def test_off_by_default_subscribes_nothing(iso):
    assert userhooks.install(iso.cfg) is False
    assert hooks._subscribers == {}
    userhooks.ready_gate(iso.cfg, id="p-1")  # unset gate: returns, runs nothing


def _wait_rows(out, n):
    wait_for(lambda: len(_got(out)) >= n, timeout=20, desc=f"{n} hook rows")
    return _got(out)


def test_state_hook_fires_on_change_with_json_on_stdin(iso, tmp_path, monkeypatch):
    monkeypatch.setenv("CCT_SECRET_PROBE", "leak")
    cmd, out = _recorder(tmp_path)
    cfg = _cfg(iso, CCT_HOOK_STATE=cmd)
    assert userhooks.install(cfg) is True
    _state(iso, cfg, "working")  # working is not in the default firing set
    _state(iso, cfg, "idle", "same state next")
    _state(iso, cfg, "idle", "no change: no fire")
    status.set_task(cfg, World(cfg), "a task", name=iso.name("uh-a"), out=io.StringIO())
    _state(iso, cfg, "done", "the last real change")
    got = {g["state"]: g for g in _wait_rows(out, 2)}  # detached runs finish in any order
    assert sorted(got) == ["done", "idle"]  # nothing fired for the other writes
    d = got["idle"]
    assert (d["event"], d["state"], d["prev_state"]) == ("state", "idle", "working")
    assert d["reason"] == "same state next" and d["needs_input"] is False
    assert d["name"] == iso.name("uh-a") and d["ts"].endswith("Z")
    assert not any(k.startswith("CCT_") for k in d["_env"])  # the scrubbed environment


def test_state_filter_and_needs_input_alias(iso, tmp_path):
    cmd, out = _recorder(tmp_path)
    cfg = _cfg(iso, CCT_HOOK_STATE=cmd, CCT_HOOK_STATES="needs-input, bogus ,done")
    userhooks.install(cfg)
    for s in ("working", "idle", "waiting", "done"):
        _state(iso, cfg, s)
    got = sorted((g["state"], g["needs_input"]) for g in _wait_rows(out, 2))
    assert got == [("done", False), ("waiting", True)]


def test_slow_state_hook_does_not_delay_the_status_write_and_is_killed_at_timeout(iso, tmp_path):
    pidfile = tmp_path / "pid"
    cmd = _script(
        tmp_path,
        f"sys.stdin.read()\nopen({str(pidfile)!r}, 'w').write(str(os.getpid()))\n"
        "import time\ntime.sleep(10)\n",
    )
    cfg = _cfg(iso, CCT_HOOK_STATE=cmd, CCT_HOOK_TIMEOUT="1")
    userhooks.install(cfg)
    t0 = time.monotonic()
    _state(iso, cfg, "idle")
    took = time.monotonic() - t0
    assert took < 0.5, f"the state write waited {took:.2f}s on the hook"
    assert status.record(cfg, iso.name("uh-a"))["state"] == "idle"
    wait_for(pidfile.exists, timeout=20, desc="hook started")
    pid = int(pidfile.read_text())

    def gone():
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        return False

    wait_for(gone, timeout=15, desc="hook killed at its 1s timeout")


def _supervise(monkeypatch, cfg, command, limit, payload=b"{}", extra=()):
    monkeypatch.setattr(sys, "stdin", types.SimpleNamespace(buffer=io.BytesIO(payload)))
    userhooks._supervise(command, limit, cfg.cct_dir, list(extra))


def _logged(cfg):
    return [r["detail"] for r in errlog.read(cfg.cct_dir, component="userhooks")]


def test_a_failing_hook_is_logged_once_and_again_after_it_worked(
    iso, monkeypatch, tmp_path, capsys
):
    bad = _script(tmp_path, "print('noise')\nsys.exit(3)\n", "bad.py")
    ok = _script(tmp_path, "sys.stdin.read()\n", "ok.py")
    for _ in range(3):
        _supervise(monkeypatch, iso.cfg, bad, 5)
    assert _logged(iso.cfg) == ["exited 3"]
    _supervise(monkeypatch, iso.cfg, ok, 5)
    _supervise(monkeypatch, iso.cfg, bad, 5)
    assert _logged(iso.cfg) == ["exited 3", "exited 3"]
    out = capsys.readouterr()
    assert out.out == "" and out.err == ""  # nothing for a pane


def test_supervisor_missing_bad_quoting_hang_and_no_interpreter(iso, monkeypatch, tmp_path):
    noshebang = tmp_path / "bin"
    noshebang.write_text("x")
    noshebang.chmod(0o700)
    marker = tmp_path / "late"
    slow = _script(tmp_path, f"import time\ntime.sleep(30)\nopen({str(marker)!r},'w')\n", "s.py")
    for command, why in [
        (str(tmp_path / "nope"), "cannot be checked"),
        ("'unterminated", "could not start"),
        ("", "not an absolute path"),
        (str(noshebang), "could not start"),
        (slow, "timed out after 1s"),
    ]:
        _supervise(monkeypatch, iso.cfg, command, 1)
        assert why in _logged(iso.cfg)[-1]
    assert not marker.exists()


def test_a_grandchild_holding_the_output_does_not_stretch_the_gate(iso, tmp_path):
    cmd = _script(
        tmp_path,
        "import subprocess, time\n"
        "subprocess.Popen(['sleep', '20'], start_new_session=True)\nprint('held')\nsys.exit(2)\n",
    )
    t0 = time.monotonic()
    with pytest.raises(CctError, match="held"):
        userhooks.ready_gate(_cfg(iso, CCT_HOOK_READY=cmd), id="p-1")
    assert time.monotonic() - t0 < 10


@pytest.mark.parametrize("mode", [0o770, 0o702, 0o600])
def test_a_hook_others_can_write_or_nobody_can_run_is_refused(iso, monkeypatch, tmp_path, mode):
    cmd, out = _recorder(tmp_path)
    os.chmod(cmd, mode)
    _supervise(monkeypatch, iso.cfg, cmd, 5)
    assert _logged(iso.cfg)[-1].startswith("refused: ") and not out.exists()


def _why(path):
    try:
        with userhooks._checked(path):
            return ""
    except userhooks._RefusedError as e:
        return str(e)


def test_unsafe_paths_and_every_link_on_the_way(monkeypatch, tmp_path):
    ok = _script(tmp_path, "", "ok.py")
    assert _why(ok) == ""
    assert "absolute" in _why("ok.py")
    assert "not an executable" in _why(str(tmp_path))
    shared = tmp_path / "shared"
    shared.mkdir()
    shared.chmod(0o755)  # whatever the umask
    inside = _script(shared, "", "h.py")
    # safe end, safe start, a link in a writable folder between them
    hop, start, rel = shared / "hop", tmp_path / "start", tmp_path / "rel"
    hop.symlink_to(ok)
    start.symlink_to(hop)
    rel.symlink_to("./shared/../ok.py")
    assert _why(str(start)) == "" and _why(str(rel)) == ""
    shared.chmod(0o777)
    assert "others can write" in _why(str(start))
    assert "others can write" in _why(inside)
    shared.chmod(0o1777)  # sticky: nobody can swap another user's file
    assert _why(inside) == ""
    loop = tmp_path / "loop"
    loop.symlink_to(loop)
    assert "loops" in _why(str(loop))
    monkeypatch.setattr(userhooks.os, "geteuid", lambda: 12345)
    assert "others can write" in _why(ok)


def test_a_file_of_another_owner_is_refused(monkeypatch, tmp_path):
    ok = _script(tmp_path, "", "ok.py")
    real = os.fstat

    def foreign(fd):
        st = real(fd)
        return types.SimpleNamespace(st_mode=st.st_mode, st_uid=12345)

    monkeypatch.setattr(userhooks.os, "fstat", foreign)
    assert "must be owned by you" in _why(ok)


def test_what_was_checked_is_what_runs(iso, monkeypatch, tmp_path):
    good, out = _recorder(tmp_path)
    evil = _script(tmp_path, f"open({str(tmp_path / 'evil')!r}, 'w')\n", "evil.py")
    link = tmp_path / "link"
    link.symlink_to(good)
    real = subprocess.Popen

    def swap_then_start(*a, **k):
        os.replace(evil, good)  # the path now names another file
        return real(*a, **k)

    with monkeypatch.context() as m:
        m.setattr(userhooks.subprocess, "Popen", swap_then_start)
        _supervise(monkeypatch, iso.cfg, str(link), 10, b'{"n": 1}')
    assert _got(out)[0]["n"] == 1 and not (tmp_path / "evil").exists()


def test_without_proc_the_checked_real_path_runs(iso, monkeypatch, tmp_path):
    cmd, out = _recorder(tmp_path)
    monkeypatch.setattr(userhooks, "_PROC_FD", str(tmp_path / "no-proc"))
    _supervise(monkeypatch, iso.cfg, cmd, 10, b'{"n": 2}')
    assert _got(out)[0]["n"] == 2


def test_an_overlong_old_state_never_blocks_and_is_dropped(iso, tmp_path):
    cmd, out = _recorder(tmp_path)
    cfg = _cfg(iso, CCT_HOOK_STATE=cmd)
    name = iso.name("uh-a")
    for old in ("x" * 200_000, "-rf x"):
        userhooks._state_changed(cfg, name, old, "idle", reason="r" * 200_000)
    for got in _wait_rows(out, 2):
        assert got["_argv"] == [name, "", "", "idle"] and len(got["reason"]) == 2000


def test_a_hook_that_never_reads_a_large_payload_does_not_block_the_caller(iso, tmp_path):
    cmd = _script(tmp_path, "import time\ntime.sleep(10)\n")
    t0 = time.monotonic()
    userhooks._spawn(cmd, {"blob": "x" * 500_000}, 1.0, iso.cfg.cct_dir, [])
    assert time.monotonic() - t0 < 1


@pytest.mark.parametrize("content", [None, "{corrupt", '{"schema": 999, "fleet": "open"}'])
def test_an_unplaced_agent_counts_private_once_a_private_fleet_exists(iso, capsys, content):
    cfg, name = iso.cfg, iso.name("uh-u")
    if content is not None:
        os.makedirs(os.path.dirname(mapping.path(cfg, name)), exist_ok=True)
        with open(mapping.path(cfg, name), "w") as fh:
            fh.write(content)
    privacy.reset()
    assert userhooks._fleet(cfg, name) == ""  # no private fleet: nothing to protect
    settings.set_value(cfg, "fleet", "hush", "private", {"on": True})
    privacy.reset()
    capsys.readouterr()
    assert userhooks._fleet(cfg, name) is None
    assert userhooks._fleet(cfg, "human") == ""
    userhooks.ready_gate(_cfg(iso, CCT_HOOK_READY="/nowhere"), id="p-1", by="")  # a human
    assert "cannot be checked" in capsys.readouterr().err
    userhooks.ready_gate(_cfg(iso, CCT_HOOK_READY="/nowhere"), id="p-1", by=name)  # skipped
    assert capsys.readouterr().err == ""


def test_installing_twice_runs_the_hook_once(iso, tmp_path):
    cmd, out = _recorder(tmp_path)
    cfg = _cfg(iso, CCT_HOOK_STATE=cmd)
    assert userhooks.install(cfg) and userhooks.install(cfg)
    assert hooks.subscribers("status") == (userhooks._on_status,)
    _state(iso, cfg, "idle")
    _wait_rows(out, 1)


def test_state_hook_gets_name_fleet_old_new_as_arguments_never_a_shell(iso, tmp_path):
    cmd, out = _recorder(tmp_path)
    cfg = _cfg(iso, CCT_HOOK_STATE=f"{cmd} mine")
    userhooks.install(cfg)
    canary = tmp_path / "pwned"
    evil = f"$(touch {canary}); `touch {canary}` | touch {canary} \"'"
    _state(iso, cfg, "working")
    _state(iso, cfg, "blocked", evil)
    (d,) = _wait_rows(out, 1)
    assert d["_argv"] == ["mine", iso.name("uh-a"), "", "working", "blocked"]
    assert d["reason"] == evil and not canary.exists()


def test_private_fleet_gets_no_hook_unless_the_profile_names_it(iso, tmp_path):
    cmd, out = _recorder(tmp_path, rc=2)
    cfg = _cfg(iso, CCT_HOOK_STATE=cmd, CCT_HOOK_READY=cmd)
    name = iso.name("uh-p")
    write_json_atomic(mapping.path(cfg, name), {"name": name, "fleet": "hush", "uuid": "u-p"})
    settings.set_value(cfg, "fleet", "hush", "private", {"on": True})
    privacy.reset()
    assert userhooks._fleet(cfg, name) is None
    userhooks._state_changed(cfg, name, "working", "idle")  # nothing started
    userhooks.ready_gate(cfg, id="p-1", by=name)  # skipped: no veto
    assert not out.exists()
    cfg = _cfg(iso, CCT_HOOK_PRIVATE_FLEETS="other, hush")
    userhooks._state_changed(cfg, name, "working", "idle")
    assert _wait_rows(out, 1)[0]["_argv"] == [name, "hush", "working", "idle"]
    with pytest.raises(CctError):
        userhooks.ready_gate(cfg, id="p-1", by=name)


def test_unknown_privacy_means_no_hook_and_is_logged_again_after_a_success(iso, monkeypatch):
    def broken(*a):
        raise ValueError("settings unreadable")

    for _ in range(2):
        with monkeypatch.context() as m:
            m.setattr(privacy, "private_fleets", broken)
            assert userhooks._fleet(iso.cfg, "a") is None
        assert userhooks._fleet(iso.cfg, "a") == ""
    assert _logged(iso.cfg) == ["cannot tell the fleet (ValueError)"] * 2


def test_crashed_fires_from_the_pane_gone_record(iso, tmp_path):
    cmd, out = _recorder(tmp_path)
    cfg = _cfg(iso, CCT_HOOK_STATE=cmd)
    _state(iso, cfg, "working")
    name = iso.name("uh-a")
    panegone.record_exit(cfg, name, tail=[], exit_code=0)  # a clean /exit is not a crash
    panegone.record_exit(cfg, name, tail=[], exit_code=1)
    (d,) = _wait_rows(out, 1)
    assert d["_argv"] == [name, "", "working", "crashed"]


def test_crashed_from_the_pty_holders_slim_facts_and_unset_and_broken(iso, monkeypatch, tmp_path):
    cmd, out = _recorder(tmp_path)
    userhooks.crashed(iso.cfg, "nobody")  # unset: nothing
    env = {**iso.env, "CCT_HOOK_STATE": cmd}
    facts = ptyholder.HolderFacts(str(tmp_path / "pty"), iso.cfg.cct_dir, env)
    userhooks.crashed(facts, iso.name("uh-a"))
    assert _wait_rows(out, 1)[0]["_argv"] == [iso.name("uh-a"), "", "", "crashed"]
    monkeypatch.setattr(userhooks, "_state_changed", lambda *a: 1 / 0)
    userhooks.crashed(facts, "x")  # never raises
    assert "ZeroDivisionError" in _logged(iso.cfg)


def test_spawn_failure_is_logged_and_prints_nothing(iso, monkeypatch, capsys):
    def no_popen(*a, **k):
        raise OSError("fork bomb refused")

    with monkeypatch.context() as m:  # the sandbox teardown needs the real Popen
        m.setattr(userhooks.subprocess, "Popen", no_popen)
        userhooks._spawn("/bin/true", {"event": "state"}, 5.0, iso.cfg.cct_dir, [])
    assert _logged(iso.cfg) == ["could not start (fork bomb refused)"]
    assert capsys.readouterr().err == ""


def test_timeout_parsing(iso):
    for raw, want in [
        ("", 5.0),
        ("abc", 5.0),
        ("nan", 5.0),
        ("inf", 5.0),
        ("0.2", 1.0),
        ("999", 60.0),
        ("7", 7.0),
    ]:
        assert userhooks._timeout(_cfg(iso, CCT_HOOK_TIMEOUT=raw)) == want


def test_ready_gate_pass_veto_and_fail_open(iso, tmp_path, capsys):
    cmd, out = _recorder(tmp_path)
    cfg = _cfg(iso, CCT_HOOK_READY=cmd)
    userhooks.ready_gate(cfg, id="p-1", project="p", by="dev", note="n")
    g = _got(out)[0]
    assert (g["event"], g["id"], g["by"], g["note"]) == ("ready", "p-1", "dev", "n")

    veto = _script(tmp_path, "print('tests not run')\nsys.exit(2)\n", "v.py")
    with pytest.raises(CctError) as e:
        userhooks.ready_gate(_cfg(iso, CCT_HOOK_READY=veto), id="p-1")
    assert e.value.exit_code == EXIT_BLOCKED and "tests not run" in str(e.value)

    quiet = _script(tmp_path, "sys.exit(2)\n", "q.py")
    with pytest.raises(CctError) as e:
        userhooks.ready_gate(_cfg(iso, CCT_HOOK_READY=quiet), id="p-1")
    assert "no feedback given" in str(e.value)

    for rc_cmd in (_script(tmp_path, "sys.exit(5)\n", "f.py"), str(tmp_path / "nope")):
        userhooks.ready_gate(_cfg(iso, CCT_HOOK_READY=rc_cmd), id="p-1")  # fails open
    err = capsys.readouterr().err
    assert "exited 5" in err and "cannot be checked" in err


def test_task_review_runs_the_gate_other_moves_do_not(iso, tmp_path):
    cmd, out = _recorder(tmp_path, rc=2)
    cfg = _cfg(iso, CCT_HOOK_READY=cmd)
    w = World(cfg)
    t = tasks.add(cfg, w, "ship it", project="uhdemo", name=iso.name("uh-a"))
    tasks.set_status(cfg, w, t["id"], "in-progress", project="uhdemo", name=iso.name("uh-a"))
    assert _got(out) == []
    with pytest.raises(CctError):
        tasks.set_status(
            cfg, w, t["id"], "ready-for-review", project="uhdemo", name=iso.name("uh-a")
        )
    assert _got(out)[0]["id"] == t["id"]
    assert (
        tasks.show(cfg, w, t["id"], project="uhdemo", name=iso.name("uh-a"))["status"]
        == "in_progress"
    )
