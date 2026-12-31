"""`cct compact <name|host:name> ["keep text"]`: type `/compact [keep]` into an IDLE claude pane.

The fleet's biggest token cost is long contexts; this is the lever. It refuses (rc 2, NOTHING typed)
unless the target is idle with an empty input line: a busy agent would take the line as a queued
message, and a draft is a person mid-sentence. The line goes through the ordinary `messaging.send`
(settle wait, journal, bus row) UNSTAMPED, because a `[from ...]` stamp would turn the slash command
into an ordinary message (the same reason `cct model` types unstamped). Then the pane is watched for
claude's own "Compacted" line.

Exit codes follow `cct send`: 0 = compacted, 5 = typed but the "Compacted" line never showed within
--timeout (or the send itself was unconfirmed), 2 = refused (busy / draft / not idle).
"""

from __future__ import annotations

import contextlib
import dataclasses
import io
import sys
import time
from typing import TYPE_CHECKING

from . import messaging, monitor, names, remote, transcripts
from .errors import (
    EXIT_BLOCKED,
    EXIT_FAILED,
    EXIT_OK,
    EXIT_UNCONFIRMED,
    EXIT_USAGE,
    CctError,
    usage,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from .config import Config
    from .resolve import World

FEATURE = "compact"  # `cct --version --json` features: a caller may rely on this verb
DEFAULT_TIMEOUT = 120.0  # a big conversation takes a while to summarise
MAX_KEEP = 400  # the "keep" text is one short line of instructions, never a payload
MARKER = "Compacted"  # claude's own confirmation line
# the engines that take a typed `/compact`, and the line each paints when it is done (vibe: measured
# on 3.2.3, "Compaction completed." under the reply)
MARKERS = {"claude": MARKER, "vibe": "Compaction completed"}
IDLE_STATES = ("idle", "idle_bg")
USAGE = (
    "cct: usage: cct compact [--timeout <s>] [--from <session>[@host]] "
    '<name|host:name> ["keep text"]'
)
_WHY = {
    "input_busy": "has a draft or queued messages on its input line",
    "cooking": "is busy (mid-turn)",
}


def parse(argv: list[str]) -> tuple[str, float, str, str]:
    """(from_override, timeout, target, keep) of the words after `compact`; else a usage error."""
    origin, timeout, rest, i = "", DEFAULT_TIMEOUT, [], 0
    while i < len(argv):
        a = argv[i]
        if a == "--":
            rest += argv[i + 1 :]
            break
        if a in ("--from", "--timeout"):
            if i + 1 >= len(argv):
                raise usage(f"cct compact: {a} needs a value")
            if a == "--from":
                origin = argv[i + 1]
            else:
                try:
                    timeout = float(argv[i + 1])
                except ValueError:
                    raise usage(f"cct compact: --timeout '{argv[i + 1]}' is not a number") from None
                if timeout < 0:
                    raise usage("cct compact: --timeout must not be negative")
            i += 2
        elif a.startswith("-"):
            raise usage(f"cct compact: unknown flag '{a}'")
        else:
            rest.append(a)
            i += 1
    if not 1 <= len(rest) <= 2:
        raise usage(USAGE)
    keep = rest[1].strip() if len(rest) == 2 else ""
    if len(keep) > MAX_KEEP:
        raise usage(f"cct compact: the keep text is longer than {MAX_KEEP} characters")
    messaging.refuse_control_chars(keep, what="keep text")
    return origin, timeout, rest[0], keep


def run(
    cfg: Config,
    world: World,
    argv: list[str],
    route: Callable[[Config, World, str], tuple[str, bool]] | None = None,
) -> int:
    """The verb. `route` is the shared bare-name -> host:name resolver `cct send` uses."""
    origin, timeout, target, keep = parse(argv)
    if target.startswith("-") or any(c in target for c in " \t\n"):
        raise usage(f"cct compact: bad target '{target}'")
    parsed = remote.parse_addr(cfg, target)
    if not parsed and route:
        names.validate_name(target, what="compact target")
        routed, went = route(cfg, world, target)
        if went:
            parsed = remote.parse_addr(cfg, routed)
    if parsed:  # host:name: one guarded ssh hop; the far side re-checks everything
        names.validate_name(parsed[1], what="remote session name")
        # the caller's identity crosses the hop the way a relayed `cct send` carries it
        # (<session>@<this host>), or the far side sends as "unknown-agent ... no origin claim"
        src = messaging.resolved_sender(cfg, world, origin)
        return remote.compact(
            cfg,
            parsed[0],
            parsed[1],
            keep,
            timeout,
            src if "@" in src else f"{src}@{cfg.host_label}",
        )
    names.validate_name(target, what="compact target")
    return compact_local(cfg, world, target, keep, timeout, origin=origin)


def compact_local(
    cfg: Config,
    world: World,
    target: str,
    keep: str = "",
    timeout: float = DEFAULT_TIMEOUT,
    *,
    origin: str = "",
) -> int:
    """Compact THIS host's live claude session `target`; refuses before typing unless it is idle."""
    from . import headless

    headless.refuse_verb(cfg, target, "compact", "there is no pane to compact")
    if not world.has_live(target):
        raise CctError(
            f"cct compact: '{target}' is not running; nothing was started or typed", EXIT_FAILED
        )
    engine = (world.mapping(target) or {}).get("engine") or "claude"
    if engine not in MARKERS:
        raise CctError(
            f"cct compact: '{target}' runs {engine}; only claude and vibe compact this way",
            EXIT_USAGE,
        )
    state = monitor.classify(cfg, world, target)
    if state not in IDLE_STATES:
        raise CctError(
            f"cct compact: '{target}' {_WHY.get(state, f'is {state}, not idle')}; "
            "nothing was typed (retry when it is idle)",
            EXIT_BLOCKED,
        )
    marker = MARKERS[engine]
    baseline = _marks(world.tmux.capture_pane(target), marker)
    jf = transcripts.locate(cfg, world.mapping(target))
    base_id = transcripts.last_compaction(jf)
    print(f"cct compact: {target}{f' (keep: {keep})' if keep else ''}", file=sys.stderr)
    # A slash command starts no turn, so send's verify window can only run out; one short
    # verify-only window loses nothing (Enter is never re-sent), and the pane gives the verdict.
    quick = dataclasses.replace(
        cfg, send_verify_timeout=min(cfg.send_verify_timeout, 2.0), send_max_attempts=1
    )
    line = f"/compact {keep}" if keep else "/compact"
    # send's own "typed, unconfirmed" verdict is about a slash command that starts no turn, so it
    # is held back: it is only worth saying when the compaction itself is not confirmed below
    held = io.StringIO()
    with contextlib.redirect_stderr(held):
        rc = messaging.send(quick, world, target, line, from_override=origin, attribute=False)
    if rc not in (EXIT_OK, EXIT_UNCONFIRMED):  # not typed: nothing to wait for
        sys.stderr.write(held.getvalue())
        return rc
    if timeout <= 0:  # the monitor policy: typed, and a sweep never waits on a summary
        print(f"cct compact: '{target}' was told to compact (not waiting)", file=sys.stderr)
        return EXIT_UNCONFIRMED
    if _await_compacted(world, target, baseline, timeout, jf, base_id, marker):
        return EXIT_OK
    sys.stderr.write(held.getvalue())
    print(
        f"cct compact: '{target}' was told to compact but no '{marker}' line showed within "
        f"{timeout:g}s (it may still be summarising)",
        file=sys.stderr,
    )
    return EXIT_UNCONFIRMED


def _marks(pane: str, marker: str = MARKER) -> int:
    """How many of the pane's lines carry the engine's compaction confirmation."""
    return sum(1 for ln in pane.splitlines() if marker in ln)


def _await_compacted(
    world: World,
    target: str,
    baseline: int,
    timeout: float,
    jf: str | None,
    base_id: str,
    marker: str = MARKER,
) -> bool:
    """True once the compaction LANDED.

    That is: the transcript has a newer compaction row, or the pane shows a NEW `Compacted` line
    (more than before, or one after a spinner).

    A count alone misses a compaction that scrolled an older line out of the capture, so seeing the
    `Compacting` spinner come and go with the marker on screen counts too.
    """
    end = time.monotonic() + timeout
    seen_busy = False
    while True:
        if (now_id := transcripts.last_compaction(jf)) and now_id != base_id:
            return True  # the transcript is the record: no pane redraw can hide it
        pane = world.tmux.capture_pane(target)
        marks = _marks(pane, marker)
        tail = "\n".join(pane.splitlines()[-6:]).lower()
        busy = "compacting" in tail
        seen_busy = seen_busy or busy
        if marks > baseline or (seen_busy and not busy and marks):
            return True
        if time.monotonic() >= end:
            return False
        time.sleep(0.5)
