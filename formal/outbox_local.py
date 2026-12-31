"""Local send journal (cct/outbox.py replay + the live send in messaging.send): MODEL.

World: one target pane. Row r0 was left in flight by a sender that died before Enter (stranded,
state `open`). Two replayers A and B (any two of: the parked watcher, the minute timer, the monitor
sweep, a revive) and one live sender S whose own row r1 was opened AFTER r0.

A replayer (outbox.replay, outbox.py:575):
  plan    NO lock: read the stranded rows, decide per row (open -> RETYPE)            :597-609
  keys    under the global injection lock (_replay_keys, :516): skip if the row is no longer in
          flight; close FOUND if the transcript shows it; pane path: stop unless the pane reads
          ready; else type + mark_entered
  verify  NO lock (B4, :610-613): up to send_verify_timeout, then close CONFIRMED / UNCONFIRMED
The live sender (messaging.py:2355-2412): replay(exclude=own) first; whatever replay returns
(also [] because it stopped), it then types its own payload. A busy claude/codex pane takes
typed input into its queue, so S does not need the pane idle (queue_busy, messaging.py:2264).

carrier=True is the pty/ipc path: `deliver` is given, so `_pane_ready` is not asked (:551).

FIX switches (work order W5):
  fix_claim     keys re-reads the row under the lock and leaves it alone while another LIVE
                replayer has it `entered` and unverified
  fix_behind    a live send that could not get the older stranded rows out first parks its own
                row behind them (rc 5 QUEUED) instead of typing

Run: python3 -m formal.outbox_local
"""

from __future__ import annotations

from typing import NamedTuple

from formal import mc


class Cfg(NamedTuple):
    carrier: bool = False
    transcript: bool = True  # False: an engine with no transcript record (best effort)
    fix_claim: bool = False
    fix_behind: bool = False


class St(NamedTuple):
    r0: str = "open"  # open | entered:<who> | closed
    r1: str = "new"  # new | open | typed | parked
    lock: str = ""
    pane: str = "idle"  # idle | busy
    shown: bool = False  # the transcript shows r0's payload
    ran: int = 0  # how many times r0 was typed AND submitted
    over: bool = False  # ghost: r1 typed while r0 was in flight and never typed
    rep: tuple = (("plan", ""), ("plan", ""))  # A, B: (pc, verdict)
    s: str = "start"  # start | plan | keys | verify | own | end


WHO = ("A", "B", "S")


def keys(c: Cfg, s: St, who: str, verdict: str):
    """_replay_keys under the lock: returns (label, state, typed?)."""
    if s.r0 == "closed":
        return "row no longer in flight: skip", s, False
    if c.transcript and s.shown:
        return "found in the transcript: close FOUND", s._replace(r0="closed"), False
    if c.fix_claim and s.r0.startswith("entered:"):
        return "another replayer holds the row: leave it", s, False
    if not c.carrier and s.pane != "idle":
        return "pane not ready: replay deferred (stop)", s, False
    return f"TYPES r0 ({verdict})", s._replace(r0=f"entered:{who}", pane="busy", ran=s.ran + 1), True


def replayer(c: Cfg, s: St, i: int):
    who = WHO[i]
    pc, verdict = s.rep[i]

    def to(t: St, pc: str, v: str = verdict) -> St:
        return t._replace(rep=t.rep[:i] + ((pc, v),) + t.rep[i + 1 :])

    if pc == "plan" and s.r0 != "closed":
        if s.r0 == "open":
            yield f"{who} plans: RETYPE", to(s, "keys", "RETYPE")
        elif c.transcript:  # entered by someone: wait out the window, then absence is evidence
            yield f"{who} plans: entered, window over, RETYPE", to(s, "keys", "RETYPE")
        else:
            yield f"{who} plans: entered, no transcript: BLIND", to(s._replace(r0="closed"), "end")
    elif pc == "keys" and not s.lock:
        label, t, typed = keys(c, s, who, verdict)
        yield f"{who} under the lock: {label}", to(t, "verify" if typed else "end")
    elif pc == "verify":
        yield f"{who} verify ends: close", to(s._replace(r0="closed"), "end")


def sender(c: Cfg, s: St):
    if s.s == "start":
        yield "S opens its row r1 (after r0)", s._replace(r1="open", s="plan")
    elif s.s == "plan":
        yield "S replay: plans", s._replace(s="keys" if s.r0 != "closed" else "own")
    elif s.s == "keys" and not s.lock:
        label, t, typed = keys(c, s, "S", "RETYPE")
        yield f"S replay under the lock: {label}", t._replace(s="verify" if typed else "own")
    elif s.s == "verify":
        yield "S replay verify ends: close", s._replace(r0="closed", s="own")
    elif s.s == "own" and not s.lock:
        stuck = s.r0 != "closed" and s.ran == 0
        if c.fix_behind and stuck:
            yield "S parks r1 behind r0 (rc 5 QUEUED)", s._replace(r1="parked", s="end")
        else:
            yield "S TYPES its own r1", s._replace(r1="typed", pane="busy", over=s.over or stuck, s="end")


def world(c: Cfg, s: St):
    if c.transcript and s.ran and not s.shown:
        yield "transcript shows r0", s._replace(shown=True)
    if s.pane == "busy" and (s.shown or not c.transcript or s.ran == 0):
        yield "turn ends: pane idle", s._replace(pane="idle")
    if s.pane == "idle" and s.r1 != "typed" and s.ran == 0:
        yield "the agent starts a turn of its own: pane busy", s._replace(pane="busy")


def make_step(c: Cfg):
    def step(s: St):
        yield from replayer(c, s, 0)
        yield from replayer(c, s, 1)
        yield from sender(c, s)
        yield from world(c, s)

    return step


def at_most_once(s: St) -> bool:
    """A stranded row is typed-and-submitted at most once, however many replayers wake up."""
    return s.ran <= 1


def no_overtake(s: St) -> bool:
    """A live send never lands before an older row for the same target that is still in flight."""
    return not s.over


def run(c: Cfg, props) -> mc.Result:
    return mc.check([St()], make_step(c), props)


def test_today() -> None:
    """COUNTEREXAMPLES today (work order W5)."""
    for c, name, prop in (
        (Cfg(carrier=True), "at_most_once", at_most_once),
        (Cfg(transcript=False), "at_most_once", at_most_once),
        (Cfg(), "no_overtake", no_overtake),
    ):
        r = run(c, {name: prop})
        mc.must_fail(f"outbox_local {name} {c}", r, name)
        print("   " + " ; ".join(label for label, _ in r.trace[1:]))


def test_pane_path_with_transcript_is_exactly_once() -> None:
    """PROOF for today's code: on the pane path of an engine WITH a transcript, two replayers and
    a live sender never submit a stranded row twice (the pane-ready check carries it)."""
    mc.must_hold("outbox_local pane+transcript at_most_once", run(Cfg(), {"at_most_once": at_most_once}))


def test_fixed() -> None:
    """PROOF that W5's two changes close both, on every carrier/engine combination."""
    for carrier in (False, True):
        for transcript in (False, True):
            c = Cfg(carrier, transcript, fix_claim=True, fix_behind=True)
            mc.must_hold(f"outbox_local fixed {c}", run(c, {"at_most_once": at_most_once, "no_overtake": no_overtake}))


if __name__ == "__main__":
    test_today()
    test_pane_path_with_transcript_is_exactly_once()
    test_fixed()
