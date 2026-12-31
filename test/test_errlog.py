"""The one structured error log per host: <CCT_DIR>/errors.jsonl and `cct errors`.

Error hunt 2026-12-08: errors went to a pane, a journal, one of a dozen jsonl files, or nowhere.
Each test pins one path that was silent (or scattered) before and must now leave a row.
"""

import io
import json
import os

import pytest

from cct import alerts, daemon, errlog, netoutbox, ttl
from cct.config import Config
from cct.errors import CctError


def _cfg(tmp_path, **env):
    base = {"HOME": str(tmp_path), "CCT_DIR": str(tmp_path / "cct"), "CCT_HOST": "boxa", **env}
    return Config.from_env(base)


def _rows(cfg, **kw):
    return errlog.read(cfg.cct_dir, **kw)


# ── the recorder ────────────────────────────────────────────────────────────
def test_err_01_a_row_has_the_five_fields_and_never_raises(tmp_path):
    d = str(tmp_path / "cct")
    assert errlog.record(d, "ttl", "archive deferred", "x: held", host="boxa", now=100.0, id="7")
    (row,) = errlog.read(d)
    assert {k: row[k] for k in ("ts", "host", "component", "signature", "detail")} == {
        "ts": 100.0,
        "host": "boxa",
        "component": "ttl",
        "signature": "archive deferred",
        "detail": "x: held",
    }
    assert row["id"] == "7"
    blocked = tmp_path / "file"
    blocked.write_text("x")  # CCT_DIR is a FILE: the write must fail quietly, not raise
    assert errlog.record(str(blocked), "x", "y") is False


def test_err_02_throttle_writes_a_repeating_row_once_per_window(tmp_path):
    d = str(tmp_path)
    for i in range(60):  # the 1-minute outbox retrier for an hour
        errlog.record(d, "outbox", "refused", "a: busy", throttle_s=3600, key="a", now=60.0 * i)
    errlog.record(d, "outbox", "refused", "b: busy", throttle_s=3600, key="b", now=10.0)
    errlog.record(d, "outbox", "refused", "a: busy", throttle_s=3600, key="a", now=3601.0)
    assert [r["key"] for r in errlog.read(d)] == ["a", "b", "a"]


def test_err_03_rotation_moves_never_deletes_and_read_spans_generations(tmp_path, monkeypatch):
    d = str(tmp_path)
    monkeypatch.setattr(errlog, "MAX_BYTES", 200)
    for i in range(7):  # 2-3 rows fit one generation here; 7 rows span the file and its generations
        errlog.record(d, "c", f"sig {i}", "x" * 80, now=float(i))
    assert len(errlog.generations(errlog.path(d))) >= 2
    assert [r["signature"] for r in errlog.read(d)] == [f"sig {i}" for i in range(7)]


def test_err_04_by_signature_groups_and_render_shows_both_views(tmp_path):
    d = str(tmp_path)
    for i in range(3):
        errlog.record(d, "ttl", "archive deferred", f"agent-{i}: held", host="a", now=float(i))
    errlog.record(d, "cli", "TypeError in cli.py:main", "Traceback\n  x\nTypeError: no", now=9.0)
    groups = errlog.by_signature(errlog.read(d))
    assert [(g["component"], g["n"]) for g in groups] == [("ttl", 3), ("cli", 1)]
    assert groups[0]["detail"] == "agent-2: held" and groups[0]["hosts"] == ["a"]
    text = errlog.render(errlog.read(d), grouped=True)
    assert "4 error(s), 2 signature(s)" in text and "ttl: archive deferred" in text
    flat = errlog.render(errlog.read(d), limit=1)
    assert "TypeError: no" in flat and "3 older not shown" in flat
    assert errlog.render([]) == "no errors recorded"


# ── paths that were silent or scattered ─────────────────────────────────────
def test_err_10_an_unexpected_cli_exception_is_on_record_and_still_raises(tmp_path, monkeypatch):
    """A TypeError inside a verb was a traceback in one agent's pane and nowhere else."""
    from cct import cli

    def boom(cfg, argv):
        raise TypeError("unexpected thing")

    monkeypatch.setattr(cli, "_dispatch", boom)
    monkeypatch.setenv("CCT_DIR", str(tmp_path / "cct"))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CCT_PROFILE", str(tmp_path / "none"))
    with pytest.raises(TypeError):
        cli.main(["who"])
    (row,) = errlog.read(str(tmp_path / "cct"))
    assert row["component"] == "cli" and row["signature"].startswith("TypeError in ")
    assert row["verb"] == "who" and "unexpected thing" in row["detail"]


def test_err_11_a_failed_sentinel_alert_is_on_record(tmp_path):
    """alert-failed rows sat in alerts.jsonl only: the alert about a problem was itself lost."""
    cfg = _cfg(tmp_path)
    assert alerts._failed(cfg, "host-a:cct-architect", "k", "relay", "rc 2") is False
    (row,) = _rows(cfg)
    assert (row["component"], row["signature"]) == ("alerts", "sentinel alert not delivered")
    assert "host-a:cct-architect" in row["detail"] and row["host"] == "boxa"


def test_err_12_a_ttl_reap_that_cannot_finish_is_on_record(tmp_path):
    cfg = _cfg(tmp_path)
    out = io.StringIO()
    rec = {"name": "hx-1", "uuid": "u", "ttl": 1.0, "why": "--ttl"}
    ttl._log_outcome(cfg, rec, 5.0, "killed+archived", out)  # the normal outcome: not an error
    ttl._log_outcome(cfg, rec, 6.0, "killed; archive deferred: cct archive: refusing", out)
    (row,) = _rows(cfg)
    assert row["signature"] == "ttl reap could not finish: killed; archive deferred"
    assert row["detail"].startswith("hx-1: ")


def test_err_13_a_cross_host_message_that_expires_is_on_record(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(netoutbox, "_append", lambda *a, **k: None)
    netoutbox._fail(cfg, "mac", {"id": "abc", "name": "dev"}, "undelivered for over 24 h", None)
    (row,) = _rows(cfg)
    assert row["component"] == "net-outbox" and row["id"] == "abc"
    assert row["detail"] == "to mac:dev: undelivered for over 24 h"


def test_err_14_the_daemon_client_note_names_the_caller(tmp_path, monkeypatch):
    """488 'empty reply' lines on host-b could not be told apart from test traffic: no caller."""
    monkeypatch.chdir(tmp_path)
    for _ in range(5):
        daemon.note(str(tmp_path), "empty reply for ['ls', '--names'] rc=0: ran in-process")
    (row,) = errlog.read(str(tmp_path))
    assert row["component"] == "daemon-client" and row["cwd"] == str(tmp_path)


# ── the verb ────────────────────────────────────────────────────────────────
def test_err_20_cct_errors_lists_groups_filters_and_refuses_junk(tmp_path, capsys):
    from cct import cli

    cfg = _cfg(tmp_path)
    errlog.note(cfg, "ttl", "archive deferred", "a: held", now=1.0)
    errlog.note(cfg, "ttl", "archive deferred", "b: held", now=2.0)
    errlog.note(cfg, "outbox", "refused", "c: busy", now=3.0)
    assert cli.cmd_errors(cfg, []) == 0
    assert "outbox: refused" in capsys.readouterr().out
    assert cli.cmd_errors(cfg, ["--by-signature"]) == 0
    out = capsys.readouterr().out
    assert "3 error(s), 2 signature(s)" in out and "    2  " in out
    assert cli.cmd_errors(cfg, ["--component", "outbox", "--json"]) == 0
    assert [r["detail"] for r in json.loads(capsys.readouterr().out)] == ["c: busy"]
    assert cli.cmd_errors(cfg, ["1"]) == 0
    assert "2 older not shown" in capsys.readouterr().out
    with pytest.raises(CctError, match="usage: cct errors"):
        cli.cmd_errors(cfg, ["--bogus"])


# ── the rest of the record paths, each one run by THIS file (the prescreen's narrow set) ──
def test_err_30_a_recorder_that_cannot_describe_its_exception_says_false(tmp_path):
    assert errlog.record_exception(str(tmp_path), "x", object()) is False  # no __traceback__


def test_err_31_an_older_row_does_not_replace_the_latest_detail_and_the_view_is_capped(tmp_path):
    rows = [
        {"ts": 9.0, "component": "a", "signature": "s1", "detail": "new", "host": "h"},
        {"ts": 3.0, "component": "a", "signature": "s1", "detail": "old", "host": "h"},
        {"ts": 5.0, "component": "b", "signature": "s2", "detail": "x", "host": "h"},
    ]
    assert errlog.by_signature(rows)[0]["detail"] == "new"
    text = errlog.render(rows, limit=1, grouped=True)
    assert "+1 more signature(s)" in text


def test_err_32_a_filesystem_error_in_a_verb_is_on_record(tmp_path, monkeypatch, capsys):
    from cct import cli

    def deny(cfg, argv):
        raise OSError(13, "Permission denied")

    monkeypatch.setattr(cli, "_dispatch", deny)
    monkeypatch.setenv("CCT_DIR", str(tmp_path / "cct"))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CCT_PROFILE", str(tmp_path / "none"))
    assert cli.main(["who"]) != 0
    assert "filesystem error (Permission denied)" in capsys.readouterr().err
    (row,) = errlog.read(str(tmp_path / "cct"))
    assert row["component"] == "cli" and row["signature"].startswith("PermissionError in ")


def test_err_33_a_title_drift_rename_that_fails_is_on_record(iso, monkeypatch):
    import time

    from cct import monitor as M

    name = iso.name("drifted")
    iso.write_mapping(name, uuid="22222222-2222-4222-8222-222222222222", engine="claude")
    monkeypatch.setattr(M, "_latest_title", lambda cfg, m: iso.name("newtitle"))
    monkeypatch.setattr(M, "rename_session", lambda *a, **k: (_ for _ in ()).throw(OSError("x")))

    class World:
        def has_live(self, n):
            return False

    now = time.time()
    for t in (now, now + 600):  # the stability gate: the same title on two passes
        M.check_title_drift(iso.cfg, World(), name, t)
    (row,) = errlog.read(iso.cfg.cct_dir)
    assert row["signature"] == "title-drift rename failed" and name in row["detail"]


# ── group 9: best-effort steps that used to vanish ──────────────────────────


def test_err_40_swallow_never_fails_the_caller_but_leaves_one_row_per_window(tmp_path):
    cfg = _cfg(tmp_path)
    with errlog.swallow(cfg, "x", "nothing went wrong"):
        pass
    assert _rows(cfg) == []
    for _ in range(3):
        with errlog.swallow(cfg, "x", "step failed"):
            raise OSError("disk full")
    (row,) = _rows(cfg)
    assert (row["component"], row["signature"]) == ("x", "step failed")
    assert "OSError: disk full" in row["detail"]
    with pytest.raises(KeyboardInterrupt), errlog.swallow(cfg, "x", "step failed"):
        raise KeyboardInterrupt  # only Exception is swallowed, never a Ctrl-C


def test_err_41_a_failed_send_outcome_bus_row_is_on_record(tmp_path, monkeypatch):
    from cct import sendoutcome
    from cct.errors import EXIT_FAILED

    cfg = _cfg(tmp_path)

    def boom(*a, **k):
        raise OSError("bus unwritable")

    monkeypatch.setattr(sendoutcome, "log_message", boom)
    monkeypatch.setattr("cct.messaging.resolved_sender", lambda *a, **k: "me")
    sendoutcome.record(cfg, object(), "t", EXIT_FAILED, "no such target", 0.0)  # must not raise
    (row,) = _rows(cfg, component="send-outcome")
    assert row["signature"] == "send-outcome bus row failed" and "bus unwritable" in row["detail"]


def test_err_42_a_failed_stuck_box_alert_is_on_record(tmp_path, monkeypatch):
    from cct import boxstuck

    cfg = _cfg(tmp_path)
    monkeypatch.setattr(boxstuck, "_settling", lambda *a: (_ for _ in ()).throw(OSError("no fs")))
    boxstuck.note_refusal(cfg, object(), "agent-a")  # must not raise
    (row,) = _rows(cfg, component="boxstuck")
    assert "stuck-box alert failed" in row["signature"]


def test_err_43_a_failing_parked_tick_is_on_record(tmp_path, monkeypatch):
    from cct import cli, monitor

    cfg = _cfg(tmp_path)
    monkeypatch.setattr(monitor, "parked_tick", lambda *a: (_ for _ in ()).throw(OSError("x")))
    cli._parked_tick(cfg)  # must not raise
    (row,) = _rows(cfg, component="cli")
    assert row["signature"] == "parked-message tick failed"


def test_err_44_a_drop_notice_that_cannot_reach_its_sender_and_a_dead_bus_are_on_record(
    tmp_path, monkeypatch, capsys
):
    from cct import bus, queuewatch

    cfg = _cfg(tmp_path)
    monkeypatch.setattr(alerts, "_route", lambda *a: (_ for _ in ()).throw(OSError("no route")))
    monkeypatch.setattr(bus, "log_message", lambda *a, **k: (_ for _ in ()).throw(OSError("bus")))
    rec = {"sender": "agent-a", "target": "agent-b", "payload": "hello"}
    assert queuewatch._tell(cfg, rec, "it was dropped") is True
    sigs = {r["signature"] for r in _rows(cfg, component="queuewatch")}
    assert sigs == {"drop notice to the sender failed", "bus row for a dropped queued send failed"}
    assert "was popped or lost" in capsys.readouterr().err


def test_err_45_an_undelivered_final_notice_that_cannot_be_routed_is_on_record(
    tmp_path, monkeypatch, capsys
):
    from cct import bus, remote

    cfg = _cfg(tmp_path)
    monkeypatch.setattr(bus, "log_message", lambda *a, **k: None)
    monkeypatch.setattr(alerts, "_route", lambda *a: (_ for _ in ()).throw(OSError("no route")))
    row = {"origin": "agent-a", "name": "agent-b", "msg": "hello"}
    remote._notify(cfg, "boxb", row, "gone")  # must not raise
    (r,) = _rows(cfg, component="remote")
    assert r["signature"] == "undelivered-final notice to the sender failed"
    assert "NOT delivered" in capsys.readouterr().err


def test_el_swallow_without_a_config_neither_writes_nor_raises():
    with errlog.swallow(None, "cli", "no cfg"):
        raise RuntimeError("boom")  # the failing step AND the missing Config: both stay quiet
    assert errlog.note(None, "cli", "no cfg") is False


# ── subprocess calls whose exit code nobody read ────────────────────────────


def test_err_50_a_failing_heartbeat_send_is_on_record_once_an_hour(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from cct import heartbeat as H

    cfg = _cfg(tmp_path)
    monkeypatch.setenv("CCT_HB_TOKEN", "sess:5:feed")
    H.write_json_atomic(
        H._state(cfg, "s"),
        {"pid": os.getpid(), "hb_token": "sess:5:feed", "interval_s": 0, "duration_s": 0},
    )
    calls = []
    real_time = H.time.time
    monkeypatch.setattr(H.time, "sleep", lambda s: None)
    monkeypatch.setattr(H.time, "time", lambda: real_time() + (10_000 if len(calls) >= 3 else 0))
    monkeypatch.setattr(H, "_current_name", lambda *a: "agent-a")
    monkeypatch.setattr(H, "count_tick", lambda *a: "")
    rcs = iter([3, 3, 5, 3])  # 5 (typed, unproven) is not an error; the repeats are throttled

    def fake_run(argv, **kw):
        calls.append(argv)
        return SimpleNamespace(returncode=next(rcs))

    monkeypatch.setattr(H.subprocess, "run", fake_run)
    assert H.hb_loop(cfg, None, "s", 0, int(real_time()) + 5000, "m") == 0
    assert len(calls) == 3
    (row,) = _rows(cfg, component="heartbeat")
    assert row["signature"] == "beat send failed" and "rc 3 to agent-a" in row["detail"]


def test_err_51_a_grid_whose_tmux_session_was_not_created_fails_loudly(tmp_path, monkeypatch):
    import subprocess
    from types import SimpleNamespace

    from cct import fleet, registry

    cfg = _cfg(tmp_path)
    monkeypatch.setattr(
        registry, "fleet_agents", lambda c, t: ([{"tmux": "m1"}, {"tmux": "m2"}], 0)
    )
    world = SimpleNamespace(
        tmux=SimpleNamespace(list_session_names=lambda: ["m1", "m2"], kill_session=lambda n: None)
    )
    seen = []

    def fake_run(argv, **kw):
        seen.append(argv[argv.index("new-session")] if "new-session" in argv else argv[-1])
        return SimpleNamespace(returncode=1, stdout=b"", stderr=b"")

    monkeypatch.setattr(subprocess, "run", fake_run)
    out = io.StringIO()
    with pytest.raises(CctError, match="could not create 'fl-grid'"):
        fleet.grid(cfg, world, "fl", out=out)
    assert "Attach" not in out.getvalue() and "tiling" not in out.getvalue()
    (row,) = _rows(cfg, component="grid")
    assert row["signature"] == "tmux new-session failed"


def test_err_52_a_grid_with_failing_split_and_layout_still_comes_up_and_records_both(
    tmp_path, monkeypatch
):
    import subprocess
    from types import SimpleNamespace

    from cct import fleet, registry

    cfg = _cfg(tmp_path)
    monkeypatch.setattr(
        registry, "fleet_agents", lambda c, t: ([{"tmux": "m1"}, {"tmux": "m2"}], 0)
    )
    world = SimpleNamespace(
        tmux=SimpleNamespace(
            list_session_names=lambda: ["m1", "m2"],
            kill_session=lambda n: None,
            set_option=lambda *a: None,
        )
    )
    # the session is created; the split and the tiling both fail
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda argv, **kw: SimpleNamespace(returncode=0 if "new-session" in argv else 1),
    )
    out = io.StringIO()
    assert fleet.grid(cfg, world, "fl", out=out) == 0 and "Attach: cct fl-grid" in out.getvalue()
    assert sorted(r["signature"] for r in _rows(cfg, component="grid")) == [
        "tmux select-layout failed",
        "tmux split-window failed",
    ]


def test_err_53_the_terminal_reset_runs_stty_and_ignores_its_exit_code(tmp_path, monkeypatch):
    import subprocess

    from cct import remote

    tty = tmp_path / "tty"
    tty.write_bytes(b"")
    monkeypatch.setattr(remote, "TTY_PATH", str(tty))
    ran = []
    with monkeypatch.context() as m:  # only around the call: fixtures also use these
        m.setattr(os, "isatty", lambda fd: True)
        m.setattr(subprocess, "run", lambda argv, **k: ran.append(argv))
        remote._term_reset()
    assert ran == [["stty", "sane"]]
