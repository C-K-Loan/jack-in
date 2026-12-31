"""WED-01..07: read-only detection of idle modal deadlocks (#146)."""

import io
import json
import shlex
import subprocess
import sys
import time
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import attached, wait_for

from cct import engines, inbox, monitor, outbox, peek, transcripts, wedge
from cct.config import Config
from cct.resolve import World

# SYNTHETIC composition of the real questionnaire fixture in test_dlg.py and a
# stranded draft, matching the brief's modal-above-input layout. Not a live capture.
MODAL = """Auth method
 How should we handle authentication for the new service?
 ❯ 1. OAuth flow (Recommended)
   2. Static API keys
   3. Other
 Enter to confirm · Esc to cancel
"""
DRAFT = """──────────────
 ❯ pasted questionnaire remains in the input box
   with an unsubmitted continuation
──────────────
 ⏵⏵ bypass permissions on (shift+tab to cycle)
"""
PANE = MODAL + DRAFT
NOW = 1_800_000_000.0


def _stamp(t):
    return datetime.fromtimestamp(t, timezone.utc).isoformat()


def _queue(t, content="[from sender] please continue", op="enqueue", **kw):
    return dict(type="queue-operation", operation=op, content=content, timestamp=_stamp(t), **kw)


def _append(path, *rows):
    with open(path, "a") as fh:
        fh.writelines(json.dumps(row) + "\n" for row in rows)


def _setup(iso, age=601):
    name = iso.name("wedged")
    uuid, path = iso.seed_transcript(iso.agent_root, extra_lines=[_queue(NOW - age)])
    m = iso.write_mapping(name, uuid=uuid, fleet=iso.name("fleet"))
    world = SimpleNamespace(tmux=SimpleNamespace(capture_pane=lambda n: PANE))
    return name, m, path, world


def test_wed_01_all_conditions_and_config_boundary(iso):
    name, m, path, world = _setup(iso)
    result = wedge.detect(iso.cfg, world, name, now=NOW)
    assert result["pending_age_s"] == 601
    assert "WARN WEDGED" in result["warning"]
    assert f"cct draft {name} --recover THEN cct restart {name}" in result["warning"]
    assert "both steps required" in result["warning"]
    assert iso.cfg.wedge_minutes == 10
    assert not wedge.detect(replace(iso.cfg, wedge_minutes=11), world, name, now=NOW)
    assert not wedge.detect(iso.cfg, world, name, now=NOW - 1)  # exactly 10m is not older
    assert wedge.detect(replace(iso.cfg, wedge_minutes=5), world, name, now=NOW - 1)
    assert not wedge.detect(iso.cfg, world, name, now=NOW - 1000)  # future evidence
    assert not wedge.detect(iso.cfg, world, name, pane=DRAFT, now=NOW)  # no modal
    assert not wedge.detect(iso.cfg, world, name, pane=MODAL + "❯\n", now=NOW)  # dismissed
    assert not wedge.detect(iso.cfg, world, name, state="cooking", now=NOW)
    assert not wedge.detect(iso.cfg, world, name, state="needs_login", now=NOW)
    assert not wedge.detect(
        iso.cfg, world, name, pane=PANE + "Cooking (esc to interrupt)\n", state="idle", now=NOW
    )  # busy marker outside peek's six-row window still wins
    # A currently open dialog can block turn-start even without a visible draft.
    assert wedge.detect(iso.cfg, world, name, pane=MODAL, now=NOW)
    _append(path, _queue(NOW, op="remove"))
    assert not wedge.detect(iso.cfg, world, name, now=NOW)  # idle + modal alone is not WEDGED
    assert engines.open_modal("claude", "Enter to confirm\n❯ typed draft")
    assert not engines.open_modal("claude", "ordinary text\n❯ typed draft")
    assert peek.pane_state("claude", "\n❯\n\n") == "idle"


def test_pane_state_sees_a_dialog_mark_above_the_six_row_tail():
    fixtures = Path(__file__).parent.parent / "dash" / "tests" / "fixtures"
    always = (fixtures / "opencode-perm-always.txt").read_text()
    assert peek.pane_state("opencode", always) == "blocked"
    above = "enter confirm esc dismiss\n" + "row\n" * 8 + "ctrl+p commands\n"
    assert peek.pane_state("opencode", above) == "blocked"
    # codex keeps the six-row tail: its startup update banner sits higher and is not a dialog
    banner = "update available\n" + "row\n" * 8 + "\u203a \n"
    assert peek.pane_state("codex", banner) == "idle"
    assert peek.pane_state("opencode", "row\nctrl+p commands\n") == "idle"


@pytest.mark.parametrize(("raw", "want"), [("3.5", 3.5), ("bad", 10), ("-1", 10), ("nan", 10)])
def test_wed_02_threshold_is_profile_config(iso, raw, want):
    profile = Path(iso.state_dir, "wedge-profile")
    profile.write_text(f"CCT_WEDGE_MINUTES={raw}\n")
    env = {**iso.env, "CCT_PROFILE": str(profile)}
    assert Config.from_env(env).wedge_minutes == want
    assert Config.from_env({**env, "CCT_WEDGE_MINUTES": "2"}).wedge_minutes == 2


def test_wed_03_queue_lifecycle_and_incremental_reader(iso):
    _, path = iso.seed_transcript(iso.agent_root)
    assert transcripts.pending_queue(path + "missing") == []
    with open(path, "a") as fh:
        fh.write('broken\n[]\n{"type":"queue-operation","timestamp":"bad"}\n')
    _append(
        path,
        _queue(NOW - 700, content=None),
        _queue(NOW - 700, content=""),
        _queue(NOW - 700),
        _queue(NOW - 650, op="dequeue"),
        {
            "type": "assistant",
            "timestamp": _stamp(NOW - 600),
            "message": {"content": "still waiting"},
        },
        {
            "type": "user",
            "timestamp": _stamp(NOW - 800),
            "message": {"content": "[from sender] please continue"},
        },
        {"type": "user", "timestamp": _stamp(NOW - 600), "message": {"content": "other message"}},
    )
    assert transcripts.pending_queue(path) == [NOW - 700]
    assert transcripts.pending_queue(path) == [NOW - 700]  # no rescanning changes the age
    _append(path, _queue(NOW - 500, op="remove", reason="absorbed_mid_turn"))
    assert transcripts.pending_queue(path) == []
    _append(path, _queue(NOW - 400), _queue(NOW - 100))
    assert transcripts.pending_queue(path) == [NOW - 100]  # re-enqueue resets age
    _append(
        path,
        {
            "type": "user",
            "timestamp": _stamp(NOW),
            "message": {"content": "[from sender] please continue"},
        },
    )
    assert transcripts.pending_queue(path) == []


def test_wed_04_parked_and_inflight_inbound(iso, monkeypatch):
    name, m, path, world = _setup(iso)
    _append(path, _queue(NOW, op="remove"))
    inbox.park(iso.cfg, name, "sender", "parked")
    parked = inbox.rows(iso.cfg, name)[0]
    parked["ts"] = _stamp(NOW - 700)
    Path(inbox.path(iso.cfg, name)).write_text(json.dumps(parked) + "\n")
    assert wedge.detect(iso.cfg, world, name, now=NOW)["pending_age_s"] == 700
    Path(inbox.path(iso.cfg, name)).write_text('{"ts":"garbage"}\n')
    assert not wedge.detect(iso.cfg, world, name, now=NOW)
    monkeypatch.setattr(outbox.time, "time", lambda: NOW - 800)
    msg_id = outbox.open_row(
        iso.cfg, name, sender="sender", text="new request", pane_text="[from sender] new request"
    )
    assert wedge.detect(iso.cfg, world, name, now=NOW)["pending_age_s"] == 800
    _append(
        path,
        {
            "type": "user",
            "timestamp": _stamp(NOW - 600),
            "message": {"content": "[from sender] new request"},
        },
    )
    assert not wedge.detect(iso.cfg, world, name, now=NOW)  # sender died AFTER consumption
    outbox.close(iso.cfg, name, msg_id, "confirmed")
    msg_id = outbox.open_row(
        iso.cfg, name, sender="sender", text="absorbed", pane_text="[from sender] absorbed"
    )
    _append(
        path,
        _queue(NOW - 800, content="[from sender] absorbed"),
        _queue(
            NOW - 790, content="[from sender] absorbed", op="remove", reason="absorbed_mid_turn"
        ),
    )
    assert not wedge.detect(iso.cfg, world, name, now=NOW)  # consumed without a user row
    outbox.close(iso.cfg, name, msg_id, "confirmed")
    # No transcript is available on some engines: an open send journal still proves pending work.
    outbox.open_row(iso.cfg, name, sender="sender", text="unread", pane_text="unread")
    assert wedge.detect(iso.cfg, world, name, m={"engine": "opencode"}, now=NOW)
    monkeypatch.setattr(outbox, "inflight", lambda *a: [{"t": "bad"}, {"t": True}])
    assert not wedge.detect(iso.cfg, world, name, now=NOW)


def _live_wedge(iso):
    name = iso.name("livewedge")
    uuid, path = iso.seed_transcript(iso.agent_root, extra_lines=[_queue(time.time() - 700)])
    iso.write_mapping(name, uuid=uuid, fleet=iso.name("fleet"))
    script = Path(iso.state_dir, "modal.py")
    script.write_text(f"import time\nprint({PANE!r}, flush=True)\ntime.sleep(300)\n")
    iso.raw_session(name, "python3 " + shlex.quote(str(script)))
    wait_for(lambda: "pasted questionnaire" in iso.pane_text(name), desc="visible modal + draft")
    return name, path


def test_wed_05_peek_who_top_and_monitor_surface_warning_read_only(iso):
    name, path = _live_wedge(iso)
    before = Path(path).read_bytes()
    pane = iso.pane_snapshot(name)
    pid = iso.tmux("display-message", "-p", "-t", f"={name}:", "#{pane_pid}").stdout
    for client in (False, True):
        # A real attached client must remain untouched too. Detection NEVER auto-recovers.
        from contextlib import nullcontext

        with attached(iso, name) if client else nullcontext():
            text = iso.run("peek", name, check=0).stdout
            assert "WARN WEDGED" in text and "both steps required" in text
            data = json.loads(iso.run("peek", name, "--json", check=0).stdout)
            assert data["wedged"] and data["pending_age_s"] >= 700
            assert "WEDGED" in iso.run("who", iso.name("fleet"), check=0).stdout
            who = json.loads(iso.run("who", iso.name("fleet"), "--json", check=0).stdout)
            assert who[0]["wedged"] and "WARN WEDGED" in who[0]["warning"]
            assert monitor.classify(iso.cfg, World(iso.cfg), name) == "wedged"
            sweep = io.StringIO()
            states = monitor.monitor_pass(
                iso.cfg, World(iso.cfg), auto=True, reap="on", after=0, out=sweep
            )
            assert states[name] == "wedged"
            assert "⚠" in sweep.getvalue()
            rows = json.loads(iso.run("top", "--json", check=0).stdout)
            assert next(r for r in rows if r["name"] == name)["state"] == "wedged"
    out = io.StringIO()
    peek.peek(iso.cfg, World(iso.cfg), name, out=out)
    assert "WARN WEDGED" in out.getvalue()
    assert Path(path).read_bytes() == before
    assert iso.pane_snapshot(name) == pane
    assert iso.tmux("display-message", "-p", "-t", f"={name}:", "#{pane_pid}").stdout == pid
    _append(path, _queue(time.time(), op="remove"))
    assert json.loads(iso.run("peek", name, "--json", check=0).stdout)["wedged"] is False
    assert "WEDGED" not in iso.run("who", iso.name("fleet"), check=0).stdout
    assert (
        "wedged" not in json.loads(iso.run("who", iso.name("fleet"), "--json", check=0).stdout)[0]
    )


def test_wed_06_dash_warning_surfaces(iso):
    script = Path(__file__).resolve().parents[1] / "dash" / "tests" / "test_wedge.py"
    result = subprocess.run(
        [sys.executable, str(script)], env=iso.env, capture_output=True, text=True, timeout=15
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "WED-06:" in result.stdout
