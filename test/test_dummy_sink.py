"""Functional pins for the SND pre-req harness features (review kit §1):
byte-accurate received sink, bracketed-paste single-message arrival, and the
BUSY_SECONDS busy-then-idle mode. SND's own cases build on these."""

import pytest
from conftest import wait_for

pytestmark = pytest.mark.integration


def _spawned(iso, suffix, **env):
    name = iso.name(suffix)
    iso.run(name, "--detach", env=env or None, check=0)
    if not env:
        iso.wait_ready(name)
        # let the detached titler finish its /rename before typing anything —
        # otherwise our keystrokes interleave with its injection
        wait_for(lambda: "Renamed to:" in iso.pane_text(name), desc="titler done")
    return name, iso.read_mapping(name)["uuid"]


def test_received_sink_records_exact_arrival(iso):
    name, sid = _spawned(iso, "sink")
    iso.tmux("send-keys", "-t", f"={name}:", "-l", "hello sink")
    iso.tmux("send-keys", "-t", f"={name}:", "Enter")
    recs = wait_for(
        lambda: [r for r in iso.dummy_received(sid) if not r["text"].startswith("/rename ")],
        desc="received record",
    )
    assert recs[-1]["text"] == "hello sink"
    assert recs[-1]["raw"].endswith(("\r", "\n"))


def test_bracketed_paste_multiline_is_one_message(iso):
    name, sid = _spawned(iso, "paste")
    iso.tmux("set-buffer", "-b", "b1", "line one\nline two\nline three")
    iso.tmux("paste-buffer", "-p", "-b", "b1", "-t", f"={name}:")
    iso.tmux("send-keys", "-t", f"={name}:", "Enter")
    recs = wait_for(
        lambda: [r for r in iso.dummy_received(sid) if not r["text"].startswith("/rename ")],
        desc="paste record",
    )
    assert len(recs) == 1  # ONE message, not three
    assert recs[0]["text"] == "line one\nline two\nline three"
    assert "\x1b[200~" in recs[0]["raw"]  # arrived bracketed


def test_busy_seconds_busy_then_idle(iso):
    name, sid = _spawned(iso, "busysec", BUSY_SECONDS="2")
    wait_for(lambda: "esc to interrupt" in iso.pane_text(name), desc="mid-turn at boot")
    assert "❯" not in iso.pane_text(name)  # busy, not idle
    wait_for(
        lambda: "❯" in iso.pane_text(name), timeout=8, desc="target goes idle after the long turn"
    )
    assert "long turn done" in iso.pane_text(name)
