"""Coverage for the merged wave 2 (#549 ptyholder/ptyhost, #556 fleetreq/cli, #560 humanlog).

Real behaviour of the branches the full gate found uncovered; pure fakes, no tmux.
"""

import json
import os
from types import SimpleNamespace

import pytest

from cct import cli, fleetreq, humanlog, mapping, orgs, ptyholder, ptyhost, remotels, transcripts
from cct.config import Config
from cct.errors import EXIT_FAILED, CctError


def _cfg(tmp_path, **extra):
    env = {
        "HOME": str(tmp_path),
        "CCT_DIR": str(tmp_path / "cct"),
        "CCT_ROOT": str(tmp_path / "root"),
        "CCT_BUS": str(tmp_path / "bus.jsonl"),
        "CCT_DASH_SENDLOG": str(tmp_path / "dash.jsonl"),
        **extra,
    }
    os.makedirs(tmp_path / "root", exist_ok=True)
    return Config.from_env(env)


# ── fleetreq ────────────────────────────────────────────────────────────────


def test_cw_01_fleetreq_unreadable_registry_unknown_org_and_foreign_cwd(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(orgs, "registry_doc", lambda _c: (_ for _ in ()).throw(RuntimeError("x")))
    assert fleetreq._rows(cfg) == []  # unreadable registry = unknown, never a crash
    monkeypatch.setattr(
        orgs, "registry_doc", lambda _c: ({"orgs": [{"org": "A", "fleets": []}]}, {})
    )
    assert fleetreq.fleets_of_org(cfg, "A") == []
    assert fleetreq.fleets_of_org(cfg, "Nope") == []  # an org nobody registered
    monkeypatch.setattr(os.path, "relpath", lambda *_a: (_ for _ in ()).throw(ValueError("drive")))
    assert fleetreq.org_of_cwd(cfg, "/somewhere") is None  # no relative path (another drive)


# ── cmd_ls special forms and human-log through the real CLI entry ───────────


def test_cw_02_cmd_ls_routes_no_fleet_and_write_cache(tmp_path, monkeypatch, capsys):
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(fleetreq, "audit", lambda _c: [])
    assert cli.cmd_ls(cfg, ["ls", "--no-fleet"]) == 0
    assert "0 agent(s)" in capsys.readouterr().err
    seen = []
    monkeypatch.setattr(remotels, "refresh_names_cache", lambda _c, pull=True: seen.append(pull))
    assert cli.cmd_ls(cfg, ["ls", "--names", "--remote", "--write-cache"]) == 0
    assert seen == [False]


def test_cw_03_human_log_usage_and_plain_output(tmp_path, monkeypatch, capsys):
    cfg = _cfg(tmp_path)
    with pytest.raises(CctError, match="usage: cct human-log"):
        cli.cmd_human_log(cfg, ["extra"])
    row = {"ts": "2026-11-29T10:00:00Z", "agent": "a", "host": "h", "source": "pane"}
    row |= {"origin": "", "fleet": "", "org": ""}
    monkeypatch.setattr(humanlog, "rows", lambda *_a, **_k: [row])
    assert cli.cmd_human_log(cfg, []) == 0
    assert capsys.readouterr().out == "2026-11-29T10:00:00Z\ta\th\tpane\t\t\t\n"


# ── humanlog branches ───────────────────────────────────────────────────────


def _turn(**kw):
    return json.dumps({"type": "user", "timestamp": "2026-11-29T10:00:00Z", **kw})


def test_cw_04_transcript_reader_skips_what_is_not_a_human_turn(tmp_path):
    assert humanlog._text(7) == ""  # content that is neither text nor blocks
    assert humanlog._scan(str(tmp_path / "missing"), None, "user") is None
    assert list(humanlog._transcript_rows(None, 0, float("inf"), set())) == []
    t = tmp_path / "t.jsonl"
    t.write_text(
        "\n".join(
            [
                json.dumps(
                    {"type": "assistant", "text": '"type":"user"'}
                ),  # looks like one, is not
                '{"type":"user", broken',  # marker present, not JSON
                _turn(message={"content": "no uuid, in the window"}),
                _turn(message={"content": 7}),  # no text at all
            ]
        )
    )
    got = list(
        humanlog._transcript_rows(humanlog._scan(str(t), None, "user"), 0, float("inf"), set())
    )
    assert [src for _ts, src in got] == ["pane"]


def test_cw_05_dash_and_bus_readers_tolerate_missing_and_damaged_files(tmp_path, old_names):
    cfg = _cfg(tmp_path)
    hi = float("inf")
    assert humanlog._dash_sends(cfg, 0, hi) == [] and humanlog._bus_human_sends(cfg, 0, hi) == []
    (tmp_path / "dash.jsonl").write_text(
        "not json\n" + json.dumps({"ts": 5, "name": "h:a", "rc": 0})
    )
    assert humanlog._dash_sends(cfg, 0, hi) == [(5.0, "a")]
    (tmp_path / "bus.jsonl").write_text(
        '{"from": "oldhuman", broken\n'
        + json.dumps(
            {"ts": "2026-11-29T10:00:00Z", "from": "oldhuman", "to": "a", "kind": "send-outcome"}
        )
        + "\n"
        + json.dumps({"ts": "2026-11-29T10:00:00Z", "from": "oldhuman", "to": "a", "kind": "msg"})
        + "\n"
    )
    assert [a for _t, a in humanlog._bus_human_sends(cfg, 0, hi)] == ["a"]


def test_cw_06_rows_skip_other_engines_unlocated_agents_and_foreign_dash_targets(
    tmp_path, monkeypatch
):
    cfg = _cfg(tmp_path)
    old = tmp_path / "old.jsonl"
    old.write_text(_turn(message={"content": "hi"}) + "\n")
    os.utime(old, (1, 1))  # touched before the window
    listing = {
        "a": {"engine": "claude"},
        "nil": {},  # no mapping row
        "cx": {"engine": "codex"},  # a different transcript store
        "gone": {"engine": "claude"},  # no transcript to find
        "old": {"engine": "claude"},  # transcript older than --since
    }
    monkeypatch.setattr(mapping, "load_all_listing", lambda _c, **_k: listing)
    monkeypatch.setattr(
        transcripts, "locate", lambda _c, m: str(old) if m is listing["old"] else None
    )
    (tmp_path / "dash.jsonl").write_text(
        json.dumps({"ts": 1795946400, "name": "h:a", "rc": 0}) + "\n"
        + json.dumps({"ts": 1795946400, "name": "h:elsewhere", "rc": 0}) + "\n"
    )  # fmt: skip
    got = humanlog.rows(cfg, "2026-11-29T00:00:00Z")
    assert [(r["agent"], r["source"]) for r in got] == [("a", "dash")]


# ── ptyholder / ptyhost ─────────────────────────────────────────────────────


def test_cw_07_ptyholder_main_reports_a_filesystem_error_cleanly(tmp_path, monkeypatch, capsys):
    class Boom:
        def __init__(self, *_a):
            pass

        def run(self):
            raise OSError(13, "Permission denied")

    monkeypatch.setattr(ptyholder, "Holder", Boom)
    rc = ptyholder.main(["--cct-dir", str(tmp_path), "--pty-dir", str(tmp_path / "p"), "h"])
    assert rc == EXIT_FAILED
    assert "filesystem error (Permission denied)" in capsys.readouterr().err


def test_cw_08_faceargs_compare_and_print_by_value_and_run_holder_runs_the_holder(monkeypatch):
    a = ptyhost.FaceArgs("i", "tok", ["sleep", "1"])
    assert a == ptyhost.FaceArgs("i", "tok", ["sleep", "1"]) and a != ptyhost.FaceArgs(
        "j", "tok", []
    )
    assert a != "FaceArgs" and "ident='i'" in repr(a)
    ran = []
    monkeypatch.setattr(
        ptyhost, "Holder", lambda cfg, ident: SimpleNamespace(run=lambda: ran.append(ident) or 7)
    )
    assert ptyhost.run_holder(SimpleNamespace(), "h9") == 7 and ran == ["h9"]


# ── the spawn guard, end to end (needs the sandbox's tmux: runs on the gate host) ──


def test_cw_09_a_fresh_spawn_without_a_fleet_is_refused_when_the_flag_is_on(iso):
    r = iso.run(iso.name("nofleet"), "--detach", "--new", env={"CCT_REQUIRE_FLEET": "1"})
    assert r.returncode != 0 and "needs a fleet and an org" in r.stderr, r.stderr


def test_cw_11_ls_host_with_names_points_at_names_remote(tmp_path):
    with pytest.raises(CctError, match=r"cct ls --names --remote"):
        cli.cmd_ls(_cfg(tmp_path), ["ls", "--host", "b", "--names"])


def test_cw_12_bench_spawn_without_a_parent_fleet_is_refused(iso):
    r = iso.run(iso.name("benchonly"), "--detach", "--new", "--bench")
    assert r.returncode != 0 and "--bench needs the fleet" in r.stderr, r.stderr
