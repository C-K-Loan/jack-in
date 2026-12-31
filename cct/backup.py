"""cct backup: add-only hardlink snapshots of cct state (feature 43, BKP). Caller: cli.cmd_backup.

backup(cfg, _world, *, stamp, dest=None, out=sys.stderr) -> the snapshot path. dest is --dest, else
cfg.backup_dir (CCT_BACKUP_DIR, default <CCT_DIR>/backups). Sources (_sources), nothing else:
map_dir, hb_dir, status_dir, mon_dir, each only if it is a directory, then the bus and its kept
generations (bus.generations), each only if it is a regular file, and the other stores _sources
names, the pane-less inboxes (headless/) and the send ledger (sends/) among them (not keys, tokens,
the account map or other CCT_DIR files). A source under CCT_DIR
keeps its path relative to CCT_DIR (sessions/, messages.jsonl); any other source lands under its
basename, a trailing "/" stripped. Live, all five sit outside CCT_DIR (under ~/.claude), so a
snapshot is
<dest>/snap-<stamp>/{tmux-sessions,heartbeats,agent-status,cct-monitor,bus-messages.jsonl}. Dirs
are walked recursively, empty ones recreated. Each run writes <dest>/snap-<stamp>.partial and
renames it to snap-<stamp> only after the whole walk; cli's stamp is CCT_TEST_BACKUP_STAMP (test
mode) or UTC %Y%m%d-%H%M%S, so name order is time order. A run that raises mid-walk (a dangling
symlink does) leaves the .partial: never renamed, never removed, never a link source.
_prev_snapshot: the greatest name among dest entries that start with "snap-" and do not end in
".partial" (name, not mtime). _same: unchanged means the same relative path is a regular file in
that snapshot with equal st_size and int(st_mtime) (a failed stat is changed); content is never
read, so a same-size edit inside the same second, or with its mtime restored, links the stale bytes.
Unchanged files are os.link'ed (same inode), changed and new ones shutil.copy2'ed (mtime kept, so
the next run can match them). Add-only: nothing in dest or the sources is ever deleted, pruned or
overwritten. Refusals, rc 3 (EXIT_FAILED), nothing written: the parent of dest (dirname after
stripping a trailing "/", "/" when empty) is not a directory: "cct backup: destination parent
'<parent>' does not exist (is the backup volume mounted?). Refusing — nothing written.";
snap-<stamp> or its .partial exists: "cct backup: snapshot '<stamp>' already exists — refusing to
overwrite (backup is add-only)". dest itself is created. The stamp refusal is permanent for that
stamp, yet errors.py defines rc 3 as retryable and forbids it for a permanent refusal (AT-06): a
known conflict, DEFECTS D6 (this raise is backup.py:71 at f6c78e2); via cli the stamp is the current
second, so the same command succeeds a second later. An OSError mid-walk exits rc 3 through cli's
handler ("cct: filesystem error (...)"). Output: one line on out (cli: stderr), "cct backup:
snapshot <path>" plus " (hardlinked unchanged from snap-<prev>)" when a previous snapshot exists;
stdout empty; rc 0. Outside cct, nothing imports this module and nothing reads the snapshots
(~/.cct/backups): swept ~/.cct recursively (.py included), ~/.config/cct, an old profile dir and the
systemd user units, with a positive control.
"""

from __future__ import annotations

import itertools
import os
import shutil
import sys
from typing import TYPE_CHECKING

from . import bus, privdirs
from .errors import failed

if TYPE_CHECKING:
    from collections.abc import Iterator
    from typing import TextIO

    from .config import Config
    from .resolve import World

__all__ = ["backup"]


def _sources(cfg: Config) -> list[str]:
    """The snapshot sources, in walk order (module header: Sources)."""
    # INB: inbox_dir is in this list because _sources is an EXPLICIT list, NOT a walk of
    # CCT_DIR -- a new store under cct_dir is NOT snapshotted for free. A parked on-wake
    # message can sit for days waiting on an agent that may never wake, so leaving it out
    # would make restore silently lose exactly the messages this store exists to keep.
    srcs = [
        d
        for d in (
            cfg.map_dir,
            cfg.hb_dir,
            cfg.status_dir,
            cfg.mon_dir,
            cfg.inbox_dir,
            cfg.outbox_dir,  # #99: a stranded send is undelivered mail too
            cfg.db_dir,  # #122: the primary (the primary host) or this host's replica + meta
            cfg.db_queue_dir,  # #122: a pending DB op is undelivered mail too (DB-29)
            os.path.join(cfg.cct_dir, "headless"),  # the pane-less inboxes and their archive
            os.path.join(cfg.cct_dir, "sends"),  # the send ledger and its archive
        )
        if os.path.isdir(d)
    ]
    # X38: the rotated generations are history too. Newest first: see _rotated_since
    return srcs + bus.generations(cfg)[::-1]


def _rotated_since(cfg: Config, taken: list[str]) -> Iterator[str]:
    """The bus generations that got their name while the snapshot ran (listed when asked for).

    A rotation renames the bus to `.1` and `.1` to a new segment. The snapshot copies the bus first,
    then `.1`, then the segments, so what moved on before its turn is under a name found here.
    """
    yield from (p for p in bus.generations(cfg) if p not in taken)


def _prev_snapshot(dest: str) -> str | None:
    snaps = sorted(
        d for d in os.listdir(dest) if d.startswith("snap-") and not d.endswith(".partial")
    )
    return os.path.join(dest, snaps[-1]) if snaps else None


def backup(
    cfg: Config,
    _world: World,
    *,
    stamp: str,
    dest: str | None = None,
    out: TextIO | None = None,
) -> str:
    """Write an add-only hardlink snapshot and return its path.

    stamp: the snapshot id, supplied by the caller (cli: the UTC second, or
    CCT_TEST_BACKUP_STAMP in test mode); this module never reads the clock.
    """
    out = sys.stderr if out is None else out
    dest = dest or cfg.backup_dir
    parent = os.path.dirname(dest.rstrip("/")) or "/"
    if not os.path.isdir(parent):
        raise failed(
            f"cct backup: destination parent '{parent}' does not exist "
            f"(is the backup volume mounted?). Refusing — nothing written."
        )
    privdirs.makedirs(dest)

    prev = _prev_snapshot(dest)
    snap = os.path.join(dest, f"snap-{stamp}")
    partial = snap + ".partial"
    if os.path.exists(snap) or os.path.exists(partial):
        raise failed(
            f"cct backup: snapshot '{stamp}' already exists — refusing "
            f"to overwrite (backup is add-only)"
        )
    os.makedirs(partial)

    skipped: list[str] = []
    srcs = _sources(cfg)
    for src in itertools.chain(srcs, _rotated_since(cfg, srcs)):
        # store relative to CCT_DIR (cct-owned root) so a snapshot mirrors the
        # cct state tree (sessions/, messages.jsonl, …); state outside CCT_DIR
        # (e.g. a profile-pinned bus) lands under a flattened basename.
        if src == cfg.cct_dir or src.startswith(cfg.cct_dir + os.sep):
            rel = os.path.relpath(src, cfg.cct_dir)
        else:
            rel = os.path.basename(src.rstrip("/"))
        _snapshot_path(
            src,
            os.path.join(partial, rel),
            prev,
            partial,
            skipped,
            cfg.test_hook("CCT_TEST_BACKUP_FAIL_ON"),
        )

    os.rename(partial, snap)  # atomic completion marker
    for s in skipped:
        print(
            f"cct backup: skipped {s} (vanished mid-snapshot, or a symlinked directory)", file=out
        )
    print(
        f"cct backup: snapshot {snap}"
        + (f" (hardlinked unchanged from {os.path.basename(prev)})" if prev else ""),
        file=out,
    )
    return snap


def _snapshot_path(
    src: str,
    dst: str,
    prev: str | None,
    partial_root: str,
    skipped: list[str],
    fail_on: str | None = None,
) -> None:
    """Recursively hardlink unchanged files / copy changed ones into the snapshot.

    COR: the state dirs are LIVE while the snapshot runs. A heartbeat token or a status record
    that vanishes between listdir and copy2 is skipped and named, not an abort that leaves the
    .partial behind. A symlinked directory is skipped too: isdir() follows links, so a link back
    into the tree recursed until the path length ran out.
    """
    if os.path.islink(src) and os.path.isdir(src):
        skipped.append(src)
        return
    if os.path.basename(src).endswith(".lock"):
        return  # a flock file carries no state (DB-29: never the queue's .drain.lock)
    if os.path.isdir(src):
        privdirs.makedirs(dst)
        try:
            names = os.listdir(src)
        except FileNotFoundError:
            names = []
        # `archive` last: a row or record that moves there meanwhile was either copied live
        # already or is found in the archive, never missed by both looks
        for name in sorted(names, key="archive".__eq__):
            _snapshot_path(
                os.path.join(src, name),
                os.path.join(dst, name),
                prev,
                partial_root,
                skipped,
                fail_on,
            )
        return
    if (
        fail_on and os.path.basename(src) == fail_on
    ):  # CCT_TEST_BACKUP_FAIL_ON: a mid-walk I/O error
        raise OSError(5, "Input/output error", src)
    privdirs.makedirs(os.path.dirname(dst))
    prev_file = None
    if prev:
        rel = os.path.relpath(dst, partial_root)
        cand = os.path.join(prev, rel)
        if os.path.isfile(cand):
            prev_file = cand
    # unchanged (same size + mtime_ns as the prev snapshot copy) -> hardlink
    try:
        if prev_file and _same(src, prev_file):
            os.link(prev_file, dst)  # same inode (BKP-01)
        else:
            shutil.copy2(src, dst)  # changed/new -> copy
    except FileNotFoundError:
        skipped.append(src)


def _same(a: str, b: str) -> bool:
    """True when two files share size and mtime_ns (unchanged heuristic).

    COR: whole-second mtime linked STALE bytes for a same-size edit inside the second of the last
    snapshot -- a status record re-stamped twice in one second is exactly that. copy2 preserves
    nanoseconds, so the previous snapshot's copy carries the source's full stamp.
    """
    try:
        sa, sb = os.stat(a), os.stat(b)
    except OSError:
        return False
    return sa.st_size == sb.st_size and sa.st_mtime_ns == sb.st_mtime_ns
