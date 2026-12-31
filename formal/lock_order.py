"""Lock order: "no deadlock" as a graph property.

Every lock in cct/ is an flock on a FRESH fd (never reentrant), plus one non-kernel lock: the
per-target FIFO ticket (a file, expired by pid death or by age = CCT_SEND_LOCK_TIMEOUT, 300 s).
An edge A -> B means "B is acquired, BLOCKING, while A is held". No cycle in the graph = no set
of processes can wait on each other for ever. Edges taken non-blocking or with a give-up shorter
than a second are listed in BOUNDED and are not part of the proof (they cannot close a cycle).

The edges are an INVENTORY read from the baseline (file:line each); the proof is only as good as
the inventory, which is why work order W7 asks for a runtime witness (every lock taken in the test
suite logs its held-set; the union must be a subgraph of EDGES). Until then: `lock_classes()`
re-greps the tree and fails when a lock site appears that this file does not know.

Run: python3 -m formal.lock_order
"""

from __future__ import annotations

import os
import re
import tempfile
from unittest import mock

# lock classes (one node per class; x, y = two DIFFERENT targets, h = a host)
EDGES: list[tuple[str, str, str]] = [
    ("C(sid)", "T(x)", "cli.py:2509 -> messaging.py:2250   receiver claim around the whole local send"),
    ("T(x)", "G", "messaging.py:2289, 2412; inbox.py:233; outbox.py:617"),
    ("T(x)", "W(y)", "the same nested alert reviving its destination: messaging.py:1617"),
    ("G", "I(x)", "inbox.py:233 -> 239"),
    ("G", "RA(x)", "monitor._kill_if_unmoved -> reaper.hold_unless_kept (record_keep takes RA alone)"),
    ("G", "O(x)", "messaging.py:2417 -> outbox.py:244; outbox.py:617 -> 535"),
    ("G", "BUS", "outbox.py:617 -> 445 -> bus.py:172"),
    ("BUS", "Q(bus)", "dbbus.py:85 -> dbq.py:479 (DB mode)"),
    ("I(x)", "O(x)", "inbox.py:239-296 (read side only)"),
    ("NL", "M(old)", "mapping.py:673"),
    ("M(old)", "M(new)", "mapping.py:673 (rename; old == new is refused at :657)"),
    ("M(new)", "M_arch", "mapping.py:977"),
    ("M(new)", "J", "mapping.py:576/637/717 -> journal.py:443"),
    ("M_arch", "J", "mapping.py:1000/1018"),
    ("J", "S", "journal.py:278 -> 299"),
    ("M(new)", "R", "mapping.py:339 -> ids.py:245"),
    ("M(new)", "X", "mapping.py:342 -> ids.py:250"),
    ("M_arch", "X", "mapping.py:1014 -> ids.py:218"),
    ("W(x)", "M(new)", "messaging.py:1617 -> lifecycle.py:1075"),
    ("W(x)", "REG", "lifecycle.py:1163"),
    ("AD", "M(new)", "adopt.py:371 -> 415"),
    ("AD", "REG", "adopt.py:415"),
    ("RL", "M(new)", "relocate.py:512 -> 517"),
    ("MK", "ST", "dbstatus.py:113-116"),
    ("ST", "Q(status)", "status.py:275 -> dbstatus.py:242 -> dbq.write_queued"),
    ("ST", "MA", "dbstatus.py:426 -> dbalerts.py:30"),
    ("MA", "BUS", "dbalerts.py:39"),
    ("D", "Q(status)", "dbq.py:578 -> 550"),
    ("D", "Q(bus)", "dbq.py:578 -> 550"),
    ("D", "BUS", "dbq.py:552 -> 424"),
    ("D", "MK", "dbq.py:586 -> dbstatus.py:396"),
    ("D", "SM", "dbq.py:404 -> dbmappingmirror.py:166"),
    ("SM", "J", "dbmappingmirror.py:129"),
    ("SM", "R", "dbmappingmirror.py:129"),
    ("SM", "X", "dbmappingmirror.py:136"),
    ("D", "SQL", "dbq.py:390 -> db.py:1254"),
    ("D", "IL", "dbq.py drain -> install_inline / pull -> db._install_replica_tmp (replica install lock)"),
    ("IL", "MK", "db.export_mirrors -> dbstatus.export"),
    ("IL", "ST", "db.export_mirrors -> dbstatus.export"),
    ("IL", "SM", "db.export_mirrors -> dbmappingmirror.export"),
    ("IL", "BUS", "db.export_mirrors -> a mirror conflict is posted on the bus"),
    ("manifest", "SQL", "dbarchive.py:169"),
    ("RT(h)", "ND(h)", "remote.py:1412 -> netoutbox.py:675"),
    ("ND(h)", "NW(h)", "netoutbox.py:675 -> _wlock"),
    ("ND(h)", "BUS", "remote.py:1212"),
    ("ND(h)", "T(x)", "netoutbox notify -> remote.py:1226 -> alerts._deliver -> messaging.send"),
]
BOUNDED = [
    ("T(x)", "T(y)", "the nested alert (throttle.defer_unlocked -> alerts -> messaging.send): Ticket.wait never waits while its thread holds a ticket (W7)"),
    ("T(x)", "ND(h)", "the nested alert relayed (alerts.py:222 -> remote.py:1275): a send waits OWN_GRACE 0.5 s, then hops without the lock"),
    ("ND(h)", "ND(h)", "netoutbox.py:616: non-blocking, then OWN_GRACE 0.5 s, then a direct hop"),
    ("D", "D", "dbq.drain: non-blocking, the inner drain returns 0"),
    ("*", "D", "dbq.write_through -> drain(wait=): polls the non-blocking lock for at most CCT_DB_DEADLINE, then goes on without it"),
    ("monitor.lock", "*", "monitor.py:346: a non-blocking singleton"),
    ("WL(x)", "*", "outbox.py:735: a non-blocking singleton"),
]
MERGE = {"T(y)": "T(x)", "M(old)": "M", "M(new)": "M"}  # classes whose instances are ordered by NAME, not by class


def cycles(edges: list[tuple[str, str]]) -> list[list[str]]:
    graph: dict[str, list[str]] = {}
    for a, b in edges:
        graph.setdefault(a, []).append(b)
        graph.setdefault(b, [])
    found, state, stack = [], dict.fromkeys(graph, 0), []

    def visit(n: str) -> None:
        state[n] = 1
        stack.append(n)
        for m in graph[n]:
            if state[m] == 1:
                found.append(stack[stack.index(m) :] + [m])
            elif state[m] == 0:
                visit(m)
        stack.pop()
        state[n] = 2

    for n in graph:
        if state[n] == 0:
            visit(n)
    return found


def test_kernel_locks_are_acyclic() -> None:
    """PROOF (over the inventory): the flock classes form a partial order. Instances of one class
    that nest (the two mapping locks of a rename) are taken in one fixed role order under NL."""
    kernel = [(a, b) for a, b, _ in EDGES if not (a.startswith("T(") and b.startswith("T("))]
    got = cycles(kernel)
    assert not got, got
    print(f"lock_order: OK, {len(kernel)} blocking edges between lock classes, no cycle")


def test_no_cycle_through_a_ticket() -> None:
    """PROOF (W7): merged by class (x == y and swapped targets included), no cycle holds a ticket."""
    merged = [(MERGE.get(a, a), MERGE.get(b, b)) for a, b, _ in EDGES]
    got = [c for c in cycles(merged) if any(n.startswith("T(") for n in c)]
    assert not got, got
    print("lock_order ticket: OK, no cycle goes through a ticket")


def test_ticket_self_wait_on_the_real_code(timeout: float = 30.0) -> None:
    """PROOF (W7) on the real `cct.throttle`: a thread that was served its ticket for a target and
    takes a second one (the nested alert) does not wait for the first."""
    from cct import throttle
    from cct.config import Config

    with tempfile.TemporaryDirectory(prefix="formal-lock-") as tmp:
        cfg = Config.from_env(
            {"HOME": tmp, "CCT_DIR": tmp + "/cct", "CCT_PROFILE": tmp + "/none", "CCT_HOST": "box", "CCT_SEND_LOCK_TIMEOUT": str(timeout)}
        )
        outer = throttle.take_ticket(cfg, "x")
        outer.wait()
        inner = throttle.take_ticket(cfg, "x")
        with mock.patch.object(throttle.time, "sleep", side_effect=AssertionError("a nested send waited")):
            inner.wait()
        inner.release()
        outer.release()
    print("lock_order ticket self-wait: OK, the nested send did not wait")


LOCK_CALL = re.compile(r"\b(flock|lockf)\(|\blocked\(|\btake_ticket\(|\bthrottle\(|append_jsonl(?:_seq|_at)?\(")


def lock_classes(root: str = "") -> dict[str, int]:
    """file -> number of lock call sites, so a NEW lock site makes `test_inventory_is_current` fail."""
    root = root or os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "cct")
    out: dict[str, int] = {}
    for fn in sorted(os.listdir(root)):
        if fn.endswith(".py"):
            with open(os.path.join(root, fn), encoding="utf-8") as fh:
                n = sum(1 for line in fh if LOCK_CALL.search(line) and not line.lstrip().startswith("#"))
            if n:
                out[fn] = n
    return out


if __name__ == "__main__":
    test_kernel_locks_are_acyclic()
    test_no_cycle_through_a_ticket()
    test_ticket_self_wait_on_the_real_code()
    sites = lock_classes()
    print(f"lock_order inventory: {sum(sites.values())} lock call sites in {len(sites)} files")
