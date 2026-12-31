"""Read-only engine discovery, append-aware backups and the class-B transcript index."""

from __future__ import annotations

import bisect
import contextlib
import fcntl
import glob
import hashlib
import json
import math
import os
import re
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from typing import TYPE_CHECKING, Any

from . import (
    backupflag,
    beneath,
    db,
    dbq,
    isolation,
    mapping,
    privacy,
    privdirs,
    transcripts,
    transcriptstore,
)
from .errors import CctError, failed, usage
from .jsonio import read_json, write_json_atomic

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from typing import IO

    from .config import Config

STORE = "transcripts"
_STRINGS = (
    "host",
    "engine",
    "engine_uuid",
    "owner",
    "local_path",
    "sha256",
    "backup_path",
    "state",
)
_NUMBERS = ("size", "mtime", "synced_size", "last_synced")
# An unchanged file (same size/mtime as the last sync) is not probed on the destination every run:
# the probe is one ssh round trip per file (51k files = ~11 MB/run of pure protocol). The
# destination copy is re-verified every VERIFY_EVERY_S instead (0 = every run).
VERIFY_EVERY_S = 6 * 3600.0
# One cell's opencode.db snapshot may take this long, plus its bytes on disk at this slow rate
SNAPSHOT_S = 60.0
SNAPSHOT_BPS = 5e6
# the box can allocate blocks at once, so the limit above needs a top; all cells of one run share
# SNAPSHOT_RUN_S, well under the unit's TimeoutStartSec (14 min): files are copied only afterwards
SNAPSHOT_MAX_S = 300.0
SNAPSHOT_RUN_S = 480.0
NOT_COVERED = (
    "not backed up: opencode run directly on the host, vibe, claude side files "
    "(tool-results, subagent meta); see docs/TRANSCRIPTS.md"
)
_UUID = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")


def apply_set(con: sqlite3.Connection, op: dict[str, Any]) -> str:
    """Only the source host writes a key. Primary clock/audit order cannot reorder hosts."""
    rec = op["args"].get("record")
    if not isinstance(rec, dict) or set(rec) != {"v", *_STRINGS, *_NUMBERS}:
        raise db.RefusedError("transcript index record has invalid fields")
    if (
        type(rec["v"]) is not int
        or rec["v"] != 1
        or any(not isinstance(rec[k], str) for k in _STRINGS)
        or any(
            type(rec[k]) not in (int, float) or not math.isfinite(rec[k]) or rec[k] < 0
            for k in _NUMBERS
        )
        or any(type(rec[k]) is not int for k in ("size", "synced_size"))
        or rec["host"] != op["host"]
        or rec["engine"] not in ("claude", "codex", "opencode")
        or rec["state"] not in ("present", "missing")
        or not os.path.isabs(rec["local_path"])
        or not re.fullmatch(r"[0-9a-f]{64}", rec["sha256"])
        or not rec["backup_path"]
        or not rec["engine_uuid"]
    ):
        raise db.RefusedError("invalid transcript index value or writer host")
    seq = con.execute("SELECT seq FROM ops WHERE op_id = ?", (op["op_id"],)).fetchone()[0]
    prev = con.execute(
        "SELECT t.seq, t.body, o.args FROM transcripts t JOIN ops o ON o.seq = t.seq "
        "WHERE t.host = ? AND t.engine = ? AND t.local_path = ?",
        (rec["host"], rec["engine"], rec["local_path"]),
    ).fetchone()
    con.execute(
        "INSERT INTO transcripts(host, engine, local_path, engine_uuid, owner, body, seq) "
        "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(host, engine, local_path) DO UPDATE SET "
        "engine_uuid=excluded.engine_uuid, owner=excluded.owner, body=excluded.body, "
        "seq=excluded.seq",
        (
            *(rec[k] for k in ("host", "engine", "local_path", "engine_uuid", "owner")),
            json.dumps(rec),
            seq,
        ),
    )
    # the row is the one copy of the current record. The record it REPLACES moves into this op
    # (unless the replaced op still holds it in full: ops written before this change), so every
    # version is kept exactly once and nothing is ever rewritten.
    ref: dict[str, Any] = {db.REF_KEY: "transcripts"}
    if prev is not None and db.REF_KEY in json.loads(prev[2]):
        ref |= {"prev_seq": prev[0], "prev": json.loads(prev[1])}
    db.compact_args(con, seq, ref)
    return db.APPLIED


def records(cfg: Config, query: str = "") -> list[dict[str, Any]]:
    """Read index rows from the local primary or replica."""
    with contextlib.closing(db.open_read(cfg)) as con:
        if con.execute("PRAGMA user_version").fetchone()[0] < 4:
            raise failed(
                "cct transcripts: index requires schema 4; migrate the primary and db pull"
            )
        rows = (
            con.execute(
                "SELECT body FROM transcripts WHERE engine_uuid = ? OR owner = ? "
                "OR ',' || owner || ',' LIKE ? ESCAPE '\\' ORDER BY host, engine, local_path",
                (query, query, "%," + re.sub(r"([\\%_])", r"\\\1", query) + ",%"),
            )
            if query
            else con.execute("SELECT body FROM transcripts ORDER BY host, engine, local_path")
        )
        return [json.loads(row[0]) for row in rows]


# A contained agent's engine state lives in its ORG USER's home, on the host: the container's
# /state is `$HOME/state` of cct-org-<org> (cct-enter bind-mounts it as HOME). We read it
# through an r-x ACL; nothing here ever writes or deletes there.
ORG_STATE_GLOB = "/home/cct-org-*/state"
# opencode keeps the full text of a large tool result ONLY here (the session holds a cut version)
# and deletes files older than 7 days, hard-coded (1.19.6 `Truncate.cleanup`): copy every run
_TOOL_OUTPUT = "tool-output"
_ORG_ROOTS = (
    ("opencode", ".local/state/opencode"),  # prompt history (jsonl)
    ("opencode", ".local/share/opencode/" + _TOOL_OUTPUT),
    ("claude", ".claude*/projects"),  # the image carries claude since #726
    ("codex", ".codex/sessions"),  # ... and codex: rollouts, backed up like the host's own
    ("codex", ".codex/archived_sessions"),
)
_OPENCODE_DB = ".local/share/opencode/opencode.db"  # sqlite, WAL: snapshotted, never cp'd


def org_states(cfg: Config) -> list[str]:
    """Readable per-org state dirs of contained agents on this host (never raises).

    CCT_ORG_STATE_GLOB overrides the location; a test run never looks at the real /home.
    """
    pattern = cfg.env.get("CCT_ORG_STATE_GLOB") or ("" if cfg.test_mode else ORG_STATE_GLOB)
    return [
        d
        for d in (sorted(glob.glob(pattern)) if pattern else [])
        if os.path.isdir(d) and os.access(d, os.R_OK | os.X_OK)
    ]


def _org_user(state: str) -> str:
    return os.path.basename(os.path.dirname(state))


def container_agents(cfg: Config) -> dict[str, list[str]]:
    """{org user: the agents of ANY engine whose state lives in that org's container}.

    The user comes from the ONE derivation the runner itself uses (`backupflag._cell_user`): a
    fleet with its own cell lives in that cell's home, never in the org-wide one.
    """
    out: dict[str, list[str]] = {}
    for name, rec in mapping.load_all_listing(cfg).items():
        user = backupflag._cell_user(cfg, rec)  # noqa: SLF001 -- the one derivation
        if user:
            out.setdefault(user, []).append(name)
    return out


def _db_changed(state: str) -> float | None:
    """When an org's opencode.db (or its -wal) last changed; None: no db, or one that is a link."""
    live = os.path.join(state, _OPENCODE_DB)
    if not os.path.lexists(live):
        return None
    names = [n for n in (_OPENCODE_DB, _OPENCODE_DB + "-wal") if os.path.lexists(f"{state}/{n}")]
    try:
        return max(beneath.lstat(state, n).st_mtime for n in names)
    except OSError as e:
        print(f"cct transcripts: {live}: not snapshotted ({e})", file=sys.stderr)
        return None


def _snapshot_limit(state: str) -> float:
    """Seconds one snapshot may take: SNAPSHOT_S, plus the time to copy what is really on disk.

    Blocks, not size: a sparse file the box made "terabytes" long buys it no extra time.
    """
    names = [n for n in (_OPENCODE_DB, _OPENCODE_DB + "-wal") if os.path.lexists(f"{state}/{n}")]
    return SNAPSHOT_S + sum(beneath.lstat(state, n).st_blocks * 512 for n in names) / SNAPSHOT_BPS


def _turn_path(cfg: Config) -> str:
    return os.path.join(cfg.db_queue_dir, "snapshot-turn.json")


def _in_turn(cfg: Config) -> list[str]:
    """The cells, starting behind the last one whose child got its own full limit.

    A cell whose time was cut by the rest of the run's budget, or skipped, has not had its turn:
    it is first in line next run. SNAPSHOT_MAX_S < SNAPSHOT_RUN_S, so the first child of a run
    always gets its full limit and every run moves on.
    """
    states = org_states(cfg)
    k = bisect.bisect_right(states, str(read_json(_turn_path(cfg), {}).get("after") or ""))
    return states[k:] + states[:k]


def _snapshot_argv(state: str, target: str, limit: float) -> list[str]:
    from .lifecycle import cct_bin

    args = ["_cell-snapshot", "--state", state, "--to", target, "--limit", str(math.ceil(limit))]
    # a SYNCHRONOUS child (the run waits for it, time limited): it runs this tree's code, so the
    # same pair as mcp._run_cct, not the detached helpers' stable link (test_helperpath hp_05)
    return [sys.executable, cct_bin(), *args]


def _snapshot_child(cfg: Config, state: str, target: str, deadline: float) -> str:
    """Snapshot one cell's db in a child process: '' when `target` is good, else what went wrong.

    sqlite opens files by name, and the box owns that folder: a fifo swapped in at the right
    instant blocks the open for ever. Only the child hangs then. `run` kills exactly that child
    at the limit and reaps it, and the backup goes on with the next cell. `deadline` is when the
    run's time for all snapshots ends (time.monotonic).
    """
    left = deadline - time.monotonic()
    if left <= 0:
        return f"this run's {SNAPSHOT_RUN_S:.0f} s for all snapshots are used up"
    try:
        own = min(_snapshot_limit(state), SNAPSHOT_MAX_S)
        limit = min(own, left)
        if limit == own:  # a cut turn does not count; written first: this run may be killed
            write_json_atomic(_turn_path(cfg), {"after": state})
        got = subprocess.run(
            _snapshot_argv(state, target, limit),
            env=cfg.child_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            timeout=limit,
            check=False,
        )
        return str(json.loads(got.stdout)["problem"])
    except subprocess.TimeoutExpired as e:
        return f"no answer in {e.timeout:.0f} s, its process was stopped"
    except OSError as e:
        return str(e)
    except ValueError:
        return f"its process failed, rc {got.returncode}"


def cell_snapshot(argv: list[str]) -> int:
    """`cct _cell-snapshot --state <dir> --to <file> --limit <s>`: the child of one snapshot.

    It prints {"problem": ""}. It ends itself 5 s
    after the limit: a backup that was killed alone leaves nobody to do it.
    """
    if (
        len(argv) != 6
        or argv[::2] != ["--state", "--to", "--limit"]
        or not all(map(os.path.isabs, argv[1:4:2]))
        or not re.fullmatch(r"[1-9][0-9]{0,5}", argv[5])
    ):
        raise usage(
            "cct _cell-snapshot: --state <absolute dir> --to <absolute file> --limit <s> required"
        )
    # SIGALRM's default action ends the process even inside a blocked open
    handler = signal.signal(signal.SIGALRM, signal.SIG_DFL)
    timer = signal.setitimer(signal.ITIMER_REAL, int(argv[5]) + 5)
    problem = ""
    try:
        # db.py's own WAL-safe `.backup` (the one place cct opens sqlite writable); the source
        # connection writes neither the live org db nor a file beside it, and follows no link
        with beneath.snapshot_source(argv[1], _OPENCODE_DB) as src:
            if [tuple(r) for r in db.backup_copy(src, argv[3])] != [("ok",)]:
                problem = "the snapshot failed its integrity check"
    except (sqlite3.Error, OSError) as e:
        problem = str(e) or type(e).__name__
    finally:  # for a caller in this process
        signal.setitimer(signal.ITIMER_REAL, *timer)
        signal.signal(signal.SIGALRM, handler)
    print(json.dumps({"problem": problem}))
    return 0


def snapshot_db(cfg: Config, state: str, *, take: bool = True, deadline: float = math.inf) -> str:
    """The path to read an org's opencode.db from: a consistent `.backup` snapshot of it.

    The live db is WAL: copying the file alone loses the committed pages still in the -wal.
    The snapshot is made with sqlite's own backup API from a READ-ONLY connection (the source
    is never written), into cct's own queue dir, and only when the db or its wal is newer than
    the last snapshot. '' when there is nothing to read (no db, unreadable, sqlite refused).
    """
    live = os.path.join(state, _OPENCODE_DB)
    newest = _db_changed(state)
    if newest is None:
        return ""
    if not take:
        return live
    snap = os.path.join(cfg.db_queue_dir, "transcript-snap", _org_user(state), "opencode.db")
    # `.sending`: a run died mid-transfer. Finish THAT copy, or a big db never completes
    if os.path.exists(snap) and (
        os.path.exists(snap + ".sending") or os.stat(snap).st_mtime >= newest
    ):
        return snap
    privdirs.makedirs(os.path.dirname(snap), 0o700)
    tmp = snap + ".tmp"
    # what a stopped child left of our own staging file: sqlite would refuse to write over a WAL
    # one with another page size, or a broken one, on every later run
    for suffix in ("", "-wal", "-shm", "-journal"):
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp + suffix)
    problem = _snapshot_child(cfg, state, tmp, deadline)
    if problem:
        print(f"cct transcripts: {live}: not snapshotted ({problem})", file=sys.stderr)
        return ""
    os.utime(tmp, (newest, newest))
    os.replace(tmp, snap)  # our own staging file, never the source
    return snap


# where each engine keeps its transcripts under an org state dir (globs), for `find <name>`
_FIND_RELS = {
    "opencode": (
        _OPENCODE_DB,
        ".local/state/opencode",
        ".local/share/opencode/" + _TOOL_OUTPUT,
    ),
    "claude": (".claude*/projects",),
    "codex": (".codex/sessions", ".codex/archived_sessions"),
}


def contained_paths(cfg: Config, name: str) -> list[dict[str, Any]]:
    """Where a contained agent's transcripts live on THIS host right now (for `find <name>`)."""
    agents = container_agents(cfg)
    # a contained agent without a readable mapping is taken for opencode, the engine the
    # container first carried (its paths are the same two that `find` always returned)
    engine = str((mapping.load_listing(cfg, name) or {}).get("engine") or "opencode")
    return [
        {
            "host": cfg.host_label,
            "engine": engine,
            "owner": name,
            "local_path": path,
            "state": "live",
            "shared_with": [
                n for n in agents[_org_user(state)] if n != name and not privacy.is_private(cfg, n)
            ],
        }
        for state in org_states(cfg)
        if name in agents.get(_org_user(state), [])
        for rel in _FIND_RELS.get(engine, ())
        for path in sorted(glob.glob(os.path.join(state, rel)))
        if beneath.real(state, path)
    ]


def _owners(cfg: Config) -> dict[tuple[str, str], list[str]]:
    """{(engine, session uuid): every agent that names it} over every live and archived mapping.

    While a fleet is backup-off this also follows each conversation into the files it rolled
    into: a live agent's mapping does not hold those uuids until its next repoint.
    """
    memo: transcripts.Memo = {} if backupflag.off_fleets(cfg) else None
    owners: dict[tuple[str, str], list[str]] = {}
    for name in sorted(set(mapping.all_names(cfg)) | set(mapping.archived_names(cfg))):
        rec = mapping.load_listing(cfg, name) or mapping.load_archived(cfg, name) or {}
        engine = str(rec.get("engine") or "claude")
        uuids = [str(rec.get("uuid") or "")]
        uuids += [str(h.get("uuid") or "") for h in rec.get("history") or [] if isinstance(h, dict)]
        if memo is not None and engine == "claude":
            uuids += transcripts.chain_of(cfg, rec, memo=memo)
        for one in dict.fromkeys(u for u in uuids if u):
            owners.setdefault((engine, one), []).append(name)
    return owners


def _host_tool_outputs(cfg: Config) -> dict[str, str]:
    """{tool-output folder of this host's own opencode: its agent, '' for the shared one}."""
    each = glob.glob(os.path.join(cfg.cct_dir, "opencode-xdg", "*", "opencode", _TOOL_OUTPUT))
    out = {p: os.path.basename(os.path.dirname(os.path.dirname(p))) for p in each}
    return {**out, os.path.join(cfg.opencode_dir, _TOOL_OUTPUT): ""}


def _tool_output_off(cfg: Config, off: backupflag.Exclusion, name: str) -> bool:
    """True when a host tool-output folder may hold a backup-off agent's text now.

    The files name no session, so only the folder says whose they are. One agent's own folder is
    off when that agent is, when an off agent had the name before (`<name>-archived-<time>`), or
    when nobody has it any more while some fleet is off. The shared one is left out whole while
    any off agent is mapped outside a cell, whatever engine it runs today: it may have switched.
    """
    if name:
        before = name + "-archived-"
        if any(n == name or n.startswith(before) for n in off.agents):
            return True
        known = {*mapping.all_names(cfg), *mapping.archived_names(cfg)}
        return name not in known and bool(backupflag.off_fleets(cfg))
    recs = [mapping.load_listing(cfg, n) or mapping.load_archived(cfg, n) or {} for n in off.agents]
    return any(not backupflag._cell_user(cfg, r) for r in recs)  # noqa: SLF001


def _tool_writers(
    cfg: Config, off: backupflag.Exclusion, tools: dict[str, str], root: str
) -> tuple[list[str], frozenset[str]]:
    """(the agents, more fleets) with a claim to a host tool-output folder; none for another root.

    An agent's own folder: that agent and the archived ones that had its name. The shared one:
    every agent of a private fleet outside a cell (its backup is on, or the folder is skipped),
    and "" always: any agent may have written a file there, so it is never one fleet's alone.
    """
    if root not in tools:
        return [], frozenset()
    fleets = {n: f for (host, n), f in off.whose.agents.items() if host == cfg.host_label}
    if name := tools[root]:
        return [name, *(n for n in fleets if n.startswith(name + "-archived-"))], frozenset()
    recs = {n: mapping.load_listing(cfg, n) or mapping.load_archived(cfg, n) or {} for n in fleets}
    outside = [n for n, r in recs.items() if not backupflag._cell_user(cfg, r)]  # noqa: SLF001
    # the other fleets' tags too: one may turn private LATER, or be private in settings that
    # cannot be read now, and nothing else on the copy says whose text it may hold
    more = frozenset({"", *(fleets[n] for n in outside)})
    return [n for n in outside if fleets[n] in off.whose.private], more


def _tool_output_since(
    cfg: Config, off: backupflag.Exclusion, folder: str, tools: dict[str, str], *, save: bool
) -> float | None:
    """Copy only the files of a host tool-output folder written after this time; None: skip it.

    0.0 (everything) for any other folder.

    An off agent's files outlive its mapping by up to 7 days, so a folder that was left out keeps
    a stamp. It moves to NOW on the first run that may copy again: what was written since the last
    skipped run can still be the off agent's. A shared folder without a stamp starts at now too
    while any fleet is off: nobody can tell who wrote what is there.
    """
    if folder not in tools or not os.path.isdir(folder):
        return 0.0
    name = tools[folder]
    path = os.path.join(cfg.db_queue_dir, "tool-output-skipped.json")
    stamps = read_json(path, {})
    row = stamps.get(folder)
    is_off = _tool_output_off(cfg, off, name)
    if not is_off:
        if row and not row["off"]:
            return float(row["at"])
        if not row and (name or not backupflag.off_fleets(cfg)):
            return 0.0
    at = time.time()
    if save:
        write_json_atomic(path, {**stamps, folder: {"at": at, "off": is_off}})
    return None if is_off else at


def shared_skip(cfg: Config, off: backupflag.Exclusion | None = None) -> str:
    """One warning line when this host's shared tool-output folder is left out, else ''.

    opencode still deletes that folder's files after 7 days, so the loss must be visible: every
    backup run prints this, and `cct doctor` shows it.
    """
    shared = os.path.join(cfg.opencode_dir, _TOOL_OUTPUT)
    if not os.path.isdir(shared):  # first: a host without the folder never reads the settings
        return ""
    off = off if off is not None else backupflag.Exclusion(cfg, {})
    if not _tool_output_off(cfg, off, ""):
        return ""
    return f"{cfg.host_label}: {shared} skipped: backup-off agent on this host may share it"


def _warn_shared_skip(cfg: Config, off: backupflag.Exclusion) -> None:
    line = shared_skip(cfg, off)
    if line:
        print(f"cct transcripts: WARNING: {line}", file=sys.stderr)


def _sources(cfg: Config) -> tuple[list[tuple[str, str]], dict[tuple[str, str], list[str]]]:
    roots = [("claude", p) for p in transcripts.account_roots(cfg)]
    for state in org_states(cfg):
        for engine, rel in _ORG_ROOTS:
            roots.extend((engine, p) for p in sorted(glob.glob(os.path.join(state, rel))))
    roots.extend(
        ("codex", os.path.join(cfg.codex_dir, d)) for d in ("sessions", "archived_sessions")
    )
    roots.extend(("opencode", p) for p in _host_tool_outputs(cfg))
    return sorted(set(roots)), _owners(cfg)


def _fleets_of(
    off: backupflag.Exclusion, engine: str, path: str, names: list[str], *, link: bool
) -> frozenset[str]:
    """Whose text `path` may hold. A link's target is never opened, nor is the link remembered."""
    if not link:
        return off.whose.judge(engine, path, names)
    row = {"engine": engine, "owner": ",".join(names), "local_path": path}
    return off.whose.fleets(row, head=False)


def discover(
    cfg: Config,
    *,
    snapshot: bool = False,
    unreadable: list[str] | None = None,
    off: backupflag.Exclusion | None = None,
    links: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Stat only: dry-run never opens a transcript body (including compressed Codex files).

    `snapshot` (a real backup) also takes the consistent copy of each org's opencode.db; the
    record names the LIVE path and carries `read_from`, the file the bytes are read from.
    `unreadable` (a backup) collects `dir: reason` for a tree os.walk cannot read instead of
    raising: the rest is still backed up, and nothing under that dir may be marked missing.
    `off` (default: built here) is the backup-off fleets' files and org homes: they are not
    listed at all, so they are neither read, snapshotted nor indexed.
    No link is followed: a boxed agent writes its own state dir, and a link there can name any
    host file or another fleet's transcript. `links` collects the ones left out. `seen` in a
    record is what `_sync` must find again when it opens the file.
    """
    roots, owners = _sources(cfg)
    off = off if off is not None else backupflag.Exclusion(cfg, owners, heads=snapshot)
    links = [] if links is None else links
    found: dict[str, dict[str, Any]] = {}
    agents = container_agents(cfg)
    tools = _host_tool_outputs(cfg)
    for engine, root in roots:
        home = next((st for st in org_states(cfg) if root.startswith(st + "/")), "")
        since = _tool_output_since(cfg, off, root, tools, save=snapshot)
        if since is None or (off and home and off.user_off(_org_user(home))):
            off.skipped += 1
            continue  # a shared home with a backup-off agent: nothing of it is read
        # an agent's own data dir that is a link is another agent's: its name says nothing
        fixed = home or (cfg.cct_dir if tools.get(root) else "")
        if fixed and not beneath.real(fixed, root):
            links.append(root)
            continue
        # the box cannot replace its state dir; a host root is the operator's own (it may be a
        # link to another disk), so only what is below it is held to "no links"
        top = root if home else os.path.realpath(root)
        who = agents.get(_org_user(home), []) if home and engine == "opencode" else []
        who = [tools[root]] if tools.get(root) else who
        writers, more = _tool_writers(cfg, off, tools, root)
        onerror = _walk_collector(unreadable)
        for path, st in _transcript_files(top, onerror):
            older = since and min(st.st_mtime, st.st_ctime) <= since  # 0.0: copy everything
            if older:
                off.skipped += 1
                continue
            link = stat.S_ISLNK(st.st_mode)
            if not link and not stat.S_ISREG(st.st_mode):
                continue
            stem = os.path.basename(path).removesuffix(".zst").removesuffix(".jsonl")
            match = _UUID.search(stem) if engine == "codex" else None
            engine_uuid = match.group() if match else stem
            known = owners.get((engine, engine_uuid), [])
            fleets = _fleets_of(off, engine, path, known or writers, link=link) | more
            if off.held_back(fleets):
                off.skipped += 1
            elif link:
                links.append(path)
            else:
                found[path] = {
                    "v": 1,
                    "host": cfg.host_label,
                    "engine": engine,
                    "engine_uuid": engine_uuid,
                    "owner": backupflag.tagged(known or who, off.whose.tags(fleets)),
                    "local_path": path,
                    "size": st.st_size,
                    "mtime": st.st_mtime,
                    "synced_size": 0,
                    "sha256": transcriptstore.EMPTY_SHA,
                    "backup_path": "",
                    "last_synced": 0.0,
                    "state": "present",
                    "relative": os.path.join(
                        cfg.host_label,
                        engine,
                        hashlib.sha256(root.encode()).hexdigest()[:16],
                        os.path.relpath(path, top),
                    ),
                    "seen": (home or top, st.st_dev, st.st_ino),
                }
    deadline = time.monotonic() + SNAPSHOT_RUN_S
    for state in _in_turn(cfg):
        fleets = off.whose.home(cfg.host_label, _org_user(state))
        if off and (off.user_off(_org_user(state)) or off.held_back(fleets)):
            continue  # no snapshot is taken either: the copy would hold the private agents' rows
        got = snapshot_db(cfg, state, take=snapshot, deadline=deadline)
        if not got:
            continue
        st = os.lstat(got)
        live = os.path.join(state, _OPENCODE_DB)
        found[live] = {
            "v": 1,
            "host": cfg.host_label,
            "engine": "opencode",
            "engine_uuid": "opencode.db@" + _org_user(state),
            "owner": backupflag.tagged(agents.get(_org_user(state), []), off.whose.tags(fleets)),
            "local_path": live,
            "read_from": got,
            "size": st.st_size,
            "mtime": st.st_mtime,
            "synced_size": 0,
            "sha256": transcriptstore.EMPTY_SHA,
            "backup_path": "",
            "last_synced": 0.0,
            "state": "present",
            "relative": os.path.join(cfg.host_label, "opencode", _org_user(state), "opencode.db"),
        }
    return sorted(found.values(), key=lambda r: r["local_path"])


def _transcript_files(
    top: str, onerror: Callable[[OSError], None]
) -> Iterator[tuple[str, os.stat_result]]:
    """`(path, lstat)` of every transcript-named file below `top`; no link is followed."""
    for parent, _, files in os.walk(top, onerror=onerror):
        for filename in sorted(files):
            if filename.endswith((".jsonl", ".jsonl.zst")) or (
                filename.startswith("tool_") and os.path.basename(top) == _TOOL_OUTPUT
            ):
                path = os.path.join(parent, filename)
                try:
                    st = os.lstat(path)
                except FileNotFoundError:
                    continue  # the engine moved it between readdir and stat; the next scan finds it
                except OSError as e:  # the folder lists but cannot be entered
                    e.filename = parent
                    onerror(e)
                    continue
                yield path, st


def _walk_collector(unreadable: list[str] | None) -> Callable[[OSError], None]:
    if unreadable is None:
        return _walk_error

    def note(error: OSError) -> None:
        if not isinstance(error, FileNotFoundError):  # a vanished dir is not a problem
            unreadable.append(f"{error.filename}: {error.strerror or error}")

    return note


def _walk_error(error: OSError) -> None:
    if not isinstance(error, FileNotFoundError):
        raise error  # unreadable trees must never be misclassified as vanished files


def _checkpoint(cfg: Config, rec: dict[str, Any]) -> str:
    key = json.dumps([rec["host"], rec["engine"], rec["local_path"]])
    return os.path.join(
        cfg.db_queue_dir, "transcript-state", hashlib.sha256(key.encode()).hexdigest() + ".json"
    )


def _location(base: str, relative: str) -> str:
    return base.rstrip("/") + "/" + relative


def _generation(relative: str) -> str:
    return os.path.join(
        os.path.dirname(relative), ".generations", uuid.uuid4().hex, os.path.basename(relative)
    )


# A sqlite file is not append-only, so a changed opencode.db is a whole new generation. Every
# generation is kept (chat archives are never deleted); identical content is stored once.
def _is_db(rec: dict[str, Any]) -> bool:
    return bool(rec["local_path"].endswith("/" + _OPENCODE_DB))


def _sending(cfg: Config, rec: dict[str, Any]) -> str:
    """Marker: this org's snapshot is being sent, keep it until it has arrived whole."""
    user = rec["engine_uuid"].partition("@")[2]
    return os.path.join(cfg.db_queue_dir, "transcript-snap", user, "opencode.db.sending")


def _unmark(marker: str) -> None:
    if marker:
        os.remove(marker)


def _verified_path(cfg: Config) -> str:
    return os.path.join(cfg.db_queue_dir, "transcript-verified.json")


def _verify_due(cfg: Config) -> bool:
    every = float(cfg.env.get("CCT_TRANSCRIPTS_VERIFY_S") or VERIFY_EVERY_S)
    return time.time() - float(read_json(_verified_path(cfg), {}).get("at") or 0) >= every


class _SourceSkipError(Exception):
    """This one source file cannot be backed up now (unreadable, rewritten under the copy).

    A destination/transport failure is NOT one: that still aborts the run (every file would fail).
    """


def _same_owner(old: str, new: str) -> bool:
    """True when `old` needs no new row: equal, or only the fleet tags are new.

    A row from before the tags is not rewritten for them alone: that would read and hash every
    file on the host once. It gets them when its file or its owner changes.
    """
    names, tags = backupflag.owner_parts(old)
    return old == new or (not tags and names == backupflag.owner_parts(new)[0])


def _source_digest(fh: IO[bytes], size: int) -> str:
    """`digest` of the SOURCE file: its failure is about that one file only."""
    try:
        return transcriptstore.digest(fh, size)
    except (transcriptstore.ShortReadError, OSError) as e:
        raise _SourceSkipError(str(e)) from e


def _open_source(read_from: str, seen: tuple[str, int, int] | None) -> IO[bytes]:
    """Open a source file; one an agent can write (`seen`) only if it is still what was listed."""
    try:
        if seen:
            anchor, dev, ino = seen
            return beneath.open_file(anchor, os.path.relpath(read_from, anchor), (dev, ino))
        return open(read_from, "rb")
    except OSError as e:
        raise _SourceSkipError(str(e)) from e


def _sync(
    cfg: Config,
    store: transcriptstore.Store,
    rec: dict[str, Any],
    *,
    check: bool = True,
    doubt: bool = False,
) -> tuple[dict[str, Any], int]:
    relative = rec.pop("relative")
    read_from = rec.pop("read_from", rec["local_path"])
    seen = rec.pop("seen", None)  # absent: cct's own snapshot, not a file an agent can write
    state_path = _checkpoint(cfg, rec)
    state = read_json(state_path, {})
    old = state.get("record", {})
    before = [str(r["owner"]) for r in (old, state.get("source")) if r]
    rec["owner"] = backupflag.still_tagged(rec["owner"], before, doubt=doubt)
    same_dest = state.get("destination") == cfg.transcripts_dest
    candidate = state.get("pending", "") if same_dest else ""
    if not candidate:
        candidate = _generation(relative)
        kept = {"stored": state["stored"]} if same_dest and "stored" in state else {}
        # `source` says whose file it is when the first transfer never reaches a record
        state = {
            **kept,
            "destination": cfg.transcripts_dest,
            "pending": candidate,
            "record": old,
            "source": {k: rec[k] for k in ("host", "engine", "owner", "local_path")},
        }
        # Intent precedes the transfer: a crash leaves a discoverable generation.
        write_json_atomic(state_path, state)
    if (
        old
        and old["size"] == rec["size"]
        and old["mtime"] == rec["mtime"]
        and _same_owner(old["owner"], rec["owner"])
        and old["state"] == "present"
        and old["backup_path"] == _location(cfg.transcripts_dest, candidate)
        and (not check or store.probe(candidate, hashed=False)["size"] == old["synced_size"])
    ):
        return old, 0
    with _open_source(read_from, seen) as fh:
        size = rec["size"]
        probe = store.probe(candidate)
        offset = probe["size"]
        if offset > size or _source_digest(fh, offset) != probe["sha256"]:
            fh.seek(0)
            whole = _source_digest(fh, size)
            known = state.get("stored", {}).get(whole, "")
            if known and store.probe(known) == {"size": size, "sha256": whole}:
                candidate, offset = known, size  # these very bytes are there: store them once
            else:
                candidate, offset = _generation(relative), 0
            state["pending"] = candidate
            write_json_atomic(state_path, state)
        fh.seek(0)
        sha = _source_digest(fh, size)
        fh.seek(offset)
        try:
            store.append(candidate, fh, offset, size - offset)
        except transcriptstore.ShortReadError as e:  # the source ended early, not the transport
            raise _SourceSkipError(str(e)) from e
        verify = store.probe(candidate)
        fh.seek(0)
        if verify != {"size": size, "sha256": sha}:
            if _source_digest(fh, size) != sha:  # rewritten between the hash and the send
                raise _SourceSkipError("source changed during backup; generation retained; retry")
            raise failed("cct transcripts: destination differs from the source; retry")
        if _source_digest(fh, size) != sha:  # the copy is what was read: the SOURCE moved
            raise _SourceSkipError("source changed during backup; generation retained; retry")
    rec.update(
        synced_size=size,
        sha256=sha,
        backup_path=_location(cfg.transcripts_dest, candidate),
        last_synced=time.time(),
    )
    if _is_db(rec):
        state.setdefault("stored", {})[sha] = candidate
        write_json_atomic(state_path, state)
    return rec, size - offset


def _publish(cfg: Config, batch: list[dict[str, Any]]) -> None:
    if not batch:
        return
    dbq.write_queued(
        cfg,
        [db.make_op(cfg, STORE, "set", {"record": r}, writer=dbq.writer_label(cfg)) for r in batch],
    )
    # Queue fsync precedes the checkpoint. Replica lag cannot lose an index write.
    for rec in batch:
        p = _checkpoint(cfg, rec)
        state = read_json(p, {})
        state["record"] = rec
        write_json_atomic(p, state)
    batch.clear()


def _require_dest(cfg: Config) -> None:
    if not cfg.transcripts_dest:
        raise usage(
            "cct transcripts: no backup destination; set CCT_TRANSCRIPTS_DEST "
            "(a local path, or host:/path over ssh)"
        )


def _mark_missing(
    cfg: Config,
    files: list[dict[str, Any]],
    batch: list[dict[str, Any]],
    blind: list[str],
    off: backupflag.Exclusion,
) -> None:
    """Index every checkpointed file that is no longer on disk as `missing` (nothing is deleted)."""
    present = {_checkpoint(cfg, r) for r in files}
    # Local checkpoints include writes not yet visible in a replica. No network read needed.
    for path in glob.glob(os.path.join(cfg.db_queue_dir, "transcript-state", "*.json")):
        if path in present:
            continue
        rec = read_json(path, {}).get("record", {})
        if any(rec and rec["local_path"].startswith(d + "/") for d in blind):
            continue  # under a tree we could not read: unknown, not gone
        if rec and off and off.record_off(rec):
            continue  # a backup-off fleet's old record: the purge's dry run lists it, it stays
        if rec and rec["host"] == cfg.host_label and rec["state"] != "missing":
            batch.append(dict(rec, state="missing"))
            if len(batch) == 256:
                _publish(cfg, batch)


def _note_links(links: list[str]) -> str:
    """Name the links that were not followed on stderr; the count for the summary line.

    Not a failure (rc stays): a boxed agent could otherwise keep the backup red for ever.
    """
    for path in links[:20]:
        print(f"cct transcripts: link not followed: {json.dumps(path)}", file=sys.stderr)
    return f"; {len(links)} link(s) not followed" if links else ""


def _report_skipped(skipped: list[str]) -> int:
    """Name every source file that was skipped; rc 1 when there was any (the rest is backed up)."""
    for line in skipped:
        print(f"cct transcripts: skipped {line}", file=sys.stderr)
    if skipped:
        print(f"cct transcripts: {len(skipped)} file(s) skipped (see above); rc 1", file=sys.stderr)
    return 1 if skipped else 0


def _transfer(
    cfg: Config,
    files: list[dict[str, Any]],
    batch: list[dict[str, Any]],
    skipped: list[str],
    *,
    check: bool,
    doubt: bool,
) -> int:
    """Send every changed file; returns the bytes sent. Full batches are published on the way."""
    sent = 0
    with transcriptstore.Store(cfg, cfg.transcripts_dest) as store:
        for rec in files:
            marker = _sending(cfg, rec) if "read_from" in rec else ""
            if marker:
                write_json_atomic(marker, {})  # stays when the run dies here
            try:
                synced, count = _sync(cfg, store, rec, check=check, doubt=doubt)
            except _SourceSkipError as e:  # one bad SOURCE file must not block every later path
                skipped.append(f"{rec['local_path']}: {e}")
                _unmark(marker)
                continue
            _unmark(marker)
            sent += count
            if synced is rec:  # unchanged records have already reached the durable queue
                batch.append(synced)
            if len(batch) == 256:
                _publish(cfg, batch)
    return sent


def backup(cfg: Config, *, dry_run: bool = False) -> int:
    """Back up local engine stores under one source-host lock."""
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", cfg.host_label):
        raise usage("cct transcripts: invalid source host label")
    if dry_run:
        off = backupflag.Exclusion(cfg, _owners(cfg), heads=False)
        _warn_shared_skip(cfg, off)
        links: list[str] = []
        blind: list[str] = []
        files = discover(cfg, off=off, unreadable=blind, links=links)
        print(
            f"dry-run: {cfg.host_label}: {len(files)} transcripts, "
            f"{sum(r['size'] for r in files)} bytes; no bodies read or changes made"
            + (f"; {off.skipped} backup-off path(s) left out" if off.skipped else "")
            + _note_links(links)
        )
        print(NOT_COVERED)
        return _report_skipped([f"unreadable tree {u}" for u in blind])
    _require_dest(cfg)
    db.require_primary_configured(cfg)
    transcriptstore.low_priority(cfg)
    privdirs.makedirs(cfg.db_queue_dir, 0o700)
    with open(os.path.join(cfg.db_queue_dir, ".transcripts.lock"), "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise failed("cct transcripts: backup already running on this host") from None
        unreadable: list[str] = []
        links = []
        off = backupflag.Exclusion(cfg, _owners(cfg))
        _warn_shared_skip(cfg, off)
        files = discover(cfg, snapshot=True, unreadable=unreadable, off=off, links=links)
        off.whose.save()
        batch: list[dict[str, Any]] = []
        skipped = [f"unreadable tree {u}" for u in unreadable]
        verify = _verify_due(cfg)
        try:
            sent = _transfer(cfg, files, batch, skipped, check=verify, doubt=off.whose.guarded)
        finally:
            _publish(cfg, batch)  # what did arrive is indexed even when a later file aborts
        if verify:
            write_json_atomic(_verified_path(cfg), {"at": time.time()})
        skipped = list(dict.fromkeys(skipped))  # one folder, many files
        blind = [u.split(": ")[0] for u in unreadable]
        blind += [os.path.realpath(d) for d in blind]  # records hold the real path, not a link
        _mark_missing(cfg, files, batch, blind, off)
        _publish(cfg, batch)
    print(
        f"{cfg.host_label}: {len(files)} transcripts; transferred {sent} bytes; index queued"
        + (f"; {off.skipped} backup-off path(s) skipped" if off.skipped else "")
        + _note_links(links)
    )
    print(NOT_COVERED)
    return _report_skipped(skipped)


def _readable(cfg: Config, rows: list[dict[str, Any]], verb: str) -> list[dict[str, Any]]:
    """`rows` without a private fleet's, which only the human may find or restore (audited).

    A row whose fleet this host cannot tell counts as private while any fleet is, and every row
    while the list of private fleets is lost. The caller's view and the host's own ones are all
    asked, and each can only hide a row; a host without any view of its own hides every row. The
    profile of a host configured by its units knows no agent: there only the fleets it names
    private count, and the caller's registry alone can tell more. When nothing else is left the
    refusal has the same rc as every other private read.
    """
    private = privacy.private_fleets(cfg)
    if not rows:
        return rows
    views = privacy.judges(cfg)
    if privacy.undecided(cfg) or not views:
        hidden = rows
    elif private or any(backupflag.Ids(v).private for v in views):
        hidden = []
        for view in views:
            whose = backupflag.Whose(view, _owners(view), private, everywhere=True)
            # the profile of a host configured by its units knows no agent: its doubt says nothing
            doubt = {backupflag.UNKNOWN} if view is cfg or whose.agents else set()
            hidden += [r for r in rows if r not in hidden and whose.fleets(r) & {*private, *doubt}]
    else:
        return rows
    if not hidden:
        return rows
    who = isolation._not_human(cfg)  # noqa: SLF001 -- the one shared human check
    isolation._audit(  # noqa: SLF001 -- the one shared audit file
        cfg,
        {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "verb": f"transcripts {verb}",
            "private_rows": len(hidden),
            **isolation.who_fields(who),
            "verdict": "refused" if who else "ok",
        },
    )
    if not who:
        isolation.warn_unproven(f"transcripts {verb} of a private fleet")
        return rows
    if len(hidden) == len(rows):
        raise CctError(
            f"cct transcripts {verb}: {privacy.STUB}; only the human may {verb} it ({who})",
            privacy.EXIT_PRIVATE,
        )
    print(f"cct transcripts: {len(hidden)} row(s) hidden: {privacy.STUB}", file=sys.stderr)
    return [r for r in rows if r not in hidden]


# a conversation's own entries carry the time; the file's mtime is only when it was last written
_ENTRY_TIME = re.compile(rb'"timestamp"\s*:\s*"(\d{4}-\d\d-\d\dT[\d:.]+Z)"')
_ENTRY_TAIL = 4 << 20


def _last_entry(fh: IO[bytes]) -> str:
    """The latest entry time in the end of a conversation; '' when it has none (compressed)."""
    fh.seek(max(0, fh.seek(0, os.SEEK_END) - _ENTRY_TAIL))
    return max(_ENTRY_TIME.findall(fh.read()), default=b"").decode()


def _fetch(cfg: Config, rec: dict[str, Any], fh: IO[bytes]) -> bool:
    """Read one committed copy into `fh`; False (and why, on stderr) when it cannot be read."""
    base, relative = rec["backup_path"].rsplit("/", 1)
    try:
        with transcriptstore.Store(cfg, base) as store:
            if store.probe(relative, hashed=False)["size"] >= rec["synced_size"]:
                store.restore(relative, fh, rec["synced_size"], rec["sha256"])
                return True
        why = "not there"
    except (CctError, OSError) as e:
        why = str(e)
    print(f"cct transcripts: cannot compare {rec['backup_path']}: {why}", file=sys.stderr)
    return False


def _choose(cfg: Config, rows: list[dict[str, Any]]) -> tuple[dict[str, Any], str]:
    """The copy of one conversation that holds the most of it, and why it was taken.

    A copy that is the beginning of another one is out. The rest go by their last entry's time
    (an old state copied later has a newer file time), by file time when a copy has none.
    """

    def file_time(r: dict[str, Any]) -> tuple[float, int, bool]:
        return (r["mtime"], r["size"], r["state"] == "present")

    with contextlib.ExitStack() as scope:
        got: list[tuple[dict[str, Any], IO[bytes]]] = []
        for rec in rows:
            fh = scope.enter_context(tempfile.TemporaryFile())
            if _fetch(cfg, rec, fh):
                got.append((rec, fh))
        if not got:
            return max(rows, key=file_time), "newest file; no copy could be compared"

        def starts(short: dict[str, Any], long: tuple[dict[str, Any], IO[bytes]]) -> bool:
            if long[0]["synced_size"] <= short["synced_size"]:
                return False
            long[1].seek(0)
            return bool(transcriptstore.digest(long[1], short["synced_size"]) == short["sha256"])

        whole = [(r, fh) for r, fh in got if not any(starts(r, other) for other in got)]
        times = {r["backup_path"]: _last_entry(fh) for r, fh in whole}
    if len(whole) == 1:
        return whole[0][0], "every other readable copy is the beginning of it"
    if all(times.values()):
        rec = max((r for r, _ in whole), key=lambda r: (times[r["backup_path"]], *file_time(r)))
        return rec, f"latest last entry, {times[rec['backup_path']]}"
    return max((r for r, _ in whole), key=file_time), "newest file time; no entry times to go by"


def _describe(r: dict[str, Any]) -> str:
    when = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(r["mtime"]))
    return f"  --host {r['host']} --path {r['local_path']} ({r['size']} bytes, file time {when})"


def _pick(cfg: Config, engine_uuid: str, host: str, path: str) -> dict[str, Any]:
    """The row to restore: of one session uuid's copies, the one `_choose` takes.

    `last_synced` only says in which order one run scanned. Another id (`prompt-history`,
    `opencode.db@<user>`, a subagent's name) names a different file per home and host, so there
    it must be unique.

    `_readable` comes first, over every copy: a row it hides is neither listed, compared nor
    picked, and `--host`/`--path` cannot be used to ask whether it exists.
    """
    rows = [r for r in records(cfg, engine_uuid) if r["engine_uuid"] == engine_uuid]
    matches = [
        r
        for r in _readable(cfg, rows, "restore")
        if (not host or r["host"] == host) and (not path or r["local_path"] == path)
    ]
    if not matches:
        raise failed(f"cct transcripts: no backup for {engine_uuid}")
    listed = "".join("\n" + _describe(r) for r in matches)
    if len(matches) > 1 and not _UUID.fullmatch(engine_uuid):
        raise failed(
            f"cct transcripts: {engine_uuid} names {len(matches)} different files; "
            f"choose one with --host <h> --path <p>:{listed}"
        )
    if len({r["sha256"] for r in matches}) == 1:
        return matches[0]
    rec, why = _choose(cfg, matches)
    print(
        f"{len(matches)} differing copies of {engine_uuid} (--host/--path take another):{listed}\n"
        f"picked {rec['local_path']}: {why}"
    )
    return rec


def restore(
    cfg: Config,
    engine_uuid: str,
    target: str,
    *,
    dry_run: bool = False,
    host: str = "",
    path: str = "",
) -> int:
    """Restore the newest committed backup into an exclusive target."""
    transcriptstore.low_priority(cfg)
    rec = _pick(cfg, engine_uuid, host, path)
    if os.path.lexists(target):
        raise failed(f"cct transcripts: refusing to overwrite {target}")
    print(
        f"{'dry-run: ' if dry_run else ''}restore {rec['backup_path']} "
        f"({rec['synced_size']} bytes) to {target}"
    )
    if dry_run:
        return 0
    base, relative = rec["backup_path"].rsplit("/", 1)
    with transcriptstore.Store(cfg, base) as store:
        # asked first: a copy that is not here must not leave an empty target behind
        if store.probe(relative, hashed=False)["size"] < rec["synced_size"]:
            local = not transcriptstore.split_location(base)[0] and rec["host"] != cfg.host_label
            raise failed(
                f"cct transcripts: the backup is not at {rec['backup_path']}"
                + (f", a path local to host {rec['host']}: restore it there" if local else "")
            )
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as fh:
            try:
                store.restore(relative, fh, rec["synced_size"], rec["sha256"])
            except CctError:
                if not fh.tell():
                    os.remove(target)  # nothing arrived: a retry may use the same target
                raise
            fh.flush()
            os.fsync(fh.fileno())
    with open(target, "rb") as fh:
        if transcriptstore.digest(fh, rec["synced_size"]) != rec["sha256"]:
            raise failed("cct transcripts: restored checksum mismatch; partial target retained")
    return 0


def _option(args: list[str], flag: str, verbs: tuple[str, ...]) -> str:
    """Take `flag <value>` out of `args`, for the verbs that have it."""
    if flag not in args:
        return ""
    at = args.index(flag)
    if args[0] not in verbs or at + 1 == len(args):
        raise usage(f"cct transcripts: {flag} applies to {'/'.join(verbs)} and needs a value")
    value = args[at + 1]
    del args[at : at + 2]
    return value


def command(cfg: Config, argv: list[str]) -> int:
    """Parse the verb, gating the store before any IO."""
    if "--apply" in argv and "--dry-run" in argv:  # purge deletes: never pick one of the two
        raise usage("cct transcripts: --apply and --dry-run contradict each other")
    db.require_enabled(cfg, "transcripts", STORE)
    args = list(argv)
    dry = "--dry-run" in args
    if dry:
        args.remove("--dry-run")
    if args[:1] == ["backfill-tags"]:
        from . import transcriptbackfill

        return transcriptbackfill.command(cfg, args[1:])
    if args[:1] == ["purge"]:
        from . import transcriptpurge

        return transcriptpurge.command(cfg, args[1:])
    host = _option(args, "--host", ("backup", "restore"))
    path = _option(args, "--path", ("restore",))
    if args == ["backup"]:
        if host and host not in ("local", cfg.host_label):
            from . import remote

            result = remote.run(
                cfg, host, ["transcripts", "backup", *(["--dry-run"] if dry else [])], deadline=0
            )
            print(result.stdout, end="")
            print(result.stderr, end="", file=sys.stderr)
            return result.returncode
        return backup(cfg, dry_run=dry)
    if len(args) == 2 and args[0] == "find" and not dry:
        rows = _readable(cfg, records(cfg, args[1]) or contained_paths(cfg, args[1]), "find")
        print(json.dumps(rows, indent=2))
        return 0 if rows else 1
    if len(args) == 4 and args[0] == "restore" and args[2] == "--to":
        return restore(cfg, args[1], args[3], dry_run=dry, host=host, path=path)
    raise usage(
        "cct transcripts: backup [--dry-run] [--host h] | find <name|uuid> | "
        "restore <uuid> --to <path> [--host h] [--path p] [--dry-run] | "
        "purge --fleet <org>/<fleet> (a dry run; --apply is switched off) | backfill-tags [--apply]"
    )


def worker(cfg: Config, argv: list[str]) -> int:
    """Run the destination endpoint without accessing engine stores."""
    db.require_enabled(cfg, "transcripts", STORE)
    if len(argv) != 2 or argv[0] != "--root" or not os.path.isabs(argv[1]):
        raise usage("cct _transcript-store: --root <absolute path> required")
    transcriptstore.low_priority(cfg)
    transcriptstore.serve(argv[1], sys.stdin.buffer, sys.stdout.buffer)
    return 0
