"""GATEROUTE: a RED/ERROR row the train wrote reaches the owning dev once, rate-limited, opt-in."""

from __future__ import annotations

import io
import json
import os

import pytest

from cct import cli, gateroute
from cct.config import Config
from cct.errors import CctError

NOW = 10_000.0


@pytest.fixture
def rig(tmp_path, monkeypatch):
    cfg = Config.from_env(
        {"HOME": str(tmp_path), "CCT_TEST_MODE": "1", "CCT_DIR": str(tmp_path / ".cct")}
    )
    r = type("R", (), {})()
    r.cfg, r.sent, r.fail, r.dead, r.parents = cfg, [], set(), set(), {}
    os.makedirs(cfg.cct_dir, exist_ok=True)
    with open(gateroute.routes_path(cfg), "w") as f:  # enabled long ago
        f.write(json.dumps({"ts": 0, "result": "start"}) + "\n")
    r.world = type("W", (), {"has_live": lambda self, n: n not in r.dead})()
    monkeypatch.setattr(gateroute.children, "parent_of", lambda c, n: r.parents.get(n, ""))

    def send(c, w, target, msg, **kw):
        assert kw == {"on_wake": True}
        if target in r.fail:
            raise CctError("down", 1)
        r.sent.append((target, msg))
        return 0

    monkeypatch.setattr(gateroute.messaging, "send", send)

    def row(pr, verdict="RED", sha="aaaaaaa1", ts=NOW - 120, **kw):
        with open(gateroute.results_path(cfg), "a") as f:
            f.write(json.dumps({"ts": ts, "pr": pr, "verdict": verdict, "sha": sha, **kw}) + "\n")

    r.row = row
    r.route = lambda now=NOW, **kw: gateroute.route(cfg, r.world, now=now, **kw)
    return r


def test_gr_01_red_goes_to_the_row_owner_with_failing_tests_and_log(rig):
    rig.row(923, owner="dev-a", failing=["test_x", "test_y"], log="/l/923.log")
    res = rig.route()
    ((target, msg),) = rig.sent
    assert target == "dev-a"
    assert "#923" in msg and "RED" in msg and "aaaaaaa" in msg
    assert "test_x" in msg and "/l/923.log" in msg
    assert res["sent"] == 1


def test_gr_02_told_once_per_pr_sha_verdict(rig):
    rig.row(1, owner="dev-a")
    rig.route()
    rig.route()
    assert len(rig.sent) == 1
    rig.row(1, owner="dev-a", sha="bbbbbbb2")  # a new push that is red again is news
    rig.route()
    assert len(rig.sent) == 2


def test_gr_03_green_merged_never_sent_error_goes_to_gate_master(rig):
    rig.row(1, "GREEN", owner="dev-a")
    rig.row(2, "MERGED", owner="dev-a")
    rig.row(3, "ERROR", owner="dev-a")
    rig.route()
    assert [t for t, _ in rig.sent] == ["cct-gate-master"]


def test_gr_04_owner_falls_back_to_map_then_gate_master(rig):
    with open(gateroute.owners_path(rig.cfg), "w") as f:
        json.dump({"prs": {"7": "dev-pr"}, "branches": {"corefix2/": "dev-core"}}, f)
    rig.row(7)
    rig.row(8, branch="corefix2/silent", sha="s8")
    rig.row(9, branch="zzz/none")
    rig.route()
    assert [t for t, _ in rig.sent] == ["dev-pr", "dev-core", "cct-gate-master"]


def test_gr_05_one_digest_per_pass_and_a_per_hour_message_limit(rig):
    for pr in range(1, 13):
        rig.row(pr, owner="dev-a", sha=f"s{pr}")
    res = rig.route(max_per_target=1)
    ((target, msg),) = rig.sent
    assert target == "dev-a" and "10 verdicts" in msg and "#10 " in msg and "#11 " not in msg
    assert res["sent"] == 10 and res["limited"] == 2
    assert rig.route(now=NOW + 60, max_per_target=1)["limited"] == 2
    assert len(rig.sent) == 1
    assert rig.route(now=NOW + 3700, max_per_target=1)["sent"] == 2
    assert len(rig.sent) == 2


def test_gr_06_unreachable_owner_falls_back_to_gate_master(rig):
    rig.fail.add("dev-a")
    rig.row(1, owner="dev-a")
    rig.route()
    ((target, msg),) = rig.sent
    assert target == "cct-gate-master" and "dev-a" in msg


def test_gr_07_lag_metric_rows_and_stats(rig):
    rig.row(1, owner="dev-a", ts=NOW - 300)
    rig.row(2, owner="dev-a", ts=NOW - 60, sha="s2")
    rig.route()
    rows = [json.loads(x) for x in open(gateroute.routes_path(rig.cfg))][1:]  # after "start"
    assert sorted(r["lag_s"] for r in rows) == [60, 300]
    st = gateroute.stats(rig.cfg)
    assert st["sent"] == 2 and st["max_lag_s"] == 300


def test_gr_08_dry_run_sends_and_writes_nothing(rig):
    rig.row(1, owner="dev-a")
    before = os.path.getsize(gateroute.routes_path(rig.cfg))
    res = rig.route(dry_run=True)
    assert rig.sent == [] and res["would_send"] == 1
    assert os.path.getsize(gateroute.routes_path(rig.cfg)) == before


def test_gr_09_off_unless_enabled_and_garbage_rows_skipped(rig, monkeypatch):
    monkeypatch.setattr(gateroute.time, "time", lambda: NOW)
    rig.row(1, owner="dev-a")
    with open(gateroute.results_path(rig.cfg), "a") as f:
        f.write("not json\n" + json.dumps({"pr": "x"}) + "\n")
    out = io.StringIO()
    assert gateroute.run(rig.cfg, rig.world, gateroute.parse([]), out=out) == 0
    assert "off" in out.getvalue() and rig.sent == []
    monkeypatch.setitem(rig.cfg.env, "CCT_GATE_ROUTE", "1")
    gateroute.run(rig.cfg, rig.world, gateroute.parse([]), out=out)
    assert len(rig.sent) == 1


def test_gr_10_parse_and_registration():
    assert gateroute.parse(["--stats"])["stats"] is True
    with pytest.raises(CctError, match="unknown arg '--zzz'"):
        gateroute.parse(["--zzz"])
    assert cli._DISPATCH["gate-route"] == "cmd_gate_route"


def test_gr_11_both_sends_failing_is_failed_and_retried_next_pass(rig):
    rig.fail.update({"dev-a", "cct-gate-master"})
    rig.row(1, owner="dev-a")
    assert rig.route()["failed"] == 1
    rig.fail.clear()
    assert rig.route()["sent"] == 1  # a failed row is not marked told


def test_gr_12_dropped_is_sent_only_with_failing_tests(rig):
    rig.row(1, "DROPPED", owner="dev-a")
    rig.row(2, "DROPPED", owner="dev-a", failing=["test_x"], sha="s2")
    rig.route()
    assert "#2 " in rig.sent[0][1] and "#1 " not in rig.sent[0][1]
    assert len(rig.sent) == 1


def test_gr_13_non_object_json_lines_are_skipped(rig):
    with open(gateroute.results_path(rig.cfg), "a") as f:
        f.write("[1, 2]\n")
    rig.row(1, owner="dev-a")
    assert rig.route()["sent"] == 1


def test_gr_14_parse_flags_and_json_outputs(rig, monkeypatch):
    monkeypatch.setattr(gateroute.time, "time", lambda: NOW)
    o = gateroute.parse(["--dry-run", "--json", "--max", "3"])
    assert o["dry_run"] and o["as_json"] and o["max"] == 3
    rig.row(1, owner="dev-a")
    out = io.StringIO()
    gateroute.run(rig.cfg, rig.world, gateroute.parse(["--dry-run", "--json"]), out=out)
    assert json.loads(out.getvalue())["would_send"] == 1
    out = io.StringIO()
    gateroute.run(rig.cfg, rig.world, gateroute.parse(["--stats", "--json"]), out=out)
    assert json.loads(out.getvalue())["sent"] == 0
    out = io.StringIO()
    gateroute.run(rig.cfg, rig.world, gateroute.parse(["--stats"]), out=out)
    assert "sent=0" in out.getvalue()


def test_gr_15_old_and_overtaken_reds_are_not_sent(rig):
    rig.row(1, owner="d", ts=NOW - 3 * 3600)  # too old
    rig.row(2, owner="d")
    rig.row(2, "GREEN")
    rig.row(3, owner="d")
    rig.row(3, "MERGED")
    rig.row(4, owner="d", sha="old4444")
    rig.row(4, owner="d", sha="new4444")
    rig.row(5, "GREEN", sha="")  # an EARLIER green (no sha) overtakes nothing
    rig.row(5, owner="d")
    res = rig.route()
    ((_t, msg),) = rig.sent
    assert "new4444" in msg and "#5 " in msg and res["sent"] == 2 and res["stale"] == 4
    assert not any(f"#{n} " in msg for n in (1, 2, 3)) and "old4444" not in msg


def test_gr_16_first_enable_starts_from_now(rig):
    os.remove(gateroute.routes_path(rig.cfg))
    rig.row(1, owner="d")
    assert rig.route(dry_run=True)["stale"] == 1
    assert not os.path.exists(gateroute.routes_path(rig.cfg))
    assert rig.route()["stale"] == 1
    rig.row(2, owner="d", ts=NOW + 5)
    assert rig.route(now=NOW + 60)["sent"] == 1
    ((_t, msg),) = rig.sent
    assert "#2 " in msg


def test_gr_17_a_stopped_owner_is_never_sent_to(rig):
    rig.dead.update({"dev-a", "dev-b", "boss-b"})
    rig.parents.update({"dev-a": "cct-lanes-master", "dev-b": "boss-b"})
    rig.row(1, owner="dev-a")
    rig.row(2, owner="dev-b")
    rig.row(3, owner="dev-b", sha="s3")
    assert rig.route()["sent"] == 3
    (lanes, first), (gate, second) = rig.sent
    assert lanes == "cct-lanes-master" and "owner dev-a not running" in first
    assert gate == "cct-gate-master" and second.count("owner dev-b not running") == 2
    rows = [json.loads(x) for x in open(gateroute.routes_path(rig.cfg))]
    assert [r["result"] for r in rows[1:]] == ["fallback"] * 3


def test_gr_18_the_fallback_is_one_limited_message_per_pass(rig):
    rig.fail.update({"gone-a", "gone-b"})
    rig.row(1, owner="gone-a")
    rig.row(2, owner="gone-b")
    rig.row(3, "ERROR")
    assert rig.route(max_per_target=1)["sent"] == 3
    ((target, msg),) = rig.sent
    assert target == "cct-gate-master" and "gone-a unreachable" in msg and "gone-b" in msg
    for pr in range(4, 34):
        rig.row(pr, owner="gone-a", sha=f"s{pr}")
    assert rig.route(now=NOW + 60, max_per_target=1)["limited"] == 30
    assert len(rig.sent) == 1


def test_gr_19_bad_rows_are_named_once_and_stop_nothing(rig, capsys):
    bad = [
        {"ts": float("nan"), "pr": 1, "sha": "x", "verdict": "RED"},
        {"ts": 10**400, "pr": 1, "sha": "x", "verdict": "RED"},
        {"ts": True, "pr": 1, "sha": "x", "verdict": "RED"},
        {"ts": NOW, "pr": True, "sha": "x", "verdict": "RED"},
        {"ts": NOW, "pr": 1, "sha": 5, "verdict": "RED"},
        {"ts": NOW, "pr": 1, "sha": "x", "verdict": "RED", "failing": 5},
        {"ts": NOW, "pr": 1, "sha": "x", "verdict": "RED", "failing": "test_a"},
        {"ts": NOW, "pr": 1, "sha": "x", "verdict": "RED", "owner": "a\u0000b"},
    ]
    with open(gateroute.results_path(rig.cfg), "ab") as f:
        f.write(b"\xff garbage\n\n")
        f.write("".join(json.dumps(b) + "\n" for b in bad).encode())
    rig.row(2, owner="d", failing=["a\x1bb"])
    res = rig.route()
    assert res["invalid"] == 9 and res["sent"] == 1
    assert "failing a b" in rig.sent[0][1]
    err = capsys.readouterr().err
    assert err.count("skipped") == 9 and "ts is not a finite number" in err
    assert rig.route()["invalid"] == 0 and len(rig.sent) == 1
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize(
    "content",
    ["not json", "[1]", '{"prs": ["x"]}', '{"branches": ["x"]}', '{"prs": {"1": 5}}'],
)
def test_gr_20_a_bad_owners_file_is_named_once_and_stops_nothing(rig, capsys, content):
    with open(gateroute.owners_path(rig.cfg), "w") as f:
        f.write(content)
    rig.row(1)
    assert rig.route(dry_run=True)["invalid"] == 1
    assert rig.route()["sent"] == 1
    assert [t for t, _ in rig.sent] == ["cct-gate-master"]
    assert rig.route()["invalid"] == 0
    assert capsys.readouterr().err.count("unusable entries") == 2  # dry run records nothing


def test_gr_21_an_unreadable_owners_file_or_results_file_stops_nothing(rig, capsys):
    os.mkdir(gateroute.owners_path(rig.cfg))
    os.mkdir(gateroute.results_path(rig.cfg))
    with open(gateroute.routes_path(rig.cfg), "a") as f:
        f.write("torn line\n[1]\n")  # our own file, damaged
    assert rig.route()["invalid"] == 1
    assert "skipped" in capsys.readouterr().err


def test_gr_cli_the_verb_dispatches_to_the_module(rig, capsys, monkeypatch):
    """`cct gate-route --dry-run` through the CLI function: parse, run, rc 0, nothing sent."""
    monkeypatch.setattr(gateroute.time, "time", lambda: NOW)
    monkeypatch.setattr(cli, "World", lambda cfg: rig.world)
    rig.row(41)
    assert cli.cmd_gate_route(rig.cfg, ["--dry-run"]) == 0
    assert rig.sent == []
    assert "would_send=1" in capsys.readouterr().out
