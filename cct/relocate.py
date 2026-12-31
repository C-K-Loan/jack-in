"""Repair mapping cwds and Claude project directories after an operator moves a tree.

Directory selection uses recorded cwds and conversation ids, never encoded-name prefixes.
All collisions are checked before the first kill or write. A shared directory is the unit
of relocation: no live writer may retain its old path while that directory moves.
"""

from __future__ import annotations

import contextlib
import filecmp
import json
import os
import sys
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from . import dbmappings, engines, lifecycle, mapping, transcripts
from .bus import stamp
from .errors import EXIT_FAILED, CctError, failed, usage
from .jsonio import append_jsonl, locked, read_json, write_json_atomic
from .lifecycle import _kill_and_wait, _resume_res
from .resolve import SpawnArgs

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from typing import TextIO

    from .config import Config
    from .resolve import World


@dataclass
class _Group:
    """Mappings sharing one original cwd, and the verified transcript directories."""

    cwd: str
    target: str
    members: dict[str, dict[str, Any]] = field(default_factory=dict)
    live: list[str] = field(default_factory=list)
    dirs: list[tuple[str, str]] = field(default_factory=list)


def _under(cwd: str, old: str) -> bool:
    return cwd == old or cwd.startswith(old + os.sep)


def _claude_uuids(g: _Group) -> list[str]:
    return [
        str(m.get("uuid") or "")
        for m in g.members.values()
        if (m.get("engine") or "claude") == "claude"
    ]


def _groups(cfg: Config, world: World, old: str, new: str) -> list[_Group]:
    records = {n: mapping.load(cfg, n) or {} for n in mapping.all_names(cfg)}
    groups: dict[str, _Group] = {}
    for name, m in records.items():
        cwd = str(m.get("cwd") or "")
        if not _under(cwd, old):
            continue
        g = groups.setdefault(cwd, _Group(cwd, new + cwd[len(old) :]))
        g.members[name] = m
        if lifecycle.has_writer(cfg, world, name, m):  # a kept engine has no pane, but writes
            g.live.append(name)
    for g in groups.values():
        # Encoding is lossy even WITHOUT prefix matching (foo_bar and foo.bar). Moving
        # such a shared store would strand the other cwd. Require an unambiguous plan.
        for name, m in records.items():
            cwd = str(m.get("cwd") or "")
            if cwd != g.cwd and transcripts.encode(cwd) == transcripts.encode(g.cwd):
                raise failed(f"cct relocate: ambiguous encoded cwd shared with '{name}': {cwd}")
        if not _claude_uuids(g):
            continue
        for root in transcripts.account_roots(cfg):
            src = os.path.join(root, transcripts.encode(g.cwd))
            dst = os.path.join(root, transcripts.encode(g.target))
            if src == dst or not os.path.lexists(src):
                continue
            g.dirs.append((src, dst))
    return list(groups.values())


def _files(src: str, dst: str) -> list[tuple[str, str, str]]:
    """Preflight a recursive merge; identical files may be deduplicated, never overwritten."""
    if os.path.islink(src) or os.path.islink(dst):
        raise failed(f"cct relocate: transcript symlink refused: {src} -> {dst}")
    if os.path.isdir(src):
        if os.path.exists(dst) and not os.path.isdir(dst):
            raise failed(f"cct relocate: directory/file collision: {src} -> {dst}")
        actions = [] if os.path.isdir(dst) else [("mkdir", src, dst)]
        for name in sorted(os.listdir(src)):
            actions.extend(_files(os.path.join(src, name), os.path.join(dst, name)))
        return actions
    if not os.path.exists(dst):
        return [("move-file", src, dst)]
    if not os.path.isfile(dst) or not filecmp.cmp(src, dst, shallow=False):
        raise failed(f"cct relocate: different-content collision: {src} -> {dst}")
    return [("deduplicate", src, dst)]


def _journal(cfg: Config, action: str, **fields: str) -> None:
    append_jsonl(
        os.path.join(cfg.cct_dir, "relocate.jsonl"), {"ts": stamp(), "action": action, **fields}
    )


def _recent_writers(src: str, stopped: set[str], recent_seconds: int) -> None:
    """Refuse recent top-level conversations except writers this operation stops."""
    cutoff = time.time() - recent_seconds
    recent = [
        entry.path
        for entry in sorted(os.scandir(src), key=lambda entry: entry.name)
        if entry.name.endswith(".jsonl")
        and entry.name[:-6] not in stopped
        and entry.stat().st_mtime >= cutoff
    ]
    if recent:
        raise failed(
            f"cct relocate: possible untracked live writer (modified within {recent_seconds}s): "
            + ", ".join(recent)
            + "; stop the writer and wait for the quiet window before retrying"
        )


def _writer_ids(cfg: Config, g: _Group) -> set[str]:
    """The stored and terminal ids of the mapped Claude writers being stopped."""
    uuids: set[str] = set()
    for name in g.live:
        m = g.members[name]
        if (m.get("engine") or "claude") == "claude":
            uuid = str(m["uuid"])
            uuids.update((uuid, transcripts.terminal_uuid(cfg, uuid)[0]))
    return uuids


def _journaled(cfg: Config) -> Iterator[dict[str, Any]]:
    """The rows of relocate.jsonl; a torn one (a crash, a full disk) is skipped."""
    path = os.path.join(cfg.cct_dir, "relocate.jsonl")
    with contextlib.suppress(FileNotFoundError), open(path, encoding="utf-8") as fh:
        for raw in fh:
            with contextlib.suppress(ValueError):
                yield json.loads(raw)


def _moved_before(cfg: Config, src: str, dst: str, uuids: list[str]) -> bool:
    """An interrupted merge of THIS pair already took a mapped conversation to `dst`.

    The journal must say so: a conversation that merely exists in `dst` proves nothing about `src`.
    """
    there = {
        (os.path.join(src, u + ".jsonl"), os.path.join(dst, u + ".jsonl"))
        for u in uuids
        if u and os.path.isfile(os.path.join(dst, u + ".jsonl"))
    }
    return bool(there) and any(
        row.get("action") in ("move-file", "deduplicate")
        and (row.get("src"), row.get("dst")) in there
        for row in _journaled(cfg)
    )


def _move(cfg: Config, src: str, dst: str, stopped: set[str], recent_seconds: int) -> None:
    _recent_writers(src, stopped, recent_seconds)
    actions = _files(src, dst)  # recheck AFTER stopping writers, before touching any file
    if not os.path.exists(dst):
        _journal(cfg, "rename-dir", src=src, dst=dst)
        os.rename(src, dst)
        return
    for action, source, target in actions:
        _journal(cfg, action, src=source, dst=target)
        if action == "mkdir":
            os.makedirs(target, exist_ok=True)
        elif action == "deduplicate":
            os.unlink(source)
        else:
            os.rename(source, target)
    for directory, _, _ in os.walk(src, topdown=False):
        _journal(cfg, "remove-empty-dir", src=directory)
        try:
            os.rmdir(directory)
        except OSError as e:
            raise failed(
                f"cct relocate: {directory} is not empty after the merge ({e.strerror or e}): "
                "something wrote there meanwhile; run the same command again"
            ) from e


def _check_attached(world: World, name: str) -> None:
    if world.tmux.is_attached(name):
        raise failed(f"cct relocate: '{name}' has an attached tmux client; detach it first")


def _check_live(cfg: Config, world: World, g: _Group) -> None:
    for name in g.live:
        _check_attached(world, name)
        m = g.members[name]
        if not world.has_live(name) and lifecycle.engine_alive(cfg, name, m):
            raise failed(
                f"cct relocate: '{name}' has no pane but its engine still runs and writes here; "
                f"stop it first (`cct kill {name}`)"
            )
        eng = engines.get(cfg, m.get("engine") or "claude")
        # supports_session_id means id AT SPAWN. Codex captures its id afterwards but
        # resumes it precisely; agy's --continue cannot select the recorded conversation.
        if not m.get("uuid") or not (eng.supports_session_id or eng.name == "codex"):
            raise failed(f"cct relocate: '{name}' cannot resume the same conversation safely")
        if lifecycle.self_session_name(cfg, world) == name:
            raise failed(
                f"cct relocate: cannot restart THIS session '{name}'; run from another shell"
            )


def _verify(cfg: Config, world: World, name: str, m: dict[str, Any]) -> None:
    eng = engines.get(cfg, m.get("engine") or "claude")
    deadline = time.monotonic() + cfg.ready_timeout
    while world.has_live(name):
        pane = world.tmux.capture_pane(name)
        if eng.ready_marker in pane:
            return
        if time.monotonic() >= deadline:
            break
        time.sleep(0.2)
    raise failed(
        f"cct relocate: '{name}' did not return ready; inspect with cct peek {name} --full"
    )


def _apply(
    cfg: Config, world: World, g: _Group, out: TextIO, recent_seconds: int = 120
) -> list[str]:
    for name in g.members:
        m = mapping.load(cfg, name) or {}
        if m.get("cwd") != g.cwd or lifecycle.has_writer(cfg, world, name, m) != (name in g.live):
            raise failed(
                f"cct relocate: '{name}' changed since planning; rerun to refresh the plan"
            )
    _check_live(cfg, world, g)  # attachment can change after the plan was printed
    # Validate the DESTINATION while every original writer is still alive. Preparation uses
    # the actual launch code and retains its argv; no mapping is rewritten until after stop.
    launches = {
        name: lifecycle.prepare_session(
            cfg,
            world,
            _resume_res(cfg, {**g.members[name], "cwd": g.target}, name),
            SpawnArgs(detach=True),
        )
        for name in g.live
    }
    if dbmappings.enabled(cfg):
        return _begin_db_move(cfg, world, g, out, recent_seconds)
    for name in g.live:
        _check_attached(world, name)  # the previous writer may have taken seconds to exit
        _journal(cfg, "kill", name=name)
        if not _kill_and_wait(world, name):
            raise failed(f"cct relocate: '{name}' still has a live writer; nothing moved")
    stopped = _writer_ids(cfg, g)
    _check_dirs(g, stopped, recent_seconds)  # check ALL roots after the final append
    for src, dst in g.dirs:
        _move(cfg, src, dst, stopped, recent_seconds)
    gone: list[str] = []
    for name in g.members:
        _journal(cfg, "mapping", name=name, src=g.cwd, dst=g.target)
        try:
            mapping.set_fields(cfg, name, cwd=g.target)
        except CctError as e:  # renamed or damaged; the folder has moved, so finish the others
            gone.append(name)
            _journal(cfg, "mapping-failed", name=name, error=str(e))
            print(f"FAILED {name}: {e}; the folder is now {g.target}", file=out)
            continue
        print(f"relocated {name}: {g.cwd} -> {g.target}", file=out)
    g.live = [n for n in g.live if n not in gone]
    return gone + _resume_group(cfg, world, g, out, launches)


def _resume_group(
    cfg: Config,
    world: World,
    g: _Group,
    out: TextIO,
    launches: dict[str, Callable[[], dict[str, Any]]],
    *,
    keep_live: bool = False,
) -> list[str]:
    failures: list[str] = []
    launched: dict[str, dict[str, Any]] = {}
    since = lifecycle.wall_clock()
    # Launch EVERY stopped member before waiting for any ready marker (#84).
    for name in g.live:
        m = mapping.load(cfg, name) or {}
        if keep_live and world.has_live(name):
            launched[name] = m
            continue
        _journal(cfg, "resume", name=name, uuid=str(m["uuid"]))
        try:
            after = launches[name]()
        except (CctError, OSError) as e:
            failures.append(name)
            _journal(cfg, "resume-failed", name=name, error=str(e))
            print(f"FAILED {name}: {e}; inspect with cct peek {name} --full", file=out)
        else:
            launched[name] = {**m, **(after or {})}  # the flags the launch itself recorded
            print(f"resumed {name}: {m['uuid']}", file=out)
    for name, m in launched.items():
        try:
            lifecycle.confirm_launch(cfg, world, name, m, since)
            _verify(cfg, world, name, m)
        except (CctError, OSError) as e:  # noqa: PERF203 -- every member needs its own verdict
            failures.append(name)
            _journal(cfg, "verify-failed", name=name, error=str(e))
            print(f"FAILED {name}: {e}; inspect with cct peek {name} --full", file=out)
        else:
            _journal(cfg, "verified", name=name, uuid=str(m["uuid"]))
            print(f"verified {name}: resumed {m['uuid']} (pane ready)", file=out)
    return failures


def _pending_path(cfg: Config) -> str:
    return os.path.join(cfg.cct_dir, "relocate-pending.json")


def _pending(cfg: Config) -> dict[str, Any] | None:
    path = _pending_path(cfg)
    pending = read_json(path)
    if isinstance(pending, dict) and _resumable(pending):
        return pending
    if os.path.lexists(path):
        raise failed(
            f"cct relocate: cannot read recovery state {path} (damaged, or not written by this "
            f"cct); look at it, then move it aside to relocate again"
        )
    return None


def _resumable(plan: dict[str, Any]) -> bool:
    """Has a recovery file every field `_continue_db_move` reads?"""
    op = plan.get("op")
    args = op.get("args") if isinstance(op, dict) else None
    return (
        isinstance(args, dict)
        and {"old", "new", "members"} <= args.keys()
        and {"live", "dirs", "recent_seconds"} <= plan.keys()
        and plan.get("phase") in ("moving", "committing", "resuming")
    )


def _begin_db_move(
    cfg: Config, world: World, g: _Group, out: TextIO, recent_seconds: int
) -> list[str]:
    if _pending(cfg) is not None:
        raise failed("cct relocate: an interrupted group needs recovery; repeat its command first")
    op = dbmappings.repoint_op(cfg, g.members, g.cwd, g.target)
    plan = {
        "op": op,
        "live": g.live,
        "dirs": g.dirs,
        "phase": "moving",
        "recent_seconds": recent_seconds,
    }
    write_json_atomic(_pending_path(cfg), plan)
    return _continue_db_move(cfg, world, plan, out)


def _pending_group(cfg: Config, plan: dict[str, Any], out: TextIO) -> _Group:
    """The claimed group as it is now. A member that changed stops the move while it is open.

    In phase "resuming" the directories are moved and the cwds committed: nothing is left to
    protect, so a member that went its own way since is named and skipped. Refusing there kept
    the pending file for good, and with it every later relocate.
    """
    args = plan["op"]["args"]
    cwd, target = args["old"], args["new"]
    group = _Group(cwd, target, live=plan["live"], dirs=plan["dirs"])
    allowed = {
        "moving": {cwd},
        "committing": {cwd, target},
        "resuming": {target},
    }[plan["phase"]]
    for claim in args["members"]:
        name = claim["name"]
        rec = mapping.load(cfg, name) or {}
        if (
            rec.get("cct_uuid") != claim["cct_uuid"]
            or rec.get("uuid") != claim["engine_uuid"]
            or rec.get("cwd") not in allowed
        ):
            if plan["phase"] == "resuming":
                print(f"SKIP {name}: changed since it was relocated; left as it is", file=out)
                continue
            raise failed(
                f"cct relocate: {name!r} changed identity, conversation or cwd; "
                f"recovery state kept at {_pending_path(cfg)}"
            )
        group.members[name] = rec
    group.live = [name for name in group.live if name in group.members]
    return group


def _move_pending(cfg: Config, world: World, group: _Group, *, recent_seconds: int) -> None:
    _check_live(cfg, world, group)
    for name, m in group.members.items():
        if lifecycle.has_writer(cfg, world, name, m) and name not in group.live:
            raise failed(f"cct relocate: dormant member {name!r} started during recovery")
    for name in group.live:
        if world.has_live(name):
            _check_attached(world, name)
            _journal(cfg, "kill", name=name)
            if not _kill_and_wait(world, name):
                raise failed(f"cct relocate: '{name}' still has a live writer; recovery state kept")
    stopped = _writer_ids(cfg, group)
    filecmp.clear_cache()
    for src, dst in group.dirs:
        if not any(
            u
            and (
                os.path.isfile(os.path.join(src, u + ".jsonl"))
                or os.path.isfile(os.path.join(dst, u + ".jsonl"))
            )
            for u in _claude_uuids(group)
        ):
            raise failed(f"cct relocate: no mapped uuid in {src} or {dst}; recovery state kept")
        if os.path.lexists(src):
            _files(src, dst)
            _recent_writers(src, stopped, recent_seconds)
    for src, dst in group.dirs:
        if os.path.lexists(src):
            _move(cfg, src, dst, stopped, recent_seconds)


def _continue_db_move(cfg: Config, world: World, plan: dict[str, Any], out: TextIO) -> list[str]:
    group = _pending_group(cfg, plan, out)
    if plan["phase"] == "moving":
        _move_pending(cfg, world, group, recent_seconds=plan["recent_seconds"])
        plan["phase"] = "committing"
        write_json_atomic(_pending_path(cfg), plan)
    if plan["phase"] == "committing":
        for name, m in group.members.items():
            if lifecycle.has_writer(cfg, world, name, m):
                raise failed(
                    f"cct relocate: {name!r} started before the cwd commit; stop it and retry"
                )
        try:
            dbmappings.send(cfg, plan["op"])
        except dbmappings.MappingRefusedError as e:
            # The savepoint rolled back. Keep the original claims, but let a retry
            # after the operator resolves the conflict receive a fresh verdict.
            plan["op"] = dbmappings.repoint_op(cfg, group.members, group.cwd, group.target)
            write_json_atomic(_pending_path(cfg), plan)
            raise failed(f"{e}; recovery state kept at {_pending_path(cfg)}") from None
        plan["phase"] = "resuming"
        write_json_atomic(_pending_path(cfg), plan)
        group = _pending_group(cfg, plan, out)
        for name in group.members:
            _journal(cfg, "mapping", name=name, src=group.cwd, dst=group.target)
            print(f"relocated {name}: {group.cwd} -> {group.target}", file=out)
    launches = {
        name: lifecycle.prepare_session(
            cfg,
            world,
            _resume_res(cfg, group.members[name], name),
            SpawnArgs(detach=True),
            committed=group.members[name],
        )
        for name in group.live
        if not world.has_live(name)
    }
    failures = _resume_group(cfg, world, group, out, launches, keep_live=True)
    if not failures:
        os.unlink(_pending_path(cfg))
    return failures


def _recover_db_move(
    cfg: Config, world: World, old: str, new: str, *, dry_run: bool, out: TextIO
) -> list[str] | None:
    if not os.path.lexists(_pending_path(cfg)):
        return None
    with locked(os.path.join(cfg.cct_dir, "relocate")):
        plan = _pending(cfg)
        if plan is None:
            return None  # another invocation completed recovery under this lock
        args = plan["op"]["args"]
        if not _under(args["old"], old) or new + args["old"][len(old) :] != args["new"]:
            raise failed(
                f"cct relocate: recover pending {args['old']!r} -> {args['new']!r} "
                "before another move"
            )
        print(
            f"cct relocate: pending group {args['old']} -> {args['new']} ({plan['phase']})",
            file=out,
        )
        if dry_run:
            return []
        return _continue_db_move(cfg, world, plan, out)


def _drop_foreign_dirs(cfg: Config, groups: list[_Group], out: TextIO) -> None:
    """Keep only the account roots that hold a mapped conversation of a group; refuse if none.

    A root with the same encoded directory and only unmapped conversations is somebody's own work
    in that cwd under another account: it stays where it is. One whose DESTINATION has a mapped
    conversation is the rest of an interrupted merge, not somebody else's: refused as before.
    """

    def mapped(folder: str, uuids: list[str]) -> bool:
        return any(u and os.path.isfile(os.path.join(folder, u + ".jsonl")) for u in uuids)

    for g in groups:
        uuids = _claude_uuids(g)
        ours = [
            (src, dst)
            for src, dst in g.dirs
            if mapped(src, uuids) or _moved_before(cfg, src, dst, uuids)
        ]
        for src, dst in g.dirs:
            if (src, dst) in ours:
                continue
            if not ours or mapped(dst, uuids):
                raise failed(f"cct relocate: no mapped uuid in {src}; refusing to move it")
            print(f"LEFT {src}: no mapped conversation in it", file=out)
        g.dirs[:] = ours


def _check_dirs(g: _Group, stopped: set[str], recent_seconds: int) -> None:
    filecmp.clear_cache()  # a live writer may have changed bytes since the initial preflight
    for src, dst in g.dirs:
        _files(src, dst)
        _recent_writers(src, stopped, recent_seconds)


def _print_plan(groups: list[_Group], restart_live: bool, out: TextIO) -> None:
    for g in groups:
        skipped = bool(g.live and not restart_live)
        for name in g.members:
            print(
                f"{'SKIP' if skipped else 'PLAN'} mapping {name}: {g.cwd} -> {g.target}", file=out
            )
        for src, dst in g.dirs:
            mode = "merge" if os.path.exists(dst) else "rename-dir"
            print(f"{'SKIP' if skipped else 'PLAN'} {mode}: {src} -> {dst}", file=out)
        for name in g.live:
            action = (
                "kill, move, rewrite, resume, verify" if restart_live else "skipped (live writer)"
            )
            print(f"LIVE {name}: {action}", file=out)


def _check_overlap(groups: list[_Group], selected: list[_Group]) -> None:
    sources = {src for g in groups for src, _ in g.dirs}
    for g in selected:
        for src, dst in g.dirs:
            if dst in sources:
                raise failed(
                    f"cct relocate: overlapping encoded directories: {src} -> {dst}; "
                    "destination is another source in this plan"
                )


def relocate(  # noqa: C901 — same validation and planning before every move
    cfg: Config,
    world: World,
    old: str,
    new: str,
    *,
    dry_run: bool = False,
    restart_live: bool = False,
    recent_seconds: int = 120,
    out: TextIO | None = None,
) -> int:
    """Plan and apply a cwd prefix swap without moving a directory under a live writer.

    The append-only relocate.jsonl is an intent journal: each line is written BEFORE its
    action, so an interrupted or failed operation remains auditable. A retry with the same
    paths repairs mappings after an interrupted move; completed runs are no-ops.
    """
    out = out or sys.stdout
    if recent_seconds <= 0:
        raise usage("cct relocate: --recent-seconds must be a positive integer")
    old, new = (os.path.abspath(os.path.expanduser(p)) for p in (old, new))
    if not os.path.isdir(new):
        raise usage(f"cct relocate: new directory does not exist: {new}")
    if os.path.lexists(old) and not os.path.islink(old):
        raise usage(f"cct relocate: old directory still exists; nothing was moved: {old}")
    if _under(new, old):
        raise usage(
            f"cct relocate: destination '{new}' is within old prefix '{old}'; nothing was moved"
        )
    if dbmappings.enabled(cfg):
        recovered = _recover_db_move(cfg, world, old, new, dry_run=dry_run, out=out)
        if recovered is not None and (recovered or dry_run):
            return EXIT_FAILED if recovered else 0
    groups = _groups(cfg, world, old, new)
    if not groups:
        print("cct relocate: no affected mappings (no-op)", file=out)
        return 0
    print(f"PLAN recent-writer quiet window: {recent_seconds}s", file=out)
    selected = [g for g in groups if restart_live or not g.live]
    _drop_foreign_dirs(cfg, selected, out)
    _print_plan(groups, restart_live, out)
    _check_overlap(groups, selected)
    for g in selected:
        if not os.path.isdir(g.target):
            raise failed(f"cct relocate: relocated cwd does not exist: {g.target}")
        _check_live(cfg, world, g)
        _check_dirs(g, _writer_ids(cfg, g), recent_seconds)
    if dry_run:
        print("cct relocate: dry-run; nothing changed", file=out)
        return 0
    failures: list[str] = []
    with locked(os.path.join(cfg.cct_dir, "relocate")):
        for g in groups:
            if g not in selected:
                _journal(cfg, "skip-live", cwd=g.cwd, names=",".join(g.live))
                continue
            failures.extend(_apply(cfg, world, g, out, recent_seconds))
    return EXIT_FAILED if failures else 0
