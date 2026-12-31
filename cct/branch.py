"""cct branch — fork a live session into an advisor branch (BR).

The fork gets the parent's WHOLE transcript, copied and re-keyed to its own id
(`_full_history_clone`), so the parent's file is never written to. Where no copy is made
(`--cwd` elsewhere, CCT_FORK_FULL_HISTORY=off, an unreadable parent) claude's
`--fork-session` is the fallback: it carries the context back to the parent's LAST
COMPACTION BOUNDARY only, never the whole history. The fork prints that boundary, so the
operator learns it at fork time rather than weeks later. Name: <parent>-branch-<topic>.

A fork is launched inside every limit its parent has (container, sandbox, model, tools,
launch command, TTL) or it is refused, and a refused one leaves nothing behind.

#50-B D4 (#35 root-cause fix): the branch is a NEW identity — fresh cct_uuid
(minted by the store layer at upsert), engine_uuid PRE-MINTED via --session-id
at the fork spawn (B0-verified: `claude --resume <p> --fork-session
--session-id <new>` pins the forked conversation's id, parent byte-stable).
Empty-engine_uuid branches are impossible-by-construction for session-id
engines, and an engine WITHOUT per-conversation ids refuses loudly (a fork
needs one). Parent linkage: legacy `parent` field stays the NAME (frozen
mirror shape) + additive `parent_cct_uuid` carries the rename-proof id.
"""

from __future__ import annotations

import contextlib
import os
import sys
import time
import uuid as uuid_mod
from typing import TYPE_CHECKING, NamedTuple

from . import engineargs, engines, hooks, names, orgs, transcripts, ttl
from . import mapping as mapping_mod
from .errors import CctError, failed, usage
from .lifecycle import _usable_cwd, confirm_launch, self_session_name, wall_clock

if TYPE_CHECKING:
    from typing import Any, TextIO

    from .config import Config
    from .engines import Engine
    from .resolve import World

__all__ = ["branch"]


def _branch_cwd(
    cfg: Config, m: dict[str, object], cwd: str, parent: str = "", allow_topdir: bool = False
) -> str:
    """Where the fork runs: --cwd if given, else the parent's cwd (BRI-02).

    An explicit --cwd is validated the way `cct --cwd` is (absolute + real, else
    a usage error): a typo must refuse, never silently reparent. The INHERITED
    parent cwd is best-effort by contract — a parent whose dir has since been
    deleted still branches.

    ROOT LOCK (2026-11-09): "it just lands at the agent root" is no longer an outcome a fork can
    live with, because the root is chmod a-w. `cct branch` is the THIRD launch path and the
    second that never calls `create_session`, so the answer goes through the same gate: the org
    folder of the parent's fleet, else a writable root as before, else a refusal. The gate runs
    on the explicit --cwd too, so `--cwd ~/Agent` behaves exactly as a spawn into it does
    rather than two commands disagreeing about the same directory.

    This value is not only launched in -- it is written into the fork's cloned transcript as its
    recorded cwd -- so an ungated answer here would seed the next resume with it as well.
    """
    if cwd:
        if not os.path.isabs(cwd):
            raise usage(f"cct branch: --cwd must be an absolute path (got '{cwd}')")
        if not os.path.isdir(cwd):
            raise usage(f"cct branch: --cwd '{cwd}' does not exist — create it or fix the path")
        if not allow_topdir and (why := orgs.topdir_refusal(cfg, cwd)):
            raise usage(why)
    bcwd = cwd or str(m.get("cwd") or "")
    # `parent`, because the cwd being gated is the PARENT's record: that is the one a repoint
    # has to fix, and a fork named in the refusal would not exist yet to repoint.
    return _usable_cwd(
        cfg, bcwd, str(m.get("fleet") or ""), str(m.get("project") or ""), name=parent
    )


def _branch_name(
    cfg: Config, world: World, parent: str, topic: str, as_name: str, *, force_new: bool
) -> str:
    """The fork's name, validated and guarded BEFORE anything is forked (BRANCH-AS).

    --as names the clone AT BIRTH instead of minting <parent>-branch-<topic> and
    renaming afterwards. No rename step means the entire rename/title-drift race
    class (RNI) cannot start for a clone: tmux, the mapping and the in-TUI title
    are the FINAL name from t0, so there is never a window where the three
    disagree — which is the incident this flag retires, not merely a shortcut.

    An --as name goes through the SPAWN validator, not the plain one: it is a
    session name an OPERATOR chose, so it earns the reserved-name refusal
    (RES-27) and the near-miss / former-name guards that every other minting
    path applies — an operator-chosen fork name is exactly as capable of being a
    typo, or of being a name a rename moved a live conversation away from, as
    one typed at the prompt. The 64-char cap lands on the FINAL name, the one
    that has to fit tmux and the mapping filename.

    The DERIVED name keeps its existing plain validation and collision check
    (architect ruling, scope): it is not operator input, it is a deterministic
    function of a live parent and a validated topic.
    """
    if as_name:
        bname = names.slug(as_name)
        names.validate_spawn_name(bname, what="branch name (--as)", test_mode=cfg.test_mode)
    else:
        bname = f"{parent}-branch-{topic}"
        names.validate_name(bname, what="branch name")
    if world.has_live(bname) or mapping_mod.exists(cfg, bname):
        raise failed(f"cct branch: '{bname}' already exists — attach: cct {bname}")
    if as_name:
        from .resolve import SpawnArgs, guard_new_name

        guard_new_name(cfg, world, bname, SpawnArgs(force_new=force_new))
    return bname


def _context_note(cfg: Config, puuid: str) -> str:
    """What the fork actually inherits, in words, for the fork-time line.

    A fork gets the parent's context back to its LAST COMPACTION BOUNDARY — same as a
    plain resume. Saying so AT FORK TIME is the whole point: the old line promised
    "full context" unconditionally, so an operator forking a heavily-compacted parent
    had no way to learn what was missing except by noticing its absence later.
    """
    pjf = transcripts.find_transcript(cfg, puuid)
    boundary, total = transcripts.last_compaction_turn(pjf) if pjf else (None, 0)
    if boundary is None:
        return "full context (parent has never compacted)"
    return f"context from parent turn {boundary} of {total} (its last compaction boundary)"


def _full_history_clone(
    cfg: Config,
    m: dict[str, Any],
    puuid: str,
    buuid: str,
    bcwd: str,
    root: str = "",
    title: str = "",
) -> tuple[str, int]:
    """The clone, ONLY when the branch shares the parent's cwd. ``(path, rows)`` or ``("", 0)``.

    The cwd condition is the default case and the human's stated intent ("same work dir etc. by
    default"). With `--cwd` the copied rows' own `cwd` fields would name a directory the clone
    does not run in, and whether a resume honours the row field or the file's location is
    UNMEASURED - so that case keeps today's --fork-session behaviour rather than shipping a guess.

    FULL-HISTORY FORK: hand the clone the parent's WHOLE file, re-keyed, and resume THAT
    instead of asking --fork-session for a context-window copy. Claude Code renders scrollback from
    the file, so this is the only thing that makes a fork look like its parent when scrolled to the
    top (measured: 268 lines against 16,258 on one real fork). The parent's TERMINAL uuid
    is resolved by the caller, so a rolled parent forks from its last file (acceptance 3).

    `CCT_FORK_FULL_HISTORY=off` is the ROLLBACK, shaped like BRIEF-UUID's: it stops cct COPYING,
    it never makes cct blind to a clone already on disk, and with it unset the behaviour is the
    full-history fork the human asked for. The knob exists because one acceptance criterion is still
    UNMEASURED - whether resuming a full copy of a COMPACTED parent reconstructs the same model
    context the parent has, rather than replaying the whole file - and a field surprise there
    should cost an env var, not a revert.
    """
    if (cfg.env.get("CCT_FORK_FULL_HISTORY") or "").strip().lower() == "off":
        return _declined_here("CCT_FORK_FULL_HISTORY=off")  # rollback: the legacy path stays whole
    if bcwd != (m.get("cwd") or ""):
        return _declined_here("the branch runs in a different directory than its parent")
    return transcripts.clone_for_fork(cfg, puuid, buuid, bcwd, root, title)


def _declined_here(reason: str) -> tuple[str, int]:
    """A branch-level decline, named on stderr (the clone's own declines name themselves).

    Both of these are deliberate, non-fatal and invisible otherwise: the only other signal was
    the absence of ``forked_from`` in the mapping, after the fact.
    """
    print(
        f"cct branch: full-history clone declined ({reason}) — forking the context window instead",
        file=sys.stderr,
    )
    return "", 0


class _Fork(NamedTuple):
    """One fork, resolved and checked: everything `_start_fork` needs, nothing written yet."""

    parent: str
    m: dict[str, Any]  # the parent's mapping
    puuid: str  # the conversation it is copied from
    name: str
    uuid: str  # its own, minted here
    cwd: str
    topic: str
    fleet: str
    eng: Engine
    model: str
    mcp_config: str
    env_prefix: dict[str, str]
    auth_env: dict[str, str]
    acct_label: str
    account: str  # what the mapping records
    pty: bool
    root: str  # the engine's projects tree


def _refuse_other_limits(cfg: Config, m: dict[str, Any], parent: str, fleet: str, cwd: str) -> None:
    """Refuse `--cwd` across a cell's wall, or out of the parent's sandbox.

    A cell keeps its engine state in the cell user's home, so the fork would ask its engine for a
    conversation that does not exist there, and die after this command said it worked. The sandbox
    follows the org, which without a fleet is the folder's: the parent's conversation would go on
    in another org's folder with no sandbox, or a looser one.
    """
    from . import containerrunner, isolation, sandbox

    def cell(flt: str, where: str) -> tuple[str, str] | None:
        host, org = containerrunner.launch_view(cfg, flt, where, strict=False)
        if not containerrunner.wanted(host, org, flt):
            return None
        return org, isolation.cell_fleet(host, org, flt)

    def boxed(where: str) -> dict[str, Any]:
        host, org = containerrunner.launch_view(
            cfg, fleet, where, strict=False, guards=sandbox.enabled
        )
        return sandbox.effective(host, org, fleet)

    if cell(fleet, str(m.get("cwd") or "")) != cell(fleet, cwd):
        raise failed(
            f"cct branch: '{parent}' and {cwd} are not in the same container cell, and a "
            f"conversation cannot be forked across its wall. Fork without --cwd, or spawn a new "
            f"agent there with a --brief."
        )
    why = sandbox.looser(boxed(str(m.get("cwd") or "")), boxed(cwd))
    if why:
        raise failed(
            f"cct branch: '{parent}' runs in its org's sandbox and a fork in {cwd} would leave "
            f"it: {why}. Fork without --cwd, or spawn a new agent there with a --brief."
        )


def _undo_fork(cfg: Config, f: _Fork) -> None:
    """Remove what a refused fork made: the copy of the parent's conversation, and its mapping.

    Only this attempt's: the file is named by the id minted for it, the mapping must carry that
    id. The record is archived under an aside name (nothing is lost, the fork's name is free).
    """
    clone = transcripts.transcript_path(cfg, f.cwd, f.uuid, f.root)
    try:
        for path in (clone, clone + ".tmp"):
            with contextlib.suppress(FileNotFoundError):
                os.unlink(path)
        if (mapping_mod.load(cfg, f.name) or {}).get("uuid") == f.uuid:
            mapping_mod.archive_mapping(
                cfg, f.name, why="fork refused at launch", check=lambda _m: None
            )
            mapping_mod._set_archived_aside(cfg, f.name)  # noqa: SLF001 — it frees the name
    except (CctError, OSError) as e:  # the refusal itself is what the caller must see
        print(f"cct branch: could not clean up the refused '{f.name}': {e}", file=sys.stderr)


def _fork_argv(cfg: Config, eng: Engine, puuid: str, buuid: str, *, cloned: bool) -> list[str]:
    """The launch argv: resume the CLONE when there is one, else the parent with --fork-session.

    A cloned file is already keyed to `buuid`, so the launch is a plain resume of it - measured on
    2.1.296, a copied-and-re-keyed transcript resumes cleanly and needs neither --fork-session nor
    --session-id. Without a clone this is byte-identical to the pre-full-history argv (D4/F1): the
    branch uuid is PRE-MINTED and pinned via --session-id so the mapping knows the conversation id
    at t0, exactly like a fresh spawn.
    """
    if cloned:
        return [*eng.command(cfg), "--resume", buuid]
    return [*eng.command(cfg), "--resume", puuid, "--fork-session", "--session-id", buuid]


def _judged_fleet(cfg: Config, world: World, m: dict[str, Any], bname: str) -> str:
    """The parent's fleet, which the fork joins; refused when only the human may decide that.

    The fork is a new member that holds the parent's whole conversation, so it is judged as a move
    from the caller's fleet (`lifecycle.judge_newcomer`), whoever `--from` names.
    """
    from .lifecycle import judge_newcomer

    fleet = str(m.get("fleet") or "")
    judge_newcomer(cfg, world, "cct branch", bname, fleet)
    return fleet


def _time_box(cfg: Config, parent: str, bmap: dict[str, Any], bname: str, chosen: str) -> None:
    """Give the fork its TTL (`ttl.for_fork`), or end a stale one recorded under its name."""
    boxed = ttl.for_fork(cfg, parent, chosen)
    if boxed is None:
        ttl.forget(cfg, bname)
        return
    secs, why = boxed
    ident = str(bmap.get("cct_uuid") or "")
    ttl.record(cfg, bname, str(bmap.get("uuid") or ""), secs, why, ident=ident)
    print(
        f"cct: '{bname}' has a TTL of {secs:.0f}s ({why}); it is reaped when it expires",
        file=sys.stderr,
    )


def _start_fork(cfg: Config, world: World, f: _Fork, note: str, out: TextIO) -> dict[str, Any]:
    """Clone the conversation, write the mapping, start the pane. Returns the fork's mapping."""
    from .lifecycle import _launch_pane, _spawner_uuid, launch_command, yolo_forever

    cpath, crows = _full_history_clone(cfg, f.m, f.puuid, f.uuid, f.cwd, f.root, f.name)
    argv = _fork_argv(cfg, f.eng, f.puuid, f.uuid, cloned=bool(cpath))
    if f.model:
        argv += ["--model", f.model]
    if yolo_forever(cfg):
        argv += list(f.eng.yolo_flags)
    if f.mcp_config:
        argv += ["--mcp-config", f.mcp_config]

    cfg.ensure_dirs()
    bmap = mapping_mod.upsert(
        cfg,
        f.name,
        cwd=f.cwd,
        uuid=f.uuid,
        engine=f.eng.name,
        resume_status="resumed",
        model=f.model,
        effort=str(f.m.get("effort") or ""),
        fleet=f.fleet,
        account=f.account,
        started_at=int(time.time()),
        is_branch=True,
        parent=f.parent,
        topic=f.topic,
        parent_cct_uuid=str(f.m.get("cct_uuid") or ""),
        forked_from=f.puuid if cpath else "",
        fork_rows=crows,
        mcp=True if f.mcp_config else None,
        pty=f.pty,
        engine_cmd=launch_command(cfg, f.eng),
        spawned_by=_spawner_uuid(cfg, world),  # who asked for it, not what it was forked from
    )
    bmap = engineargs.forget(cfg, f.name, bmap)  # never a fork's, whatever the name held
    print(
        f"cct: forking '{f.parent}' → branch '{f.name}' ({_context_note(cfg, f.puuid)}, "
        f"own transcript{note}"
        + (f", fleet={f.fleet}" if f.fleet else "")
        + (f", account={f.acct_label}" if f.acct_label else "")
        + f") in {f.cwd}",
        file=out,
    )
    _launch_pane(
        cfg,
        world,
        f.name,
        f.cwd,
        argv,
        f.eng,
        f.env_prefix,
        f.auth_env,
        f.fleet,
        f.acct_label,
        mapping_mod.session_ident(bmap, f.name) if f.pty else "",
        model=f.model,
    )
    return bmap


def _confirm_fork(
    cfg: Config, world: World, name: str, bmap: dict[str, Any], since: float, *, briefed: bool
) -> None:
    """Refuse a fork whose pane or engine died at launch, and say what that lost."""
    try:
        confirm_launch(cfg, world, name, bmap, since)
    except CctError as e:
        lost = " The question was NOT delivered." if briefed else ""
        if not bmap.get("forked_from"):
            lost += (
                f" The fork has no transcript of its own yet: `cct {name}` would start it "
                f"without the parent's context."
            )
        raise CctError(f"cct branch: {e}{lost}", e.exit_code) from None


def branch(  # noqa: PLR0915 — one fork, checked in order
    cfg: Config,
    world: World,
    topic: str,
    question: str,
    *,
    parent: str | None = None,
    cwd: str = "",
    allow_topdir: bool = False,
    as_name: str = "",
    no_brief: bool = False,
    force_new: bool = False,
    pty: bool | None = None,
    out: TextIO | None = None,
) -> int:
    """Fork live `parent` into a branch on `topic`, then deliver `question`.

    BRI-01: the fork INHERITS the parent's account and fleet. It used to launch
    on the profile default account regardless, so every fork of an account-b
    parent landed on account a — two of them hit the usage cap and stalled
    until someone hand-switched them, and every clone needed the fleet (and
    often the cwd) hand-edited into its mapping afterwards. A fork is the
    parent's conversation; it belongs on the parent's account.
    """
    out = sys.stderr if out is None else out
    parent = names.slug(parent) if parent else self_session_name(cfg, world)
    if not parent:
        raise usage("cct branch: run inside a session, or pass --from <parent>")
    if not topic:
        raise usage('cct branch: usage: cct branch <topic> "<question>" [--from <parent>]')
    if not question and not no_brief:
        # BRANCH-AS: a question is required UNLESS the fork is meant to sit idle.
        # Without --no-brief an empty question would fork a session and then hand
        # it nothing to do, which is indistinguishable from a swallowed brief.
        raise usage(
            "cct branch: a <question> is required — or pass --no-brief to fork an IDLE "
            'clone that waits for you (cct branch <topic> "<question>" | <topic> --no-brief)'
        )
    if not world.has_live(parent):
        raise failed(f"cct branch: parent '{parent}' is not a live session (cct ls)")
    m = mapping_mod.load(cfg, parent) or {}
    puuid = m.get("uuid")
    if puuid:
        # FORK-COMPACT: fork off the TERMINAL file. A parent that has rolled keeps its
        # old uuid in the mapping, and forking that id reaches a frozen prefix — every
        # turn since the roll silently absent, while the fork reports success.
        puuid, _hops = transcripts.terminal_uuid(cfg, puuid)
    if not puuid:
        raise failed(
            f"cct branch: could not resolve parent '{parent}' "
            f"conversation uuid (open it once so it's recorded)"
        )
    from .lifecycle import replay_engine_cmd

    cfg = replay_engine_cmd(cfg, m, "branch", parent)  # started the way the parent was
    eng = engines.get(cfg, m.get("engine") or "claude")
    if not eng.supports_session_id:
        raise failed(
            f"cct branch: engine '{eng.name}' has no per-conversation id — a "
            f"fork needs one (claude). '{parent}' cannot branch (D4)."
        )

    topic = names.slug(topic)
    names.validate_name(topic, what="branch topic")
    bname = _branch_name(cfg, world, parent, topic, as_name, force_new=force_new)
    bcwd = _branch_cwd(cfg, m, cwd, parent, allow_topdir)

    buuid = str(uuid_mod.uuid4())
    from . import mcp as mcp_mod
    from .lifecycle import (
        _account_env,
        _auth_env,
        _container_gate,
        _fleet_account,
        _pretrust_cwd,
        _recorded_account,
        launch_preflight,
    )

    # BRI-01 inheritance ladder, the create_session ladder minus the CLI rungs:
    # the parent's own account, else the account its fleet maps to, else the
    # profile default (CFG-08 — unset leaves _account_env/_auth_env byte-identical
    # to the pre-CFG-08 behaviour, so rollback is still unset-the-knob).
    bfleet = _judged_fleet(cfg, world, m, bname)  # before the clone writes any of the conversation
    bacct = str(m.get("account") or "") or _fleet_account(cfg, bfleet) or cfg.account_default
    # env_prefix is the config-home SELECTOR and acct_label is what the MAPPING
    # records; both matter and they are not the same thing (_auth_env's FIELD
    # FINDING 1). Writing only the field would leave the fork's @acct pill lying
    # about a process that is really running on the default account.
    env_prefix, acct_label = _account_env(cfg, eng, bacct)
    # the container refusal BEFORE the clone, pre-trust and the mapping write, so it leaves nothing
    supervised = cfg.pty_default if pty is None else pty
    supervised = _container_gate(cfg, eng.name, bfleet, supervised, bcwd)
    _refuse_other_limits(cfg, m, parent, bfleet, bcwd)
    launch_preflight(cfg, eng, bfleet, bcwd)
    # #19: the two steps create_session does BEFORE its mapping write, for the same reasons.
    # Pre-trust so the trust dialog cannot park the fork (build order H fixed this for spawns and
    # the fork never got it), and resolve the auth env where a refusal leaves no orphan mapping
    # and no copy of the parent's conversation.
    _pretrust_cwd(cfg, eng, env_prefix, bcwd)
    auth_env = _auth_env(cfg, eng, bacct)
    # RESOLVED BEFORE THE CLONE, because the clone is written into the tree THE ENGINE will read:
    # a non-default account launches with its own config home, and the engine derives its projects
    # dir from that (measured on host-b2, where ~/.claude-b/projects is a REAL
    # directory a B-auth run wrote into; on this box it is a SYMLINK to the default tree, which is
    # exactly why a local-only measurement could not tell the two apart).
    proot = transcripts.projects_root(cfg, env_prefix.get(eng.config_home_env, ""))
    fork = _Fork(
        parent=parent,
        m=m,
        puuid=puuid,
        name=bname,
        uuid=buuid,
        cwd=bcwd,
        topic=topic,
        fleet=bfleet,
        eng=eng,
        model=str(m.get("model") or ""),
        mcp_config=mcp_mod.launch_config(cfg, eng) if m.get("mcp") else "",
        env_prefix=env_prefix,
        auth_env=auth_env,
        acct_label=acct_label,
        account=_recorded_account(cfg, bfleet, bacct, acct_label),
        pty=supervised,
        root=proot,
    )
    since = wall_clock()
    try:
        bmap = _start_fork(cfg, world, fork, ", idle — no brief" if no_brief else "", out)
    except BaseException:
        # a pane that came up owns its conversation; a rival's pane under this name does not
        mine = (mapping_mod.load(cfg, bname) or {}).get("uuid") == buuid
        if not (mine and world.has_live(bname)):
            _undo_fork(cfg, fork)
        raise
    _time_box(cfg, parent, bmap, bname, as_name or topic)
    # after the TTL: a fork that died at launch keeps its mapping for a retry, and its limit too
    _confirm_fork(cfg, world, bname, bmap, since, briefed=not no_brief)

    # deliver the question once the branch TUI is ready (reuses the brief path), keyed by
    # the branch's own IDENTITY — its mapping was upserted above, so the id already exists.
    # --no-brief writes NO brief, so the titler finds nothing pending and the clone boots
    # to an idle prompt holding the parent's context: "clone empty and then I handle it".
    from .lifecycle import (
        _spawn_detached,
        helper_argv,
        park_stale_briefs,
        record_launch,
        write_brief_file,
    )

    launch = os.urandom(16).hex()
    park_stale_briefs(cfg, bmap, bname)
    record_launch(cfg, bmap, bname, launch)
    if not no_brief:
        write_brief_file(cfg, bmap, bname, question, launch)
    _spawn_detached(
        [
            *helper_argv(),
            "_rename-when-ready",
            "--cct-dir",
            cfg.cct_dir,
            bname,
            "--force",
            "--launch",
            launch,
        ],
        cfg.child_env(),
    )
    hooks.emit(  # PLG-01: a fork is a launch too
        "spawn",
        name=bname,
        engine=eng.name,
        model=fork.model,
        fleet=bfleet,
        cwd=bcwd,
        mode="branch",
        uuid=buuid,
        pty=supervised,
    )
    return 0
