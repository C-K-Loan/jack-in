"""ROL — `cct rollout`: live pty-host faces must not stay on pre-deploy code (cct-28).

THE DEFECT: a deploy rewrites the checkout, a running face keeps the modules it imported.
2026-11-14: a keyboard-freeze fix deployed ~05:00Z, the same freeze at 05:18Z on a pane whose
face had started 04:49Z. THE FIX: a face stamps the commit it STARTED on, an idle face can
hand its pane to a fresh process without touching the engine, and `cct rollout` drives that
one pane at a time and stops at the first that does not come back.
"""

import json
import os
import socket
import termios
import time

import pytest
from conftest import wait_for
from test_hty import arrivals, send
from test_pts import face_sock, spawn_pen
from test_pty import _face

from cct import cli, ptyhost, rollout, version
from cct.errors import CctError, failed
from cct.resolve import World


def test_rol_01_a_process_keeps_the_commit_it_started_on(monkeypatch, tmp_path):
    """The stamp is read ONCE: the checkout moving under a live process must not move it."""
    monkeypatch.setattr(version, "_STARTED", [])
    monkeypatch.setattr(version, "_commit", lambda repo="": "aaaa111")
    assert version.started_commit() == "aaaa111"
    monkeypatch.setattr(version, "_commit", lambda repo="": "bbbb222")  # the deploy
    assert version.started_commit() == "aaaa111"
    monkeypatch.undo()
    assert version._commit(str(tmp_path)) == "unknown"  # another tree is read where IT is
    assert version._commit() == version._commit(version.code_root()) != "unknown"


@pytest.fixture
def face(iso):
    f = _face(iso)
    read_fd, write_fd = os.pipe()
    f.to_engine = ptyhost.Lane(read_fd, write_fd)
    f.holder = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    f.remain = []
    f._remain_on_exit = f.remain.append
    yield f
    f.holder.close()
    for fd in (read_fd, write_fd, f.stdin_fd, f.stdout_fd):
        os.close(fd)


def test_rol_02_a_face_reloads_only_when_nothing_can_fall_into_the_gap(face, monkeypatch):
    """Every refusal names its guard; the one acceptance leaves `remain-on-exit` ON."""
    f = face
    monkeypatch.setattr("cct.ptydraft.screen", lambda tmux, name, engine: "")  # a proven-empty box
    assert f._hello()["code"] == version.started_commit()
    assert f._hello()["code_root"] == version.code_root()

    def why():
        rep = f._reload()
        assert rep["ok"] is False and f.exit_code is None and rep["code"] == f.code
        return rep["reason"]

    holder, f.holder = f.holder, None
    assert why() == "no-holder"  # nobody would respawn us: the engine would die with the face
    f.holder = holder
    f.inject = object()
    assert why() == "inject-busy"
    f.inject = None
    f.to_engine.buf += b"x"
    assert why() == "inject-busy"
    f.to_engine.buf.clear()
    f.stash.saved = {"phase": "failed", "released": True}
    assert why() == "draft-pending"
    f.stash.saved = {}
    f.tracker.feed(b"half a sentence")
    assert why() == "human-pending"
    f.tracker.clear()
    f.tracker.feed(b"\x1b")
    assert why() == "human-pending"  # an unfinished key sequence is input too
    f.tracker.reset()  # (clear() keeps the half-parsed ESC since N1)
    f.tracker.last_ts = time.time() - ptyhost.RELOAD_QUIET + 5
    assert why() == "human-typing"
    f.tracker.last_ts = time.time() - ptyhost.RELOAD_QUIET - 1
    assert f._reload() == {"ok": True, "code": f.code}
    assert (f.exit_code, f.exit_reason) == (0, "reload")
    assert f.remain == []  # the pane must stay (dead) for the holder to respawn into

    a, b = socket.socketpair()
    f.exit_code = None
    f._handle(a, {"op": "reload"})
    assert b'"ok": true' in b.recv(4096)
    b.close()
    f.exit_code = None
    f._end(0, "engine-exited")
    assert f.remain == [False]  # every OTHER clean end closes the pane as before


class _World:
    def __init__(self, maps):
        self.maps = maps

    def live_names(self):
        return list(self.maps)

    def mapping(self, name):
        return self.maps.get(name)


def _fleet(monkeypatch, faces):
    """Faces: name -> hello dict | None (no socket) | CctError (socket, no answer)."""
    world = _World({n: {"pty": True, "uuid": "u-" + n} for n in faces} | {"plain": {"uuid": "p"}})
    monkeypatch.setattr(
        ptyhost, "socket_for", lambda c, w, n, i: None if faces[n] is None else "/s/" + n
    )

    def hello(path):
        h = faces[path.rsplit("/", 1)[1]]
        if isinstance(h, CctError):
            raise h
        return h

    monkeypatch.setattr(ptyhost, "hello", hello)
    monkeypatch.setattr(version, "_commit", lambda repo="": "new1234" if repo != "/wt" else "wt99")
    monkeypatch.setattr(rollout, "World", lambda cfg: world, raising=False)
    monkeypatch.setattr("cct.resolve.World", lambda cfg: world)
    return world


def test_rol_03_the_survey_compares_each_face_with_the_tree_it_runs_from(iso, monkeypatch):
    world = _fleet(
        monkeypatch,
        {
            "cur": {"code": "new1234", "code_root": "/prod"},
            "old": {"code": "old0000", "code_root": "/prod"},
            "pre": {"pid": 1},  # a face that predates the stamp
            "dev": {"code": "wt99", "code_root": "/wt"},  # another checkout: its own tree
            "gone": None,
            "mute": failed("no answer"),
        },
    )
    rows = {r["name"]: r for r in rollout.survey(iso.cfg, world)}
    assert "plain" not in rows  # not PTY-supervised: there is no face to be stale
    assert {n: r["state"] for n, r in rows.items()} == {
        "cur": rollout.CURRENT,
        "old": rollout.STALE,
        "pre": rollout.UNSTAMPED,
        "dev": rollout.CURRENT,
        "gone": rollout.NO_FACE,
        "mute": rollout.NO_ANSWER,  # silent is not "old": an old face answers, unstamped
    }
    assert rows["old"]["face"] == "old0000" and rows["old"]["disk"] == "new1234"
    assert [r["name"] for r in rollout.survey(iso.cfg, world, ["old", "plain"])] == ["old"]


def test_rol_04_check_is_read_only_and_its_rc_says_whether_anything_is_stale(
    iso, monkeypatch, capsys
):
    faces = {"a": {"code": "new1234"}, "b": {"code": "old0000"}}
    _fleet(monkeypatch, faces)
    monkeypatch.setattr(ptyhost, "reload", lambda path: pytest.fail("check must not reload"))
    assert cli.cmd_rollout(iso.cfg, []) == 3
    out = capsys.readouterr()
    assert "STALE" in out.out and "face=old0000 disk=new1234" in out.out
    assert "1 stale face(s) of 2" in out.err and "--apply" in out.err
    faces["b"] = {"code": "new1234"}
    assert cli.cmd_rollout(iso.cfg, ["--", "b"]) == 0
    assert "all 1 live pty face(s)" in capsys.readouterr().err
    with pytest.raises(CctError, match=r"usage: cct rollout \["):
        rollout.cmd_rollout(iso.cfg, ["--force"])


def test_rol_04b_a_name_with_no_face_is_refused_and_a_silent_face_is_never_reloaded(
    iso, monkeypatch, capsys
):
    """A mistyped name used to print "all 0 live pty face(s) run the code on disk", rc 0."""
    faces = {"ok": {"code": "new1234"}, "mute": failed("no answer")}
    _fleet(monkeypatch, faces)
    asked = []
    monkeypatch.setattr(ptyhost, "reload", lambda path: asked.append(path) or {"ok": True})
    for argv in (["ghost-mastr"], ["--apply", "ok", "ghost-mastr"], ["plain"]):
        with pytest.raises(CctError, match="no live pty-supervised session named") as e:
            rollout.cmd_rollout(iso.cfg, argv)
        assert argv[-1] in str(e.value) and "ok" not in str(e.value).split("named")[1].split("(")[0]
    assert capsys.readouterr().out == ""  # refused before a single row is printed
    # a face that does not answer is not current (rc 3), is named, and gets NO reload
    assert rollout.cmd_rollout(iso.cfg, ["--apply"]) == 3
    out = capsys.readouterr()
    assert asked == []
    assert "NO ANSWER" in out.out and "STALE" not in out.out
    assert "1 face(s) of 2 did not answer (mute)" in out.err and "cct restart" in out.err
    assert "stale face(s)" not in out.err and "all 2 live" not in out.err
    faces["mute"] = {"code": "new1234"}
    assert rollout.cmd_rollout(iso.cfg, ["--apply"]) == 0


def test_rol_05_apply_proves_each_reload_and_stops_at_the_first_that_does_not_return(
    iso, monkeypatch, capsys
):
    faces = {n: {"code": "old0000"} for n in ("a-busy", "b-old", "c-mute", "d-ok", "e-dead", "f")}
    world = _fleet(monkeypatch, faces)
    monkeypatch.setattr(rollout, "RELOAD_WAIT", 0.5)
    asked = []
    gap = []  # the respawn gap of "d-ok": no socket, then a socket that does not answer yet

    def reload(path):
        name = path.rsplit("/", 1)[1]
        asked.append(name)
        if name == "a-busy":
            return {"ok": False, "reason": "human-typing"}
        if name == "b-old":
            return {"ok": False, "reason": "unknown-op"}
        if name == "c-mute":
            raise failed("socket gone")
        if name == "d-ok":
            gap.extend([None, failed("binding"), {"code": "new1234"}])
        return {"ok": True}

    real_sock = ptyhost.socket_for

    def socket_for(c, w, n, i):
        if n == "d-ok" and gap:
            faces[n] = gap.pop(0)
        return real_sock(c, w, n, i)

    monkeypatch.setattr(ptyhost, "reload", reload)
    monkeypatch.setattr(ptyhost, "socket_for", socket_for)
    assert rollout.cmd_rollout(iso.cfg, ["--apply"]) == 3
    out = capsys.readouterr()
    assert asked == ["a-busy", "b-old", "c-mute", "d-ok", "e-dead"]  # "f" was never touched
    assert "busy (human-typing): retry later" in out.out
    assert "predates reload" in out.out and "no answer" in out.out
    assert "reloaded old0000 -> new1234" in out.out
    assert "e-dead" in out.out and "DID NOT COME BACK" in out.out
    assert "STOPPED at 'e-dead'" in out.err and "1 pane(s) not visited" in out.err
    # without the dead one: the skipped ones still count as stale (rc 3), the rest are done
    asked.clear()
    faces["e-dead"] = faces["f"] = {"code": "new1234"}
    assert rollout.cmd_rollout(iso.cfg, ["--apply"]) == 3
    assert asked == ["a-busy", "b-old", "c-mute"] and "retry later" in capsys.readouterr().err


@pytest.mark.integration
def test_rol_06_a_real_face_is_replaced_and_the_engine_never_notices(iso):
    """End to end on a real pen: new face process, SAME engine pid, and sends still land."""
    name, uuid, ident = spawn_pen(iso, "rol")
    sock = face_sock(iso, name, ident)
    before = ptyhost.hello(sock)
    assert send(iso, name, "before the reload").returncode == 0
    wait_for(lambda: arrivals(iso, uuid, "before the reload"), desc="first arrival")
    rows = rollout.survey(iso.cfg, World(iso.cfg), [name])
    assert rows[0]["state"] == rollout.CURRENT and rows[0]["face"] == before["code"]
    last = []
    wait_for(
        lambda: last.append(ptyhost.reload(face_sock(iso, name, ident))) or last[-1].get("ok"),
        diag=lambda: str(last[-1:]),
        timeout=ptyhost.RELOAD_QUIET + 20,
        desc="the face accepts a reload once the pane is quiet",
    )

    def replaced():
        path = ptyhost.socket_for(iso.cfg, World(iso.cfg), name, ident)
        got = path and ptyhost.hello(path)
        return got and got["attached_since"] != before["attached_since"] and got

    after = wait_for(replaced, desc="a new face answers")
    # cct-37: the swap is an exec IN PLACE (same process, same pane), not a pane respawn
    assert after["pid"] == before["pid"]
    assert after["engine_pid"] == before["engine_pid"] and after["launch"] == before["launch"]
    # the pen itself, not `cct send`: the dummy engine does not repaint after a respawn (a real
    # claude does: measured, a send 2.5 s after a face replacement was turn-confirmed), and
    # send's readiness check reads the pane
    assert ptyhost.typed(face_sock(iso, name, ident), "after the reload")["ok"]
    wait_for(lambda: arrivals(iso, uuid, "after the reload"), desc="second arrival")
    assert len(arrivals(iso, uuid, "before the reload")) == 1


def test_rol_07_a_respawned_pane_gets_its_modes_back_and_a_repaint_it_can_see(iso, monkeypatch):
    """`respawn-pane` resets the pane's terminal; the engine still thinks its modes are on.

    Measured on claude 2.1.325 after a face respawn: alternate screen OFF, and the pane BLANK,
    because both steps of the resize nudge landed as one SIGWINCH on a size that had not
    changed, so the next send reported "target stalled". The modes the engine switched on are
    kept on disk by the face that saw them (it must survive that face's crash) and replayed by
    its successor before anything is drawn; the resize is two steps a TUI can tell apart.
    """
    import pty

    t = ptyhost.ModeTracker()
    assert t.feed(b"\x1b[?1049h\x1b[?1000;1006h text \x1b[?25l\x1b[?2026h") is True
    assert t.on == {1049, 1000, 1006}  # cursor and per-frame sync are the repaint's business
    assert t.feed(b"\x1b[?25h plain output \x1b[?2026l") is False
    assert t.feed(b"\x1b[?20") is False and t.feed(b"04h") is True  # split across two reads
    assert t.feed(b"\x1b[?1000l\x1b[?;h") is True and t.on == {1049, 1006, 2004}
    assert t.feed(b"tail \x1b") is False and t.feed(b"[0m") is False
    assert ptyhost.ModeTracker.restore([2004, 1049, 25]) == b"\x1b[?1049h\x1b[?2004h"

    f = _face(iso)
    m, s = pty.openpty()
    f.from_engine = ptyhost.Lane(m, f.stdout_fd)
    f.to_engine = ptyhost.Lane(f.stdin_fd, m)
    path = ptyhost.modes_path(iso.cfg, f.args.ident)
    f._on_lane(f.from_engine, b"\x1b[?1049h\x1b[?1003h")
    assert ptyhost.read_json(path) == {"launch": "tok", "on": [1003, 1049]}
    stamp = os.stat(path).st_mtime_ns
    f._on_lane(f.from_engine, b"ordinary output")  # no change: no rewrite per frame
    assert os.stat(path).st_mtime_ns == stamp

    def attach(successor):
        import json
        import threading

        a, b = socket.socketpair()

        def serve():
            ptyhost._read_line(b)
            reply = {"ok": True, "engine_pid": 4242, "reattach": True, "replay_len": 4}
            socket.send_fds(b, [json.dumps(reply).encode() + b"\nREPL"], [m])
            b.close()

        threading.Thread(target=serve, daemon=True).start()
        monkeypatch.setattr(successor, "_connect_holder", lambda p: a)
        successor._orig_termios = termios.tcgetattr(s)
        successor._attach(24, 80)
        return bytes(successor.from_engine.buf)

    g = _face(iso)
    assert attach(g) == b"\x1b[?1003h\x1b[?1049h" + b"REPL"  # modes FIRST, then the replay
    assert g.modes.on == {1003, 1049}
    # the resize: one column narrower now, the true size only once RENUDGE has passed
    assert ptyhost._winsize(g.master) == (24, 79)
    monkeypatch.setattr(ptyhost, "_winsize", lambda fd: (24, 80))
    monkeypatch.setattr(ptyhost, "pump_step", lambda lanes, extra, timeout: ([], []))
    monkeypatch.setattr(g, "_tick_inject", lambda: None)
    monkeypatch.setattr(g.stash, "tick", lambda: None)
    sizes = []
    monkeypatch.setattr(ptyhost, "_set_winsize", lambda fd, r, c: sizes.append((r, c)))
    rounds = []

    def ends():
        rounds.append(len(sizes))
        if len(rounds) == 1:
            g._renudge = time.monotonic() - 0.01  # the gap has now passed
        elif len(rounds) == 3:
            g.exit_code = 0

    monkeypatch.setattr(g, "_check_ends", ends)
    g._loop()
    assert rounds == [0, 1, 1] and sizes == [(24, 80)] and g._renudge == 0.0
    monkeypatch.undo()
    # a modes file from ANOTHER launch (an in-place relaunch) is not this engine's
    other = ptyhost.Face(
        iso.cfg,
        ptyhost.FaceArgs("u-face", "newer", ["true"]),
        stdin_fd=g.stdin_fd,
        stdout_fd=g.stdout_fd,
    )
    assert attach(other) == b"REPL" and other.modes.on == set()
    # a holder that finds ANOTHER holder's record leaves its modes file alone
    h = ptyhost.Holder(iso.cfg, "u-face")
    record = ptyhost.record_path(iso.cfg, "u-face")
    ptyhost.write_json_atomic(record, {"holder_pid": os.getpid() + 1})
    h._cleanup_record()
    assert os.path.exists(path) and os.path.exists(record)
    # the holder drops the file with ITS record (written at start) when the engine is gone
    h._write_record("starting")
    h._cleanup_record()
    assert not os.path.exists(path)
    for fd in (m, s):
        os.close(fd)


def test_rol_08_a_nudge_that_repainted_nothing_is_repeated_until_the_pane_shows_something(
    iso, monkeypatch
):
    """cct-38: after a face reload the pane could stay BLANK until a client attached with another
    size (the screen "came back by itself"). The face now LOOKS at the pane after its nudge and
    asks again while it is empty, a bounded number of times."""
    import pty
    import subprocess

    f = _face(iso)
    m, s = pty.openpty()
    f.master, f.pane_id, f.tmux_sock = m, "%1", "/sock"
    shown = iter(["", "", "  claude  \n"])
    calls = []

    def fake_tmux(*args):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, stdout=next(shown), stderr="")

    monkeypatch.setattr(f, "_tmux", fake_tmux)
    sizes = []
    monkeypatch.setattr(ptyhost, "_winsize", lambda fd: (24, 80))
    monkeypatch.setattr(ptyhost, "_set_winsize", lambda fd, r, c: sizes.append((r, c)))
    f._repaint_left = ptyhost.REPAINT_TRIES
    f._repaint_due = 1.0
    f._verify_repaint()  # blank -> nudge again
    assert sizes == [(24, 79)] and f._repaint_left == 3 and f._renudge and f._repaint_due > 0
    f._repaint_due = 1.0
    f._verify_repaint()  # still blank -> nudge again
    assert len(sizes) == 2 and f._repaint_left == 2
    f._repaint_due = 1.0
    f._verify_repaint()  # painted: done, no more nudges
    assert len(sizes) == 2 and f._repaint_due == 0.0
    # a pane tmux cannot read, or an exhausted budget, never nudges
    monkeypatch.setattr(f, "_tmux", lambda *a: None)
    assert f._pane_blank() is None
    f._repaint_due, f._repaint_left = 1.0, 2
    f._verify_repaint()
    assert len(sizes) == 2
    monkeypatch.setattr(
        f, "_tmux", lambda *a: subprocess.CompletedProcess(a, 1, stdout="", stderr="x")
    )
    assert f._pane_blank() is None
    monkeypatch.setattr(
        f, "_tmux", lambda *a: subprocess.CompletedProcess(a, 0, stdout="", stderr="")
    )
    f._repaint_left = 0
    f._repaint_due = 1.0
    f._verify_repaint()  # blank but out of tries: stops insisting
    assert len(sizes) == 2 and f._repaint_due == 0.0
    # the loop calls the check once the second step of the nudge is done and the wait passed
    g = _face(iso)
    g.master = m
    seen = []
    monkeypatch.setattr(
        g, "_verify_repaint", lambda: seen.append(1) or setattr(g, "_repaint_due", 0.0)
    )
    monkeypatch.setattr(ptyhost, "pump_step", lambda lanes, extra, timeout: ([], []))
    monkeypatch.setattr(g, "_tick_inject", lambda: None)
    monkeypatch.setattr(g.stash, "tick", lambda: None)
    g.to_engine = ptyhost.Lane(g.stdin_fd, m)
    g.from_engine = ptyhost.Lane(m, g.stdout_fd)
    g.lanes = [g.to_engine, g.from_engine]
    g._repaint_due = time.monotonic() - 1
    monkeypatch.setattr(g, "_check_ends", lambda: setattr(g, "exit_code", 0))
    g._loop()
    assert seen == [1]


def test_rol_02c_a_draft_the_tracker_cannot_see_still_blocks_the_reload(face, monkeypatch):
    """cct-37: slow typist / arrow-edited line. The compose tracker is clean (nothing counted,
    quiet for ages) yet the box holds text: on main the reload went and the face swap was a
    window onto that draft. The screen is the truth: only a PROVEN-empty box reloads."""
    from cct.errors import CctError

    f = face
    f.args = ptyhost.FaceArgs(ident="i", launch="L", engine=["/bin/claude"])
    f.tracker.last_ts = time.time() - 3600
    seen = []

    def shows(value):
        def screen(tmux, name, engine):
            seen.append(engine)
            if isinstance(value, Exception):
                raise value
            return value

        monkeypatch.setattr("cct.ptydraft.screen", screen)

    shows("half a sentence")
    rep = f._reload()
    assert rep["ok"] is False and rep["reason"] == "draft-on-screen" and f.exit_code is None
    assert seen == ["claude"]  # the engine is named from the argv
    for blind in (None, CctError("tmux hung", 3)):  # undecidable box: the tracker checks stand
        shows(blind)
        f.exit_code = None
        assert f._reload()["ok"] is True
    shows("")
    f.exit_code = None
    assert f._reload()["ok"] is True and f.exit_reason == "reload"
    f.args = ptyhost.FaceArgs(ident="i", launch="L", engine=[])
    f.exit_code = None
    assert f._reload()["ok"] is True and seen[-1] == ""


def test_rol_02b_a_key_unread_in_the_tty_blocks_the_reload(face):
    """cct-37: the quiet clock only knows keys this face has READ. One typed after the loop's
    read, right at the 10 s mark, sits unread in the tty: the reload must not go (9.9 s too)."""
    f = face
    r, w = os.pipe()
    old, f.stdin_fd = f.stdin_fd, r
    os.close(old)
    f.tracker.last_ts = time.time() - ptyhost.RELOAD_QUIET - 0.1  # quiet for 10.1 s ...
    os.write(w, b"x")  # ... but a key is waiting unread
    rep = f._reload()
    assert rep["ok"] is False and rep["reason"] == "human-typing" and f.exit_code is None
    f.tracker.last_ts = time.time() - ptyhost.RELOAD_QUIET + 0.1  # a key read 9.9 s ago
    assert f._reload()["reason"] == "human-typing"
    os.read(r, 10)
    f.tracker.last_ts = time.time() - ptyhost.RELOAD_QUIET - 0.1
    assert f._reload()["ok"] is True and f.exit_reason == "reload"
    os.close(w)


def test_rol_09_a_reload_execs_in_place_after_telling_the_holder(face, monkeypatch):
    """cct-37: tell the holder, free the control socket, exec our own argv with the cooked
    termios riding the environment; an exec that fails falls back to the old exit + respawn."""
    f = face
    f.args = ptyhost.FaceArgs(ident="i", launch="L", engine=["claude"])
    m, sl = os.openpty()
    f._orig_termios = termios.tcgetattr(sl)
    os.close(m)
    os.close(sl)
    a, b = socket.socketpair()
    f.holder = a
    released = []
    f._release_ctl = lambda: released.append(1)
    seen = {}
    monkeypatch.setattr(os, "execvpe", lambda prog, argv, env: seen.update(argv=argv, env=env))
    f._exec_successor()
    assert b.recv(100) == b"handoff\n" and released == [1]
    assert seen["argv"][-4:] == ["--launch", "L", "--", "claude"] and "pty-host" in seen["argv"]
    attrs = json.loads(seen["env"][ptyhost.TERMIOS_ENV])
    assert len(attrs) == 7
    recorded = []
    f._record = lambda reason, text: recorded.append(reason)
    monkeypatch.setattr(os, "execvpe", lambda *x: (_ for _ in ()).throw(OSError("no such")))
    f._exec_successor()  # no raise: the caller exits and the holder respawns
    assert recorded == ["reload-exec-failed"]
    a.close()
    b.close()


def test_rol_09b_run_execs_only_a_reload_the_holder_can_wait_for(face, monkeypatch):
    """cct-37: the exec happens only for a reload to a holder that advertised the handoff."""
    f = face
    m, sl = os.openpty()
    old, f.stdin_fd = f.stdin_fd, sl
    os.close(old)
    f.args = ptyhost.FaceArgs(ident="i", launch="L", engine=["claude"])
    for name in ("_attach", "_raw", "_install_signals", "_restore"):
        monkeypatch.setattr(f, name, lambda *a: None)
    monkeypatch.setattr(f, "_session_name", lambda: "s")
    monkeypatch.setattr(ptyhost, "_bind", lambda path: None)
    monkeypatch.setattr(ptyhost, "_file_id", lambda path: (0, 0))
    execs = []
    monkeypatch.setattr(f, "_exec_successor", lambda: execs.append(1))
    monkeypatch.setattr(f, "_loop", lambda: None)
    for reason, handoff, want in (("reload", True, 1), ("reload", False, 0), ("quit", True, 0)):
        f.exit_reason, f.holder_handoff, execs[:] = reason, handoff, []
        f.run()
        assert len(execs) == want, (reason, handoff)
    os.close(m)


def test_rol_10_the_holder_waits_for_a_face_that_announced_its_exec(iso, monkeypatch):
    """cct-37: a handoff notice makes the next face EOF a non-event; a successor's attach clears
    it; no successor within HANDOFF_WAIT hands the decision back to the ordinary face-lost path."""
    from test_pty import _holder

    h = _holder(iso, "u-hand")
    lost = []
    h._face_lost = lambda: lost.append(1)
    a, b = socket.socketpair()
    a.setblocking(False)
    h.face = a
    b.sendall(b"handoff\n")
    time.sleep(0.05)
    h._on_face()
    assert h.handoff_until and h.face is a and not lost
    b.close()
    time.sleep(0.05)
    h._on_face()
    assert h.face is None and not lost  # waiting for the successor, the pane stays alive
    h.srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    h._wake_r, h._wake_w = os.pipe()
    h._step()  # inside the window: nothing happens
    assert not lost
    h.handoff_until = time.monotonic() - 1
    h._step()
    assert lost == [1] and h.handoff_until == 0.0
    # a face loss that ends the pen leaves the step at once (nothing listens any more)
    h.handoff_until = time.monotonic() - 1
    h._face_lost = lambda: setattr(h, "srv", None)
    h._step()
    assert h.srv is None
    h._face_lost = lambda: lost.append(1)
    h.srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    # a plain EOF (no notice) is still a lost face
    c, d = socket.socketpair()
    c.setblocking(False)
    h.face = c
    d.close()
    time.sleep(0.05)
    h._on_face()
    assert lost == [1, 1]
    # an attach clears a pending handoff and advertises the capability
    m, s = os.openpty()
    h.master, h.engine_pid, h.launch = m, os.getpid(), "tok"
    h.handoff_until = time.monotonic() + 60
    e, g = socket.socketpair()
    h._attach(e, {"op": "attach", "ident": h.ident, "launch": "tok", "face_pid": 3})
    msg, fds, _f, _a = socket.recv_fds(g, 65536, 1)
    assert json.loads(msg.partition(b"\n")[0])["handoff"] is True and h.handoff_until == 0.0
    os.close(fds[0])
    h.srv.close()


def test_rol_07_a_short_and_a_longer_abbreviation_of_one_sha_are_the_same_commit():
    """Mac: face=d3bbfcfd disk=d3bbfcf read STALE (8 vs 7 chars)."""
    assert rollout._same_commit("d3bbfcfd", "d3bbfcf") and rollout._same_commit(
        "d3bbfcf", "d3bbfcfd"
    )
    assert rollout._same_commit("d3bbfcf", "d3bbfcf")
    assert not rollout._same_commit("d3bbfcf", "d3bbfce") and not rollout._same_commit("", "")
    assert not rollout._same_commit("d3bbfcf", "")


def test_rol_11_a_hung_face_and_a_missing_one_are_not_current(iso, monkeypatch, capsys):
    """B4: both were "no face", then "all N live pty face(s) run the code on disk", rc 0."""
    real = ptyhost.socket_for
    faces = {"hung": None, "none": None, "ok": {"code": "new1234"}}
    world = _fleet(monkeypatch, faces)
    fake_hello = ptyhost.hello
    path = ptyhost.sock_path(iso.cfg, "u-hung")
    ptyhost.ensure_dir(iso.cfg)
    monkeypatch.setattr("cct.mapping.session_ident", lambda m, name: m["uuid"])

    def hello(p):
        if p == path:
            raise failed("timed out")
        return fake_hello(p)

    monkeypatch.setattr(ptyhost, "hello", hello)
    with socket.socket(socket.AF_UNIX) as s:
        s.bind(path)
        assert real(iso.cfg, world, "hung", "u-hung") is None  # the reason it was misfiled
        assert rollout.cmd_rollout(iso.cfg, ["--apply"]) == 3
    out = capsys.readouterr()
    assert "did not answer (hung)" in out.err and "(none) have no face at all" in out.err
    assert "run the code on disk" not in out.err
    monkeypatch.setattr(ptyhost, "hello", lambda p: {"pid": 1})  # answers, but is not this pane's
    assert rollout._hangs(iso.cfg, "u-hung") is False
    world.maps["asleep"] = {"pty": True, "uuid": "u-asleep"}
    monkeypatch.setattr(world, "live_names", lambda: ["ok"])
    with pytest.raises(CctError, match="no live pty-supervised session named asleep"):
        rollout.cmd_rollout(iso.cfg, ["asleep"])


def test_rol_12_an_unknown_commit_is_neither_current_nor_reloaded(iso, monkeypatch, capsys):
    """B7: "unknown" == "unknown" was current; a git timeout reloaded a current face and stopped."""
    asked, git = [], []
    _fleet(
        monkeypatch,
        {
            "a": {"code": "new1234", "code_root": "/slow"},
            "b": {"code": "unknown", "code_root": "/prod"},
            "c": {"code": "new1234", "code_root": "/prod"},
        },
    )
    monkeypatch.setattr(
        version,
        "_commit",
        lambda repo="": git.append(repo) or ("unknown" if repo == "/slow" else "new1234"),
    )
    monkeypatch.setattr(ptyhost, "reload", asked.append)
    assert rollout.cmd_rollout(iso.cfg, ["--apply"]) == 3
    out = capsys.readouterr()
    assert asked == [] and git == ["/slow", "/prod"]  # one git call per checkout
    assert "cannot tell" in out.out and "2 pane(s) of 3 (a, b)" in out.err
    assert not rollout._same_commit("unknown", "unknown")
