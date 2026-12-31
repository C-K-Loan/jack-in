"""The conformance cases: what EVERY engine x channel must do the same way.

Each case takes a `Ctx` and raises AssertionError with the reason; the rig records pass/fail per
case. `quick` cases are the PR-gate smoke (seconds, reference channel only); the rest are `deep`.
"""

import time

from cct import channels
from cct.channels import ChannelError, NotWrittenError


class Ctx:
    """A running channel, the fake model's request log, and the polling helpers cases share."""

    def __init__(self, harness, ch, fake_log, patience=1.0):
        self.h, self.ch, self.fake_log = harness, ch, fake_log
        self.patience = patience  # scales every wait: a mutant test must not sit out full timeouts

    def requests(self) -> list[dict]:
        import json

        with open(self.fake_log) as fh:
            return [json.loads(ln) for ln in fh if ln.strip()]

    def seen(self, text: str) -> int:
        return sum(1 for r in self.requests() if text in r["last_user"])

    def kind(self) -> str:
        """The channel's state kind; a slow or failed answer is `unknown`, never a verdict."""
        patient = getattr(self.ch, "timeout", None)  # truth, not a live send's 200 ms cap
        try:
            if patient is None:
                return self.ch.state().kind
            return self.ch.state(timeout=patient).kind
        except ChannelError:
            return "unknown"

    def until(self, pred, timeout: float, step: float = 0.005):
        """Seconds until pred() is truthy (its value), or None on timeout."""
        t0 = time.monotonic()
        while time.monotonic() - t0 < timeout * self.patience:
            got = pred()
            if got:
                return time.monotonic() - t0
            time.sleep(step)
        return None

    def idle(self, timeout: float = 5.0) -> bool:
        return self.until(lambda: self.kind() == "idle", timeout) is not None


def case_ack_and_order(c: Ctx) -> None:
    """Three messages, each acknowledged, reach the model once each and in order."""
    texts = [f"order-{i}-{time.monotonic_ns()}" for i in range(3)]
    for t in texts:
        r = c.ch.deliver(t)
        assert r.ok and r.disposition in ("started", "queued", "steered", "submitted"), (
            f"receipt {r}"
        )
        assert c.until(lambda t=t: c.seen(t), 5), f"{t} never reached the model"
        assert c.idle(), "state never returned to idle"
    time.sleep(0.3)  # a late second request (the title call) must have landed
    order = [r["last_user"] for r in c.requests() if "order-" in r["last_user"]]
    assert order == texts, f"model saw {order}, sent {texts} (lost, duplicated or reordered)"


def case_approval(c: Ctx) -> None:
    """A tool call surfaces as needs_approval with the tool named; allow finishes the turn."""
    c.ch.deliver("RUNTOOL approve-me")
    assert c.until(lambda: c.kind() == "needs_approval", 15), "no needs_approval state"
    pend = c.ch.approvals()
    assert pend and pend[0].tool, f"no approval object: {pend}"
    n = len(c.requests())
    c.ch.answer(pend[0].id, "allow")
    assert c.idle(), "turn did not finish after allow"
    assert len(c.requests()) > n, "the engine never sent the tool result back to the model"
    assert c.ch.approvals() == [], "approval still listed after the answer"


def case_deny(c: Ctx) -> None:
    """Deny ends the turn without hanging."""
    c.ch.deliver("RUNTOOL deny-me")
    assert c.until(lambda: c.kind() == "needs_approval", 15)
    c.ch.answer(c.ch.approvals()[0].id, "deny")
    assert c.idle(), "turn hung after deny"


def case_subscribe(c: Ctx) -> None:
    """Every transition is pushed: needs_approval, then idle, in that order."""
    heard: list[str] = []
    c.ch.subscribe(lambda s: heard.append(s.kind))
    c.ch.deliver("RUNTOOL push-me")
    assert c.until(lambda: "needs_approval" in heard, 5), f"not pushed: {heard}"
    c.ch.answer(c.ch.approvals()[0].id, "allow")
    assert c.idle()
    assert c.until(lambda: heard and heard[-1] == "idle", 2), f"idle not pushed: {heard}"


def case_interrupt(c: Ctx) -> None:
    """A running (SLOW, 8 s) turn is stopped and the state follows within 2.5 s."""
    c.ch.deliver("SLOW interrupt-me")
    assert c.until(lambda: c.kind() == "busy", 5), "never busy"
    c.ch.interrupt()
    assert c.idle(2.5), "still busy 2.5 s after interrupt"


def case_dead_endpoint(c: Ctx) -> None:
    """A dead endpoint falls back fast: reason given, nothing written, second try ~free."""
    dead = channels.DeadMemory()
    ep = c.h.dead_endpoint()
    t0 = time.monotonic()
    got, why = channels.open_channel(c.h.channel, ep, dead)
    assert got is None and why, "a dead endpoint opened"
    assert time.monotonic() - t0 < 0.5, "a dead endpoint cost over 500 ms"
    t1 = time.monotonic()
    assert channels.open_channel(c.h.channel, ep, dead) == (None, "dead-memory")
    assert time.monotonic() - t1 < 0.01
    closed = c.h.factory()
    try:
        closed.deliver("x")
    except NotWrittenError:
        return
    raise AssertionError("deliver() on an unopened channel did not raise NotWrittenError")


def case_busy_send(c: Ctx) -> None:
    """A second message while one runs behaves as the channel DECLARES (busy_send)."""
    c.ch.deliver("SLOW first-busy")
    assert c.until(lambda: c.kind() == "busy", 5)
    plan = channels.plan_send(c.ch.busy_send, "busy")
    if c.ch.busy_send == "queue":
        assert plan == "now"
        c.ch.deliver("second-busy")
        assert c.until(lambda: c.seen("second-busy"), 20), "queued message never ran"
        reqs = [r["last_user"] for r in c.requests() if "-busy" in r["last_user"]]
        assert reqs[:2] == ["SLOW first-busy", "second-busy"], f"order {reqs}"
    else:
        assert plan == "wait", f"{c.ch.busy_send} must wait for idle, plan was {plan}"


QUICK = [
    case_ack_and_order,
    case_approval,
    case_deny,
    case_subscribe,
    case_interrupt,
    case_dead_endpoint,
]
DEEP = [case_busy_send]
