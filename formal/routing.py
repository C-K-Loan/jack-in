"""Cross-host routing and the receiver's memory, on the REAL `cct.netoutbox` (no model needed:
both are single-process file facts).

  hops_only_own_host   `drain(host)` hands a row to the hop for `host` only if the row was queued
                       for `host` ("no message to a host that is not the target's")
  seen_survives_crash  an id recorded as delivered stays recorded if a LATER `mark_seen` dies
                       half way (else a replay whose ack was lost is typed a second time)

Run: python3 -m formal.routing
"""

from __future__ import annotations

import itertools
import os
import tempfile


def _cfg(tmp: str):
    from cct.config import Config

    return Config.from_env({"HOME": tmp, "CCT_DIR": tmp + "/cct", "CCT_PROFILE": tmp + "/none", "CCT_HOST": "box"})


# host strings a caller can type before the colon; the journal file name folds some together
HOSTS = ("host-b", "host-b2", "user@box", "user_box", "user+box", "box.lan", "box_lan")


def misrouted_pairs() -> list[tuple[str, str]]:
    from cct import netoutbox

    bad = []
    for a, b in itertools.permutations(HOSTS, 2):
        with tempfile.TemporaryDirectory(prefix="formal-route-") as tmp:
            cfg = _cfg(tmp)
            netoutbox.queue(cfg, a, {"name": "t", "msg": "for a", "high": False, "origin": "", "fast": False})
            netoutbox.queue(cfg, b, {"name": "t", "msg": "for b", "high": False, "origin": "", "fast": False})
            hopped: list[str] = []

            def hop(row, hopped=hopped):
                hopped.append(str(row["host"]))
                return (0, "")

            netoutbox.drain(cfg, a, hop)  # what the retrier / monitor / --flush run for host `a`
            if any(h != a for h in hopped):
                bad.append((a, b))
    return bad


def test_hops_only_own_host() -> None:
    """COUNTEREXAMPLE today (work order W10): two host strings that fold to one file name."""
    bad = misrouted_pairs()
    assert bad, "no misrouted pair: the fix is in, flip this test to assert bad == []"
    print(f"routing hops_only_own_host: counterexample, {len(bad)} of {len(HOSTS) * (len(HOSTS) - 1)} pairs; e.g. a row queued for {bad[0][1]!r} is hopped to {bad[0][0]!r} (expected, see work order)")


def test_seen_survives_crash() -> None:
    """HOLDS since S5 (#896): mark_seen appends ONE fsynced row (compaction is tmp + rename), so a kill
    inside the next mark_seen leaves every earlier id recorded. (It used to truncate in place and then
    write: killed in between, every id of the last 30 days was forgotten.)"""
    from cct import netoutbox

    first, second = "a" * 32, "b" * 32
    with tempfile.TemporaryDirectory(prefix="formal-seen-") as tmp:
        cfg = _cfg(tmp)
        netoutbox.mark_seen(cfg, first, 0)
        assert netoutbox.seen_rc(cfg, first) == 0
        real = os.write

        def dies(fd, data):  # the process is SIGKILLed between ftruncate and write
            raise KeyboardInterrupt

        netoutbox.os.write = dies  # type: ignore[assignment]
        try:
            try:
                netoutbox.mark_seen(cfg, second, 0)
            except KeyboardInterrupt:
                pass
        finally:
            netoutbox.os.write = real  # type: ignore[assignment]
        lost = netoutbox.seen_rc(cfg, first) is None
    assert not lost, "an id delivered earlier was forgotten after a kill inside the next mark_seen"
    print("routing seen_survives_crash: holds, an id delivered earlier survives a kill inside the next mark_seen")


if __name__ == "__main__":
    test_hops_only_own_host()
    test_seen_survives_crash()
