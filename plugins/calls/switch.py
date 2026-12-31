"""`cct calls [status|off|on|check|smoke]`: the kill switch of the voice calls, and what they did.

The switch is one file. The audio service (etc/calls/cct-call-host) ends a running call when it is
there and starts none, whatever the dash does, and it survives a reboot. Anyone may switch off; `on`
needs the human check. The file belongs to the user every agent runs as, so the check is a rule for
agents, not a wall. A call host that was not migrated has a second file (oldhost.py).
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
import time
from typing import TYPE_CHECKING

from cct.errors import EXIT_BLOCKED, CctError, usage

from . import oldhost

if TYPE_CHECKING:
    from cct.config import Config

# the same paths as in cct-call-host
OFF = "/var/lib/cct-call/ask/off"
LIVE = "/run/cct-call/host/live"  # it exists while a call is up
HOLD_S = 2.0  # how long `off` waits for the service of an old host to hold it
SHOWN = 5
USAGE = "usage: cct calls [status|off|on|check [--alert]|smoke [--user <name>]|summary add|show]"


def _when(ts: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))


def is_off() -> bool:
    """Whether calls are switched off."""
    return os.path.lexists(OFF) or oldhost.held()


def _ask_off() -> None:
    os.close(os.open(OFF, os.O_WRONLY | os.O_CREAT, 0o644))


def _held_soon() -> bool:
    """On an old host OFF only asks: whether the service holds the switch within HOLD_S."""
    stop = time.monotonic() + HOLD_S
    while not os.path.lexists(oldhost.HELD):
        if time.monotonic() > stop:
            return False
        with contextlib.suppress(OSError):
            _ask_off()  # again: another process of this user may have deleted it
        time.sleep(0.05)
    return True


def _off(cfg: Config) -> int:
    from cct import isolation

    try:
        _ask_off()
    except OSError as e:
        raise CctError(
            f"cct calls off: cannot write {OFF} ({e.strerror}). The audio service is not installed"
            " on this machine (then no call can run here either), or its folder is not yours",
            EXIT_BLOCKED,
        ) from e
    isolation.gate(cfg, "voice calls", "calls off", "off", [])  # the audit row; never refuses
    if oldhost.there() and not _held_soon():
        print(
            "cct calls: asked, but the service does not hold it. This always works:\n"
            f"  sudo touch {oldhost.HELD}",
            file=sys.stderr,
        )
        return 1
    print("cct calls: off. A running call ends now and no new one starts until `cct calls on`")
    return 0


def _on(cfg: Config) -> int:
    from cct import isolation

    if not is_off():
        print("cct calls: already on")
        return 0
    reasons = ["lets voice calls start again"]
    isolation.gate(cfg, "voice calls", "calls on", "on", reasons, cmd="cct calls on")
    with contextlib.suppress(FileNotFoundError):
        os.unlink(OFF)
    if oldhost.held():
        print(f"cct calls: still off. One step is left, for the person:\n  sudo {oldhost.RELEASE}")
        return 1
    print("cct calls: on")
    return 0


def _status(cfg: Config) -> int:
    if is_off():
        print("cct calls: switched off (cct calls on)")
    elif os.path.isdir(os.path.dirname(OFF)):
        print("cct calls: on")
    else:
        print("cct calls: the audio service is not installed on this machine")
    try:
        with open(LIVE, encoding="utf-8") as f:
            live = json.load(f)
        print(f"a call is up since {_when(live['since'])} (process {live['pid']})")
    except (OSError, ValueError):
        print("no call is up")
    try:
        with open(os.path.join(cfg.cct_dir, "calls.jsonl"), encoding="utf-8") as f:
            rows = [row for row in map(json.loads, f) if row["ev"] != "tool"]
    except OSError:
        rows = []
    tests = [row for row in rows if row["ev"] == "smoke"]
    if tests:
        last = tests[-1]
        said = "PASS" if last["ok"] else f"FAIL at {last['step']}: {last['why']}"
        print(f"last test call {_when(last['ts'])}: {said}")
    if skips := [row for row in rows if row["ev"] == "smoke-skip"]:
        print(f"last nightly test without a call {_when(skips[-1]['ts'])}: {skips[-1]['why']}")
    if skips or (tests and not tests[-1]["ok"]):
        good = [row["ts"] for row in tests if row["ok"]]
        print(f"last test call that passed: {_when(good[-1]) if good else 'never'}")
    for row in [row for row in rows if row["ev"] not in ("smoke", "smoke-skip")][-SHOWN:]:
        more = [f"{row['secs']} s"] if "secs" in row else []
        more += ["test call"] if row.get("smoke") else []
        more += [str(row[k]) for k in ("peer", "app", "why", "app_error") if row.get(k)]
        print(f"  {_when(row['ts'])}  {row['ev']:<7} {', '.join(more)}")
    return 0


def command(cfg: Config, argv: list[str]) -> int:
    """`cct calls [status|off|on|check|smoke]`."""
    if argv[:1] == ["tool"]:  # internal: the dash runs it for the app during a call
        from . import tools

        return tools.command(cfg, argv[1:])
    if argv[:1] == ["smoke"]:
        from . import smoke

        return smoke.command(cfg, argv[1:])
    if argv[:1] == ["summary"]:  # what a master writes for its voice clone (summary.py)
        from . import summary

        return summary.command(cfg, argv[1:])
    if argv[:1] == ["check"]:  # do the press helper's pictures still fit the app? (check.py)
        from . import check

        return check.command(cfg, argv[1:])
    if argv[:1] == ["adopt"]:  # internal: the dash runs it on the human's Call press
        from . import adopt

        return adopt.command(cfg, argv[1:])
    verbs = {"status": _status, "off": _off, "on": _on}
    if len(argv) > 1 or (argv and argv[0] not in verbs):
        raise usage(USAGE)
    return verbs[argv[0] if argv else "status"](cfg)
