"""CMP: `cct compact` types /compact only into an IDLE claude pane, then waits for "Compacted".

Unit level on purpose (a fake pane, no tmux/engine): the gate's wall time must not grow."""

import dataclasses
import subprocess
import sys
import types

import pytest

from cct import compact, messaging, monitor, remote, transcripts
from cct.config import Config
from cct.errors import EXIT_BLOCKED, EXIT_FAILED, EXIT_OK, EXIT_UNCONFIRMED, EXIT_USAGE, CctError


class Pane:
    """A fake pane: each capture pops the next scripted screen (the last one repeats)."""

    def __init__(self, *screens):
        self.screens = list(screens)

    def capture_pane(self, name):
        return self.screens.pop(0) if len(self.screens) > 1 else self.screens[0]


def world(*screens, engine="claude", live=True):
    return types.SimpleNamespace(
        has_live=lambda n: live,
        mapping=lambda n: {"engine": engine},
        tmux=Pane(*screens),
    )


@pytest.fixture
def cfg(tmp_path):
    return Config.from_env({"HOME": str(tmp_path), "PATH": "/usr/bin:/bin", "CCT_TEST_MODE": "1"})


@pytest.fixture
def sent(monkeypatch):
    """Record what messaging.send was asked to type; rc is settable via sent.rc."""
    box = types.SimpleNamespace(rc=0, calls=[], noise="", ids=[""])

    def fake_send(cfg, world, target, msg, **kw):
        box.calls.append((target, msg, kw))
        print(box.noise, end="", file=sys.stderr)  # send's own "typed, unconfirmed" chatter
        return box.rc

    monkeypatch.setattr(transcripts, "locate", lambda cfg, m: "jf")
    # the newest compaction id the transcript shows, one entry per look (the last one repeats)
    monkeypatch.setattr(
        transcripts,
        "last_compaction",
        lambda jf: box.ids.pop(0) if len(box.ids) > 1 else box.ids[0],
    )

    monkeypatch.setattr(messaging, "send", fake_send)
    monkeypatch.setattr(compact.time, "sleep", lambda s: None)
    return box


def state(monkeypatch, value):
    monkeypatch.setattr(monitor, "classify", lambda cfg, w, n: value)


def test_cmp_01_idle_types_the_unstamped_command_and_waits_for_the_marker(cfg, sent, monkeypatch):
    state(monkeypatch, "idle")
    w = world("> ", "Compacting conversation...", "Compacted (ctrl+o)\n> ")
    assert compact.run(cfg, w, ["a1"]) == EXIT_OK
    ((target, msg, kw),) = sent.calls
    assert (target, msg, kw["attribute"]) == ("a1", "/compact", False)  # unstamped


def test_cmp_02_keep_text_follows_the_command(cfg, sent, monkeypatch):
    state(monkeypatch, "idle_bg")
    assert (
        compact.run(cfg, world("> ", "Compacted"), ["--from", "user", "a1", " keep the plan "]) == 0
    )
    assert sent.calls[0][1] == "/compact keep the plan"
    assert sent.calls[0][2]["from_override"] == "user"


@pytest.mark.parametrize(
    ("st", "why"),
    [("cooking", "busy"), ("input_busy", "draft"), ("blocked", "blocked, not idle")],
)
def test_cmp_03_a_busy_or_draft_pane_is_refused_and_nothing_is_typed(
    cfg, sent, monkeypatch, st, why
):
    state(monkeypatch, st)
    with pytest.raises(CctError, match=why) as e:
        compact.run(cfg, world("> "), ["a1"])
    assert e.value.exit_code == EXIT_BLOCKED
    assert sent.calls == []


def test_cmp_04_not_running_and_not_claude_are_refused(cfg, sent, monkeypatch):
    state(monkeypatch, "idle")
    with pytest.raises(CctError, match="not running") as e:
        compact.run(cfg, world("> ", live=False), ["a1"])
    assert e.value.exit_code == EXIT_FAILED
    with pytest.raises(CctError, match="runs codex") as e:
        compact.run(cfg, world("> ", engine="codex"), ["a1"])
    assert e.value.exit_code == EXIT_USAGE
    assert sent.calls == []


def test_cmp_16_a_vibe_pane_compacts_in_its_own_words(cfg, sent, monkeypatch):
    # REAL capture (Vibe 3.2.3): after `/compact` the pane says "Compaction completed."
    import pathlib

    done = pathlib.Path(__file__).parent.joinpath("fixtures", "vibe-compacted.txt").read_text()
    state(monkeypatch, "idle")
    assert compact.run(cfg, world("> ", done, engine="vibe"), ["a1"]) == EXIT_OK
    assert sent.calls[0][1] == "/compact"
    # claude's word is not vibe's: an old claude-style line does not confirm a vibe compaction
    assert (
        compact.run(cfg, world("> ", "Compacted\n> ", engine="vibe"), ["a1", "--timeout", "0.2"])
        == EXIT_UNCONFIRMED
    )


def test_cmp_05_a_send_that_did_not_type_passes_its_code_through(cfg, sent, monkeypatch):
    state(monkeypatch, "idle")
    sent.rc = 9
    assert compact.run(cfg, world("> "), ["a1"]) == 9


def test_cmp_06_no_marker_within_the_timeout_is_unconfirmed(cfg, sent, monkeypatch, capsys):
    state(monkeypatch, "idle")
    sent.rc = EXIT_UNCONFIRMED  # typed but unconfirmed still waits on the pane
    assert compact.run(cfg, world("> "), ["--timeout", "0.01", "a1"]) == EXIT_UNCONFIRMED
    assert "no 'Compacted' line" in capsys.readouterr().err


def test_cmp_07_an_old_marker_is_not_a_new_one_but_a_spinner_that_ended_is(cfg, sent, monkeypatch):
    state(monkeypatch, "idle")
    old = "Compacted (ctrl+o)\n> "
    # the old line alone never counts ...
    assert compact.compact_local(cfg, world(old), "a1", timeout=0.01) == EXIT_UNCONFIRMED
    # ... but spinner-then-prompt with a marker on screen does, even when the count did not rise
    w = world(old, "Compacting conversation...", old)
    assert compact.compact_local(cfg, w, "a1", timeout=30) == EXIT_OK


@pytest.mark.parametrize(
    ("argv", "msg"),
    [
        ([], "usage"),
        (["a", "b", "c"], "usage"),
        (["--from"], "needs a value"),
        (["--timeout"], "needs a value"),
        (["--timeout", "x", "a"], "not a number"),
        (["--timeout", "-1", "a"], "negative"),
        (["--bogus", "a"], "unknown flag"),
        (["a", "x" * 401], "longer than"),
        (["a", "bad\x1b[31mtext"], "control"),
        (["--", "-dash"], "bad target"),
        (["bad name"], "bad target"),
    ],
)
def test_cmp_08_usage_errors_type_nothing(cfg, sent, monkeypatch, argv, msg):
    state(monkeypatch, "idle")
    with pytest.raises(CctError, match=msg):
        compact.run(cfg, world("> "), argv)
    assert sent.calls == []


def test_cmp_09_a_bare_name_a_peer_owns_is_routed_to_one_ssh_hop(cfg, sent, monkeypatch):
    got = []
    monkeypatch.setattr(
        remote,
        "compact",
        lambda cfg, host, name, keep, timeout, origin: (
            got.append((host, name, keep, timeout, origin)) or 0
        ),
    )
    monkeypatch.setattr(messaging, "resolved_sender", lambda cfg, w, o="": o or "me")
    routed = lambda cfg, w, t: ("peer:" + t, True)  # noqa: E731
    assert compact.run(cfg, world("> "), ["--timeout", "5", "--from", "o", "a1", "k"], routed) == 0
    assert compact.run(cfg, world("> "), ["peer2:b2"]) == 0
    # the caller's identity crosses the hop as <session>@<this host>, a label already carrying
    # @host passes through, and with no --from the resolved sender is used (never "unknown-agent")
    host = cfg.host_label
    assert got == [
        ("peer", "a1", "k", 5.0, f"o@{host}"),
        ("peer2", "b2", "", compact.DEFAULT_TIMEOUT, f"me@{host}"),
    ]
    got.clear()
    compact.run(cfg, world("> "), ["--from", "x@elsewhere", "peer3:c3"])
    assert got[0][4] == "x@elsewhere"
    # a name the router does NOT take stays local
    state(monkeypatch, "cooking")
    with pytest.raises(CctError, match="busy"):
        compact.run(cfg, world("> "), ["a1"], lambda c, w, t: (t, False))


def _ssh(monkeypatch, rc, out=("", "")):
    seen = {}

    def fake_run(cfg, host, args, **kw):
        seen.update(host=host, **kw)
        return subprocess.CompletedProcess([], rc, out[0], out[1])

    monkeypatch.setattr(remote, "run", fake_run)
    return seen


def test_cmp_10_the_remote_hop_is_guarded_by_the_feature_and_outlives_the_timeout(cfg, monkeypatch):
    seen = _ssh(monkeypatch, 0)
    cfg = dataclasses.replace(cfg, remote_deadline=60.0)  # a bounded hop: stretched past --timeout
    from cct import display

    monkeypatch.setattr(display, "send_device", lambda cfg, origin: "phone")
    assert remote.compact(cfg, "peer", "a1", "keep it", 200.0, "user@h") == 0
    assert f"{display.DEVICE_ENV}=phone" in seen["script"]  # the device rides with the origin
    assert seen["deadline"] == 230.0
    assert remote.compact(cfg, "peer", "a1", "", 5.0) == 0  # a short timeout keeps the budget
    assert seen["deadline"] == 60.0
    cfg = dataclasses.replace(cfg, remote_deadline=0)
    seen = _ssh(monkeypatch, 0)
    assert remote.compact(cfg, "peer", "a1", "keep it", 200.0, "user@h") == 0
    s = seen["script"]
    assert "grep -q '\"compact\"'" in s and "--timeout 200" in s and "--from" in s
    assert seen["host"] == "peer"
    assert not seen["deadline"]  # unbounded stays unbounded
    seen = _ssh(monkeypatch, 5, ("", "unconfirmed\n"))  # the far rc comes back unchanged
    assert remote.compact(cfg, "peer", "a1", "", 10.0) == 5
    assert "--from" not in seen["script"]


def test_cmp_11_an_unreachable_host_types_nothing(cfg, monkeypatch):
    _ssh(monkeypatch, 255, ("", "boom"))
    with pytest.raises(CctError, match="nothing was typed"):
        remote.compact(cfg, "peer", "a1", "", 10.0)


def test_cmp_12_the_cli_verb_hands_the_shared_router_to_run(cfg, monkeypatch):
    from cct import cli

    got = {}
    monkeypatch.setattr(
        compact, "run", lambda c, w, argv, route=None: got.update(argv=argv, route=route) or 0
    )
    assert cli.cmd_compact(cfg, ["a1"]) == 0
    assert got["argv"] == ["a1"] and got["route"] is cli._cluster_route_send_target


def test_cmp_13_timeout_zero_types_and_does_not_wait(cfg, sent, monkeypatch, capsys):
    state(monkeypatch, "idle")
    w = world("> ")
    w.tmux.capture_pane = lambda n: (
        pytest.fail("a zero timeout must not watch the pane after typing") if sent.calls else "> "
    )
    assert compact.compact_local(cfg, w, "a1", timeout=0) == EXIT_UNCONFIRMED
    assert sent.calls and "not waiting" in capsys.readouterr().err


def test_cmp_14_a_compaction_the_pane_never_showed_is_confirmed_from_the_transcript(
    cfg, sent, monkeypatch, capsys
):
    state(monkeypatch, "idle")
    sent.rc, sent.noise = EXIT_UNCONFIRMED, "cct send: DELIVERED-UNCONFIRMED\n"
    sent.ids = ["u1", "u1", "u2"]  # a new compaction row appears; the pane stays unchanged
    assert compact.compact_local(cfg, world("> "), "a1", timeout=30) == EXIT_OK
    assert "UNCONFIRMED" not in capsys.readouterr().err  # send's chatter is moot once confirmed


def test_cmp_15_send_chatter_is_only_shown_when_the_compaction_is_not_confirmed(
    cfg, sent, monkeypatch, capsys
):
    state(monkeypatch, "idle")
    sent.rc, sent.noise = EXIT_UNCONFIRMED, "cct send: DELIVERED-UNCONFIRMED\n"
    assert compact.compact_local(cfg, world("> "), "a1", timeout=0.01) == EXIT_UNCONFIRMED
    assert "DELIVERED-UNCONFIRMED" in capsys.readouterr().err
    sent.rc, sent.noise = 9, "cct send: queued behind a draft\n"  # not typed: its reason is shown
    assert compact.compact_local(cfg, world("> "), "a1", timeout=30) == 9
    assert "queued behind a draft" in capsys.readouterr().err
