"""BIG + HIGH sections — the body rides stdin; --high types no key of its own (review B7/B8).

BIG: `tmux set-buffer <text>` carried the message on ARGV. Measured on tmux 3.4: refused with
"command too long" from ~20 000 chars (16 000 passes), and the refusal surfaced as rc 3 -- the
RETRYABLE class -- for a body that was permanently too big. `load-buffer -` over stdin took
300 KB. The body now rides stdin, which also keeps the message text out of `ps`.

HIGH: --high used to type Escape into a cooking pane, which stops the agent (incident
2026-12-26). It now types nothing before the paste, for any engine, and waits out a compaction.
"""

import types

import pytest
from test_snd import arrivals, send, spawn_ready

from cct import messaging
from cct.errors import CctError
from cct.throttle import throttle


# ── BIG-01 a 40 KB body is delivered whole, rc 0 ─────────────────────────────
@pytest.mark.integration
def test_big_01_a_forty_kilobyte_body_is_delivered_whole(iso):
    # RAW-MODE PTY, like the real TUI: the dummy's default cooked pty is subject to the line
    # discipline's 4095-byte canonical limit, which silently drops a long line -- a limit no
    # real engine has (claude reads raw). PASTE_COLLAPSE is the dummy's raw-mode seam.
    name, uuid = spawn_ready(iso, "big", DUMMY_PASTE_COLLAPSE="1")
    body = ("lorem ipsum dolor sit amet " * 1500)[:40000] + " END-OF-BIG"
    path = f"{iso.cct_dir}/big.txt"
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(body)
    r = send(iso, "--file", path, name, env={"CCT_SEND_VERIFY_TIMEOUT": "20"}, timeout=90)
    assert r.returncode == 0, r.stderr[-400:]
    got = arrivals(iso, uuid, "END-OF-BIG")
    assert len(got) == 1 and got[0]["text"].endswith(body)  # byte-exact, once


@pytest.mark.integration
@pytest.mark.parametrize("size", [4001, 20000, 60000])
def test_big_01b_dashboard_sized_bodies_arrive_whole_and_once_via_file(iso, size):
    """Dashboard-sized bodies (limit 200 000 chars, long ones ride `cct send --file`).

    4 001, 20 000 and 60 000 characters each arrive byte-exact, as ONE message, in order.
    """
    name, uuid = spawn_ready(iso, f"bigd{size}", DUMMY_PASTE_COLLAPSE="1")
    body = ("line é ünï 0123456789 " * 9000)[: size - 4] + " END"
    path = f"{iso.cct_dir}/bigd{size}.txt"
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(body)
    r = send(iso, "--file", path, name, env={"CCT_SEND_VERIFY_TIMEOUT": "30"}, timeout=120)
    assert r.returncode == 0, r.stderr[-400:]
    got = arrivals(iso, uuid, " END")
    assert len(got) == 1 and got[0]["text"].endswith(body)


def test_big_02_inject_feeds_the_body_over_stdin_never_argv(iso):
    """The unit pin: load-buffer with `-` and the text on stdin; set-buffer never called."""
    calls = []

    class Tmux:
        def has_human_client(self, name):
            return False

        def capture_pane(self, name, scrollback=0):
            return " ❯ \n"

        def cursor(self, name):
            return (3, 0)

        def capture_pane_esc(self, name):
            return " ❯ \n"

        def run(self, *args, stdin=None):
            calls.append((args, stdin))
            return types.SimpleNamespace(returncode=0, stderr="")

        def send_enter(self, name):
            return True

        def has_session(self, name):  # pragma: no cover  # defensive-unreachable (fake surface)
            return True

    messaging._inject(
        iso.cfg, types.SimpleNamespace(tmux=Tmux()), iso.name("x"), "claude", "x" * 30000
    )
    load = [c for c in calls if c[0][0] == "load-buffer"]
    assert len(load) == 1 and load[0][1] == "x" * 30000 and "-" in load[0][0]
    assert "paste-buffer" in load[0][0]  # S2: the paste rides the same exec
    assert not [c for c in calls if c[0][0] == "set-buffer"]
    assert all(len(a) < 100 for c in calls for a in c[0])  # nothing body-sized on argv


# ── HIGH-01/02 --high skips the idle wait and nothing else ──────────────────
def _settle_high(iso, monkeypatch, engine, states, pane):
    """_settle_first(high=True) over scripted states; returns (state, waits, tmux keystrokes)."""
    seq = iter(states)
    monkeypatch.setattr(messaging, "_die_if_dead", lambda *a: None)
    monkeypatch.setattr(messaging, "_classify", lambda *a, **k: next(seq, states[-1]))
    keys, ticks = [], []
    tmux = types.SimpleNamespace(
        run=lambda *a, **k: keys.append(a), has_human_client=lambda name: False
    )
    obs = types.SimpleNamespace(pane_text=lambda: pane, wait_tick=lambda: ticks.append(1))
    state, _ = messaging._settle_first(
        iso.cfg, types.SimpleNamespace(tmux=tmux), iso.name("t"), engine, obs, None, {},
        high=True, ipc_sock=None, pty_sock=None, queue_busy=False, skip_wait=False, resumed=False,
    )  # fmt: skip
    return state, len(ticks), keys


@pytest.mark.parametrize("engine", ["claude", "codex", "opencode"])
def test_high_01_a_cooking_pane_gets_no_key_and_no_wait(iso, monkeypatch, engine):
    got = _settle_high(iso, monkeypatch, engine, ["cooking", "idle"], "working")
    assert got == ("cooking", 0, [])


def test_high_02_a_compaction_is_waited_out(iso, monkeypatch):
    """The old Escape ended a compaction; without it the paste would be swallowed."""
    pane = "✻ Compacting conversation… (esc to interrupt)\n❯ "
    got = _settle_high(iso, monkeypatch, "claude", ["cooking", "idle"], pane)
    assert got == ("idle", 1, [])


@pytest.mark.parametrize("state", ["blocked", "needs_login", "rate_limited"])
def test_high_03_a_blocked_pane_is_still_refused(iso, monkeypatch, state):
    monkeypatch.setattr(messaging.autoresume, "answer_resume_picker", lambda *a: "no")
    with pytest.raises(CctError, match="cct send: "):
        _settle_high(iso, monkeypatch, "claude", [state], "a dialog")


def test_throttle_gap_false_takes_the_lock_only(iso, monkeypatch):
    """gap=False: exclusive on the lock, no min-gap sleep, no stamp write."""
    import dataclasses
    import fcntl
    import os
    import time as _time

    cfg = dataclasses.replace(iso.cfg, send_throttle=5.0)
    os.makedirs(os.path.dirname(cfg.send_stamp), exist_ok=True)
    # "just now" (gap=True would sleep ~5 s); the newline is something a rewrite would drop
    planted = f"{int(_time.time())}\n"
    with open(cfg.send_stamp, "w") as fh:
        fh.write(planted)
    slept = []
    monkeypatch.setattr(messaging.time, "sleep", slept.append)
    t0 = _time.monotonic()
    with (
        throttle(cfg, gap=False),
        open(cfg.send_lock, "a") as probe,
        pytest.raises(BlockingIOError),
    ):
        fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)  # held
    assert _time.monotonic() - t0 < 1.0 and slept == []
    with open(cfg.send_stamp) as fh:
        assert fh.read() == planted  # not rewritten
