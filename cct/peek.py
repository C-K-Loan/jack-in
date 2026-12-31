"""cct peek / log — READ-ONLY views (PK/LOG).

peek shows the agent's PROSE by default (`cct.peekprose`); `--full` is the terminal view.

peek NEVER sends a keystroke (PK-01: transcript byte-identical before/after)
and does NOT revive a dormant target — a clear error + hint instead (F7 stays a
clear error; peek-from-disk is explicitly out of scope). log tolerates corrupt
lines mid-file (LOG-01) and a missing bus file (LOG-02).
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import sys
import time
from typing import TYPE_CHECKING, Any

from . import (
    boxstuck,
    bus,
    callview,
    codexid,
    codexstart,
    engines,
    inbound,
    ledger,
    namehint,
    peekprose,
    privacy,
    transcripts,
    wedge,
)
from . import mapping as mapping_mod
from .errors import EXIT_HELD, failed
from .tmuxctl import is_literal

if TYPE_CHECKING:
    from collections.abc import Iterator
    from typing import IO, TextIO

    from .config import Config
    from .resolve import World

__all__ = ["held_markers", "log", "pane_state", "peek"]


DIALOG_ROWS = 14


def pane_state(engine: str, pane: str) -> str:
    """Peek's last-six-content-row classification, also used by health inspection.

    An engine with its own dialog marks gets a second look at DIALOG_ROWS rows, which may only
    answer `blocked`: opencode's "Always allow" stage and a wide crush modal carry their mark
    above the last six rows and read `idle` / `cooking`. codex is left at six: its marks already
    name the bottom choice rows, and its startup "Update available" banner sits higher up.
    """
    rows = [ln for ln in pane.splitlines() if ln.strip()]
    state = engines.classify(engine, "\n".join(rows[-6:]))
    if engine == "codex" and codexstart.model_error(pane):
        return "blocked"  # the wrapped error row can reach above the 6-row tail
    eng = engines.ENGINES.get(engine)
    wider = state != "blocked" and eng and eng.dialog_marks and engine != "codex"
    if wider and engines.classify(engine, "\n".join(rows[-DIALOG_ROWS:])) == "blocked":
        return "blocked"
    return engines.on_screen(engine, pane, state)


# #129: the harness of a session running with permissions bypassed HOLDS unattested
# cross-session inbound and paints this notice in the pane (the same text goes into its
# transcript). The shape is the harness's own line, not the bare words -- a session merely QUOTING
# "Held peer message" (a grep, a review) is not holding anything -- and the pane wraps it at its
# width, so the match runs over the capture with its whitespace collapsed. Each notice carries
# the receiver's running count.
_HELD_RE = re.compile(r"Held peer message [—-] from .*? not delivered to Claude \((\d+) held\)")
HELD_SCAN_LINES = 200  # a hold notice may sit well above the last 14 lines


def held_markers(pane: str) -> tuple[int, int]:
    """(hold notices visible, the held count the newest of them reports) -- (0, 0) when none."""
    hits = _HELD_RE.findall(" ".join(pane.split()))
    return len(hits), (int(hits[-1]) if hits else 0)


def queued_depth(cfg: Config, m: dict[str, Any], eng: str, pane: str = "") -> int | None:
    """Messages waiting in the target's own queue, where the engine lets us see it.

    claude: the queue-operation records in its transcript (bounded tail read). opencode: the
    user messages stored behind the running turn. codex: the
    `\u21b3 [from ...]` rows of its pending-submission block, read off the pane peek already has.
    None = not detectable for this engine (shown as nothing, never as 0).
    """
    if eng == "codex":
        return len(engines.codex_queued_rows(pane))
    if eng in ("claude", "opencode"):
        return transcripts.queue_depth(transcripts.locate(cfg, m))
    return None


def _held_block(target: str, notices: int, held: int, out: TextIO) -> None:
    print("── HELD INBOUND — reached the harness, NOT Claude ─" + "─" * 10, file=out)
    print(
        f"  ⚠ '{target}' is HOLDING cross-session messages: {notices} hold notice(s) on screen, "
        f"{held} held per the newest. A session running with permissions bypassed holds inbound "
        f"whose sender did not attest a permission mode; nothing re-sent reaches Claude either "
        f"(cct send reports rc 8 for these). The receiver's human reviews them in that pane, or "
        f"the account's operator sets \"crossSessionInbound\" — cct never changes a target's "
        f"setting (#129).",
        file=out,
    )


def _gate(cfg: Config, world: World, target: str) -> None:
    """Raise unless `target` names a live local session whose pane may be shown."""
    if not is_literal(target):  # `$0`, `x:0`: tmux would show some OTHER session's pane
        raise failed(f"cct peek: no live session '{target}' (not a session name; see cct who)")
    privacy.refuse(cfg, target, "peek")  # a private fleet's pane and bus rows are never shown
    from . import headless

    headless.refuse_verb(
        cfg, target, "peek", "there is no pane to read — its inbox holds its messages"
    )
    if not world.tmux.has_session(target):
        namehint.unknown(cfg, world, "peek", target, f"cct peek: no live session '{target}'.")
        raise failed(
            f"cct peek: no live session '{target}' — it must be tmux-hosted. "
            f"peek is read-only and does NOT revive a dormant session; "
            f"resume it first (cct {target}) or list live ones (cct who)."
        )


def peek(
    cfg: Config,
    world: World,
    target: str,
    lines: int | None = None,
    *,
    as_json: bool = False,
    out: TextIO | None = None,
    full: bool = False,
) -> int:
    """Render a read-only view of a live session: its prose, or with `full` its terminal."""
    if lines is None:
        lines = 14 if full else peekprose.DEFAULT_LINES
    out = sys.stdout if out is None else out
    _gate(cfg, world, target)
    codexid.backstop(cfg, world, target)  # CODEX-ID lazy backstop: peek holds a pane pid
    m = mapping_mod.load(cfg, target) or {}
    eng = m.get("engine") or "claude"
    # read-only; deeper than the lines shown so a hold notice above them is still seen (#129)
    pane = world.tmux.capture_pane(target, scrollback=max(lines, HELD_SCAN_LINES))
    state = pane_state(eng, pane)
    # Health uses ONLY the visible screen: scrollback can hold a dismissed modal.
    health = wedge.detect(cfg, world, target, m=m)
    inbound_health = inbound.detect(cfg, world, target, m=m)
    notices, held = held_markers(pane)
    queued = queued_depth(cfg, m, eng, pane)
    stuck = boxstuck.flag(cfg, target)
    refused = codexstart.model_error(pane) if eng == "codex" else ""
    prose = None if full else peekprose.read(cfg, target, m, eng)
    if as_json:
        json.dump(
            {
                "name": target,
                "engine": eng,
                **({"pty": True} if m.get("pty") else {}),
                "state": state,
                **_view_fields(cfg, target, pane, lines, prose),
                "held": held,
                **({"queued": queued} if queued is not None else {}),
                **({"engine_error": refused} if refused else {}),
                **({"box_stuck": stuck["count"]} if stuck else {}),
                "wedged": bool(health),
                **health,
                **mapping_mod.rolled_history(m),
                **transcripts.chain_field(cfg, m),
                **inbound_health,
            },
            out,
        )
        out.write("\n")
        return EXIT_HELD if notices else 0
    act = world.tmux.window_activity(target)
    ago = "?"
    if act:
        d = max(0, int(time.time()) - act)
        ago = f"{d}s" if d < 60 else (f"{d // 60}m" if d < 3600 else f"{d // 3600}h")
    glyph = "●" if state == "cooking" else "○"
    carrier = " pty" if m.get("pty") else ""
    print(f"\n🔎 {target}  [{eng}{carrier}]  {glyph} {state}   last output {ago} ago", file=out)
    if queued:
        print(f"   ✉ {queued} message(s) queued in the target, run when its turn ends", file=out)
    if health:
        print(f"   ⚠ {health['warning']}", file=out)
    inbound.print_warnings(inbound_health, out)
    if refused:
        print(f"   ⚠ model not supported by this codex account: {refused}", file=out)
    if stuck:
        print(
            f"   ⚠ input box holds text cct cannot prove is its own ({stuck['count']} sends "
            f"refused, parked in the outbox). NOT cleared: look at the pane, then clear the "
            f"line or submit it.",
            file=out,
        )
    chain = transcripts.chain_of(cfg, m)
    if chain:
        # DERIVED, so a session that rolled while running shows its chain here even though
        # nothing has been written to its mapping yet. Only printed when the conversation has
        # actually moved, so every other peek stays byte-identical for the scrapers.
        trail = " → ".join(u[:8] for u in chain[:-1])
        print(f"   context lineage: {trail} → {chain[-1][:8]} (current)", file=out)
    _body_block(cfg, target, pane, lines, prose, out)
    _bounced_block(cfg, target, out)
    if notices:
        _held_block(target, notices, held, out)
        return EXIT_HELD  # distinct and non-zero: a scripted peek must not read a hold as fine
    return 0


def _view_fields(
    cfg: Config, target: str, pane: str, lines: int, prose: peekprose.Prose | None
) -> dict[str, Any]:
    """The `--json` fields the two views differ in (the prose view carries no screen or bus)."""
    if prose is None:
        return {
            "lines": [ln for ln in pane.splitlines() if ln.strip()][-lines:],
            "recent": _recent_for(cfg, target, 5),
        }
    return {
        "view": "prose",
        "lines": prose.lines(lines),
        "recent": [],
        **({"source": prose.source} if prose.source else {}),
        **({"note": prose.reason} if prose.reason else {}),
    }


def _body_block(
    cfg: Config,
    target: str,
    pane: str,
    lines: int,
    prose: peekprose.Prose | None,
    out: TextIO,
) -> None:
    if prose is None:
        _terminal_block(cfg, target, pane, lines, out)
    else:
        _prose_block(target, prose, lines, out)


def _terminal_block(cfg: Config, target: str, pane: str, lines: int, out: TextIO) -> None:
    print(f"── terminal (last {lines} lines) " + "─" * 30, file=out)
    body = [ln for ln in pane.splitlines() if ln.strip()][-lines:]
    print("\n".join(body), file=out)
    print("── recent messages ─" + "─" * 40, file=out)
    for rec in _recent_for(cfg, target, 5):
        print(
            f"  {rec.get('ts', '?')} {rec.get('from', '?')} → "
            f"{rec.get('to', '?')}: {rec.get('text', '')[:80]}",
            file=out,
        )


def _prose_block(target: str, prose: peekprose.Prose, lines: int, out: TextIO) -> None:
    if prose.reason:
        print(f"── nothing to show: {prose.reason}", file=out)
    else:
        print(f"── agent messages ({prose.source}) " + "─" * 30, file=out)
        print("\n".join(prose.lines(lines)), file=out)
    print(f"── prose only; the terminal view: cct peek {target} --full", file=out)


def _bounced_block(cfg: Config, target: str, out: TextIO) -> None:
    """VIS-LEDGER (#41): what BOUNCED off this target, where the target can see it.

    Printed only when there is something to print — an always-present empty section is noise
    that teaches people to skip the region, and this is exactly the region that matters on the
    day an agent "looked dead for 2h and wasn't".

    READ-ONLY and NOT auto-injected, per ruling: injecting would type into a pane whose input
    is by definition contested. It shows the DIGEST-HEAD, never a stored body — the sender
    still holds the text; the target needs to know who tried, when, and why it bounced.
    """
    bounced = ledger.read_blocked(cfg, target, 5)
    bounced = callview.rows_to_hear(cfg, bounced, lambda r: (r.get("from"), target))
    if not bounced:
        return
    print("── bounced inbound (NOT delivered) ─" + "─" * 24, file=out)
    for row in bounced:
        rec = privacy.blank(cfg, row, ("text_head",), (row.get("from"), target))
        print(
            f"  {rec.get('ts', '?')} {rec.get('from', '?')} ✗ {rec.get('reason', '?')}"
            f" (rc {rec.get('rc', '?')}): {rec.get('text_head', '')}",
            file=out,
        )


def _iter_bus(cfg: Config) -> Iterator[dict[str, Any]]:
    """Yield parsed bus records, skipping corrupt lines (LOG-01 tolerance)."""
    try:
        # SIM115 suppressed: open sits outside the `with` so ONLY an open failure
        # returns an empty iterator; read errors inside the loop must propagate.
        fh = open(cfg.bus, errors="ignore")  # noqa: SIM115
    except OSError:
        return
    with fh:
        for raw in fh:
            line = raw.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue  # corrupt line — skip, don't crash
            if isinstance(rec, dict):  # COR: a bare scalar parses but is not a record
                yield rec


_CHUNK = 1 << 16


def _chunks_from_end(fh: Any, size: int) -> Iterator[bytes]:
    """The file's bytes in chunks from the END towards the start (a named seam for tests)."""
    pos = fh.seek(0, os.SEEK_END)
    while pos > 0:
        start = max(0, pos - size)
        fh.seek(start)
        yield fh.read(pos - start)
        pos = start


# `peek` looks at the newest 4 MB of bus for an agent's recent rows (WO-7): an agent whose last
# message is older than that shows no recent rows, instead of every peek reading the whole file.
RECENT_SCAN_BYTES = 4 << 20


def _iter_bus_reversed(
    cfg: Config, needle: bytes | None = None, budget: list[int] | None = None
) -> Iterator[dict[str, Any]]:
    """Parsed bus records NEWEST FIRST: the active bus, then every kept generation (X38).

    The bus rotates past `bus.MAX_BYTES` and keeps it all; a reader that stopped at the active
    file would show an empty `peek` right after a rotation.
    """
    with bus.open_generations(cfg) as files:
        for _path, fh in reversed(files):
            yield from _iter_file_reversed(fh, needle, budget)


def _iter_file_reversed(
    fh: IO[bytes], needle: bytes | None = None, budget: list[int] | None = None
) -> Iterator[dict[str, Any]]:
    """Parsed jsonl records of one file NEWEST FIRST, read from the tail in chunks (GRW).

    The bus is append-only; `peek` and `log` parsed ALL of it to show the last
    handful of rows. Reading backwards costs O(rows wanted), and a caller that stops early
    (every one of them) never touches the head. Corrupt lines are skipped as before.

    `needle`: a line without these bytes is skipped before `json.loads` (a cheap raw test; the
    caller still checks the parsed fields). `budget`: a one-item list of bytes left to scan,
    shared across files and decremented per chunk; the scan stops when it reaches zero.
    """
    carry = b""
    for chunk in _chunks_from_end(fh, _CHUNK):
        if budget is not None:
            if budget[0] <= 0:
                return
            budget[0] -= len(chunk)
        lines = (chunk + carry).split(b"\n")
        carry = lines[0]  # the first piece may be a partial line: completed by the next chunk
        for raw in reversed(lines[1:]):
            line = raw.strip()
            if line and (needle is None or needle in line):
                try:
                    rec = json.loads(line.decode("utf-8", "ignore"))
                except ValueError:
                    continue
                if isinstance(rec, dict):  # COR: a bare scalar parses but is not a record
                    yield rec
    line = carry.strip()
    if line and (needle is None or needle in line):
        with contextlib.suppress(ValueError):
            rec = json.loads(line.decode("utf-8", "ignore"))
            if isinstance(rec, dict):
                yield rec


def _recent_for(cfg: Config, name: str, n: int) -> list[dict[str, Any]]:
    """Last n bus records naming this session as sender or recipient, oldest first."""
    hits: list[dict[str, Any]] = []
    needle = json.dumps(name).encode()  # the quoted name: a line without it cannot name `name`
    for r in _iter_bus_reversed(cfg, needle, [RECENT_SCAN_BYTES]):
        if r.get("to") == name or r.get("from") == name:
            hits.append(r)
            if len(hits) == n:
                break
    hits.reverse()
    return [_shown(cfg, r) for r in _heard(cfg, hits)]


def _heard(cfg: Config, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return callview.rows_to_hear(cfg, rows, lambda r: (r.get("from"), r.get("to")))


def _shown(cfg: Config, row: dict[str, Any]) -> dict[str, Any]:
    """A bus row as any reader may see it: no text to or from a private agent."""
    return privacy.blank(cfg, row, ("text",), (row.get("from"), row.get("to")))


def log(
    cfg: Config,
    _world: World,
    n: int = 30,
    project: str | None = None,
    *,
    as_json: bool = False,
    out: TextIO | None = None,
) -> int:
    """Print the last n bus messages, optionally filtered to one project."""
    out = sys.stdout if out is None else out
    from . import db

    rows: list[dict[str, Any]] = []
    if db.enabled(cfg, "bus"):
        from . import dbbus

        rows = dbbus.recent(cfg, n, project)
    else:
        for r in _iter_bus_reversed(cfg):  # GRW: tail-first, stop at n -- never the whole bus
            if not project or r.get("project") == project:
                rows.append(r)
                if len(rows) == n:
                    break
        rows.reverse()
    rows = [_shown(cfg, r) for r in _heard(cfg, rows)]
    if as_json:
        json.dump(rows, out)
        out.write("\n")
        return 0
    if not rows:
        print("cct log: no messages yet", file=out)  # LOG-02 friendly empty
        return 0
    for d in rows:
        flag = "‼" if d.get("priority") == "high" else " "
        print(
            f"{d.get('ts', '?')} {flag} {d.get('from', '?'):<22} → "
            f"{d.get('to', '?'):<22} {d.get('text', '')}",
            file=out,
        )
    return 0
