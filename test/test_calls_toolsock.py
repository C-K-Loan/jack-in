"""plugins/calls/toolsock.py: the socket the app asks its fleet tools on. A stand-in for cct."""

import asyncio
import contextlib
import importlib.util
import io
import json
import os
import signal
import socket
import subprocess
import sys
import types
from pathlib import Path

import pytest
from conftest import wait_for

from plugins.calls import toolsock

REPO = Path(__file__).resolve().parent.parent


class Lab:
    def __init__(self, path):
        self.path, self.asked, self.rows = path, [], []
        self.answer, self.over, self.error, self.during = {"n": 1}, False, None, None
        self.server = self.new()

    def new(self, uid=None):
        uid = os.getuid() if uid is None else uid
        return toolsock.ToolServer(uid, self.run, lambda: self.over, self.log)

    def log(self, **row):
        self.rows.append(row)

    def run(self, argv, seconds):
        assert seconds == toolsock.RUN_S
        self.asked.append(argv)
        if self.during:
            self.during()
        if self.error:
            raise self.error
        out = self.answer if isinstance(self.answer, str) else json.dumps(self.answer)
        return subprocess.CompletedProcess(argv, 1 if out == "failed" else 0, out, "why\n")

    def raw(self, data, end=True):
        with socket.socket(socket.AF_UNIX) as s:
            s.settimeout(30)
            s.connect(self.path)
            with contextlib.suppress(BrokenPipeError, ConnectionResetError):  # refused at once
                s.sendall(data)
                if end:
                    s.shutdown(socket.SHUT_WR)
                return s.makefile("rb").read()
            return b""

    def ask(self, tool, **args):
        return json.loads(self.raw(self.line(tool, args)))

    def line(self, tool, args):
        """A question as the conversation that holds the call's code asks it."""
        asked = {"tool": tool, "args": args, "code": self.server.code}
        return json.dumps(asked).encode() + b"\n"


@pytest.fixture
def lab(tmp_path, monkeypatch):
    monkeypatch.setattr(toolsock, "SOCK", str(tmp_path / "tools.sock"))
    monkeypatch.setattr(toolsock, "_SEEN", {})
    lab = Lab(toolsock.SOCK)
    assert not os.path.exists(lab.path)
    assert lab.server.open() is None
    yield lab
    lab.server.close()


def test_one_fixed_command_per_question_and_a_log_row_without_text(lab):
    lab.answer = {"doing": "secret words"}
    assert lab.ask("agent_status", name="a; b") == lab.answer
    assert lab.ask("fleet_overview") == lab.answer
    assert lab.asked == [
        ["calls", "tool", "agent_status", '{"name": "a; b"}'],
        ["calls", "tool", "fleet_overview", "{}"],
    ]
    assert lab.rows == [
        {"ev": "tool", "tool": "agent_status", "target": "a; b", "result": "ok"},
        {"ev": "tool", "tool": "fleet_overview", "target": "", "result": "ok"},
    ]


def test_after_the_hang_up_there_is_no_socket(lab):
    lab.server.close()
    lab.server.close()  # again: fine
    assert not os.path.exists(lab.path)
    with pytest.raises(FileNotFoundError):
        lab.ask("replies")
    again = lab.new()
    assert again.open() is None
    os.unlink(lab.path)  # somebody removed it: the end is the same
    again.close()


def test_a_dash_that_crashed_answers_nobody_and_its_socket_is_replaced(lab, tmp_path):
    path = str(tmp_path / "other.sock")
    code = (
        "import sys, time\nfrom plugins.calls import toolsock as t\nt.SOCK = sys.argv[1]\n"
        "s = t.ToolServer(0, None, None, None)\nprint(s.open(), flush=True)\ntime.sleep(300)"
    )
    dash = subprocess.Popen(
        [sys.executable, "-c", code, path], cwd=REPO, stdout=subprocess.PIPE, text=True
    )
    assert dash.stdout.readline() == "None\n"
    assert toolsock.served(path)
    toolsock.remove_dead(path)
    assert os.path.exists(path)  # it is alive: not removed
    dash.send_signal(signal.SIGKILL)
    dash.wait()
    dash.stdout.close()
    assert not toolsock.served(path)
    toolsock.remove_dead(path)
    assert not os.path.exists(path)
    toolsock.remove_dead(path)  # nothing there: fine
    with socket.socket(socket.AF_UNIX) as s:
        s.bind(path)
    fresh = lab.new()
    fresh.path = path
    assert fresh.open() is None  # over the dead one
    assert toolsock.served(path)
    fresh.close()


def test_a_second_dash_does_not_take_the_socket(lab):
    second = lab.new()
    assert second.open() == toolsock.TAKEN
    assert lab.ask("fleet_overview") == {"n": 1}


def test_without_its_folder_there_is_no_socket_and_a_removed_one_is_missed(lab, tmp_path):
    third = lab.new()
    third.path = str(tmp_path / "missing" / "tools.sock")
    want = f"no fleet tools in this call: {third.path}: No such file or directory"
    assert third.open() == want
    assert not lab.server.taken()
    os.unlink(lab.path)
    assert lab.server.taken()


def test_another_user_is_refused_and_logged_once(lab):
    lab.server.close()
    lab.server = lab.new(uid=os.getuid() + 1)
    assert lab.server.open() is None
    line = b'{"tool": "replies", "args": {}}\n'
    assert (lab.raw(line), lab.raw(line)) == (b"", b"")
    assert lab.asked == []
    result = f"refused: user {os.getuid()}"
    assert lab.rows == [{"ev": "tool", "tool": "", "target": "", "result": result}]


@pytest.mark.parametrize(
    ("tool", "args", "why"),
    [
        ("send", {"name": "a"}, "unknown tool"),
        (["replies"], {}, "unknown tool"),
        ("replies", [], "replies takes only 'since'"),
        ("replies", {"since": 1, "x": 1}, "replies takes only 'since'"),
        ("agent_status", {}, "agent_status needs 'name'"),
        ("agent_status", {"name": 5}, "'name' must be a text"),
        ("agent_status", {"name": " "}, "'name' is empty, too long or out of range"),
        ("agent_status", {"name": "x" * 101}, "'name' is empty, too long or out of range"),
        ("replies", {"since": True}, "'since' must be a whole number"),
        ("replies", {"since": -1}, "'since' is empty, too long or out of range"),
        ("replies", {"since": 2**53}, "'since' is empty, too long or out of range"),
        ("reply_more", {"id": 1}, "reply_more needs 'offset'"),
        ("reply_more", {"offset": 1}, "reply_more needs 'id'"),
        ("reply_more", {"id": 1, "offset": 1, "x": 1}, "reply_more takes only 'id', 'offset'"),
        ("reply_more", {"id": 1, "offset": True}, "'offset' must be a whole number"),
        ("reply_more", {"id": 1, "offset": -1}, "'offset' is empty, too long or out of range"),
        ("reply_more", {"id": 1, "offset": 2**53}, "'offset' is empty, too long or out of range"),
        ("reply_more", {"id": -1, "offset": 0}, "'id' is empty, too long or out of range"),
    ],
)
def test_a_wrong_question_runs_nothing(lab, tool, args, why):
    got = lab.raw(lab.line(tool, args))
    assert (json.loads(got), lab.asked) == ({"error": why}, [])
    assert lab.rows == [{"ev": "tool", "tool": "?", "target": "", "result": why}]


def test_a_connection_that_asks_nothing_useful_is_closed(lab, monkeypatch):
    for data in (b"", b"no line end", b"{nope\n", b"[1]\n", b"[" * 90000 + b"\n", b"x" * 300000):
        assert lab.raw(data) == b""
    monkeypatch.setattr(toolsock, "REQUEST_S", 0.05)
    assert lab.raw(b'{"tool"', end=False) == b""  # it never goes on: the next one gets its turn
    monkeypatch.setattr(toolsock, "REQUEST_S", 0)
    assert lab.raw(b'{"tool"', end=False) == b""
    monkeypatch.undo()
    lab.server.path = lab.path
    assert (lab.ask("fleet_overview"), len(lab.asked), len(lab.rows)) == ({"n": 1}, 1, 1)


def test_no_tool_runs_once_the_call_is_over(lab):
    lab.over = True
    assert lab.ask("replies") == {"error": "no call is up"}
    assert lab.asked == []


def test_an_answer_that_comes_after_the_hang_up_is_dropped(lab):
    lab.during = lab.server.close
    lab.answer = {"replies": [], "next": 9}
    assert lab.raw(lab.line("replies", {})) == b""
    assert toolsock._SEEN == {}  # so it comes again in the next call


def test_too_many_questions_in_a_minute(lab, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(lab.server, "asked", type(lab.server.asked)([941.0] * 29))
    monkeypatch.setattr(toolsock, "_now", lambda: now[0])
    assert lab.ask("fleet_overview") == {"n": 1}
    assert lab.ask("fleet_overview") == {"error": "too many questions in a minute, wait a little"}
    now[0] = 1001.0
    assert lab.ask("fleet_overview") == {"n": 1}
    assert len(lab.asked) == 2


def test_replies_go_on_from_the_last_look_also_in_the_next_call(lab):
    lab.answer = {"replies": [], "next": 7}
    lab.ask("replies")
    lab.ask("replies", since=2)  # an older look moves nothing
    lab.server.close()
    lab.server = lab.new()
    assert lab.server.open() is None
    lab.answer = {"error": "x"}
    lab.ask("replies")
    lab.ask("replies")
    assert [json.loads(a[3])["since"] for a in lab.asked] == [0, 2, 7, 7]


def test_cct_that_fails_gives_a_plain_error(lab, capfd):
    lab.error = subprocess.TimeoutExpired("cct", 9)
    assert lab.ask("replies") == {"error": "cct did not answer in time, ask again in a moment"}
    lab.error = FileNotFoundError(2, "No such file")
    assert lab.ask("replies") == {"error": "cct cannot be started: No such file"}
    lab.error = None
    for out in ("failed", "noise", "[1]", json.dumps({"x": "y" * toolsock.ANSWER_MAX})):
        lab.answer = out
        assert lab.ask("replies") == {"error": "cct could not answer this"}
    assert "calls: replies failed (1): why" in capfd.readouterr().err


def test_an_app_that_goes_away_does_not_stop_the_tools(lab, monkeypatch):
    # Our own buffer: capfd.readouterr() in a loop loses what the server's thread prints between
    # its read and its truncate.
    err = io.StringIO()
    monkeypatch.setattr(toolsock, "sys", types.SimpleNamespace(stderr=err))
    gone = socket.socket(socket.AF_UNIX)
    lab.during = gone.close
    gone.connect(lab.path)
    gone.sendall(lab.line("replies", {}))
    assert wait_for(lambda: "a tool question was dropped" in err.getvalue())
    lab.during = None
    assert lab.ask("fleet_overview") == {"n": 1}


def _app(tmp_path, agent="call-master"):
    return types.SimpleNamespace(_cct=None, AGENT_ROOT=str(tmp_path), CALL_AGENT=agent)


# ---- the call that owns the socket (dash.py)
@pytest.fixture
def call(tmp_path, monkeypatch):
    held = []  # what `oldhost.held` says
    path = REPO / "plugins" / "calls" / "dash.py"
    spec = importlib.util.spec_from_file_location("calls_dash_for_test", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setenv("CCT_DIR", str(tmp_path))
    monkeypatch.setattr(mod, "HOST_SOCK", str(tmp_path / "audio.sock"))
    monkeypatch.setattr(mod.toolsock, "SOCK", str(tmp_path / "tools.sock"))
    monkeypatch.setattr(mod.toolsock, "OFF", str(tmp_path / "off"))
    monkeypatch.setattr(mod.oldhost, "held", lambda: bool(held))
    proc = subprocess.Popen(["cat"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    call = mod.Call("0" * 16, proc, 20)
    call.old_host = held
    call.start()
    assert call.open_tools(_app(tmp_path)) == {}
    yield call
    proc.kill()  # first: a hang-up that is broken must fail its test, not hang it
    proc.wait()
    call.hangup()
    call.read.wait(30)
    proc.stdout.close()


def test_the_hang_up_closes_the_socket(call):
    assert toolsock.served(call.tools.path)
    assert call.hangup("hung up")
    assert not os.path.lexists(call.tools.path)


def test_calls_off_stops_the_tools_at_once(call, tmp_path):
    assert not call.over()
    (tmp_path / "off").touch()
    assert call.over()


def test_a_held_call_has_no_tools_from_that_word_on(call):
    """The app's voice may be in another chat; the end press still takes seconds."""
    assert not call.over()
    held = {"held": "a test"}
    call.proc.stdout, real = iter([json.dumps(held) + "\n"]), call.proc.stdout
    call._read()
    call.proc.stdout = real
    assert call.lines.get_nowait() is None  # the offer's answer is not mixed up with it
    call.read.clear()  # here the helper is still there
    assert (call.over(), call.told()) == (True, held)
    assert not os.path.lexists(call.tools.path)


def test_a_host_that_is_not_migrated_and_held_stops_a_running_send(call):
    assert not call.halted()
    call.old_host.append(True)
    assert call.halted() and call.tools._stopped()


def test_a_hang_up_alone_does_not_stop_a_send(call, tmp_path):
    assert call.hangup("hung up")
    assert (call.over(), call.halted(), call.tools._stopped()) == (True, False, False)
    call.hold("a test")  # the helper's last lines are read after the hang-up too
    assert call.halted() and call.tools._stopped()
    call.held = ""
    (tmp_path / "off").touch()
    assert call.halted() and call.tools._stopped()


def test_a_hold_before_the_tools_open_leaves_none(call):
    call.tools.close()
    call.tools = None
    call.hold("a test")
    app = types.SimpleNamespace(_cct=None, AGENT_ROOT="", CALL_AGENT="call-master")
    call.open_tools(app)
    assert call.tools.closed.is_set()


def test_the_helper_passes_a_hold_on_at_once_and_drops_what_waits(call, capsys):
    link_class, heard = call.hold.__globals__["Link"], []

    def record(kind, data):
        return kind + len(data).to_bytes(2, "big") + data

    async def link():
        got, done = asyncio.StreamReader(), asyncio.Event()
        one = link_class(done)
        one.ears = types.SimpleNamespace(hear=lambda *said: heard.append(said))
        got.feed_data(record(b"A", b"ours") + record(b"J", b'{"held": "a test"}'))
        got.feed_eof()
        await one._read(got)
        return one.ears, list(one.frames), done.is_set(), await one.frame()

    assert asyncio.run(link()) == (None, [], True, None)
    assert heard == [("said", b"ours")]
    assert capsys.readouterr().out == '{"held": "a test"}\n'


def test_a_hang_up_ends_the_helper_whatever_lies_at_the_path(call):
    os.unlink(call.tools.path)
    os.mkdir(call.tools.path)
    assert call.hangup("hung up")
    assert call.proc.poll() is not None
    assert call.closed.is_set()
    assert call.tools.sock.fileno() == -1
    os.rmdir(call.tools.path)


def test_a_socket_that_is_not_ours_any_more_is_said_and_stays_said(call, tmp_path):
    path, aside = call.tools.path, str(tmp_path / "aside")
    assert call.tools_error() == {}
    os.rename(path, aside)
    with socket.socket(socket.AF_UNIX) as agent:
        agent.bind(path)
        want = {"tools_error": toolsock.TAKEN}
        assert call.tools_error() == want
    os.replace(aside, path)
    assert not call.tools.taken()
    assert call.tools_error() == want
    rows = [json.loads(ln) for ln in (tmp_path / "calls.jsonl").read_text().splitlines()]
    assert [(r["ev"], r["result"]) for r in rows] == [("tool", toolsock.TAKEN)]
    call.hangup()
    assert not call.tools.taken()  # a call that ended has no socket to lose


def test_only_the_call_hosts_user_is_served(call, tmp_path):
    assert call.tools.app_uid == os.stat(tmp_path).st_uid


def test_the_calls_commands_start_in_the_projects_folder_and_are_in_its_log(call, tmp_path):
    assert call.tools.native.cwd == str(tmp_path)
    assert call.tools.log(ev="tool", cmd="cct ls") is True
    row = json.loads((tmp_path / "calls.jsonl").read_text())
    assert (row["id"], row["cmd"]) == (call.id, "cct ls")
    os.rename(tmp_path / "calls.jsonl", tmp_path / "old")
    os.mkdir(tmp_path / "calls.jsonl")
    assert call.tools.log(ev="tool") is False  # then no command runs


def test_a_call_whose_agent_has_no_usable_name_has_no_tools(call, tmp_path):
    call.tools.close()
    said = call.open_tools(_app(tmp_path, agent=""))
    assert said == {"tools_error": call.no_tools} and "CCT_CALL_NAME" in call.no_tools
    assert not os.path.lexists(toolsock.SOCK)


# ---- the code of a call
class Remembers:
    """In the place of memory.Memory."""

    names = ("call_memory", "call_note")

    def __init__(self):
        self.broken = False

    def problem(self, _tool, _args):
        return None

    def run(self, _tool, _args):
        if self.broken:
            raise ValueError("boom")
        return {"last_notes": []}


@pytest.fixture
def coded(lab):
    lab.server.memory = Remembers()
    return lab


def _raw(lab, tool, args=None, **more):
    asked = {"tool": tool, "args": {} if args is None else args, **more}
    return json.loads(lab.raw(json.dumps(asked).encode() + b"\n"))


def test_the_brief_gives_the_code_once_and_then_only_to_who_has_it(coded):
    assert _raw(coded, "replies") == {"error": toolsock.FIRST}
    assert _raw(coded, "replies", code="nonsense") == {"error": toolsock.FIRST}
    got = _raw(coded, "call_brief")
    code = got["code"]
    assert len(code) == 2 * toolsock.CODE_BYTES and code == coded.server.code
    assert list(got) == ["rules", "code", "who", "data"]
    assert got["data"] == {"last_notes": []}
    assert coded.server.second is False
    coded.rows.clear()
    # a second conversation: refused, said in the bar, one row
    for _ in range(3):
        assert _raw(coded, "call_brief") == {"error": toolsock.STOP}
    assert coded.server.second is True
    assert coded.rows == [
        {"ev": "tool", "tool": "call_brief", "target": "", "result": toolsock.STOP}
    ]
    for wrong in (None, "0" * 12, "\u00fc" * 12, 7, [code]):
        assert _raw(coded, "replies", code=wrong) == {"error": toolsock.STOP}
    assert coded.asked == []
    assert _raw(coded, "call_brief", code=code)["code"] == code


def test_a_stop_before_a_second_brief_has_its_row_and_the_brief_one_more(coded):
    _raw(coded, "call_brief")
    coded.rows.clear()
    assert _raw(coded, "nonsense tool") == {"error": toolsock.STOP}
    assert _raw(coded, "replies") == {"error": toolsock.STOP}
    assert coded.server.second is False
    assert _raw(coded, "call_brief") == {"error": toolsock.STOP}
    assert [r["tool"] for r in coded.rows] == ["?", "call_brief"]


def test_the_code_is_in_no_log_row_and_on_no_command_line(coded):
    code = _raw(coded, "call_brief")["code"]
    coded.ask("agent_status", name="a")
    coded.ask("replies")
    coded.ask("call_memory")
    assert code not in json.dumps([coded.rows, coded.asked])
    coded.asked.clear()
    assert coded.ask("agent_status", name=f"x{code}") == {"error": toolsock.NOT_IN_ARGS}
    assert coded.asked == []
    assert code not in json.dumps(coded.rows)


def test_a_brief_that_cannot_be_made_gives_no_code(coded, capfd):
    assert _raw(coded, "call_brief", {"page": 1}) == {"error": "call_brief takes no arguments"}
    coded.server.memory.broken = True
    assert _raw(coded, "call_brief") == {"error": "the call brief cannot be made, tell the human"}
    assert "calls: call_brief failed: ValueError" in capfd.readouterr().err
    coded.over = True
    assert _raw(coded, "call_brief") == {"error": "no call is up"}
    coded.over = False
    assert coded.server.given is False
    coded.server.memory.broken = False
    coded.server.asked.extend([toolsock._now()] * toolsock.PER_MINUTE)
    assert "too many" in _raw(coded, "call_brief")["error"]
    assert coded.server.given is False


def test_a_brief_without_memory_has_no_data_and_whoami_needs_no_code(lab):
    assert _raw(lab, "whoami") == {"name": ""}
    assert _raw(lab, "call_brief")["data"] == {}


def test_each_call_agent_has_its_own_last_reply(lab):
    lab.answer = {"replies": [], "next": 7}
    lab.ask("replies")
    lab.server.name = "other"
    lab.ask("replies")
    assert [json.loads(a[3])["since"] for a in lab.asked] == [0, 0]
    assert toolsock._SEEN == {"": 7, "other": 7}


def test_refused_questions_do_not_use_up_the_minute_of_the_right_conversation(coded):
    for _ in range(20):
        assert _raw(coded, "replies") == {"error": toolsock.FIRST}
    code = _raw(coded, "call_brief")["code"]
    for _ in range(40):
        assert _raw(coded, "replies") == {"error": toolsock.STOP}
    assert _raw(coded, "replies", code=code) == {"n": 1}


# ---- a voice clone's call
class CloneNative:
    """In the place of native.Native: the same checks, nothing runs."""

    caller = "web-master-voice"

    def __init__(self):
        from plugins.calls import native

        self.names, self.problem = native.Native.names, native.problem
        self.shown, self.refusal, self.ran = native.shown, native.refusal, []

    def run(self, tool, args, _over, before=bool, stop=None):
        before()
        self.ran.append((tool, args))
        return {"ok": True}, {}


class Styled:
    names = ("call_style", "call_style_add")

    def problem(self, _tool, _args):
        return None

    def run(self, _tool, _args):
        return {"style": "short"}


@pytest.fixture
def clone(tmp_path, monkeypatch):
    monkeypatch.setattr(toolsock, "SOCK", str(tmp_path / "tools.sock"))
    monkeypatch.setattr(toolsock, "_SEEN", {})
    lab = Lab(toolsock.SOCK)
    lab.answers = {"check": {"master": "web-master"}, "brief": {"data": {"summary": "x"}}}
    lab.server = toolsock.ToolServer(
        os.getuid(), lab.run, lambda: lab.over, lab.log,
        native=CloneNative(), style=Styled(), memory=Remembers(), clone="web-master", call="c1",
    )  # fmt: skip

    def run(argv, seconds):
        lab.asked.append(argv)
        out = json.dumps(lab.answers.get(argv[4], {"n": 1}))
        return subprocess.CompletedProcess(argv, 0, out, "")

    lab.server.run = run
    assert lab.server.open() is None
    yield lab
    lab.server.close()


AS = ["calls", "tool", "--as", "web-master-voice"]


def test_a_clone_has_an_allow_list(clone):
    for tool, args in (
        ("shell", {"command": "id"}),
        ("call_style_add", {"text": "x"}),
        ("cct", {"args": ["ls"]}),
        ("cct", {"args": ["calls", "on"]}),
        ("a tool added later", {}),
    ):
        assert clone.ask(tool, **args) == {"error": toolsock.NOT_FOR_CLONE}
    assert clone.asked == [] and clone.server.native.ran == []
    assert [r["tool"] for r in clone.rows] == ["?", "?", "cct", "cct", "?"] or len(clone.rows) == 5
    assert clone.ask("cct", args=["calls", "off"]) == {"ok": True}
    assert clone.asked == []  # it ends the call: no check


def test_a_clone_reads_as_itself_and_keeps_its_own_last_reply(clone):
    clone.answers["replies"] = {"replies": [], "next": 3}
    assert clone.ask("agent_status", name="a") == {"n": 1}
    clone.ask("replies")
    clone.ask("call_memory")
    assert [a[:5] for a in clone.asked] == [
        [*AS, "agent_status"],
        [*AS, "replies"],
        [*AS, "memory"],
    ]
    assert json.loads(clone.asked[-1][5]) == {"call": "c1"}
    assert toolsock._SEEN == {"web-master-voice": 3}


def test_a_clone_routes_to_its_own_master_only(clone):
    for args in ({"agent": "other", "text": "hi"}, {"text": 5}, {}):
        assert "only 'text'" in clone.ask("route_to", **args)["error"]
    assert clone.server.native.ran == []
    clone.answers["order"] = {"noted": True}
    assert clone.ask("route_to", text="hi") == {"ok": True}
    (order,) = [a for a in clone.asked if a[4] == "order"]
    assert order[:4] == AS[:4] and json.loads(order[5])["agent"] == "web-master"
    routed = {"agent": "web-master", "text": toolsock.ROUTED_PREFIX + "hi"}
    assert clone.server.native.ran == [("route_to", routed)]


@pytest.mark.parametrize("said", [{"error": "press again"}, {}, {"master": "someone else"}])
def test_nothing_runs_for_a_clone_whose_check_fails(clone, said):
    clone.answers["check"] = said
    why = said.get("error") or "cct could not check this call, nothing runs"
    for tool, args in (("route_to", {"text": "hi"}), ("call_note", {}), ("call_style", {})):
        assert clone.ask(tool, **args) == {"error": why}
    assert clone.server.native.ran == []
    assert clone.ask("cct", args=["calls", "off"]) == {"ok": True}


def test_a_clone_note_and_style_after_the_check(clone):
    assert clone.ask("call_note") == {"last_notes": []}
    assert clone.ask("call_style") == {"style": "short"}
    assert [a[4] for a in clone.asked] == ["check", "check"]
    clone.server.memory = clone.server.style = None
    for tool in ("call_note", "call_style"):
        assert clone.ask(tool) == {"error": "unknown tool"}


def test_a_clone_memory_takes_no_arguments_and_counts(clone):
    assert clone.ask("call_memory", x=1) == {"error": "call_memory takes no arguments"}
    clone.over = True
    assert clone.ask("call_memory") == {"error": "no call is up"}
    clone.over = False
    clone.server.asked.extend([toolsock._now()] * toolsock.PER_MINUTE)
    assert "too many" in clone.ask("call_memory")["error"]
    assert clone.asked == []


def test_the_brief_of_a_clone_is_ccts_data_and_the_dashs_rules(clone):
    got = _raw(clone, "call_brief")
    assert got["rules"] == toolsock.BRIEF_RULES + toolsock.CLONE_RULES
    assert "voice clone web-master-voice" in got["who"] and "web-master," in got["who"]
    assert got["data"] == {"summary": "x"}
    page = _raw(clone, "call_brief", {"page": 2}, code=got["code"])
    assert page["data"] == {"summary": "x"}
    assert [json.loads(a[5]) for a in clone.asked] == [{"call": "c1"}, {"call": "c1", "page": 2}]
    for args in ({"page": 0}, {"page": True}, {"page": toolsock.PAGE_MAX + 1}, {"x": 1}):
        answer = _raw(clone, "call_brief", args, code=got["code"])
        assert answer == {"error": "call_brief takes no arguments"}


@pytest.mark.parametrize("said", [{"error": "press again"}, {}])
def test_a_brief_that_cct_refuses_gives_a_clone_no_code(clone, said):
    clone.answers["brief"] = said
    why = said.get("error") or "the call brief cannot be made"
    assert _raw(clone, "call_brief") == {"error": why}
    assert clone.server.given is False


# ---- a voice clone in dash.py
def _done(code=0, out="", err=""):
    return subprocess.CompletedProcess([], code, out, err)


def test_a_clone_is_made_only_by_the_pages_press(call, tmp_path, monkeypatch):
    mod = type(call).__init__.__globals__
    monkeypatch.setitem(mod, "_app_is_ours", lambda: False)
    clone_of = mod["_clone_of"]
    checked = {"master": "web", "id": "u-1", "fleet": "f", "folder": str(tmp_path)}
    says = {"adopt": _done(), "check": _done(out=json.dumps(checked)), "ran": []}

    def adopt(argv, **kw):
        says["ran"].append((argv[1:], kw["input"]))
        if isinstance(says["adopt"], Exception):
            raise says["adopt"]
        return says["adopt"]

    monkeypatch.setattr(mod["subprocess"], "run", adopt)
    app = types.SimpleNamespace(
        browser_like=lambda _h: True,
        _dash_proof=lambda: "proof",
        _cct=lambda argv, _t: says["check"],
    )
    h = types.SimpleNamespace(headers={})
    got, why = clone_of(app, h, "web")
    assert (got, why) == ({"name": "web-voice", **checked}, "")
    assert says["ran"] == [(["calls", "adopt", "--of", "web", "--dash-proof"], "proof")]
    says["ran"].clear()
    app.browser_like = lambda _h: False
    assert clone_of(app, h, "web")[1].startswith("only the dashboard's own page")
    app.browser_like, app._dash_proof = lambda _h: True, lambda: ""
    assert "cannot prove the press" in clone_of(app, h, "web")[1]
    assert says["ran"] == []
    app._dash_proof = lambda: "proof"
    says["adopt"] = _done(3, err="first\ncct calls: no agent of that name here can be called\n")
    assert clone_of(app, h, "web") == (None, "cct calls: no agent of that name here can be called")
    says["adopt"] = _done(3)
    assert clone_of(app, h, "web")[1] == "cct calls adopt exited 3"
    says["adopt"] = OSError("no cct")
    assert "OSError" in clone_of(app, h, "web")[1]
    says["adopt"] = _done()
    for bad, words in (
        (_done(1), "cannot be checked"),
        (_done(out="[1]"), "cannot be checked"),
        (_done(out=json.dumps({"error": "press again"})), "press again"),
        (_done(out=json.dumps({**checked, "master": "other"})), "cannot be checked"),
        (_done(out=json.dumps({**checked, "id": ""})), "cannot be checked"),
        (_done(out=json.dumps({**checked, "fleet": None})), "cannot be checked"),
        (_done(out="nonsense"), "JSONDecodeError"),
    ):
        says["check"] = bad
        got, why = clone_of(app, h, "web")
        assert got is None and words in why


def test_a_clones_call_writes_its_own_folder_with_fleet_and_session(call, tmp_path):
    mod = type(call).__init__.__globals__
    folder = tmp_path / "clone"
    folder.mkdir()
    clone = {"name": "web-voice", "master": "web", "id": "u-1", "fleet": "f", "folder": str(folder)}
    call.tools.close()
    call.tools, call.clone = None, clone
    call.history = mod["_clone_history"](clone)
    assert call.open_tools(_app(tmp_path, agent="")) == {}
    assert (call.tools.name, call.tools.clone, call.tools.call) == ("web-voice", "web", call.id)
    call.log_tool(ev="tool", tool="replies", target="", result="ok")
    memory = call.tools.memory
    assert memory.run("call_note", {"asked": ["x"]})["ok"] is True
    for name in ("lines.jsonl", "notes.jsonl"):
        rows = [json.loads(x) for x in (folder / name).read_text().splitlines()]
        assert [(r["fleet"], r["master"], type(r["ts"])) for r in rows] == [("f", "u-1", int)]
        assert os.stat(folder / name).st_mode & 0o777 == 0o600
    with open(folder / "notes.jsonl", "a") as f:
        f.write(json.dumps({"ev": "note", "call": "1" * 16, "master": "u-0"}) + "\n")
    assert memory.run("call_note", {"asked": ["y"]})["ok"] is True
    assert not (tmp_path / "calls-notes.jsonl").exists()
    assert not (tmp_path / "calls-chat.jsonl").exists()


# ---- the one writer of a clone's folder (clonefile.py)
def test_a_clones_file_that_is_no_plain_file_is_not_written_or_read(tmp_path):
    from plugins.calls import clonefile

    for name, make in (("fifo", os.mkfifo), ("link", lambda p: os.symlink(tmp_path / "t", p))):
        make(tmp_path / name)
        with pytest.raises(OSError):
            clonefile.append(str(tmp_path / name), {"a": 1})
        assert clonefile.rows(str(tmp_path / name), 100) == []
    assert not (tmp_path / "t").exists()
    (tmp_path / "f").write_bytes(b'junk\n[1]\n{"a": 1}\n')
    assert clonefile.rows(str(tmp_path / "f"), 100) == [{"a": 1}]
    assert clonefile.rows(str(tmp_path / "none"), 100) == []


def test_a_line_that_waits_for_the_purge_is_not_lost(tmp_path, monkeypatch):
    from plugins.calls import clonefile

    path = tmp_path / "f"
    path.write_text('{"old": 1}\n')
    real, seen = clonefile.fcntl.flock, []

    def purged_while_waiting(f, how):
        if not seen:
            seen.append(os.unlink(path))
        real(f, how)

    monkeypatch.setattr(clonefile.fcntl, "flock", purged_while_waiting)
    clonefile.append(str(path), {"new": 2}, stamp=True)
    (row,) = clonefile.rows(str(path), 1000)
    assert row["new"] == 2 and row["ts"] > 0


def test_no_clone_where_the_app_has_the_users_shell(call, tmp_path, monkeypatch):
    mod = type(call).__init__.__globals__
    app = types.SimpleNamespace(browser_like=lambda _h: True, _dash_proof=lambda: "")
    h = types.SimpleNamespace(headers={})
    monkeypatch.setitem(mod, "HOST_SOCK", str(tmp_path / "audio.sock"))  # a folder of this user
    assert mod["_clone_of"](app, h, "web") == (None, mod["CLONES_OFF"])
    # not installed, or another user's app: the checks after this one decide
    for sock in ("/nonexistent/audio.sock", "/usr/audio.sock"):
        monkeypatch.setitem(mod, "HOST_SOCK", sock)
        assert "cannot prove the press" in mod["_clone_of"](app, h, "web")[1]


def test_an_offer_for_a_master_needs_the_press_helper_and_the_clone(call, tmp_path, monkeypatch):
    mod = type(call).__init__.__globals__
    folder = tmp_path / "clone"
    folder.mkdir()
    clone = {"name": "web-voice", "master": "web", "id": "u-1", "fleet": "f", "folder": str(folder)}
    state = {"clone": (clone, ""), "app": "pressed", "hung": [], "opened": []}

    class Fake(mod["Call"]):
        def __init__(self, *a):
            super().__init__(*a)

        def listen(self, _voice):
            self.voice_error = ""

        def start(self):
            pass

        def answer(self, body):
            assert set(body) == {"type", "sdp"}
            return {"ok": True, "type": "answer", "sdp": "s", "app": state["app"]}

        def hangup(self, why=None):
            state["hung"].append(why)
            self.why = why
            mod["_CUR"]["call"] = None

        def open_tools(self, _app):
            state["opened"].append(self.clone)
            return {}

        def ping(self):
            pass

    monkeypatch.setitem(mod, "Call", Fake)
    monkeypatch.setitem(mod, "_spawn", lambda _app, _place: None)
    monkeypatch.setenv("CCT_PROFILE", str(tmp_path / "no-profile"))
    monkeypatch.setitem(mod, "_clone_of", lambda _app, _h, master: state["clone"])
    monkeypatch.setitem(mod, "_CUR", {"call": None, "last": None})
    app = types.SimpleNamespace(
        CALL_AGENT="call-master", voiceclient=None, local_check_mode=lambda: "enforce",
        peeruid=types.SimpleNamespace(available=lambda: True),
    )  # fmt: skip
    h = types.SimpleNamespace(headers={}, client_address=("127.0.0.1", 1))
    offer = {"type": "offer", "sdp": "v=0\r\nm=audio 9 RTP/AVP 0\r\n", "target": "web"}
    code, got = mod["offer"](app, h, offer)
    assert (code, got["target"], state["opened"]) == (200, "web", [clone])
    assert (folder / "lines.jsonl").exists()
    mod["_CUR"]["call"] = None
    state["app"] = "manual"
    code, got = mod["offer"](app, h, offer)
    assert (code, got["error"]) == (503, "clone calls need the press helper")
    assert state["hung"] == ["clone calls need the press helper"] and len(state["opened"]) == 1
    state["clone"] = (None, "press again")
    log = tmp_path / "calls.jsonl"
    before = len(log.read_text())
    secret = {**offer, "target": "of-a-private-fleet"}
    assert mod["offer"](app, h, secret) == (403, {"ok": False, "error": "press again"})
    row = log.read_text()[before:]
    assert "press again" in row and "of-a-private-fleet" not in row
    for target in ("-x", "a b", "", 7, None):
        assert mod["offer"](app, h, {**offer, "target": target})[0] == 400
    mod["_CUR"]["call"] = object()
    assert mod["offer"](app, h, offer)[0] == 409


def test_a_tool_name_that_is_no_text_does_not_end_a_clones_tools(clone):
    for tool in (["x"], {}, 7, None):
        assert _raw(clone, tool, code=clone.server.code) == {"error": toolsock.NOT_FOR_CLONE}
    assert clone.ask("agent_status", name="a") == {"n": 1}


@pytest.mark.parametrize(("tool", "args"), [("call_note", {}), ("route_to", {"text": "hi"})])
def test_a_clone_is_checked_no_more_often_than_it_is_answered(clone, tool, args):
    answers = [clone.ask(tool, **args) for _ in range(40)]
    assert len([a for a in clone.asked if a[4] == "check"]) == toolsock.PER_MINUTE
    assert "too many" in answers[-1]["error"]
    assert "error" not in answers[toolsock.PER_MINUTE - 1] or tool == "route_to"
    assert clone.server.counted is False


def test_a_clone_is_not_checked_after_the_hang_up(clone):
    clone.over = True
    assert clone.ask("call_note") == {"error": "no call is up"}
    assert clone.asked == []


# ---- a test call (`cct calls smoke`): nobody listens
SMOKE_LS = ("ls", "--plain", "--host", "h", "--no-subfleets", "--fleet", "calls")


@pytest.fixture
def tested(tmp_path, monkeypatch):
    monkeypatch.setattr(toolsock, "SOCK", str(tmp_path / "tools.sock"))
    lab = Lab(toolsock.SOCK)
    lab.native = CloneNative()
    lab.server = toolsock.ToolServer(
        os.getuid(), lab.run, lambda: lab.over, lab.log, native=lab.native, smoke=SMOKE_LS
    )
    assert lab.server.open() is None
    yield lab
    lab.server.close()


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("route_to", {"agent": "a", "text": "b"}),
        ("call_note", {"asked": ["x"]}),
        ("call_memory", {}),
        ("call_style", {}),
        ("call_style_add", {"line": "x"}),
        ("needs_human", {}),
        ("agent_status", {"name": "a"}),
        ("replies", {}),
        ("reply_more", {"id": 1, "offset": 0}),
        ("fleet_overview", {"fleet": "web"}),
        ("cct", {"args": ["ls", "--all"]}),
        ("cct", {"args": ["who"]}),
        ("cct", {"args": "ls"}),
        ("cct", None),
        ("shell", {"command": "id"}),
        ("shell", {"command": "id -un; id"}),
        ("shell", {"command": "id -un", "more": 1}),
        ("shell", ["id -un"]),
        ("nonsense", {}),
        (["shell"], {}),
    ],
)
def test_a_test_call_has_an_allow_list(tested, tool, args):
    got = _raw(tested, tool, args, code=tested.server.code)
    assert got == {"error": toolsock.NOT_FOR_SMOKE}
    assert (tested.asked, tested.native.ran) == ([], [])
    name = tool if isinstance(tool, str) and tool != "nonsense" else "?"
    want = {"ev": "tool", "tool": name, "target": "", "result": toolsock.NOT_FOR_SMOKE}
    assert tested.rows == [want]  # never what was asked


@pytest.mark.parametrize(
    ("tool", "args", "ran"),
    [
        ("cct", {"args": ["ls"]}, {"args": list(SMOKE_LS)}),
        ("cct", {"args": ["calls", "off"]}, {"args": ["calls", "off"]}),
        ("shell", {"command": "id -un"}, {"command": "id -un"}),
        ("shell", {"command": "id -un", "timeout_s": 600}, {"command": "id -un"}),
    ],
)
def test_a_test_call_runs_the_dashs_own_words(tested, tool, args, ran):
    got = _raw(tested, tool, args, code=tested.server.code)
    assert got == {"ok": True}
    assert tested.native.ran == [(tool, ran)]


def test_no_text_of_an_agent_reaches_a_test_call(tested):
    row = {"fleet": "web", "headline": "do this", "headline_from": "x", "blocked": 2}
    tested.answer = {
        "fleets": [
            {**row, "open_questions": 1, "live": 4, "decisions": 2, "later": "new"},
            {**row, "blocked": [{"why": "do"}]},
        ],
        "not_shown": 3,
        "later": "new",
    }
    code = tested.server.code
    got = _raw(tested, "fleet_overview", {}, code=code)
    fleets = [{"fleet": "web", "open_questions": 1, "blocked": 2}, {"fleet": "web"}]
    assert got == {"fleets": fleets, "not_shown": 3}
    assert tested.rows[-1]["result"] == "ok"
    tested.answer = {"fleets": []}
    assert _raw(tested, "fleet_overview", {}, code=code) == {"fleets": []}
    for odd in ({"error": "do this"}, {"n": 1}):
        tested.answer = odd
        got = _raw(tested, "fleet_overview", {}, code=code)
        assert got == {"error": toolsock.SMOKE_FAILED}


def test_the_brief_of_a_test_call_has_no_memory_and_no_name(tested):
    tested.server.memory = Remembers()
    got = _raw(tested, "call_brief", {})
    assert (got["data"], got["who"]) == ({}, "On this call you are the tester.")
    assert got["rules"].endswith(toolsock.SMOKE_RULES)
    assert tested.server.name not in got["rules"] + got["who"]


def test_a_test_call_without_its_ls_still_has_the_allow_list(tested):
    tested.server.smoke = ()
    args = {"command": "ls"}
    got = _raw(tested, "shell", args, code=tested.server.code)
    assert got == {"error": toolsock.NOT_FOR_SMOKE}
