"""cct agent-status + set-task — the Human Observer contract (C5 / CMP-06) and the task record.

ONE record per agent at <STATUS_DIR>/<identifier>.json, identifier = mapping uuid if present
else the tmux name. tmp+rename, indent=2. The five C5 keys (session_name/identifier/state/
reason/updated_at, `updated_at` canonical %Y-%m-%dT%H:%M:%SZ per ruling D2) stay a FROZEN
PREFIX in that order; the task/wait fields are an ADDITIVE TAIL written only while they hold a
value, so an agent that never calls set-task keeps the exact five-key file external readers have
parsed since C5 was frozen (C2's additive-keys discipline: a field that is never minted cannot
break a reader).

Both verbs READ-MODIFY-WRITE that one record under a flock, because each owns a different half
of it: agent-status must not drop the task fields and set-task must not drop state/reason. That
field-wipe is the defect this unit exists to fix, not inherit.

`state` is VALIDATED ON WRITE against STATES and TOLERATED ON READ: live agents still publish
words that predate the enum, and a reader that refused or corrected them would delete fleet
signal instead of showing it.
"""

from __future__ import annotations

import calendar
import contextlib
import os
import sqlite3
import sys
import time
from typing import TYPE_CHECKING, Any

from . import db, dbstatus, hooks, names, privacy, privdirs
from . import mapping as mapping_mod
from .errors import CctError, usage
from .jsonio import locked, read_json, write_json_atomic
from .lifecycle import self_origin, self_session_name

if TYPE_CHECKING:
    from typing import TextIO

    from .config import Config
    from .resolve import World

__all__ = [
    "ON_TARGETS",
    "SET_USAGE",
    "STATES",
    "STATE_USAGE",
    "agent_status",
    "drop",
    "inbox",
    "record",
    "set_task",
    "summary",
]

# The agent state vocabulary (the human). Validated on write, tolerated on read.
STATES = ("working", "waiting", "blocked", "idle", "done")
# What a wait is ON. `blocked` + `human` is the "needs the human" signal the dashboard sorts first.
ON_TARGETS = ("human", "agent", "machine", "other")
# Known ref types; anything else is kept VERBATIM under type `other` (never dropped).
REF_TYPES = ("task", "jira", "tracker", "file", "github", "action", "url", "other")
_TITLED_REFS = ("task", "tracker")  # text optional: the title lives in a store (task) or a cache
TEXT_MAX = 80  # set-task's task text and outcome: REFUSED above this, never truncated silently
# agent-status REASON only, ~19x TEXT_MAX (2026-10-23, build order D). SET FROM FIELD DATA,
# not from a guess: a real fleet's status records carry up to FIVE full-sentence segments at
# ~1200 chars, so an earlier 320 would have refused live traffic. The reason is the Inbox
# payload -- each "| Q:", "REVIEW:" and HARD blocker segment must be ONE OR TWO FULL
# SELF-CONTAINED SENTENCES, and several must fit one line, because a question that needs the
# agent opened to be understood is a question the human cannot answer from the dashboard.
# set-task is deliberately NOT raised: a task is a LABEL and the 10-word rule still governs it.
REASON_MAX = 1500
HISTORY_CAP = 50  # `tasks` keeps the newest 50, newest LAST

_FMT = "%Y-%m-%dT%H:%M:%SZ"
_BASE_ORDER = ("session_name", "identifier", "state", "reason", "updated_at")
_ADDITIVE_ORDER = (
    "on",
    "task",
    "ref_type",
    "ref",
    "started_at",
    "title_cache",
    "title_cache_at",
    "turn",
)
_ENTRY_ORDER = ("task", "ref_type", "ref", "started_at", "ended_at", "outcome")
# `tasks` is written last so the scalar fields stay readable at the top of the file.
_TASK_FIELDS = ("task", "ref_type", "ref", "started_at", "title_cache", "title_cache_at")
# Tracker task ids are numeric (`GET /api/tasks/<id>`); humans write TASK-167. Stripped at
# RESOLUTION time only — the stored ref keeps whatever the agent typed.
STATE_USAGE = "cct agent-status: usage: cct agent-status <state> [reason] [--on <target>]"
SET_USAGE = (
    'cct set-task: usage: cct set-task "<text>" [--ref <type>:<id>] [--name <agent>]\n'
    '                     cct set-task --done "<outcome>" | --clear | (no args to show)'
)


def _now() -> str:
    """The canonical UTC stamp (ruling D2) — every time field in this record uses it."""
    return time.strftime(_FMT, time.gmtime())


def _age(stamp: str) -> str:
    """Compact d/h/m/s age of a canonical stamp; '?' when absent or unparsable.

    Same unit ladder as picker._age, which reads EPOCH fields. This record is all ISO stamps
    so a consumer needs ONE time parser per file, which is why the conversion lives here.
    """
    try:
        then = calendar.timegm(time.strptime(stamp, _FMT))
    except (TypeError, ValueError):
        return "?"
    s = max(0, int(time.time() - then))
    for unit, div in (("d", 86400), ("h", 3600), ("m", 60)):
        if s >= div:
            return f"{s // div}{unit}"
    return f"{s}s"


def _path(cfg: Config, identifier: str) -> str:
    """Path of the ONE record for <identifier> (mapping uuid when there is one, else the name)."""
    return os.path.join(cfg.status_dir, identifier + ".json")


def _no_identity(cfg: Config, verb: str) -> str:
    """The refusal text for a verb that cannot tell WHOSE record it would write.

    Two different failures used to share one message. An INHERITED-BUT-UNCORROBORATED origin is
    not "you are not inside a tmux session": the caller IS inside a cct-hosted agent and can
    even `send`, it just cannot prove which agent, because a shared engine daemon freezes its
    first caller's environment and hands it to every later worker. Naming the claimed value and
    the way out is the difference between a dead end and a one-flag fix.
    """
    origin = self_origin(cfg)
    way_out = "Run it from that session" if verb == "handoff" else "Pass --name <session>"
    if origin:
        return (
            f"cct {verb}: CCT_SEND_ORIGIN names '{origin}' and nothing corroborates it — this"
            f" process does not descend from that session. A name in the environment must not write"
            f" a record (any process can set it, and a shared engine daemon freezes its first"
            f" caller's). {way_out}."
        )
    return f"cct {verb}: not inside a tmux session (pass --name, or run from a cct-hosted agent)"


def _resolve(
    cfg: Config, world: World, name: str | None, verb: str
) -> tuple[str, str, dict[str, Any]]:
    """(session name, identifier, its mapping or {}) off the ONE ladder, or a usage refusal.

    The mapping comes back with the pair so a writing verb reads it ONCE: the DB status store
    keys its lock, its read and its write by the same mapping, and each used to load it again.
    """
    if name:
        # A CALLER-SUPPLIED name is a path component below: `_path` joins it under status_dir
        # with no further check, and `mapping.load` answers None for an unknown name, so
        # `--name ../../x` used to fall through to the raw string and write x.json (plus its
        # .lock and .tmp) OUTSIDE status_dir. The ladder's own answer is already validated at
        # spawn (RES-23); the explicit flag is the one input that was not.
        names.validate_name(name, what=f"{verb} --name")
    name = name or self_session_name(cfg, world)
    if not name:
        raise usage(_no_identity(cfg, verb))
    load = mapping_mod.load_for_status if verb in {"agent-status", "set-task"} else mapping_mod.load
    m = load(cfg, name) or {}
    return name, (m.get("uuid") or name), m


def _identity(cfg: Config, world: World, name: str | None, verb: str) -> tuple[str, str]:
    """(session name, identifier) off the ONE ladder, or a usage refusal naming the verb."""
    return _resolve(cfg, world, name, verb)[:2]


identity = _identity  # the public spelling other modules use (#61 items, #60 fleet-report)


def drop(cfg: Config, name: str, uuid: str = "") -> None:
    """Remove the agent's status record(s): the uuid-keyed one and the legacy name-keyed one.

    Called when the session is KILLED or REAPED (GRW): the record belongs to a running agent,
    and one left behind keeps its open items in `cct inbox --all` forever. Missing is fine.
    """
    if db.enabled(cfg, "agent_status"):
        try:
            dbstatus.drop(cfg, name, uuid)
        except (OSError, CctError, sqlite3.Error, ValueError, KeyError, TypeError) as e:
            dbstatus.warn(e)
        return
    for ident in (uuid, name):
        if ident:
            with contextlib.suppress(OSError):
                os.unlink(_path(cfg, ident))


def record(cfg: Config, name: str, uuid: str = "") -> dict[str, Any]:
    """The agent's status record, or {} — uuid-keyed first, then the legacy name-keyed file.

    TOLERATE ON READ: whatever is on disk comes back verbatim, including a `state` the enum
    would now refuse and a corrupt file (which reads as "no record", never as an exception).
    """
    if db.enabled(cfg, "agent_status"):
        try:
            rec = dbstatus.record(cfg, name, uuid)
            if rec is not None:
                return rec
        except (OSError, CctError, sqlite3.Error, ValueError, KeyError, TypeError) as e:
            dbstatus.warn(e)
    for ident in (uuid, name):
        if ident:
            rec = read_json(_path(cfg, ident))
            if isinstance(rec, dict):
                return rec
    return {}


def move_name_file(cfg: Config, old: str, new: str) -> None:
    """Move the name-keyed record `<old>.json` to `<new>.json`; never clobber, never delete."""
    src, dst = _path(cfg, old), _path(cfg, new)
    if not os.path.exists(src):
        return
    with locked(src):
        rec = read_json(src)
        if os.path.exists(dst) or not isinstance(rec, dict):
            print(f"cct rename: status record {src} not moved to {dst}; kept", file=sys.stderr)
            return
        rec["session_name"] = new
        if rec.get("identifier") == old:
            rec["identifier"] = new
        write_json_atomic(dst, rec, indent=2)
        os.unlink(src)


def renamed(cfg: Config, old: str, new: str, uuid: str = "") -> None:
    """The status record follows `cct rename`: its blocker and `Q:` items stay with the agent.

    Left under the old name, they were read as the status of the next agent given that name.
    """
    if db.enabled(cfg, "agent_status"):
        try:
            dbstatus.rename(cfg, old, new, uuid)
        except (OSError, CctError, sqlite3.Error, ValueError, KeyError, TypeError) as e:
            dbstatus.warn(e)
        return
    move_name_file(cfg, old, new)
    path = _path(cfg, uuid)
    if uuid and os.path.exists(path):
        with locked(path):
            rec = read_json(path)
            if isinstance(rec, dict):
                write_json_atomic(path, rec | {"session_name": new}, indent=2)


def _compose(prev: dict[str, Any], **changes: Any) -> dict[str, Any]:
    """The record to write: the frozen C5 prefix, then every SET additive field in fixed order.

    An empty additive field is ABSENT rather than null, so a never-tasked agent's file is
    byte-identical to the pre-set-task shape. `changes` carries a key only when the calling verb
    OWNS it, so the other verb's half survives untouched — while a key present-but-empty CLEARS,
    which is how `--clear` and a state change dropping a stale `on` target both work.
    """
    rec = {k: changes.get(k, prev.get(k, "")) for k in _BASE_ORDER}
    for k in _ADDITIVE_ORDER:
        v = changes[k] if k in changes else prev.get(k)
        if v:
            rec[k] = v
    history = changes["tasks"] if "tasks" in changes else prev.get("tasks")
    if history:
        rec["tasks"] = history
    return rec


def _write(
    cfg: Config, identifier: str, rec: dict[str, Any], prev_state: str | None = None
) -> None:
    """Persist the composed record (tmp+rename, indent=2 — the C5 bytes)."""
    wrote = False
    if db.enabled(cfg, "agent_status"):
        try:
            dbstatus.write(cfg, identifier, rec)
            wrote = True
        except (OSError, CctError, sqlite3.Error, ValueError, KeyError, TypeError) as e:
            dbstatus.warn(e)
    else:
        cfg.ensure_dirs()
        privdirs.makedirs(cfg.status_dir)
        write_json_atomic(_path(cfg, identifier), rec, indent=2)
        wrote = True
    if wrote:  # PLG-01: emit only what actually persisted (a warned DB miss is not a status)
        hooks.emit(
            "status",
            name=rec.get("session_name", ""),
            identifier=identifier,
            state=rec.get("state", ""),
            reason=rec.get("reason", ""),
            on=rec.get("on", ""),
            prev_state=prev_state,  # None = not a state change (set-task): user hooks skip it
        )


def next_turn(prev: dict[str, Any], state: str) -> int:
    """The agent's TURN number: bumped on every working -> not-working edge, from any cause.

    `cct wait` compares it with the number it saw when a send went out, so an idle or done read
    BEFORE the send ran can never end the wait. 0 = never finished a turn (the key is absent).
    """
    turn = int(prev.get("turn") or 0)
    return turn + 1 if prev.get("state") == "working" and state != "working" else turn


def agent_status(
    cfg: Config,
    world: World,
    state: str,
    reason: str = "",
    *,
    on: str = "",
    name: str | None = None,
    out: TextIO | None = None,
) -> int:
    """Write this agent's state/reason into the one record, KEEPING its task fields."""
    out = sys.stderr if out is None else out
    name, identifier, mapped = _resolve(cfg, world, name, "agent-status")
    if not state:
        raise usage(STATE_USAGE)
    if state not in STATES:
        raise usage(
            f"cct agent-status: unknown state '{state}' — one of: {', '.join(STATES)}"
            " (waiting/blocked take --on human|agent|machine|other)"
        )
    if len(reason) > REASON_MAX:
        raise usage(
            f"cct agent-status: reason is {len(reason)} chars, limit {REASON_MAX} — shorten it"
            " (a status line is never truncated silently)"
        )
    if on and on not in ON_TARGETS:
        raise usage(
            f"cct agent-status: unknown --on target '{on}' — one of: {', '.join(ON_TARGETS)}"
        )
    # Only `waiting` defaults (the ruling names it alone): a `blocked` with no target stays
    # BLANK rather than being filed as "other", because inventing a target on the one signal
    # that means "someone must act" would hide which someone.
    if state == "waiting" and not on:
        on = "other"
    path = _path(cfg, identifier)
    prev_state = ""
    try:
        lock = (
            dbstatus.locked_record(cfg, name, identifier, mapped=mapped)
            if db.enabled(cfg, "agent_status")
            else locked(path)
        )
        with lock:
            prev = record(cfg, name, identifier)
            prev_state = str(prev.get("state") or "")
            rec = _compose(
                prev,
                turn=next_turn(prev, state),
                session_name=name,
                identifier=identifier,
                state=state,
                reason=reason,
                updated_at=_now(),
                on=on,
            )
            _write(cfg, identifier, rec, prev_state)
    except Exception as e:
        # This telemetry boundary must also contain unexpected backend failures after validation.
        if not db.enabled(cfg, "agent_status"):
            raise
        dbstatus.warn(e)
    tail = f" ({reason})" if reason else ""
    print(f"cct agent-status: {name} → {state}{tail}" + (f" [on {on}]" if on else ""), file=out)
    if state == "done":
        from . import children  # local: children imports status and messaging

        children.report_done(cfg, world, name, reason, prev_state=prev_state)
    return 0


def _parse_ref(raw: str) -> tuple[str, str]:
    """`<type>:<id>` split on the FIRST colon -> (ref_type, ref); an unknown type -> `other`.

    Only the first colon separates, so an id keeps its own (`url:https://x/y`). An UNKNOWN type
    keeps the WHOLE string as the ref: `notion:abc` is `other` + `notion:abc`, because dropping
    the word that says where to look would make the ref useless.
    """
    if ":" not in raw:
        raise usage(
            f"cct set-task: --ref needs <type>:<id> (got '{raw}') — e.g. --ref task:cct-12,"
            " --ref file:docs/tasks/TASK-42.md, --ref github:example-org/demo-app#12"
        )
    kind, _, ident = raw.partition(":")
    kind, ident = kind.strip().lower(), ident.strip()
    if not ident:
        raise usage(f"cct set-task: --ref '{raw}' names a type but no id")
    return (kind, ident) if kind in REF_TYPES else ("other", raw.strip())


def summary(rec: dict[str, Any]) -> str:
    """One-line task summary for a fleet surface: the text, else the CACHED title, else the ref.

    Fan-out callers (ls/who) use this: it never resolves and never writes, so a table render
    costs no network. "" when the agent has no task at all.
    """
    text = str(rec.get("task") or "") or str(rec.get("title_cache") or "")
    ref_type, ref = str(rec.get("ref_type") or ""), str(rec.get("ref") or "")
    tag = f"{ref_type}:{ref}" if ref_type and ref else ref
    if text and tag:
        return f"{text}  [{tag}]"
    return text or tag


def _show(cfg: Config, name: str, identifier: str, out: TextIO) -> int:
    """Print the current task with its ref and age (the bare `cct set-task` read)."""
    rec = record(cfg, name, identifier)
    if not rec.get("task") and str(rec.get("ref_type") or "") == "task":
        from . import tasks  # local: tasks imports lifecycle

        rec = dict(rec, task=tasks.title(cfg, str(rec.get("ref") or "")))
    line = summary(rec)
    if line and privacy.hidden(cfg, (name, identifier)):  # `--name` can ask about another agent
        line = privacy.STUB
    if not line:
        done = len(rec.get("tasks") or [])
        past = f" ({done} in history)" if done else ""
        print(f"cct set-task: {name} — no current task{past}", file=out)
        return 0
    started = str(rec.get("started_at") or "")
    print(
        f"cct set-task: {name} — {line}" + (f"  started {_age(started)} ago" if started else ""),
        file=out,
    )
    return 0


# ── inbox (the human 2026-10-23) ──────────────────────────────────────────────────
# The fleet's TEXT contract, which the dashboard Inbox already reads: a question is a
# "| Q: <self-contained text>" segment in the reason, a review request is "REVIEW: ...", and a
# hard blocker is "HARD: ..." alongside `agent-status blocked ... --on human`. This verb reads
# the same records `agent-status` writes and parses that contract -- no dashboard dependency,
# which is why it cannot consult dash-answers.json even though that is where answers live.
_ITEM_KINDS = ("Q", "REVIEW", "HARD")


def _open_items(rec: dict[str, Any]) -> list[tuple[str, str]]:
    """The (kind, text) items a record's reason carries, in the order written.

    OPEN MEANS STILL IN THE REASON, and that is a decision rather than an omission. A reason is
    REWRITTEN on every re-stamp, so an item disappears the moment its author stops reporting it
    -- which is the only answered-signal that exists today: the dashboard keys answers by `qid`
    in dash-answers.json, and agent-status v2's `questions: [{qid, q, ts}]` field is not shipped,
    so a reason's text carries no id to key on. When v2 lands this grows a qid filter. Until
    then "open" is "still being said", and reading dash-answers would break the
    no-dashboard-dependency rule this verb is under.
    """
    reason = str(rec.get("reason") or "")
    items: list[tuple[str, str]] = []
    for raw in reason.split("|"):
        seg = raw.strip()
        for kind in _ITEM_KINDS:
            if seg.upper().startswith(kind + ":"):
                items.append((kind, seg[len(kind) + 1 :].strip()))
                break
    # A `blocked` STATE is an open item in itself -- the state IS the report, and an agent that
    # blocked without spelling "HARD:" is the case most worth surfacing, not the one to drop.
    if str(rec.get("state") or "") == "blocked" and not any(k == "HARD" for k, _ in items):
        items.append(("BLOCKED", reason.split("|", maxsplit=1)[0].strip()))
    return items


def self_fleet(cfg: Config, world: World, name: str | None, verb: str = "fleet-report") -> str:
    """The caller's fleet off its mapping, or a usage refusal naming the verb."""
    who, _ident = _identity(cfg, world, name, verb)
    fleet = str((mapping_mod.load_listing(cfg, who) or {}).get("fleet") or "")
    if not fleet:
        raise usage(f"cct {verb}: '{who}' carries no fleet — pass --fleet <f>")
    return fleet


def inbox_rows(
    cfg: Config, world: World, *, show_all: bool = False, name: str | None = None
) -> list[dict[str, str]]:
    """The OPEN `Q:`/`REVIEW:`/`HARD:` reason segments as rows (who, kind, text, updated_at).

    READ-ONLY. Own record by default; `show_all` reads every agent's. A corrupt or absent record
    is "no items", never an error -- an inbox that refuses to print because one file is broken
    is worse than one that is short.
    """
    import glob as _glob

    rows: list[tuple[str, dict[str, Any]]] = []
    if show_all:
        # ONE ROW PER AGENT (GRW): a repoint or a roll leaves a uuid-keyed record beside a
        # legacy name-keyed one for the same session; the newest `updated_at` is the agent's
        # current word and the other is history, never a second item.
        newest: dict[str, dict[str, Any]] = {}
        source = None
        if db.enabled(cfg, "agent_status"):
            try:
                source = dbstatus.records(cfg)
            except (OSError, CctError, sqlite3.Error, ValueError, KeyError, TypeError) as e:
                dbstatus.warn(e)
        pairs = (
            [("", r) for r in source]
            if source is not None
            else [
                (p, read_json(p))
                for p in sorted(_glob.glob(os.path.join(cfg.status_dir, "*.json")))
            ]
        )
        for path, rec in pairs:
            if isinstance(rec, dict) and rec:
                who = str(rec.get("session_name") or os.path.basename(path)[:-5])
                if who not in newest or str(rec.get("updated_at") or "") >= str(
                    newest[who].get("updated_at") or ""
                ):
                    newest[who] = rec
        rows.extend(sorted(newest.items()))
    else:
        who, ident = _identity(cfg, world, name, "inbox")
        rows.append((who, record(cfg, who, ident)))

    found = [
        {
            "who": who,
            "kind": kind,
            "text": text,
            "updated_at": str(rec.get("updated_at") or ""),
            "identifier": str(rec.get("identifier") or ""),
        }
        for who, rec in rows
        for kind, text in _open_items(rec)
    ]
    from . import callview

    heard = callview.rows_to_hear(cfg, found, lambda r: (r["who"], r["identifier"]))
    shown = []
    for row in heard:
        ident = row.pop("identifier")
        shown.append(privacy.blank(cfg, row, ("text",), (row["who"], ident)))
    return shown


def inbox(
    cfg: Config,
    world: World,
    *,
    show_all: bool = False,
    name: str | None = None,
    out: TextIO | None = None,
    typed: list[dict[str, Any]] | None = None,
) -> int:
    """Print the open inbox: the TYPED items first (#61), then the reason segments.

    READ-ONLY: it writes nothing, ever. `typed` is what the CLI read from the items store.
    """
    out = sys.stdout if out is None else out
    from . import items as items_mod

    found = inbox_rows(cfg, world, show_all=show_all, name=name)
    scope = "fleet-wide" if show_all else "yours"
    if typed:
        print(f"cct inbox: {len(typed)} open typed item(s) ({scope})", file=out)
        print(items_mod.render(typed), file=out)
    if not found:
        print(f"cct inbox: no open {'segment' if typed else 'item'}s ({scope})", file=out)
        return 0
    agents = len({r["who"] for r in found})
    print(f"cct inbox: {len(found)} open item(s) across {agents} agent(s) ({scope})", file=out)
    # Name column sized from the ROWS, not a constant: a fixed width pushes the age out of line
    # the moment a name is longer than the guess (doc-bench-model-researcher is 26), and the
    # whole value of this verb is that a human can SCAN it.
    wide = max(len(r["who"]) for r in found)
    for r in found:
        age = f"{_age(r['updated_at']):>5}" if r["updated_at"] else "    ?"
        print(f"  {r['kind']:<8} {r['who']:<{wide}} {age}  {r['text']}", file=out)
    return 0


def _entry(rec: dict[str, Any], **close: Any) -> dict[str, Any]:
    """The history row for the task currently in `rec`, in fixed key order, empties dropped.

    An entry with NO `outcome` key is one that was superseded by the next task rather than
    closed with `--done` — the absence says exactly that, so nothing has to invent a word for it.
    """
    src = dict(rec)
    src.update(close)
    return {k: src[k] for k in _ENTRY_ORDER if src.get(k)}


def _append(rec: dict[str, Any], entry: dict[str, Any]) -> list[dict[str, Any]]:
    """`tasks` with `entry` appended, newest LAST, capped at HISTORY_CAP."""
    history = list(rec.get("tasks") or [])
    history.append(entry)
    return history[-HISTORY_CAP:]


def _check_new(text: str, ref: str, done: str, *, closing: bool) -> tuple[str, str]:
    """Validate a SET call and return (ref_type, ref) — the limits and the text rule."""
    for label, value in (("task text", text), ("outcome", done)):
        if len(value) > TEXT_MAX:
            raise usage(
                f"cct set-task: {label} is {len(value)} chars, limit {TEXT_MAX} — shorten it"
                " (a task is never truncated silently)"
            )
    if closing:
        return "", ""
    ref_type, ref_id = _parse_ref(ref) if ref else ("", "")
    # TEXT IS REQUIRED EXCEPT with a tracker ref (ruling kept for the records that carry one; the
    # title is whatever the record cached while the client existed -- #64 removed the client, #65
    # brings the cct-native task store whose `task:` refs carry their own titles).
    if not text and ref_type not in _TITLED_REFS:
        raise usage(
            f"cct set-task: a task needs text (only --ref task:<id> / tracker:<id> may stand alone)"
            f"\n{SET_USAGE}"
        )
    return ref_type, ref_id


def _changes(
    prev: dict[str, Any], text: str, ref_type: str, ref_id: str, done: str, clear: bool
) -> dict[str, Any]:
    """What this call changes about the task half of the record (state/reason are not ours)."""
    if done or clear:
        # --done RECORDS the task, --clear ABANDONS it: only one of the two appends history.
        changes: dict[str, Any] = dict.fromkeys(_TASK_FIELDS, "")
        if done:
            changes["tasks"] = _append(prev, _entry(prev, ended_at=_now(), outcome=done))
        return changes
    changes = {
        "task": text,
        "ref_type": ref_type,
        "ref": ref_id,
        "started_at": _now(),
        # the cache belonged to the OLD ref; a new ref must not inherit its title
        "title_cache": "",
        "title_cache_at": "",
    }
    if prev.get("task") or prev.get("ref"):
        # Superseded, not closed: the entry carries no `outcome` key and its absence says so.
        changes["tasks"] = _append(prev, _entry(prev, ended_at=_now()))
    return changes


def set_task(
    cfg: Config,
    world: World,
    text: str = "",
    *,
    ref: str = "",
    done: str = "",
    clear: bool = False,
    name: str | None = None,
    out: TextIO | None = None,
) -> int:
    """Set / close / clear / show this agent's current task, KEEPING its state and reason."""
    out = sys.stdout if out is None else out
    name, identifier, mapped = _resolve(cfg, world, name, "set-task")
    if done and clear:
        raise usage("cct set-task: --done and --clear contradict each other — pick one")
    if (done or clear) and (text or ref):
        verb = "--done" if done else "--clear"
        raise usage(f"cct set-task: {verb} closes the current task; it takes no new text or --ref")
    if not (text or ref or done or clear):
        return _show(cfg, name, identifier, out)
    closing = bool(done or clear)
    ref_type, ref_id = _check_new(text, ref, done, closing=closing)
    path = _path(cfg, identifier)
    lock = (
        dbstatus.locked_record(cfg, name, identifier, mapped=mapped)
        if db.enabled(cfg, "agent_status")
        else locked(path)
    )
    with lock:
        prev = record(cfg, name, identifier)
        if closing and not (prev.get("task") or prev.get("ref")):
            # --clear asks for an END STATE that already holds, so it succeeds and says so.
            # --done must RECORD a task, and there is none: refusing beats writing a history
            # row for work that was never announced.
            if clear:
                print(f"cct set-task: {name} — no current task to clear", file=out)
                return 0
            raise usage(f"cct set-task: {name} has no current task to close")
        changes = _changes(prev, text, ref_type, ref_id, done, clear)
        # The identity keys belong to BOTH verbs (a set-task-first record must still say whose
        # it is). `updated_at` is stamped only when MINTING: bumping it on a task change would
        # make a three-day-old `working` look like it was just published, and the observer's
        # freshness gate reads exactly that field.
        changes.update(session_name=name, identifier=identifier)
        if not prev.get("updated_at"):
            changes["updated_at"] = _now()
        rec = _compose(prev, **changes)
        _write(cfg, identifier, rec)
    if done:
        print(f"cct set-task: {name} — closed ({done})", file=out)
    elif clear:
        print(f"cct set-task: {name} — cleared", file=out)
    else:
        print(f"cct set-task: {name} — {summary(rec) or '(ref only)'}", file=out)
    return 0
