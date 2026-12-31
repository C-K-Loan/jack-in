"""`cct calls smoke --nightly`: the test call that root's timer makes (docs/CALLS-BRIDGE.md).

Root's unit makes the ticket and gives it on stdin; this side is the user of the calls. A night on
which a call is up or calls are switched off is skipped: switching them on is the human's. What went
wrong goes to the human's Inbox once, and again only after a PASS. After NIGHTS nights without a
real test call one note says so: a skip must not look like a PASS.
"""

from __future__ import annotations

import os
import time
from typing import TYPE_CHECKING, Any

from cct.jsonio import read_json, write_json_atomic

from . import switch

if TYPE_CHECKING:
    from cct.config import Config

NIGHTS = 7
SENDER = "cct calls smoke"
UP, OFF = "a call is up", "calls are switched off"


def busy() -> str:
    """Why no test call is made now, or ""."""
    if switch.is_off():
        return OFF
    return UP if os.path.lexists(switch.LIVE) else ""


def _load(cfg: Config) -> tuple[str, dict[str, Any]]:
    path = os.path.join(cfg.cct_dir, "calls-smoke.json")
    got = read_json(path)
    return path, got if isinstance(got, dict) else {}


def _post(cfg: Config, text: str, *, high: bool) -> None:
    from cct import items
    from cct.resolve import World

    items.post(cfg, World(cfg), "fyi", text, sender=SENDER, high=high, clip=True)


def _without(state: dict[str, Any]) -> int:
    """Count tonight as a night without a real test call -> how many there were in a row."""
    today = time.strftime("%Y-%m-%d", time.localtime(time.time()))
    if state.get("night") != today:
        nights = state.get("nights")
        state.update(night=today, nights=(nights if isinstance(nights, int) else 0) + 1)
    return int(state["nights"])


def skipped(cfg: Config, why: str) -> int:
    """No test call tonight, on purpose -> 0."""
    from . import smoke

    print(f"cct calls smoke: skipped: {why}")
    smoke.record(cfg, {"ev": "smoke-skip", "why": why})
    path, state = _load(cfg)
    if _without(state) >= NIGHTS and not state.get("noted"):
        was = why.replace(" is ", " was ").replace(" are ", " were ")
        text = f"No call smoke for {NIGHTS} days: {was}. Nobody knows whether voice calls work."
        _post(cfg, text, high=False)
        state["noted"] = True
    write_json_atomic(path, state)
    return 0


def _alert(cfg: Config, state: dict[str, Any], what: str) -> None:
    """One item for a failure, and none for the same one until a PASS."""
    if state.get("told") != what:
        text = (
            f"The nightly test call: {what}. Voice calls may not work."
            " Run `cct calls smoke` on the call host to see more."
        )
        _post(cfg, text, high=True)
        state["told"] = what


def not_run(cfg: Config, why: str) -> None:
    """The test could not be made: a test that never runs would look like one that passes."""
    path, state = _load(cfg)
    _without(state)
    _alert(cfg, state, f"not run: {why}")
    write_json_atomic(path, state)


def ended(cfg: Config, failed: str) -> None:
    """There was a real test call: "" for a PASS, else what failed."""
    path, state = _load(cfg)
    state = {"told": state.get("told")} if failed else {}
    if failed:
        _alert(cfg, state, failed)
    write_json_atomic(path, state)
