"""Fleets / registry / who / ls / up / grid + per-fleet keys (FLT section).

Agents self-register INTO THE REPO THEY WORK ON (never ~/Agent root). `who`
unions the repo file with the fleet tag across repos (dedup by session_id).
`up` brings a whole fleet up detached. Fleet keys (opencode) resolve
project > --fleet > name-prefix walk (multi-hyphen aware).
"""

from __future__ import annotations

import contextlib
import os
import platform
import shlex
import shutil
import sys
import time
from typing import TYPE_CHECKING, Any

from . import (
    alerts,
    bus,
    codexid,
    codexstart,
    dbstatus,
    engineargs,
    errlog,
    inbound,
    machines,
    names,
    opencodeid,
    orgs,
    privacy,
    registry,
    remotels,
    selfstate,
    tmuxscope,
    transcripts,
    ttl,
    wedge,
)
from . import mapping as mapping_mod
from . import runs as runs_mod
from . import status as status_mod
from .errors import AlreadyUpError, NoMappingError, failed, usage
from .framed import FrameTmux, framed_world
from .jsonio import read_json, write_json_atomic
from .lifecycle import _spawn_detached, create_session, helper_argv, self_session_name
from .resolve import Resolution, SpawnArgs, _fresh_cwd, resolve
from .tmuxctl import Tmux, pane_target

if TYPE_CHECKING:
    from collections.abc import Sequence
    from typing import TextIO

    from .config import Config
    from .lsfilter import LsFilter
    from .resolve import World

__all__ = ["grid", "ls", "register", "resolve_fleet_key", "resolve_mistral_key", "up", "who"]


def _register_target(
    cfg: Config, world: World, name_override: str
) -> tuple[str, str, dict[str, Any]]:
    """`(name, cwd, mapping)` for a register call: self by pane, or an explicit `--name`.

    THE CWD IS THE POINT OF THE SPLIT. Registering ANOTHER session must file it under ITS OWN
    cwd, never the caller's -- the obvious one-line version keeps `world.cwd()` and files the
    target under whatever repo the operator happened to be standing in, silently and with rc 0.
    """
    if not name_override:
        name = self_session_name(cfg, world)
        if not name:
            raise usage(
                "cct register: not inside a tmux session — pass --name <session>, or run it "
                "from a cct-hosted agent"
            )
        return name, world.cwd(), mapping_mod.load(cfg, name) or {}
    names.validate_name(name_override, what="--name value")
    m = mapping_mod.load(cfg, name_override) or {}
    if not m:
        raise usage(
            f"cct register --name '{name_override}': cct has no mapping for that session, so "
            f"there is nothing to register — check the name (cct ls --names)"
        )
    return name_override, str(m.get("cwd") or world.cwd()), m


# ── register (FLT-01/02/03) ─────────────────────────────────────────────────
def _org_membership(
    cfg: Config,
    primary: str,
    name: str,
    uuid: str,
    m: dict[str, Any],
    fleet: str,
    org: str,
    *,
    create_org: bool,
) -> str:
    """Resolve the fleet `--org` applies to and validate (and, DB on, WRITE) the membership.

    DB-28: with the DB on, the membership write goes FIRST, before any roster row, so a primary
    that refuses (an org gone since the replica was pulled) leaves nothing behind to undo. Off,
    the file write stays where it was: after the roster, as before.
    """
    from . import db, membership, orgs

    existing = registry.load(cfg, primary) or {}
    previous: dict[str, Any] = next(
        (
            entry
            for entry in registry.rows(existing, primary).values()
            if entry.get("name") == name or (uuid and entry.get("session_id") == uuid)
        ),
        {},
    )
    register_fleet = fleet or str(m.get("fleet") or previous.get("fleet") or "")
    if not register_fleet:
        raise usage("cct register --org: this session has no fleet; pass --fleet <name>")
    orgs.validate_membership(cfg, org, register_fleet, create_org=create_org)
    membership.check_add_fleet(cfg, "cct register --org", org, register_fleet)
    if db.enabled(cfg, "orgs"):
        orgs.add_fleet(cfg, org, register_fleet, create_org=create_org)
    return register_fleet


def _default_fleets(cfg: Config, primary: str, name: str, uuid: str) -> list[str]:
    """The fleets a register without `--fleet` can end in: its old roster rows', else the repo's."""
    agents = registry.rows(registry.load(cfg, primary) or {}, primary).values()
    mine = (e for e in agents if e.get("name") == name or (uuid and e.get("session_id") == uuid))
    return sorted({str(e["fleet"]) for e in mine if e.get("fleet")}) or [primary]


def _judged_fleet(cfg: Config, primary: str, name: str, uuid: str, was: str, fleet: str) -> str:
    """The `--fleet` a register goes on with, once the move from fleet `was` is allowed."""
    from . import membership

    if not fleet and membership.protected(cfg, name, was):
        fleet = was  # an old roster row or the project's name never moves a protected agent
    for to in [fleet] if fleet else _default_fleets(cfg, primary, name, uuid):
        membership.check_agent(cfg, "cct register", name, was, to)
    return fleet


def register(
    cfg: Config,
    world: World,
    status: str = "",
    *,
    project: str = "",
    fleet: str = "",
    engine: str = "",
    model: str = "",
    also: str = "",
    name_override: str = "",
    org: str = "",
    create_org: bool = False,
) -> int:
    """Self-register the current session into the repo(s) it works on (FLT-01/02/03).

    `create_org` (--create-org) is R6's escape hatch (DESIGN-DB §11): with the DB on, `--org X`
    for an org that does not exist is REFUSED unless this says so; off, orgs auto-create as before.

    `name_override` (--name) is the SAME escape hatch `set-task` and `agent-status` already
    carry, and its absence here was a real gap rather than a policy: the identity ruling for
    write verbs is "a resolvable pane OR an explicit --name", because an inherited origin cannot
    identify a writer. register had only the first half, so a CODEX agent -- whose shells are
    daemon-parented and break pane ancestry -- could not register at all and failed with "not
    inside a tmux session". That was fixed by hand with `mapping.set_fields(fleet=...)` on at
    least one live agent, which is the shape a missing affordance leaves behind.
    """
    name, cwd, m = _register_target(cfg, world, name_override)
    from . import headless

    # CALLS r2 finding 1: plain `register --name` must not rewrite a kind=call identity's
    # roster row and mapping fleet — the identity (whose inbox a fleet's replies land in)
    # is the human's to register or change, and its fleet is fixed at registration.
    headless.refuse_verb(
        cfg,
        name,
        "register",
        "a pane-less identity is the human's to register or change (cct register --headless); "
        "its fleet and project are fixed at registration",
    )
    eng = engine or m.get("engine") or "claude"
    mdl = model or m.get("model") or ""  # the line printed below
    uuid = m.get("uuid") or ""
    # claude uuid recovery only if the mapping lacks it (F1 means it usually has it)
    if not uuid and eng == "claude":
        matches = transcripts.find_by_title(cfg, name)
        if len(matches) == 1:
            uuid = matches[0][1]

    primary = project or orgs.project_of_cwd(cfg, cwd)
    if primary == "global":
        raise usage(
            "cct register: you're at the agent root or in a bare org folder, so I "
            'can\'t tell which repo you work on. Pass it: cct register "..." '
            "--project <repo> [--fleet <name>]"
        )
    names.validate_name(primary, what="--project value")
    fleet = _judged_fleet(cfg, primary, name, uuid, str(m.get("fleet") or ""), fleet)
    register_fleet = fleet
    if org:
        register_fleet = _org_membership(
            cfg, primary, name, uuid, m, fleet, org, create_org=create_org
        )
    repos = [primary]
    for raw in (also or "").split(","):
        extra = raw.strip()
        if extra and extra != "global":
            repos.append(extra)

    for repo in repos:
        registry.upsert(
            cfg,
            repo,
            name,
            fleet=register_fleet if org else fleet,
            engine=eng,
            model=model,
            model_default=m.get("model") or "",
            cwd=cwd,
            project=repo,
            session_id=uuid,
            working_on=status,
            tags=m.get("tags") or None,
        )
    registry.heal_from_mapping(cfg, name)  # RSM-16
    d = registry.load(cfg, primary) or {}
    fleet_now = next(
        (e.get("fleet", "") for e in registry.rows(d, primary).values() if e.get("name") == name),
        "",
    )
    # FLEET-FIELD (D-ruling A): the ID RECORD is authoritative for fleet membership, so a
    # register MUST write it through the locked path; the registry's `fleet` is derived
    # roster metadata, never a targeting source (an empty-set exit 3 seen once).
    if fleet_now and fleet_now != m.get("fleet"):
        try:
            mapping_mod.set_fields(cfg, name, fleet=fleet_now)
        except NoMappingError:  # a session cct did not start, or one renamed just now
            print(
                f"cct register: '{name}' has no saved agent record, so its fleet is only in the "
                f"roster (fleet sends will not reach it)",
                file=sys.stderr,
            )
    if fleet_now and world.has_live(name):
        world.tmux.set_option(name, "@fleet", fleet_now)
        world.tmux.set_option(name, "@org", orgs.pill_org(cfg, fleet_now))
    from . import db

    if org and not db.enabled(cfg, "orgs"):  # DB on: already written by _org_membership
        orgs.add_fleet(cfg, org, fleet_now or register_fleet, create_org=create_org)
    print(
        f"cct: registered '{name}' (fleet={fleet_now or primary}, engine={eng}"
        f"{', model=' + mdl if mdl else ''}, id={uuid or 'unknown'})",
        file=sys.stderr,
    )
    return 0


# ── agent-published status on a fleet surface ───────────────────────────────
def _status_fields(
    cfg: Config, name: str, uuid: str = "", mapped: dict[str, Any] | None = None
) -> dict[str, Any]:
    """The agent's own state/task fields for a row — each key present ONLY when it is set.

    Additive by construction (CONTRACT-1 pin ii): a row for an agent that never published a
    state or a task is byte-identical to the pre-set-task envelope. Rendered, never resolved:
    `status.summary` reads the title CACHE, so a table of 30 agents costs no network.

    LIVE ROWS ONLY at the call sites. A dormant session's last published state is a claim from
    before it stopped; carrying it into a current view would present "working" for a process
    that is gone (recorded status decays in both directions).

    `mapped` is the row's mapping when the roster already loaded it: the DB status store then
    takes the record's key from it and does not load the mapping again.
    """
    with dbstatus.keyed_by(cfg, name, uuid, mapped):
        rec = status_mod.record(cfg, name, uuid)
    keys = ("state", "on", "task", "ref_type", "ref", "started_at", "title_cache")
    fields = {k: rec[k] for k in keys if rec.get(k)}
    shown = privacy.blank(cfg, fields, ("task", "ref", "title_cache"), (name,))
    return {**shown, **_stale_fields(cfg, name, rec, mapped)}


def _stale_fields(
    cfg: Config, name: str, rec: dict[str, Any], mapped: dict[str, Any] | None
) -> dict[str, Any]:
    """`status_stale` when the agent was active long after its word.

    This host's transcript only, no pane is read. Nothing for a hidden row: it may not differ.
    """
    if not rec.get("state") or privacy.row_hidden(cfg, rec, (name,), (), None):
        return {}
    jf = transcripts.locate(cfg, mapped or mapping_mod.load_listing(cfg, name))
    epoch = transcripts.last_activity_epoch(jf) if jf else 0.0
    now = time.time()
    ago = (now - epoch) / 60 if epoch else None
    by = selfstate.stale_by(rec["state"], rec.get("updated_at"), None, ago, now)
    return {"status_stale": True, "status_stale_by": by} if by else {}


def _queued_field(cfg: Config, m: dict[str, Any]) -> dict[str, int]:
    """`queued`: messages waiting in a claude or opencode target's own queue, ONLY when > 0.

    Additive and absent when zero, so every row of an unqueued fleet stays byte-identical. A
    bounded tail read of the transcript (`transcripts.queue_depth`), no pane capture: codex's
    count lives on its screen, so `cct peek` shows that one.
    """
    if (m.get("engine") or "claude") not in ("claude", "opencode"):
        return {}
    n = transcripts.queue_depth(transcripts.locate(cfg, m))
    return {"queued": n} if n else {}


def _context_field(
    cfg: Config, m: dict[str, Any], world: World | None = None, name: str = ""
) -> dict[str, int]:
    """`context_tokens`: the size of a claude, vibe, codex or opencode agent's context NOW.

    Additive and absent when unknown (no transcript, no usable figure), so every other row
    stays byte-identical. Read from the transcript's last usage block (claude), the vibe
    store's last turn (vibe), the rollout's newest `token_count` event (codex) or the newest
    reply in opencode's db. The pane is read only for a non-private opencode agent whose store
    cannot be reached (a cell's): its footer paints the figure.
    """
    eng = m.get("engine") or "claude"
    if eng not in ("claude", "vibe", "codex", "opencode"):
        return {}
    jf = transcripts.locate(cfg, m)
    n = transcripts.context_tokens(jf)
    if eng == "opencode" and not jf and world and opencodeid.readable_row(cfg, m):
        n = opencodeid.footer_tokens(world.tmux.capture_pane(name))
    return {"context_tokens": n} if n else {}


# ── who (FLT-05/06) ─────────────────────────────────────────────────────────
def _who_row_marks(meta: dict[str, Any], e: dict[str, Any], is_live: bool) -> tuple[str, str, str]:
    """(mark, extra, engine) for one `who` row.

    CALLS: a kind=call member gets its OWN healthy mark — ◇pane-less, sends stored in its
    inbox — never a misleading "dormant".
    """
    from . import headless

    engine = meta.get("engine") or e.get("engine") or "claude"
    extra = " pty" if meta.get("pty") else ""
    if (meta.get("resume_status") or e.get("resume_status")) == "fresh-fallback":
        extra += "  ⚠ context dropped (fresh-fallback)"
    if headless.is_headless(meta):
        return "◇pane-less", extra + "  sends stored in its inbox", engine
    return ("●live" if is_live else "○dormant"), extra, engine


def _who_roster(
    cfg: Config, target: str, tag: str | list[str] | None
) -> tuple[list[dict[str, Any]], dict[str, Any], bool]:
    """The agents `cct who` lists, the mappings read for them, and "is `target` a repo".

    Registry plus mapping members, archived ones removed, then the tag filter.
    """
    agents, repo_has = registry.fleet_agents(cfg, target)
    # Union in mapping-based fleet members not (yet) in any registry — a resumed
    # or fresh-fallback member is authoritative in its mapping even before it
    # self-registers (so `cct who <fleet>` shows it, with its ⚠ status).
    # ONE batch read of every mapping (a DB store answers it in one query; `load_listing` per
    # name was 534 separate SQLite opens, ~0.28 of 0.41 CPU-s measured).
    # Its keys ARE the active names, sorted: asking `all_names` as well read the table twice more.
    listing = mapping_mod.load_all_listing(cfg)
    archived = set(mapping_mod.archived_names(cfg)) - set(listing)
    agents = [e for e in agents if (e.get("tmux") or e.get("name")) not in archived]
    known = {e.get("name") for e in agents}
    for n, m in listing.items():
        if m.get("fleet") == target and n not in known:
            agents.append(
                {
                    "name": n,
                    "tmux": n,
                    "role": m.get("role") or n.rsplit("-", 1)[-1],
                    "fleet": m.get("fleet", ""),
                    "engine": m.get("engine", "claude"),
                    "session_id": m.get("uuid", ""),
                    "working_on": "",
                    "resume_status": m.get("resume_status", ""),
                    "tags": m.get("tags") or [],
                }
            )
    if tag:
        from .tags import matches

        tags_wanted = tag if isinstance(tag, (list, tuple)) else [tag]
        # tags live on the mapping (authoritative); fall back to registry entry
        filtered = []
        for e in agents:
            nm = e.get("tmux") or e.get("name", "")
            mt = (listing.get(nm) or {}).get("tags") or e.get("tags")
            if matches(mt, tags_wanted):
                filtered.append(e)
        agents = filtered
    return agents, listing, repo_has


def who(
    cfg: Config,
    world: World,
    target: str | None = None,
    *,
    tag: str | list[str] | None = None,
    as_json: bool = False,
    out: TextIO | None = None,
) -> int:
    """List agents for a repo/fleet, unioning registry with live mappings (FLT-05/06)."""
    out = sys.stdout if out is None else out
    target = target or orgs.project_of_cwd(cfg, world.cwd())
    agents, listing, repo_has = _who_roster(cfg, target, tag)
    live = set(world.tmux.list_session_names())
    # The two health checks asked tmux 3 to 7 things per live agent, each its own exec (the
    # visible pane twice, has-session, pane_dead, pane_pid, pane_current_path). One frame per
    # pane, all of them taken in ONE exec, answers both checks; a pane the batch missed (one
    # that vanished, which fails the batch) takes its own frame, then its own single reads.
    seen = framed_world(world)
    if isinstance(seen.tmux, FrameTmux):
        seen.tmux.prefetch(
            list(
                dict.fromkeys(
                    nm for e in agents if (nm := e.get("tmux") or e.get("name", "")) in live
                )
            )
        )
    health = {
        nm: wedge.detect(cfg, seen, nm)
        for e in agents
        if (nm := e.get("tmux") or e.get("name", "")) in live
    }
    inbound_health = {
        nm: inbound.detect(cfg, seen, nm)
        for e in agents
        if (nm := e.get("tmux") or e.get("name", "")) in live
    }
    if as_json:
        import json as _json

        rows = []
        for e in dbstatus.rows_on_one_connection(
            cfg, sorted(agents, key=lambda x: x.get("name", ""))
        ):
            nm = e.get("tmux") or e.get("name", "")
            rows.append(
                {
                    "name": e.get("name"),
                    "role": e.get("role"),
                    "fleet": e.get("fleet"),
                    "engine": e.get("engine"),
                    "session_id": e.get("session_id", ""),
                    "live": nm in live,
                    "working_on": privacy.blank(
                        cfg, e, ("working_on",), (nm,), (e.get("fleet"),)
                    ).get("working_on", ""),
                    **({"pty": True} if (listing.get(nm) or {}).get("pty") else {}),
                    **({"wedged": True, **health[nm]} if health.get(nm) else {}),
                    # additive, live rows only (see _status_fields); `working_on` is the
                    # REGISTRY's blurb and keeps its own meaning, it is never overwritten here
                    **(
                        _status_fields(cfg, nm, str(e.get("session_id") or ""), listing.get(nm))
                        if nm in live
                        else {}
                    ),
                    **inbound_health.get(nm, {}),
                }
            )
        _json.dump(rows, out)
        out.write("\n")
        return 0
    if not agents:
        print(f"cct who: nothing registered for '{target}'", file=out)
        return 0
    scope = target if repo_has else f"fleet:{target}"
    print(f"# {scope} — {len(agents)} agent(s)", file=out)
    for e in sorted(agents, key=lambda x: x.get("name", "")):
        nm = e.get("tmux") or e.get("name", "")
        is_live = nm in live
        meta = listing.get(nm) or {}
        mark, extra, engine = _who_row_marks(meta, e, is_live)
        # The agent's OWN task line wins over the registry blurb when it set one (that is the
        # fresher claim, and the one it updates per turn); the blurb stays the fallback so a
        # row for an agent that never calls set-task renders exactly as before.
        rec = {}
        if is_live:
            with dbstatus.keyed_by(cfg, nm, str(e.get("session_id") or ""), meta):
                rec = status_mod.record(cfg, nm, str(e.get("session_id") or ""))
        said = {"text": status_mod.summary(rec) or e.get("working_on", "")}
        said = privacy.blank(cfg, said, ("text",), (nm,), (e.get("fleet"),))
        print(
            f"  {mark:8} {e.get('name', ''):26} {e.get('role', ''):10} "
            f"{said['text'] or '(no status)'}  "
            f"[{engine}]{extra}",
            file=out,
        )
        print(
            f"  {'':8} id={e.get('session_id') or 'unknown'}  fleet={e.get('fleet', '?')}", file=out
        )
        if health.get(nm):
            print(f"  ⚠ {health[nm]['warning']}", file=out)
        inbound.print_warnings(inbound_health.get(nm, {}), out)
    _host_prompts(cfg, live, out)
    return 0


def _stall_prompt(cfg: Config, live: set[str], out: TextIO) -> None:
    """STALL-SURFACE: say when the whole bus has gone quiet while sessions are live.

    A PROMPT TO LOOK, NEVER A VERDICT: a quiet bus cannot tell a 40-minute build from a
    wedge. Silent when the bus is UNKNOWN (quiet_seconds None): an unknown must not become
    an alarm, or the prompt trains people to ignore it.
    """
    if not live:
        return  # nothing running: a quiet bus is the correct state, not a symptom
    quiet = bus.quiet_seconds(cfg)
    if quiet is None or quiet < cfg.stall_minutes * 60:
        return
    print(
        f"\n  ⏸  the message bus has been quiet for {int(quiet // 60)}m "
        f"(prompt at {cfg.stall_minutes}m) with {len(live)} live session(s).\n"
        f"     That MAY mean the fleet is stalled — or that work is simply long-running.\n"
        f"     Worth a look rather than a conclusion: cct peek <name>",
        file=out,
    )


def _unknown_sender_prompt(cfg: Config, out: TextIO) -> None:
    """SND-SENTINEL: say how many unknown senders arrived in the last 24h, when any did.

    HOME CHOSEN, NOT INHERITED. The brief asked for this on `cct doctor`; doctor was DROPPED on
    2026-10-04 (cli.REMOVED) and is RESERVED so it refuses rather than spawning, so the leg had to
    land on a surviving read-only surface. `who` is the one that already owns host-level warnings
    (`_stall_prompt` two functions up) and is read-only by the same DOC-04 habit doctor was, so the
    count sits beside the stall banner in the same shape.

    SILENT AT ZERO, like the stall prompt: a line that reads "0 unknown senders" on every `who` is
    a line people stop seeing, and this one has to be noticed the once it matters.
    """
    n = alerts.unknown_recent(cfg)
    if not n:
        return
    print(
        f"\n  ⚠  {n} message(s) from an UNKNOWN sender in the last 24h.\n"
        f"     Usually a direct `ssh <host> 'cct send ...'`, which bypasses the relay and drops\n"
        f'     the sender\'s identity. The relay form keeps it: cct send <host>:<name> "..."\n'
        f"     Each one is recorded: {alerts.alerts_path(cfg)}",
        file=out,
    )


def _host_prompts(cfg: Config, live: set[str], out: TextIO) -> None:
    """The host-level banners at the foot of `who`; each is silent when there is nothing to say."""
    _stall_prompt(cfg, live, out)
    _unknown_sender_prompt(cfg, out)
    _ttl_stuck_prompt(cfg, out)


def _ttl_stuck_prompt(cfg: Config, out: TextIO) -> None:
    """Name the TTL records the monitor sweep tried and cannot finish; silent at zero.

    Kill done and archive refused, or an error every pass. `doctor` is gone, so it lands on `who`.
    """
    rows = ttl.stuck(cfg)
    if not rows:
        return
    print(f"\n  ⚠  {len(rows)} TTL record(s) the sweep cannot finish:", file=out)
    for name, outcome in rows:
        print(f"     {name}: {outcome}", file=out)
    print(
        f"     Each is retried every pass for 24 h, then parked; the log is "
        f"{cfg.cct_dir}/ttl-reaped.jsonl",
        file=out,
    )


# ── ls (FLT-09) ─────────────────────────────────────────────────────────────
def _host_badge() -> str:
    """Single per-host glyph for the ls header (#30 Q4): 🐧 linux / 🍎 mac, local-only.

    OS-derived and hardcoded, not the U+F8FF apple logo (tofu on non-Apple fonts).
    """
    return "🍎" if platform.system() == "Darwin" else "🐧"


def _live_recency(cfg: Config, m: dict[str, Any], *, memo: transcripts.Memo = None) -> float:
    """Recency key for a live session (#36): LAST ACTIVITY, else started_at, else 0.

    `cct ls` lists live sessions most-recently-used first. The key is the newest timestamp
    INSIDE the transcript, never the file mtime (a store-wide sweep restamps every transcript;
    2026-08-18, ~38 agents floated to the top).

    DELEGATES to `transcripts.recency_epoch` (R1): this ladder and the picker's had drifted
    apart -- this one activity-keyed since LA, the picker's still on `started_at` -- so `cct ls`
    and `cct top` disagreed about who was active on 69 of 485 comparable rows. One function now,
    and it gained the ROLL-CHAIN FOLLOW (R3) this one never had: a mapping keeps the SPAWN uuid
    forever, so a rolled session's recency lives in a file the stored uuid does not name. That
    CHANGES `cct ls` ordering for rolled rows, the fix -- 3 of 570 rows in the owner's store
    up to 29.2 h of understated recency.
    """
    return transcripts.recency_epoch(cfg, m, memo=memo)


_DORMANT_CAP = 20  # #44: default view caps dormant rows; --all shows all
# LS-TABLE: the FLOOR of the table's name column, the plain view's `{name:28}` width, so the
# table is never narrower than the format it replaces.
_NAME_COL = 28


def scan_mappings(cfg: Config) -> dict[str, dict[str, Any]]:
    """One fresh mapping scan (name -> mapping dict): the #43 per-invocation cache.

    Fresh EACH call, never module-level, so a mapping written between two calls is seen
    (R7). ``load_listing`` degrades a corrupt/newer mapping to {} (callers keep ``or {}``).
    """
    return mapping_mod.load_all_listing(cfg)


def last_saved_activity(cfg: Config, name: str, m: dict[str, Any]) -> float:
    """Last transcript activity, falling back to the saved start for broken mappings."""
    jf = transcripts.locate(cfg, m)
    if jf:
        return transcripts.last_activity_epoch(jf) or float("inf")
    try:
        return float(m.get("started_at") or os.path.getmtime(mapping_mod.path(cfg, name)))
    except (OSError, TypeError, ValueError):
        return float("inf")  # no trustworthy age: never select it as stale


def _orphaned(cfg: Config, name: str, m: dict[str, Any]) -> bool:
    """A pty mapping whose holder keeps its engine alive without a pane (PR-2)."""
    from . import ptyholder  # stdlib-only: cheap even for every dormant row of `ls`

    return bool(m.get("pty")) and bool(
        ptyholder.orphan_record(cfg, mapping_mod.session_ident(m, name))
    )


def classify_dormant(
    cfg: Config,
    scan: dict[str, dict[str, Any]],
    live_set: set[str],
    *,
    memo: transcripts.Memo = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Split the mapping scan into dormant + broken + pane-less (#44, CALLS), STRUCTURALLY.

    dormant = mapping present, not live, transcript EXISTS (resumable via ``cct <name>``),
    recency-sorted by last activity (the row keeps its ``mtime`` KEY, its VALUE is activity
    truth); broken = mapping present, not live, transcript MISSING (can never resume; this
    also catches empty-uuid debris); pane-less = a registered ``kind=call`` identity (CALLS)
    — a HEALTHY agent whose body is no pane, so it must never render as broken debris nor be
    selectable by ``archive --broken``. Never by name or title text. #45-A: existence is
    checked in claude's store; non-claude engines carry no resume uuid and fall to broken.
    Each row carries its mapping ``engine`` (additive).
    """
    from . import headless  # local: fleet sits low in the import graph

    dormant: list[dict[str, Any]] = []
    broken: list[dict[str, Any]] = []
    paneless: list[dict[str, Any]] = []
    for n, m in scan.items():
        if n in live_set:
            continue  # a live mapping belongs to the live bucket, not here
        if headless.is_headless(m):
            paneless.append(
                {
                    "name": n,
                    "cwd": m.get("cwd") or "",
                    "engine": m.get("engine") or "claude",
                    "fleet": m.get("fleet") or "",
                }
            )
            continue
        eng = m.get("engine") or "claude"
        u = (m.get("uuid") or "").strip()
        jf = transcripts.locate(cfg, m, memo=memo)  # TRL: terminal file, own store, every account
        if jf:
            mt = transcripts.last_activity_epoch(jf)  # 0.0 when unreadable, as before
            dormant.append(
                {
                    "name": n,
                    "cwd": m.get("cwd") or "",
                    "uuid": u,
                    "mtime": mt,
                    "engine": eng,
                    # PR-2: the tmux server died but the pty engine lives on, waiting for a pane
                    **({"orphaned": True} if _orphaned(cfg, n, m) else {}),
                    **mapping_mod.rolled_history(m),
                    "mark": m,  # for engineargs.suffix/field: never emitted itself
                }
            )
        else:
            # `reason` is ADDITIVE (C2): "missing" is the old meaning (a store that should hold
            # the file does not); "no-store" says this engine keeps none cct can address, so
            # the row is not a rotted session but an engine without a resume story -- the
            # honest label OPEN-ISSUES #2 asked for in place of "missing".
            looked = transcripts.has_store(eng)
            if eng == "opencode":  # no id yet, private, or an unreadable store: nobody looked
                looked = bool(u) and opencodeid.can_prove(cfg, m)
            reason = "missing" if looked else "no-store"
            broken.append({"name": n, "cwd": m.get("cwd") or "", "engine": eng, "reason": reason})
    dormant.sort(key=lambda e: e["mtime"], reverse=True)
    broken.sort(key=lambda e: e["name"])
    paneless.sort(key=lambda e: e["name"])
    return dormant, broken, paneless


def _dormant_rows(
    dormant: list[dict[str, Any]], *, show_all: bool
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """(all rows this view counts, the capped subset it prints), from ONE expression (LS-TABLE).

    So the plain and table renderers cannot show different sets.
    """
    rows = dormant if show_all else [e for e in dormant if os.path.isdir(e["cwd"])]
    return rows, (rows if show_all else rows[:_DORMANT_CAP])


def _print_dormant(out: TextIO, dormant: list[dict[str, Any]], *, show_all: bool) -> None:
    """Render the dormant bucket (#44), between live and adoptable.

    Default: cwd-still-exists filter plus a top-``_DORMANT_CAP`` recency cap with a
    '… +N more' pointer; --all reveals cwd-gone rows and drops the cap.
    """
    from . import adopt as adopt_mod

    rows, capped = _dormant_rows(dormant, show_all=show_all)
    print(f"# dormant ({len(rows)}) — resume: cct <name>", file=out)
    for e in capped:
        tag = "" if e.get("engine", "claude") == "claude" else f"  [{e['engine']}]"
        tag += (
            "  [orphaned: engine alive, no pane — cct <name> reattaches]"
            if e.get("orphaned")
            else ""
        )
        tag += engineargs.suffix(e.get("mark"))
        print(f"  ○ {e['name']:28}  {adopt_mod.age(e['mtime']):>5}  {e['cwd']}{tag}", file=out)
    extra = len(rows) - len(capped)
    if extra > 0:
        print(f"  … +{extra} more — cct ls --all shows all", file=out)


def _print_paneless(out: TextIO, paneless: list[dict[str, Any]]) -> None:
    """Render the pane-less bucket (CALLS): registered kind=call identities.

    Their OWN healthy state, never broken debris: nothing to resume (its body is no pane);
    a send stores into its inbox.
    """
    if not paneless:
        return
    print(
        f"# pane-less ({len(paneless)}) — registered kind=call identities: no pane by"
        " design; cct send <name> stores in its inbox",
        file=out,
    )
    for e in paneless:
        tag = "" if e.get("engine", "claude") == "claude" else f"  [{e['engine']}]"
        print(f"  ◇ {e['name']:28}  fleet={e['fleet'] or '-'}{tag}", file=out)


def _print_adoptable(out: TextIO, shown: list[dict[str, Any]], *, show_all: bool) -> None:
    """Render the adoptable rows (#45-A); claude rows stay byte-identical (CONTRACT-1 pin i).

    --all adds the uuid[:8] hint; non-claude rows get a trailing ``[engine]`` tag.
    """
    from . import adopt as adopt_mod

    for e in shown:
        title = (e["title"] or "(untitled)")[:28]
        row = f"  ○ {title:28}  {adopt_mod.age(e['mtime']):>5}  {e['cwd']}"
        if show_all:
            row += f"  {e['uuid'][:8]}"
        if e["engine"] != "claude":
            row += f"  [{e['engine']}]"
        print(row, file=out)


def _print_broken(out: TextIO, broken: list[dict[str, Any]], *, show_all: bool) -> None:
    """Render broken mappings (--all only): mapping present, transcript gone (#44)."""
    if not (show_all and broken):
        return
    print(
        f"# broken ({len(broken)}) — mapping but no transcript; cannot resume",
        file=out,
    )
    for e in broken:
        tag = "" if e.get("engine", "claude") == "claude" else f"  [{e['engine']}]"
        print(f"  ✗ {e['name']:28}  {e['cwd']}  !transcript missing{tag}", file=out)


def _is_tty(out: TextIO) -> bool:
    """Is `out` a terminal? Defensive: anything it cannot prove is a terminal is a pipe.

    The FALSE error is cheap (a human sees the ragged view); the TRUE error breaks every
    scraper.
    """
    try:
        return bool(out.isatty())
    except (AttributeError, ValueError):
        return False


def _abbrev_home(path: str) -> str:
    """`~` for $HOME — buys ~14 columns for the CWD, which decides 80-col fit."""
    home = os.path.expanduser("~")
    if path == home:
        return "~"
    return "~" + path[len(home) :] if path.startswith(home + os.sep) else path


def _tail_truncate(text: str, width: int) -> str:
    """Fit `text` into `width`, keeping its TAIL.

    A path's end identifies it; its prefix is what every row shares.
    """
    if width <= 0:
        return ""
    if len(text) <= width:
        return text
    return "…" if width == 1 else "…" + text[-(width - 1) :]


def _table_row(
    glyph: str, name: str, age: str, fleet: str, cwd: str, engine: str = "claude"
) -> tuple[str, str, str, str, str]:
    """One table row, engine tagged onto the cwd the way the plain view tags it."""
    tag = "" if engine == "claude" else f" [{engine}]"
    return (glyph, name, age, fleet, _abbrev_home(cwd) + tag)


_Row = tuple[str, str, str, str, str]
_Section = tuple[str, list[_Row], list[str]]


def _render_table(out: TextIO, sections: list[_Section]) -> None:
    """Print aligned sections (header, rows, footers) with ONE column set for ALL buckets.

    Widths are computed across every bucket so `live` and `dormant` rows line up. NAME IS
    NEVER TRUNCATED, CWD ALWAYS IS: a name is an address the reader types back.
    """
    width = shutil.get_terminal_size(fallback=(80, 24)).columns
    rows = [r for _h, rs, _f in sections for r in rs]
    if not rows:
        for header, _rs, footers in sections:
            print(header, file=out)
            for f in footers:
                print(f, file=out)
        return
    # NAME COLUMN: sized to the longest name but CAPPED (one 59-char name must not push
    # every row 30 columns right); over the cap a name OVERFLOWS its own row, printed in
    # full, never truncated
    name_w = min(max(len(r[1]) for r in rows), max(_NAME_COL, min(38, width // 3)))
    age_w = max(len(r[2]) for r in rows)
    fleet_w = max(len(r[3]) for r in rows)
    # 2 indent + glyph + 1 + name + 2 + age + 2 + fleet + 2 = the fixed prefix
    used = 2 + 1 + 1 + name_w + 2 + age_w + 2 + (fleet_w + 2 if fleet_w else 0)
    cwd_w = max(0, width - used)
    for header, rs, footers in sections:
        print(header, file=out)
        for glyph, name, age, fleet, cwd in rs:
            fleet_col = f"{fleet:{fleet_w}}  " if fleet_w else ""
            print(
                f"  {glyph} {name:{name_w}}  {age:>{age_w}}  {fleet_col}"
                + _tail_truncate(cwd, cwd_w),
                file=out,
            )
        for f in footers:
            print(f, file=out)


def resume_risks(
    cfg: Config, world: World, live: list[tuple[str, dict[str, Any], float]]
) -> dict[str, str]:
    """``{name: reason}`` for live sessions whose resume is unsafe or imprecise (CODEX-ID).

    Doubles as the LAZY BACKSTOP for codex id capture: every path holding a pane pid
    attempts the read, persists once, later only verifies. This makes `ls` WRITE, which the
    FORK-COMPACT ruling forbade for the claude uuid; the asymmetry is deliberate. The claude
    uuid is a CACHE derivable later by re-walking the chain, so writing it on read risks a
    second writer for nothing; a codex id exists only in an open descriptor while the process
    lives, so declining to write it loses that session's resumability permanently. Costs
    nothing on a claude-only fleet: the tables are read only when a live codex session
    exists, once for all of them.
    """
    risks: dict[str, str] = {}
    codex = [(n, m) for n, m, _ in live if (m.get("engine") or "claude") == "codex"]
    for n, m, _r in live:
        if (m.get("engine") or "claude") == "agy":
            # agy's id is not capturable today, so it keeps --continue and the risk is SAID rather
            # than silently carried (ruling b, second half).
            risks[n] = "resume is newest-conversation, may cross"
    if not codex:
        return risks
    from .lifecycle import _pane_table, _ps_parents

    try:
        _by_tty, by_pid, _err = _pane_table(world)
    except (AttributeError, OSError):
        # `ls` MUST NOT DIE because tmux is unavailable or the tmux object cannot answer; no
        # pane table means no capture this time, and the stored state below is still right
        by_pid = {}
    pane_of = {sess: pid for pid, sess in by_pid.items()}
    parents = _ps_parents()
    from . import ptyhost

    for n, m in codex:
        roots = ptyhost.extra_roots(cfg, m, n)  # a pen's engine sits under the holder (#112)
        got, note = codexid.capture(cfg, n, pane_of.get(n, 0), parents=parents, extra_roots=roots)
        if got and not m.get("uuid"):
            # the rows were scanned BEFORE this capture; fix them up in memory rather than
            # printing an empty uuid for a session whose id was just captured
            m["uuid"] = got
        if note:
            risks[n] = note
        elif not got:
            risks[n] = f"codex: no session id, resume needs --last (cct {n} --last)"
    return risks


def _remote_table_row(e: dict[str, Any]) -> _Row:
    """A remote agent as a table row: the host leads the cwd column, the state trails it."""
    from . import adopt as adopt_mod

    age = adopt_mod.age(e["mtime"]) if e["mtime"] else "-"
    row = _table_row("◌", e["name"], age, e["fleet"], e["cwd"], e["engine"])
    state = f" ({e['state']})" if e["state"] else ""
    return (*row[:4], f"@{e['machine']} {row[4]}{state}".rstrip())


def _print_errors(out: TextIO, errors: dict[str, str]) -> None:
    """Live agents stuck on an engine error: appended after the frozen sections (CONTRACT-1)."""
    for n, why in sorted(errors.items()):
        print(f"# error {n}: {why}", file=out)


def _print_remote(out: TextIO, remote: list[dict[str, Any]]) -> None:
    """Plain-view remote section.

    APPENDED after the frozen sections (CONTRACT-1): a scraper that stops at the last section
    it knows never sees it, and DB-off hosts print nothing.
    """
    from . import adopt as adopt_mod

    print(f"# remote ({len(remote)}) — other hosts, from the central DB", file=out)
    for e in remote:
        age = adopt_mod.age(e["mtime"]) if e["mtime"] else "-"
        print(
            f"  ◌ {e['name']:28} {e['engine']}  host={e['machine']}"
            + (f"  state={e['state']}" if e["state"] else "")
            + f"  {age}",
            file=out,
        )


def _ls_table(
    out: TextIO,
    header: str,
    live: list[tuple[str, dict[str, Any], float]],
    dormant: list[dict[str, Any]],
    shown: list[dict[str, Any]],
    broken: list[dict[str, Any]],
    *,
    show_all: bool,
    hidden: int,
    risks: dict[str, str] | None = None,
    remote: list[dict[str, Any]] | None = None,
    adopt_note: str = "",
    paneless: list[dict[str, Any]] | None = None,
) -> None:
    """The TTY view: the same five buckets, one aligned column set (LS-TABLE).

    Columns glyph / NAME / AGE / FLEET / CWD. The plain renderer is byte-frozen for the
    telegram bridge and audit-ls-coverage.py, so this is a SECOND renderer over the same
    model and row filters, never a shared format string. Live rows gain AGE and CWD; the
    engine rides as a tag on non-claude rows only.
    """
    from . import adopt as adopt_mod

    live_rows = [
        _table_row(
            "●",
            n,
            adopt_mod.age(rec) if rec else "-",
            str(m.get("fleet") or ""),
            str(m.get("cwd") or "") + engineargs.suffix(m),
            str(m.get("engine") or "claude"),
        )
        for n, m, rec in live
    ]
    rows, capped = _dormant_rows(dormant, show_all=show_all)
    dorm_rows = [
        _table_row(
            "○",
            e["name"],
            adopt_mod.age(e["mtime"]),
            "orphaned" if e.get("orphaned") else "",
            e["cwd"] + engineargs.suffix(e.get("mark")),
            e.get("engine", "claude"),
        )
        for e in capped
    ]
    dorm_foot = (
        [f"  … +{len(rows) - len(capped)} more — cct ls --all shows all"]
        if len(rows) - len(capped) > 0
        else []
    )
    adopt_rows = [
        _table_row(
            "○",
            (e["title"] or "(untitled)")[:28],
            adopt_mod.age(e["mtime"]),
            "",
            e["cwd"],
            e["engine"],
        )
        for e in shown
    ]
    adopt_foot = (
        [f"  + {hidden} hidden (untitled/test-debris) — cct ls --all"]
        if hidden and not show_all
        else []
    )
    live_names = {r[1] for r in live_rows}
    live_foot = [f"  ⚠ {n}: {why}" for n, why in sorted((risks or {}).items()) if n in live_names]
    sections: list[_Section] = [(header, live_rows, live_foot)]
    if remote:
        sections.append(
            (
                f"# remote ({len(remote)}) — other hosts, from the central DB",
                [_remote_table_row(e) for e in remote],
                [],
            )
        )
    if paneless:
        sections.append(
            (
                f"# pane-less ({len(paneless)}) — kind=call: no pane by design; cct send <name>"
                " stores in its inbox",
                [
                    _table_row(
                        "◇",
                        e["name"],
                        "-",
                        str(e.get("fleet") or ""),
                        e["cwd"],
                        e.get("engine", "claude"),
                    )
                    for e in paneless
                ],
                [],
            )
        )
    sections += [
        (f"# dormant ({len(rows)}) — resume: cct <name>", dorm_rows, dorm_foot),
        (f"# adoptable ({len(shown)}) — most recent first{adopt_note}", adopt_rows, adopt_foot),
    ]
    if show_all and broken:
        sections.append(
            (
                f"# broken ({len(broken)}) — mapping but no transcript; cannot resume",
                [
                    _table_row("✗", e["name"], "-", "", e["cwd"], e.get("engine", "claude"))
                    for e in broken
                ],
                [],
            )
        )
    _render_table(out, sections)


def _ls_json(
    out: TextIO,
    cfg: Config,
    live: list[tuple[str, dict[str, Any], float]],
    dormant: list[dict[str, Any]],
    broken: list[dict[str, Any]],
    *,
    unscoped: bool = False,
    memo: transcripts.Memo = None,
    risks: dict[str, str] | None = None,
    errors: dict[str, str] | None = None,
    flt: LsFilter | None = None,
    paneless: list[dict[str, Any]] | None = None,
    world: World | None = None,
) -> None:
    """Emit the ls model as a versioned JSON envelope (#44/#45-A).

    ``{"schema":1, "live", "dormant", "adoptable", "broken"}``: the seam the audit and
    external tools consume (CONTRACT-1 pin ii: shape drift is a hard fail). Every row
    carries its ``engine``; adoptable is the cross-engine ``unmanaged_all`` set, scoped to
    root+1lvl unless ``unscoped``. ``paneless`` is ADDITIVE (CALLS): the registered kind=call
    identities, their own healthy bucket.
    """
    import json as _json

    from . import adopt as adopt_mod

    adoptable = (
        []
        if flt is not None
        else adopt_mod.unmanaged_all(
            cfg, unscoped=unscoped, memo=memo, live={n for n, _m, _r in live}
        )
    )
    # ADDITIVE and only when filtering (the frozen schema-1 envelope is untouched otherwise):
    # `--host mac --json` has to be able to name the other host's rows.
    extra = {"remote": _remote_rows(cfg, flt)} if flt is not None else {}
    _json.dump(
        {
            **extra,
            "schema": 1,
            "live": [
                {
                    "name": n,
                    **{k: m.get(k, "") for k in ("engine", "fleet", "uuid")},
                    **mapping_mod.rolled_history(m),
                    **transcripts.chain_field(cfg, m, memo=memo),
                    **({"resume_risk": (risks or {})[n]} if n in (risks or {}) else {}),
                    **({"engine_error": errors[n]} if errors and n in errors else {}),
                    **_status_fields(cfg, n, str(m.get("uuid") or ""), m),
                    **_queued_field(cfg, m),
                    **_context_field(cfg, m, world, n),
                    **engineargs.field(m),
                }
                for n, m, _ in dbstatus.rows_on_one_connection(cfg, live)
            ],
            "dormant": [
                {
                    "name": e["name"],
                    "cwd": e["cwd"],
                    "uuid": e["uuid"],
                    "engine": e.get("engine", "claude"),
                    **({"orphaned": True} if e.get("orphaned") else {}),
                    **engineargs.field(e.get("mark")),
                    **mapping_mod.rolled_history(e),
                    **transcripts.chain_field(cfg, e, memo=memo),
                }
                for e in dormant
            ],
            "adoptable": [
                {
                    "engine": e["engine"],
                    "uuid": e["uuid"],
                    "cwd": e["cwd"],
                    "mtime": e["mtime"],
                    "title": e["title"],
                }
                for e in (adopt_mod.shown(cfg, a) for a in adoptable)
            ],
            "broken": [
                {"name": e["name"], "cwd": e["cwd"], "engine": e.get("engine", "claude")}
                for e in broken
            ],
            # CALLS: the pane-less identities, their own healthy bucket (never broken debris)
            "paneless": [
                {
                    "name": e["name"],
                    "cwd": e["cwd"],
                    "engine": e.get("engine", "claude"),
                    "fleet": e.get("fleet", ""),
                }
                for e in (paneless or [])
            ],
            # #55 ADDITIVE: headless runs registered with `cct run` (no tmux, no mapping); the
            # join keys burn, dash and chat apps need to name a transcript uuid.
            "runs": runs_mod.ls_rows(cfg),
        },
        out,
    )
    out.write("\n")


def ls_names(
    cfg: Config,
    *,
    as_json: bool = False,
    remote: bool = False,
    live: bool = False,
    out: TextIO | None = None,
) -> int:
    """Every mapped NAME and nothing else -- the R1 name-only query (cluster U0).

    WHY THIS IS A SEPARATE PATH AND NOT A RENDERER FLAG. `ls` collects live tmux state,
    adoptable transcripts and per-row metadata; measured on this host at 16.58s / 457KB, because
    its cost scales with the BIG host and the big host is the one you stand on (the sketch
    assumed the remote hop was the expensive operand -- the measurement inverted that: the server
    360ms, mac 362ms). The name set alone is 17.1ms, ~970x cheaper, because it is a directory
    listing plus the v2 record names.

    R1 MADE IT A PREREQUISITE rather than a convenience: a completion path on a 100ms budget
    cannot refresh inline at 16.58s, and with no inline refresh the slice cache's staleness
    stops being a tunable and becomes the whole design.

    NOTE WHAT THE SIGNATURE DOES NOT TAKE: no `World`, no tmux, no adopt scan. That absence IS
    the unit. It is what makes the query cheap, and it is also what makes it structurally
    read-only -- which is the guard the cluster design names for U0, where the new failure mode
    is "a READ that mutates" by creating a dir or writing an index. `all_names` catches OSError
    on a missing map dir and returns the empty set, so this creates nothing even on a host that
    has never run cct.
    """
    out = sys.stdout if out is None else out
    # --remote: the OTHER hosts' agents, from the local DB replica (never ssh) -- the source of
    # the tab-completion cache; empty, not an error, when the DB is off or cold
    if remote:
        remotels.kick_pull(cfg)  # detached + throttled: TAB never waits on the replica
    names = remotels.remote_names(cfg) if remote else mapping_mod.all_names(cfg)
    if live:  # --live: only names with a LIVE tmux session HERE (the peer-liveness probe, O6)
        up = set(Tmux(cfg).list_session_names())
        names = [n for n in names if n in up]
    if as_json:
        import json as _json

        _json.dump(names, out)
        out.write("\n")
    else:
        out.writelines(f"{name}\n" for name in names)
    return 0


_ADOPT_SNAPSHOT_TTL = 30.0  # seconds a default `cct ls` may reuse its adoptable section


def _adopt_snapshot_ttl(cfg: Config) -> float:
    """Seconds the adoptable snapshot lives: ``CCT_LS_ADOPT_TTL`` (0 = off), else 30 s.

    Off by default under the test harness so a test that seeds a transcript between two calls
    sees it; production gets the default.
    """
    default = 0.0 if cfg.test_mode else _ADOPT_SNAPSHOT_TTL
    raw = (cfg.env.get("CCT_LS_ADOPT_TTL") or "").strip()
    try:
        return max(0.0, float(raw)) if raw else default
    except ValueError:
        return default


_Adopt = tuple[list[dict[str, Any]], int, int, str]  # shown, hidden, total, indexing note


def _index_note(cfg: Config, progress: dict[str, int]) -> str:
    """The "indexing" header suffix, starting the detached builder when files are unindexed.

    The builder is single-flight (a flock), so every `ls` during a build is a cheap no-op here.
    """
    if not progress["pending"]:
        return ""
    if not transcripts.builder_running(cfg):
        argv = [*helper_argv(), "_index-build", "--cct-dir", cfg.cct_dir]
        env = cfg.child_env()
        env.pop("TMUX", None)
        env.pop("TMUX_PANE", None)
        with contextlib.suppress(OSError):
            _spawn_detached(argv, env)
    done = progress["total"] - progress["pending"]
    return f" — indexing transcripts in background ({done}/{progress['total']})"


def _adoptable_default(
    cfg: Config, scan: dict[str, dict[str, Any]], memo: transcripts.Memo, live: set[str]
) -> _Adopt:
    """``(shown, hidden, total, note)`` for the DEFAULT adoptable view, snapshot-cached.

    Even with the persisted title index a 45k-transcript store costs ~0.4 s of stat calls to
    stay honest, which is most of a warm `cct ls`. The default view (named + cwd exists) is a
    few hundred rows, so it is snapshotted for ``_adopt_snapshot_ttl`` seconds. The snapshot
    is re-filtered against the mappings read NOW, so a session adopted or started since is
    never listed twice; every other section (live, dormant, broken) is always fresh and
    ``--all`` / ``--json`` never use it.

    NEVER BLOCKS ON A COLD INDEX: more than ``_INLINE_SCAN_MAX`` unindexed files (first run
    after deploy: 419 s) start the detached builder and answer NOW, from the last snapshot of
    any age if there is one, else from what the index holds, with an "indexing N/M" note.
    """
    from . import adopt as adopt_mod

    path = os.path.join(cfg.cct_dir, "cache", "ls-adoptable.json")
    ttl = _adopt_snapshot_ttl(cfg)
    snap = read_json(path, default={}) if ttl > 0 else {}
    snap = snap if isinstance(snap, dict) and snap.get("root") == cfg.agent_root else {}
    now = time.time()
    held = {str(m.get("uuid")) for m in scan.values() if m.get("uuid")}

    def from_snap(note: str) -> _Adopt:
        rows = [r for r in snap.get("rows") or [] if r["uuid"] not in held]
        return rows, int(snap.get("hidden") or 0), int(snap.get("total") or 0), note

    if snap and 0 <= now - float(snap.get("at") or 0) < ttl:
        return from_snap("")
    progress: dict[str, int] = {}
    adoptable = adopt_mod.unmanaged_all(cfg, memo=memo, progress=progress, live=live)
    note = _index_note(cfg, progress)
    if note and snap:  # the last full answer beats a half-built one
        return from_snap(note)
    shown = [e for e in adoptable if e["title"] and os.path.isdir(e["cwd"])]
    hidden = len(adoptable) - len(shown)
    if ttl > 0 and not note:
        snapshot = {"at": now, "root": cfg.agent_root, "rows": shown, "hidden": hidden}
        snapshot["total"] = len(adoptable)
        with contextlib.suppress(OSError):
            write_json_atomic(path, snapshot)
    return shown, hidden, len(adoptable), note


def _adoptable_view(
    cfg: Config,
    scan: dict[str, dict[str, Any]],
    memo: transcripts.Memo,
    live: set[str],
    *,
    show_all: bool,
    unscoped: bool,
) -> _Adopt:
    """``(shown, hidden, total, note)`` of the adoptable bucket for the requested view."""
    from . import adopt as adopt_mod

    if not (show_all or unscoped):
        return _adoptable_default(cfg, scan, memo, live)
    progress: dict[str, int] = {}
    adoptable = adopt_mod.unmanaged_all(
        cfg, unscoped=unscoped, memo=memo, progress=progress, live=live
    )
    note = _index_note(cfg, progress)
    total = len(adoptable)
    # Default view (#36): NAMED-only + cwd-still-exists hides untitled + test-debris rows
    # (~32.9k of noise collapsed to a footer); --all restores everything
    if show_all:
        return adoptable, 0, total, note
    shown = [e for e in adoptable if e["title"] and os.path.isdir(e["cwd"])]
    return shown, total - len(shown), total, note


def ls(
    cfg: Config,
    world: World,
    *,
    as_json: bool = False,
    show_all: bool = False,
    unscoped: bool = False,
    table: bool | None = None,
    flt: LsFilter | None = None,
    out: TextIO | None = None,
) -> int:
    """List live sessions, dormant + broken mappings, and adoptable transcripts.

    Buckets (FLT-09/#44): live, dormant (resume via `cct <name>`), adoptable (adopt);
    broken only under --all. Default adoptable view (#36): NAMED-only + cwd-still-exists;
    --all restores the full list with the uuid column. All lists recency-sorted; one
    mapping scan per invocation (#43). #45-A: adoptable unifies all engines via
    ``adopt.unmanaged_all``, scoped to cct-root + 1 level (CONTRACT-2a) unless ``unscoped``;
    claude TEXT rows are byte-identical (external-scraper freeze), non-claude rows carry a
    trailing ``[engine]`` tag.

    ``flt`` (`--role/--active/--host/--org/--fleet`, combinable) narrows the roster: rows are
    filtered BEFORE the dormant classification and the resume-risk probe so a filtered `ls`
    does less work, never more, and the adoptable scan is skipped (see ``lsfilter``).
    """
    out = sys.stdout if out is None else out
    # roster-scoped caches: the path indexes live for this build only (R2), and the per-file
    # answers (last activity, roll marker) are served from disk for dormant, unchanged files
    transcripts.invalidate_path_index()
    transcripts.persist_load(cfg)
    try:
        return _ls(
            cfg,
            world,
            as_json=as_json,
            show_all=show_all,
            unscoped=unscoped,
            table=table,
            flt=flt if flt is not None and flt.any else None,
            out=out,
        )
    finally:
        transcripts.persist_save(cfg)


def _remote_rows(cfg: Config, flt: LsFilter | None) -> list[dict[str, Any]]:
    """Other hosts' rows from the local replica (never ssh), narrowed by the filter."""
    rows = remotels.remote_agents(cfg)
    if flt is not None:
        now = time.time()
        rows = [e for e in rows if flt.match_remote(e, now=now)]
    # `machine` is the DISPLAY name (a friendly label); `host` stays the internal key (cct.machines)
    return [{**e, "machine": machines.friendly(cfg, e["host"])} for e in rows]


def _ls(cfg: Config, world: World, **kw: Any) -> int:
    """The body of ``ls``, under ONE transcript folder scan for the whole listing (WO-4)."""
    with transcripts.scan_once(cfg):
        return _ls_body(cfg, world, **kw)


def _ls_body(
    cfg: Config,
    world: World,
    *,
    as_json: bool,
    show_all: bool,
    unscoped: bool,
    table: bool | None,
    flt: LsFilter | None,
    out: TextIO,
) -> int:
    """The body of ``ls``; see there."""
    # #43: ONE mapping scan per invocation, shared by the live + dormant buckets (R7)
    scan = scan_mappings(cfg)
    n_codex = sum(1 for m in scan.values() if m.get("engine") == "codex")
    transcripts.expect_lookups(len(scan) - n_codex, n_codex)
    live_set = set(world.tmux.list_session_names())
    full_scan = scan
    if flt is not None:
        # narrow the scan FIRST: the dormant classifier stats a transcript per row
        scan = {n: m for n, m in scan.items() if flt.match_local(n, m, live=n in live_set)}

    # Live sessions carry their mapping + recency so both the sort and the render
    # reuse the shared scan (#36 recency-sort; #43 no per-name re-read).
    live: list[tuple[str, dict[str, Any], float]] = []
    for n in world.tmux.list_session_names():
        if n.endswith("-grid"):
            continue
        m = full_scan.get(n) or {}
        if flt is not None and not flt.match_local(n, m, live=True):
            continue
        live.append((n, m, _live_recency(cfg, m)))
    live.sort(key=lambda t: t[2], reverse=True)
    # ONE chain memo per invocation, shared by the classifier and the JSON renderer below, so a
    # rolled chain is walked once per `ls` (CHAIN-41) now that the classifier follows it too.
    memo: transcripts.Memo = {}
    dormant, broken, paneless = (
        ([], [], [])
        if flt is not None and flt.active
        else classify_dormant(cfg, scan, live_set, memo=memo)
    )
    # CODEX-ID: computed ONCE per invocation, and this call is also the lazy capture backstop.
    risks = resume_risks(cfg, world, live)
    errors = {
        n: privacy.blank(cfg, {"note": note}, ("note",), (n,))["note"]
        for n, note in codexstart.ls_errors(world, live).items()
    }
    if as_json:
        # ONE chain memo per invocation, created here and dead when the command ends (R7:
        # never module-level, or a roll between two commands reads stale).
        _ls_json(
            out,
            cfg,
            live,
            dormant,
            broken,
            unscoped=unscoped,
            memo=memo,
            risks=risks,
            errors=errors,
            flt=flt,
            paneless=paneless,
            world=world,
        )
        return 0
    # #45-A: cross-engine adoptable (claude+codex+opencode), scoped to root+1lvl
    # unless --unscoped. Excludes mapped uuids (v2-aware), mtime-desc.
    remotels.kick_pull(cfg)  # a stale replica refreshes in the background, never inline
    remote = _remote_rows(cfg, flt)
    shown, hidden, total, note = (
        ([], 0, 0, "")  # a filtered ls is a roster query: no adoptable scan (see lsfilter)
        if flt is not None
        else _adoptable_view(cfg, scan, memo, live_set, show_all=show_all, unscoped=unscoped)
    )
    from . import adopt as adopt_mod

    shown = [adopt_mod.shown(cfg, e) for e in shown]  # a title is conversation text
    # Header: the per-host badge (#30 Q4); with no live session but transcripts left, a
    # TENTATIVE reboot hint (#30 Q2) that points at --all when every row is untitled (#36)
    header = f"# live ({len(live)}) {_host_badge()}"
    if not live and total:
        if shown:
            header += (
                f" — tmux server not running (reboot?); "
                f"{len(shown)} session(s) restorable with cct <name>"
            )
        else:
            header += (
                f" — tmux server not running (reboot?); "
                f"0 named restorable; {hidden} hidden — cct ls --all"
            )
    # LS-TABLE: the human (tty) view is an aligned table, the PIPED view is the frozen
    # format below (the bridge and audit-ls-coverage.py pipe); --table/--plain force either
    if _is_tty(out) if table is None else table:
        _ls_table(
            out,
            f"{header}  {machines.machine_line(cfg)}",
            live,
            dormant,
            shown,
            broken,
            show_all=show_all,
            hidden=hidden,
            risks={**risks, **errors},
            remote=remote,
            adopt_note=note,
            paneless=paneless,
        )
        return 0
    # ─────────────────────────────────────────────────────────────────────────
    # EVERYTHING BELOW IS BYTE-FROZEN (CONTRACT-1): external scrapers parse it.
    # Change it only with the consumers, never for looks — the table above is
    # where looks live.
    print(header, file=out)
    for n, m, _ in live:
        print(
            f"  ● {n:28} {m.get('engine', '?')}"
            + (f"  fleet={m['fleet']}" if m.get("fleet") else "")
            + engineargs.suffix(m),
            file=out,
        )
    # CALLS: the pane-less identities render as their OWN healthy bucket, right after live —
    # never as broken debris that "cannot resume" and invites cleanup
    _print_paneless(out, paneless)
    # #44 dormant bucket: named and low-cardinality, so shown by default
    _print_dormant(out, dormant, show_all=show_all)
    # Adoptable: default rows are name/age/cwd with NO uuid column (#36: restore by NAME);
    # --all adds the uuid[:8] hint and the untitled rows
    print(f"# adoptable ({len(shown)}) — most recent first{note}", file=out)
    _print_adoptable(out, shown, show_all=show_all)
    if hidden and not show_all:
        print(f"  + {hidden} hidden (untitled/test-debris) — cct ls --all", file=out)
    _print_broken(out, broken, show_all=show_all)  # #44: --all diagnostic tail
    if remote:
        _print_remote(out, remote)
    _print_errors(out, errors)
    return 0


# ── up (FLT-07/08) ──────────────────────────────────────────────────────────
def up(
    cfg: Config,
    world: World,
    project: str,
    roles: Sequence[str],
    *,
    engine: str = "",
    model: str = "",
    account: str = "",
    brief: str = "",
    fleet: str = "",
    pty: bool | None = None,
    cwd: str = "",
    out: TextIO | None = None,
) -> int:
    """Bring a whole fleet up detached, one member per role (FLT-07/08)."""
    out = sys.stderr if out is None else out
    project = names.slug(project)
    names.validate_name(project, what="project")
    fleet = names.slug(fleet) if fleet else project  # D-E2E-1: --fleet, default project
    if fleet != project:
        names.validate_name(fleet, what="fleet")
    if cwd:  # the same checks a single spawn's --cwd gets, before anything starts
        _fresh_cwd(cfg, world, SpawnArgs(cwd=cwd), "")
    started = skipped = 0
    for raw_role in roles:
        role = names.slug(raw_role)
        names.validate_name(role, what="role")
        # D-E2E-2: the COMPOSED name goes through the RES-23 allowlist too — no
        # bypass lane for name composition on any spawn path.
        name = names.validate_spawn_name(
            f"{project}-{role}", what="fleet member name", test_mode=cfg.test_mode
        )
        if world.has_live(name):
            print(f"cct up: '{name}' already live — skipping", file=out)
            skipped += 1
            continue
        sa = SpawnArgs(
            engine=engine,
            model=model,
            account=account,
            project=project,
            fleet=fleet,
            brief=brief,
            detach=True,
            pty=pty,
        )
        res = (
            resolve(cfg, world, SpawnArgs(positionals=[name]))
            if world.mapping(name)
            else Resolution(
                name=name,
                mode="fresh",
                cwd=cwd or _wd(cfg, project, fleet),
                explicit_project=project,
            )
        )
        try:
            launched = create_session(cfg, world, res, sa)
        except AlreadyUpError:  # a rival spawn or wake got there first: not an aborted batch
            print(f"cct up: '{name}' came up meanwhile — skipping", file=out)
            skipped += 1
            continue
        started += 1
        print(
            f"cct up: started '{name}' (engine={launched['engine']}"
            f"{', model=' + model if model else ''})",
            file=out,
        )
    print(
        f"cct up: fleet '{project}' — {started} started, {skipped} skipped. "
        f"List: cct who {project}",
        file=out,
    )
    return 0


def _wd(cfg: Config, project: str, fleet: str = "") -> str:
    """The fleet's working dir: the project's OWN directory if it exists, else the root.

    With no agent root, or `CCT_START_IN=here`, the fallback is the current directory.

    ROOT LOCK (2026-11-09): `agent_root/<project>` is usually gone now -- the project moved one
    level down into its org folder -- so this used to fall through to the root for every moved
    fleet. The launch gate would then catch it and substitute the ORG folder, which is safe but
    one level too shallow: `cct up` on the swarm-dashboard fleet belongs in cct/swarm-board, not
    in cct/. `registry.repo_dir` already answers exactly that, legacy depth-1 spellings
    included, so the gate downstream becomes the fallback it is meant to be rather than the
    thing that picks the directory.
    """
    p = registry.project_tree_dir(cfg, project, fleet)
    if os.path.isdir(p):
        return p
    return os.getcwd() if registry.rosters_in_state_dir(cfg) else cfg.agent_root


# ── grid (FLT-10) ───────────────────────────────────────────────────────────
def grid(cfg: Config, world: World, target: str, *, out: TextIO | None = None) -> int:
    """Tile a fleet's LIVE members into a read-only viewer session <target>-grid (FLT-10).

    Replaces any stale one; dormant members are skipped with a notice; excluded from
    monitor/reap (MON-10).
    """
    out = sys.stderr if out is None else out
    agents, _ = registry.fleet_agents(cfg, target)
    live_set = set(world.tmux.list_session_names())
    members = [e.get("tmux") or e.get("name") or "" for e in agents]
    live = [n for n in members if n in live_set and not n.endswith("-grid")]
    dormant = [n for n in members if n not in live_set]
    if dormant:
        print(
            f"cct grid: skipping {len(dormant)} dormant member(s): {', '.join(dormant)}", file=out
        )
    if not live:
        raise failed(f"cct grid: no live members for '{target}' (cct up {target} ...)")
    gname = f"{target}-grid"
    world.tmux.kill_session(gname)  # replace any stale grid
    sock = f"-L {cfg.tmux_socket} " if cfg.tmux_socket else ""
    base = [cfg.tmux_bin] + (["-L", cfg.tmux_socket] if cfg.tmux_socket else [])

    def viewer(member: str) -> str:
        # read-only attach; falls back to a keep-alive so the grid session
        # persists even with no client (headless) — interactive attach still
        # shows the member live.
        exe = shlex.quote(cfg.tmux_bin)
        return f"sh -c '{exe} {sock}attach -r -t ={member} 2>/dev/null; exec sleep 86400'"

    import subprocess

    def tmux_step(argv: list[str]) -> int:
        return subprocess.run(
            argv, env=cfg.child_env(), capture_output=True, check=False
        ).returncode

    rc = tmux_step(
        [
            *tmuxscope.start_prefix(cfg, Tmux(cfg)),
            *tmuxscope.no_new_privs_prefix(cfg),  # a grid tile is a pane too (review #1354 r1)
            *base,
            "new-session",
            "-d",
            "-s",
            gname,
            viewer(live[0]),
        ]
    )
    if rc != 0:  # no session: printing "tiling" + an Attach line would send the human nowhere
        errlog.note(cfg, "grid", "tmux new-session failed", f"rc {rc} for {gname}", throttle_s=3600)
        raise failed(f"cct grid: tmux could not create '{gname}' (rc {rc}); nothing to attach to")
    for n in live[1:]:
        rc = tmux_step([*base, "split-window", "-t", pane_target(gname), viewer(n)])
        if rc != 0:
            errlog.note(
                cfg, "grid", "tmux split-window failed", f"rc {rc} for {n} in {gname}",
                throttle_s=3600, key=n,
            )  # fmt: skip
    rc = tmux_step([*base, "select-layout", "-t", pane_target(gname), "tiled"])
    if rc != 0:
        errlog.note(
            cfg, "grid", "tmux select-layout failed", f"rc {rc} for {gname}", throttle_s=3600
        )
    world.tmux.set_option(gname, "prefix", "C-a")  # distinct prefix (FLT-10)
    print(f"cct grid: '{gname}' tiling {len(live)} member(s). Attach: cct {gname}", file=out)
    return 0


# ── fleet keys (FLT-11) ─────────────────────────────────────────────────────
def resolve_fleet_key(
    cfg: Config, name: str, *, project: str = "", fleet: str = ""
) -> tuple[str, str]:
    """Resolve an opencode per-fleet OpenRouter key (FLT-11): (fleet_used, key_path).

    Precedence --project, then --fleet, then a multi-hyphen-aware name-prefix walk; a miss
    refuses with the 3-option hint.
    """

    def keyfile(f: str) -> str:
        return os.path.join(cfg.key_dir, f + ".key")

    if project and os.path.isfile(keyfile(project)):
        return project, keyfile(project)
    if fleet and os.path.isfile(keyfile(fleet)):
        return fleet, keyfile(fleet)
    # name-prefix walk: a-b-c-dev -> try a-b-c, a-b, a
    parts = name.split("-")
    for i in range(len(parts) - 1, 0, -1):
        cand = "-".join(parts[:i])
        if os.path.isfile(keyfile(cand)):
            return cand, keyfile(cand)
    raise failed(
        f"cct: opencode session '{name}' has no resolvable fleet key. Provide one of:\n"
        f"  --project <name> + {cfg.key_dir}/<name>.key\n"
        f"  --fleet   <name> + {cfg.key_dir}/<name>.key\n"
        f"  a name-prefix match in {cfg.key_dir}/*.key\n"
        f"Create the .key file (mode 600) holding an OpenRouter key."
    )


def mistral_model(cfg: Config, model: str) -> bool:
    """Is `model` a `mistral/...` model AND the Mistral key path switched on (CCT_MISTRAL!=off)?"""
    if (cfg.env.get("CCT_MISTRAL") or "").strip().lower() == "off":
        return False
    return model.startswith("mistral/")


def resolve_mistral_key(cfg: Config, name: str, *, fleet: str = "") -> str:
    """The key FILE for a `mistral/` opencode spawn: `<fleet>.mistral.key`, else `mistral.key`.

    The provider key is shared (one Pro account); a per-fleet file wins when present. Agents
    never create keys: a miss refuses and tells the owner which file to create. The value is never
    read here, printed or logged.
    """
    if fleet:
        per_fleet = os.path.join(cfg.key_dir, f"{fleet}.mistral.key")
        if os.path.isfile(per_fleet):
            return per_fleet
    shared = os.path.join(cfg.key_dir, "mistral.key")
    if os.path.isfile(shared):
        return shared
    raise failed(
        f"cct: opencode session '{name}' uses a mistral/ model but there is no Mistral key. "
        f"The human must create {shared} (mode 600) holding the Mistral API key"
        + (f", or {cfg.key_dir}/{fleet}.mistral.key for this fleet only" if fleet else "")
        + ". Agents never create or paste keys."
    )
