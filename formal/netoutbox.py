"""Cross-host send queue (cct/netoutbox.py + remote.send + the receiver's claim/seen files).

MODEL, not the real code: this protocol is spread over three processes, ssh and two hosts, so it
is abstracted here. Every transition names the line it stands for; `formal/README.md` lists what
the abstraction leaves out (journal compaction and the write lock, which are file-level and have
their own tests).

World: two senders S0, S1 on host A each `cct send B:t <m_i>` to the SAME target, one background
pass R (the retrier / monitor replay, `passes` passes), the receiver host B (claim markers,
send-seen, the pane), and a link that may lose an answer, time out, or never connect.

Sender i (remote.send, netoutbox.drain):
  q   queue(m_i, leased)                                   remote.py:1268, netoutbox.py:231
  e   _enter: lock free -> p; else direct-ready -> d; else wait                  netoutbox.py:596
  w   OWN_GRACE: lock came free -> p; else _direct re-check -> d or leave it queued   :568, :870
  p   under the drain lock: plan = earlier pending rows to my target, mine last (a SNAPSHOT) :797
  h/a hop plan[idx], settle the answer                                           :817, :914
  d/b direct hop of my own row WITHOUT the drain lock, under a 30 s lease        :870
  x   remote.send's epilogue: release, delivered_elsewhere, verdict to the caller remote.py:1276
Receiver run of one id (netoutbox.claim, messaging): W wait for the claim -> seen | died | N new
  -> refuse (rc 3, nothing typed) | K typing_started stamp -> T typed -> mark_seen -> D0.

Properties (see each function): at_most_once, no_overtake, honest_failure, no_silent_loss.
FIX_* switches model the changes the work orders ask for; with them on, the same search is green.

Run: python3 -m formal.netoutbox
"""

from __future__ import annotations

from typing import NamedTuple

from formal import mc

S = ("S0", "S1")
# what the sender reads off a finished run. X = the receiver-side `cct send` was SIGKILLed: ssh exits
# 137, no cct verdict at all. The sender must treat that like its own deadline ("T"): unknown.
DONE_RC = {"D0": 0, "DS": 0, "D5": 5, "D3": 3, "X": "T"}
DELIVERED = (0, 5)


class Cfg(NamedTuple):
    passes: int = 2  # background passes
    sender_kills: int = 1  # SIGKILL of a sender, anywhere
    remote_kills: int = 0  # SIGKILL of a receiver-side run
    lost: int = 1  # hops whose answer never comes back (ssh rc 255)
    timeouts: int = 1  # own-row hops that hit the sender-side deadline (remote.py:501)
    lease_expiries: int = 1  # LEASE_TTL (30 s) running out while its holder is still mid-hop
    stamp_window: bool = False  # model the gap between typing_started() and the first keystroke
    fix_lease: bool = False  # W3: a live local holder's lease never expires; foreground passes honour it
    fix_timeout: bool = False  # W3: an own-row deadline (or a killed remote run) answers rc 5, row stays queued


class St(NamedTuple):
    rows: tuple  # per message: (status, leased)  status: A absent | P pending | C0 | C3 | F
    order: tuple  # message indices in queue order
    lock: str  # drain lock holder, "" free
    snd: tuple  # per sender: (pc, plan, idx, told)   told: None | 0 | 5 | 3 | 9 | "K"
    bg: tuple  # (pc, plan, idx, passes_left)
    runs: tuple  # sorted (owner, mid, phase); owner "-" = orphan (its sender stopped listening)
    seen: frozenset
    stale: frozenset  # ids whose claim marker is stamped and ownerless (a run died after the stamp)
    typed: tuple
    budget: tuple  # (sender_kills, remote_kills, lost, timeouts, lease_expiries)
    overtook: bool = False  # ghost: a message was typed while an earlier one was still pending


def init(c: Cfg) -> St:
    return St(
        rows=(("A", False), ("A", False)), order=(), lock="",
        snd=(("q", (), 0, None), ("q", (), 0, None)), bg=("i", (), 0, c.passes),
        runs=(), seen=frozenset(), stale=frozenset(), typed=(),
        budget=(c.sender_kills, c.remote_kills, c.lost, c.timeouts, c.lease_expiries),
    )  # fmt: skip


def _set(t: tuple, i: int, v) -> tuple:
    return t[:i] + (v,) + t[i + 1 :]


def _pending(s: St) -> list[int]:
    return [m for m in s.order if s.rows[m][0] == "P"]


def _run_of(s: St, owner: str):
    return next((r for r in s.runs if r[0] == owner), None)


def _with_run(s: St, old, new) -> St:
    runs = [r for r in s.runs if r is not old]
    if new is not None and not (new[0] == "-" and new[2] in DONE_RC):  # a finished orphan is gone
        runs.append(new)
    return s._replace(runs=tuple(sorted(runs)))


def _close(s: St, m: int, rc: int) -> St:
    """netoutbox._close: the LAST close row wins in the .done file; a closed id never comes back."""
    return s._replace(rows=_set(s.rows, m, ("C0" if rc in DELIVERED else "C3", False)))


def _unlock(s: St, who: str) -> St:
    return s._replace(lock="") if s.lock == who else s


def _spend(s: St, k: int) -> St:
    return s._replace(budget=_set(s.budget, k, s.budget[k] - 1))


# ── the receiver ────────────────────────────────────────────────────────────────────────────────
def receiver(c: Cfg, s: St):
    for run in s.runs:
        owner, m, ph = run
        tag = f"B[{owner}:m{m}]"
        if ph == "W":
            if any(r[1] == m and r[2] in ("N", "K", "T") for r in s.runs):
                # CLAIM_WAIT (30 s) ran out behind another run of the same id: netoutbox.py:974
                yield f"{tag} claim wait times out: rc 3", _with_run(s, run, (owner, m, "D3"))
            elif m in s.seen:
                yield f"{tag} claim: seen", _with_run(s, run, (owner, m, "DS"))
            elif m in s.stale:
                t = s._replace(seen=s.seen | {m}, stale=s.stale - {m})
                yield f"{tag} claim: died -> rc 5, not typed", _with_run(t, run, (owner, m, "D5"))
            else:
                yield f"{tag} claim: new", _with_run(s, run, (owner, m, "N"))
        elif ph == "N":
            yield f"{tag} refuses (busy/draft): rc 3", _with_run(s, run, (owner, m, "D3"))
            if c.stamp_window:
                yield f"{tag} typing_started stamp", _with_run(s, run, (owner, m, "K"))
            else:
                yield f"{tag} TYPES m{m}", _with_run(_type(s, m), run, (owner, m, "T"))
        elif ph == "K":
            yield f"{tag} TYPES m{m}", _with_run(_type(s, m), run, (owner, m, "T"))
        elif ph == "T":
            yield f"{tag} mark_seen", _with_run(s._replace(seen=s.seen | {m}), run, (owner, m, "D0"))
        if ph in ("N", "K", "T") and s.budget[1]:
            t = _spend(s, 1)
            if ph != "N":
                t = t._replace(stale=t.stale | {m})  # the stamped marker outlives the killed run
            yield f"{tag} SIGKILL on the receiver", _with_run(t, run, (owner, m, "X"))


def _type(s: St, m: int) -> St:
    earlier = s.order[: s.order.index(m)]
    over = any(s.rows[e][0] == "P" and e not in s.typed for e in earlier)
    return s._replace(typed=s.typed + (m,), overtook=s.overtook or over)


# ── a hop, as its sender sees it ────────────────────────────────────────────────────────────────
def hop_outcomes(c: Cfg, s: St, who: str, own: bool):
    """(label, state without the run, rc) for every way the pending hop of `who` can end.
    rc None = unreachable (ssh 255); "T" = the sender-side deadline (a CctError, rc 3)."""
    run = _run_of(s, who)
    if run[2] in DONE_RC:
        label = "remote run was killed (ssh rc 137)" if run[2] == "X" else "answer"
        yield label, _with_run(s, run, None), DONE_RC[run[2]]
    if s.budget[2]:
        yield "answer LOST (ssh 255)", _with_run(_spend(s, 2), run, ("-", run[1], run[2])), None
    if s.budget[3] and run[2] not in DONE_RC:
        yield "sender-side DEADLINE", _with_run(_spend(s, 3), run, ("-", run[1], run[2])), "T"


def _start_hop(s: St, who: str, m: int) -> St:
    return _with_run(s, None, (who, m, "W"))


# ── sender i ────────────────────────────────────────────────────────────────────────────────────
def sender(c: Cfg, s: St, i: int):
    pc, plan, idx, told = s.snd[i]
    me, own = S[i], i
    if pc == "end":
        return

    def to(t: St, pc: str, plan=plan, idx=idx, told=told) -> St:
        return t._replace(snd=_set(t.snd, i, (pc, plan, idx, told)))

    def finish(t: St, verdict) -> St:
        return to(_unlock(t, me), "end", told=verdict)

    others_pending = [m for m in _pending(s) if m != own]
    if pc == "q":
        yield f"{me} queue m{own} (leased)", to(
            s._replace(rows=_set(s.rows, own, ("P", True)), order=s.order + (own,)), "e"
        )
    elif pc in ("e", "w"):
        if not s.lock:
            yield f"{me} takes the drain lock", to(s._replace(lock=me), "p")
        elif pc == "e":
            if not others_pending:
                yield f"{me} lock busy, direct-ready: direct hop", to(_start_hop(s, me, own), "b")
            else:
                yield f"{me} lock busy: waits OWN_GRACE", to(s, "w")
        elif s.rows[own][0] == "P" and not others_pending:
            yield f"{me} grace over: direct hop", to(_start_hop(s, me, own), "b")
        else:
            yield f"{me} grace over: leaves its row queued", to(s, "x", idx=0)
    elif pc == "p":
        pend = _pending(s)
        if own not in pend:
            yield f"{me} plan: own row already gone", to(_unlock(s, me), "x", idx=0)
        else:
            pl = tuple(pend[: pend.index(own) + 1])
            if c.fix_lease and any(s.rows[m][1] for m in pl if m != own):
                # W3: an earlier row is in its live caller's hands: do not hop it, stay behind it
                yield f"{me} plan: earlier row leased, stays queued", to(_unlock(s, me), "x", idx=0)
            else:
                yield f"{me} plan {['m%d' % m for m in pl]}", to(s, "h", plan=pl, idx=0)
    elif pc == "h":
        yield f"{me} hop m{plan[idx]}", to(_start_hop(s, me, plan[idx]), "a")
    elif pc == "a":
        m = plan[idx]
        for label, t, rc in hop_outcomes(c, s, me, m == own):
            lab = f"{me} m{m}: {label}"
            if rc is None:
                yield lab, to(_unlock(t, me), "x", idx=1)  # unreachable: the pass ends
            elif m == own:
                if rc == "T" and c.fix_timeout:
                    yield lab + " -> rc 5, row stays queued", finish(t, 5)
                else:
                    r = 3 if rc == "T" else rc  # today: rc 3 (deadline) or 137 (killed): both read "failed, retry"
                    yield lab + f" -> close(rc {r})", finish(_close(t, m, r), r)
            elif rc in DELIVERED:
                yield lab + " -> close", to(_close(t, m, rc), "h", idx=idx + 1)
            else:  # a transient refusal of an EARLIER row: noted, the target is blocked
                yield lab + " -> noted, target blocked", to(_unlock(t, me), "x", idx=0)
    elif pc == "b":
        for label, t, rc in hop_outcomes(c, s, me, True):
            lab = f"{me} direct m{own}: {label}"
            if rc is None:
                yield lab, to(t, "x", idx=1)
            elif rc == "T" and c.fix_timeout:
                yield lab + " -> rc 5, row stays queued", finish(t, 5)
            else:
                r = 3 if rc == "T" else rc
                yield lab + f" -> close(rc {r})", finish(_close(t, own, r), r)
    elif pc == "x":
        t = s._replace(rows=_set(s.rows, own, (s.rows[own][0], False)))  # release(): remote.py:1277
        st = s.rows[own][0]
        if idx == 0 and st in ("C0", "C3"):  # delivered_elsewhere: remote.py:1281
            yield f"{me} verdict from the .done file", finish(t, 0 if st == "C0" else 3)
        else:
            yield f"{me} answers rc 9 QUEUED", finish(t, 9)
    if s.budget[0]:
        t = _spend(s, 0)
        run = _run_of(t, me)
        if run:
            t = _with_run(t, run, ("-", run[1], run[2]))
        t = t._replace(rows=_set(t.rows, own, (t.rows[own][0], False)))  # _holder_alive is False now
        yield f"{me} SIGKILL", finish(t, "K")


# ── the background pass (retrier / monitor / --flush) ───────────────────────────────────────────
def background(c: Cfg, s: St):
    pc, plan, idx, left = s.bg
    if pc == "i" and left and not s.lock:
        pend = tuple(_pending(s))
        if pend and not any(s.rows[m][1] for m in pend):  # _leased_targets: one target here
            yield f"R pass: plan {['m%d' % m for m in pend]}", s._replace(lock="R", bg=("h", pend, 0, left))
    elif pc == "h":
        if idx >= len(plan):
            yield "R pass ends", s._replace(lock="", bg=("i", (), 0, left - 1))
        else:
            yield f"R hop m{plan[idx]}", _start_hop(s, "R", plan[idx])._replace(bg=("a", plan, idx, left))
    elif pc == "a":
        m = plan[idx]
        for label, t, rc in hop_outcomes(c._replace(timeouts=0), s._replace(budget=_set(s.budget, 3, 0)), "R", False):
            t = t._replace(budget=_set(t.budget, 3, s.budget[3]))
            if rc in DELIVERED:
                yield f"R m{m}: {label} -> close", _close(t, m, rc)._replace(bg=("h", plan, idx + 1, left))
            else:  # refusal: noted + blocked; unreachable: the pass ends. One target: same thing here
                yield f"R m{m}: {label} -> pass ends", t._replace(lock="", bg=("i", (), 0, left - 1))


def environment(c: Cfg, s: St):
    if s.budget[4] and not c.fix_lease:
        for m, (st, leased) in enumerate(s.rows):
            if leased and st == "P" and s.snd[m][0] != "end":
                t = _spend(s, 4)._replace(rows=_set(s.rows, m, (st, False)))
                yield f"LEASE_TTL of m{m} expires (holder alive, mid-hop)", t


def make_step(c: Cfg):
    def step(s: St):
        yield from sender(c, s, 0)
        yield from sender(c, s, 1)
        yield from background(c, s)
        yield from receiver(c, s)
        yield from environment(c, s)

    return step


# ── properties ──────────────────────────────────────────────────────────────────────────────────
def at_most_once(s: St) -> bool:
    """One message id is typed into the pane at most once, whatever dies and whoever replays."""
    return len(set(s.typed)) == len(s.typed)


def no_overtake(s: St) -> bool:
    """Per-target FIFO: a message is never typed while an earlier one to the same target is pending."""
    return not s.overtook


def honest_failure(s: St) -> bool:
    """A caller told rc 3 ("nothing delivered, retry") never has its message typed: otherwise the
    documented retry types the text twice, under a second id no dedupe can see."""
    return not any(s.snd[i][3] == 3 and i in s.typed for i in (0, 1))


def quiet(s: St) -> bool:
    return all(p[0] == "end" for p in s.snd) and not s.runs and s.bg[0] == "i"


def no_silent_loss(s: St) -> bool:
    """When everything has stopped: a message whose caller was told "delivered" was typed, and one
    whose caller was told "queued" (or was killed) is typed, still pending, or failed loudly."""
    if not quiet(s):
        return True
    for i in (0, 1):
        told, st, typed = s.snd[i][3], s.rows[i][0], i in s.typed
        if told in (0, 5) and not typed and not (told == 5 and st == "P"):
            return False
        if told in (9, "K") and st != "A" and not (typed or st in ("P", "F")):
            return False
    return True


PROPS = {
    "at_most_once": at_most_once,
    "no_overtake": no_overtake,
    "honest_failure": honest_failure,
    "no_silent_loss": no_silent_loss,
}


def run(c: Cfg, props=PROPS, max_states: int = 3_000_000) -> mc.Result:
    return mc.check([init(c)], make_step(c), props, max_states=max_states)


TODAY = Cfg()
FIXED = Cfg(fix_lease=True, fix_timeout=True)


def test_today_safe_part() -> None:
    """PROOF for today's code (bounded: 2 senders, 2 passes, 1 kill, 1 lost answer, 1 deadline,
    1 lease expiry): exactly-once per id and per-target order hold."""
    safe = {k: PROPS[k] for k in ("at_most_once", "no_overtake")}
    mc.must_hold("netoutbox today: at_most_once + no_overtake", run(TODAY, safe))


def test_today_dishonest_failure() -> None:
    """COUNTEREXAMPLE today (work order W3)."""
    r = run(TODAY, {"honest_failure": honest_failure})
    mc.must_fail("netoutbox today: honest_failure", r, "honest_failure")
    print(r.explain())


def test_fixed() -> None:
    """PROOF that the two changes close it: all four properties, same bounds."""
    mc.must_hold("netoutbox with W3", run(FIXED))


def test_receiver_kill_boundary() -> None:
    """The one loss the design accepts: a receiver run killed between the typing stamp and the
    first keystroke is answered rc 5 and never typed (at-most-once was chosen over a duplicate)."""
    c = FIXED._replace(remote_kills=1, stamp_window=True, sender_kills=0)
    r = run(c, {"no_silent_loss": no_silent_loss})
    mc.must_fail("netoutbox receiver-kill boundary", r, "no_silent_loss")
    mc.must_hold("netoutbox receiver kill: at_most_once", run(c, {"at_most_once": at_most_once}))


if __name__ == "__main__":
    test_today_safe_part()
    test_today_dishonest_failure()
    test_fixed()
    test_receiver_kill_boundary()
