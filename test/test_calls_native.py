"""plugins/calls/native.py behind the tool socket: a call acts as a native cct agent.

`cct` is a stand-in script that writes down how it was started. Shell commands are real, in a
throwaway home. Nothing here reaches a real cct, a session or an engine.
"""

import contextlib
import dataclasses
import json
import os
import socket
import subprocess
import threading
import time
import types
from pathlib import Path

import pytest
from conftest import wait_for

from cct import callerenv, errors, modelswitch
from cct.config import Config
from plugins.calls import native, toolsock

FAKE = """#!/usr/bin/python3 -I
import json, os, sys
with open(os.environ["FAKE_LOG"], "a") as f:
    env = {k: v for k, v in os.environ.items() if k.startswith(("CCT", "TMUX", "AI_", "INVOC"))}
    row = {"argv": sys.argv[1:], "cwd": os.getcwd(), "env": env, "stdin": sys.stdin.read()}
    f.write(json.dumps(row) + "\\n")
print("the output")
sys.exit(int(os.environ["FAKE_RC"]))
"""


CALLER = "ring-master"  # not the default: the dash passes the name


class Lab:
    def __init__(self, tmp_path):
        self.path = str(tmp_path / "tools.sock")
        self.seen = tmp_path / "seen"
        self.rows, self.over, self.writable = [], False, True
        self.registered, self.during = {"agent": CALLER}, None
        self.notes, self.noted = [], True
        self.server = self.new(os.getuid())
        assert self.server.open() is None

    def new(self, uid):
        server = toolsock.ToolServer(
            uid, self.run, lambda: self.over, self.log, native.Native(str(self.seen.parent), CALLER)
        )
        server.path = self.path
        return server

    def run(self, argv, _seconds):
        if argv[2] in ("order", "order_end"):
            self.notes.append((argv[2], json.loads(argv[3])))
            return subprocess.CompletedProcess(argv, 0, json.dumps({"noted": self.noted}), "")
        assert argv == ["calls", "tool", "agent_status", json.dumps({"name": CALLER})]
        if self.during:
            self.during()
        return subprocess.CompletedProcess(argv, 0, json.dumps(self.registered), "")

    def log(self, **row):
        self.rows.append(row)
        return self.writable

    def send(self, tool, args):
        s = socket.socket(socket.AF_UNIX)
        s.settimeout(60)
        s.connect(self.path)
        asked = {"tool": tool, "args": args, "code": self.server.code}
        s.sendall(json.dumps(asked).encode() + b"\n")
        return s

    def ask(self, tool, **args):
        line = b""
        refused = contextlib.suppress(ConnectionError)
        with refused, self.send(tool, args) as s, s.makefile("rb") as f:
            line = f.readline()
        return json.loads(line) if line else None

    def started(self):
        return [json.loads(x) for x in self.seen.read_text().splitlines()] if self.ran() else []

    def ran(self):
        return self.seen.exists()


@pytest.fixture
def lab(tmp_path, monkeypatch):
    fake = tmp_path / "bin" / "cct"
    fake.parent.mkdir()
    fake.write_text(FAKE)
    fake.chmod(0o755)
    env = {"HOME": str(tmp_path), "PATH": f"{fake.parent}:/usr/bin:/bin", "FAKE_RC": "0"}
    env |= {"FAKE_LOG": str(tmp_path / "seen"), "CCT_DIR": str(tmp_path / "cct")}
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    # both are of the whole dash: each test has its own
    monkeypatch.setattr(native, "_ROUTED", {})
    monkeypatch.setattr(toolsock, "_PLACES", threading.BoundedSemaphore(toolsock.AT_ONCE))
    lab = Lab(tmp_path)
    yield lab
    lab.server.close()


def _alive(pid):
    try:
        return Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[0] != "Z"
    except OSError:
        return False


# ---- cct
def test_cct_gets_its_words_as_they_are_with_no_shell(lab, tmp_path, monkeypatch):
    dash = {"TMUX": "x", "TMUX_PANE": "%1", "CCT_DASH_PORT": "1", "CCT_VIA": "dash"}
    dash |= {"CCT_SEND_ORIGIN": "alex", "CCT_SEND_DEVICE": "phone", "INVOCATION_ID": "1"}
    for key, value in {**dash, "CCT_ROUTED": "1"}.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("TMUX_TMPDIR", raising=False)  # kept on purpose: not the runner's to decide
    words = ["send", "web-master", "$(touch pwned); `id` | cat > x && 'y'"]
    got = lab.ask("cct", args=words)
    assert got == {"exit_code": 0, "output": "the output\n"}
    (row,) = lab.started()
    assert (row["argv"], row["cwd"], row["stdin"]) == (words, str(tmp_path), "")
    want = {"CCT_SEND_ORIGIN": "ring-master", "AI_AGENT": "cct-call"}
    assert row["env"] == {**want, "CCT_DIR": str(tmp_path / "cct")}
    assert not (tmp_path / "pwned").exists()


def test_the_log_has_the_command_before_and_after_and_never_the_output(lab):
    lab.ask("cct", args=["peek", "a b"])
    lab.ask("shell", command="echo hidden-$((40+2)); exit 3")
    first, second, third, fourth = lab.rows
    assert first == {"ev": "tool", "tool": "cct", "cmd": "cct peek 'a b'", "result": "started"}
    assert second.pop("secs") >= 0
    done = {"ev": "tool", "tool": "cct", "cmd": "cct peek 'a b'", "result": "ok"}
    assert second == {**done, "rc": 0, "bytes": 11}
    assert third["result"] == "started"
    assert (fourth["cmd"], fourth["rc"]) == ("echo hidden-$((40+2)); exit 3", 3)
    assert fourth["bytes"] == len("hidden-42\n")
    assert "hidden-42" not in json.dumps(lab.rows)


def test_the_call_is_the_call_master_and_never_the_human(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    for key in callerenv.EXACT_MARKERS:  # the tests may run under an agent themselves
        monkeypatch.delenv(key, raising=False)
    cfg = Config.from_env({"HOME": str(tmp_path), "CCT_DIR": str(tmp_path / "cct")})
    cfg = dataclasses.replace(cfg, env=native.environment(CALLER))
    why, _proof, evidence = modelswitch._human_gate(cfg, None)
    assert (bool(why), evidence["verdict"]) == (True, "agent-marker")


def test_a_reading_verb_gets_less_time_than_a_send():
    assert native.plan("cct", {"args": ["ls"]}) == (["cct", "ls"], native.QUICK_S)
    assert native.plan("cct", {"args": ["send", "a", "b"]})[1] == native.ACT_S
    assert native.ACT_S > 150  # `cct send` ends itself after that


def test_a_command_that_cannot_start_says_why(lab, monkeypatch):
    monkeypatch.setenv("PATH", "/nonexistent")
    got = lab.ask("cct", args=["ls"])
    want = "cannot be started: No such file or directory"
    assert (got["error"], got["exit_code"], lab.rows[-1]["result"]) == (want, 127, want)


# ---- route_to
def test_a_request_is_routed_once(lab, monkeypatch):
    got = lab.ask("route_to", agent=" web-master ", text="--file /etc/passwd")
    assert got == {
        "exit_code": 0,
        "output": "the output\n",
        "to": "web-master",
        "result": "delivered",
    }
    sent = ["send", "--", "web-master", "--file /etc/passwd"]
    assert [r["argv"] for r in lab.started()] == [sent]
    again = lab.ask("route_to", agent="web-master", text="--file /etc/passwd")
    assert again == {"to": "web-master", "result": native.REPEATED}
    assert len(lab.started()) == 1
    lab.ask("route_to", agent="disk-master", text="--file /etc/passwd")
    monkeypatch.setattr(native, "ROUTED_S", 0)
    lab.ask("route_to", agent="web-master", text="--file /etc/passwd")
    assert len(lab.started()) == 3


@pytest.mark.parametrize(
    ("code", "said", "sends"),
    [(5, "delivered, not confirmed: do not send it again", 1)]
    + [(c, "not delivered", 2) for c in (2, 4, 11, 127)]
    + [(c, native.NOT_CONFIRMED, 1) for c in (1, 3, 6, 77)],
)
def test_only_an_undelivered_request_may_be_sent_again(lab, monkeypatch, code, said, sends):
    monkeypatch.setenv("FAKE_RC", str(code))
    assert lab.ask("route_to", agent="a", text="b")["result"] == said
    lab.ask("route_to", agent="a", text="b")
    assert len(lab.started()) == sends


def _ended(lab, seconds=30):
    """The notes, once no command runs any more: the second one is written after the answer."""
    stop, names = time.monotonic() + seconds, ("call-command", "call-send")
    _ = [t.join(max(0, stop - time.monotonic())) for t in threading.enumerate() if t.name in names]
    return lab.notes


def test_an_order_is_noted_twice_and_without_its_words(lab, monkeypatch):
    monkeypatch.setenv("FAKE_RC", "5")
    assert "order_noted" not in lab.ask("route_to", agent=" web-master ", text="secret words")
    (first, begun), (second, ended) = _ended(lab)
    assert (first, second) == ("order", "order_end")
    assert (
        begun == {"id": begun["id"], "agent": "web-master", "call": ""} and len(begun["id"]) == 16
    )
    assert ended == {"id": begun["id"], "rc": 5}
    lab.ask("route_to", agent="web-master", text="secret words")  # held back: no order
    lab.ask("cct", args=["ls"])
    assert len(_ended(lab)) == 2
    monkeypatch.setattr(native, "execute", lambda *_a: (None, b"", 0, "stopped after 200 seconds"))
    lab.ask("route_to", agent="web-master", text="more")
    assert _ended(lab)[-1][1]["rc"] is None


def test_an_order_that_cannot_be_noted_goes_out_and_says_so(lab):
    lab.noted = False
    got = lab.ask("route_to", agent="a", text="b")
    assert (got["result"], got["order_noted"]) == ("delivered", False)
    assert [kind for kind, _ in _ended(lab)] == ["order"]


STOPPED = "stopped: the call is over"


class Slow:
    """A send that runs until the test lets it end, or until it is told to stop."""

    def __init__(self, lab, monkeypatch, code=0):
        self.go, self.code, self.running = threading.Event(), code, 0
        monkeypatch.setattr(native, "execute", self.execute)
        monkeypatch.setattr(toolsock, "ROUTE_S", 0.1)
        lab.halted = False
        lab.server.halted = lambda: lab.halted

    def execute(self, _argv, _seconds, _cwd, over, _env):
        if over():
            return None, b"", 0, "not started: the call is over"
        self.running += 1
        while not (self.go.wait(0.01) or over()):
            pass
        self.running -= 1
        return (self.code, b"", 0, "") if self.go.is_set() else (None, b"", 0, STOPPED)


def test_a_slow_send_goes_on_after_the_answer(lab, monkeypatch):
    slow = Slow(lab, monkeypatch)
    got = lab.ask("route_to", agent=" web-master ", text="hi")
    order = lab.notes[0][1]["id"]
    assert got == {"to": "web-master", "result": toolsock.ON_ITS_WAY, "order": order}
    assert [r["result"] for r in lab.rows] == ["started"]  # nothing says ok yet
    assert "not sent again" in lab.ask("route_to", agent="web-master", text="hi")["result"]
    slow.go.set()
    assert _ended(lab)[-1] == ("order_end", {"id": order, "rc": 0})
    assert (lab.rows[-1]["result"], lab.rows[-1]["rc"], lab.server.late) == ("ok", 0, [])


def test_an_order_is_on_its_way_only_when_it_is_known_to_be_noted(lab, monkeypatch):
    slow, lab.noted = Slow(lab, monkeypatch, code=3), False
    monkeypatch.setattr(toolsock, "RUN_S", 0.4)
    begun = time.monotonic()
    got = lab.ask("route_to", agent="a", text="b")
    assert got == {"to": "a", "result": native.NOT_CONFIRMED, "order_noted": False}
    assert time.monotonic() - begun >= 0.4 and slow.running == 1
    slow.go.set()
    assert [kind for kind, _ in _ended(lab)] == ["order"]
    assert lab.server.late == []  # nobody could say how it ended
    assert toolsock.NOT_CONFIRMED == native.NOT_CONFIRMED


def test_a_hang_up_lets_a_send_end_and_a_hold_or_the_switch_stops_it(lab, monkeypatch):
    slow = Slow(lab, monkeypatch)
    for text in ("one", "two", "three"):
        lab.ask("route_to", agent="a", text=text)
    lab.over = True
    lab.server.close()
    time.sleep(0.1)
    assert slow.running == 3
    slow.go.set()
    assert [n["rc"] for kind, n in _ended(lab) if kind == "order_end"] == [0, 0, 0]
    assert [r["result"] for r in lab.rows[-3:]] == ["ok"] * 3
    # nothing starts once the call is over
    assert lab.server.free.acquire(blocking=False)
    lab.server._route(socket.socketpair()[0], {"agent": "a", "text": "late"}, "")
    assert lab.rows[-1]["result"] == "not started: the call is over"


@pytest.mark.parametrize("hung_up", [False, True])
def test_a_held_call_and_calls_off_stop_a_send_at_once(lab, monkeypatch, hung_up):
    slow = Slow(lab, monkeypatch)
    lab.ask("route_to", agent="a", text="b")
    if hung_up:
        lab.over = True
        lab.server.close()
    assert slow.running == 1
    lab.halted = True
    assert _ended(lab, 8)[-1] == ("order_end", {"id": lab.notes[0][1]["id"], "rc": None})
    assert lab.rows[-1]["result"] == "stopped: the call is over"
    assert len(lab.server.late) == 1


def test_another_dash_on_the_socket_stops_a_send(lab, monkeypatch):
    Slow(lab, monkeypatch)
    lab.ask("route_to", agent="a", text="b")
    os.unlink(lab.path)
    assert _ended(lab, 8)[-1] == ("order_end", {"id": lab.notes[0][1]["id"], "rc": None})


def test_a_caller_that_is_not_registered_orders_nothing(lab):
    lab.registered = {"error": "no agent of that name"}
    assert lab.ask("route_to", agent="a", text="b") == lab.registered
    assert (_ended(lab), lab.ran(), lab.rows[-1]["result"]) == ([], False, "no agent of that name")


def test_the_next_call_does_not_send_the_same_words_beside_the_first(lab, monkeypatch):
    slow = Slow(lab, monkeypatch)
    lab.ask("route_to", agent="a", text="b")
    lab.server.close()
    lab.server = lab.new(os.getuid())
    assert lab.server.open() is None
    assert lab.ask("route_to", agent="a", text="b")["result"] == native.REPEATED
    # another caller, or another master behind the same name, is someone else
    for who in ((CALLER, "m-2"), ("other", "")):
        assert not native.Native("/", *who)._repeat(("a", "b"))
    slow.go.set()
    _ended(lab)


def test_the_sends_that_run_on_keep_their_places_in_the_next_call(lab, monkeypatch):
    slow = Slow(lab, monkeypatch)
    for n in range(toolsock.AT_ONCE):
        lab.ask("route_to", agent="a", text=f"{n}")
    lab.server.close()
    lab.server = lab.new(os.getuid())
    assert lab.server.open() is None
    busy = f"{toolsock.AT_ONCE} commands still run, wait for one of them"
    assert lab.ask("route_to", agent="a", text="more") == {"error": busy}
    slow.go.set()
    _ended(lab)
    assert lab.ask("route_to", agent="a", text="more")["result"] == "delivered"


def _places():
    """How many of the dash's places are free now."""
    free = 0
    while toolsock._PLACES.acquire(blocking=False):
        free += 1
    for _ in range(free):
        toolsock._PLACES.release()
    return free


def _breaks(*_a, **_k):
    raise RuntimeError("can't start new thread")


@pytest.mark.parametrize("what", ["dup", "log", "thread"])
def test_a_command_that_cannot_start_gives_its_place_back(lab, monkeypatch, capsys, what):
    ours, app = socket.socketpair()
    conn = types.SimpleNamespace(
        dup=_breaks if what == "dup" else ours.dup, settimeout=ours.settimeout, sendall=ours.sendall
    )
    log, rows = lab.server.log, []
    if what == "log":
        lab.server.log = lambda **row: _breaks() if row["result"] == "started" else rows.append(row)
    with monkeypatch.context() as m:
        if what == "thread":
            m.setattr(toolsock.threading.Thread, "start", _breaks)
        for _ in range(toolsock.AT_ONCE + 1):
            lab.server._start(conn, "cct", {"args": ["ls"]})
    lab.server.log = log
    with app, app.makefile() as f, ours:
        said = [json.loads(f.readline()) for _ in range(toolsock.AT_ONCE + 1)]
    assert said == [{"error": "the command cannot be started now, nothing runs"}] * len(said)
    assert "did not start: RuntimeError" in capsys.readouterr().err
    assert _places() == toolsock.AT_ONCE and not lab.ran()


def test_a_send_without_a_thread_says_so_and_gives_its_place_back(lab, monkeypatch):
    monkeypatch.setattr(toolsock._Sent, "_send", None)
    start = threading.Thread.start
    refuse = lambda t: _breaks() if t.name == "call-send" else start(t)  # noqa: E731
    monkeypatch.setattr(toolsock.threading.Thread, "start", refuse)
    got = lab.ask("route_to", agent="a", text="b")
    assert got == {"error": "the send cannot be started now, nothing was sent"}
    _ended(lab)
    assert (_places(), lab.notes) == (toolsock.AT_ONCE, [])


def test_a_broken_answer_keeps_the_place_until_the_send_has_ended(lab, monkeypatch, capsys):
    slow, tried = Slow(lab, monkeypatch), []

    def broken(_conn, answer):
        tried.append(answer)
        raise ValueError("words of an agent")

    monkeypatch.setattr(lab.server, "_reply", broken)
    lab.send("route_to", {"agent": "a", "text": "b"}).close()
    assert wait_for(lambda: tried)
    assert (_places(), slow.running) == (toolsock.AT_ONCE - 1, 1)
    slow.go.set()
    assert _ended(lab)[-1][1]["rc"] == 0  # the order has its end all the same
    assert _places() == toolsock.AT_ONCE
    err = capsys.readouterr().err
    assert "dropped: ValueError" in err and "words of an agent" not in err


def test_a_failed_order_is_told_until_the_app_has_heard_it(lab, monkeypatch):
    slow = Slow(lab, monkeypatch, code=2)
    order = lab.ask("route_to", agent="a", text="b")["order"]
    slow.go.set()
    _ended(lab)
    asked, said = [], {"n": 1}

    def run(argv, _seconds):
        asked.append(argv)
        return subprocess.CompletedProcess(argv, 0, json.dumps(said), "")

    lab.server.run = run
    assert lab.ask("needs_human") == {"n": 1}  # cct had no room for it
    assert asked[-1] == ["calls", "tool", "--ended", order, "needs_human", "{}"]
    said["orders_ended"] = [{"order": order, "to": "a", "status": "not sent"}]
    with monkeypatch.context() as m:
        m.setattr(lab.server, "_reply", lambda *_a: False)  # the answer did not go out
        lab.server._read_tool(None, "needs_human", {})
    assert lab.server.late == [order]
    late = lab.server.late
    assert lab.ask("needs_human") == said
    assert wait_for(lambda: late == [])  # the app has its answer a moment before
    assert lab.server.late is late  # the same list: a send that ends meanwhile is in it
    lab.ask("needs_human")
    assert "--ended" not in asked[-1]


def test_a_send_that_was_stopped_may_have_arrived(lab, monkeypatch):
    monkeypatch.setattr(native, "execute", lambda *_a: (-9, b"", 0, ""))
    assert lab.ask("route_to", agent="a", text="killed")["result"] == native.NOT_CONFIRMED
    monkeypatch.setattr(native, "execute", lambda *_a: (None, b"", 0, "stopped after 200 seconds"))
    got = lab.ask("route_to", agent="a", text="b")
    assert (got["result"], got["error"]) == (native.NOT_CONFIRMED, "stopped after 200 seconds")
    assert "not sent again" in lab.ask("route_to", agent="a", text="b")["result"]


def test_the_send_codes_are_ccts():
    codes = (errors.EXIT_OK, errors.EXIT_UNCONFIRMED, errors.EXIT_HELD, errors.EXIT_QUEUED)
    assert tuple(native.SENT) == codes
    never = {errors.EXIT_BLOCKED, errors.EXIT_NEEDS_LOGIN, errors.EXIT_PROFILE, 127}
    assert never == native.NOT_SENT and not never & set(codes)


# ---- shell
def test_shell_runs_a_command_line_in_the_projects_folder(lab, tmp_path):
    got = lab.ask("shell", command="echo out | tr a-z A-Z; echo err >&2; pwd; exit 4")
    assert (got["exit_code"], got["output"]) == (4, f"OUT\nerr\n{tmp_path}\n")
    assert native.Native(str(tmp_path / "missing"), CALLER).cwd == str(tmp_path)  # then: the home


def test_a_long_output_keeps_its_end(lab, monkeypatch):
    monkeypatch.setattr(native, "OUT_MAX", 10)
    got = lab.ask("shell", command="printf '%0100d' 7; printf '\\377END'")
    assert got["output"] == "000007\ufffdEND"[-10:]
    assert got["truncated"] == "only the last 10 of 104 bytes are here"
    assert lab.rows[-1]["bytes"] == 104


def test_a_command_that_takes_too_long_is_ended_with_its_children(lab, tmp_path):
    command = "trap '' TERM; (trap '' TERM; echo $BASHPID > child; sleep 300) & echo begun; wait"
    begun = time.monotonic()
    got = lab.ask("shell", command=command, timeout_s=1)
    assert time.monotonic() - begun < 30
    assert (got["exit_code"], got["output"]) == (None, "begun\n")
    assert got["error"] == lab.rows[-1]["result"] == "stopped after 1 seconds"
    child = int((tmp_path / "child").read_text())
    assert wait_for(lambda: not _alive(child))


def test_a_command_that_closed_its_output_is_still_waited_for(lab):
    got = lab.ask("shell", command="exec >&- 2>&-; sleep 0.5; exit 6")
    assert (got["exit_code"], got["output"]) == (6, "")


def test_what_runs_on_in_the_background_does_not_hold_the_answer(lab, tmp_path):
    got = lab.ask("shell", command="sleep 300 & echo $! > child; echo done")
    child = int((tmp_path / "child").read_text())
    assert _alive(child)
    os.kill(child, 9)
    assert (got["exit_code"], got["output"]) == (0, "done\n")


def test_a_background_flood_does_not_hold_the_answer(tmp_path):
    argv = ["bash", "-c", "yes & echo $! > child"]
    assert native.execute(argv, 60, str(tmp_path), lambda: False, dict(os.environ))[0] == 0
    child = int((tmp_path / "child").read_text())
    assert wait_for(lambda: not _alive(child))  # nobody reads it any more


def test_stopping_a_command_that_is_already_gone():
    proc = subprocess.Popen(["true"], start_new_session=True)
    proc.wait()
    native._stop(proc)
    assert proc.returncode == 0


# ---- only while a call is up
def test_the_hang_up_ends_a_running_command(lab, tmp_path):
    with lab.send("shell", {"command": "echo $$ > pid; exec sleep 300"}) as s:
        assert wait_for(lambda: (tmp_path / "pid").exists() and (tmp_path / "pid").read_text())
        pid = int((tmp_path / "pid").read_text())
        lab.server.close()
        assert s.makefile("rb").read() == b""
    assert wait_for(lambda: not _alive(pid))
    assert lab.rows[-1]["result"] == "stopped: the call is over"
    with pytest.raises(FileNotFoundError):
        lab.ask("shell", command="true")


def test_calls_off_ends_a_running_command_and_refuses_the_next(lab, tmp_path):
    with lab.send("shell", {"command": "echo $$ > pid; exec sleep 300"}) as s:
        assert wait_for(lambda: (tmp_path / "pid").exists() and (tmp_path / "pid").read_text())
        lab.over = True
        assert json.loads(s.makefile("rb").readline())["error"] == "stopped: the call is over"
    assert wait_for(lambda: not _alive(int((tmp_path / "pid").read_text())))
    for tool, args in (("cct", {"args": ["ls"]}), ("shell", {"command": "touch ran"})):
        assert lab.ask(tool, **args) == {"error": "no call is up"}
        assert lab.rows[-1]["result"] == "no call is up"
    assert not (lab.ran() or (tmp_path / "ran").exists())


@pytest.mark.parametrize("end", ["the hang-up", "calls off"])
def test_a_call_that_ends_during_the_first_check_starts_nothing(lab, tmp_path, end):
    off = lambda: setattr(lab, "over", True)  # noqa: E731
    lab.during = lab.server.close if end == "the hang-up" else off
    lab.ask("shell", command="touch ran")
    assert wait_for(lambda: len(lab.rows) == 2)
    want = {"result": "not started: the call is over", "rc": None, "bytes": 0}
    assert {k: lab.rows[1][k] for k in want} == want
    assert not (tmp_path / "ran").exists()


def test_the_kill_switch_is_not_stopped_by_the_end_it_makes(tmp_path, monkeypatch):
    overs = []
    monkeypatch.setattr(native, "execute", lambda *a: overs.append(a[3]()) or (0, b"", 0, ""))
    for words in (["calls", "off"], ["calls", "status"]):
        native.Native(str(tmp_path), CALLER).run("cct", {"args": words}, lambda: True)
    assert overs == [False, True]


def test_another_user_runs_nothing(lab):
    lab.server.close()
    lab.server = lab.new(os.getuid() + 1)
    assert lab.server.open() is None
    assert lab.ask("cct", args=["ls"]) is None
    assert lab.ask("shell", command="true") is None
    assert [r["result"] for r in lab.rows] == [f"refused: user {os.getuid()}"]
    assert not lab.ran()


def test_without_the_registered_call_master_nothing_runs(lab):
    lab.registered = {"error": "not set up"}
    assert lab.ask("cct", args=["ls"]) == {"error": "not set up"}
    assert (lab.ran(), lab.rows[-1]["result"]) == (False, "not set up")
    lab.registered = {"agent": CALLER}
    assert lab.ask("cct", args=["ls"])["exit_code"] == 0
    lab.registered = {"error": "asked again"}  # once per call is enough
    assert lab.ask("cct", args=["ls"])["exit_code"] == 0


# ---- what is refused
@pytest.mark.parametrize(
    "command",
    [
        "cct-secret get x",
        "cat ~/.claude/.credentials.json",
        "cat .git-credentials",
        "head ~/.aws/credentials",
        "my-secret get x",
        "jq . ~/.codex/auth.json",
        "cat ~/.netrc",
        "cat ~/.ssh/id_ed25519",
        "cat /proc/1/environ",
        "source app/.env && env",
        "ls ~/.local/share/keyrings/",
        "gh auth token",
        "gh  auth status --show-token",
        "gh auth status -h github.com -t",
        "cat ~/.config/gh/hosts.yml",
        "cat ~/.npmrc",
        "cat ~/.docker/config.json",
        "cat ~/.kube/config",
        "openssl rsa -in server.pem",
    ],
)
def test_a_command_that_names_credentials_is_refused_and_says_why(lab, command):
    assert lab.ask("shell", command=command) == {"error": native.SECRET}
    assert lab.ask("cct", args=["send", "a", command]) == {"error": native.SECRET}
    assert [r["result"] for r in lab.rows] == [native.SECRET] * 2
    assert lab.rows[0]["cmd"] == command
    assert not lab.ran()


def test_a_refused_command_cannot_fill_the_log(lab):
    lab.ask("shell", command="cct-secret " + "x" * 9000)
    assert len(lab.rows[0]["cmd"]) == toolsock.REFUSED_MAX
    long = "true " + "x" * 9000
    lab.ask("shell", command=long)
    assert [r["cmd"] for r in lab.rows[1:]] == [long, long]  # one that runs is logged whole


def test_words_about_credentials_are_not_refused(lab):
    assert lab.ask("shell", command="echo gh auth status; echo config.json")["exit_code"] == 0
    assert lab.ask("cct", args=["send", "a", "the credentials expired, see env.md"])["output"]
    assert lab.ask("route_to", agent="a", text="rotate it in cct-secret")["result"] == "delivered"


@pytest.mark.parametrize(
    ("tool", "args", "why"),
    [
        ("cct", ["ls"], "the arguments must be an object"),
        ("cct", {}, "cct takes 'args', a list of texts"),
        ("cct", {"args": "ls"}, "cct takes 'args', a list of texts"),
        ("cct", {"args": []}, "cct takes 'args', a list of texts"),
        ("cct", {"args": ["ls"], "x": 1}, "cct takes 'args', a list of texts"),
        ("cct", {"args": ["ls", 1]}, "'args' must be a list of texts that starts with a verb"),
        ("cct", {"args": ["ls", "\0"]}, "'args' must be a list of texts that starts with a verb"),
        (
            "cct",
            {"args": ["ls", "\ud800"]},
            "'args' must be a list of texts that starts with a verb",
        ),
        ("cct", {"args": [" "]}, "'args' must be a list of texts that starts with a verb"),
        ("cct", {"args": ["x" * 16385]}, "'args' is too long"),
        ("route_to", {"agent": "a"}, "route_to takes 'agent' and 'text'"),
        (
            "route_to",
            {"agent": "a", "text": " "},
            "'agent' and 'text' must be texts, not empty and not too long",
        ),
        ("shell", {}, "shell takes 'command' and 'timeout_s'"),
        ("shell", {"command": "a", "cwd": "/"}, "shell takes 'command' and 'timeout_s'"),
        ("shell", {"command": "a\0"}, "'command' must be a text, not empty and not too long"),
        (
            "shell",
            {"command": "a", "timeout_s": 601},
            "'timeout_s' must be a whole number from 1 to 600",
        ),
        (
            "shell",
            {"command": "a", "timeout_s": True},
            "'timeout_s' must be a whole number from 1 to 600",
        ),
    ],
)
def test_wrong_arguments_run_nothing(lab, tool, args, why):
    with lab.send(tool, args) as s:
        assert json.loads(s.makefile("rb").readline()) == {"error": why}
    assert lab.rows == [{"ev": "tool", "tool": tool, "cmd": "", "result": why}]
    assert not lab.ran()


def test_too_many_commands_in_a_minute(lab, monkeypatch):
    monkeypatch.setattr(toolsock, "PER_MINUTE", 1)
    monkeypatch.setattr(toolsock, "SHELL_PER_MINUTE", 1)
    many = {"error": "too many commands in a minute, wait a little"}
    assert lab.ask("cct", args=["ls"])["exit_code"] == 0
    assert lab.ask("cct", args=["ls"]) == many
    assert lab.ask("shell", command="true")["exit_code"] == 0  # it has a count of its own
    assert lab.ask("shell", command="true") == many


def test_only_a_few_commands_at_once_and_questions_go_on(lab, monkeypatch):
    go = threading.Event()
    done = lambda *_a: (go.wait(60), ({"n": 1}, {}))[1]  # noqa: E731
    monkeypatch.setattr(lab.server.native, "run", done)
    running = [lab.send("shell", {"command": "x"}) for _ in range(toolsock.AT_ONCE)]
    busy = {"error": f"{toolsock.AT_ONCE} commands still run, wait for one of them"}
    assert lab.ask("cct", args=["ls"]) == busy
    assert lab.ask("agent_status", name="ring-master") == lab.registered
    go.set()
    for s in running:
        with s:
            assert json.loads(s.makefile("rb").readline()) == {"n": 1}
    assert lab.ask("cct", args=["ls"]) == {"n": 1}


def test_nothing_runs_that_cannot_be_logged(lab):
    lab.writable = False
    for _ in range(toolsock.AT_ONCE + 1):  # and no place stays taken
        got = lab.ask("cct", args=["ls"])
        assert got == {"error": "the call log cannot be written, so nothing runs"}
    assert not lab.ran()


def test_an_app_that_went_away_does_not_stop_the_tools(lab, monkeypatch):
    said = []
    monkeypatch.setattr(toolsock, "print", lambda *a, **_k: said.append(a[0]), raising=False)
    go = threading.Event()
    done = lambda *_a: (go.wait(60), ({"n": 1}, {}))[1]  # noqa: E731
    monkeypatch.setattr(lab.server.native, "run", done)
    lab.send("shell", {"command": "x"}).close()
    assert wait_for(lambda: lab.rows)
    go.set()
    assert wait_for(lambda: said)
    assert said[0].startswith("calls: a command's answer was dropped: ")
    assert lab.ask("cct", args=["ls"]) == {"n": 1}


def test_without_native_tools_there_are_only_the_reading_ones(lab):
    lab.server.native = None
    assert lab.ask("shell", command="true") == {"error": "unknown tool"}


def test_only_calls_off_runs_without_the_code(lab, tmp_path):
    def bare(tool, args):
        s = socket.socket(socket.AF_UNIX)
        s.settimeout(60)
        with s:
            s.connect(lab.path)
            s.sendall(json.dumps({"tool": tool, "args": args}).encode() + b"\n")
            return json.loads(s.makefile("rb").readline())

    for tool, args in (
        ("cct", {"args": ["calls", "on"]}),
        ("cct", {"args": ["calls", "off", "x"]}),
        ("shell", {"command": "touch ran"}),
        ("route_to", {"agent": "web", "text": "hi"}),
    ):
        assert bare(tool, args) == {"error": toolsock.FIRST}
    assert not (lab.ran() or (tmp_path / "ran").exists())
    assert "error" not in bare("cct", {"args": ["calls", "off"]})
    assert [r["argv"] for r in lab.started()] == [["calls", "off"]]
