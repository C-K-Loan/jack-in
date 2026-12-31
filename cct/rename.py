"""rename-reconcile — the ONE code path that keeps all four identity surfaces in sync.

In sync: tmux session name, in-TUI title, mapping filename+tmux_name, registry
name+tmux (SPEC §9.6). Monitor's title-drift heal (MON-08) and the future
`cct rename` subcommand (NAM) both call this — never a second copy.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import sys
from typing import TYPE_CHECKING, Any

from . import mapping as mapping_mod
from . import orgs, registry, transcripts
from .errors import EXIT_BLOCKED, EXIT_FAILED, CctError, failed
from .jsonio import locked, read_json, write_json_atomic

if TYPE_CHECKING:
    import typing
    from collections.abc import Callable

    from .config import Config
    from .engines import Engine
    from .resolve import World

__all__ = ["move_paneless", "rename_fleet", "rename_session", "set_title"]


def _rewrite_registries(cfg: Config, edit: Callable[[dict[str, Any]], bool]) -> None:
    """Apply `edit` to every agent row in EVERY registry on the host, each under its own lock.

    `registry.all_paths`, not `os.listdir(cfg.agent_root)`: the depth-1 listing is what the root
    lock broke everywhere else, and it was still here in three copies. After the reorg it sees
    ORG FOLDERS where it expects projects, so it reached 60 registry inodes of 103 and left 73
    agents' rows untouched in the other 43 -- `cct rename` renamed a session in some registries
    and not others, and `_fleet_members` under-reported the same set so `cct fleet rename` missed
    them too (reviewer F3, measured on the live tree). One function now, because three copies of
    one scan is how two of them stayed wrong after the third was fixed.
    """
    for path in registry.all_paths(cfg):
        with locked(path):  # RMW: registry.upsert holds this lock; a rename must too
            d = read_json(path)
            if not isinstance(d, dict):
                continue
            changed = False
            for v in registry.rows(d, path).values():
                if edit(v):
                    changed = True
            if changed:
                write_json_atomic(path, d, indent=2)


def _sync_registries(cfg: Config, old: str, new: str) -> None:
    def edit(v: dict[str, Any]) -> bool:
        if v.get("name") != old:
            return False
        v["name"] = new
        v["tmux"] = new
        return True

    _rewrite_registries(cfg, edit)


def rename_session(
    cfg: Config, world: World, old: str, new: str, *, send_tui: bool = True, dry_run: bool = False
) -> int:
    """Reconcile OLD -> NEW on every identity surface; refuses collisions (NAM-02 / MON-09).

    A SELF-rename reconciles tmux, mapping and registry but never injects the in-TUI
    /rename into its own input (NAM-05); that title follows the next manual /rename.
    """
    if new == old:
        return 0
    from . import names as _names

    _names.validate_spawn_name(new, what="new name", test_mode=cfg.test_mode)  # RES-23+27
    from . import headless

    # CALLS (r1 finding 2): a rename must never move or take a kind=call identity. Moving one
    # orphans its inbox (headless/<old>.jsonl stays behind, the new name reads a fresh store,
    # the seq cursor resets) and frees the name for a hosted session or a fresh registration
    # to claim — every fleet reply to the call master would then land with the impostor.
    headless.refuse_verb(
        cfg,
        old,
        "rename",
        "a pane-less identity keeps its name: its inbox and every fleet reply live under it "
        "(the human archives and re-registers it instead)",
    )
    headless.refuse_moved_name(cfg, new)
    if headless.is_headless_name(cfg, new):
        raise CctError(
            f"cct rename: '{new}' is a registered pane-less identity (kind {headless.KIND}) — "
            f"nothing may take its name",
            EXIT_BLOCKED,
        )
    from . import dbmappings

    db_mapping = dbmappings.enabled(cfg)
    live = world.has_live(old)
    recovery = False
    if db_mapping and mapping_mod.load(cfg, old) is None:
        committed = mapping_mod.load(cfg, new)
        recovery = bool(committed and committed.get("former_name") == old)
    mapping_mod.refuse_archived(cfg, old)  # before the pane moves; the DB store says None (X40)
    # renaming a nonexistent session refuses, never a silent no-op (UX-01/05)
    if not live and not recovery and not mapping_mod.exists(cfg, old):
        raise failed(f"cct rename: no live session or mapping '{old}' (cct ls)")
    if world.has_live(new) and (live or not recovery):
        raise failed(f"cct rename: '{new}' is already a live tmux session — refusing")
    if not recovery and mapping_mod.exists(cfg, new):
        raise failed(f"cct rename: a mapping for '{new}' already exists — refusing")
    if dry_run:
        # DRYRUN: every refusal above ran; now say what WOULD change and change nothing.
        where = "live tmux session, mapping and registries" if live else "mapping and registries"
        print(f"cct rename: would rename '{old}' -> '{new}' ({where})")
        return 0

    from . import membership
    from .lifecycle import self_session_name

    fleet = str((mapping_mod.load(cfg, old) or {}).get("fleet") or "")
    membership.check_agent(cfg, "cct rename", old, fleet, fleet, new)
    is_self = old == self_session_name(cfg, world)
    if is_self:
        send_tui = False  # never /rename into your own input

    if not recovery:
        # Nobody holds `new` (refused above), so a store under it is an earlier holder's chats.
        # BEFORE the rename commits: a failed move refuses it. A recovery did this already, and
        # the store it finds there is the agent's own.
        from . import opencodeid

        opencodeid.leftover_aside(cfg, new)
    m = _rename_store_and_pane(cfg, world, old, new, live=live, db_mapping=db_mapping)

    _sync_registries(cfg, old, new)
    # #50-B D3: satellites track the rename
    _sweep_satellites(cfg, old, new, str((m or {}).get("uuid") or ""))
    _clear_rename_receipt(cfg, old, new, db_mapping=db_mapping)

    # in-TUI title, VERIFIED (RNI-01); a drift heal passes send_tui=False (title already new)
    if send_tui and live:
        # A PENDING BRIEF CHANGES WHO INJECTS (BRF-RACE, measured 2026-10-12). `pending_brief` has
        # exactly ONE caller in the product — the rename-when-ready titler — so a brief the sweep
        # just moved under the new name has no other delivery pass: the titler launched at spawn is
        # addressed by the OLD name and its own NAM-RACE guard makes it return WITHOUT delivering.
        # The brief then sits on disk forever, which is the state nam_10 used to assert as correct.
        # And when the two DO overlap, they overlap in the PANE: measured under load, the brief and
        # this rename's /rename line arrived as ONE submitted line ('todo/rename <new>'), so the
        # brief was garbled AND the rename was consumed as message text. Both writers hold the
        # global injection throttle, so that merge is the remnant class (#37) — a keystroke that
        # did not take leaves text in the input for the next writer to append to.
        # Handing the pane to ONE process that does the title and THEN the brief, in order, under
        # one throttle, removes the overlap by construction rather than by timing; it is the same
        # mechanism branch.py already uses for a fresh clone.
        from .lifecycle import pending_brief

        if pending_brief(cfg, m, new):
            _defer_rename(cfg, new)
        else:
            set_title(
                cfg,
                world,
                new,
                (m or {}).get("engine") or "claude",
                uuid=str((m or {}).get("uuid") or ""),
                verify=True,
                former=old,
            )
    return 0


def move_paneless(cfg: Config, old: str, new: str, *, fleet: str) -> dict[str, Any]:
    """Move the kind=call identity OLD to the name NEW and into FLEET; nothing is deleted.

    `rename_session` refuses a pane-less identity (its inbox lives under its name), so this is
    the one place that moves one, with the inbox: mapping, roster row, the inbox under
    headless/ and the name-keyed satellites follow, and the conversation record is the same
    one under the new name. The CALLER holds the human gate and has checked that NEW is free.
    Every step can be run again: a run that stopped half way is finished by the next one, and
    the old roster row, which goes last, is what tells that one is unfinished.
    """
    from . import headless, membership

    prior = mapping_mod.load(cfg, old)
    now = prior or mapping_mod.load(cfg, new) or {}  # a run that stopped half way is judged too
    membership.check_agent(
        cfg, "cct calls adopt", old if prior else new, str(now.get("fleet") or ""), fleet, new
    )
    if prior is not None:
        mapping_mod.rename_mapping(cfg, old, new)
    m = mapping_mod.load(cfg, new) or {}
    if m.get("fleet") != fleet:
        m = mapping_mod.set_fields(cfg, new, fleet=fleet, journal_op="fleet")
    src, dst = headless._path(cfg, old), headless._path(cfg, new)  # noqa: SLF001 -- its inbox
    for suffix in ("", ".lock", ".cursor"):
        if note := _move_satellite(src + suffix, dst + suffix):
            print(f"cct calls: not moved: {note}", file=sys.stderr)
    _sweep_satellites(cfg, old, new)

    def edit(v: dict[str, Any]) -> bool:
        if v.get("name") != old:
            return False
        v.update(name=new, tmux=new, fleet=fleet)  # in one write: no row is left half moved
        return True

    _rewrite_registries(cfg, edit)  # last: the old roster row is what says a move is unfinished
    headless.enroll(cfg, new, m)
    return m


def _rename_store_and_pane(
    cfg: Config, world: World, old: str, new: str, *, live: bool, db_mapping: bool
) -> dict[str, Any] | None:
    if db_mapping:
        return _db_rename_pane(cfg, world, old, new, live=live)
    if live:
        _rename_pane(world, old, new, committed=False)
    return mapping_mod.rename_mapping(cfg, old, new)


def _rename_receipt_path(cfg: Config, old: str, new: str) -> str:
    key = hashlib.sha256(f"{old}\0{new}".encode()).hexdigest()
    return os.path.join(cfg.db_dir, "mapping-renames", f"{key}.json")


def _clear_rename_receipt(cfg: Config, old: str, new: str, *, db_mapping: bool) -> None:
    if db_mapping:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(_rename_receipt_path(cfg, old, new))


def _pane_binding(world: World, name: str) -> str:
    return world.tmux.display(name, "#{session_id}:#{pane_id}:#{pane_pid}")


def _db_rename_pane(
    cfg: Config, world: World, old: str, new: str, *, live: bool
) -> dict[str, Any] | None:
    prior = mapping_mod.load(cfg, old)
    mark_path = _rename_receipt_path(cfg, old, new)
    pending = read_json(mark_path)
    if live and prior:
        binding = _pane_binding(world, old)
        if not binding:
            raise failed(f"cct rename: '{old}' vanished before the mapping could commit")
        pending = {"cct_uuid": prior["cct_uuid"], "pane": binding}
        write_json_atomic(mark_path, pending)
    m = mapping_mod.rename_mapping(cfg, old, new)
    if live:
        if m is None:
            raise failed(f"cct rename: '{old}' has no DB mapping")
        if pending != {"cct_uuid": m["cct_uuid"], "pane": _pane_binding(world, old)}:
            raise failed(f"cct rename: cannot verify the original pane for '{old}'")
        _rename_pane(world, old, new, committed=True)
    elif (
        pending and m and pending == {"cct_uuid": m["cct_uuid"], "pane": _pane_binding(world, new)}
    ):
        # The pane already moved before the caller finished its local updates.
        world.tmux.set_session_env(new, "CCT_SEND_ORIGIN", new)
    return m


def _rename_pane(world: World, old: str, new: str, *, committed: bool) -> None:
    if not world.tmux.rename_session(old, new):
        if committed:
            raise failed(
                f"cct rename: mapping committed, but tmux could not rename {old!r}; "
                f"retry `cct rename {old} {new}`"
            )
        raise failed(f"cct rename: tmux could not rename {old!r} to {new!r}; nothing was changed")
    # Descendants that cannot resolve a pane still attribute sends to this session.
    world.tmux.set_session_env(new, "CCT_SEND_ORIGIN", new)


def _pane_takes_keys(world: World, eng: Engine, name: str) -> bool:
    """True iff the pane can take a /rename RIGHT NOW; False defers it to the titler.

    Allowlist of ONE state, idle. The inject is text plus Enter, and on a BLOCKED pane that
    Enter confirms the dialog's selected row (the resume picker's lossy default; its
    selection glyph IS the ready marker), on an INPUT_BUSY pane it submits a human's draft.

    TWO CALLERS, AND THE SECOND IS IN ANOTHER MODULE: `rename_session` here, and the SPAWN
    TITLER at lifecycle.py's `rename_when_ready`, which imports this helper LOCALLY to break
    the rename<->lifecycle import cycle (TIL). A grep of rename.py alone does not show that
    caller, so a change to this predicate's meaning lands on every SPAWN as well as on every
    rename - reviewer's live-tree note on fca7393, recorded at the definition because that is
    where the next reader looks.
    """
    from . import engines

    pane = world.tmux.capture_pane(name)
    if eng.ready_marker not in pane:
        return False
    tail = "\n".join([ln for ln in pane.splitlines() if ln.strip()][-6:])
    # The CURSOR decides painted-hint vs typed text (#15). Without it a fresh claude's own
    # `Try "refactor <filepath>"` placeholder reads as a draft -> input_busy forever (a
    # settings warning banner above the prompt made the titler give up, brief undelivered).
    empty: bool | None
    try:
        from .messaging import _input_empty  # local: messaging imports rename

        empty = _input_empty(world.tmux, name, eng.name)
    except (AttributeError, OSError, TypeError):  # a tmux double / unreadable pane: text reading
        empty = None
    state = engines.classify(eng.name, tail, input_empty=empty)
    # the whole screen, not the six rows: a tall question is not idle (sweep B2)
    return engines.on_screen(eng.name, pane, state, empty) == "idle"


def _inject_title(cfg: Config, world: World, name: str, line: str) -> None:
    """Type the engine's in-TUI rename line, under the GLOBAL injection lock."""
    from .throttle import throttle
    from .tmuxctl import await_typed

    with throttle(cfg, target=name):
        world.tmux.send_literal(name, line)
        await_typed(world.tmux, name, line)  # was a fixed 0.3 s UNDER the lock
        world.tmux.send_enter(name)


def _title_landed(cfg: Config, uuid: str, want: str, deadline: float) -> bool:
    """Poll the TRANSCRIPT, not the pane, until its newest customTitle reads `want` (RNI-01)."""
    import time

    while True:
        jf = transcripts.find_transcript(cfg, uuid)
        if jf and transcripts.scan_transcript(jf)[0] == want:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.3)


def set_title(
    cfg: Config,
    world: World,
    name: str,
    eng_name: str,
    *,
    uuid: str = "",
    verify: bool = False,
    former: str = "",
) -> None:
    """Make the in-TUI title read `name`: the ONE injector (RNI-01/02).

    With `verify`, the transcript is polled (cfg.rename_verify_timeout) for a customTitle
    equal to `name`; one retry, onto a pane re-checked idle; still unverified is a LOUD
    rc 3 (the other surfaces are renamed, the session keeps announcing `former`). A pane
    that cannot take keys defers to the rename-when-ready titler and counts as success.
    No uuid means nothing to read back, so the inject is fire-and-forget.
    """
    from . import engines

    eng = engines.ENGINES.get(eng_name)
    if not eng or not eng.set_title_line:
        return  # engine has no in-TUI rename: the tmux name IS the handle
    line = eng.set_title_line.format(name=name)
    if not _pane_takes_keys(world, eng, name):
        _defer_rename(cfg, name)
        return
    _inject_title(cfg, world, name, line)
    if not verify or not uuid:
        return
    import time

    if _title_landed(cfg, uuid, name, time.monotonic() + cfg.rename_verify_timeout):
        return
    if _pane_takes_keys(world, eng, name):  # ONE retry, verified-idle only
        _inject_title(cfg, world, name, line)
        if _title_landed(cfg, uuid, name, time.monotonic() + cfg.rename_verify_timeout):
            return
    raise failed(
        f"cct rename: tmux/mapping/registry are now '{name}', but the in-TUI title "
        f"did NOT land — no customTitle record for '{name}' after 2 attempts "
        f"({cfg.rename_verify_timeout:g}s each). The session still ANNOUNCES itself as "
        f"'{former or name}'. The mapping is authoritative and the drift healer will "
        f"re-issue /rename rather than revert it (RNI-02), but until the title lands "
        f"this session is mislabelled everywhere it introduces itself. "
        f"Fix: attach (cct {name}) and type '/rename {name}' by hand."
    )


def _move_satellite(src: str, dst: str) -> str | None:
    """Move one satellite: None when moved or absent, else a note saying why src stayed.

    A declined move (dst exists, never clobbered) and a failed move both leave src under a
    name nothing will look under again, so both return a note; only a true no-op is silent.
    """
    if not os.path.exists(src):
        return None  # nothing of ours under the old name — the only true no-op
    if os.path.exists(dst):
        return f"{src} -> {dst} (destination already exists; left in place, NOT clobbered)"
    try:
        os.replace(src, dst)
    except OSError as e:
        return f"{src} -> {dst} ({e})"
    return None


def _sweep_satellites(cfg: Config, old: str, new: str, uuid: str = "") -> None:
    """Rename the NAME-KEYED satellites (#50-B D3): best-effort, never fails the rename.

    MOVED: heartbeat row, pending brief (legacy-only: briefs are identity-keyed now), the
    opencode-xdg dir, the on-wake inbox. DELETED (rebuilt by the next monitor pass):
    .cnt/.last/.title/.login observations. The old mapping's `.lock` is LEFT in place.
    Do not add satellites; a file a rename must chase is the hazard.

    THE INBOX IS THE SATELLITE THIS WARNING WAS ABOUT, and it was added anyway (INB, 2026-10-19)
    because the store is meant to be `cat`-able by a human under the agent's own name. Measured
    before it was listed here (reviewer, f1ff866): `cct rename old new` returned 0 and left
    inbox/old.jsonl behind, so the renamed agent drained nothing and the NEXT occupant of a
    recycled name would drain a stranger's mail on its first wake -- and `backup` snapshotted
    the orphan, so a restore preserved it. Listing it here buys `_move_satellite`'s
    destination-exists DECLINE, which refuses to merge two agents' mail loudly instead of
    concatenating it silently. The identity-keyed alternative (what briefs did under #50-B) has
    nothing to chase, and is the right answer if this store ever stops needing a readable name.
    """
    import contextlib

    moves = [
        (os.path.join(cfg.hb_dir, old + ".json"), os.path.join(cfg.hb_dir, new + ".json")),
        (
            os.path.join(cfg.cct_dir, "briefs", old + ".txt"),
            os.path.join(cfg.cct_dir, "briefs", new + ".txt"),
        ),
        (
            os.path.join(cfg.cct_dir, "opencode-xdg", old),
            os.path.join(cfg.cct_dir, "opencode-xdg", new),
        ),
        (
            os.path.join(cfg.inbox_dir, old + ".jsonl"),
            os.path.join(cfg.inbox_dir, new + ".jsonl"),
        ),
        (
            # #99: the in-flight send journal is name-keyed for the same reason the inbox is
            # (`cct outbox --name <n>` is read by a human); a stranded row must follow the name.
            os.path.join(cfg.outbox_dir, old + ".jsonl"),
            os.path.join(cfg.outbox_dir, new + ".jsonl"),
        ),
    ]
    from . import exitwrap, status, ttl

    exitwrap.renamed(cfg.cct_dir, old, new)  # the engine's exit is recorded under the new name
    stranded = [note for src, dst in moves if (note := _move_satellite(src, dst))]
    # W1: the TTL record follows the identity; left behind, its agent would outlive its budget
    # until the sweep looks the identity up.
    try:
        ttl.renamed(cfg, old, new)
    except (OSError, CctError) as e:
        stranded.append(f"{ttl.record_path(cfg, old)} -> {ttl.record_path(cfg, new)} ({e})")
    try:
        status.renamed(cfg, old, new, uuid)
    except OSError as e:
        stranded.append(f"the status record of {old} ({e})")
    if stranded:
        # NON-FATAL, per the contract above — but NEVER SILENT.
        for line in stranded:
            print(f"cct rename: satellite NOT moved: {line}", file=sys.stderr)
        print(
            f"cct rename: {len(stranded)} satellite file(s) still under the OLD name "
            f"'{old}' — the rename SUCCEEDED, but move them by hand or they are orphaned",
            file=sys.stderr,
        )
    for ext in ("cnt", "last", "title", "login"):
        with contextlib.suppress(OSError):
            os.unlink(os.path.join(cfg.mon_dir, f"{old}.{ext}"))
    # The old mapping's `.lock` is deliberately LEFT: unlinking a flock file lets a waiter holding
    # the old inode and a new locker creating a fresh file both "hold" the lock (review B13).


def _defer_rename(cfg: Config, name: str) -> None:

    from .lifecycle import _spawn_detached, helper_argv

    _spawn_detached(
        [
            *helper_argv(),
            "_rename-when-ready",
            "--cct-dir",
            cfg.cct_dir,
            # NAM-08 fix: <name> BEFORE --force, matching the two correct call sites
            # (lifecycle.py create_session, branch.py). cli strips `--cct-dir <val>`,
            # so the dispatcher reads argv[1] as the name — a trailing flag there made
            # it target a session literally named '--force' (silent no-op).
            name,
            "--force",
        ],
        cfg.child_env(),
    )


def _fleet_members(cfg: Config, fleet: str) -> list[str]:
    """Names carrying this fleet, across registries + mappings (dedup)."""
    names = []
    for reg in registry.all_paths(cfg):  # BOTH depths (F3): a depth-1 listing missed 43 of 103
        d = registry.load_path(reg)
        if not d:
            continue
        for v in registry.rows(d, reg).values():
            if v.get("fleet") == fleet and v.get("name"):
                names.append(v["name"])  # noqa: PERF401 — guarded, readability over list.extend
    listing = mapping_mod.load_all_listing(cfg)  # ONE query, not one SQLite open per name
    for n in listing:  # its keys are the active names: no second read of the table
        if (listing.get(n) or {}).get("fleet") == fleet:
            names.append(n)  # noqa: PERF401 — guarded, readability over list.extend
    return sorted(set(names))


def _retag_fleet(
    cfg: Config, old_fleet: str, new_fleet: str, *, out: typing.TextIO | None = None
) -> list[str]:
    """Give every member the new fleet; each one that could not be written is named and returned."""
    from . import headless

    # CALLS r2 finding 1: a kind=call identity never follows a fleet rename — its mapping
    # AND its roster row keep the old fleet (they must not diverge), so the registered
    # reply target of the OLD fleet stays exactly where the fleet's members send to it.
    listing = mapping_mod.load_all_listing(cfg)  # read once; set_fields only touches its own row
    paneless = {n for n, mm in listing.items() if headless.is_headless(mm)}

    def edit(v: dict[str, Any]) -> bool:
        if v.get("fleet") != old_fleet or v.get("name") in paneless:
            return False
        v["fleet"] = new_fleet
        return True

    _rewrite_registries(cfg, edit)
    # The names are read AGAIN here on purpose: a member archived or renamed while the registries
    # were being rewritten must be skipped, not retagged from the listing read before them.
    kept: list[str] = []
    for n in mapping_mod.all_names(cfg):
        m = listing.get(n)
        if m and m.get("fleet") == old_fleet and n not in paneless:
            try:
                mapping_mod.set_fields(cfg, n, fleet=new_fleet)
            except CctError as e:  # damaged, or renamed since the listing was read
                if not mapping_mod.refused_alone(cfg, e):
                    raise
                kept.append(n)
                print(f"  FAILED {n}: keeps fleet '{old_fleet}': {e}", file=out or sys.stderr)
    return kept


def _new_name(name: str, old_fleet: str, new_fleet: str) -> str:
    """The name a member gets when its fleet is renamed (its own when it has no fleet prefix)."""
    if name == old_fleet:
        return new_fleet
    head = old_fleet + "-"
    return f"{new_fleet}-{name[len(head) :]}" if name.startswith(head) else name


def rename_fleet(  # noqa: C901, PLR0912, PLR0915 — one member loop, shared with the dry run
    cfg: Config,
    world: World,
    old_fleet: str,
    new_fleet: str,
    *,
    out: typing.TextIO | None = None,
    dry_run: bool = False,
) -> int:
    """Rename members old-*->new-* and retag the fleet everywhere.

    SELF is handled specially (NAM-05): no /rename injected into its own input.
    """
    out = sys.stderr if out is None else out
    from .lifecycle import self_session_name

    members = _fleet_members(cfg, old_fleet)
    if not members:
        raise failed(f"cct rename-fleet: no agents tagged fleet='{old_fleet}'")
    from . import backupflag, fleetcarry, headless, membership, sandbox

    names = {on: _new_name(on, old_fleet, new_fleet) for on in members}
    backupflag.refuse_undecided(cfg, old_fleet)  # before the settings rows are carried
    if not dry_run:
        membership.check_rename_fleet(cfg, old_fleet, new_fleet, names, fleetcarry.enabled(cfg))
    self_nm = self_session_name(cfg, world)
    print(f"cct rename-fleet: {old_fleet} -> {new_fleet} ({len(members)} member(s))", file=out)
    joins = len(_fleet_members(cfg, new_fleet))
    joined = fleetcarry.protect(cfg, old_fleet, new_fleet, names, joins, out, dry_run=dry_run)
    renamed: dict[str, str] = {}
    # before any agent carries the new name
    sandbox.carry(cfg, old_fleet, new_fleet, out, dry_run=dry_run)
    backupflag.note_rename(cfg, old_fleet, new_fleet, dry_run=dry_run)
    failures: list[str] = []
    stranded: list[str] = []  # mapping renamed, pane still under the old name
    for on in members:
        if headless.is_headless_name(cfg, on):
            # CALLS r3 finding 5: never renamed, never retagged — say so, so the summary
            # does not read as if the member moved with the fleet
            print(
                f"  kept {on} (pane-less; fleet fixed at registration — "
                f"archive and re-register to move it)",
                file=out,
            )
            continue
        nn = _new_name(on, old_fleet, new_fleet)
        if on != old_fleet and not on.startswith(old_fleet + "-"):
            print(f"  {on} — no '{old_fleet}' prefix; fleet-retag only", file=out)
            continue
        if nn == on:
            continue
        if dry_run:  # the same refusals as the real rename, per member, writing nothing
            try:
                rename_session(cfg, world, on, nn, dry_run=True)
            except CctError as e:
                print(f"  would FAIL: {on} -> {nn}: {e}", file=out)
            continue
        had_map, had_live = mapping_mod.exists(cfg, on), world.has_live(on)
        try:
            # ONE path: rename_session detects self and skips the /rename inject
            rename_session(cfg, world, on, nn)
            renamed[on] = nn
            tag = " (self: in-TUI title updates on your next /rename)" if on == self_nm else ""
            print(f"  renamed {on} -> {nn}{tag}", file=out)
        except Exception as e:  # noqa: BLE001
            # it may have raised after the rename (the title step): what is there decides
            moved = (
                not mapping_mod.exists(cfg, on) and mapping_mod.exists(cfg, nn)
                if had_map
                else had_live and not world.has_live(on) and world.has_live(nn)
            )
            if moved:
                renamed[on] = nn
                print(f"  renamed {on} -> {nn}, WARN: then failed: {e}", file=out)
                if had_live and not world.has_live(nn):
                    stranded.append(on)
            else:
                print(f"  WARN: rename failed for {on}: {e}", file=out)
                failures.append(on)
        now = nn if world.has_live(nn) and on in renamed else on
        if world.has_live(now):
            world.tmux.set_option(now, "@fleet", new_fleet)
            world.tmux.set_option(now, "@org", orgs.pill_org(cfg, new_fleet))
    if dry_run:
        print("  dry run: nothing renamed, retagged or carried over", file=out)
        return 0
    kept = _retag_fleet(cfg, old_fleet, new_fleet, out=out)
    fleetcarry.carry(cfg, world, old_fleet, new_fleet, renamed, out, joined=joined)
    for who, what in ((failures, "NOT renamed"), (stranded, "left with the OLD pane name")):
        if who:
            print(
                f"cct rename-fleet: {len(who)} member(s) {what} (fleet retagged): "
                + ", ".join(who),
                file=out,
            )
    if kept:
        print(f"cct rename-fleet: NOT retagged: {', '.join(kept)} (see FAILED above)", file=out)
    if failures or stranded or kept:
        return EXIT_FAILED
    print(f"cct rename-fleet: done. roster: cct who {new_fleet}", file=out)
    return 0
