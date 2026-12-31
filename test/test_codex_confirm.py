"""A send to a codex agent is confirmed from the codex rollout (its real record shape).

Before: `payload_ran` read only claude's top-level `user` records, so every codex send ended rc 5
after ~26 s although the turn ran in under a second (measured 8 of 8 on codex 0.174.0).
"""

import json

from cct import transcripts

# Lines copied from a real codex 0.174.0 rollout (fields not read by cct trimmed).
TS = "2026-12-09T10:47:34.910Z"
ENV = {
    "timestamp": "2026-12-09T10:47:34.800Z",
    "type": "response_item",
    "payload": {
        "type": "message",
        "role": "user",
        "content": [{"type": "input_text", "text": "<environment_context>\n  <cwd>/w</cwd>\n"}],
    },
}


def _user(text, ts=TS):
    return {
        "timestamp": ts,
        "ordinal": 7,
        "type": "response_item",
        "payload": {
            "type": "message",
            "id": "msg_1",
            "role": "user",
            "content": [{"type": "input_text", "text": text}],
        },
    }


def _write(tmp_path, *recs):
    p = tmp_path / "rollout-2026-12-09T11-46-58-01a25a69-e3e5-7a90-89bd-c3ed9384d7d4.jsonl"
    p.write_text("\n".join(json.dumps(r, separators=(",", ":")) for r in recs) + "\n")
    return str(p)


def test_cdx_01_a_codex_user_message_confirms_the_payload(tmp_path):
    want = "[from cct-experiments-manager] single NONCEcxn0000"
    jf = _write(tmp_path, ENV, _user(want))
    since = transcripts._iso_epoch(TS) - 5
    assert transcripts.payload_ran(jf, want, since)
    assert transcripts.payload_ran(jf, want + "\n", since)  # the engine records it trimmed


def test_cdx_02_only_a_newer_user_message_with_that_exact_text_counts(tmp_path):
    want = "[from a] hello NONCE1"
    since = transcripts._iso_epoch(TS)
    old = _write(tmp_path, _user(want, "2026-12-09T10:00:00.000Z"))
    assert not transcripts.payload_ran(old, want, since)  # an older identical message
    other = _write(tmp_path, ENV, _user("something else"))
    assert not transcripts.payload_ran(other, want, since - 60)


def test_cdx_03_assistant_tool_and_malformed_records_never_confirm(tmp_path):
    want = "[from a] NONCE2"
    asst = _user(want)
    asst["payload"]["role"] = "assistant"
    tool = _user(want)
    tool["payload"]["type"] = "function_call_output"
    blocks = _user(want)
    blocks["payload"]["content"] = [{"type": "output_text", "text": want}, "junk"]
    nolist = _user(want)
    nolist["payload"]["content"] = want
    bad = {"timestamp": TS, "type": "response_item", "payload": "user"}
    jf = _write(tmp_path, asst, tool, blocks, nolist, bad)
    assert not transcripts.payload_ran(jf, want, transcripts._iso_epoch(TS) - 5)


def test_cdx_04_the_claude_shapes_still_confirm_and_other_records_do_not(tmp_path):
    claude = {"type": "user", "timestamp": TS, "message": {"content": "[from a] claude NONCE3"}}
    queued = {
        "type": "attachment",
        "timestamp": TS,
        "attachment": {"type": "queued_command", "prompt": "[from a] queued NONCE4"},
    }
    other = {"type": "event_msg", "timestamp": TS, "payload": {"type": "task_started"}}
    jf = _write(tmp_path, other, claude, queued)
    since = transcripts._iso_epoch(TS) - 5
    assert transcripts.payload_ran(jf, "[from a] claude NONCE3", since)
    assert transcripts.payload_ran(jf, "[from a] queued NONCE4", since)
    assert not transcripts.payload_ran(jf, "task_started", since)
    assert transcripts._ran_text(other) == ""


SID = "01a25a69-e3e5-7a90-89bd-c3ed9384d7d4"
TEXT = "[from cct-experiments-manager] single NONCEcxn0000"


def _codex_home(tmp_path, history=(), rollout=True):
    from types import SimpleNamespace

    home = tmp_path / ".codex"
    day = home / "sessions" / "2026" / "12" / "09"
    day.mkdir(parents=True)
    if rollout:
        (day / f"rollout-2026-12-09T11-46-58-{SID}.jsonl").write_text(
            json.dumps(_user(TEXT)) + "\n"
        )
    rows = [json.dumps({"session_id": s, "ts": 1796813254, "text": t}) for s, t in history]
    (home / "history.jsonl").write_text("\n".join(rows) + "\n")
    return SimpleNamespace(codex_dir=str(home))


def test_cdx_05_a_first_send_finds_the_rollout_from_codex_history(tmp_path):
    from cct import messaging

    cfg = _codex_home(tmp_path, [(SID, TEXT)])
    found = messaging._codex_first_prompt_file(cfg, {"engine": "codex", "uuid": ""}, TEXT + "\n")
    assert found and found.endswith(f"{SID}.jsonl")
    assert transcripts.payload_ran(found, TEXT, transcripts._iso_epoch(TS) - 5)


def test_cdx_06_no_guess_when_the_id_is_known_missing_or_ambiguous(tmp_path):
    from cct import messaging

    first = messaging._codex_first_prompt_file
    cfg = _codex_home(tmp_path, [(SID, TEXT)])
    assert first(cfg, {"engine": "claude", "uuid": ""}, TEXT) is None  # not codex
    assert first(cfg, {"engine": "codex", "uuid": "abc"}, TEXT) is None  # id already known
    assert first(cfg, None, TEXT) is None
    assert first(cfg, {"engine": "codex"}, "never typed") is None  # no history row
    two = _codex_home(tmp_path / "two", [(SID, TEXT), ("other-session-id", TEXT)])
    assert first(two, {"engine": "codex"}, TEXT) is None  # a repeated prompt is undecidable
    gone = _codex_home(tmp_path / "gone", [(SID, TEXT)], rollout=False)
    assert first(gone, {"engine": "codex"}, TEXT) is None  # history is ahead of the rollout


def test_cdx_07_the_verify_loop_confirms_a_first_send_that_has_no_id_yet(
    iso, monkeypatch, tmp_path
):
    import dataclasses
    import types

    from cct import config, messaging

    home = _codex_home(tmp_path, [(SID, TEXT)])
    cfg = dataclasses.replace(
        config.Config.from_env(dict(iso.env)), codex_dir=home.codex_dir, send_verify_timeout=1.0
    )
    monkeypatch.setattr(messaging, "_die_if_dead", lambda *a: None)
    monkeypatch.setattr(
        messaging, "_transcript_file", lambda *a: None
    )  # no uuid, no transcript yet

    out, jf = messaging._verify_loop(
        cfg,
        types.SimpleNamespace(),
        "t",
        types.SimpleNamespace(),
        None,
        TEXT,
        0.0,
        {"engine": "codex"},
        ticker=types.SimpleNamespace(),
    )
    assert out == messaging.CONFIRMED and jf and jf.endswith(f"{SID}.jsonl")
