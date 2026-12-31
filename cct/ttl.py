"""TTL for test/sandbox agents (cct-ident): spawned test agents never outlive their budget.

The rule: a test agent must never be left running (one ran 18 h at 1.7 cores). A spawn records
`<CCT_DIR>/ttl/<name>.json` -- `{name, ident, uuid, set_at, expires, ttl, why}` -- and the
monitor sweep (`sweep`) kills + archives every expired one and appends a line to
`<CCT_DIR>/ttl-reaped.jsonl`.

WHO GETS A TTL, in order: an explicit `--ttl <dur>` (`none` opts out); the `--test` flag; a
test-looking name (`test`/`sandbox`/`tmp`/`scratch` as a whole `-`/`_`/`.` separated word) ON A
FRESH SPAWN ONLY -> `CCT_TEST_TTL` (default 2h). REAL AGENTS GET NOTHING BY DEFAULT: no flag, no
match, no record. `CCT_TTL=off` is the fleet-wide brake, like CCT_REAP=off. It stops the sweep and
new time-boxes, with one exception: a fork of a time-boxed parent always gets the parent's
remaining time (`for_fork`), because the caller's setting must not free it.

THE NAME RULE NEVER APPLIES TO A NAME WITH HISTORY. A resume of a mapped agent is not a
throwaway, whatever it is called: on host-a 3 of 531 mapped names matched the rule and were real
agents (`alpha-test-dev`, `test-demo-manager`, `org-b-sandbox-watcher`), and the next
`cct <name>` would have had each one killed and archived 2 h later. So restart / restore /
recover / resume never stamp by name; a record made at the fresh spawn stays in force across
them (it is bound to the identity). A fresh conversation started without a TTL ends it.

AN EXPIRED LIVE AGENT IS WARNED BEFORE IT IS KILLED: one message from `cct-ttl`, then WARN_GRACE
to wrap up. A turn still running after that is waited for, but only for BUSY_DEFER_MAX: the
agent this exists for ran busy for 18 h, so busy can delay the kill, never cancel it.

THE RECORD FOLLOWS THE IDENTITY, NOT THE NAME (W1, proved in formal/ttl_reaper.py). It carries
`ident` (the mapping's cct_uuid, minted once, stable across renames and conversation rolls) next to
the engine `uuid`. `cct rename` moves the record with its agent; the sweep looks up where the
identity lives now when the record's name is not its own any more; a new agent under an old name
only has the stale record dropped. Identity is checked before the warning and again right before
the kill, under the name's spawn lock, so nobody can take the name in between. A live session with
no mapping proves nothing and is not killed. A kill whose archive is refused (a pty holder still
winding down) leaves the record `killed` so the next sweep retries the archive.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import time
from typing import TYPE_CHECKING, Any

from .errors import CctError, usage
from .jsonio import append_jsonl, locked, read_json, write_json_atomic

if TYPE_CHECKING:
    from typing import TextIO

    from .config import Config
    from .resolve import World

__all__ = [
    "BUSY_DEFER_MAX",
    "DEFAULT_TEST_TTL",
    "STUCK_LOG_EVERY",
    "WARN_GRACE",
    "WARN_SENDER",
    "effective",
    "for_fork",
    "forget",
    "parse_duration",
    "record",
    "renamed",
    "stuck",
    "sweep",
    "timeboxed",
]

DEFAULT_TEST_TTL = "2h"
WARN_SENDER = "cct-ttl"  # the name the expiry warning is sent from
WARN_GRACE = 300.0  # seconds between the warning and the earliest kill
BUSY_DEFER_MAX = 1800.0  # a busy agent is waited for at most this long past the grace
STUCK_LOG_EVERY = 3600.0  # a record the sweep cannot finish is logged once, then at most hourly
STUCK_GIVE_UP = 86400.0  # ... and after this long it is parked as `<file>.stuck`, not retried
_STUCK = (
    "killed; archive deferred",
    "not killed",
    "error",
)  # outcomes that keep the record for a retry
_TEST_NAME = re.compile(r"(?:^|[-_.])(?:test|sandbox|tmp|scratch)(?:$|[-_.])")
_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}
_DUR = re.compile(r"(\d+(?:\.\d+)?)([smhd]?)")


def parse_duration(text: str) -> float:
    """`90s`/`30m`/`2h`/`1d`/bare seconds -> seconds; a bad or non-positive value refuses."""
    m = _DUR.fullmatch(text.strip().lower())
    secs = float(m.group(1)) * _UNITS[m.group(2) or "s"] if m else 0.0
    if secs <= 0:
        raise usage(f"cct: --ttl '{text}' is not a duration (use e.g. 90s, 30m, 2h, 1d, or none)")
    return secs


def effective(
    cfg: Config, name: str, ttl_arg: str = "", test: bool = False, *, fresh: bool = True
) -> float | None:
    """Seconds this spawn may live, or None when it gets no TTL (the real-agent default).

    `fresh` is False for a name that already has a mapping (a resume): the name rule is then
    off, and only an explicit `--ttl` / `--test` time-boxes it.
    """
    if cfg.env.get("CCT_TTL") == "off":
        return None
    if ttl_arg:
        return None if ttl_arg.strip().lower() == "none" else parse_duration(ttl_arg)
    if test or (fresh and _TEST_NAME.search(name)):
        return parse_duration(cfg.env.get("CCT_TEST_TTL") or DEFAULT_TEST_TTL)
    return None


def for_fork(cfg: Config, parent: str, chosen: str) -> tuple[float, str] | None:
    """`(seconds, why)` for a fork of `parent`, or None when it gets no TTL.

    A fork never outlives a time-boxed parent: it gets what the parent has LEFT. Otherwise only
    `chosen`, the part of the name this fork's maker typed, is held to the test-name rule: the
    parent's own name is in every derived fork name, and real agents are called `test-...`.

    `CCT_TTL` switches off the name rule only (in `effective`). The parent's remaining time holds
    whatever the caller sets: else an agent forks itself out of its own time box.
    """
    from . import mapping

    found = []
    named = effective(cfg, chosen)
    if named is not None:
        found.append((named, "test-name"))
    rec = read_json(record_path(cfg, parent))
    if (
        isinstance(rec, dict)
        and _is_num(rec.get("expires"))
        and not _foreign(rec, mapping.load(cfg, parent) or {})
    ):
        found.append((max(1.0, rec["expires"] - time.time()), f"fork of time-boxed {parent}"))
    return min(found, default=None)


def _dir(cfg: Config) -> str:
    return os.path.join(cfg.cct_dir, "ttl")


def timeboxed(cfg: Config) -> set[str]:
    """Names that carry (or carried, if reaped and logged) a TTL: throwaway test/rig agents."""
    names: set[str] = set()
    with contextlib.suppress(OSError):
        names.update(f[:-5] for f in os.listdir(_dir(cfg)) if f.endswith(".json"))
    for path in (_log(cfg), _marks(cfg)):
        with contextlib.suppress(OSError), open(path, encoding="utf-8") as fh:
            for line in fh:
                with contextlib.suppress(ValueError, AttributeError):
                    names.add(str(json.loads(line).get("name") or ""))
    names.discard("")
    return names


def _marks(cfg: Config) -> str:
    """The durable list of every name that was ever time-boxed (never trimmed on reap)."""
    return os.path.join(cfg.cct_dir, "harness.jsonl")


def _log(cfg: Config) -> str:
    return os.path.join(cfg.cct_dir, "ttl-reaped.jsonl")


def record(
    cfg: Config,
    name: str,
    uuid: str,
    secs: float,
    why: str,
    now: float | None = None,
    *,
    ident: str = "",
) -> str:
    """Write the expiry record for `name` (identity `ident`, its cct_uuid); returns its path."""
    t = time.time() if now is None else now
    path = record_path(cfg, name)
    # the mark outlives the record (a reaped record is deleted): `cct human-log` reads it
    append_jsonl(_marks(cfg), {"ts": t, "name": name, "uuid": uuid, "why": why})
    with locked(path):
        write_json_atomic(
            path,
            {
                "name": name,
                "ident": ident,
                "uuid": uuid,
                "set_at": t,
                "expires": t + secs,
                "ttl": secs,
                "why": why,
            },
        )
    return path


def _is_num(x: object) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool)


def _put(path: str, old: dict[str, Any], new: dict[str, Any] | None) -> bool:
    """Replace record `old` by `new` (None = delete it), only if `old` is still what is on disk.

    A rename may move the record while the sweep works on it: a blind write would bring it back
    under the old name, a blind unlink would delete somebody else's.
    """
    with locked(path):
        if read_json(path) != old:
            return False
        if new is None:
            os.unlink(path)
        else:
            write_json_atomic(path, new)
        return True


ADOPT_SLACK = 5.0  # clock slack: a spawn writes its mapping BEFORE its record


def _foreign(rec: dict[str, Any], m: dict[str, Any]) -> bool:
    """True when mapping `m` (under the record's name now) is NOT the agent the record is for.

    The name was reused. Checked live or dormant alike (W1, fable-invariants).

    Another cct_uuid is another agent, always. The same cct_uuid on another conversation is ours
    only when the mapping's roll history shows it came from the recorded one. A record with no
    engine uuid yet (codex learns it a moment after spawn) is settled by the cct_uuid alone. Only
    a record with neither (written by an older cct, or CCT_IDV2=off) falls back to time: a mapping
    started after the record belongs to whoever took the name later.
    """
    if not m:
        return False
    ident, cid = rec.get("ident"), m.get("cct_uuid")
    if ident and cid and ident != cid:
        return True
    uuid = rec.get("uuid")
    if uuid:
        hops = m.get("history")
        rolled = [h.get("uuid") for h in hops if isinstance(h, dict)] if hops else []
        return m.get("uuid") != uuid and uuid not in rolled
    if ident and cid:
        return False
    started = m.get("started_at")
    set_at = rec.get("set_at")
    return (
        isinstance(started, (int, float))
        and isinstance(set_at, (int, float))
        and started > set_at + ADOPT_SLACK
    )


def record_path(cfg: Config, name: str) -> str:
    """Where `name`'s expiry record lives."""
    return os.path.join(_dir(cfg), f"{name}.json")


def renamed(cfg: Config, old: str, new: str) -> None:
    """The agent `old` is called `new` now (its mapping already moved): move its record along.

    A record under `old` that is for somebody else stays: it never follows a stranger. A record
    already under `new` is a leftover of an earlier holder (a rename onto a mapped name is
    refused), so it is logged and dropped, never a reason to leave ours behind.
    """
    from . import mapping

    src, dst = record_path(cfg, old), record_path(cfg, new)
    if not (os.path.exists(src) or os.path.exists(dst)):
        return
    m = mapping.load(cfg, new) or {}
    first, second = sorted((src, dst))  # one lock order, whichever way two renames cross
    with locked(first), locked(second):
        rec, left = read_json(src), read_json(dst)
        ours = isinstance(rec, dict) and not _foreign(rec, m)
        if isinstance(left, dict) and (ours or _foreign(left, m)):
            _log_outcome(cfg, left, time.time(), f"stale-record: '{old}' was renamed to its name")
            os.unlink(dst)
        if ours:
            write_json_atomic(dst, {**rec, "name": new})
            os.unlink(src)


def forget(cfg: Config, name: str) -> None:
    """A fresh conversation without a TTL took `name`: an old record there is not about it."""
    path = record_path(cfg, name)
    rec = read_json(path)
    if isinstance(rec, dict) and _put(path, rec, None):
        _log_outcome(cfg, rec, time.time(), "stale-record: a new agent was started under the name")


def _follow(
    cfg: Config, world: World, rec: dict[str, Any], path: str
) -> tuple[dict[str, Any], str]:
    """The record and its path under the name its agent has NOW.

    `cct rename` moves the record itself; this catches one it could not (killed half-way, or done
    by an older cct). Nothing moves when the agent is gone or already has its own record.
    """
    from . import mapping

    name = rec["name"]
    here = world.mapping(name) or {}
    key, want = ("cct_uuid", rec.get("ident")) if rec.get("ident") else ("uuid", rec.get("uuid"))
    if not want or (here and not _foreign(rec, here)):
        return rec, path
    for n, m in mapping.load_all_listing(cfg).items():
        dst = record_path(cfg, n)
        if m.get(key) == want and not _foreign(rec, m) and not os.path.exists(dst):
            renamed(cfg, name, n)
            return read_json(dst, rec), dst
    return rec, path


def _warn(cfg: Config, world: World, rec: dict[str, Any], path: str, out: TextIO) -> None:
    """Tell the agent its time is up. Best effort: an unreachable pane is still killed on time."""
    from . import messaging

    name = rec["name"]
    text = (
        f"Your TTL ({rec.get('ttl', 0):.0f}s, set by {rec.get('why') or '?'}) has expired. This "
        f"session will be KILLED AND ARCHIVED in about {WARN_GRACE / 60:.0f} min; a turn still "
        f"running then is waited for, at most {BUSY_DEFER_MAX / 60:.0f} min more. Save your "
        f"work and report to your manager now. If this is not a throwaway test agent, say so "
        f"to your manager at once: removing {path} before then cancels the kill."
    )
    try:
        rc = messaging.send(cfg, world, name, text, from_override=WARN_SENDER)
    except Exception as e:  # noqa: BLE001 -- any failed warning still starts the grace clock
        from . import errlog

        errlog.note(cfg, "ttl", "ttl expiry warning not delivered", f"{name}: {e}")
        print(f"  ↳ ttl warning to '{name}' FAILED: {e}", file=out)
        return
    print(f"  ↳ ttl expired '{name}': warned (send rc {rc}), kill in {WARN_GRACE:.0f}s", file=out)


def _hold(cfg: Config, world: World, rec: dict[str, Any], path: str, t: float, out: TextIO) -> bool:
    """True = leave a LIVE expired agent alone this sweep (just warned, in its grace, or busy)."""
    name = rec["name"]
    if not world.has_live(name):
        return False
    m = world.mapping(name)
    if not m or _foreign(rec, m):
        return False  # not (provably) ours: _reap_one kills nothing, so there is no warning
    warned = rec.get("warned")
    if not warned:
        _warn(cfg, world, rec, path, out)
        _put(path, rec, {**rec, "warned": t})
        return True
    if t < warned + WARN_GRACE:
        return True
    from . import monitor

    try:
        busy = monitor.classify(cfg, world, name) != "idle"
    except Exception:  # noqa: BLE001 -- a pane that cannot be read delays the kill, never ends it
        busy = True
    return busy and t < warned + WARN_GRACE + BUSY_DEFER_MAX


def _reap_one(cfg: Config, world: World, rec: dict[str, Any], out: TextIO) -> str:
    """Kill (when still ours) and archive one expired record; returns the logged outcome.

    Under the name's spawn lock: from the identity check to the kill nobody can take the name.
    """
    from . import spawnlock

    with spawnlock.spawn_lock(cfg, rec["name"], wait=0, verb="ttl"):
        return _reap_locked(cfg, world, rec, out)


def _reap_locked(cfg: Config, world: World, rec: dict[str, Any], out: TextIO) -> str:
    from . import archive, orgs
    from .bus import log_message

    name = rec["name"]
    m = world.mapping(name) or {}
    if _foreign(rec, m):  # live or dormant: a reused name is never ours to kill or archive
        return "stale-record: name now belongs to a different session; not killed"
    if world.has_live(name):
        if not m:
            return "not killed: the live session has no mapping, so nothing proves it is ours"
        world.tmux.kill_session(name)
        log_message(
            cfg,
            "cct",
            name,
            m.get("project") or orgs.project_of_cwd(cfg, m.get("cwd", "")),
            "normal",
            "kill",
            f"ttl expired ({rec.get('ttl', 0):.0f}s): session killed",
        )
    if not m:
        return "nothing was live; no mapping to archive"
    try:
        archive.run(cfg, world, [name], why="ttl expired", out=out)
    except CctError as e:
        return f"killed; archive deferred: {e}"
    return "killed+archived"


def expired(cfg: Config, now: float | None = None) -> list[dict[str, Any]]:
    """The TTL records past their expiry, read-only (what `cct monitor --dry` lists)."""
    if cfg.env.get("CCT_TTL") == "off" or not os.path.isdir(_dir(cfg)):
        return []
    t = time.time() if now is None else now
    out: list[dict[str, Any]] = []
    for fn in sorted(os.listdir(_dir(cfg))):
        rec = read_json(os.path.join(_dir(cfg), fn))
        if (
            fn.endswith(".json")
            and isinstance(rec, dict)
            and _is_num(rec.get("expires", t + 1))
            and t >= rec.get("expires", t + 1)
            and isinstance(rec.get("name"), str)
        ):
            out.append(rec)
    return out


def sweep(cfg: Config, world: World, out: TextIO, now: float | None = None) -> list[str]:
    """Reap every expired TTL record; returns the names handled. Never raises past one record."""
    if cfg.env.get("CCT_TTL") == "off" or not os.path.isdir(_dir(cfg)):
        return []
    t = time.time() if now is None else now
    done: list[str] = []
    for fn in sorted(os.listdir(_dir(cfg))):
        path = os.path.join(_dir(cfg), fn)
        rec = read_json(path)
        if not fn.endswith(".json") or not isinstance(rec, dict):
            continue
        rec = _adopt_ids(world, rec, path)
        exp = rec.get("expires")
        if exp is not None and not _is_num(exp):  # a bad record must not end every sweep early
            _park(cfg, path, t, rec, out)
            continue
        if exp is None or t < exp:
            continue
        if not isinstance(rec.get("name"), str):
            _park(cfg, path, t, rec, out)  # stuck by construction: it can never be reaped
            continue
        try:
            rec, path = _follow(cfg, world, rec, path)
            if _hold(cfg, world, rec, path, t, out):
                continue
            outcome = _reap_one(cfg, world, rec, out)
        except Exception as e:  # noqa: BLE001 — one bad record must not stop the sweep
            outcome = f"error: {e}"
        keep = outcome.startswith(_STUCK)
        prev = rec.get("stuck") or {}
        if keep and t - prev.get("since", t) >= STUCK_GIVE_UP:
            _give_up(cfg, path, t, rec, outcome, out)
            done.append(str(rec["name"]))
            continue
        if keep and prev.get("outcome") == outcome and t < prev.get("logged", 0) + STUCK_LOG_EVERY:
            done.append(str(rec["name"]))  # same stuck outcome, logged recently: stay quiet
            continue
        _log_outcome(cfg, rec, t, outcome, out)
        if keep:
            stuck_now = {"outcome": outcome, "since": prev.get("since", t), "logged": t}
            _put(path, rec, {**rec, "stuck": stuck_now})
        else:
            _put(path, rec, None)
        done.append(str(rec["name"]))
    return done


def _adopt_ids(world: World, rec: dict[str, Any], path: str) -> dict[str, Any]:
    """Give a record the ids it lacks as soon as its agent's mapping has them.

    A codex spawn learns its session id a moment after spawn; a record written by an older cct
    has no `ident`.
    """
    name = rec.get("name")
    if (rec.get("uuid") and rec.get("ident")) or not isinstance(name, str):
        return rec
    m = world.mapping(name) or {}
    if _foreign(rec, m):  # someone else's mapping
        return rec
    new = {
        **rec,
        "uuid": rec.get("uuid") or m.get("uuid") or "",
        "ident": rec.get("ident") or m.get("cct_uuid") or "",
    }
    if new["uuid"] == (rec.get("uuid") or "") and new["ident"] == (rec.get("ident") or ""):
        return rec
    return new if _put(path, rec, new) else rec


def _log_outcome(
    cfg: Config, rec: dict[str, Any], t: float, outcome: str, out: TextIO | None = None
) -> None:
    append_jsonl(
        _log(cfg),
        {
            "ts": t,
            "name": rec.get("name"),
            "uuid": rec.get("uuid"),
            "ttl": rec.get("ttl"),
            "why": rec.get("why"),
            "outcome": outcome,
        },
    )
    if outcome.startswith((*_STUCK, "unreadable", "gave up")):
        from . import errlog

        errlog.note(
            cfg,
            "ttl",
            "ttl reap could not finish: " + outcome.split(":", 1)[0],
            f"{rec.get('name')}: {outcome}",
        )
    if out is not None:
        print(f"  ↳ ttl reap '{rec.get('name')}': {outcome}", file=out)


def _park(cfg: Config, path: str, t: float, rec: dict[str, Any], out: TextIO) -> None:
    """Move a record with no usable name or expiry aside as `<file>.bad` (never deleted)."""
    os.replace(path, path + ".bad")
    _log_outcome(cfg, rec, t, f"unreadable record (no name or expiry): parked as {path}.bad", out)


def _give_up(
    cfg: Config, path: str, t: float, rec: dict[str, Any], outcome: str, out: TextIO
) -> None:
    """Stop retrying a record that has been stuck for STUCK_GIVE_UP: park it as `<file>.stuck`.

    Two bench agents whose names already had an archived identity were retried by the sweep on
    two hosts every pass, with an hourly log line each, and could never succeed. The record is
    moved, never deleted, and `stuck()` keeps naming it so `cct who` still shows it.
    """
    os.replace(path, path + ".stuck")
    hours = STUCK_GIVE_UP / 3600
    _log_outcome(
        cfg,
        rec,
        t,
        f"gave up after {hours:.0f} h, no more retries (record parked as {path}.stuck; "
        f"finish by hand, e.g. `cct archive {rec.get('name')}`): {outcome}",
        out,
    )


def stuck(cfg: Config) -> list[tuple[str, str]]:
    """`(name, outcome)` for every record the sweep has tried and cannot finish (read-only)."""
    d = _dir(cfg)
    rows: list[tuple[str, str]] = []
    for fn in sorted(os.listdir(d)) if os.path.isdir(d) else []:
        parked = fn.endswith(".json.stuck")
        rec = read_json(os.path.join(d, fn)) if fn.endswith(".json") or parked else None
        if isinstance(rec, dict) and isinstance(rec.get("stuck"), dict):
            what = str(rec["stuck"].get("outcome", "?"))
            rows.append(
                (str(rec.get("name") or fn), f"PARKED, not retried: {what}" if parked else what)
            )
    return rows
