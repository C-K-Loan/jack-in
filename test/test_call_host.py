"""etc/calls/cct-call-host: the sound of a call, for one client at a time.

The real service with its fixed places in a temp folder, and shell stand-ins for parec, pacat and
the press helper. Never the call host's folders, sound server, display or app.
"""

import contextlib
import importlib.machinery
import importlib.util
import json
import os
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
import types
from pathlib import Path

import pytest
from conftest import wait_for

ETC = Path(__file__).resolve().parent.parent / "etc" / "calls"
SCRIPT = ETC / "cct-call-host"
SERVICE = "cct-call-host.service"


def _load():
    loader = importlib.machinery.SourceFileLoader("cct_call_host", str(SCRIPT))
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(mod)
    return mod


# the helper's watch: one line of the file `look` for each question; "mute" does not answer
WATCH = """[ "$1" = start ] || exit 0
exec /bin/bash -c 'echo pressed; while read -rN1 _; do read -r w < "{look}"
case "$w" in mute) ;; gone) exit;; *) echo -e "$w";; esac; done'
"""


def _tool(folder, name, body):
    p = folder / name
    p.write_text("#!/bin/sh\n" + body)
    p.chmod(0o755)
    return p


class Client:
    """What the dash's helper does on the socket."""

    def __init__(self, lab):
        self.s = socket.socket(socket.AF_UNIX)
        self.s.settimeout(30)
        self.s.connect(lab.mod.SOCK)

    def _read(self, n):
        out = b""
        while len(out) < n:
            more = self.s.recv(n - len(out))
            if not more:
                raise EOFError
            out += more
        return out

    def record(self):
        kind, size = struct.unpack(">cH", self._read(3))
        return kind, self._read(size)

    def told(self):
        """The next JSON record; the sound before it is skipped."""
        stop, kind = time.monotonic() + 30, b""
        while kind != b"J":
            assert time.monotonic() < stop, "only sound, no word"
            kind, data = self.record()
        return json.loads(data)

    def last(self):
        """The last record of the call: a word, and nothing follows it.

        Read to the end: when a sound tool dies at once, the start press may still be told
        first (start, then end), so the first word is not always the last one.
        """
        kind = out = None
        while True:
            try:
                kind, data = self.record()
            except EOFError:
                break
            if kind == b"J":
                out = json.loads(data)
        self.s.close()
        assert kind == b"J", "the call did not end with a word"
        return out


@pytest.fixture
def lab(tmp_path, monkeypatch):
    mod = _load()
    run, state, tools = tmp_path / "run", tmp_path / "state", tmp_path / "bin"
    for d in (run, state, state / "ask", tools):
        d.mkdir()
    words, mode, look = tmp_path / "pressed", tmp_path / "mode", tmp_path / "look"
    words.touch()
    mode.write_text("ok")
    look.write_text("ok\n")
    _tool(tools, "parec", f'echo "$*" > {tmp_path}/parec.argv\nexec yes\n')
    _tool(tools, "pacat", f'echo "$*" > {tmp_path}/pacat.argv\nexec cat > {tmp_path}/heard\n')
    press = _tool(
        tools,
        "press",
        f'echo "$1" >> {words}\ncase "$(cat {mode})" in'
        ' "$1 refused") echo "no: a test" >&2; exit 1;;'
        ' "$1 silent") exit 1;; "$1 cut") kill -ALRM $$;; "$1 hang") exec sleep 60;; esac\n'
        + WATCH.format(look=look),
    )
    monkeypatch.setenv("PATH", f"{tools}:/usr/bin:/bin")
    for name, value in (
        ("SOCK", str(run / "audio.sock")),
        ("LIVE", str(run / "live")),
        ("OFF", str(state / "ask" / "off")),
        ("PRESS", str(press)),
        ("POLL_S", 0.02),
    ):
        monkeypatch.setattr(mod, name, value)
    out = types.SimpleNamespace(mod=mod, mode=mode, look=look, tmp=tmp_path, tools=tools, host=None)
    out.pressed = lambda: words.read_text().split()
    out.live, out.off = Path(mod.LIVE), Path(mod.OFF)
    out.args = types.SimpleNamespace(mic="the-mic", out="the-out")

    def serve():
        out.host = mod.Host(out.args)
        out.thread = threading.Thread(target=out.host.run)
        out.thread.start()

    def stop():
        out.host.stop = True
        out.thread.join(30)
        assert not out.thread.is_alive()

    def show(answer):  # in one step: the helper must never read a file that is still empty
        new = tmp_path / "look.new"
        new.write_text(answer)
        new.replace(look)

    out.serve, out.stop, out.show = serve, stop, show
    yield out
    if out.host:
        stop()


def test_a_call_from_start_to_end(lab):
    lab.serve()
    c = Client(lab)
    assert c.told() == {"app": "pressed", "limit_s": 3600}
    live = json.loads(lab.live.read_text())
    assert (live["pid"], lab.live.stat().st_mode & 0o777) == (os.getpid(), 0o644)
    assert c.record() == (b"A", b"y\n" * 960)
    c.s.sendall(b"abc")  # half a sample waits for its other half
    c.s.sendall(b"d" + b"ef")
    heard = lab.tmp / "heard"
    wait_for(lambda: heard.exists() and heard.read_bytes() == b"abcdef", timeout=30)
    c.s.shutdown(socket.SHUT_WR)
    assert c.last() == {"end": "hung up"}
    assert (lab.pressed(), lab.live.exists()) == (["start", "end"], False)
    raw = "--format=s16le --rate=48000 --channels=1 --raw --latency-msec=20"
    assert (lab.tmp / "parec.argv").read_text() == f"-d the-out.monitor {raw}\n"
    assert (lab.tmp / "pacat.argv").read_text() == f"-p -d the-mic {raw}\n"


def test_another_user_is_refused(lab, capsys):
    lab.serve()
    lab.host.uid = os.getuid() + 1
    why = f"user {os.getuid()} may not use the call audio"
    assert Client(lab).last() == {"end": why}
    assert lab.pressed() == []
    assert why in capsys.readouterr().err


def test_a_second_client_is_refused_and_the_first_keeps_its_call(lab):
    lab.serve()
    one = Client(lab)
    one.told()
    assert Client(lab).last() == {"end": "another program holds the call audio"}
    assert one.record()[0] == b"A"
    assert lab.pressed() == ["start"]
    one.s.close()
    wait_for(lambda: lab.pressed() == ["start", "end"], timeout=30)
    two = Client(lab)  # the slot is free again
    assert two.told()["app"] == "pressed"
    two.s.close()


def test_a_killed_client_ends_the_call_and_the_app_is_told(lab):
    lab.serve()
    code = (
        "import socket, sys; s = socket.socket(socket.AF_UNIX); s.connect(sys.argv[1]);"
        "s.recv(9); print(1, flush=True); sys.stdin.read()"
    )
    argv = [sys.executable, "-c", code, lab.mod.SOCK]
    with subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as p:
        p.stdout.readline()
        assert json.loads(lab.live.read_text())["pid"] == p.pid
        p.kill()
    wait_for(lambda: lab.pressed() == ["start", "end"] and not lab.live.exists(), timeout=30)


def test_a_client_that_sends_nothing_is_gone(lab, monkeypatch):
    monkeypatch.setattr(lab.mod, "STALL_S", 0.3)
    lab.serve()
    c = Client(lab)
    assert c.told()["app"] == "pressed"
    assert c.last() == {"end": "the dashboard stopped responding"}
    assert lab.pressed() == ["start", "end"]


def test_a_client_that_takes_nothing_is_gone(lab, monkeypatch):
    monkeypatch.setattr(lab.mod, "STALL_S", 0.3)
    lab.serve()
    c = Client(lab)
    done = threading.Event()

    def talk():  # it still sends, but never reads
        while not done.is_set():
            with contextlib.suppress(OSError):
                c.s.send(b"\0\0")
            done.wait(0.02)

    t = threading.Thread(target=talk)
    t.start()
    wait_for(lambda: lab.pressed() == ["start", "end"], timeout=30)
    done.set()
    t.join()
    c.s.close()


def test_sound_nobody_plays_is_dropped(lab):
    _tool(lab.tools, "pacat", "exec sleep 60\n")
    lab.serve()
    c = Client(lab)
    c.told()
    for _ in range(40):
        c.s.sendall(bytes(65536))
        c.record()
    assert len(lab.host.call.mic) <= lab.mod.QUEUE
    assert len(lab.host.call.out) <= lab.mod.QUEUE + 2 * lab.mod.FRAME
    c.s.close()


OFF = {"end": "calls are switched off (cct calls on)"}


def test_the_kill_switch_ends_a_call(lab):
    lab.serve()
    c = Client(lab)
    c.told()
    lab.off.touch()
    assert c.last() == OFF
    assert lab.pressed() == ["start", "end"]


def test_off_stays_off_until_the_file_is_gone(lab):
    lab.off.symlink_to("/nonexistent")  # a dangling link counts too
    lab.serve()
    assert Client(lab).last() == OFF
    lab.stop()
    lab.serve()  # a restart changes nothing
    assert Client(lab).last() == OFF
    assert lab.pressed() == []
    lab.off.unlink()
    c = Client(lab)
    assert c.told()["app"] == "pressed"
    c.s.close()


def test_a_kill_switch_that_cannot_be_read_means_off(lab):
    lab.serve()
    lab.off.parent.rmdir()
    why = "cannot use the kill switch ({}: {}), so calls are off"
    gone = why.format(lab.off.parent, "No such file or directory")
    assert Client(lab).last() == {"end": gone}
    lab.off.parent.touch()
    assert Client(lab).last() == {"end": why.format(lab.off, "Not a directory")}
    assert lab.pressed() == []


def test_a_call_is_on_record_before_the_start_press(lab):
    went = f"[ -e {lab.live} ] || {{ echo no record >&2; exit 1; }}\n"
    _tool(lab.tools, "press", went + WATCH.format(look=lab.look))
    lab.serve()
    c = Client(lab)
    assert c.told()["app"] == "pressed"
    c.s.close()


def test_a_client_that_keeps_knocking_does_not_fill_the_journal(lab, capsys):
    lab.off.touch()
    lab.serve()
    t0 = time.monotonic()
    for _ in range(20):
        assert Client(lab).last() == OFF
    lines = capsys.readouterr().err.count("refused: ")
    assert 1 <= lines <= 1 + int(time.monotonic() - t0)


def test_the_time_limit(lab, monkeypatch):
    monkeypatch.setattr(lab.mod, "LIMIT_S", 0.3)
    lab.serve()
    c = Client(lab)
    assert c.told() == {"app": "pressed", "limit_s": 0.3}
    assert c.last() == {"end": "the 0.0 minute limit"}
    assert lab.pressed() == ["start", "end"]


def test_an_end_press_that_does_not_work_is_said(lab):
    lab.mode.write_text("end refused")
    lab.serve()
    c = Client(lab)
    assert c.told() == {"app": "pressed", "limit_s": 3600}
    c.s.shutdown(socket.SHUT_WR)
    assert c.last() == {"end": "hung up", "app_error": "no: a test"}
    assert lab.pressed() == ["start", "end"]


@pytest.mark.parametrize(
    ("mode", "why", "presses"),
    [  # end is pressed after every refused start: the app may still be in an older voice call
        ("start refused", "no: a test", ["start", "end"]),
        ("start silent", "the press helper gave no reason", ["start", "end"]),
        (
            "start cut",
            "the press helper was cut off (-14) (look at the Claude app)",
            ["start", "end"],
        ),
    ],
)
def test_a_start_that_does_not_work_refuses_the_call(lab, mode, why, presses):
    lab.mode.write_text(mode)
    lab.serve()
    assert Client(lab).last() == {"end": f"the call did not start: {why}"}  # no "app" record
    wait_for(lambda: not lab.live.exists(), timeout=30)
    assert lab.pressed() == presses


def test_the_reason_loses_the_helpers_own_prefix(lab):
    _tool(lab.tools, "press", 'echo "cct-call-press: not pressed: no page" >&2\nexit 1\n')
    lab.serve()
    said = "cct-call-press: not pressed: no page"  # the end press failed too, and is not dropped
    assert Client(lab).last() == {"end": "the call did not start: no page", "app_error": said}


def test_a_hang_up_during_a_start_that_hangs_still_presses_end(lab, monkeypatch):
    monkeypatch.setattr(lab.mod, "PRESS_S", 0.3)
    lab.mode.write_text("start hang")
    lab.serve()
    c = Client(lab)
    wait_for(lab.live.exists, timeout=30)
    c.s.shutdown(socket.SHUT_WR)
    assert c.last() == {"end": "hung up"}
    assert lab.pressed() == ["start", "end"]


@pytest.mark.parametrize(
    ("said", "kept"),
    [
        ("STILL ON: no end button found (none)", False),
        ("STILL ON: `end` was clicked and did not go away", True),
    ],
)
def test_after_a_refused_start_only_a_missing_end_button_is_no_news(lab, capsys, said, kept):
    _tool(lab.tools, "press", f"echo 'cct-call-press: not pressed: {said}' >&2\nexit 1\n")
    lab.serve()
    assert ("app_error" in Client(lab).last()) is kept
    wait_for(lambda: not lab.live.exists(), timeout=30)
    lab.stop()
    lab.host = None
    assert (f"app_error': 'cct-call-press: not pressed: {said}" in capsys.readouterr().err) is kept


def test_the_kill_switch_stops_the_sound_before_the_end_press(lab, monkeypatch):
    real, seen = lab.mod.press, []

    def press(word):
        if word == "end":  # are the sound tools already gone?
            seen.extend(tool.poll() is not None for tool in lab.host.call.tools.values())
        return real(word)

    monkeypatch.setattr(lab.mod, "press", press)
    lab.mode.write_text("end refused")  # and it holds whatever the app's button does
    lab.serve()
    c = Client(lab)
    assert c.told()["app"] == "pressed"
    lab.off.touch()
    assert c.last() == {**OFF, "app_error": "no: a test"}
    assert seen == [True, True]


def test_a_helper_that_is_there_but_cannot_run_refuses_the_call(lab):
    Path(lab.mod.PRESS).chmod(0o644)
    lab.serve()
    cannot = "the press helper cannot run: Permission denied"  # nor can the end press
    why = f"the call did not start: {cannot}"
    assert Client(lab).last() == {"end": why, "app_error": cannot}
    assert lab.pressed() == []


def test_no_press_helper_and_no_sound_tools(lab):
    os.unlink(lab.mod.PRESS)
    lab.serve()
    none = "the press helper is not installed"  # nothing can tell which chat would hear the call
    assert Client(lab).last() == {"end": f"the call did not start: {none}", "app_error": none}
    (lab.tools / "pacat").unlink()
    os.environ["PATH"] = str(lab.tools)
    why = "cannot start the call sound: pacat: No such file or directory"
    assert Client(lab).last() == {"end": why}
    assert not lab.live.exists()


def test_a_pipe_that_keeps_its_size_does_not_stop_a_call(lab, monkeypatch):
    asked = []

    def refuse(_fd, op, _size):  # a user with many pipes, as on a busy host
        asked.append(op)
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(lab.mod.fcntl, "fcntl", refuse)
    lab.serve()
    c = Client(lab)
    assert c.told()["app"] == "pressed"
    assert asked == [lab.mod.F_SETPIPE_SZ]
    c.s.close()


def test_a_sound_tool_that_dies_ends_the_call(lab):
    _tool(lab.tools, "pacat", "exit 1\n")
    lab.serve()
    assert Client(lab).last() == {"end": "the call sound stopped (pacat ended)"}
    assert lab.pressed() == ["start", "end"]


def test_a_client_that_left_before_its_turn_starts_nothing(lab):
    lab.host = lab.mod.Host(lab.args)
    Client(lab).s.close()
    lab.host.admit()
    assert (lab.host.call, lab.pressed()) == (None, [])
    lab.host.admit()  # nobody knocks
    lab.thread = threading.Thread(target=lab.host.run)
    lab.thread.start()


def test_a_broken_connection_ends_the_call(lab):
    lab.host = lab.mod.Host(lab.args)
    c = Client(lab)
    lab.host.admit()
    call = lab.host.call

    class Broken:
        def recv(self, _n):
            raise ConnectionResetError(104, "Connection reset by peer")

    real, call.conn = call.conn, Broken()
    assert call.step([call.conn], []) == "the connection broke (Connection reset by peer)"
    call.conn = real
    real.setblocking(False)
    assert call.step([real], []) is None  # a wake-up with nothing to read
    c.s.close()
    lab.thread = threading.Thread(target=lab.host.run)
    lab.thread.start()


def test_after_a_crash_in_a_call_the_app_is_told_and_only_one_runs(lab):
    lab.live.write_text("{}")
    Path(lab.mod.SOCK).touch()  # the dead instance's socket
    lab.serve()
    assert (lab.pressed(), lab.live.exists()) == (["end"], False)
    with pytest.raises(SystemExit, match="another one already listens"):
        lab.mod.Host(lab.args)


def test_the_service_stops_on_sigterm_and_ends_the_call(lab):
    got = []

    def client():
        c = Client(lab)
        got.append(c.told())
        os.kill(os.getpid(), signal.SIGTERM)
        got.append(c.last())

    old = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT)}
    t = threading.Thread(target=lambda: (wait_for(Path(lab.mod.SOCK).exists, timeout=30), client()))
    t.start()
    try:
        assert lab.mod.main([]) == 0
    finally:
        for s, h in old.items():
            signal.signal(s, h)
    t.join(30)
    assert got == [{"app": "pressed", "limit_s": 3600}, {"end": "the service stopped"}]
    assert lab.pressed() == ["start", "end"]
    assert not Path(lab.mod.SOCK).exists()


def test_the_installed_files_agree_on_the_places():
    from plugins.calls import switch, toolsock

    mod = _load()
    dash = (ETC.parent.parent / "plugins" / "calls" / "dash.py").read_text()
    assert f'HOST_SOCK = "{mod.SOCK}"' in dash
    assert f'HOST_LIVE = "{mod.LIVE}"' in dash
    assert (switch.OFF, switch.LIVE, toolsock.OFF) == (mod.OFF, mod.LIVE, mod.OFF)
    folders = {}
    for ln in (ETC / "cct-call.tmpfiles.conf").read_text().splitlines():
        if not ln.startswith("#"):
            kind, path, perm, user, group, _age = ln.split()
            assert (kind, perm, user) == ("d", "0755", group)
            folders[path] = user
    ours = [os.path.dirname(p) for p in (mod.SOCK, toolsock.SOCK, mod.OFF)]
    # the parents and smoke/ stay root's: else any agent could put a smoke/ of its own there
    roots = ["/run/cct-call", "/var/lib/cct-call", "/run/cct-call/smoke"]
    assert folders == {**dict.fromkeys(ours, "@CALL_USER@"), **dict.fromkeys(roots, "root")}
    unit = (ETC / SERVICE).read_text().splitlines()
    assert "ExecStart=/usr/local/libexec/cct-call-host" in unit
    assert "ConditionUser=@CALL_USER@" in unit
    assert "KillMode=mixed" in unit
    stop = next(int(ln.split("=")[1]) for ln in unit if ln.startswith("TimeoutStopSec="))
    assert stop > 2 * mod.PRESS_S  # a start and an end press fit in
    assert SCRIPT.read_text().startswith("#!/usr/bin/python3 -I\n")
    assert os.access(SCRIPT, os.X_OK)


# ---- the call goes on only while the app shows the chat it began in
AGAIN = ". Call again for a new chat"
CLICKED = "somebody clicked or typed in the Claude app"


def everything(c):
    """All records until the end -> the words, and how many pieces of sound came after `held`."""
    words, late = [], 0
    while True:
        try:
            kind, data = c.record()
        except EOFError:
            c.s.close()
            return words, late
        if kind == b"J":
            words.append(json.loads(data))
        else:
            late += any("held" in w for w in words)


@pytest.mark.parametrize(
    ("look", "why"),
    [
        ("input", CLICKED),
        ("title", "the title of the Claude app changed"),
        ("window", "the window of the Claude app changed"),
        ("mute", "the check of the app's screen gave no answer"),
        ("gone", "the check of the app's screen stopped"),
        ("Taxes — Claude", "the check of the app's screen gave a wrong answer"),
        ("ok\\nok", "the check of the app's screen gave a wrong answer"),  # one nobody asked for
    ],
)
def test_a_look_that_is_not_ok_holds_the_call(lab, monkeypatch, capsys, look, why):
    """The caller is muted: it sends nothing, and the hold comes all the same."""
    if look != "mute":  # a slow machine is not "no answer": only `mute` is about the clock
        monkeypatch.setattr(lab.mod, "ANSWER_S", float("inf"))
    lab.mode.write_text("end refused")
    lab.serve()
    c = Client(lab)
    assert c.told() == {"app": "pressed", "limit_s": 3600}
    lab.show(look + "\n")
    end = {"end": f"held: {why}{AGAIN}", "app_error": "no: a test"}
    assert everything(c) == ([{"held": why + AGAIN}, end], 0)
    assert lab.pressed() == ["start", "end"]
    lab.stop()
    lab.host = None
    assert "Taxes" not in capsys.readouterr().err


def test_the_client_hears_of_the_hold_before_the_end_press(lab, monkeypatch):
    real, seen, go = lab.mod.press, [], threading.Event()

    def press(word):
        if word == "end":
            call = lab.host.call
            seen.extend(p.poll() is not None for p in (*call.tools.values(), call.start))
            seen.append(go.wait(10))  # False: nobody was told while the press lasted
        return real(word)

    monkeypatch.setattr(lab.mod, "press", press)
    lab.serve()
    c = Client(lab)
    c.told()
    lab.show("input\n")
    assert c.told() == {"held": CLICKED + AGAIN}  # the end press waits for this test
    wait_for(lambda: len(seen) >= 3, timeout=30)
    go.set()
    assert c.last() == {"end": f"held: {CLICKED}{AGAIN}"}
    assert seen == [True, True, True, True]


def test_no_sound_goes_either_way_before_the_start_press_is_done(lab):
    go = lab.tmp / "go"
    wait = f"while [ $1 = start ] && [ ! -e {go} ]; do sleep 0.02; done\n"
    _tool(lab.tools, "press", wait + WATCH.format(look=lab.look))
    lab.serve()
    c = Client(lab)
    c.s.sendall(b"early!")
    wait_for(lambda: lab.host.call and lab.host.call.heard > lab.host.call.t0, timeout=30)
    call = lab.host.call
    assert (call.out, call.mic, call.new_mic) == (b"", b"", b"")
    go.touch()
    assert c.record()[0] == b"J"  # nothing came before it
    c.s.sendall(b"late")
    heard = lab.tmp / "heard"
    wait_for(lambda: heard.exists() and heard.read_bytes(), timeout=30)
    assert heard.read_bytes() == b"late"
    c.s.close()


@pytest.fixture
def call(lab):
    """A Call that this test moves by hand: the helper's two pipes are this test's."""
    ours, theirs = socket.socketpair()
    asks, answers = os.pipe(), os.pipe()
    c = lab.mod.Call(theirs, lab.args)
    c.silence()
    c.start.kill()
    c.start.communicate()
    c.start = types.SimpleNamespace(stdin=os.fdopen(asks[1], "w"), stdout=os.fdopen(answers[0]))
    c.starting, pipes = False, c.start
    out = types.SimpleNamespace(call=c, ours=ours, asked=asks[0], answer=answers[1], mod=lab.mod)
    os.set_blocking(asks[0], False)
    yield out
    for f in (pipes.stdin, pipes.stdout, ours, theirs):
        f.close()
    for fd in (asks[0], answers[1]):
        os.close(fd)


def say(call, words):
    os.write(call.answer, words)
    return call.call.answered()


def test_sound_moves_on_only_after_an_ok_asked_after_it_came(call):
    c, frame = call.call, call.mod.FRAME
    c.new_mic += b"one."
    c.new_tap += b"1" * frame + b"half"
    assert c.ask(10.0) is None
    c.new_mic += b"two."  # after the question
    c.new_tap += b"2" * (frame - 4)
    assert c.ask(10.5) is None  # one question at a time
    assert os.read(call.asked, 9) == b"?"
    assert (c.mic, c.out) == (b"", b"")
    assert say(call, b"o") is None  # half an answer lets nothing through
    assert (c.mic, c.out) == (b"", b"")
    assert say(call, b"k\n") is None
    assert (c.mic, c.new_mic) == (b"one.", b"two.")
    assert c.out == struct.pack(">cH", b"A", frame) + b"1" * frame
    assert c.new_tap == b"half" + b"2" * (frame - 4)
    assert say(call, b"ok\n") == "odd"  # nobody asked


def test_how_often_it_asks_and_how_long_it_waits(call):
    c = call.call
    asked = []
    for now, sound in ((10.0, b""), (10.09, b""), (10.11, b""), (10.12, b"ab"), (10.14, b"ab")):
        c.new_mic[:] = sound
        assert c.ask(now) is None
        if c.asked:
            asked.append(now)
            assert say(call, b"ok\n") is None
    assert asked == [10.0, 10.11, 10.14]  # each 100 ms in silence, else each 20 ms
    assert c.ask(20.0) is None
    assert (c.ask(21.0), c.ask(21.01)) == (None, "silent")


def test_a_helper_that_is_gone_cannot_be_asked(call):
    call.call.start.stdin.close()
    r, w = os.pipe()
    os.close(r)
    call.call.start.stdin = os.fdopen(w, "w")
    assert call.call.ask(10.0) == "ended"


def test_what_waits_for_an_ok_is_bounded_and_stays_whole(call):
    c, m = call.call, call.mod
    r, w = os.pipe()
    c.src = types.SimpleNamespace(fileno=lambda: r)
    try:
        for i in range(14):
            os.write(w, bytes([i]) * m.FRAME)
            c.listen()
        assert c.new_tap == b"".join(bytes([i]) * m.FRAME for i in range(10))
        c.starting = True
        os.write(w, b"odd")
        c.listen()
        assert len(c.new_tap) == 1  # the other half of this sample is still to come
    finally:
        os.close(r)
        os.close(w)


def test_a_full_way_out_drops_the_apps_sound(call):
    c, m = call.call, call.mod
    c.new_tap += bytes(3 * m.FRAME)
    c.ask(10.0)
    c.out += bytes(m.QUEUE - 1)
    assert say(call, b"ok\n") is None
    assert (len(c.out), c.new_tap) == (m.QUEUE - 1 + 3 + m.FRAME, b"")


@pytest.mark.parametrize("cut", [0, 1, 7, 8, 13])
def test_a_hold_ends_the_record_that_is_half_sent_and_drops_the_rest(call, cut):
    c = call.call
    c.start = OSError()  # nothing to stop
    call.mod.PRESS = "/nonexistent/press"
    for text in (b"first", b"later", b"sound"):
        c.record(b"A", text)
    whole = bytes(c.out)
    c.sent(cut)
    call.ours.sendall(b"")
    c.held = "input"
    c.finish("held: x")
    got, out = b"", []
    while more := call.ours.recv(65536):
        got += more
    got = whole[:cut] + got
    while got:
        kind, size = struct.unpack(">cH", got[:3])
        out.append((kind, got[3 : 3 + size]))
        got = got[3 + size :]
    sound = [d for k, d in out if k == b"A"]
    assert sound == [b"first", b"later"][: -(-cut // 8)]
    assert [next(iter(json.loads(d))) for k, d in out if k == b"J"] == ["held", "end"]


def test_a_client_that_does_not_take_the_hold_gets_no_half_records(call):
    c = call.call
    c.start = OSError()
    call.mod.PRESS = "/nonexistent/press"
    call.ours.close()
    c.held = "input"
    c.finish("held: x")
    assert (c.conn.fileno(), c.out) == (-1, b"")


@pytest.mark.parametrize(
    ("body", "why"),
    [
        ("exit 0\n", "the press helper is not the one this service needs"),  # the one before
        # one write, so the host reads "pressed" and the unasked "ok" together, also under load
        ("printf 'pressed\\nok\\n'; cat >/dev/null\n", "the press helper is not the one this"),
        ("printf pre; exit 1\n", "the press helper gave no reason"),
    ],
)
def test_a_helper_that_does_not_stay_to_watch_refuses_the_call(lab, body, why):
    _tool(lab.tools, "press", f"[ $1 = end ] && exit 0\n{body}")
    lab.serve()
    assert Client(lab).last()["end"].startswith(f"the call did not start: {why}")


def test_a_start_press_that_never_ends_is_cut_off(lab, monkeypatch):
    monkeypatch.setattr(lab.mod, "PRESS_S", 0.3)
    lab.mode.write_text("start hang")
    lab.serve()
    why = "the call did not start: the press helper was cut off (-9) (look at the Claude app)"
    assert Client(lab).last() == {"end": why}
    assert lab.pressed() == ["start", "end"]
