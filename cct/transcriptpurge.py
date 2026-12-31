"""Remove the EXISTING transcript copies of a backup-off fleet (cct/backupflag.py).

`--apply` IS SWITCHED OFF: nothing is purged or deleted (12-26). `command` refuses it first, for
every caller, and every function below that removes something refuses by itself
(`transcriptstore.refuse_delete`). The dry run works. What follows describes the code behind that.

`cct transcripts purge --fleet <org>/<fleet> [--apply]`: a dry run unless `--apply`; it refuses
while backup is on for the fleet. The dry run is free. `--apply` deletes history, so it needs BOTH
the human (the shared check, audited in `isolation-audit.jsonl`) and a fleet that is private now; a
flag that cannot be read counts as not private.

A copy is the fleet's when its record is tagged with that fleet's id (`backupflag.Ids`: a name may
have been another fleet's) and nobody else has a claim to the conversation. A record without a tag
proves nothing: it is listed, not removed. It touches exactly these, every one resolved from
config or from an index record, never by a walk of a filesystem or a read of a backup's body:
  * the backup copies the index records and this host's checkpoints name, with every
    `.generations` copy of the same source file, on the host the record names: here directly,
    elsewhere through the same ssh worker the backup writes with;
  * `<db_queue_dir>/transcript-snap/<user>/` (the consistent opencode.db snapshots) of a home
    whose every record is the fleet's;
  * `<db_queue_dir>/transcript-state/*.json` checkpoints of those files (the local index rows);
  * the primary DB's `transcripts` rows of those files, and the `ops` rows that hold their
    records (their args become `{"_purged": true}`), inside the Litestream pause every rewrite of
    primary.sqlite uses, then VACUUM. The ops-archive files are not rewritten.
A row or checkpoint is the only pointer to its copies, so it goes only once they are proven gone.
Whatever stays (a copy out of reach, one another fleet shares, a row on another host's primary) is
listed as `left:` and `--apply` exits 3; run it again, where the line says, until nothing is left.
  * `<cct dir>/calls-clones/<clone>/` (what a master wrote for its voice clone) when every line in
    it is this fleet's and no mapping, live or archived, has the master's session in another
    fleet; judged again with the files locked. Anything that cannot be told is listed as `left:`.
The audit log `transcripts-purge-audit.jsonl` (in the cct dir) holds paths, byte counts and row
counts only, never a byte of any transcript.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import shutil
import sqlite3
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from . import (
    backupflag,
    db,
    dbq,
    isolation,
    orgs,
    privacy,
    privdirs,
    transcriptbackup,
    transcriptstore,
)
from . import mapping as mapping_mod
from .errors import EXIT_BLOCKED, EXIT_FAILED, EXIT_OK, CctError, failed, usage
from .jsonio import append_jsonl, read_json

if TYPE_CHECKING:
    from collections.abc import Iterator

    from .config import Config

AUDIT = "transcripts-purge-audit.jsonl"
PURGED = {"_purged": True}


@dataclass(frozen=True)
class Source:
    """One backed-up file at its destination: every copy of it shares this key."""

    where: str  # the ssh alias, '' = this host
    root: str
    rel: str  # under `root`, without a generation: `<source host>/<engine>/...`, unique by itself

    def show(self, rel: str = "") -> str:
        """The location as a person would type it."""
        return (f"{self.where}:" if self.where else "") + f"{self.root}/{rel or self.rel}"


@dataclass
class Plan:
    """What a purge would remove: paths with bytes, and DB row counts; and what it cannot."""

    fleet: str
    paths: list[tuple[str, int]] = field(default_factory=list)  # local file or exact dir, bytes
    copies: list[tuple[Source, str, int]] = field(default_factory=list)  # one copy, bytes
    gone: set[Source] = field(default_factory=set)  # files with no copy left, or another fleet's
    checkpoints: list[tuple[str, set[Source | None]]] = field(default_factory=list)
    clones: list[str] = field(default_factory=list)  # voice clone folders (also in `paths`)
    rows: list[int] = field(default_factory=list)  # `transcripts` row seqs
    tombstone: list[int] = field(default_factory=list)  # ops seqs whose args become {_purged}
    strip: list[int] = field(default_factory=list)  # ops seqs that keep their ref, lose `prev`
    notes: list[str] = field(default_factory=list)
    left: list[str] = field(default_factory=list)  # what stays, each with why


def _size(path: str) -> int:
    """Bytes of a file, or of every file below an exact directory (stat only)."""
    if os.path.isfile(path):
        return os.path.getsize(path)
    return sum(
        os.path.getsize(os.path.join(d, f))
        for d, _, files in os.walk(path)
        for f in files
        if os.path.isfile(os.path.join(d, f))
    )


def _source(cfg: Config, rec: dict[str, Any], location: str) -> Source | None:
    """Where `location` (a record's own spelling) is; None when it has not the backup layout."""
    host, _, path = location.partition(":")
    if host.startswith("/"):
        host, path = "", location
    if host in ("", "local"):  # a path without a host is on the machine that wrote the record
        host = str(rec["host"])
    at = path.find(f"/{rec['host']}/{rec['engine']}/")
    if at <= 0:
        return None
    where = "" if host in ("local", cfg.host_label) else host
    return Source(where, path[:at], transcriptstore.source_path(path[at + 1 :]))


class Reach:
    """The destinations of one purge: this host's directly, any other through one ssh worker."""

    def __init__(self, cfg: Config) -> None:
        """Nothing is opened until a source on that host is asked for."""
        self.cfg = cfg
        self.stores: dict[tuple[str, str], transcriptstore.Store] = {}
        self.dead: dict[tuple[str, str], str] = {}

    def __enter__(self) -> Reach:  # noqa: PYI034 -- Python 3.9 has no typing.Self
        """Keep the workers for the whole purge."""
        return self

    def __exit__(self, *exc: object) -> None:
        """Close every worker (one that died has nothing left to flush)."""
        for store in self.stores.values():
            with contextlib.suppress(OSError):
                store.__exit__()

    def _store(self, src: Source) -> transcriptstore.Store:
        key = (src.where, src.root)
        if key in self.dead:
            raise failed(self.dead[key])
        if key not in self.stores:
            self.stores[key] = transcriptstore.Store(self.cfg, f"{src.where}:{src.root}")
        return self.stores[key]

    def _ask(self, src: Source, verb: str, rel: str) -> Any:
        if not src.where:
            return getattr(transcriptstore, verb)(src.root, rel)
        try:
            return getattr(self._store(src), verb)(rel)
        except (OSError, CctError) as e:  # its stream is out of step now: ask it nothing more
            why = self.dead.setdefault((src.where, src.root), f"{src.where} did not answer: {e}")
            raise failed(why) from e

    def copies(self, src: Source) -> tuple[list[tuple[str, int]], str]:
        """(every copy of `src`, '') or ([], why it cannot be told)."""
        try:
            return self._ask(src, "copies", src.rel), ""
        except (OSError, CctError) as e:
            return [], str(e)

    def remove(self, src: Source, rel: str) -> None:
        """Unlink one copy; a failure shows when `copies` is asked again."""
        transcriptstore.refuse_delete()  # outside the `suppress` below
        with contextlib.suppress(OSError, CctError):
            self._ask(src, "remove", rel)


class Mine:
    """The records of one fleet alone; with `gone`, only those whose copies are proven gone."""

    def __init__(
        self, cfg: Config, whose: backupflag.Whose, fleet: str, gone: set[Source] | None = None
    ) -> None:
        """`fleet` is matched by name, through `whose`."""
        self.cfg, self.whose, self.fleet, self.gone = cfg, whose, fleet, gone

    def record_off(self, rec: dict[str, Any], *, past: bool = False) -> bool:
        """True when `rec` is this fleet's and no other's (and nothing it points to is left)."""
        if self.whose.fleets(rec, past=past) != {self.fleet}:
            return False
        return self.gone is None or _source(self.cfg, rec, str(rec["backup_path"])) in self.gone


def _checkpoints(cfg: Config) -> list[tuple[str, dict[str, Any], list[str]]]:
    """(file, whose file it is, the locations it names) for every checkpoint of this host."""
    out = []
    folder = os.path.join(cfg.db_queue_dir, "transcript-state")
    for name in sorted(os.listdir(folder)) if os.path.isdir(folder) else []:
        path = os.path.join(folder, name)
        state = read_json(path, {})
        rec, pending = state.get("record") or {}, str(state.get("pending") or "")
        names = [str(rec["backup_path"])] if rec else []
        if pending:
            names.append(transcriptbackup._location(str(state["destination"]), pending))  # noqa: SLF001
        if not rec and pending:  # its first transfer never finished
            engine = [*pending.split("/"), ""][1]
            rec = state.get("source") or {
                "host": cfg.host_label,
                "engine": engine,
                "local_path": "/projects/" + "/".join(pending.split("/")[3:]),
            }
        if rec:
            out.append((path, rec, names))
    return out


def _key(rec: dict[str, Any]) -> tuple[Any, ...]:
    return rec.get("host"), rec.get("engine"), rec.get("local_path")


def _db_plan(con: Any, off: Mine) -> tuple[Plan, list[dict[str, Any]]]:
    """The rows to delete and the ops to tombstone or strip; and every row's record."""
    if con.execute("PRAGMA user_version").fetchone()[0] < 4:
        raise failed("cct transcripts purge: index requires schema 4; migrate the primary first")
    plan = Plan("")
    recs = []
    keys = set()  # the files whose row goes: a version of one from before the tags goes with it
    for seq, body in con.execute("SELECT seq, body FROM transcripts"):
        rec = json.loads(body)
        recs.append(rec)
        if off.record_off(rec):
            plan.rows.append(int(seq))
            keys.add(_key(rec))
    dead = set(plan.rows)
    live = {int(r[0]) for r in con.execute("SELECT seq FROM transcripts")} - dead
    tomb: set[int] = set(dead)
    strip: set[int] = set()

    def dies(rec: Any) -> bool:
        if not isinstance(rec, dict):
            return False
        bare = _key(rec) in keys and not backupflag.owner_parts(str(rec.get("owner") or ""))[1]
        return bare or off.record_off(rec, past=True)

    for seq, raw in con.execute("SELECT seq, args FROM ops WHERE store = 'transcripts'"):
        args = json.loads(raw)
        prev = args.get("prev")
        if dies(args.get("record")):
            tomb.add(int(seq))
        elif dies(prev):
            (strip if int(seq) in live else tomb).add(int(seq))
            if isinstance(args.get("prev_seq"), int):
                tomb.add(args["prev_seq"])
    plan.tombstone, plan.strip = sorted(tomb - strip), sorted(strip)
    return plan, recs


def _op_records(con: Any) -> list[dict[str, Any]]:
    """Every record the ops still hold: superseded versions may name an older destination."""
    out = []
    for (raw,) in con.execute("SELECT args FROM ops WHERE store = 'transcripts'"):
        args = json.loads(raw)
        out += [args[k] for k in ("record", "prev") if isinstance(args.get(k), dict)]
    return out


def _listed(items: list[str]) -> str:
    return ", ".join(items[:5]) + (f" and {len(items) - 5} more" if len(items) > 5 else "")


def _sort(
    cfg: Config,
    plan: Plan,
    whose: backupflag.Whose,
    fleet: str,
    named: list[tuple[dict[str, Any], str]],
) -> tuple[dict[Source, None], set[str]]:
    """(the fleet's own files, the `rel` of files another has a part in); undecidable: `left`."""
    mine: dict[Source, None] = {}
    others: set[str] = set()
    unknown: dict[str, None] = {}
    for rec, location in named:
        fleets, src = whose.fleets(rec), _source(cfg, rec, location)
        if fleets == {fleet} and src:
            mine[src] = None
        elif fleets == {fleet}:
            plan.left.append(f"{location}: not a path this backup writes; remove it by hand")
        elif src:
            others.add(src.rel)  # whatever ssh alias a row spells the destination with
        if backupflag.UNKNOWN in fleets:
            unknown[f"{rec['host']}:{rec['local_path']}"] = None
        elif fleet in fleets and fleets != {fleet}:
            rest = sorted(f or "sessions of no known fleet" for f in fleets - {fleet})
            plan.left.append(f"{location}: may also hold {', '.join(rest)}; not removed")
    if unknown:
        plan.left.append(
            f"{len(unknown)} file(s) in the index whose fleet cannot be told on this host (run "
            f"this on their source host, or check them by hand): {_listed(list(unknown))}"
        )
    return mine, others


def _unnamed(
    cfg: Config, plan: Plan, whose: backupflag.Whose, recs: list[dict[str, Any]], reach: Reach
) -> None:
    """List the opencode.db copies of the fleet's cell homes that no record names."""
    if not cfg.transcripts_dest:
        return
    alias, root = transcriptstore.split_location(cfg.transcripts_dest)
    alias = cfg.host_label if alias in ("", "local") else alias
    named = {src.rel for r in recs if (src := _source(cfg, r, str(r.get("backup_path") or "")))}
    for user in sorted(whose.cells):
        for host in sorted({cfg.host_label, *(str(r["host"]) for r in recs)}):
            rec = {"host": host, "engine": "opencode"}
            rel = os.path.join(host, "opencode", user, "opencode.db")
            src = _source(cfg, rec, transcriptbackup._location(f"{alias}:{root}", rel))  # noqa: SLF001
            if not src or src.rel in named:
                continue
            copies, why = reach.copies(src)
            if copies or why:
                plan.left.append(f"{src.show()}: {why or 'no index row says whose it is'}")


def _homes(
    cfg: Config,
    plan: Plan,
    whose: backupflag.Whose,
    fleet: str,
    recs: list[dict[str, Any]],
) -> list[str]:
    """This host's snapshot dirs of the fleet's cell homes; what no row proves goes to `left`.

    A home's Linux user is made of the fleet's NAME, which another fleet may have had: its copies
    go only as the index names them, and its snapshot only with a tagged row of the same database.
    """
    snaps: list[str] = []
    mixed: set[str] = set()
    own: set[str] = set()
    for rec in recs:
        home = backupflag._HOME.search(str(rec["local_path"]))  # noqa: SLF001 -- the one pattern
        if home and rec["host"] == cfg.host_label:
            if whose.fleets(rec) != {fleet}:
                mixed.add(home.group(1))
            elif str(rec.get("engine_uuid") or "").startswith("opencode.db@"):
                own.add(home.group(1))
    for user in sorted({*backupflag.off_users(cfg, [fleet]), *whose.cells, *own}):
        snap = os.path.join(cfg.db_queue_dir, "transcript-snap", user)
        if os.path.isdir(snap) and user in own - mixed:
            snaps.append(snap)
        elif os.path.isdir(snap):
            plan.left.append(f"{snap}: not known to be this fleet's alone; not removed")
    return snaps


def _clone_file(path: str, ids: backupflag.Ids) -> list[tuple[str, int, str] | None]:
    """(fleet, time, master's session) of every line of one file; None for what cannot be told.

    The time decides which fleet of a name a line is of, so a time that cannot be right tells
    nothing: not after the line before it, in the future, or the very second a name changed.
    """
    if not path.endswith(".jsonl") or os.path.islink(path) or not os.path.isfile(path):
        return [None]
    try:
        with open(path, "rb") as f:
            lines = f.read().split(b"\n")
    except OSError:
        return [None]
    out: list[tuple[str, int, str] | None] = []
    last = 1
    for line in lines:
        if not line.strip():
            continue
        try:
            row = json.loads(line)
            fleet, ts, master = row["fleet"], row["ts"], row["master"]
        except (ValueError, RecursionError, KeyError, TypeError):
            out.append(None)
            continue
        ok = bool(isinstance(fleet, str) and type(ts) is int and isinstance(master, str) and master)
        ok = ok and last <= ts <= time.time() and ts not in ids._stamps(fleet)  # noqa: SLF001
        out.append((fleet, ts, master) if ok else None)
        last = ts if ok else last
    return out


def _sessions(cfg: Config) -> tuple[dict[str, set[str]], bool]:
    """({session id: fleets of its mappings, live and archived}, whether every mapping reads)."""
    out: dict[str, set[str]] = {}
    sound = True
    for archived in (False, True):
        for m in mapping_mod.load_all_listing(cfg, archived=archived).values():
            if not m:
                sound = False
                continue
            old = [h.get("uuid") for h in m.get("history") or [] if isinstance(h, dict)]
            for key in (m.get("cct_uuid"), m.get("uuid"), *old):
                if key:
                    out.setdefault(str(key), set()).add(str(m.get("fleet") or ""))
    return out, sound


def _judge(cfg: Config, folder: str, ids: backupflag.Ids, fleet: str) -> tuple[bool, str]:
    """(whether the clone folder goes, else why it is listed as left; "" = it is another's)."""
    if os.path.islink(folder) or not os.path.isdir(folder) or not folder.endswith("-voice"):
        return False, "not a clone folder cct made; check it by hand"
    try:
        names = sorted(os.listdir(folder))
    except OSError as e:
        return False, f"cannot be read ({e.strerror}); not removed"
    mine = set(ids.of(fleet))
    rows = [r for name in names for r in _clone_file(os.path.join(folder, name), ids)]
    ours = [r for r in rows if r and ids.then({"fleet": r[0], "started_at": r[1]}) in mine]
    if not rows or (not ours and any(rows)):
        return False, ""
    if len(ours) != len(rows):
        why = "also holds text not known to be this fleet's; not removed"
    else:
        why = _elsewhere(cfg, {r[2] for r in ours}, ids, mine)
    return not why, why


def _elsewhere(cfg: Config, masters: set[str], ids: backupflag.Ids, mine: set[str]) -> str:
    """Why a master of these sessions may be outside the fleet (ids `mine`); "" when none is."""
    sessions, sound = _sessions(cfg)
    if not sound:
        return "a mapping cannot be read, its master may be elsewhere; not removed"
    for master in masters:
        for now in sorted(sessions.get(master, ())):
            if ids.now(now) not in mine:
                return f"its master is in fleet {now or '(none)'} now; not removed"
    return ""


def _clones(cfg: Config, plan: Plan, whose: backupflag.Whose, fleet: str) -> list[str]:
    """The voice clone folders (`cct calls summary`) that hold this fleet's text and no other's.

    A row is the fleet's when the name it is tagged with meant this fleet at the row's time. A
    folder with anything else in it, or whose master is in another fleet now, is not removed.
    """
    top = os.path.join(cfg.cct_dir, "calls-clones")
    if os.path.islink(top):
        plan.left.append(f"{top}: is a link; nothing in it was read")
        return []
    out: list[str] = []
    for clone in sorted(os.listdir(top)) if os.path.isdir(top) else []:
        folder = os.path.join(top, clone)
        goes, why = _judge(cfg, folder, whose.ids, fleet)
        if goes:
            out.append(folder)
        elif why:
            plan.left.append(f"{folder}: {why}")
    return out


def _remove_clone(cfg: Config, folder: str, ids: backupflag.Ids, fleet: str) -> str:
    """Remove a clone folder, judged again with every file locked; "" or why it stays.

    Only the locked files are unlinked, then the empty folder: a file made meanwhile keeps it. A
    writer that waited for a lock sees its file gone and writes a new one (summary._append).
    """
    transcriptstore.refuse_delete()
    held = []
    try:
        names = sorted(os.listdir(folder))
        for name in names:
            f = open(os.path.join(folder, name), "rb")  # noqa: SIM115 -- held until the end
            held.append(f)
            fcntl.flock(f, fcntl.LOCK_EX)
        goes, why = _judge(cfg, folder, ids, fleet)
        if not goes:
            return why or "it changed; not removed"
        for name in names:
            os.unlink(os.path.join(folder, name))
        os.rmdir(folder)
    except OSError as e:
        return f"not removed: {e.strerror}"
    finally:
        for f in held:
            f.close()
    return ""


def _whose(cfg: Config, fleet: str) -> backupflag.Whose:
    return backupflag.Whose(cfg, transcriptbackup._owners(cfg), [fleet], everywhere=True)  # noqa: SLF001


def plan_for(cfg: Config, org: str, fleet: str, reach: Reach, whose: backupflag.Whose) -> Plan:
    """Everything `purge` would remove for `fleet`; reads index records and lists paths only."""
    plan = Plan(f"{org}/{fleet}")
    if fleet not in whose.agents.values():
        plan.notes.append(f"no agent of fleet {fleet} in any mapping")
    with contextlib.closing(db.open_read(cfg)) as con:
        found, now = _db_plan(con, Mine(cfg, whose, fleet))
        old = _op_records(con)
    plan.rows, plan.tombstone, plan.strip = found.rows, found.tombstone, found.strip
    states = _checkpoints(cfg)
    snaps = _homes(cfg, plan, whose, fleet, [*now, *(rec for _, rec, _ in states)])
    _unnamed(cfg, plan, whose, [*now, *(rec for _, rec, _ in states)], reach)
    live = [(r, str(r["backup_path"])) for r in now]
    live += [(rec, name) for _, rec, names in states for name in names]
    mine, others = _sort(cfg, plan, whose, fleet, live)
    # a superseded version counts only as another place to look: everyone with a claim decides
    past = {
        src
        for r in old
        if whose.fleets(r, past=True) == {fleet}
        and (src := _source(cfg, r, str(r["backup_path"])))
        and (src.rel in others or whose.fleets(r) == {fleet})
    }
    # the session is another fleet's now: hands off
    plan.gone = {src for src in past - set(mine) if src.rel in others}
    plan.left += [
        f"{src.show()}: a row and a checkpoint disagree on whose it is; not removed"
        for src in mine
        if src.rel in others
    ]
    for src in [*mine, *sorted(past - set(mine), key=Source.show)]:
        if src.rel in others:
            continue
        copies, why = reach.copies(src)
        plan.copies += [(src, rel, size) for rel, size in copies]
        if why:
            plan.left.append(f"{src.show()} and its older generations: {why}")
        elif not copies:
            plan.gone.add(src)
    for path, rec, names in states:
        if whose.fleets(rec) == {fleet}:
            plan.checkpoints.append((path, {_source(cfg, rec, name) for name in names}))
    plan.clones = _clones(cfg, plan, whose, fleet)
    plan.paths = [(p, _size(p)) for p in [*snaps, *(p for p, _ in plan.checkpoints), *plan.clones]]
    away = sorted({str(r["host"]) for r in now if whose.fleets(r) == {fleet}} - {cfg.host_label})
    if away:
        plan.left.append(
            f"checkpoints and database snapshots on {', '.join(away)}, if any: run this there too"
        )
    if plan.rows and not db.is_primary(cfg):
        plan.left.append(
            f"{len(plan.rows)} index row(s): this host is not the DB primary; run this there "
            f"({cfg.db_primary}), then `cct db pull` here"
        )
    plan.left = list(dict.fromkeys(plan.left))
    return plan


def _not_private(cfg: Config, fleet: str) -> str:
    """Why `fleet` is not known to be private ('' when it is); read fresh, unreadable = refuse."""
    privacy.reset()
    try:
        # by the store's own word: what the mirror or the log says may hide text, never delete it
        private = fleet in privacy.private_fleets(cfg) and not privacy.is_inferred(cfg, fleet)
    except (CctError, OSError, ValueError, sqlite3.Error) as e:
        return f"cannot tell whether the fleet is private: {e}"
    return "" if private else "the fleet is not private"


def _switched_off(cfg: Config, args: list[str]) -> None:
    """Refuse `--apply` before anything is read, whoever asks; the attempt leaves an audit row."""
    who = isolation._not_human(cfg)  # noqa: SLF001 -- the one shared human check
    isolation._audit(  # noqa: SLF001 -- the one shared audit file
        cfg,
        {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "scope": " ".join(args),
            "verb": "transcripts-purge",
            "to": {"apply": True},
            **isolation.who_fields(who),
            "verdict": "refused",
            "why": ["purge --apply is switched off"],
        },
    )
    transcriptstore.refuse_delete()


def _gate_apply(cfg: Config, org: str, fleet: str) -> None:
    """Refuse (and audit) `--apply` unless the human runs it AND the fleet is private."""
    who = isolation._not_human(cfg)  # noqa: SLF001 -- the one shared human check
    why = [w for w in (str(who), _not_private(cfg, fleet)) if w]
    isolation._audit(  # noqa: SLF001 -- the one shared audit file
        cfg,
        {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "scope": f"{org}/{fleet}",
            "verb": "transcripts-purge",
            "to": {"apply": True},
            **isolation.who_fields(who),
            "verdict": "refused" if why else "ok",
            **({"why": why} if why else {}),
            **(
                {"evidence": ev}
                if (ev := isolation._evidence_used(who))  # noqa: SLF001 -- the shared evidence
                else {}
            ),
        },
    )
    if why:
        raise CctError(
            "cct transcripts purge: refused: a human must run this; only a private fleet can be"
            f" purged ({org}/{fleet}: {'; '.join(why)}). Nothing was removed",
            EXIT_BLOCKED,
        )
    isolation.warn_unproven(f"transcripts purge --apply for {org}/{fleet}")


def _resolve(cfg: Config, scope: str, *, apply: bool) -> tuple[str, str]:
    org_raw, sep, fleet = scope.partition("/")
    if not sep or not fleet:
        raise usage("cct transcripts purge: --fleet <org>/<fleet> (e.g. --fleet Demo/x)")
    org = orgs.resolve_org(cfg, org_raw)
    if org is None:
        raise usage(f"cct transcripts purge: no such org {org_raw!r} (cct org ls)")
    if orgs.org_of_fleet(cfg, fleet) != org:
        raise usage(f"cct transcripts purge: fleet {fleet!r} is not in org {org} (cct org show)")
    if apply:  # before anything is planned or read
        _gate_apply(cfg, org, fleet)
    if not backupflag.is_off_fleet(cfg, fleet):
        raise CctError(
            f"cct transcripts purge: refused: backup is ON for {org}/{fleet}; turn it off first "
            f"(cct org set-backup {org} --fleet {fleet} off)",
            EXIT_BLOCKED,
        )
    if privacy.is_inferred(cfg, fleet):  # enough to hide its text, too little to delete on
        raise CctError(
            f"cct transcripts purge: refused: {org}/{fleet} counts as private, but the settings"
            f" store does not say so; set it again first (cct org set-private {org} --fleet"
            f" {fleet} on|off)",
            EXIT_BLOCKED,
        )
    if backupflag.is_damaged(cfg, fleet):  # off, but a damaged row never licenses a delete
        raise CctError(
            f"cct transcripts purge: refused: the backup row of {org}/{fleet} is damaged; set it "
            f"again first (cct org set-backup {org} --fleet {fleet} on|off)",
            EXIT_BLOCKED,
        )
    return org, fleet


def _all_paths(plan: Plan) -> list[tuple[str, int]]:
    return [*((src.show(rel), size) for src, rel, size in plan.copies), *plan.paths]


def _print(plan: Plan, *, apply: bool) -> None:
    verb = "removed" if apply else "would remove"
    paths = _all_paths(plan)
    for path, size in paths:
        print(f"{verb} {path} ({size} bytes)")
    print(
        f"{verb} DB: {len(plan.rows)} transcripts row(s); {len(plan.tombstone)} op(s) emptied, "
        f"{len(plan.strip)} op(s) lose their previous-version record"
    )
    for note in plan.notes:
        print(f"note: {note}")
    for line in plan.left:
        print(f"left: {line}")
    total = sum(size for _, size in paths)
    done = f"NOT fully purged ({len(plan.left)} thing(s) left)" if plan.left else "purged"
    print(
        f"{done if apply else 'dry run'}: {plan.fleet}: {len(paths)} path(s), "
        f"{total} bytes" + ("" if apply else f"; nothing changed ({transcriptstore.APPLY_OFF})")
    )


def _rewrite_db(cfg: Config, off: Mine) -> Plan:
    """Delete the off rows and empty their ops, inside the Litestream pause; then VACUUM."""
    transcriptstore.refuse_delete()
    p = db.primary_path(cfg)
    if not os.path.isfile(p):
        raise failed(f"cct transcripts purge: no primary at {p}")
    with db._litestream_paused(cfg, "transcripts purge"):  # noqa: SLF001 -- the one pause helper
        con = db._connect_rw(p)  # noqa: SLF001 -- the one writable open
        try:
            con.row_factory = None
            con.execute("BEGIN IMMEDIATE")
            try:
                plan, _ = _db_plan(con, off)
                con.executemany("DELETE FROM transcripts WHERE seq = ?", [(s,) for s in plan.rows])
                con.executemany(
                    "UPDATE ops SET args = ? WHERE seq = ?",
                    [(json.dumps(PURGED), s) for s in plan.tombstone],
                )
                for seq in plan.strip:
                    args = json.loads(
                        con.execute("SELECT args FROM ops WHERE seq = ?", (seq,)).fetchone()[0]
                    )
                    args.pop("prev", None)
                    args.pop("prev_seq", None)
                    con.execute(
                        "UPDATE ops SET args = ? WHERE seq = ?",
                        (json.dumps(args, sort_keys=True), seq),
                    )
                if plan.rows or plan.tombstone or plan.strip:
                    con.execute(
                        "INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
                        (db.EPOCH_KEY, str(db._now(cfg))),  # noqa: SLF001
                    )
                con.execute("COMMIT")
            except BaseException:
                con.execute("ROLLBACK")
                raise
            con.execute("VACUUM")  # the freed pages must not keep the old rows
        finally:
            con.close()
    return plan


def _remove(path: str) -> None:
    transcriptstore.refuse_delete()
    if os.path.isdir(path) and not os.path.islink(path):
        shutil.rmtree(path)
    else:
        os.remove(path)


def _remove_copies(plan: Plan, reach: Reach) -> None:
    """Remove the listed copies, then ask again: only what is seen to be gone counts as gone."""
    transcriptstore.refuse_delete()
    for src, rel, _ in plan.copies:
        reach.remove(src, rel)
    still: set[tuple[Source, str]] = set()
    for src in dict.fromkeys(s for s, _, _ in plan.copies):
        copies, why = reach.copies(src)
        still |= {(src, rel) for _, rel, _ in plan.copies} if why else {(src, r) for r, _ in copies}
        if why or copies:
            plan.left.append(f"{src.show()} and its older generations: {why or 'not removed'}")
        else:
            plan.gone.add(src)
    plan.copies = [c for c in plan.copies if (c[0], c[1]) not in still]


def apply(cfg: Config, plan: Plan, reach: Reach, whose: backupflag.Whose, fleet: str) -> Plan:
    """Remove what `plan` lists, copies first, and the pointers to the copies that are gone."""
    transcriptstore.refuse_delete()
    if dbq.pending(cfg, transcriptbackup.STORE):
        raise failed(
            "cct transcripts purge: transcript index writes are still queued; "
            "run `cct db drain transcripts` first (a queued write would bring a row back)"
        )
    _remove_copies(plan, reach)
    kept = {path for path, at in plan.checkpoints if not at <= plan.gone}
    plan.paths = [(p, n) for p, n in plan.paths if p not in kept]
    for path, size in list(plan.paths):
        if path not in plan.clones:
            _remove(path)
        elif why := _remove_clone(cfg, path, whose.ids, fleet):
            plan.paths.remove((path, size))
            plan.left.append(f"{path}: {why}")
    wanted = len(plan.rows)
    if db.is_primary(cfg):
        done = _rewrite_db(cfg, Mine(cfg, whose, fleet, plan.gone))
        plan.rows, plan.tombstone, plan.strip = done.rows, done.tombstone, done.strip
        if len(plan.rows) < wanted:
            plan.left.append(f"{wanted - len(plan.rows)} index row(s) of the copies above")
    else:
        plan.rows, plan.tombstone, plan.strip = [], [], []
    if kept:
        plan.left.append(f"{len(kept)} checkpoint(s) of the copies above")
    append_jsonl(
        os.path.join(cfg.cct_dir, AUDIT),
        {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "scope": plan.fleet,
            "verb": "purge",
            "paths": [{"path": p, "bytes": n} for p, n in _all_paths(plan)],
            "rows": len(plan.rows),
            "ops_emptied": len(plan.tombstone),
            "ops_stripped": len(plan.strip),
            "left": plan.left,
        },
    )
    return plan


@contextlib.contextmanager
def _backup_lock(cfg: Config, what: str = "purge") -> Iterator[None]:
    """No backup of this host runs between the plan and the last removal."""
    privdirs.makedirs(cfg.db_queue_dir, 0o700)
    with open(os.path.join(cfg.db_queue_dir, ".transcripts.lock"), "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise failed(f"cct transcripts {what}: a backup is running on this host") from None
        yield


def command(cfg: Config, argv: list[str]) -> int:
    """`purge --fleet <org>/<fleet>`: a free dry run; `--apply` is switched off."""
    args = list(argv)
    do = "--apply" in args
    if do:
        _switched_off(cfg, args)
        args.remove("--apply")
    if len(args) != 2 or args[0] != "--fleet":
        raise usage(
            "cct transcripts purge: --fleet <org>/<fleet> (a dry run; --apply is switched off)"
        )
    org, fleet = _resolve(cfg, args[1], apply=do)
    with _backup_lock(cfg) if do else contextlib.nullcontext(), Reach(cfg) as reach:
        whose = _whose(cfg, fleet)
        plan = plan_for(cfg, org, fleet, reach, whose)
        if do:
            plan = apply(cfg, plan, reach, whose, fleet)
    _print(plan, apply=do)
    return EXIT_FAILED if do and plan.left else EXIT_OK
