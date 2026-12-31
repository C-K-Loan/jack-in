"""`cct peek` shows prose by default: per engine from the transcript, never the screen."""

import io
import json
import os
import sqlite3
from types import SimpleNamespace

import pytest

from cct import cli, mapping, mcp, peek, peekprose
from cct.config import Config
from cct.errors import CctError
from cct.jsonio import write_json_atomic

SCREEN = "SCREEN-ONLY esc to interrupt\n❯\n"
SAID = "I fixed it.\n```python\nSECRET_CODE = 1\n```\nDone."
TS = "2026-12-24T10:00:00Z"


class FakeTmux:
    def has_session(self, _name):
        return True

    def capture_pane(self, _name, **_kw):
        return SCREEN

    def window_activity(self, _name):
        return 0


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    home = str(tmp_path)
    monkeypatch.setenv("HOME", home)
    monkeypatch.delenv("CCT_DASH_PRIVATE", raising=False)
    env = {"HOME": home, "CCT_DIR": f"{home}/.cct", "CCT_MAP_DIR": f"{home}/map"}
    return Config.from_env(env)


def _write(path, rows):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.writelines(json.dumps(r) + "\n" for r in rows)


def _claude_rows(text=SAID):
    tool = {"type": "tool_use", "name": "Bash", "input": {"command": "TOOL-CALL"}}
    result = {"type": "tool_result", "content": "TOOL-OUTPUT"}
    return [
        {"type": "user", "uuid": "u1", "timestamp": TS, "message": {"content": "USER-ASK"}},
        {
            "type": "assistant",
            "uuid": "a1",
            "timestamp": TS,
            "message": {"content": [{"type": "text", "text": text}, tool]},
        },
        {"type": "user", "uuid": "u2", "timestamp": TS, "message": {"content": [result]}},
    ]


def _peek(cfg, name, **kw):
    out = io.StringIO()
    world = SimpleNamespace(tmux=FakeTmux())
    assert peek.peek(cfg, world, name, out=out, **kw) == 0
    return out.getvalue()


def _agent(cfg, name, engine, uuid=""):
    row = {"name": name, "engine": engine, "uuid": uuid, "cwd": f"{cfg.home}/proj"}
    write_json_atomic(mapping.path(cfg, name), row)


def _assert_prose_only(shown):
    assert "I fixed it." in shown and "Done." in shown and "[code omitted: 1 lines]" in shown
    for hidden in ("SECRET_CODE", "TOOL-CALL", "TOOL-OUTPUT", "USER-ASK", "SCREEN-ONLY"):
        assert hidden not in shown


def _claude(cfg, name, text=SAID, uuid="11111111-1111-1111-1111-111111111111"):
    _agent(cfg, name, "claude", uuid)
    root = peekprose.transcripts.projects_root(cfg)
    _write(f"{root}/-proj/{uuid}.jsonl", _claude_rows(text))


def test_claude_default_is_prose_and_full_is_the_terminal(cfg):
    _claude(cfg, "c")
    shown = _peek(cfg, "c")
    _assert_prose_only(shown)
    assert "agent messages (claude transcript)" in shown and "cct peek c --full" in shown
    assert f"● {TS}" in shown
    full = _peek(cfg, "c", full=True)
    assert "── terminal (last 14 lines) " in full and "SCREEN-ONLY" in full
    assert "── recent messages" in full and "I fixed it." not in full and "prose" not in full
    data = json.loads(_peek(cfg, "c", as_json=True))
    assert data["view"] == "prose" and data["source"] == "claude transcript"
    assert data["recent"] == [] and "note" not in data
    _assert_prose_only("\n".join(data["lines"]))
    old = json.loads(_peek(cfg, "c", as_json=True, full=True))
    assert "view" not in old and old["lines"] == ["SCREEN-ONLY esc to interrupt", "❯"]


def test_line_count_takes_the_newest_lines(cfg):
    _claude(cfg, "c", text="one\n\ntwo\nthree")
    assert json.loads(_peek(cfg, "c", as_json=True, lines=2))["lines"] == ["  two", "  three"]
    assert peekprose.Prose([{"ts": "t", "text": "x"}]).lines(0) == []


def test_codex(cfg):
    uuid = "22222222-2222-2222-2222-222222222222"
    _agent(cfg, "x", "codex", uuid)

    def msg(role, text):
        content = [{"type": "output_text", "text": text}]
        payload = {"type": "message", "role": role, "content": content}
        return {"type": "response_item", "timestamp": TS, "payload": payload}

    call = {"type": "function_call", "name": "shell", "arguments": '{"cmd": "TOOL-CALL"}'}
    out = {"type": "function_call_output", "output": "TOOL-OUTPUT"}
    rows = [msg("user", "USER-ASK"), msg("assistant", SAID)]
    rows += [{"type": "response_item", "timestamp": TS, "payload": p} for p in (call, out)]
    _write(f"{cfg.codex_dir}/sessions/2026/12/24/rollout-2026-12-24-{uuid}.jsonl", rows)
    shown = _peek(cfg, "x")
    _assert_prose_only(shown)
    assert "codex rollout" in shown


def test_store_engine_qwen(cfg):
    uuid = "33333333-3333-3333-3333-333333333333"
    _agent(cfg, "q", "qwen", uuid)
    rows = [
        {"type": "user", "uuid": "u", "message": {"parts": [{"text": "USER-ASK"}]}},
        {"type": "assistant", "uuid": "a", "message": {"parts": [{"text": SAID}]}},
    ]
    _write(f"{cfg.home}/.qwen/projects/-p/chats/{uuid}.jsonl", rows)
    shown = _peek(cfg, "q")
    _assert_prose_only(shown)
    assert "qwen session store" in shown


def test_view_engine_opencode(cfg):
    _agent(cfg, "o", "opencode", "ses_abc")
    db = f"{cfg.home}/.local/share/opencode/opencode.db"
    os.makedirs(os.path.dirname(db))
    con = sqlite3.connect(db)
    con.executescript(
        "create table message(id text, session_id text, time_created int, data text);"
        "create table part(id text, message_id text, session_id text, time_created int, data text);"
    )
    for mid, role, when, parts in (
        ("m1", "user", 1, [{"type": "text", "text": "USER-ASK"}]),
        (
            "m2",
            "assistant",
            2,
            [
                {"type": "text", "text": SAID},
                {"type": "tool", "tool": "bash", "state": {"input": {"command": "TOOL-CALL"}}},
            ],
        ),
    ):
        con.execute(
            "insert into message values(?,?,?,?)",
            (mid, "ses_abc", when, json.dumps({"role": role})),
        )
        for i, part in enumerate(parts):
            con.execute(
                "insert into part values(?,?,?,?,?)",
                (f"{mid}p{i}", mid, "ses_abc", when, json.dumps(part)),
            )
    con.commit()
    con.close()
    shown = _peek(cfg, "o")
    _assert_prose_only(shown)
    assert "opencode session store" in shown


@pytest.mark.parametrize(
    ("engine", "uuid", "reason"),
    [
        ("dummy", "d", "the dummy engine has no transcript cct can parse"),
        ("claude", "", "no claude transcript found for this session (yet)"),
        ("gemini", "nope", "no gemini session store found for this session (yet)"),
    ],
)
def test_fallback_says_so_and_shows_nothing(cfg, engine, uuid, reason):
    _agent(cfg, "n", engine, uuid)
    shown = _peek(cfg, "n")
    assert f"nothing to show: {reason}" in shown and "SCREEN-ONLY" not in shown
    data = json.loads(_peek(cfg, "n", as_json=True))
    assert data["lines"] == [] and data["note"] == reason and "source" not in data


def test_crush_has_no_known_session_so_no_store_is_opened(cfg, monkeypatch):
    # FIX 1: with no session id it would read the newest session of the folder, maybe another's
    opened = []
    monkeypatch.setattr(peekprose, "_find", lambda *a: opened.append(a))
    _agent(cfg, "cr", "crush")
    assert "the crush engine has no transcript cct can parse" in _peek(cfg, "cr")
    assert opened == []


def test_a_timestamp_cannot_carry_terminal_output(cfg):
    _agent(cfg, "c", "claude", "11111111-1111-1111-1111-111111111111")
    rows = _claude_rows()
    rows[1]["timestamp"] = "\x1b[31mred\nFORGED \ud800" + "x" * 80
    root = peekprose.transcripts.projects_root(cfg)
    _write(f"{root}/-proj/11111111-1111-1111-1111-111111111111.jsonl", rows)
    data = json.loads(_peek(cfg, "c", as_json=True))
    head = data["lines"][0]
    assert "\x1b" not in head and "\n" not in head and len(head) <= 2 + 40
    shown = _peek(cfg, "c")  # without --json: what print() has to take
    assert "FORGED ?" in shown.encode("utf-8").decode() and "\x1b[31m" not in shown


def test_a_transcript_that_cannot_be_parsed_keeps_the_rest_of_the_view(cfg, monkeypatch):
    _claude(cfg, "c")
    root = peekprose.transcripts.projects_root(cfg)
    with open(f"{root}/-proj/11111111-1111-1111-1111-111111111111.jsonl", "a") as fh:
        fh.write("5\n")
    assert "could not be parsed (" in _peek(cfg, "c")

    def broken(_stem):
        raise ImportError("no parser")

    monkeypatch.setattr(peekprose, "_load", broken)
    shown = _peek(cfg, "c")
    assert "could not be parsed (ImportError)" in shown and "idle" in shown


def test_a_transcript_without_agent_prose(cfg):
    _claude(cfg, "c", text="   ")
    data = json.loads(_peek(cfg, "c", as_json=True))
    assert data["note"] == "no message from the agent in its claude transcript yet"
    assert data["source"] == "claude transcript" and data["lines"] == []


def test_the_tail_grows_past_a_run_of_tool_output(cfg, monkeypatch):
    monkeypatch.setattr(peekprose, "_CAPS", (300, 100_000))
    _claude(cfg, "c")
    assert "I fixed it." in _peek(cfg, "c")
    monkeypatch.setattr(peekprose, "_CAPS", (300,))
    assert "nothing to show" in _peek(cfg, "c")


def test_unreadable_transcript_and_missing_dash(cfg, monkeypatch):
    _claude(cfg, "c")

    def gone(_path):
        raise PermissionError("no")

    monkeypatch.setattr(peekprose.os.path, "getsize", gone)
    assert "could not be read (PermissionError)" in _peek(cfg, "c")
    monkeypatch.setattr(peekprose, "_DASH", f"{cfg.home}/nowhere")
    assert "has no dash/ folder" in _peek(cfg, "c")


def test_private_fleet_is_refused_in_both_views(cfg, monkeypatch):
    def refuse(*_a):
        raise CctError("private agent: content not shown", 2)

    monkeypatch.setattr(peek.privacy, "refuse", refuse)
    for full in (True, False):
        with pytest.raises(CctError):
            _peek(cfg, "c", full=full)


@pytest.mark.parametrize(
    ("text", "want"),
    [
        ("a\n~~~\nx\ny\n~~~\nb", "a\n[code omitted: 2 lines]\nb"),
        ("a\n````\n```\nx\n````\nb", "a\n[code omitted: 2 lines]\nb"),
        ("a\n```\nx\n```py\ny", "a\n[code omitted: 3 lines]"),
        ("a\x1b[31mred\x07", "ared"),
        ("a\ud800b", "a?b"),
    ],
)
def test_strip_code(text, want):
    assert peekprose.strip_code(text) == want


@pytest.mark.parametrize("flag", ["--full", "--code"])
def test_cli_flags_reach_peek_and_cross_a_hop(cfg, monkeypatch, flag):
    seen, sent = [], []
    monkeypatch.setattr(peek, "peek", lambda *_a, **kw: seen.append(kw) or 0)
    monkeypatch.setattr(cli, "_relay", lambda _c, t, _n, *args: sent.append(args) or (None, t))
    cli.cmd_peek(cfg, ["a", flag])
    cli.cmd_peek(cfg, ["a", "7", "--json", flag])
    cli.cmd_peek(cfg, ["a"])
    assert [(k["full"], k["lines"], k["as_json"]) for k in seen] == [
        (True, None, False),
        (True, 7, True),
        (False, None, False),
    ]
    # flags go after the line count: an older peer ignores a trailing word
    assert sent[0] == ("peek", "--", "{}", "--full")
    assert sent[1] == ("peek", "--", "{}", "7", "--json", "--full")
    assert sent[2] == ("peek", "--", "{}")


def test_mcp_peek_is_prose_unless_full():
    assert mcp._argv_peek({"name": "a"}) == ["peek", "--json", "--", "a"]
    assert mcp._argv_peek({"name": "a", "full": True}) == ["peek", "--json", "--full", "--", "a"]


def test_cli_needs_a_name(cfg):
    with pytest.raises(CctError, match=r"usage: cct peek <name> \[lines\] \[--full\]"):
        cli.cmd_peek(cfg, ["--full"])
