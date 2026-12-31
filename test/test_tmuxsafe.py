"""tmux targets and arguments (sweep 12-25 remote B1, B2, B5, B8): a write reaches the session it
names or nothing, and a text that ends in `;` arrives whole. Real tmux on a private socket."""

import dataclasses
import io
import itertools
import os
import re
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import wait_for

from cct import (
    codexid,
    control,
    fleet,
    fleetcarry,
    ipc,
    mapping,
    messaging,
    peek,
    privacy,
    ptydraft,
    ptyhost,
    reattach,
    registry,
    resolve,
    tmuxctl,
)
from cct.errors import CctError
from cct.jsonio import write_json_atomic
from cct.procutil import proc_start
from cct.tmuxctl import Tmux

CCT = Path(__file__).resolve().parent.parent / "cct"
SECRET = "CCT_TEST_TOKEN"  # noqa: S105 -- a name `is_secret_env` sends over stdin


@pytest.fixture
def srv(iso):
    """A `Tmux` on its own throwaway server, and a caller INSIDE it (session `caller`)."""
    cfg = dataclasses.replace(iso.cfg, tmux_socket=f"safe{os.getpid()}")
    t = Tmux(cfg)
    r = SimpleNamespace(cfg=cfg, tmux=t)

    def session(name, cmd="cat", window=""):
        assert t.run("-f", "/dev/null", "new-session", "-d", "-s", name, cmd).returncode == 0
        t.run("set-option", "-w", "-t", f"={name}:", "automatic-rename", "off")
        t.run("rename-window", "-t", f"={name}:", window or "w")

    def option(name, opt):
        return t.run("show-options", "-qv", "-t", f"={name}:", opt).stdout.strip()

    def env(name, key):
        return t.run("show-environment", "-t", f"={name}", key).stdout.strip()

    def inside(name):
        pane = t.display(name, "#{pane_id}")
        sock = t.display(name, "#{socket_path}")
        there = {**cfg.process_env, "TMUX": f"{sock},0,0", "TMUX_PANE": pane}
        t2 = Tmux(dataclasses.replace(cfg, process_env=there))
        assert t2.run("display-message", "-p", "#{session_name}").stdout.strip() == name
        return t2

    r.session, r.option, r.env, r.inside = session, option, env, inside
    yield r
    t.run("kill-server")


# ---- B1: the exact session or nothing ----


def test_tsafe_14_the_readers_added_since_ask_the_named_session(srv, monkeypatch):
    srv.session("cx")
    record = {"name": "cx", "engine": "codex", "uuid": ""}
    write_json_atomic(mapping.path(srv.cfg, "cx"), record)
    seen = []
    monkeypatch.setattr(codexid, "capture", lambda cfg, name, pid: seen.append((name, pid)))
    codexid.backstop(srv.cfg, SimpleNamespace(tmux=srv.tmux), "cx")
    assert seen == [("cx", int(srv.tmux.display("cx", "#{pane_pid}")))]
    assert srv.tmux.session_created("cx") > 0
    srv.session("cy")
    assert list(srv.tmux.frames(["cx", "cy"])) == ["cx", "cy"]
    control.ControlChannel(srv.cfg, "cx").close()


def _recording(calls):
    return SimpleNamespace(run=lambda *a: calls.append(a), capture_pane=lambda *a, **k: "")


def test_tsafe_15_the_held_draft_notice_goes_to_the_named_pane():
    calls = []
    stash = object.__new__(ptydraft.Stash)
    stash.saved, stash.tmux = {"name": "a1"}, _recording(calls)
    stash.notify("held")
    assert calls == [("display-message", "-t", tmuxctl.pane_target("a1"), "held")]


def test_tsafe_16_popped_text_is_edited_in_the_named_pane_only(srv, monkeypatch):
    calls = []

    def stop(*a):
        raise CctError("stop here", 3)

    monkeypatch.setattr(messaging, "_draft_present", lambda *a: True)
    monkeypatch.setattr(messaging.queuewatch, "find_residue", lambda *a: ["x"])
    monkeypatch.setattr(messaging, "_clear_input", stop)
    world = SimpleNamespace(tmux=_recording(calls))
    with pytest.raises(CctError, match="stop here"):
        messaging._clear_or_recover_residue(srv.cfg, world, "a1", "claude", print)
    assert calls == [("send-keys", "-t", tmuxctl.pane_target("a1"), "C-e")]


def test_tsafe_17_a_grid_splits_and_tiles_its_own_session(srv, monkeypatch):
    agents = [{"tmux": "m1"}, {"tmux": "m2"}]
    monkeypatch.setattr(registry, "fleet_agents", lambda cfg, name: (agents, 0))
    tmux = SimpleNamespace(
        list_session_names=lambda: ["m1", "m2"],
        kill_session=lambda name: None,
        set_option=lambda *a: None,
    )
    targets = []

    def run(argv, **kw):
        targets.extend(argv[i + 1] for i, a in enumerate(argv) if a == "-t")
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(subprocess, "run", run)
    fleet.grid(srv.cfg, SimpleNamespace(tmux=tmux), "fl", out=io.StringIO())
    assert targets == [tmuxctl.pane_target("fl-grid")] * 2


def test_tsafe_01_a_write_to_a_dead_session_never_lands_on_a_longer_name(srv):
    srv.session("alpha-dev")
    srv.tmux.set_option("alpha-dev", "@fleet", "own")
    srv.tmux.set_session_env("alpha-dev", "PLAIN", "own")
    srv.tmux.set_option("alpha", "@fleet", "WRONG")
    srv.tmux.set_options("alpha", [("@org", "WRONG"), ("@acct", "WRONG")])
    srv.tmux.set_session_env("alpha", SECRET, "leaked")
    srv.tmux.set_session_env("alpha", "PLAIN", "WRONG")
    srv.tmux.set_session_env("alpha", "PLAIN", None)
    assert srv.option("alpha-dev", "@fleet") == "own"
    assert srv.option("alpha-dev", "@org") == srv.option("alpha-dev", "@acct") == ""
    assert srv.env("alpha-dev", SECRET) == "" and srv.env("alpha-dev", "PLAIN") == "PLAIN=own"
    srv.tmux.set_session_env("alpha-dev", SECRET, "mine")  # and the exact name still works
    srv.tmux.set_session_env("alpha-dev", "PLAIN", None)
    assert srv.env("alpha-dev", SECRET) == f"{SECRET}=mine"
    assert srv.env("alpha-dev", "PLAIN") == ""


@pytest.mark.parametrize("target", ["0", "worker", "work"])
def test_tsafe_02_an_agent_named_like_a_window_of_the_caller_gets_its_own_options(srv, target):
    srv.session("caller", window="worker")
    srv.session(target)
    inside = srv.inside("caller")
    inside.set_option(target, "@fleet", "f1")
    inside.set_options(target, [("@org", "o1"), ("@tags", "t1")])
    assert [srv.option("caller", o) for o in ("@fleet", "@org", "@tags")] == ["", "", ""]
    assert [srv.option(target, o) for o in ("@fleet", "@org", "@tags")] == ["f1", "o1", "t1"]


def test_tsafe_03_pane_readers_ask_the_named_session_only(srv, monkeypatch):
    """`list-panes -t =name` is a WINDOW target: it matched the caller's window of that name, and
    with none, a session that starts with the name."""
    srv.session("caller", window="worker")
    srv.session("worker")
    srv.session("alpha-dev")
    world = SimpleNamespace(tmux=srv.inside("caller"))
    want = int(srv.tmux.display("worker", "#{pane_pid}"))
    asked = []
    monkeypatch.setattr(codexid, "_descendants", lambda pid: asked.append(pid) or {pid})
    assert ptyhost._pane_pids(world, "worker") == {want}
    assert ptyhost._pane_pids(world, "alpha") == set()
    ipc.socket_for(srv.cfg, world, "worker")
    assert set(asked) == {want}
    asked.clear()
    assert ipc.socket_for(srv.cfg, world, "alpha") is None
    assert asked == []


def test_tsafe_04_a_fleet_rename_retags_each_pane_by_its_own_name(srv):
    srv.session("caller", window="worker")
    srv.session("worker")
    srv.tmux.set_option("worker", "@fleet", "old")
    world = SimpleNamespace(tmux=srv.inside("caller"))
    assert fleetcarry.retag_panes(world, "old", "new") == ["worker"]
    assert srv.option("worker", "@fleet") == "new" and srv.option("caller", "@fleet") == ""


def test_tsafe_05_no_call_in_cct_builds_a_session_target_by_hand():
    """One helper: a new call with a bare name (or `"=" + name`) fails here."""
    by_hand = re.compile(r"""["']-t["'],\s*(?:f?["']=|name\b|target\b|session\b|gname\b)""")
    found = [
        f"{p.relative_to(CCT)}:{n}: {line.strip()}"
        for p in sorted(CCT.rglob("*.py"))
        for n, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1)
        if by_hand.search(line)
    ]
    assert found == []
    assert by_hand.search('run("set-option", "-t", name, opt)')  # the scan itself works
    assert by_hand.search('run("list-panes", "-t", "=" + name)')


def test_tsafe_06_keys_respawn_and_kill_reach_the_exact_session_or_nothing(srv, tmp_path):
    srv.session("alpha-dev")
    pid = srv.tmux.display("alpha-dev", "#{pane_pid}")
    assert srv.tmux.send_enter("alpha") is srv.tmux.send_key("alpha", "Up") is False
    assert srv.tmux.kill_session("alpha") is False
    with pytest.raises(CctError, match="respawn-pane for 'alpha' failed"):
        srv.tmux.respawn_pane("alpha", "cat", cwd=str(tmp_path))
    assert srv.tmux.display("alpha-dev", "#{pane_pid}") == pid
    assert srv.tmux.send_enter("alpha-dev") is srv.tmux.send_key("alpha-dev", "Up") is True
    srv.tmux.respawn_pane("alpha-dev", "cat", cwd=str(tmp_path))
    assert srv.tmux.display("alpha-dev", "#{pane_pid}") not in ("", pid)
    assert srv.tmux.kill_session("alpha-dev") is True


ODD = ("", "$0", "@0", "%0", "alpha:0", "alpha.0", ":", ".", "/dev/pts/0", "pts/0", "ttys001")


@pytest.mark.parametrize("name", ODD)
def test_tsafe_07_a_name_tmux_reads_as_something_else_reaches_nothing(srv, tmp_path, name):
    srv.session("alpha", "echo PANETEXT; exec cat")
    tmux = srv.inside("alpha")
    pid = tmux.display("alpha", "#{pane_pid}")
    assert tmux.has_session(name) is tmux.kill_session(name) is False
    assert tmux.send_enter(name) is tmux.send_key(name, "Up") is False
    assert tmux.send_literal(name, "typed") is tmux.rename_session(name, "other") is False
    tmux.set_option(name, "@fleet", "WRONG")
    tmux.set_options(name, [("@org", "WRONG"), ("@acct", "WRONG")])
    tmux.set_session_env(name, SECRET, "leaked")
    tmux.set_session_env(name, "PLAIN", "WRONG")
    with pytest.raises(CctError, match="respawn-pane"):
        tmux.respawn_pane(name, "cat", cwd=str(tmp_path))
    assert tmux.capture_pane(name) == tmux.capture_pane_esc(name) == ""
    assert tmux.display(name, "#{session_name}") == ""
    assert [srv.option("alpha", o) for o in ("@fleet", "@org", "@acct")] == ["", "", ""]
    assert srv.env("alpha", SECRET) == srv.env("alpha", "PLAIN") == ""
    assert tmux.display("alpha", "#{pane_pid}") == pid


def test_tsafe_08_peek_shows_no_other_agents_pane_for_such_a_name(srv, monkeypatch):
    srv.session("alpha", "echo PANETEXT; exec cat")
    wait_for(lambda: "PANETEXT" in srv.tmux.capture_pane("alpha"), desc="pane text")
    monkeypatch.setattr(privacy, "is_private", lambda _cfg, name: name == "alpha")
    world = resolve.World(srv.cfg)  # the real World (names are judged before any pane is read)
    world.tmux = srv.inside("alpha")  # ... seen from inside alpha
    ctl = subprocess.Popen(
        [*srv.tmux.base, "-C", "attach", "-t", "=alpha"],
        stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, env=srv.cfg.child_env(),
    )  # fmt: skip
    try:
        client = f"client-{ctl.pid}"  # tmux finds the session of a client by the client's name
        wait_for(
            lambda: client in srv.tmux.run("list-clients", "-F", "#{client_name}").stdout,
            desc="control client attached",
        )
        out = io.StringIO()
        for name in ("alpha", *ODD, client):
            for as_json in (False, True):
                with pytest.raises(CctError):
                    peek.peek(srv.cfg, world, name, as_json=as_json, out=out)
        assert out.getvalue() == ""
        srv.session(client)  # an agent that really has that name is still found
        assert srv.tmux.has_session(client) is True
    finally:
        ctl.communicate()


# ---- B2: a trailing `;` is text ----


@pytest.mark.parametrize("text", ["echo hi;", "a\\;", ";", "x;;", "a;b", "plain"])
def test_tsafe_10_typed_text_and_values_keep_their_last_semicolon(srv, text):
    srv.session("pane")
    assert srv.tmux.send_literal("pane", text) is True
    wait_for(lambda: srv.tmux.capture_pane("pane").split("\n")[0] == text, desc="typed whole")
    srv.tmux.set_session_env("pane", "PLAIN", text)
    srv.tmux.set_session_env("pane", SECRET, text)
    assert (
        srv.env("pane", "PLAIN") == f"PLAIN={text}"
        and srv.env("pane", SECRET) == f"{SECRET}={text}"
    )
    srv.tmux.set_options("pane", [("@a", text), ("@b", "2")])
    assert srv.option("pane", "@b") == "2"
    srv.tmux.run("set-option", "-t", "=pane:", "@c", text)
    assert srv.tmux.display("pane", "#{@a}") == srv.tmux.display("pane", "#{@c}") == text


def test_tsafe_11_a_forwarded_value_ending_in_a_semicolon_does_not_fail_the_spawn(srv, tmp_path):
    odd = tmp_path / "dir;"
    odd.mkdir()
    env = {"PROMPT_COMMAND": "history -a;", "PLAIN": "b", SECRET: "s3;"}
    srv.tmux.new_session_detached("spawned", str(odd), "cat", env)
    assert srv.env("spawned", "PROMPT_COMMAND") == "PROMPT_COMMAND=history -a;"
    assert (
        srv.env("spawned", "PLAIN") == "PLAIN=b" and srv.env("spawned", SECRET) == f"{SECRET}=s3;"
    )
    assert srv.tmux.display("spawned", "#{pane_current_path}") == str(odd)


def test_tsafe_12_a_line_break_in_a_secret_arrives(srv, tmp_path):
    """Read by the respawned process: `show-environment` itself prints `$x` as `\\$x`."""
    srv.session("pane")
    srv.tmux.set_session_env("pane", SECRET, 'k1\nk2 "$x" \\n;')
    got = tmp_path / "got"
    srv.tmux.respawn_pane("pane", f'printf "%s." "${SECRET}" > {got}; cat')
    wait_for(lambda: got.exists() and got.read_text().endswith("."), desc="pane env written")
    assert got.read_text() == 'k1\nk2 "$x" \\n;.'


def test_tsafe_13_two_commands_in_one_call_still_run(srv):
    srv.session("pane")
    frame = srv.tmux.frame("pane", scrollback=5)
    assert frame is not None and frame.pid == srv.tmux.display("pane", "#{pane_pid}")
    assert set(srv.tmux.frames(["pane"])) == {"pane"}


# ---- B5: a rename while a human is attached ----


class _Tty:
    def isatty(self):
        return True


def test_tsafe_20_a_detach_after_a_rename_is_a_detach(srv, monkeypatch):
    monkeypatch.setattr(reattach.sys, "stdin", _Tty())
    srv.session("old")
    naps = []

    def renamed(tmux, name):
        assert tmux.rename_session("old", "new")
        return 0

    clock = itertools.count(0, 1000).__next__  # past every wait at once: a wrong verdict gives up
    rc = reattach.attach(srv.tmux, "old", attach_once=renamed, sleep=naps.append, clock=clock)
    assert rc == 0 and naps == []


def test_tsafe_21_a_new_session_under_the_old_name_is_not_the_one_that_died(srv, monkeypatch):
    monkeypatch.setattr(reattach.sys, "stdin", _Tty())
    srv.session("keep")
    srv.session("me")
    seen = []

    def once(tmux, name):
        seen.append(tmux.incarnation(name))
        if len(seen) == 1:  # died and came back before we looked: attach again
            tmux.run("kill-session", "-t", "=me")
            srv.session("me")
        return 0

    assert reattach.attach(srv.tmux, "me", attach_once=once) == 0
    assert len(seen) == 2 and seen[0] != seen[1]


def test_tsafe_22_a_wedged_or_absent_session_falls_back_to_the_name(srv, monkeypatch):
    def wedged(*_a):
        raise CctError("wedged", 3)

    assert srv.tmux.incarnation("nobody") == "" and srv.tmux.same_session("") is False
    srv.session("me")
    assert reattach._still_there(srv.tmux, "me", "") is True
    monkeypatch.setattr(srv.tmux, "incarnation", wedged)
    monkeypatch.setattr(srv.tmux, "same_session", wedged)
    assert reattach._incarnation(srv.tmux, "me") == ""
    assert reattach._still_there(srv.tmux, "me", "$1 2 3") is False


# ---- B8, B9: the spawn lock ----


def _quiet(monkeypatch, calls=None):
    done = SimpleNamespace(returncode=0, stdout="", stderr="")
    monkeypatch.setattr(
        Tmux, "run", lambda self, *a, **k: (calls.append(a) if calls is not None else None) or done
    )


def _profile(iso, tmp_path, name, **env):
    runtime = tmp_path / "run"
    runtime.mkdir(exist_ok=True)
    return dataclasses.replace(
        iso.cfg,
        cct_dir=str(tmp_path / name),
        spawn_lock_wait=0.0,
        env={**iso.cfg.env, "XDG_RUNTIME_DIR": str(runtime), **env},
    )


def test_tsafe_30_two_profiles_on_one_server_share_the_spawn_lock(iso, tmp_path, monkeypatch):
    calls = []
    _quiet(monkeypatch, calls)
    one, two = _profile(iso, tmp_path, "one"), _profile(iso, tmp_path, "two")
    with Tmux(one)._spawn_serialized(), pytest.raises(CctError, match="held by live pid"):
        Tmux(two).new_session_detached("a", str(tmp_path), "true")
    assert calls == []
    other = dataclasses.replace(two, tmux_socket="another")  # another server: not its business
    with Tmux(one)._spawn_serialized():
        Tmux(other).new_session_detached("a", str(tmp_path), "true")
    assert calls
    Tmux(two).new_session_detached("a", str(tmp_path), "true")  # released
    gone = _profile(iso, tmp_path, "three", XDG_RUNTIME_DIR=str(tmp_path / "nope"))
    assert len(Tmux(gone)._spawn_locks()) == 1


def test_tsafe_36_one_socket_has_one_key_however_it_is_spelled(iso, tmp_path):
    def sock(name="", **env):
        cfg = dataclasses.replace(iso.cfg, tmux_socket=name, process_env=env)
        return Tmux(cfg)._socket_path()

    assert sock() == sock("default") == f"/tmp/tmux-{os.getuid()}/default"
    here = f"{tmp_path}/tmux-{os.getuid()}/default"
    assert sock(TMUX_TMPDIR=f"{tmp_path}/") == sock(TMUX_TMPDIR=str(tmp_path)) == here
    assert sock(TMUX=f"{here},1,0") == here  # tmux without -L talks to the server it runs in
    assert sock("own", TMUX=f"{here},1,0") == f"/tmp/tmux-{os.getuid()}/own"


def test_tsafe_31_a_holder_in_another_pid_namespace_is_judged_by_its_age():
    now = time.time()
    assert tmuxctl._holder_alive(f"4000001 5 pid:[1] {now:.0f}") is True
    assert tmuxctl._holder_alive(f"4000001 5 pid:[1] {now - 1000:.0f}") is False
    assert tmuxctl._holder_alive(tmuxctl._holder_record()) is True
    me = os.getpid()
    assert tmuxctl._holder_alive(f"{me} {proc_start(me)} {tmuxctl._pid_ns() or '-'} 0") is True


@pytest.mark.parametrize("rec", ["0 x", "-1 x", "0", "-1"])
def test_tsafe_32_a_damaged_record_is_a_dead_holder(rec):
    assert tmuxctl._holder_alive(rec) is False


def test_tsafe_33_no_pid_namespace_is_an_empty_id(monkeypatch):
    def missing(_path):
        raise OSError("no /proc")

    with monkeypatch.context() as m:
        m.setattr(tmuxctl.os, "readlink", missing)
        assert tmuxctl._pid_ns() == ""
        assert tmuxctl._holder_alive(tmuxctl._holder_record()) is True


def test_tsafe_34_a_release_leaves_the_record_of_whoever_took_over(iso, tmp_path, monkeypatch):
    cfg = _profile(iso, tmp_path, "one")
    with Tmux(cfg)._spawn_serialized():
        recs = [p + ".holder" for p in Tmux(cfg)._spawn_locks()]
        assert len(recs) == 2 and all(os.path.exists(r) for r in recs)
        Path(recs[1]).write_text("4000001 7")
    assert not os.path.exists(recs[0]) and Path(recs[1]).read_text() == "4000001 7"


def test_tsafe_35_a_full_disk_does_not_end_a_spawn_with_a_traceback(iso, tmp_path, monkeypatch):
    calls = []
    _quiet(monkeypatch, calls)

    def full(*_a):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(tmuxctl, "_claim", full)
    Tmux(_profile(iso, tmp_path, "one")).new_session_detached("a", str(tmp_path), "true")
    assert any(c[0] == "new-session" for c in calls)


# ---- B9.11: "no server" is not "cannot ask" ----


def test_tsafe_40_an_unreadable_socket_is_told_apart_from_no_server(srv, monkeypatch):
    assert srv.tmux.unreadable() == ""  # no server yet
    srv.session("a")
    assert srv.tmux.unreadable() == ""
    denied = "error connecting to /x/default (Permission denied)"
    monkeypatch.setattr(
        srv.tmux, "run", lambda *a, **k: subprocess.CompletedProcess(a, 1, "", denied + "\n")
    )
    assert srv.tmux.unreadable() == denied
    monkeypatch.undo()
