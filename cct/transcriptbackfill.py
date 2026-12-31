"""`cct transcripts backfill-tags [--apply]`: tag this host's index rows from before the fleet tags.

While any fleet is private, agents do not see a row without a tag (`cct/backupflag.py`). This gives
a row its tag on PROOF, never on today's mapping. The proof is this host's identity journal: every
agent that ever held the row's session
  * has its whole life in the journal: its first event is a fresh spawn (not a resume, a branch,
    a migration or an archive restore) and no event since is missing, and
  * never left this journal: not moved to another host, and nothing after an archive, and
  * began the session itself: a fresh spawn with that id, or codex's first id after one. A session
    it took over (`--id`, adopt) is no proof, and neither is the file a conversation rolled into:
    the journal cannot tell that from a take-over, and
  * was never in a fleet that was ever private (the settings, the `set-private` rows of the
    isolation audit, the private-transcripts ledger), by any record here or in the DB, and
  * always had a fleet that is in an org today, never one whose name was given up.
Every other row stays as it is, and the run prints how many and why: no session uuid of an agent
(a child or rolled session known by its folder only), an opencode file of a whole cell home, an
owner name that is another agent's. The rows tagged `fleet:?` are looked at like untagged ones.

It makes nothing deletable: each tag it writes also says `fleet:` (sessions of no known fleet), so
no purge ever takes the row for one fleet's alone. It changes the `owner` value only, as a normal
index write of the row's own host, so the op history keeps the old value; no copy is read, moved
or removed. Run it on every source host: only that host has the journal. On the DB primary it runs
inside the Litestream pause (`cct db paused`). A second run finds nothing to do, and
`transcripts-backfill.jsonl` (in the cct dir) holds every change, before and after.
"""

from __future__ import annotations

import collections
import contextlib
import json
import os
import time
from typing import TYPE_CHECKING, Any

from . import backupflag, db, dbq, journal, mapping, orgs, privacy, settings, transcriptbackup
from . import transcriptpurge as purge
from .errors import EXIT_OK, failed, usage
from .jsonio import append_jsonl, read_json, write_json_atomic

if TYPE_CHECKING:
    from collections.abc import Iterator

    from .config import Config

__all__ = ["LOG", "command"]

LOG = "transcripts-backfill.jsonl"
WHAT = "transcripts backfill-tags"


def _lines(path: str) -> Iterator[dict[str, Any] | None]:
    """Every line of a JSONL file; None for one that cannot be read."""
    return (journal.parse_line(raw) for raw in journal.physical_lines(path))


class Lives:
    """What the records say about each agent (by cct_uuid): its sessions, names and fleets."""

    def __init__(self, cfg: Config) -> None:
        """Read this host's journal, and every other record as evidence AGAINST a tag."""
        self.cfg = cfg
        self.names: dict[str, set[str]] = collections.defaultdict(set)
        self.fleets: dict[str, set[str]] = collections.defaultdict(set)
        self.holders: dict[str, set[str]] = collections.defaultdict(set)  # session -> agents
        self.born: dict[str, int] = {}  # agent -> seq of its fresh spawn
        self.began: set[tuple[str, str]] = set()  # (agent, a session it began itself)
        self.away: set[str] = set()  # agents with a part of their life outside this journal
        self.last: dict[str, dict[str, Any]] = {}  # agent -> its newest journalled record
        self.hole = 0  # the journal is whole from this seq on
        self._journal()
        self._others()
        self.ids = backupflag.Ids(cfg)
        self.private = self._private()
        self.ledger = {i for _, i, _ in backupflag._ledger(cfg)}  # noqa: SLF001

    def _agent(self, cid: str, rec: dict[str, Any]) -> None:
        audits = [rec.get("archive"), *(rec.get("archive_history") or [])]
        if any(isinstance(a, dict) and a.get("moved_to") for a in audits):
            self.away.add(cid)
        self.names[cid] |= {str(rec[k]) for k in ("name", "new", "former_name") if rec.get(k)}
        rolled = [h.get("uuid") for h in rec.get("history") or [] if isinstance(h, dict)]
        for session in (rec.get("uuid"), rec.get("engine_uuid"), *rolled):
            if session:
                self.holders[str(session)].add(cid)
        if rec.get("fleet"):
            self.fleets[cid].add(str(rec["fleet"]))

    def _journal(self) -> None:
        cfg, at = self.cfg, 0
        paths = [
            journal.segment_path(cfg, int(seal["segment"]), archived=old)
            for seal in journal.read_seals(cfg)
            for old in (True, False)
        ]
        for path in [*paths, journal.journal_path(cfg)]:  # a missing segment shows as a hole
            for event in _lines(path):
                seq = int((event or {}).get("seq") or 0)
                if event is None or seq != at + 1:
                    self.hole = max(seq, at + 1)
                at = max(seq, at)
                rec = (event or {}).get("post_image")
                if event is None or not isinstance(rec, dict):
                    continue
                cid = str(event.get("cct_uuid"))
                self._begin(cid, str(event.get("op")), rec, seq)
                self.last[cid] = rec
                self._agent(cid, rec)
                self.fleets[cid].add(str(rec.get("fleet") or ""))

    def _begin(self, cid: str, op: str, rec: dict[str, Any], seq: int) -> None:
        """Note what this event proves: a birth, a session begun, or a life elsewhere."""
        prev, session = self.last.get(cid), str(rec.get("engine_uuid") or "")
        old = [rec.get(k) for k in ("history", "forked_from", "is_branch")]
        fresh = op == "spawn" and rec.get("resume_status") == "none" and not any(old)
        if prev is None and fresh:
            self.born[cid] = seq
        if mapping.is_archived(prev):
            self.away.add(cid)  # it lived on after an archive: nobody knows where in between
        # codex names its session itself, some time after the fresh spawn
        caught = (
            prev is not None
            and op != "spawn"
            and rec.get("engine") == "codex"
            and not prev.get("engine_uuid")
            and prev.get("resume_status") == "none"
        )
        # a `--new` can keep the old id in the record: only an id it never held is a new session
        if (fresh or caught) and cid not in self.holders.get(session, ()):
            self.began.add((cid, session))

    def _others(self) -> None:
        for name, rec in [
            *backupflag._records(self.cfg),  # noqa: SLF001
            *((str(r["name"]), r) for _, r in backupflag._other_hosts(self.cfg)),  # noqa: SLF001
        ]:
            cid = str(rec.get("cct_uuid") or "mapping " + name)
            self._agent(cid, {**rec, "name": name})
            if cid in self.last and self.last[cid].get("fleet") != rec.get("fleet"):
                self.born.pop(cid, None)  # changed while the journal was off
        with contextlib.closing(db.open_read(self.cfg)) as con:
            ops = [r[0] for r in con.execute("SELECT args FROM ops WHERE store = 'mappings'")]
        ops += [r["args"] for r in db._archived(self.cfg) if r.get("store") == "mappings"]  # noqa: SLF001
        for args in map(json.loads, ops):
            for one in [*(args.get("bodies") or []), args]:
                if one.get("cct_uuid"):
                    self._agent(str(one["cct_uuid"]), {**one, **(args.get("fields") or {})})

    def _private(self) -> set[str]:
        if privacy.undecided(self.cfg):  # a tag says for good that no private text is in there
            raise failed(
                f"cct {WHAT}: refused: the settings store is missing or cannot be read, so nobody"
                " can say which fleets are private: restore it first"
            )
        out = {i.partition("@")[0] for i in self.ids.private} | privacy.private_fleets(self.cfg)
        for row in settings.rows(self.cfg):  # an `off` row was an `on` row once
            if row["scope_kind"] == "fleet" and row["key"] == privacy.SETTING_KEY:
                out.add(str(row["scope"]))
        for event in _lines(os.path.join(self.cfg.cct_dir, "isolation-audit.jsonl")):
            if event is None:
                raise failed(f"cct {WHAT}: refused: isolation-audit.jsonl has an unreadable line")
            if event.get("verb") == "set-private":
                out.add(str(event.get("scope")).rpartition("/")[2])
        return out

    def _doubt(self, cid: str) -> str:
        """Why agent `cid` proves nothing ('' = its whole life is known, and never private)."""
        fleets, born = self.fleets[cid], self.born.get(cid)
        doubts = {
            "an agent that was in a private fleet": fleets & self.private,
            "an agent that was moved to another host or restored from the archive": cid
            in self.away,
            "an agent without a journal from its start": born is None,
            "an agent older than a hole in the journal": (born or 0) < self.hole,
            "an agent that was in no fleet for a time": "" in fleets,
            "a fleet name used twice": any(len(self.ids.every(f)) > 1 for f in fleets),
            "a fleet that is in no org today": any(
                not orgs.org_of_fleet(self.cfg, f) for f in fleets
            ),
        }
        return next((why for why, true in doubts.items() if true), "")

    def prove(self, sessions: list[str]) -> tuple[set[str], str]:
        """(every agent behind `sessions`, '') or (what is known, why there is no proof)."""
        if not all(self.holders.get(s) for s in sessions):
            return set(), "no agent's session"
        cids = {c for s in sessions for c in self.holders[s]}
        doubts = sorted(filter(None, map(self._doubt, cids)))
        if self.ledger & set(sessions):
            doubts.append("a session known as private")
        if any((c, s) not in self.began for s in sessions for c in self.holders[s]):
            doubts.append("a session its agent did not begin (taken over, or rolled)")
        return cids, doubts[0] if doubts else ""


def _tags(lives: Lives, rec: dict[str, Any], owners: list[str]) -> tuple[set[str], str]:
    """(the ids to tag `rec` with, '') or (nothing, why it stays); `owners`: all it was given."""
    names = {n for o in owners for n in backupflag.owner_parts(o)[0]}
    had = {t for o in owners for t in backupflag.owner_parts(o)[1]}
    if rec["engine"] == "opencode" and backupflag._HOME.search(rec["local_path"]):  # noqa: SLF001
        return set(), "a whole cell home"
    sessions = backupflag._ids(rec["engine"], rec["local_path"])  # noqa: SLF001
    cids, why = lives.prove(sessions)
    if why:
        return set(), why
    if names - {n for c in cids for n in lives.names[c]}:
        return set(), "the owner names another agent"
    if {t.partition("@")[0] for t in had} & lives.private:
        return set(), "tagged with a private fleet"
    fleets = {f for c in cids for f in lives.fleets[c]}
    # "" = also sessions of no known fleet: agents may read it, and no purge ever owns it
    return {"", *(lives.ids.now(f) for f in fleets), *(had - {backupflag.UNKNOWN})}, ""


def _retag(owner: str, tags: set[str]) -> str:
    names = backupflag.owner_parts(owner)[0]
    return ",".join([*names, *(backupflag.FLEET_TAG + t for t in sorted(tags))])


def _plan(cfg: Config) -> tuple[list[tuple[dict[str, Any], str]], dict[str, int]]:
    """([(this host's record, its new owner)], {why: rows that stay as they are})."""
    lives = Lives(cfg)
    plan: list[tuple[dict[str, Any], str]] = []
    left: collections.Counter[str] = collections.Counter()
    for rec in transcriptbackup.records(cfg):
        had = backupflag.owner_parts(rec["owner"])[1]
        if rec["host"] != cfg.host_label or (had and backupflag.UNKNOWN not in had):
            continue
        state = read_json(transcriptbackup._checkpoint(cfg, rec), {})  # noqa: SLF001
        started = (state.get("source") or rec)["owner"]  # whose file its last transfer began as
        tags, why = _tags(lives, rec, [rec["owner"], started])
        # the write replaces the whole row, so it must be the version this host wrote last
        if not why and state.get("record") != rec:
            why = "not the version this host wrote last (cct db pull, or run a backup)"
        if why:
            left[why] += 1
        else:
            plan.append((rec, _retag(rec["owner"], tags)))
    return plan, dict(left)


def _settle(cfg: Config, rec: dict[str, Any], owner: str) -> None:
    """Tag the `source` in the backup's state too, or the next backup would doubt the row again."""
    path = transcriptbackup._checkpoint(cfg, rec)  # noqa: SLF001
    state = read_json(path, {})
    if state.get("source"):
        tags = set(backupflag.owner_parts(owner)[1])
        state["source"]["owner"] = _retag(state["source"]["owner"], tags)
        write_json_atomic(path, state)


def _apply(cfg: Config) -> tuple[list[tuple[dict[str, Any], str]], dict[str, int]]:
    log = os.path.join(cfg.cct_dir, LOG)
    run = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S")}
    paused = (
        db._litestream_paused(cfg, WHAT)  # noqa: SLF001 -- the one pause helper
        if db.is_primary(cfg)
        else contextlib.nullcontext()
    )
    with purge._backup_lock(cfg, "backfill-tags"):  # noqa: SLF001 -- no backup writes meanwhile
        if dbq.pending(cfg, transcriptbackup.STORE):
            raise failed(f"cct {WHAT}: index writes are still queued; run `cct db drain` first")
        plan, left = _plan(cfg)
        with paused:
            for at in range(0, len(plan), 256):
                part = plan[at : at + 256]
                for rec, owner in part:
                    file = [rec["host"], rec["engine"], rec["local_path"]]
                    append_jsonl(log, {**run, "file": file, "before": rec["owner"], "after": owner})
                transcriptbackup._publish(  # noqa: SLF001 -- the one writer of index rows
                    cfg, [{**rec, "owner": owner} for rec, owner in part]
                )
                for rec, owner in part:
                    _settle(cfg, rec, owner)
            if plan:
                dbq.drain(cfg, transcriptbackup.STORE)
    append_jsonl(log, {**run, "result": "done", "tagged": len(plan), "left": left})
    return plan, left


def command(cfg: Config, args: list[str]) -> int:
    """`backfill-tags [--apply]` for this host's rows (a dry run unless --apply)."""
    if args not in ([], ["--apply"]):
        raise usage(f"cct {WHAT}: [--apply]")
    plan, left = _apply(cfg) if args else _plan(cfg)
    verb = "tagged" if args else "would tag"
    for rec, owner in plan:
        print(f"{verb} {rec['local_path']}: {rec['owner'] or '(no owner)'} -> {owner}")
    for why, count in sorted(left.items()):
        print(f"left as it is: {count} row(s): {why}")
    print(
        f"{verb} {len(plan)} row(s) of host {cfg.host_label}, {sum(left.values())} left"
        + ("" if args else "; dry run, nothing changed (add --apply)")
    )
    waiting = len(dbq.pending(cfg, transcriptbackup.STORE)) if args else 0
    if waiting:
        print(f"{waiting} index write(s) still queued: the primary gets them at the next drain")
    return EXIT_OK
