"""Reversible retirement of saved mappings; selection never touches transcripts."""

from __future__ import annotations

import json
import sys
import time
from functools import partial
from typing import TYPE_CHECKING, Any

from . import cwdmig, fleet, mapping, ptyhost
from .errors import EXIT_BLOCKED, CctError, usage

if TYPE_CHECKING:
    from typing import TextIO

    from .config import Config
    from .resolve import World


def _pty_held(cfg: Config, name: str, m: dict[str, Any]) -> bool:
    """Check real PTY owners; an invalid historical identity could never host a cct PTY."""
    ident = mapping.session_ident(m, name)
    try:
        ptyhost.record_path(cfg, ident)  # reuse the supervisor's identity validator
    except CctError:
        return False
    return bool(ptyhost.holder_pid(cfg, ident) or ptyhost.engine_pid(cfg, ident))


def refuse_live(cfg: Config, world: World, name: str, m: dict[str, Any]) -> None:
    """A tmux host OR either surviving PTY process owns the mapping until it exits.

    A PANE-LESS identity (CALLS, kind=call) has neither: archiving one is REMOVING the
    identity — its inbox, its name, the fleet's reply target — so it is human-only (the one
    shared ``isolation._not_human`` check and audit row, like register --headless). The bulk
    ``--broken`` selector can no longer reach it either (classify_dormant gives kind=call its
    own bucket), so an agent's cleanup sweep never dissolves the call master by accident.
    """
    from . import headless, isolation

    if headless.is_headless(m):
        who = isolation._not_human(cfg)  # noqa: SLF001 -- the one shared human check
        isolation._audit(  # noqa: SLF001 -- the one shared audit file: every attempt leaves a row
            cfg,
            {
                "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "scope": f"headless/{name}",
                "verb": "archive-headless",
                "to": {"name": name},
                **isolation.who_fields(who),
                "verdict": "refused" if who else "ok",
            },
        )
        if who:
            what = "restoring it" if mapping.is_archived(m) else "removing it"
            raise CctError(
                f"cct archive: '{name}' is a registered pane-less identity — {what} is "
                f"the human's call ({who})",
                EXIT_BLOCKED,
            )
        return
    if world.has_live(name):
        raise CctError(f"cct archive: '{name}' is LIVE — stop its tmux host first", EXIT_BLOCKED)
    if _pty_held(cfg, name, m):
        raise CctError(f"cct archive: '{name}' is pty-held — stop its engine first", EXIT_BLOCKED)


def select(
    cfg: Config, world: World, *, broken: bool, unplaced: bool, older_than: float | None
) -> list[str]:
    """Combine selectors by intersection; use the readers that define the existing views."""
    scan = fleet.scan_mappings(cfg)
    live = set(world.live_names())
    selected = set(scan) - live
    if broken:
        _, rows, _paneless = fleet.classify_dormant(cfg, scan, live)
        selected &= {r["name"] for r in rows}
    if unplaced:
        selected &= {
            c.where
            for c in cwdmig.plan(cfg)
            if c.store == "mapping" and c.cls == "at-root/undecidable"
        }
    if older_than is not None:
        cutoff = time.time() - older_than * 86400
        selected &= {n for n, m in scan.items() if fleet.last_saved_activity(cfg, n, m) < cutoff}
    return sorted(n for n in selected if not _pty_held(cfg, n, scan[n]))


def _retire_paneless(cfg: Config, name: str, m: dict[str, Any], *, restore: bool) -> int:
    """CALLS r2 finding 3: a kind=call identity is retired WHOLE and resurrected WHOLE.

    Archive (the human-gated removal, ``refuse_live``): the roster row goes with the mapping
    — otherwise the roster advertises an identity whose mapping is gone and the human's
    re-register deadlocks on "already in a fleet roster" — and the inbox is CLEARED
    (documented: cleared rows are kept in ``headless.archive_path`` but never resurrected; a
    re-register or a gated unarchive starts from an empty inbox). Returns the number of inbox
    rows moved there (r3 finding 3: the
    caller prints it — the queue is the exact payload this feature exists to deliver).
    Unarchive (human-gated the same way, via ``refuse_live``): the roster row is re-created
    from the restored mapping — working_on included, the desc rides the mapping — so the
    identity is whole again. Returns 0.
    """
    from . import headless

    if restore:
        if m.get("project"):  # with no recorded project it files under no repo; the mapping
            headless.enroll(cfg, name, m)  # union still lists it in who/ls, so it is not lost
        return 0
    moved = headless.clear_inbox(cfg, name)
    headless.purge_roster(cfg, name)
    return moved


def run(
    cfg: Config,
    world: World,
    targets: list[str],
    *,
    restore: bool = False,
    dry_run: bool = False,
    why: str = "",
    moved_to: str = "",
    out: TextIO | None = None,
) -> int:
    """Preflight the entire batch, then move via the mapping writer (rechecked under lock)."""
    out = sys.stdout if out is None else out
    sources: dict[str, dict[str, Any]] = {}
    for name in targets:
        m = mapping.archive_source(cfg, name, restore=restore)
        if m is None:
            raise usage(f"cct {'unarchive' if restore else 'archive'}: no saved mapping '{name}'")
        refuse_live(cfg, world, name, m)
        sources[name] = m
    for name in targets:
        verb = "unarchive" if restore else "archive"
        if not dry_run:
            mapping.archive_mapping(
                cfg,
                name,
                restore=restore,
                why=why,
                moved_to=moved_to,
                check=partial(refuse_live, cfg, world, name),
            )
            from . import headless

            if headless.is_headless(sources[name]):  # CALLS r2 finding 3: retire/resurrect WHOLE
                moved = _retire_paneless(cfg, name, sources[name], restore=restore)
                if moved:  # r3 finding 3: never silently clear the unread reply queue
                    print(
                        f"  {name}: inbox cleared ({moved} unread replies kept in "
                        f"{headless.archive_path(cfg, name)}, and in cct log)",
                        file=out,
                    )
        print(f"{'would ' if dry_run else ''}{verb} {name}", file=out)
    print(f"{len(targets)} mapping(s) — {'dry-run; use --apply' if dry_run else 'done'}", file=out)
    return 0


def listing(cfg: Config, *, as_json: bool = False, out: TextIO | None = None) -> int:
    """List the archive without scanning engines or transcripts."""
    out = sys.stdout if out is None else out
    rows = []
    for name in mapping.archived_names(cfg):
        m = mapping.load_archived(cfg, name)
        if m is not None:
            rows.append({"name": name, **m})
    if as_json:
        print(json.dumps({"schema": 1, "archived": rows}), file=out)
    else:
        for m in rows:
            a = m.get("archive") or {}
            print(
                f"{m['name']}  {a.get('at', '')}  {a.get('by', '')}  {a.get('why', '')}", file=out
            )
    return 0
