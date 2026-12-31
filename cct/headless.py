"""Pane-less agents (CALLS re-scope 12-21): a registered cct identity with no tmux pane.

The root cause this fixes: the voice-call master used to be an unmapped name, so a fleet member
answering it had nowhere to put the answer — `cct send <call-master>` was refused as an unknown
target and only the refusal was logged (cct/sendoutcome.py), the payload lost. The fix is not a
special verb but a REAL registered identity: the call master (one master, code
name ``call-master``) is an agent like any other — mapping, registry row, fleet, status —
whose BODY is not a tmux pane but the Claude desktop app, driven through the call profile a
sibling slice serves.

A mapping whose ``kind`` rider is ``"call"`` marks the identity pane-less. Every verb then has
one of exactly two safe behaviours:

  * ``send`` ACCEPTS the message and STORES it in the identity's inbox
    (:func:`receive` -> :func:`store`) — nothing typed, nothing woken, rc 0. The master reads
    the inbox through :func:`messages` (a seq cursor, so "what arrived since my last look" is
    exact even for same-second rows). Retention: rows older than
    CCT_HEADLESS_RETENTION_HOURS (default 24) leave the inbox on write — a row with no ts goes
    with them (retention applies to it too, and it can never be judged "recent") — and are
    KEPT in ``headless/archive/<name>.jsonl``: no message is ever deleted; one message is
    capped at CCT_HEADLESS_MAX_BYTES (default 4096) — refused, never truncated.
  * everything that would need a pane REFUSES with a clear message (:func:`refuse_verb`):
    the bare attach/resume path (resolve), kill, restart, peek, compact. Autorevive, recover
    and the idle reaper are safe by CONSTRUCTION: a pane-less mapping is registered with an
    empty uuid and is never a live tmux session, so no revive plan ever lists it.

Private fleets, both directions, enforced here (the master must not become a way around the
privacy wall): a private-fleet agent's message to a pane-less identity is refused before
anything is stored, and a pane-less identity's send to a private-fleet agent is refused before
anything is typed or woken (:func:`refuse_private_target`). Message text is DATA: stored and
returned as-is, never executed, never turned into commands. THE INBOX IS FLEET-VISIBLE BY
DESIGN, the same trust level as every agent-to-agent send: the bus row of a stored send
carries the payload verbatim (any agent reads it with `cct log`), and the store file sits in
the shared CCT_DIR — a private fleet is the only wall, and it holds both ways.

The call master's MCP profile (the tool surface a future slice serves to the Claude desktop
app) pins the sender of every CLI it runs to the identity with :func:`pin_call_sender` — the
primitive this module keeps; the profile itself is NOT part of this layer.

WHO MAY CREATE ONE: a pane-less identity is where a whole fleet's replies land, so its
registration is HUMAN-ONLY — the same measured check ``cct org set-private`` and friends use
(``isolation._not_human``; legacy-proof strength until root installs the strict proof, exactly
like set-private), with the same ``isolation-audit.jsonl`` row for every attempt, allowed or
refused. An agent that tries is refused; and a name that already exists — a hosted session, a
pane-less identity, or a plain roster row — is NEVER overwritten: registration creates, it
never rewrites. REMOVAL is the human-gated ``cct archive`` (r2 finding 3): the roster row and
the inbox go with the mapping — cleared inbox rows are kept in the archive file, never
resurrected — and the human's archive -> re-register workflow completes (the retired record is
set aside, the
``--force-new-identity`` mechanism); ``cct unarchive`` resurrects the identity whole, behind
the same human gate. Every verb that would rewrite the identity's mapping behind the gate
(plain ``register --name``, ``set-fleet``, ``rename-fleet``, ``repoint``) refuses it instead;
``tag`` and ``role`` are for the identity itself, a manager of its fleet and the human
(:func:`refuse_rewrite`); and a RETIRED name stays RESERVED (r3 finding 1):
``--force-new-identity`` refuses it too, so no agent can squat the call master's name in the
archive -> re-register window — only the human-gated re-register takes it back.
"""

from __future__ import annotations

import contextlib
import hmac
import json
import os
import sys
import time
import unicodedata
from typing import TYPE_CHECKING, Any

from . import display, legacy, names, privacy, privdirs, registry, sendkeys
from . import mapping as mapping_mod
from .bus import log_message
from .errors import EXIT_BLOCKED, EXIT_OK, CctError, usage
from .jsonio import append_lines, locked, read_json, write_json_atomic

if TYPE_CHECKING:
    from .config import Config
    from .resolve import World

__all__ = [
    "KIND",
    "STATUS",
    "clear_inbox",
    "enroll",
    "inbox_command",
    "is_headless",
    "is_headless_name",
    "messages",
    "old_call_names",
    "pin_call_sender",
    "proven",
    "purge_roster",
    "receive",
    "refuse_private_target",
    "refuse_rewrite",
    "refuse_unproven",
    "refuse_verb",
    "register",
    "store",
]

KIND = "call"  # the mapping rider that marks a pane-less identity
STATUS = "stored"  # the bus row's status: accepted into the pane-less inbox, not typed anywhere
MAX_BYTES = (
    4096  # one stored message is capped at this many bytes; CCT_HEADLESS_MAX_BYTES overrides
)
RETENTION_HOURS = (
    24.0  # stored rows older than this are pruned on write; CCT_HEADLESS_RETENTION_HOURS overrides
)
_TS = "%Y-%m-%dT%H:%M:%SZ"  # the bus stamp format: fixed-width, so string order == time order
AS_ENV = "CCT_HEADLESS_AS"  # an outside session says which pane-less identity it is ...
TOKEN_ENV = "CCT_HEADLESS_TOKEN"  # noqa: S105 -- ... and proves it: an env NAME, never a value
# one text for every cause, so it never says which part of the proof failed
UNPROVEN = "cct: refused: not proven to be that pane-less identity (docs/OUTSIDE-SESSIONS.md)"
INBOX_USAGE = "cct: usage: cct inbox --headless <name> [--since <seq>] [--json] | done <seq>"


def _max_bytes(cfg: Config) -> int:
    try:
        return max(1, int(cfg.env.get("CCT_HEADLESS_MAX_BYTES") or MAX_BYTES))
    except ValueError:
        return MAX_BYTES  # an unparseable cap is the default, never a crash


def _retention_hours(cfg: Config) -> float:
    try:
        return max(0.0, float(cfg.env.get("CCT_HEADLESS_RETENTION_HOURS") or RETENTION_HOURS))
    except ValueError:
        return RETENTION_HOURS  # an unparseable window is the default, never a crash


def is_headless(m: dict[str, Any] | None) -> bool:
    """True when a MAPPING record is a pane-less identity (kind=call)."""
    return str((m or {}).get("kind") or "") == KIND


def is_headless_name(cfg: Config, name: str) -> bool:
    """True when `name` is a registered pane-less identity (never a crash on unknowns).

    The lookup goes through the DEGRADE listing path, and a cfg that cannot answer the
    store question at all — a unit-test double with no db kill-switch or mapping-store
    attrs (gate train 321: `kill` on a SimpleNamespace cfg) — reads as NOT headless, the
    same RSM-17 downgrade every listing path takes: the verb guard sits FIRST on paths
    shared with such fakes, so it must never be what crashes them. A cfg that degraded
    cannot be carrying a registered identity.
    """
    try:
        m = mapping_mod.load_listing(cfg, name)
    except AttributeError:  # the store layer asked the cfg for an attr a double lacks
        return False
    return is_headless(m)


def old_call_names(name: str) -> tuple[str, ...]:
    """The call agent's former names, which `cct calls adopt` moves to `name`, its name now."""
    return tuple(n for n in legacy.names("call_names") if n != name)


def refuse_moved_name(cfg: Config, name: str) -> None:
    """The name the call identity was moved away from stays reserved, as a retired one does.

    Agents still know it from old messages: whoever took it would get the replies meant for the
    call. The human's `cct register --headless` does not come through here. While the old names
    cannot be read no new agent gets a name; one that has a mapping goes on.
    """
    try:
        if name not in legacy.names("call_names"):
            return
    except legacy.LegacyError:
        if mapping_mod.load_listing(cfg, name) is not None:
            return
        raise
    now = display.call_name(cfg)
    if name != now and is_headless_name(cfg, now) and mapping_mod.load_listing(cfg, name) is None:
        raise CctError(
            f"cct: '{name}' is the former name of the call agent, which is now '{now}': "
            f"nothing may take it",
            EXIT_BLOCKED,
        )


def refuse_verb(cfg: Config, name: str, verb: str, what: str) -> None:
    """Raise the pane-less refusal when `name` is one; return silently when it is not.

    The one guard every pane-needing verb calls at its local entry. A DEGRADED mapping read
    (corrupt, or written by a newer cct) must read as "not headless", never crash the verb —
    the same RSM-17 downgrade every listing path takes.
    """
    if is_headless_name(cfg, name):
        raise CctError(
            f"cct {verb}: '{name}' is a registered pane-less agent (kind {KIND}) — {what}. "
            f'Talk to it with: cct send {name} "..."',
            EXIT_BLOCKED,
        )


def refuse_rewrite(
    cfg: Config, world: World, name: str, m: dict[str, Any] | None, verb: str
) -> None:
    """Refuse a label change (`cct tag`, `cct role`) on a pane-less identity by an outsider (X37).

    Free for the human, for a manager of its fleet and for the identity itself. The caller is the
    session this process is MEASURED to run in, so the identity's own pane-less body, which nothing
    can measure, does not pass either. A manager is one by the role `cct role` stored behind the
    human gate: a name or a roster role is something an agent can give itself.
    """
    if not is_headless(m):
        return
    from . import isolation, lifecycle, roles

    who = isolation._not_human(cfg)  # noqa: SLF001 -- the one shared human check
    if not who:
        return
    caller = lifecycle.self_session_name(cfg, world)
    if caller and name == caller:
        return
    boss = (mapping_mod.load_listing(cfg, caller) if caller else None) or {}
    fleet = str((m or {}).get("fleet") or "")
    if fleet and boss.get("fleet") == fleet and roles.is_manager(str(boss.get("role") or "")):
        return
    isolation._audit(  # noqa: SLF001 -- the one shared audit file
        cfg,
        {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "scope": f"headless/{name}",
            "verb": f"{verb}-headless",
            "to": {"name": name},
            **isolation.who_fields(who),
            "verdict": "refused",
        },
    )
    raise CctError(
        f"cct {verb}: '{name}' is a registered pane-less agent (kind {KIND}) — only the human, a "
        f"manager of its fleet (one set with `cct role`) or the agent itself may change its "
        f"labels ({who})",
        EXIT_BLOCKED,
    )


def register(
    cfg: Config,
    name: str,
    *,
    desc: str = "",
    project: str = "",
    fleet: str = "",
    engine: str = "claude",
    who: str | None = None,
) -> int:
    """`cct register --headless --name <n> --project <p> [--fleet f] "<desc>"` (human-only).

    Creates the identity a pane-less body (the Claude desktop app behind the call profile)
    needs: a mapping whose ``kind`` rider is ``call`` — with an EMPTY uuid and no cwd, which
    is what keeps recover/autorevive from ever reviving it — plus a normal registry row so
    `cct ls`, the roster and the fleet views see it like any agent.

    HUMAN-ONLY (r1 finding 1): any agent could squat or rewrite the identity's fleet, project
    and inbox, so the verb reuses the one shared human check (``isolation._not_human``) and
    writes the same audit row for every attempt. An ACTIVE name of ANY kind is never
    overwritten: a hosted session, another pane-less identity, or a plain roster row all
    refuse — registration creates, it never rewrites. The ONE exception is the documented
    workflow's second half (r2 finding 3): a name whose only mapping is an ARCHIVED
    kind=call identity is a RETIRED one, so the human's re-register sets the retired record
    aside (kept) and takes the name in ONE step (``mapping.create_paneless``): it is whole or it
    changed nothing, and the name is never free in between (X36). Run again after a crash, it
    finishes what is missing.

    `who`: the human check's verdict when the caller has already asked it (`cct calls adopt`,
    whose one-time dash proof cannot be spent twice); None asks here.
    """
    names.validate_name(name, what="--name value")
    if not project:
        raise usage(
            "cct register --headless: pass --project <repo> (a pane-less agent has no cwd to "
            "infer it from)"
        )
    names.validate_name(project, what="--project value")
    from . import isolation

    existing = mapping_mod.load(cfg, name)
    # the re-register half of the human's archive -> re-register workflow: the name's only
    # mapping is an ARCHIVED kind=call identity the human retired (a stale roster row from a
    # pre-r3 archive may also survive — it goes with the retirement)
    retired = None if existing is not None else mapping_mod.load_archived(cfg, name)
    re_register = retired is not None and is_headless(retired)
    in_roster = existing is None and not re_register and name in registry.all_agent_names(cfg)
    if who is None:
        who = isolation._not_human(cfg)  # noqa: SLF001 -- the one shared human check
    verdict = "failed"  # the audit row is written AFTER the outcome, so it never claims one
    try:
        _admit(name, existing, who=who, in_roster=in_roster)
        if existing is not None:
            m = _finish(cfg, name, existing)
        else:
            m = mapping_mod.create_paneless(
                cfg,
                name,
                journal_op="headless-register",
                cwd="",
                uuid="",
                engine=engine,
                project=project,
                fleet=fleet,
                working_on=desc or "",  # carried on the mapping so a gated unarchive restores it
                kind=KIND,
            )
            if re_register:
                purge_roster(cfg, name)  # a stale pre-r3 row is the retired identity's
        enroll(cfg, name, m)
        verdict = "ok"
    except CctError as e:
        verdict = "refused" if e.exit_code == EXIT_BLOCKED else verdict
        raise
    finally:
        isolation._audit(  # noqa: SLF001 -- the one shared audit file: every attempt leaves a row
            cfg,
            {
                "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "scope": f"headless/{name}",
                "verb": "register-headless",
                "to": {"project": project, "fleet": fleet, "engine": engine},
                **isolation.who_fields(who),
                "verdict": verdict,
            },
        )
    fleet = str(m.get("fleet") or "")
    print(
        f"cct register: '{name}' is a pane-less agent (kind {KIND}), project {m.get('project')}"
        f"{f', fleet {fleet}' if fleet else ''} — sends to it are stored in its inbox"
    )
    return EXIT_OK


def _admit(name: str, existing: dict[str, Any] | None, *, who: str, in_roster: bool) -> None:
    """Refuse a registration by anyone but the human, or onto a name that is not free."""
    if who:
        raise CctError(
            f"cct register --headless: refused: only the human at a terminal may register a "
            f"pane-less (kind {KIND}) identity ({who}) — a fleet's replies land in its inbox, "
            f"so the identity is not a fleet member's to create or rewrite",
            EXIT_BLOCKED,
        )
    if existing is not None and not is_headless(existing):
        raise CctError(
            f"cct register --headless: '{name}' is already a hosted session — a pane-less "
            f"identity cannot take a live agent's name",
            EXIT_BLOCKED,
        )
    if in_roster:
        raise CctError(
            f"cct register --headless: '{name}' is already in a fleet roster — an existing "
            f"name of any kind is never overwritten",
            EXIT_BLOCKED,
        )


def _finish(cfg: Config, name: str, existing: dict[str, Any]) -> dict[str, Any]:
    """Complete a registration that died half way (retired record or roster row left behind).

    The identity as it was first registered stands; a whole one is refused, never rewritten.
    """
    if not mapping_mod.finish_paneless(cfg, name) and name in registry.all_agent_names(cfg):
        raise CctError(
            f"cct register --headless: '{name}' is already a registered pane-less identity "
            f"— an existing name is never overwritten (the human archives it first, then "
            f"re-registers)",
            EXIT_BLOCKED,
        )
    print(
        f"cct register: finishing the interrupted registration of '{name}' as it was first asked",
        file=sys.stderr,
    )
    return existing


def enroll(cfg: Config, name: str, m: dict[str, Any]) -> None:
    """Write the roster row of the pane-less identity `name` from its mapping `m`."""
    project = str(m.get("project") or "")
    registry.upsert(
        cfg,
        project,
        name,
        fleet=str(m.get("fleet") or ""),
        engine=str(m.get("engine") or "claude"),
        cwd="",
        project=project,
        session_id="",
        working_on=str(m.get("working_on") or "") or None,
    )


def purge_roster(cfg: Config, name: str) -> None:
    """Remove `name`'s row from every repo registry, each under its own lock.

    The roster row of a kind=call identity is a reflection of its registration, so it goes
    with the identity when the human retires it (``cct archive``, r2 finding 3 — otherwise the
    roster advertises an identity whose mapping is gone, and the human's re-register
    deadlocks on "already in a fleet roster") and when a stale pre-r3 row survives into a
    re-register. Corrupt or shapeless registry files are skipped, never a crash.
    """
    for path in registry.all_paths(cfg):
        with locked(path):
            d = read_json(path)
            if not isinstance(d, dict):
                continue
            agents = d.get("agents")
            if not isinstance(agents, dict):
                continue
            kept = {
                k: v
                for k, v in agents.items()
                if not (isinstance(v, dict) and v.get("name") == name)
            }
            if len(kept) != len(agents):
                d["agents"] = kept
                write_json_atomic(path, d, indent=2)


def clear_inbox(cfg: Config, name: str) -> int:
    """Empty the identity's inbox into its archive; the rows moved. Never a failure.

    CALLS r2 finding 3: archiving a kind=call identity CLEARS its inbox, so its rows can never
    rejoin a fresh identity's stream mid-seq. They are KEPT in ``archive_path``; an inbox that
    cannot be filed there stays where it is. Documented behaviour: ``cct unarchive`` does NOT
    resurrect cleared rows; the restored identity starts from an empty inbox.

    THE ``.lock`` FILE STAYS, always: a sender waiting on it would wake up holding a lock on a
    file without a name, the next sender would lock a new one, and the two would overwrite each
    other's rows (534 of 10012 accepted messages lost in the review of #1628).
    """
    mf = _path(cfg, name)
    if not (os.path.exists(mf) or os.path.exists(mf + ".tmp")):
        return 0
    moved = 0
    try:
        with locked(mf):
            with contextlib.suppress(FileNotFoundError):
                with open(mf, "rb") as fh:
                    append_lines(archive_path(cfg, name), fh.read())
                moved = len(_rows(mf))
                _close_archive(cfg, name)
                os.remove(mf)
            _set_aside_tmp(cfg, name)
    except OSError as e:
        print(f"cct: the inbox of '{name}' could not be archived, kept: {e}", file=sys.stderr)
        return 0
    return moved


def _close_archive(cfg: Config, name: str) -> None:
    """Before an inbox is cleared and its seq starts at 1 again: put the old read mark aside.

    ``<archive>.cleared`` says where the next identity's archived rows begin; the cursor file is
    moved into the archive folder. ONLY under the inbox lock.
    """
    arc = archive_path(cfg, name)
    with contextlib.suppress(FileNotFoundError):
        write_json_atomic(arc + ".cleared", {"at": os.path.getsize(arc)})
    with contextlib.suppress(FileNotFoundError):
        kept = os.path.join(os.path.dirname(arc), os.path.basename(_cursor_path(cfg, name)))
        privdirs.makedirs(os.path.dirname(kept), 0o700)
        os.rename(_cursor_path(cfg, name), f"{kept}.{time.time_ns()}")


def _set_aside_tmp(cfg: Config, name: str) -> None:
    """Move a killed store's ``.tmp`` rewrite into the archive folder; nothing is deleted.

    Its message was never accepted, so it joins neither the inbox nor the archived rows; it is
    kept as ``<inbox>.tmp.<ns>.unaccepted``. ONLY under the inbox lock.
    """
    tmp = _path(cfg, name) + ".tmp"
    if not os.path.exists(tmp):
        return
    kept = os.path.join(os.path.dirname(archive_path(cfg, name)), os.path.basename(tmp))
    privdirs.makedirs(os.path.dirname(kept), 0o700)
    os.rename(tmp, f"{kept}.{time.time_ns()}.unaccepted")


def _path(cfg: Config, name: str) -> str:
    """``<cct_dir>/headless/<name>.jsonl``: the identity's inbox, its own store.

    NOT the parked-mail inbox (cct/inbox.py): that store is drained-and-unlinked by a revive
    that never comes here, and its rows carry no cursor. This one is append-only with a seq
    per row, so `messages(since)` is exact and the retention prune is a bounded rewrite.
    """
    return os.path.join(cfg.cct_dir, "headless", f"{name}.jsonl")


def _cursor_path(cfg: Config, name: str) -> str:
    """``<inbox>.cursor``: the seq up to which the outside session marked its mail read."""
    return _path(cfg, name) + ".cursor"


def _cursor(cfg: Config, name: str) -> int:
    d = read_json(_cursor_path(cfg, name))
    seq = d.get("seq") if isinstance(d, dict) else None
    return seq if isinstance(seq, int) else 0


def archive_path(cfg: Config, name: str) -> str:
    """``<cct_dir>/headless/archive/<name>.jsonl``: every row that left the inbox, append-only."""
    return os.path.join(cfg.cct_dir, "headless", "archive", f"{name}.jsonl")


def _lines(path: str) -> list[tuple[bytes, dict[str, Any] | None]]:
    """(raw line, its row or None when it is not one) in FILE ORDER (== arrival order)."""
    out: list[tuple[bytes, dict[str, Any] | None]] = []
    with open(path, "rb") as fh:
        for line in fh:
            if not line.strip():
                continue
            try:
                rec = json.loads(line.decode("utf-8", "replace"))
            except ValueError:
                rec = None
            out.append((line, rec if isinstance(rec, dict) else None))
    return out


def _rows(path: str) -> list[dict[str, Any]]:
    """Parsed store rows in FILE ORDER; a corrupt line is skipped, not fatal."""
    try:
        return [rec for _line, rec in _lines(path) if rec is not None]
    except OSError:
        return []


def store(cfg: Config, name: str, sender: str, text: str) -> dict[str, Any]:
    """Append one inbox row for the pane-less `name`; return the row written.

    One cap per message (refused, never truncated) and one retention prune per write (rows
    past the window go, ts-less rows with them — a row with no ts can never be judged
    "recent", so the retention window applies to it too, r2 nit 5). What goes, a corrupt line
    included, is first filed in ``archive_path``: history is never deleted. The seq is
    max-over-all-rows + 1, taken under the lock, so a prune can never reissue a cursor.
    """
    try:
        size = len(text.encode("utf-8"))
    except UnicodeEncodeError:
        raise usage("cct send: the reply is not valid UTF-8 text — re-send it as UTF-8") from None
    if size > _max_bytes(cfg):
        raise usage(
            f"cct send: the message to '{name}' is over the pane-less inbox cap "
            f"({_max_bytes(cfg)} bytes) — send a one-line answer, or say where the long one lives"
        )
    mf = _path(cfg, name)
    with locked(mf):
        # an inbox that is there but cannot be read refuses the send: never rewritten as empty
        prev: list[tuple[bytes, dict[str, Any] | None]] = []
        with contextlib.suppress(FileNotFoundError):
            prev = _lines(mf)
        cutoff = time.strftime(_TS, time.gmtime(time.time() - _retention_hours(cfg) * 3600))
        keep: list[dict[str, Any]] = []
        gone: list[bytes] = []
        for line, r in prev:
            if r is not None and str(r.get("ts") or "") >= cutoff:
                keep.append(r)
            else:
                gone.append(line)
        append_lines(archive_path(cfg, name), b"".join(gone))
        seq = max((int(r.get("seq") or 0) for _line, r in prev if r is not None), default=0) + 1
        row: dict[str, Any] = {
            "seq": seq,
            "ts": time.strftime(_TS, time.gmtime()),
            "from": sender,
            "text": text,
        }
        keep.append(row)
        tmp = mf + ".tmp"
        _set_aside_tmp(cfg, name)  # an earlier killed store's: "w" below would overwrite it
        with open(tmp, "w", encoding="utf-8") as fh:
            # no surrogate fallback needed: the cap gate above already ENCODED the text
            # (a lone surrogate is refused there), and the other fields are stamped
            fh.write("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in keep))
        os.replace(tmp, mf)
    from . import hooks

    hooks.emit("inbox", name=name, sender=sender, text=text)  # PLG-01 parity with a parked row
    return row


def messages(cfg: Config, name: str, since: int = 0) -> list[dict[str, Any]]:
    """The identity's inbox rows with ``seq`` strictly greater than `since`, oldest first.

    The read API the call profile's tools call: `since` is the seq of the last row the caller
    already saw (0 = everything), so a poll after a call returns exactly "what arrived since".
    """
    return [
        {"seq": r.get("seq"), "ts": r.get("ts"), "from": r.get("from"), "text": r.get("text")}
        for r in _rows(_path(cfg, name))
        if int(r.get("seq") or 0) > since
    ]


def receive(
    cfg: Config,
    world: World,
    target: str,
    msg: str,
    *,
    kind: str,
    high: bool,
    from_override: str,
    tree: str | None = None,
) -> int:
    """A send aimed at a pane-less identity: store it, never type, never wake.

    Mirrors the --on-wake park's discipline (it is also an ACCEPTED delivery, not a refusal):
    the unknown-sender sentinel fires the same way, and the bus row records what was accepted
    with status ``stored``. Refusals come first: a private-fleet sender never reaches the
    store (rc 10, the privacy wall holds in this direction too), and the per-message cap
    refuses inside :func:`store` before anything is written.
    """
    from . import alerts, orgs, sendledger
    from .messaging import _claimant, _row_sender, resolved_sender_prov

    sender, prov = resolved_sender_prov(cfg, world, from_override)
    real = _claimant(cfg, world, sender, prov, from_override, tree)
    for who in (sender, real):  # a borrowed name does not lift the real session's wall
        if not privacy.is_no_agent(cfg, who):  # the human and cct write while the list is lost
            privacy.refuse(cfg, who, "send")  # no private text in a pane-less inbox, ever
    alerts.note_unknown_sender(
        cfg, world, target=target, text=msg, sender=sender, provenance=prov, kind=kind
    )
    sendledger.depart(cfg, target, kind)
    sendkeys.handed()
    row = store(cfg, target, f"{real} (as {sender})" if real else sender, msg)
    sender, prov = _row_sender(cfg, sender, prov, real)
    log_message(
        cfg,
        sender,
        target,
        orgs.project_of_cwd(cfg, os.getcwd()),
        "high" if high else "normal",
        kind,
        msg,
        party=real,
        status=STATUS,
        target_state="paneless",
        provenance=prov,
    )
    sendkeys.saw(sendkeys.STORED)
    print(
        f"cct send: '{target}' is a registered pane-less agent — message STORED in its inbox "
        f"(seq {row['seq']}; nothing typed, nothing woken). It reads its inbox with the call "
        f"tools.",
        file=sys.stderr,
    )
    return EXIT_OK


def refuse_private_target(cfg: Config, world: World, target: str, from_override: str = "") -> None:
    """Refuse when the CALL identity sends to a private-fleet agent; return when it is not.

    Called on the send path BEFORE any revive: waking a private agent is already contact, so
    the guard runs ahead of the revive attempt, not only ahead of the typing. The sender is
    resolved only when the target IS private (a cached set lookup in the common case), so the
    ordinary send path pays nothing.
    """
    if not privacy.is_private(cfg, target):
        return
    from .messaging import resolved_sender_prov

    sender, _prov = resolved_sender_prov(cfg, world, from_override)
    if is_headless_name(cfg, sender):
        raise CctError(
            f"cct send: '{target}': {privacy.STUB} — the pane-less call identity never messages "
            f"a private fleet",
            privacy.EXIT_PRIVATE,
        )


def pin_call_sender(cfg: Config, clone: str = "") -> str:
    """Pin every CLI the call master's MCP server runs to the call identity.

    The IDENTITY-layer primitive the call profile (a sibling slice owns the profile surface)
    calls at startup: without the pin, the desktop app's sends would claim no one. Refuses to
    serve unless the identity is REGISTERED as pane-less — an unregistered claim
    would put the call agent's rows on the bus with nothing behind them, the exact ghost the
    identity ladder exists to prevent. The pin is CCT_SEND_ORIGIN in the child env: "set by
    cct", the same mechanism a `cct run` lane uses, and the ladder still labels the claim
    CLAIMED (never established) on every row.
    """
    name = clone or display.call_name(cfg)  # a voice clone: its caller has checked its binding
    if not is_headless_name(cfg, name):
        raise usage(
            f"the call master's MCP profile: '{name}' is not registered as a pane-less "
            f'agent — register it first: cct register "..." --name {name} --headless '
            f"--project <repo> --fleet <fleet>"
        )
    cfg.env["CCT_SEND_ORIGIN"] = name
    cfg.process_env["CCT_SEND_ORIGIN"] = name  # child_env(): every CLI the server runs
    return name


# ── outside sessions: proof by token, and the inbox from a shell ────────────
def secret_name(name: str) -> str:
    """The secret that proves `name` (CCT_SECRET_CMD, or a 0600 file under ~/.cct/secrets/)."""
    return f"cct/headless/{name}_token"


def proven(cfg: Config) -> str:
    """The pane-less identity this process PROVES it speaks for, or ''.

    It proves "holds the secret", not "is that agent": every process of the same user can read
    the secret, so a sender named this way is CLAIMED and no right may ever hang on the name.
    The secret and the registration come from the ACCOUNT's own config, never the caller's,
    and no process under an agent passes. No message or log line carries the token.
    """
    from . import provenance, secretprov
    from .config import Config as Cfg

    name = cfg.env.get(AS_ENV) or ""
    token = (cfg.env.get(TOKEN_ENV) or "").strip()
    try:
        names.validate_name(name, what=AS_ENV)
        own = secretprov.own_env()
        want = secretprov.read_own(secret_name(name), own)
        # bytes: compare_digest raises on a non-ASCII str
        if not hmac.compare_digest(
            token.encode("utf-8", "replace"), want.encode("utf-8", "replace")
        ):
            return ""
        if provenance.kernel_agent(cfg) or not is_headless_name(Cfg.from_env(own), name):
            return ""
    except (CctError, secretprov.SecretError, OSError):
        return ""
    return name


def sender_prov(cfg: Config) -> tuple[str, str] | None:
    """``(sender, provenance)`` of a process that says CCT_HEADLESS_AS: the name, or unknown.

    None = the proof fails and an agent is above: an agent must not hide behind the claim, and
    it is never the human, so the identity ladder names it as always.
    """
    from . import provenance
    from .messaging import UNKNOWN_AGENT

    name = "" if cfg.env.get("CCT_SEND_ORIGIN") else proven(cfg)
    if name:
        return name, provenance.CLAIMED
    return None if provenance.kernel_agent(cfg) else (UNKNOWN_AGENT, provenance.UNKNOWN)


def refuse_unproven(cfg: Config, *, other_claim: bool = False) -> str:
    """The proven identity, '' when none is claimed; raise on a claim that does not hold.

    A second claim about the sender beside CCT_HEADLESS_AS is refused too: it would be open
    which one wins.
    """
    if not cfg.env.get(AS_ENV):
        return ""
    name = "" if other_claim or cfg.env.get("CCT_SEND_ORIGIN") else proven(cfg)
    if not name:
        raise CctError(UNPROVEN, EXIT_BLOCKED)
    return name


def inbox_command(cfg: Config, argv: list[str], who: str) -> int:
    """`cct inbox --headless <name> ...`; `who` is :func:`refuse_unproven`'s answer.

    Reading is for the identity (proven) and the human at a terminal; `done` only for the
    identity, so a human looking never marks its mail read.
    """
    as_json = "--json" in argv
    rest = [a for a in argv if a != "--json"]
    mark: int | None = None
    since: int | None = None
    if len(rest) == 3 and rest[1] == "done":
        mark = _seq(rest[2])
    elif len(rest) == 3 and rest[1] == "--since":
        since = _seq(rest[2])
    elif len(rest) != 1:
        raise usage(INBOX_USAGE)
    name = rest[0]
    names.validate_name(name, what="--headless value")
    if who != name:
        from . import isolation

        if who or mark is not None or isolation._not_human(cfg):  # noqa: SLF001 -- the shared check
            raise CctError(UNPROVEN, EXIT_BLOCKED)
    registered = is_headless_name(cfg, name)
    if not registered:
        raise usage(f"cct inbox: '{name}' is not a registered pane-less agent")
    if mark is not None:
        print(f"cct inbox: '{name}' has read up to {_done(cfg, name, mark)}")
        return EXIT_OK
    return _show(cfg, name, since, as_json=as_json)


def _seq(text: str) -> int:
    if not (text.isascii() and text.isdigit() and len(text) < 19):
        raise usage(INBOX_USAGE)
    return int(text)


def _done(cfg: Config, name: str, seq: int) -> int:
    """Move the read mark forward to `seq`, never back and never past the last row there is."""
    mf = _path(cfg, name)
    with locked(mf):
        last = max((int(r.get("seq") or 0) for r in _rows(mf)), default=0)
        mark = max(_cursor(cfg, name), min(seq, last))
        write_json_atomic(_cursor_path(cfg, name), {"seq": mark})
    return mark


def _shown(cfg: Config, sender: object) -> bool:
    """The calls tools' `replies` filter: a sender that is private now is not shown."""
    from . import mcp

    return not mcp._voice_target_hidden(cfg, str(sender or privacy.UNPLACED))  # noqa: SLF001


def _older_unread(cfg: Config, name: str, mark: int, live: set[int]) -> int:
    """Rows past `mark` that retention moved to the archive before anyone marked them read."""
    arc = archive_path(cfg, name)
    cleared = read_json(arc + ".cleared")
    at = cleared.get("at") if isinstance(cleared, dict) else 0
    seqs: set[int] = set()
    with contextlib.suppress(FileNotFoundError), open(arc, "rb") as fh:
        fh.seek(at if isinstance(at, int) else 0)
        for line in fh:
            try:
                r = json.loads(line.decode("utf-8", "replace"))
            except ValueError:
                continue
            if isinstance(r, dict) and int(r.get("seq") or 0) > mark and _shown(cfg, r.get("from")):
                seqs.add(int(r["seq"]))
    return len(seqs - live)


def _plain(text: object) -> list[str]:
    """`text` as lines without control characters: what others wrote cannot forge a header."""
    return [
        "".join(c for c in line if c == "\t" or not unicodedata.category(c).startswith("C"))
        for line in str(text or "").splitlines()
    ]


def _show(cfg: Config, name: str, since: int | None, *, as_json: bool) -> int:
    mark = _cursor(cfg, name)
    rows = messages(cfg, name)
    live = {int(r["seq"] or 0) for r in rows}
    start = mark if since is None else since
    if start > max(live, default=0):
        start = 0  # the inbox was emptied and counts from 1 again
    new = [r for r in rows if int(r["seq"] or 0) > start and _shown(cfg, r["from"])]
    older = _older_unread(cfg, name, mark, live)
    if as_json:
        answer = {"messages": new, "cursor": mark, "older_unread": older}
        if older:
            answer["archive"] = archive_path(cfg, name)
        print(json.dumps(answer))
        return EXIT_OK
    for r in new:
        print(f"[{int(r['seq'])}] {' '.join(_plain(r['ts']))} from {' '.join(_plain(r['from']))}")
        for line in _plain(r["text"]):
            print(f"    {line}")
    if not new:
        print("no new messages")
    if older:
        print(f"{older} unread messages are older and in {archive_path(cfg, name)}")
    return EXIT_OK
