"""Polite reaper: "a session whose KEEP was recorded is not reaped", on the REAL code.

The ask state is one file, `<mon_dir>/reap-ask/<name>.json`, written by two processes: the monitor
(`reaper.mark_asked` after the ask went out, `reaper.clear`) and the session's own
`cct send cct-reaper KEEP` (`reaper.record_keep`). Every writer holds the file's flock, and the
monitor kills inside `reaper.hold_unless_kept`.

Two real sweeps (`monitor._reap_stage`: the ask, then the window expiry) run against a fake tmux,
and the KEEP lands at every point of them in turn. The point inside `mark_asked` (between its load
and its save) runs the KEEP on a second thread: the real lock makes it wait, without the lock it
would be overwritten.

Run: python3 -m formal.reaper_keep
"""

from __future__ import annotations

import io
import tempfile
import threading
from unittest import mock

NOW = 1_000_000.0
IDLE = 3 * 86400.0
WINDOW = 900.0
# where the KEEP lands, in the order the two sweeps pass these points
POINTS = ("before the ask", "while the ask goes out", "inside mark_asked", "in the window", "after decide")


class _Tmux:
    def __init__(self) -> None:
        self.killed: list[str] = []

    def window_activity(self, name: str) -> float:
        return NOW - IDLE

    def kill_session(self, name: str) -> bool:
        self.killed.append(name)
        return True


class _World:
    def __init__(self) -> None:
        self.tmux = _Tmux()


def killed_despite_keep(point: str) -> bool:
    """Run the two sweeps with a KEEP at `point`; True when the session was killed anyway."""
    from cct import messaging, monitor, reaper, status
    from cct.config import Config

    with tempfile.TemporaryDirectory(prefix="formal-reap-") as tmp:
        cfg = Config.from_env({"HOME": tmp, "CCT_DIR": tmp + "/cct", "CCT_PROFILE": tmp + "/none", "CCT_HOST": "box"})
        cfg.ensure_dirs()
        world, out, threads, landed = _World(), io.StringIO(), [], []
        real_save = reaper._save  # noqa: SLF001

        def keep() -> None:
            landed.append(reaper.record_keep(cfg, "x", now=NOW + 5))

        def at(here: str) -> None:
            if point == here:
                keep()

        def send(*_a: object, **_kw: object) -> int:
            at("while the ask goes out")
            return 0

        def save(c: Config, name: str, st: dict) -> None:
            if point == "inside mark_asked" and st["asked"] is not None and not threads:
                threads.append(threading.Thread(target=keep))
                threads[0].start()
                threads[0].join(0.2)  # returns early only if nothing made the KEEP wait
            real_save(c, name, st)

        def block(*_a: object) -> None:  # the guards, read between `decide` and the kill
            if reaper.load(cfg, "x")["asked"] is not None:
                at("after decide")

        def sweep(now: float) -> None:
            monitor._reap_stage(cfg, world, "x", "on", 3600, (), now, out, WINDOW, {}, [5], lambda: now)  # noqa: SLF001

        with (
            mock.patch.object(messaging, "send", send),
            mock.patch.object(monitor, "reap_block", block),
            mock.patch.object(monitor, "log_message", lambda *a, **k: None),
            mock.patch.object(status, "drop", lambda *a, **k: None),
            mock.patch.object(reaper, "_save", save),
        ):
            at("before the ask")
            sweep(NOW)
            for t in threads:
                t.join()
            at("in the window")
            sweep(NOW + WINDOW + 1)
        assert landed, f"the KEEP point '{point}' was never reached"
        return bool(world.tmux.killed)


def test_keep_wins_in_every_order() -> None:
    """PROOF (W2): wherever the KEEP lands, the session survives."""
    bad = [p for p in POINTS if killed_despite_keep(p)]
    assert not bad, f"KEEP ignored when it lands: {bad}"
    print(f"reaper_keep: OK, a KEEP wins in all {len(POINTS)} orders")


if __name__ == "__main__":
    test_keep_wins_in_every_order()
