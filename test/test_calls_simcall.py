"""A "sim" call (plugins/calls/simcall.py): a test call that may act on two dummy agents only.

The tool server on a throwaway socket with a fake cct; the check of the names on a throwaway HOME
and CCT_DIR. Nothing here starts an engine, a session or a call.
"""

import json
import os
import subprocess
import types

import pytest
from conftest import as_host
from test_calls_toolsock import CloneNative, Lab, _raw

from cct import mapping as mapping_mod
from cct import orgs, privacy
from cct.config import Config
from cct.jsonio import write_json_atomic
from plugins.calls import dash, native, simcall, switch, toolsock

LS = ("ls", "--plain", "--host", "h", "--no-subfleets", "--fleet", "jsim")
NO = {"error": toolsock.NOT_FOR_SMOKE}


class Runs(CloneNative):
    """native.Native, but nothing runs: `answer` is what cct would have said."""

    caller = simcall.CALLER

    def __init__(self):
        super().__init__()
        self.answer = {"exit_code": 0, "output": "text of an agent"}

    def run(self, tool, args, _over):
        self.ran.append((tool, args))
        return dict(self.answer), {"rc": self.answer.get("exit_code")}


@pytest.fixture
def sim(tmp_path, monkeypatch):
    monkeypatch.setattr(toolsock, "SOCK", str(tmp_path / "tools.sock"))
    lab = Lab(toolsock.SOCK)
    lab.native, lab.checked, lab.says = Runs(), [], {}

    def cct(argv, seconds):
        if argv[:3] != ["calls", "tool", "--sim"]:
            return lab.run(argv, seconds)
        assert seconds == simcall.CHECK_S
        lab.checked.append(argv[3])
        if isinstance(lab.says, Exception):
            raise lab.says
        out = {"ok": True, "agent": argv[3], **lab.says}
        return subprocess.CompletedProcess(argv, out.pop("rc", 0), json.dumps(out.get("raw", out)))

    acts = simcall.Acts(lab.native, cct)
    lab.server = toolsock.ToolServer(
        os.getuid(), cct, lambda: lab.over, lab.log, native=lab.native, smoke=LS, sim=acts
    )
    assert lab.server.open() is None
    lab.cct = lambda *words: _raw(lab, "cct", {"args": list(words)}, code=lab.server.code)
    yield lab
    lab.server.close()


@pytest.mark.parametrize(
    ("words", "ran", "said"),
    [
        (["send", "jsim-one", "Go, please."], ["send", "--", "jsim-one", "Go, please."], "sent"),
        (["send", "jsim-two", "--high"], ["send", "--", "jsim-two", "--high"], "sent"),
        (["kill", "jsim-one"], ["kill", "jsim-one"], "stopped"),
        (["restart", "jsim-two"], ["restart", "jsim-two"], "restarted"),
    ],
)  # fmt: skip
def test_it_acts_on_the_two_dummies_and_answers_in_our_words(sim, words, ran, said):
    assert sim.cct(*words) == {"result": said}
    assert (sim.checked, sim.native.ran) == ([words[1]], [("cct", {"args": ran})])
    assert [r["result"] for r in sim.rows] == ["started", "ok"]


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("shell", {"command": "id -un"}),
        ("shell", {"command": "cct kill jsim-one"}),
        ("route_to", {"agent": "jsim-one", "text": "x"}),
        ("call_note", {"asked": ["x"]}),
        ("fleet_overview", {"fleet": "jsim"}),
        ("cct", {"args": ["peek", "jsim-one"]}),
        ("cct", {"args": ["kill", "web-dev"]}),
        ("cct", {"args": ["kill", "JSIM-ONE"]}),
        ("cct", {"args": ["kill", "jsim-one "]}),
        ("cct", {"args": ["kill", "jsim-one\n"]}),
        ("cct", {"args": ["kill", "host:jsim-one"]}),
        ("cct", {"args": ["kill", "jsim-caller"]}),
        ("cct", {"args": ["kill"]}),
        ("cct", {"args": ["kill", "jsim-one", "jsim-two"]}),
        ("cct", {"args": ["restart", "jsim-one", "--fresh"]}),
        ("cct", {"args": ["send", "jsim-one"]}),
        ("cct", {"args": ["send", "jsim-one", " "]}),
        ("cct", {"args": ["send", "jsim-one", "a\nb"]}),
        ("cct", {"args": ["send", "jsim-one", "$(id)"]}),
        ("cct", {"args": ["send", "jsim-one", "ä"]}),
        ("cct", {"args": ["send", "jsim-one", "x" * 201]}),
        ("cct", {"args": ["send", "--high", "jsim-one", "x"]}),
        ("cct", {"args": ["kill", 5]}),
        ("cct", {"args": "kill jsim-one"}),
        ("cct", {"args": ["kill", "jsim-one"], "more": 1}),
        ("cct", None),
    ],
)
def test_everything_else_is_refused_and_nothing_is_looked_up(sim, tool, args):
    assert _raw(sim, tool, args, code=sim.server.code) == NO
    assert (sim.checked, sim.native.ran) == ([], [])
    assert sim.rows == [{"ev": "tool", "tool": tool, "target": "", "result": NO["error"]}]


def test_it_lists_its_own_fleet_and_can_end_the_call(sim):
    assert simcall.ls("h") == LS
    sim.cct("ls")
    sim.cct("calls", "off")
    assert sim.native.ran == [("cct", {"args": list(LS)}), ("cct", {"args": ["calls", "off"]})]
    assert sim.checked == []


def test_a_smoke_call_still_cannot_act(sim):
    sim.server.sim = None
    assert sim.cct("send", "jsim-one", "x") == NO
    assert sim.native.ran == []


@pytest.mark.parametrize(
    ("says", "why"),
    [
        ({"ok": False}, "refused: it is not an agent of this test"),
        ({"ok": 1}, "refused: it is not an agent of this test"),
        ({"agent": "jsim-two"}, "refused: it is not an agent of this test"),
        ({"rc": 1}, "refused: cct could not check this agent"),
        ({"raw": ["ok"]}, "refused: cct could not check this agent"),
        (OSError("gone"), "refused: cct could not check this agent"),
        (subprocess.TimeoutExpired("cct", 9), "refused: cct could not check this agent"),
    ],
)
def test_without_a_clear_yes_nothing_runs(sim, says, why):
    sim.says = says
    assert sim.cct("kill", "jsim-one") == {"error": why}
    assert sim.native.ran == []
    assert sim.rows[-1]["result"] == why
    assert sim.server.sim.left == simcall.ACTS


def test_the_fifth_action_is_refused(sim):
    for _ in range(4):
        assert sim.cct("kill", "jsim-one") == {"result": "stopped"}
    assert sim.cct("restart", "jsim-one") == {"error": "refused: a test call acts 4 times at most"}
    assert len(sim.native.ran) == 4


@pytest.mark.parametrize(
    ("verb", "code", "answer"),
    [
        ("send", 5, {"result": "sent, not confirmed: do not send it again"}),
        ("send", 2, {"error": "refused: send did not work"}),
        ("send", 8, {"result": "held at the agent, not read yet: do not send it again"}),
        ("send", 9, {"result": "queued: do not send it again"}),
        ("kill", 5, {"error": "failed: kill did not finish cleanly, do not try it again"}),
        ("restart", 1, {"error": "failed: restart did not finish cleanly, do not try it again"}),
        ("send", None, {"error": "unknown: send was cut off, do not try it again"}),
    ],
)
def test_a_command_that_failed_says_so_without_ccts_words(sim, verb, code, answer):
    sim.native.answer = {"exit_code": code, "output": "text of an agent"}
    assert sim.cct(verb, "jsim-one", *(["x"] if verb == "send" else [])) == answer


def test_an_unregistered_caller_gets_no_command(sim):
    sim.answer = {"error": "no agent of that name on this computer"}
    assert sim.cct("kill", "jsim-one") == sim.answer
    assert (sim.asked, sim.native.ran) == (
        [["calls", "tool", "agent_status", '{"name": "jsim-caller"}']],
        [],
    )


def test_its_brief_has_its_own_rules(sim):
    got = _raw(sim, "call_brief", {})
    assert got["rules"] == toolsock.BRIEF_RULES + simcall.RULES
    assert got["data"] == {}
    assert "Never use a shell" in got["rules"]


def test_a_mode_needs_a_ticket_and_there_is_one_mode():
    offer = {"type": "offer", "sdp": "v=0\r\nm=audio 9 UDP/TLS/RTP/SAVPF 111\r\n"}
    app = types.SimpleNamespace(
        CALL_AGENT="call-master",
        local_check_mode=lambda: "enforce",
        peeruid=types.SimpleNamespace(available=lambda: True),
    )
    for more in ({"mode": "sim"}, {"mode": "all", "smoke": "x"}, {"mode": True, "smoke": "x"}):
        got = dash.offer(app, None, {**offer, **more})
        assert got == (400, {"ok": False, "error": "unknown mode"})


def test_its_commands_run_as_an_agent():
    env = native.environment(simcall.CALLER)
    assert (env["CCT_SEND_ORIGIN"], env["AI_AGENT"]) == ("jsim-caller", "cct-call")


# ---- the names, as cct checks them right before a command
@pytest.fixture
def cfg(tmp_path, own, monkeypatch):
    own(CCT_HUMAN="alex")
    c = Config.from_env(
        {
            "HOME": str(tmp_path),
            "CCT_DIR": str(tmp_path / "cct"),
            "CCT_PROFILE": "/nonexistent/calls-simcall-test-profile",
            "CCT_HOST": "here",
            "CCT_TMUX_SOCKET": "cct-test-calls-simcall-no-server",
        }
    )
    as_host(monkeypatch, str(tmp_path / "account"), {**c.process_env, "CCT_HUMAN": "alex"})
    orgs.add_fleet(c, "Org", "jsim", create_org=True)
    for name in (*simcall.AGENTS, simcall.CALLER):
        _record(c, name)
    return c


def _record(cfg, name, **more):
    row = {"name": name, "fleet": "jsim", "engine": "dummy", "uuid": "u-" + name, **more}
    write_json_atomic(mapping_mod.path(cfg, name), row)


def _asked(cfg, capsys, name):
    assert switch.command(cfg, ["tool", "--sim", name]) == 0
    return json.loads(capsys.readouterr().out)


def test_the_two_dummies_are_allowed(cfg, capsys):
    for name in simcall.AGENTS:
        assert _asked(cfg, capsys, name) == {"ok": True, "agent": name}


@pytest.mark.parametrize(
    "more", [{"engine": "claude"}, {"engine": ""}, {"fleet": "web"}, {"host": "elsewhere"}]
)
@pytest.mark.parametrize("who", ["jsim-one", "jsim-caller"])
def test_a_record_that_does_not_fit_is_refused(cfg, capsys, who, more):
    _record(cfg, who, **more)
    assert who in _asked(cfg, capsys, "jsim-one")["error"]


def test_other_names_are_refused_whatever_their_record_says(cfg, capsys):
    _record(cfg, "web-dev")
    for name in ("web-dev", "JSIM-ONE", "jsim-one ", "jsim-caller", ""):
        assert _asked(cfg, capsys, name) == {"error": "not a name of the test"}


def test_no_record_and_a_broken_one_are_refused(cfg, capsys):
    with open(mapping_mod.path(cfg, "jsim-one"), "w") as fh:
        fh.write("{")
    assert _asked(cfg, capsys, "jsim-one") == {"error": "jsim-one has no record here"}
    os.rename(mapping_mod.path(cfg, "jsim-two"), str(cfg.cct_dir) + "/aside")
    assert _asked(cfg, capsys, "jsim-two") == {"error": "jsim-two has no record here"}


def test_a_private_fleet_is_refused(cfg, capsys, monkeypatch):
    monkeypatch.setattr(privacy, "hidden", lambda *_a, **_k: True)
    assert _asked(cfg, capsys, "jsim-one") == {"error": "jsim-one is private"}


def test_a_dummy_that_may_be_any_program_is_refused(cfg):
    env = {**cfg.env, "CCT_ENGINE_CMD_DUMMY": "/bin/true"}
    other = Config.from_env(env)
    assert simcall.why_not(other, "jsim-one").startswith("CCT_ENGINE_CMD_DUMMY is set")
