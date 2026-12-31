"""cct.channels step 1: the interface, the fallback rules, the state helpers. No engine wired.

What these pin (cct-lanes-master's edits to CHANNEL-DESIGN.md): a pane fallback is allowed only
when the text was provably never written; open() and state() have a hard short timeout and a dead
endpoint is remembered, so a broken channel never adds seconds to a send; the shadow log is capped.
"""

import json
import os
import time
from types import SimpleNamespace

import pytest
from channel_fake import FakeChannel, refused

from cct import channels
from cct.channels import (
    ChannelError,
    DeadMemory,
    Endpoint,
    NotWrittenError,
    State,
    WriteUnknownError,
)

EP = Endpoint("unix", "/run/agent/ch.sock", "/run/agent/secret")


@pytest.fixture(autouse=True)
def _clean_registry():
    saved = dict(channels.base.REGISTRY)
    channels.base.REGISTRY.clear()
    yield
    channels.base.REGISTRY.clear()
    channels.base.REGISTRY.update(saved)


def _cfg(value=None):
    return SimpleNamespace(env={} if value is None else {"CCT_CHANNEL": value})


def test_chn_01_the_flag_defaults_off_and_junk_reads_off():
    assert channels.mode(_cfg()) == "off"
    assert [channels.mode(_cfg(v)) for v in ("shadow", " ON ", "yes", "")] == [
        "shadow",
        "on",
        "off",
        "off",
    ]


def test_chn_02_open_returns_the_channel_and_hands_it_the_endpoint():
    ch = FakeChannel()
    channels.register("fake", lambda: ch)
    got, why = channels.open_channel("fake", EP, DeadMemory())
    assert got is ch and why == "" and ch.opened == EP


def test_chn_03_a_failed_open_falls_back_and_the_endpoint_is_remembered_dead():
    made = []

    def factory():
        made.append(1)
        return FakeChannel(open=refused)

    channels.register("fake", factory)
    dead = DeadMemory()
    got, why = channels.open_channel("fake", EP, dead)
    assert got is None and "connect refused" in why
    got, why = channels.open_channel("fake", EP, dead)
    assert (got, why) == (None, "dead-memory") and len(made) == 1  # not even built again


def test_chn_04_a_black_holed_endpoint_costs_the_timeout_once_then_nothing():
    calls = []
    channels.register("fake", lambda: FakeChannel(open=lambda: (calls.append(1), time.sleep(2))))
    dead = DeadMemory()
    t0 = time.monotonic()
    got, why = channels.open_channel("fake", EP, dead, timeout=0.05)
    first = time.monotonic() - t0
    assert got is None and "timed out" in why and first < 0.5
    assert channels.open_channel("fake", EP, dead, timeout=0.05)[1] == "dead-memory"
    time.sleep(0.1)
    assert len(calls) == 1  # the second try inside the window never reached the endpoint


def test_chn_05_the_dead_window_expires():
    now = [100.0]
    dead = DeadMemory(ttl=60.0, clock=lambda: now[0])
    dead.mark("k")
    assert dead.dead("k") and not dead.dead("other")
    now[0] += 59.9
    assert dead.dead("k")
    now[0] += 0.2
    assert not dead.dead("k")


def test_chn_06_an_unknown_adapter_name_is_a_reason_not_an_error():
    assert channels.open_channel("nope", EP, DeadMemory()) == (None, "no adapter named 'nope'")


def test_chn_07_only_a_provably_unwritten_message_may_fall_back():
    ok = FakeChannel()
    receipt, why = channels.attempt(ok, "hi", "queue")
    assert receipt and receipt.ok and why == "" and ok.sent == [("hi", "queue")]
    refused_ch = FakeChannel(deliver=refused)
    assert channels.attempt(refused_ch, "hi") == (None, "connect refused")
    assert refused_ch.sent == []

    def reset():
        raise WriteUnknownError("reset after the write started")

    with pytest.raises(WriteUnknownError):  # rc 5: never a pane fallback, never a resend
        channels.attempt(FakeChannel(deliver=reset), "hi")

    def boom():
        raise RuntimeError("bug")

    with pytest.raises(RuntimeError):  # anything else is not a licence to retype either
        channels.attempt(FakeChannel(deliver=boom), "hi")
    assert issubclass(NotWrittenError, ChannelError) and issubclass(WriteUnknownError, ChannelError)


def test_chn_08_a_bare_notwritten_still_gives_a_reason():
    def bare():
        raise NotWrittenError

    assert channels.attempt(FakeChannel(deliver=bare), "x") == (None, "not written")


def test_chn_09_state_is_bounded_and_a_broken_channel_reads_unknown():
    dead = DeadMemory()
    assert channels.timed_state(FakeChannel(kind="busy"), dead, "k") == State("busy", 0, 0)
    calls = []
    slow = FakeChannel(state=lambda: (calls.append(1), time.sleep(2)))
    t0 = time.monotonic()
    assert channels.timed_state(slow, dead, "k", timeout=0.05).kind == "unknown"
    assert time.monotonic() - t0 < 0.5 and dead.dead("k")
    assert channels.timed_state(slow, dead, "k", timeout=0.05).kind == "unknown"  # remembered
    time.sleep(0.1)
    assert len(calls) == 1  # the second read never asked the channel
    bad = FakeChannel(kind="sleeping")  # a kind outside the contract is not trusted
    assert channels.timed_state(bad, DeadMemory(), "j").kind == "unknown"


@pytest.mark.parametrize(
    ("marker", "kind", "age", "want"),
    [
        ("idle", "busy", 10, "cooking"),
        ("idle", "needs_approval", 10, "blocked"),
        ("cooking", "idle", 10, "idle"),
        ("idle_bg", "idle", 10, "idle_bg"),  # the pane sees background work, the channel does not
        ("cooking", "unknown", 0, "cooking"),
        ("cooking", "idle", 6000, "cooking"),  # stale: the markers stand
        ("blocked", "busy", 6000, "blocked"),
        # a channel idle must never hide a human's draft, a dialog or an error from the pane
        ("input_busy", "idle", 10, "input_busy"),
        ("blocked", "idle", 10, "blocked"),
        ("needs_login", "idle", 10, "needs_login"),
        ("usage_capped", "idle", 10, "usage_capped"),
        ("rate_limited", "busy", 10, "rate_limited"),
        ("wedged", "needs_approval", 10, "wedged"),
        ("dead-pane", "idle", 10, "dead-pane"),
        ("input_busy", "needs_approval", 10, "blocked"),  # an approval is still worth naming
    ],
)
def test_chn_10_a_fresh_channel_state_replaces_the_markers(marker, kind, age, want):
    assert channels.effective_state(marker, State(kind, age)) == want


def test_chn_11_busy_send_semantics_decide_whether_a_send_waits():
    plan = channels.plan_send
    for engine_kind in ("queue", "steer", "preempt", "reject"):
        assert plan(engine_kind, "idle") == "now"
        assert plan(engine_kind, "needs_approval") == "wait"
        assert plan(engine_kind, "needs_approval", fast=True) == "wait"
    assert plan("queue", "unknown") == "now"  # only a queue can take a send blind
    for other in ("steer", "preempt", "reject"):
        assert plan(other, "unknown") == "wait" == plan(other, "unknown", fast=True)
    assert plan("queue", "busy") == "now"  # the engine queues it
    assert plan("queue", "busy", fast=True) == "now"
    assert plan("steer", "busy") == "wait" and plan("steer", "busy", fast=True) == "steer"
    for never_cancel in ("preempt", "reject"):  # a second prompt would cancel or error
        assert plan(never_cancel, "busy") == "wait"
        assert plan(never_cancel, "busy", fast=True) == "wait"


def test_chn_12_state_is_published_atomically_and_read_back(tmp_path):
    d = str(tmp_path / "run")
    assert channels.read_state(d) is None
    channels.publish_state(d, "busy", "channel", 7)
    got = channels.read_state(d)
    assert got and (got["state"], got["source"], got["seq"]) == ("busy", "channel", 7)
    assert list(os.listdir(d)) == ["state.json"]  # no temp file left behind
    open(os.path.join(d, "state.json"), "w").write("{torn")
    assert channels.read_state(d) is None
    open(os.path.join(d, "state.json"), "w").write("[1]")
    assert channels.read_state(d) is None


def test_chn_13_the_shadow_log_rotates_at_its_cap(tmp_path):
    path = str(tmp_path / "channel-shadow.jsonl")
    for i in range(3):
        channels.shadow_log(path, {"i": i, "pad": "x" * 100}, cap=200)
    rows = [json.loads(ln) for p in (path + ".000001", path) for ln in open(p)]
    assert [r["i"] for r in rows] == [0, 1, 2] and os.path.getsize(path) < 200 + 150


def test_chn_14_subscribers_hear_every_transition_and_approvals_round_trip():
    ch = FakeChannel()
    heard = []
    ch.subscribe(lambda s: heard.append(s.kind))
    ch.move("busy")
    ch.move("needs_approval")
    ch.move("idle")
    assert heard == ["busy", "needs_approval", "idle"]
    ch.pending = [channels.Approval("a1", "bash", "touch x", ("allow", "deny"))]
    assert ch.approvals()[0].tool == "bash"
    ch.answer("a1", "allow")
    assert ch.approvals() == [] and ch.answers == [("a1", "allow")]
    ch.interrupt()
    assert ch.interrupted == 1 and ch.cursor().store == "fake.jsonl"
    ch.close()
    assert ch.closed


def test_chn_13_a_hung_open_does_not_keep_the_process_alive():
    """`_bounded` runs on a daemon thread: the interpreter must exit while an open() still hangs."""
    import subprocess
    import sys

    code = (
        "import time\n"
        "from cct import channels\n"
        "from cct.channels import DeadMemory, Endpoint\n"
        "from channel_fake import FakeChannel\n"
        "channels.register('f', lambda: FakeChannel(open=lambda: time.sleep(30)))\n"
        "ep = Endpoint('http', 'x', 's')\n"
        "got, why = channels.open_channel('f', ep, DeadMemory(), timeout=0.05)\n"
        "assert got is None and 'timed out' in why\n"
    )
    here = os.path.dirname(os.path.abspath(__file__))
    t0 = time.monotonic()
    r = subprocess.run(
        [sys.executable, "-c", code],
        cwd=here,
        env={**os.environ, "PYTHONPATH": os.pathsep.join([os.path.dirname(here), here])},
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert r.returncode == 0, r.stderr
    assert time.monotonic() - t0 < 5  # a joined worker would have held it for the full 30 s
