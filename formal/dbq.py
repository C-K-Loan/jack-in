"""DB write queue (cct/dbq.py): "every intent reaches the primary once, in the writer's order".
MODEL of one store with two ops: `a` journaled first (QUEUED mode: a detached drainer ships it),
then `b` written THROUGH (`write_through`, dbq.py:429-472: journal, drain the pending rows first,
ship own op, close).

  drainer D     takes `.drain.lock` (non-blocking, dbq.py:578), ships a, closes a, unlocks
  writer W      journal b -> pre-drain: `drain()` returns 0 AT ONCE when the lock is held
                (dbq.py:448-450, :578-580) -> ship b -> close
  the hop       may be lost AFTER the primary's COMMIT (deadline, dropped link)
  the caller    of a through-write that raised rc 3 retries; `make_op` mints a NEW op_id, so the
                primary cannot recognise the retry (the op_id dedupe only covers a re-send)

Properties:
  writer_order     the primary never applies b before a
  honest_failure   a through-write that answered "unreachable, rc 3" was not applied
                   (else the retry applies it twice: `task add`, `fleet-report set` double)
FIX (work order W11): the pre-drain WAITS for a running drainer (bounded) and, if a is still
pending after it, b is left queued behind a; a lost hop leaves the row `sent` (as DESIGN-DB 3.2
says) and the caller is told "queued", so the same op_id is re-sent and answered `found`.

Run: python3 -m formal.dbq
"""

from __future__ import annotations

from typing import NamedTuple

from formal import mc


class St(NamedTuple):
    a: str = "pending"  # pending | sent | closed
    b: str = "new"  # new | pending | sent | closed | unreachable
    lock: str = ""
    d: str = "idle"  # idle | shipping | end
    w: str = "journal"  # journal | predrain | ship | shipping | end
    told: str = ""  # what W's caller saw: ok | rc3 | queued
    applied: tuple = ()  # the primary's log, in apply order
    lost: int = 1  # hops whose answer is lost after COMMIT


def make_step(fix: bool):
    def step(s: St):
        # the detached drainer
        if s.d == "idle" and not s.lock and s.a == "pending":
            yield "D takes the drain lock, marks a sent", s._replace(lock="D", a="sent", d="shipping")
        elif s.d == "shipping":
            yield "D: primary applies a, D closes a, unlocks", s._replace(applied=s.applied + ("a",), a="closed", lock="", d="end")
        # the through-writer
        if s.w == "journal":
            yield "W journals b (through)", s._replace(b="pending", w="predrain")
        elif s.w == "predrain":
            if s.lock:
                if not fix:
                    yield "W pre-drain: lock held, drain() returns 0", s._replace(w="ship")
                # with the fix W waits here for the drainer (no transition until the lock is free)
            elif s.a == "pending":
                yield "W pre-drain: ships a itself", s._replace(applied=s.applied + ("a",), a="closed", w="ship")
            else:
                yield "W pre-drain: nothing pending", s._replace(w="ship")
        elif s.w == "ship":
            yield "W marks b sent, hop starts", s._replace(b="sent", w="shipping")
        elif s.w == "shipping":
            t = s._replace(applied=s.applied + ("b",))
            yield "W: primary applies b, W closes b", t._replace(b="closed", w="end", told="ok")
            if s.lost:
                if fix:
                    yield "W: applied, answer LOST -> row stays sent, caller told queued", t._replace(lost=0, w="end", told="queued")
                else:
                    yield "W: applied, answer LOST -> closed-unreachable, rc 3", t._replace(lost=0, b="unreachable", w="end", told="rc3")

    return step


def writer_order(s: St) -> bool:
    return not ("b" in s.applied and "a" not in s.applied)


def honest_failure(s: St) -> bool:
    return not (s.told == "rc3" and "b" in s.applied)


PROPS = {"writer_order": writer_order, "honest_failure": honest_failure}


def test_today() -> None:
    """COUNTEREXAMPLES today (work order W11)."""
    for name, prop in PROPS.items():
        r = mc.check([St()], make_step(False), {name: prop})
        mc.must_fail(f"dbq today: {name}", r, name)
        print("   " + " ; ".join(label for label, _ in r.trace[1:]))


def test_fixed() -> None:
    """PROOF that W11 closes both; `terminal` also proves the wait for the drainer cannot hang."""
    r = mc.check([St()], make_step(True), PROPS, terminal=lambda s: s.w == "end" and s.d in ("end", "idle"))
    mc.must_hold("dbq with W11", r)


if __name__ == "__main__":
    test_today()
    test_fixed()
