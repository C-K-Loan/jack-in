"""opencode session ids (P0 revive-starts-fresh).

opencode keeps every conversation in its own sqlite store (`<XDG_DATA_HOME>/opencode/opencode.db`,
table `session`, ids `ses_...`) and takes `--session <id>` (or `--continue` for "the newest").
It mints the id on the FIRST message, not at launch, so cct cannot pin one the way it pins a
claude uuid: it READS the id from the store. Before this, an opencode agent recorded no id and
every revive logged "cannot reliably resume" and started a blank conversation.

Where the store lives depends on how the agent launched:
  - a container cell: `<org user home>/state/.local/share/opencode` (the cell's `/state` is that
    user's `$HOME/state`; the host user can read it);
  - a host launch with a fleet key: the per-session `XDG_DATA_HOME` cct made
    (`<cct_dir>/opencode-xdg/<name>`);
  - otherwise the user's own `~/.local/share`.

PERSIST ONCE (the codex-id ruling): a recorded id is never overwritten by a different one. Two
agents in ONE cell and ONE folder share a store, so their newest-session guess can cross; the
first id written to a mapping is the one that stays. The one exception is an id that came from a
store this agent's engine cannot open (`foreign`): it is moved to the record's `uuid_aside` list
and the id is resolved again.

ONE LOOKUP (`_stores` + the private guard): every reader asks only the store the agent's own
launch writes, and never takes a session that belongs, or may belong, to another PRIVATE agent.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import sqlite3
import time
from typing import TYPE_CHECKING, Any

from . import privacy, privdirs, safedb
from .errors import CctError, failed
from .jsonio import write_json_atomic

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from .config import Config

__all__ = [
    "SUFFIX",
    "backstop",
    "can_prove",
    "context",
    "depth",
    "find",
    "footer_tokens",
    "foreign",
    "latest_in",
    "leftover_aside",
    "move_store",
    "queued",
    "ran",
    "readable_row",
    "record",
    "session_from_prompt",
    "session_handle",
    "valid",
]

SUFFIX = ".ocsession"  # the marker file that stands for one session wherever a path is wanted
_STALE_S = 3600.0  # a turn untouched this long is over (crashed), so nothing is queued behind it
_MOST_TOKENS = 1e12  # a count above this is no count
_NEWEST = 400  # messages read from the end of a session: a turn and its queue are far smaller
_FOOTER = re.compile(
    r"(?<![\w.])(\d+(?:\.\d+)?)([KM])?(?: \(\d+%\))?(?: \u00b7 \$[\d.,]+)?\s+ctrl\+p commands"
)

_ID = re.compile(r"^ses_[A-Za-z0-9]{8,}$")
_DB = os.path.join("opencode", "opencode.db")


def valid(session_id: str) -> bool:
    """True for an id shaped like opencode's (`ses_` and letters/digits): safe to put in argv."""
    return bool(_ID.fullmatch(session_id or ""))


def _xdg_dir(cfg: Config, name: str) -> str:
    """The XDG_DATA_HOME a host launch of `name` gets (lifecycle._opencode_isolation)."""
    return os.path.join(cfg.cct_dir, "opencode-xdg", name)


def move_store(cfg: Config, name: str, to: str) -> bool:
    """Move the xdg store of `name` to the name `to`, whole and never deleted; False when none.

    The store belongs to an IDENTITY, not to a name: whoever takes the name next starts empty. A
    failed move raises, so the caller never hands the name on with the store still under it.
    """
    src = _xdg_dir(cfg, name)
    if not os.path.isdir(src):
        return False
    try:
        os.rename(src, _xdg_dir(cfg, to))
    except OSError as e:
        raise failed(
            f"cct: the opencode store of '{name}' cannot be moved to '{to}' ({e})"
        ) from None
    return True


def leftover_aside(cfg: Config, name: str) -> None:
    """Move aside the sessions an earlier holder of a now unowned `name` left behind."""
    if os.path.isfile(os.path.join(_xdg_dir(cfg, name), _DB)):
        move_store(cfg, name, f"{name}-left-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}")


def _stores(
    cfg: Config, name: str, fleet: str, cwd: str
) -> tuple[list[tuple[str, tuple[str, ...]]], list[str]]:
    """`(this launch's own stores, every other store cct knows)`.

    An own store is `(db path, the directories its sessions are recorded under)`. A launch writes
    ONE store: the cell's, else its own xdg one. The user's own db counts only for an agent that
    has no xdg dir (started before cct made one).
    """
    from . import containerrunner

    xdg = _xdg_dir(cfg, name)
    host = os.path.join(xdg, _DB)
    users = list(
        dict.fromkeys(
            (
                os.path.join(cfg.home, ".local", "share", _DB),
                os.path.join(cfg.opencode_dir, "opencode.db"),
            )
        )
    )
    cell = containerrunner.cell_view(cfg, fleet, cwd)
    if cell:  # the box sees the project at its REAL path: sessions are recorded under that
        state, in_box = cell
        return [(os.path.join(state, ".local", "share", _DB), (in_box, cwd))], [host, *users]
    if os.path.isdir(xdg):
        return [(host, (cwd,))], users
    return [(db, (cwd,)) for db in users], []


def _rows(db: str, query: str, args: tuple[str, ...]) -> list[tuple[str]] | None:
    """The rows of a read-only query, or None when the store is absent or unreadable."""
    try:
        return [(str(r[0]),) for r in safedb.read(db, [(query, args)])[0]]
    except (sqlite3.Error, OSError):
        # absent, locked, a foreign schema, not a plain file: "could not look", never a crash
        return None


def latest_in(
    db: str, dirs: tuple[str, ...], taken: Callable[[str], bool] = lambda _id: False
) -> str:
    """The newest top-level, un-archived session under any of `dirs`, not `taken`; '' when none.

    `taken` says another agent's mapping already owns the id: two agents in one cell and folder
    share a store, and a name must never be handed its neighbour's conversation.
    """
    marks = ",".join("?" for _ in dirs)
    rows = _rows(
        db,
        "SELECT id FROM session WHERE parent_id IS NULL AND time_archived IS NULL "  # noqa: S608
        f"AND directory IN ({marks}) ORDER BY time_updated DESC",
        dirs,
    )
    return next((r[0] for r in rows or () if valid(r[0]) and not taken(r[0])), "")


def _holds(db: str, session_id: str) -> bool | None:
    """True/False when the store can say whether it holds `session_id`, None when it cannot."""
    rows = _rows(db, "SELECT id FROM session WHERE id = ?", (session_id,))
    return None if rows is None else bool(rows)


def foreign(cfg: Config, name: str, fleet: str, cwd: str, session_id: str) -> bool:
    """True when `session_id` lives in a store this agent's engine cannot open, not in its own.

    An own store that exists but cannot be read proves nothing: not foreign.
    """
    if not valid(session_id):
        return False
    own, others = _stores(cfg, name, fleet, cwd)
    for db, _dirs in own:
        held = _holds(db, session_id)
        if held or (held is None and os.path.isfile(db)):
            return False
    return any(_holds(db, session_id) for db in others)


def _foreign_row(cfg: Config, m: dict[str, Any]) -> bool:
    """`foreign` for a mapping row; False when its cell layout cannot be resolved."""
    try:
        return foreign(
            cfg,
            str(m.get("tmux_name") or ""),
            str(m.get("fleet") or ""),
            str(m.get("cwd") or ""),
            str(m.get("uuid") or ""),
        )
    except Exception:  # noqa: BLE001 -- an unresolved cell layout: nothing to compare with
        return False


def _maybe_private(cfg: Config, o: dict[str, Any]) -> bool:
    """True for a private opencode row, and for one too damaged to say (fail closed)."""
    if not o or not (o.get("engine") or "fleet" in o):
        return True  # unreadable: nothing says whose it is
    return o.get("engine") == "opencode" and (
        "fleet" not in o or privacy.is_private_fleet(cfg, str(o["fleet"] or ""))
    )


def _all_rows(view: Config) -> list[tuple[str, dict[str, Any]]]:
    """(name, row) of every agent of one view, archived ones too; `{}` for one nobody can read."""
    from . import dbmappings, ids
    from . import mapping as mapping_mod

    rows = [
        (n, o)
        for archived in (False, True)
        for n, o in mapping_mod.load_all_listing(view, archived=archived).items()
    ]
    if not dbmappings.enabled(view):  # a damaged v2 record has no name to be listed under
        known = {str(o.get("cct_uuid") or "") for _n, o in rows}
        for store in (view, mapping_mod.archive_config(view)):
            rows += [("", {}) for cid in ids.damaged(store) if cid not in known]
    return rows


def _private_others(cfg: Config, name: str) -> list[dict[str, Any]]:
    """The rows of every private opencode agent but `name`, archived ones included.

    In every view of this host: with mappings of its own the caller does not know its neighbour.
    A row that cannot be read (damaged, or written by a newer cct) counts as private and comes
    back as `{}`: no folder, no id. With no private fleet there is nothing to guard; while the
    list of them is lost every opencode agent may be one.
    """
    try:
        if not (privacy.private_fleets(cfg) or privacy.undecided(cfg)):
            return []
        rows = [row for view in privacy.views(cfg) for row in _all_rows(view)]
        return [o for n, o in rows if n != name and _maybe_private(cfg, o)]
    except Exception:  # noqa: BLE001 -- fail closed: a store nobody can read may hide one
        return [{}]


def _is_private_session(cfg: Config, name: str, db: str, session_id: str) -> bool:
    """True when another agent's PRIVATE row holds this id (never so in the agent's own xdg db).

    An unreadable row is asked through its raw record: a newer cct's still shows the id.
    """
    if db == os.path.join(_xdg_dir(cfg, name), _DB):
        return False
    others = _private_others(cfg, name)
    if any(str(o.get("uuid") or "") == session_id for o in others):
        return True
    if {} not in others:
        return False
    from . import ids
    from . import mapping as mapping_mod

    return any(
        rec.get("engine_uuid") == session_id and rec.get("name") != name
        for view in privacy.views(cfg)
        for store in (view, mapping_mod.archive_config(view))
        for _cid, rec in ids.iter_raw_records(store)
    )


def _open_stores(
    cfg: Config, name: str, fleet: str, cwd: str
) -> Iterator[tuple[str, tuple[str, ...]]]:
    """The stores a session may be LOOKED FOR in: the agent's own, minus the private guard.

    Its xdg db always; a SHARED one only when no other private opencode agent works in the same
    folder (or in a folder its row cannot tell): that agent's session may not be on its row yet,
    so nothing tells the two apart.
    """
    here = os.path.realpath(cwd)
    for db, dirs in _stores(cfg, name, fleet, cwd)[0]:
        if db != os.path.join(_xdg_dir(cfg, name), _DB) and any(
            not o.get("cwd") or os.path.realpath(str(o["cwd"])) == here
            for o in _private_others(cfg, name)
        ):
            continue
        yield db, dirs


def find(cfg: Config, name: str, fleet: str, cwd: str, recorded: str = "") -> str:
    """The session id a revive of `name` should reattach to ('' = start fresh).

    A recorded id wins as long as the agent's own store does not contradict it (a store that
    cannot be read proves nothing, so the recorded id stands, unless it is `foreign`). With none
    recorded, the newest session of this folder in the agent's own store. A recorded id that is on
    another agent's private row is refused like every private read (`privacy.EXIT_PRIVATE`).
    """
    if valid(recorded):
        own = _stores(cfg, name, fleet, cwd)[0]
        if any(_is_private_session(cfg, name, db, recorded) for db, _dirs in own):
            raise CctError(f"cct revive: {name}: {privacy.STUB}", privacy.EXIT_PRIVATE)
        seen = [_holds(db, recorded) for db, _dirs in own]
        if True in seen:
            return recorded
        if all(s is None for s in seen) and not foreign(cfg, name, fleet, cwd, recorded):
            return recorded
    from . import mapping as mapping_mod

    def taken(session_id: str) -> bool:
        return bool(mapping_mod.uuid_owner(cfg, session_id, exclude=name))

    for db, dirs in _open_stores(cfg, name, fleet, cwd):
        got = latest_in(db, dirs, taken)
        if got:
            return got
    return ""


def record(cfg: Config, name: str, m: dict[str, Any], old: str, new: str) -> dict[str, Any]:
    """Write `new` as the agent's session id; an `old` one it replaces is kept in `uuid_aside`."""
    from . import mapping as mapping_mod

    fields: dict[str, Any] = {"uuid": new}
    if old and old != new:
        aside = m.get("uuid_aside")
        kept = aside if isinstance(aside, list) else []
        fields["uuid_aside"] = [*kept, {"uuid": old, "at": int(time.time())}]
    return mapping_mod.set_fields(cfg, name, journal_op="opencode-id", **fields)


def backstop(cfg: Config, name: str) -> None:
    """Record an opencode agent's session id in its mapping while it is still readable.

    Called where a kill or restart is about to end the process (the codex-id moments), so the id
    is on the mapping BEFORE the next revive needs it. Silent, never raises, persist-once; only a
    `foreign` id is dropped (to `uuid_aside`) and resolved again.
    """
    from . import mapping as mapping_mod

    with contextlib.suppress(Exception):  # an optimisation: a miss is caught at the next revive
        m = mapping_mod.load_listing(cfg, name) or {}
        if (m.get("engine") or "claude") != "opencode":
            return
        old = str(m.get("uuid") or "").strip()
        fleet, cwd = str(m.get("fleet") or ""), str(m.get("cwd") or "")
        if old and not foreign(cfg, name, fleet, cwd, old):
            return
        got = find(cfg, name, fleet, cwd)
        if got or old:
            record(cfg, name, m, old, got)


# ── delivery proof and context size (G6/G8) ──────────────────────────────────
# The default db under $HOME is SHARED by every fleet's sessions. So every read below is scoped to
# ONE session id, and nothing is opened for a private fleet's row or a row we cannot resolve.
def readable_row(cfg: Config, m: dict[str, Any] | None) -> bool:
    """True for a resolved, non-private mapping row.

    A real record always carries `fleet`; a missing one (or a privacy setting we cannot read) is
    unresolved and counts as private.
    """
    if not m or "fleet" not in m:
        return False
    try:
        return not (
            privacy.is_private_fleet(cfg, str(m.get("fleet") or ""))
            or privacy.is_private(cfg, str(m.get("tmux_name") or ""))  # by every view of the host
        )
    except Exception:  # noqa: BLE001 -- fail closed: an unknown privacy state reads nothing
        return False


def _candidates(cfg: Config, m: dict[str, Any]) -> list[tuple[str, tuple[str, ...]]]:
    """The row's own stores (`_stores`); [] when its cell layout cannot be resolved."""
    name, fleet = str(m.get("tmux_name") or ""), str(m.get("fleet") or "")
    try:
        return _stores(cfg, name, fleet, str(m.get("cwd") or ""))[0]
    except Exception:  # noqa: BLE001 -- an unresolved cell layout: nothing to look in
        return []


def _searchable(cfg: Config, m: dict[str, Any]) -> Iterator[tuple[str, tuple[str, ...]]]:
    """Readable stores a prompt search may walk (`_open_stores`)."""
    name, fleet = str(m.get("tmux_name") or ""), str(m.get("fleet") or "")
    try:
        stores = list(_open_stores(cfg, name, fleet, str(m.get("cwd") or "")))
    except Exception:  # noqa: BLE001 -- fail closed: an unresolved layout or privacy state
        return
    for db, dirs in stores:
        if _rows(db, "SELECT id FROM session LIMIT 0", ()) is not None:
            yield db, (*dirs, *(os.path.realpath(d) for d in dirs))


def can_prove(cfg: Config, m: dict[str, Any] | None) -> bool:
    """True when this agent's store can show whether a message landed (else: pane evidence)."""
    if m is None or not readable_row(cfg, m):
        return False
    if valid(str(m.get("uuid") or "")) and not _foreign_row(cfg, m):
        sid, name = str(m["uuid"]), str(m.get("tmux_name") or "")
        return any(
            _holds(db, sid) is not None and not _is_private_session(cfg, name, db, sid)
            for db, _dirs in _candidates(cfg, m)
        )
    return next(_searchable(cfg, m), None) is not None


def session_handle(cfg: Config, m: dict[str, Any] | None) -> str | None:
    """The marker file of `m`'s session, or None (private, unresolved, no id, no readable store).

    Its mtime is the session's last change, so the readers that only stat a transcript work.
    """
    sid = str((m or {}).get("uuid") or "")
    if m is None or not valid(sid) or not readable_row(cfg, m):
        return None
    for db, _dirs in _candidates(cfg, m):
        rows = _rows(db, "SELECT time_updated FROM session WHERE id = ?", (sid,))
        if not rows:
            continue
        if _is_private_session(cfg, str(m.get("tmux_name") or ""), db, sid):
            return None
        path = os.path.join(cfg.cct_dir, "cache", "ocsession", sid + SUFFIX)
        try:
            privdirs.makedirs(os.path.dirname(path))
            write_json_atomic(path, {"db": db, "session": sid})
            at = float(rows[0][0]) / 1000
            os.utime(path, (at, at))
        except (OSError, ValueError, OverflowError):  # a time that is no number, or infinite
            return None
        return path
    return None


def _messages(handle: str) -> list[dict[str, Any]]:
    """The newest messages of the handle's session, oldest first: {id, at, data, parts, touched}.

    [] when the marker or the store cannot be read.
    """
    newest = "FROM message WHERE session_id = ? ORDER BY time_created DESC, id DESC LIMIT ?"
    try:
        with open(handle, encoding="utf-8") as fh:
            doc = json.load(fh)
        args = (str(doc["session"]), _NEWEST)
        rows, parts = safedb.read(
            str(doc["db"]),
            [
                (f"SELECT id, time_created, data {newest}", args),
                (
                    "SELECT message_id, time_updated, data FROM part WHERE message_id IN "  # noqa: S608
                    f"(SELECT id {newest}) ORDER BY message_id, id",
                    args,
                ),
            ],
        )
        of: dict[str, list[tuple[Any, Any]]] = {}
        for mid, t, data in parts:
            of.setdefault(mid, []).append((t, data))
        out: list[dict[str, Any]] = []
        for mid, at, data in reversed(rows):
            mine = of.get(mid, [])
            out.append(
                {
                    "at": float(at or 0) / 1000,
                    "data": _obj(data),
                    "parts": [_obj(p) for _t, p in mine],
                    "touched": max([float(at or 0), *(float(t or 0) for t, _p in mine)]) / 1000,
                }
            )
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error):
        return []
    return out


def _obj(raw: object) -> dict[str, Any]:
    """A JSON object column, {} when it is anything else: every reader skips such a row.

    The box writes these: nested deep enough, one raises RecursionError.
    """
    try:
        got = json.loads(str(raw))
    except (ValueError, RecursionError):
        return {}
    return got if isinstance(got, dict) else {}


def _said(part: dict[str, Any]) -> str:
    """A text part's text; '' when it is no string (the repr of a deep list raises too)."""
    text = part.get("text")
    return text if isinstance(text, str) else ""


def _text(msg: dict[str, Any]) -> str:
    """What the sender typed: the text parts opencode did not add itself (`synthetic`)."""
    return " ".join(
        _said(p) for p in msg["parts"] if p.get("type") == "text" and not p.get("synthetic")
    )


def _turn_open(msgs: list[dict[str, Any]], now: float) -> int | None:
    """Index of the assistant message still being written, None when no turn is running."""
    for i in range(len(msgs) - 1, -1, -1):
        data = msgs[i]["data"]
        if data.get("role") != "assistant":
            continue
        at = data.get("time")
        done = (isinstance(at, dict) and at.get("completed")) or data.get("error")
        return None if done or now - msgs[i]["touched"] > _STALE_S else i
    return None


def _split(handle: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """(user messages the model has taken, user messages still queued behind a running turn).

    Measured on 1.19.6: a message submitted mid-turn is stored at once, after the assistant
    message still being written; the next assistant message is what takes it.
    """
    msgs = _messages(handle)
    open_at = _turn_open(msgs, time.time())
    cut = len(msgs) if open_at is None else open_at
    users = [(i, x) for i, x in enumerate(msgs) if x["data"].get("role") == "user"]
    return [x for i, x in users if i < cut], [x for i, x in users if i > cut]


def ran(handle: str, want: str, since: float = 0.0, until: float = 0.0) -> bool:
    """True when `want` is in a user message the model has taken, inside [since, until]."""
    return any(
        x["at"] >= since and (not until or x["at"] <= until) and want in _text(x)
        for x in _split(handle)[0]
    )


def queued(
    handle: str, want: str, since: float = 0.0, until: float = 0.0
) -> list[tuple[float, str, str]]:
    """`want` waiting behind a running turn, shaped like claude's queue events."""
    return [
        (x["at"], "enqueue", "")
        for x in _split(handle)[1]
        if x["at"] >= since and (not until or x["at"] <= until) and want in _text(x)
    ]


def depth(handle: str) -> int:
    """How many user messages wait behind the running turn."""
    return len(_split(handle)[1])


def context(handle: str) -> int | None:
    """Prompt tokens of the newest model reply: the context NOW, not the cumulative bill.

    `input + cache.read + cache.write` (measured: it equals the provider's prompt_tokens). A
    reply still in flight or failed carries zeros and is skipped; a compaction newer than the
    last usage makes the figure unknown.
    """
    for x in reversed(_messages(handle)):
        data = x["data"]
        if data.get("summary") is True or any(p.get("type") == "compaction" for p in x["parts"]):
            return None
        if data.get("role") != "assistant":
            continue
        use = data.get("tokens")
        if not isinstance(use, dict):
            continue
        cache = use.get("cache")
        cache = cache if isinstance(cache, dict) else {}
        total = 0
        for v in (use.get("input"), cache.get("read"), cache.get("write")):
            # the box writes these: a word, a list or 1e999 is no count
            total += int(v) if isinstance(v, (int, float)) and 0 < v < _MOST_TOKENS else 0
        if total:
            return total
    return None


def footer_tokens(pane: str) -> int | None:
    """The token figure of opencode's session footer (`29.3K  ctrl+p commands`), or None.

    For a store we cannot read (a cell's). Only the bottom rows: the same words higher up are chat
    text.
    """
    for line in reversed([ln for ln in pane.splitlines() if ln.strip()][-4:]):
        hit = _FOOTER.search(line)
        if hit:
            unit = {"K": 1_000, "M": 1_000_000}.get(hit.group(2) or "", 1)
            return round(float(hit.group(1)) * unit) or None
    return None


def session_from_prompt(cfg: Config, m: dict[str, Any] | None, payload: str, since: float) -> str:
    """The id of an agent with none yet (or a `foreign` one), proven by our prompt; '' else.

    opencode mints the id on the first message. Only top-level sessions of the agent's folder,
    changed since the send, that no other mapping owns are searched; exactly one must hold the
    text. The hit is recorded on the mapping (persist-once).
    """
    from . import mapping as mapping_mod

    if m is None or not readable_row(cfg, m):
        return ""
    old = str(m.get("uuid") or "").strip()
    if old and not _foreign_row(cfg, m):
        return ""
    name, want = str(m.get("tmux_name") or ""), payload.strip() or payload
    hits: set[str] = set()
    for db, dirs in _searchable(cfg, m):
        marks = ",".join("?" for _ in dirs)
        rows = _rows(
            db,
            "SELECT id FROM session WHERE parent_id IS NULL AND time_archived IS NULL "  # noqa: S608
            f"AND directory IN ({marks}) AND time_updated >= ?",
            (*dirs, str(int(since * 1000))),
        )
        for (sid,) in rows or ():
            if not valid(sid) or mapping_mod.uuid_owner(cfg, sid, exclude=name):
                continue
            said = _rows(
                db,
                "SELECT p.data FROM message m JOIN part p ON p.message_id = m.id "
                "WHERE m.session_id = ? AND m.time_created >= ? "
                "AND json_extract(m.data, '$.role') = 'user'",
                (sid, str(int(since * 1000))),
            )
            if any(want in _said(_obj(r[0])) for r in said or ()):
                hits.add(sid)
    if len(hits) != 1 or not name:
        return ""
    sid = hits.pop()
    with contextlib.suppress(Exception):  # an unrecorded id is re-proven by the next send
        record(cfg, name, m, old, sid)
    return sid
