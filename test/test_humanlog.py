"""`cct human-log`: metadata-only rows for the human's messages; the chat-history-extract rule."""

import json
import os

import pytest

from cct import cli, humanlog, mapping, transcripts
from cct.config import Config
from cct.errors import CctError

pytestmark = pytest.mark.usefixtures("old_names")


def turn(uid, ts, content, **extra):
    return json.dumps(
        {"type": "user", "uuid": uid, "timestamp": ts, "message": {"content": content}, **extra}
    )


@pytest.fixture
def world(tmp_path, monkeypatch):
    env = {
        "HOME": str(tmp_path),
        "CCT_DIR": str(tmp_path / "cct"),
        "CCT_BUS": str(tmp_path / "bus.jsonl"),
        "CCT_DASH_SENDLOG": str(tmp_path / "dash.jsonl"),
    }
    cfg = Config.from_env(env)
    t = tmp_path / "t-a.jsonl"
    t.write_text(
        "\n".join(
            [
                turn("1", "2026-11-29T10:00:00Z", "fix the thing please"),  # pane
                turn("2", "2026-11-29T10:01:00Z", "[from cct-master] do X"),  # agent traffic
                turn(
                    "3", "2026-11-29T10:02:00Z", "[from oldhuman@windows] hi"
                ),  # counted from the bus
                turn("4", "2026-11-29T10:03:00Z", "[From OldHuman via Telegram] yo"),  # relay
                turn("5", "2026-11-29T10:04:00Z", [{"type": "text", "text": "ok go"}]),  # pane
                turn("6", "2026-11-29T10:05:00Z", "<task-notification>x"),
                turn("7", "2026-11-29T10:06:00Z", "tool", toolUseResult={"a": 1}),
                turn("8", "2026-11-29T10:07:00Z", "meta", isMeta=True),
                turn("1", "2026-11-29T10:08:00Z", "dup of 1"),  # fork copy: counted once
                turn("9", "2026-11-28T10:00:00Z", "yesterday"),
            ]
        )
    )
    os.utime(t, (1795999999, 1795999999))  # a transcript touched after the window
    monkeypatch.setattr(mapping, "load_all_listing", lambda _c, **_k: {"a": {"engine": "claude"}})
    monkeypatch.setattr(transcripts, "locate", lambda _c, _m: str(t))
    (tmp_path / "dash.jsonl").write_text(
        json.dumps({"ts": 1795946400, "name": "host-b:a", "rc": 0}) + "\n"  # 2026-11-29T10:00:00Z
        + json.dumps({"ts": 1795946500, "name": "a", "rc": 1}) + "\n"
    )  # fmt: skip
    (tmp_path / "bus.jsonl").write_text(
        json.dumps(
            {"ts": "2026-11-29T10:00:05Z", "from": "oldhuman@windows", "to": "a", "kind": "msg"}
        )
        + "\n"  # explained by the dash record (same minute)
        + json.dumps({"ts": "2026-11-29T11:00:00Z", "from": "oldhuman", "to": "a", "kind": "msg"})
        + "\n"
        + json.dumps({"ts": "2026-11-29T11:01:00Z", "from": "cct-master", "to": "a", "kind": "msg"})
        + "\n"
    )  # fmt: skip
    return cfg


def test_hlg_01_sources_and_the_extract_rule(world):
    got = humanlog.rows(world, "2026-11-29T00:00:00Z")
    by = [(r["ts"][11:19], r["source"]) for r in got]
    assert by == [
        ("10:00:00", "pane"),
        ("10:00:00", "dash"),
        ("10:03:00", "relay"),
        ("10:04:00", "pane"),
        ("11:00:00", "send-human"),
    ]
    assert {r["agent"] for r in got} == {"a"}


def test_hlg_02_rows_are_metadata_only(world):
    for r in humanlog.rows(world):
        assert set(r) == {
            "ts",
            "agent",
            "host",
            "source",
            "origin",
            "fleet",
            "org",
        }  # no text/lengths


def test_hlg_03_since_until_window(world):
    got = humanlog.rows(world, "2026-11-29T10:03:30Z", "2026-11-29T10:30:00Z")
    assert [r["source"] for r in got] == ["pane"]


def test_hlg_04_cli_json_and_bad_iso(world, capsys):
    assert cli.cmd_human_log(world, ["--json", "--since", "2026-11-29T10:03:30Z"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert [r["source"] for r in out][:1] == ["pane"]
    with pytest.raises(CctError, match="ISO timestamp"):
        cli.cmd_human_log(world, ["--since", "yesterday-ish"])


def test_hlg_05_registered_and_advertised():
    from cct import commands, version

    assert any(c.name == "human-log" for c in commands.COMMANDS)
    assert "human-log" in version.version_info()["features"]
    assert cli._DISPATCH["human-log"] == "cmd_human_log"


def test_hlg_06_origin_bench_and_harness_rows_are_left_out_unless_all(world, monkeypatch, tmp_path):
    from cct import orgs, ttl

    listing = {
        "a": {"engine": "claude", "fleet": "main-fleet"},
        "b": {"engine": "claude", "fleet": "bench-sub"},
        "t": {"engine": "claude", "fleet": ""},
    }
    monkeypatch.setattr(mapping, "load_all_listing", lambda _c, **_k: listing)
    monkeypatch.setattr(
        orgs, "fleet_links", lambda _c: ({"bench-sub": "main-fleet"}, {"bench-sub": "bench"})
    )
    monkeypatch.setattr(
        orgs, "org_of_fleet", lambda _c, f: {"main-fleet": "Org", "bench-sub": "Org"}.get(f)
    )
    os.makedirs(world.cct_dir + "/ttl", exist_ok=True)
    open(world.cct_dir + "/ttl/t.json", "w").write("{}")  # t is a time-boxed test agent
    (tmp_path / "bus2").write_text("")
    assert ttl.timeboxed(world) == {"t"}
    for who in ("a", "b", "t"):
        with open(world.bus, "a") as fh:
            fh.write(
                json.dumps(
                    {"ts": "2026-11-29T12:00:00Z", "from": "oldhuman", "to": who, "kind": "msg"}
                )
                + "\n"
            )
    mine = [r for r in humanlog.rows(world, "2026-11-29T11:30:00Z") if r["source"] == "send-human"]
    assert [(r["agent"], r["origin"], r["fleet"], r["org"]) for r in mine] == [
        ("a", "human", "main-fleet", "Org")
    ]
    every = humanlog.rows(world, "2026-11-29T11:30:00Z", all_origins=True)
    got = {(r["agent"], r["origin"]) for r in every if r["source"] == "send-human"}
    assert got == {("a", "human"), ("b", "bench"), ("t", "harness")}


def test_hlg_07_cli_all_flag_and_the_reaped_log(world, monkeypatch, capsys):
    from cct import ttl

    seen = []
    monkeypatch.setattr(humanlog, "rows", lambda *_a, **k: seen.append(k) or [])
    assert cli.cmd_human_log(world, ["--all"]) == 0 and seen == [{"all_origins": True}]
    cli.cmd_human_log(world, [])
    assert seen[-1] == {"all_origins": False}
    os.makedirs(world.cct_dir, exist_ok=True)
    with open(world.cct_dir + "/ttl-reaped.jsonl", "w") as fh:
        fh.write(json.dumps({"name": "old-rig"}) + "\nnot json\n" + json.dumps(["x"]) + "\n")
    assert "old-rig" in ttl.timeboxed(world)


def test_hlg_08_a_ttl_record_leaves_a_durable_harness_mark(world):
    from cct import ttl

    ttl.record(world, "rig-1", "u-1", 60.0, "--test")
    os.unlink(world.cct_dir + "/ttl/rig-1.json")  # the reaper deletes the record
    assert "rig-1" in ttl.timeboxed(world)


def test_hlg_09_fleet_filter_and_transcript_cap(world, monkeypatch):
    since = "2026-11-29T00:00:00Z"
    # the filter keeps every source of this fleet's agent ...
    monkeypatch.setattr(
        mapping, "load_all_listing", lambda _c, **_k: {"a": {"engine": "claude", "fleet": "f1"}}
    )
    got = humanlog.rows(world, since, fleet="f1", max_transcripts=5)
    assert {r["source"] for r in got} == {"pane", "dash", "relay", "send-human"}
    # ... and drops an agent of another fleet from all of them (no transcript read either)
    monkeypatch.setattr(
        transcripts, "locate", lambda _c, _m: (_ for _ in ()).throw(AssertionError("read"))
    )
    assert humanlog.rows(world, since, fleet="other") == []


def test_relay_and_legacy_tags_follow_a_custom_human_and_user_still_works():
    """Opus review P4 of #765: `[from alice via ...]` is the human relaying; agent tags are not."""
    assert humanlog.pane_source("[from alice via dash] hi", "alice") == "relay"
    assert humanlog.pane_source("[from oldhuman via dash] hi", "alice") == "relay"  # legacy alias
    assert humanlog.pane_source("[from oldhuman via dash] hi") == "relay"
    assert humanlog.pane_source("[from alice via dash] hi") == ""  # the default human is `user`
    assert humanlog.pane_source("[from cct-master via x] hi", "alice") == ""
    assert humanlog.pane_source("[cct-master heartbeat] x", "alice") == ""
    assert humanlog.pane_source("just typing", "alice") == "pane"


# ── per-transcript cache: only the appended tail is re-read ─────────────────


def _scan_rows(path, human="user"):
    ent = humanlog._scan(str(path), None, human)
    return ent, [r[2] for r in ent["rows"]]


def test_cache_tail_only_and_rewrite(tmp_path, monkeypatch):
    t = tmp_path / "t.jsonl"
    t.write_text(turn("1", "2026-11-29T10:00:00Z", "a") + "\n")
    ent, uids = _scan_rows(t)
    assert uids == ["1"]
    assert humanlog._scan(str(t), ent, "user")["rows"] == ent["rows"]  # unchanged: reused
    parsed = []
    real = humanlog._parse_line
    monkeypatch.setattr(humanlog, "_parse_line", lambda ln, h: parsed.append(ln) or real(ln, h))
    with open(t, "a") as fh:  # an append, last line not yet terminated and not yet whole
        fh.write(turn("2", "2026-11-29T10:01:00Z", "b") + "\n" + '{"type":"us')
    ent2 = humanlog._scan(str(t), ent, "user")
    assert [r[2] for r in ent2["rows"]] == ["1", "2"] and len(parsed) == 1  # tail only
    with open(t, "a") as fh:
        fh.write('er","uuid":"3","timestamp":"2026-11-29T10:02:00Z","message":{"content":"c"}}')
    ent3 = humanlog._scan(str(t), ent2, "user")  # unterminated but whole JSON: counted
    assert [r[2] for r in ent3["rows"]] == ["1", "2", "3"]
    t.write_text(turn("9", "2026-11-29T10:00:00Z", "x") + "\n")  # shrank: full rescan
    assert [r[2] for r in humanlog._scan(str(t), ent3, "user")["rows"]] == ["9"]
    t.write_text(
        turn("8", "2026-11-29T10:00:00Z", "y")
        + "\n" * 400
        + turn("7", "2026-11-29T10:00:00Z", "z")
        + "\n"
    )
    assert [r[2] for r in humanlog._scan(str(t), ent3, "user")["rows"]] == [
        "8",
        "7",
    ]  # grew but rewritten


def test_cache_file_roundtrip_and_rows_equal_uncached(world, tmp_path):
    cfg = world
    cp = tmp_path / "cct" / "humanlog-cache.json"
    first = humanlog.rows(cfg, since="2026-11-29T00:00:00Z", until="2026-11-30T00:00:00Z")
    assert cp.exists()
    again = humanlog.rows(cfg, since="2026-11-29T00:00:00Z", until="2026-11-30T00:00:00Z")
    assert first == again
    cp.unlink()
    assert humanlog.rows(cfg, since="2026-11-29T00:00:00Z", until="2026-11-30T00:00:00Z") == first
    cp.write_text("not json")
    assert humanlog._load_cache(str(cp), "user") == {}
    cp.write_text(json.dumps({"v": 1, "human": "other", "files": {"x": 1}}))
    assert humanlog._load_cache(str(cp), "user") == {}


def test_cache_save_failure_is_silent(tmp_path):
    blocker = tmp_path / "f"
    blocker.write_text("x")
    humanlog._save_cache(str(blocker / "sub" / "c.json"), "user", {})  # parent is a file: OSError


def test_unreadable_candidate_is_skipped(world, monkeypatch):
    monkeypatch.setattr(transcripts, "locate", lambda _c, _m: "/nonexistent/t.jsonl")
    monkeypatch.setattr(
        os,
        "stat",
        lambda p, *a, **k: (
            os.stat_result((0,) * 10) if p == "/nonexistent/t.jsonl" else os.lstat(p)
        ),
    )
    humanlog.rows(world, since="2026-11-29T00:00:00Z")


def test_parse_line_without_a_usable_timestamp_is_not_a_turn():
    line = turn("1", "2026-11-29T10:00:00Z", "a")
    assert humanlog._parse_line(line, "user") is not None
    assert humanlog._parse_line(line.replace("2026-11-29T10:00:00Z", ""), "user") is None
