"""cct adopt — bring ANY session under cct (ADP section).

Primarily ones born OUTSIDE cct (manual `claude` runs: no tmux, no mapping, no
title). Bare adopt lists unmanaged transcripts; adopt <uuid|title> --as <name>
forms the identity chain at adoption. Fork-guarded and single-writer: a conversation
that has an owner is never adopted, whichever of its files is named.
"""

from __future__ import annotations

import contextlib
import glob
import json
import os
import pwd
import re
import sqlite3
import subprocess
import time
from typing import TYPE_CHECKING, Any

from . import mapping as mapping_mod
from . import names, orgs, privacy, ptyhost, safedb, transcripts
from .errors import CctError, failed
from .jsonio import locked
from .lifecycle import create_session
from .resolve import Resolution, SpawnArgs

if TYPE_CHECKING:
    import typing
    from collections.abc import Collection

    from .config import Config
    from .resolve import World

__all__ = ["adopt", "age", "list_unmanaged", "unmanaged_all", "unmanaged_transcripts"]

_PROC = "/proc"  # tests point this at a fake tree
_ENGINE_BINARIES = ("claude", "codex")  # the engines adopt can resume
_RUNTIMES = ("node", "nodejs", "bun")
_ENGINE_PATHS = ("/claude-code/", "/claude/versions/")  # npm and native claude installs

_CODEX_HEAD_SCAN = 5  # #45: records to scan for a codex rollout's session_meta head

_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


def _managed_uuids(
    cfg: Config,
    *,
    memo: transcripts.Memo = None,
    active: dict[str, dict[str, Any]] | None = None,
    archived: dict[str, dict[str, Any]] | None = None,
) -> dict[str, str]:
    """``uuid -> owning name`` for EVERY FILE of every managed conversation.

    FORK-COMPACT: the engine rolls a conversation into new files, so the stored id is one of
    several. A stored-only index offers the NEW file while its owner still writes it; one that
    adds only the end of the chain offers the files between the two and those behind a settled
    pointer (the owner's ``history``), and a name on such a file resolves forward into the
    owner's conversation (X14). ``active``/``archived`` share listings the caller already read.
    """
    memo = {} if memo is None else memo
    if active is None or archived is None:
        active, archived = mapping_mod.load_both_listing(cfg)  # one table read in DB mode, not two
    out: dict[str, str] = {}
    for rows in (active, archived):
        for n, m in rows.items():  # a stored id names its owner before anyone's lineage does
            if m.get("uuid"):
                out.setdefault(m["uuid"], n)
        for n, m in rows.items():
            for u in transcripts.chain_of(cfg, m, memo=memo):
                out.setdefault(u, n)
    return out


def _codex_without_id(
    cfg: Config, live: Collection[str] | None, active: dict[str, dict[str, Any]]
) -> dict[str, str]:
    """``name -> folder`` of the running codex agents whose conversation id is not recorded.

    Codex takes no id at spawn, so until the id is captured such an agent owns a rollout no
    mapping names (X15): any rollout of its folder may be the one it is writing. Running means
    a live tmux session or a live pty engine; ``live=None`` is "could not look", and then every
    such agent counts, since "cannot tell" must not permit a second engine.
    """
    from . import ptyhost

    return {
        n: os.path.realpath(m["cwd"])
        for n, m in active.items()
        if m.get("engine") == "codex"
        and not m.get("uuid")
        and m.get("cwd")
        and (
            live is None
            or n in live
            or ptyhost.engine_pid(cfg, mapping_mod.session_ident(m, n)) is not None
        )
    }


def unmanaged_transcripts(
    cfg: Config,
    *,
    with_preview: bool = True,
    memo: transcripts.Memo = None,
    managed: dict[str, str] | None = None,
    progress: dict[str, int] | None = None,
) -> list[dict[str, Any]]:
    """Transcripts whose uuid is in NO mapping (ADP-01), untitled ones included (ADP-02).

    Newest first. with_preview=False skips the per-transcript last-message read (the
    picker fetches previews lazily on-highlight for its PICK-07 perf floor).

    Titles come from the PERSISTED ``transcripts.title_index`` (one stat per unchanged file),
    never a per-invocation content scan: scanning 45,769 transcripts cost 10.5 s of an 11.5 s
    ``cct ls``. ``managed`` lets a caller that already built the index share it.
    """
    if managed is None:
        managed = _managed_uuids(cfg, memo=memo)
    out: list[dict[str, Any]] = []
    if progress is None:
        index = transcripts.title_index(cfg)
    else:  # roster: never wait on a cold index; report what is still unindexed instead
        index, progress["pending"], progress["total"] = transcripts.title_index_partial(cfg)
    for jf, (mtime, title, sid, cwd) in index.items():
        uuid = os.path.basename(jf)[:-6]
        if uuid in managed or (sid and sid in managed):
            continue
        out.append(
            {
                "uuid": uuid,
                "jf": jf,
                "title": title or "",
                "cwd": cwd or "",
                "mtime": mtime,
                "preview": transcripts.last_message_preview(jf) if with_preview else "",
            }
        )
    out.sort(key=lambda e: e["mtime"], reverse=True)
    return out


def _in_scope(cfg: Config, cwd: str) -> bool:
    """#45 SCOPE RULE (CONTRACT-2a): cct-root, an immediate child, or a project inside an org.

    Not full recursion; applies to ALL engines; lifted by ``cct ls --all --unscoped``.

    ORG DEPTH SINCE THE ROOT LOCK (2026-11-09): `~/Agent` holds only org folders, so a project
    that used to be an immediate child now sits one level deeper and the old rule dropped it out
    of `cct ls` altogether. Because the rule realpaths first, even the compat symlinks still at
    the root resolve to the deeper path and fell out with it. The extra level is admitted ONLY
    when the parent is a directory the registry calls an ORG FOLDER, so this is not "root plus
    two" and a stray checkout nested inside a project stays out of scope.
    """
    if not cwd:
        return False
    root = os.path.realpath(cfg.agent_root)
    d = os.path.realpath(cwd)
    if d == root or os.path.dirname(d) == root:
        return True
    parent = os.path.dirname(d)
    return os.path.dirname(parent) == root and os.path.basename(parent) in orgs.folders(cfg)


def _codex_head(jf: str) -> tuple[str, str]:
    """(uuid, cwd) from a codex rollout's first ``session_meta`` record, else ('','').

    Head-only scan (the record is line 1 in practice).
    """
    try:
        with open(jf, encoding="utf-8", errors="replace") as fh:
            for _ in range(_CODEX_HEAD_SCAN):
                line = fh.readline()
                if not line:
                    break
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                if d.get("type") == "session_meta":
                    p = d.get("payload") or {}
                    return str(p.get("id") or ""), str(p.get("cwd") or "")
    except OSError:
        return "", ""
    return "", ""


def _codex_adoptable(cfg: Config) -> list[dict[str, Any]]:
    """Codex rollouts as unified adoptable rows (#45), title-less.

    Ground truth is codex's own resume enumeration: rollout jsonl under
    ``<codex_dir>/sessions/YYYY/MM/DD/``. Ordering is applied by ``unmanaged_all``.
    """
    out: list[dict[str, Any]] = []
    root = os.path.join(cfg.codex_dir, "sessions")
    for jf in glob.glob(os.path.join(root, "*", "*", "*", "*.jsonl")):
        uuid, cwd = _codex_head(jf)
        if not uuid:
            continue
        try:
            mtime = os.path.getmtime(jf)
        except OSError:
            mtime = 0.0
        out.append({"engine": "codex", "uuid": uuid, "cwd": cwd, "mtime": mtime, "title": ""})
    return out


def _codex_rollout_by_uuid(cfg: Config, uuid: str) -> tuple[str, str] | None:
    """(rollout-jf, cwd) of the codex session whose session_meta id == uuid, else None.

    #45-B adopts codex PRECISELY by uuid (``codex resume <SESSION_ID>``), never by
    ``resume --last``; codex rows are title-less, so by-uuid is the only path.
    """
    root = os.path.join(cfg.codex_dir, "sessions")
    for jf in glob.glob(os.path.join(root, "*", "*", "*", "*.jsonl")):
        u, cwd = _codex_head(jf)
        if u and u == uuid:
            return jf, cwd
    return None


def _opencode_adoptable(cfg: Config) -> list[dict[str, Any]]:
    """Opencode sessions as unified adoptable rows (#45).

    Ground truth is opencode's own picker set: ``session`` rows with ``parent_id IS NULL``
    and ``time_archived IS NULL``. The live db is read read-only in one transaction, in a child
    with a time limit (`safedb`). Any sqlite error or refusal -> [] (a listing never crashes ls).
    Schema verified against opencode 1.17.x.
    """
    db = os.path.join(cfg.opencode_dir, "opencode.db")

    # ONE statement is one read transaction (WAL included): never db/-wal/-shm copied at three
    # moments, which could pair a wal with a db it did not belong to (review B13)
    try:
        rows = safedb.read(
            db,
            [
                (
                    "SELECT id, directory, title, slug, time_updated FROM session "
                    "WHERE parent_id IS NULL AND time_archived IS NULL",
                    (),
                )
            ],
            timeout=1.0,
        )[0]
    except (sqlite3.Error, OSError):
        return []
    return [
        {
            "engine": "opencode",
            "uuid": str(sid or ""),
            "cwd": str(directory or ""),
            "mtime": (float(tu) / 1000.0) if tu else 0.0,
            "title": str(title or slug or ""),
        }
        for sid, directory, title, slug, tu in rows
    ]


def unmanaged_all(
    cfg: Config,
    *,
    unscoped: bool = False,
    memo: transcripts.Memo = None,
    progress: dict[str, int] | None = None,
    live: Collection[str] | None = None,
) -> list[dict[str, Any]]:
    """Unmanaged resumable sessions across ALL engines (#45), newest first: the `cct ls` list.

    Rows are ``{engine, uuid, cwd, mtime, title}``; uuids held by a mapping are excluded
    (via ``_managed_uuids``), and so are the codex rollouts of a folder where a codex agent
    runs whose id is not captured yet (``live``: the live session names, None = not known).
    Scope (CONTRACT-2a) applies unless ``unscoped``. agy is out of scope (no proven resume
    enumeration).
    """
    # ONE memo for the invocation: the chain is walked here, in unmanaged_transcripts and in
    # the caller's row derivation; shared, they are one walk
    active, archived = mapping_mod.load_both_listing(cfg)
    managed = _managed_uuids(cfg, memo=memo, active=active, archived=archived)
    rows: list[dict[str, Any]] = [
        {
            "engine": "claude",
            "uuid": e["uuid"],
            "cwd": e["cwd"],
            "mtime": e["mtime"],
            "title": e["title"],
        }
        for e in unmanaged_transcripts(
            cfg, with_preview=False, memo=memo, managed=managed, progress=progress
        )
    ]
    busy = set(_codex_without_id(cfg, live, active).values())
    # "" (a rollout that names no folder) matches no agent; realpath("") would be OUR folder
    rows += [
        r for r in _codex_adoptable(cfg) if not (r["cwd"] and os.path.realpath(r["cwd"]) in busy)
    ]
    rows += _opencode_adoptable(cfg)
    # _in_scope realpaths its argument (several lstat calls); 45k rows share a few hundred
    # distinct cwds, so decide each cwd once (6.0 s of a 7.8 s ls on a 45k-transcript store)
    scoped: dict[str, bool] = {}

    def in_scope(cwd: str) -> bool:
        if cwd not in scoped:
            scoped[cwd] = _in_scope(cfg, cwd)
        return scoped[cwd]

    out = [r for r in rows if r["uuid"] not in managed and (unscoped or in_scope(r["cwd"]))]
    out.sort(key=lambda r: r["mtime"], reverse=True)
    return out


def age(mtime: float) -> str:
    """Compact human age of a transcript mtime ('2d' / '3h' / '5m' / '9s').

    Shared by `cct adopt` and the `cct ls` adoptable column (#30 Q1).
    """
    s = max(0, int(time.time() - mtime))
    for unit, div in (("d", 86400), ("h", 3600), ("m", 60)):
        if s >= div:
            return f"{s // div}{unit}"
    return f"{s}s"


def shown(cfg: Config, entry: dict[str, Any]) -> dict[str, Any]:
    """An adoptable row as a list may print it: no conversation text nobody can place as public."""
    return privacy.blank(cfg, entry, ("title", "preview"), (entry["uuid"],))


def list_unmanaged(cfg: Config, out: typing.TextIO) -> int:
    """Print the adoptable-transcript table to out (bare `cct adopt`)."""
    entries = [shown(cfg, e) for e in unmanaged_transcripts(cfg)]
    if not entries:
        print("cct adopt: no unmanaged transcripts found", file=out)
        return 0
    print(f"{'UUID':36}  {'AGE':>5}  {'TITLE':28}  CWD / last message", file=out)
    for e in entries:
        title = e["title"] or "(untitled)"
        print(
            f"{e['uuid']:36}  {age(e['mtime']):>5}  {title:28}  {e['cwd']}  «{e['preview']}»",
            file=out,
        )
    print("\nadopt one:  cct adopt <uuid|title> --as <name>", file=out)
    return 0


def _refuse_unproven_engines(cfg: Config, target: str) -> None:
    """#45-B: opencode adopt stays REFUSED (resume verified UNRELIABLE, TASK-156).

    Loud refuse over a wrong adopt. Codex is not refused here (precise resume by id).
    """
    for r in _opencode_adoptable(cfg):
        if target == r["uuid"] or (r["title"] and target == r["title"]):
            raise failed(
                f"cct adopt: '{target}' is an opencode session — opencode resume is "
                f"unproven (TASK-156) and stays refused (it is visible in cct ls)."
            )


def _resolve_target(cfg: Config, target: str) -> tuple[str, str, str, str]:
    """Target -> (uuid, jf, engine, cwd). #45-B cross-engine.

    CODEX first (by session_meta uuid), then the opencode refuse, then claude by
    uuid/title (fork guard on titles, ADP-04). claude's cwd is derived later.
    """
    if _UUID_RE.fullmatch(target):
        cx = _codex_rollout_by_uuid(cfg, target)
        if cx:
            return target, cx[0], "codex", cx[1]
    _refuse_unproven_engines(cfg, target)  # opencode stays refused (TASK-156)
    if _UUID_RE.fullmatch(target):
        jf = transcripts.find_transcript(cfg, target)
        if not jf:
            raise failed(f"cct adopt: no transcript found for uuid {target}")
        return target, jf, "claude", ""
    matches = transcripts.find_by_title(cfg, target)
    if len(matches) >= 2:
        raise failed(
            f"cct adopt: AMBIGUOUS — {len(matches)} transcripts share the title "
            f"'{target}'; adopt by uuid instead (cct adopt shows them)."
        )
    if not matches:
        raise failed(
            f"cct adopt: no transcript titled '{target}' (bare `cct adopt` lists what's adoptable)"
        )
    _, uuid, _cwd, jf = matches[0]
    return uuid, jf, "claude", ""


def _transcript_holder(jf: str, proc: str = _PROC) -> str | None:
    """The pid holding `jf` open, or None when none was found OR we could not look.

    ONE fd sweep in the tree (``transcripts.transcript_holder``); ADP-09 keeps its
    two-valued contract since either answer degrades to the engine's own lock.
    Measured 2026-09-28: the Claude engine does NOT hold its transcript open, so this
    check cannot see a rolled conversation written by another cct session; the
    ownership test in ``adopt()`` is the guard for that (FORK-COMPACT). This one covers
    a manual `claude` in another terminal.
    """
    holder = transcripts.transcript_holder(jf, proc)
    return holder if holder and holder != transcripts.HOLDER_UNKNOWN else None


def _proc_root(cfg: Config, jf: str, cwd: str = "") -> str:
    """Where processes are listed from. The test suite names a fake tree (never the live one).

    A fake tree NEVER judges a real transcript: any caller can set the test variables, so they
    count only for a file outside the account's home (by the passwd entry, not ``$HOME``).
    With no transcript here, both the folder and cct's own state dir must be outside it.
    """
    hook = cfg.test_hook("CCT_TEST_PROC")
    if not hook or not (jf or cwd):
        return _PROC
    judged = (jf,) if jf else (cwd, cfg.cct_dir)
    try:
        home = pwd.getpwuid(os.getuid()).pw_dir
    except KeyError:
        return _PROC
    homes = {os.path.abspath(home), os.path.realpath(home)}
    for path in (f(p) for p in judged for f in (os.path.abspath, os.path.realpath)):
        if any(os.path.commonpath([path, h]) == h for h in homes):
            return _PROC
    return hook


Proc = tuple[int, list[str], str | None]  # parent pid, argv, cwd (None: cannot tell)


def _proc_entry(root: str, pid: str) -> Proc | None:
    """One process from /proc, None when it is gone or another user's."""
    base = os.path.join(root, pid)
    try:
        with open(os.path.join(base, "stat"), encoding="utf-8", errors="replace") as fh:
            ppid = int(fh.read().rpartition(")")[2].split()[1])
        with open(os.path.join(base, "cmdline"), "rb") as fh:
            argv = fh.read().decode("utf-8", "replace").split("\0")
    except (OSError, IndexError, ValueError):
        return None
    try:
        return ppid, argv, os.readlink(os.path.join(base, "cwd"))
    except OSError:
        try:  # another user's engine cannot write this user's transcript
            ours = os.stat(base).st_uid == os.getuid()
        except OSError:
            return None
        return (ppid, argv, None) if ours else None


def _ps_table() -> dict[int, Proc]:
    """The same from `ps`, for a system without /proc (macOS). ps shows no working folder."""
    try:
        r = subprocess.run(
            ["ps", "-axww", "-o", "pid=,ppid=,command="],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    if r.returncode != 0:
        return {}
    out: dict[int, Proc] = {}
    for line in r.stdout.splitlines():
        row = line.split()
        if len(row) > 2 and row[0].isdigit() and row[1].isdigit():
            out[int(row[0])] = (int(row[1]), row[2:], None)
    return out


def _processes(root: str) -> dict[int, Proc]:
    """Map pid to process; {} when neither /proc nor ps can list them."""
    try:
        pids = [p for p in os.listdir(root) if p.isdigit()]
    except OSError:
        pids = []
    return {int(p): e for p in pids if (e := _proc_entry(root, p))} or _ps_table()


def _subcommand(args: list[str]) -> str:
    """The first codex argument that is neither an option nor an option's value."""
    i = 0
    while i < len(args) and args[i].startswith("-"):
        i += 2 if args[i] in ("-c", "--config") else 1
    return args[i] if i < len(args) else ""


def _is_engine(argv: list[str], engine: str) -> bool:
    """True when argv runs `engine` itself (directly or under node), not merely mentions it."""
    at, paths = 0, [0]
    if os.path.basename(argv[0]) in _RUNTIMES:  # the script is the first non-option argument
        at = next((i for i in range(1, len(argv)) if not argv[i].startswith("-")), 0)
        paths = list(range(len(argv)))  # `-r x.js cli.js`: an option's value is not the script
    for i in sorted({at, *paths}):
        if (i in (0, at) and os.path.basename(argv[i]) == engine) or (
            engine == "claude" and any(p in argv[i] for p in _ENGINE_PATHS)
        ):
            return not (engine == "codex" and _subcommand(argv[i + 1 :]) == "app-server")
    return False


def _cct_roots(cfg: Config, world: World) -> set[int]:
    """Process-tree roots of cct's own live sessions: their conversations are accounted for.

    The pane pid of every session with a mapping, plus a pty session's engine pid (after a
    respawn it no longer sits under the pane).
    """
    r = world.tmux.run("list-panes", "-a", "-F", "#{pane_pid} #{session_name}")
    if r.returncode != 0:
        return set()  # no server: nothing to leave out
    known = mapping_mod.load_all_listing(cfg)
    roots: set[int] = set()
    for line in r.stdout.splitlines():
        pid, _, name = line.partition(" ")
        if name in known:
            roots.add(int(pid))
            roots.update(ptyhost.extra_roots(cfg, known[name], name))
    return roots


def _outside_cct(table: dict[int, Proc], pid: int, managed: set[int]) -> bool:
    """True when no process of a cct session is `pid` or an ancestor of it."""
    seen: set[int] = set()
    while pid in table and pid not in managed and pid not in seen:
        seen.add(pid)
        pid = table[pid][0]
    return pid not in managed


def _refuse_running_engine(
    cfg: Config,
    world: World,
    engine: str,
    uuid: str,
    cwds: tuple[str, ...],
    *,
    quit_it: bool,
    jf: str = "",
    verb: str = "cct adopt",
) -> None:
    """Refuse while an `engine` may still be writing this conversation; fail closed.

    Claude does not hold its transcript open, so the fd sweep cannot see it. A process counts
    when it names the uuid, or runs in the conversation's folder (a plain `claude` or
    `--continue` names nothing). Processes under a cct session are left out: the ownership
    check already knows which conversation each of those writes. When the processes or their
    folders cannot be read, only the user's `--i-quit-it` lets it through.
    """
    if engine not in _ENGINE_BINARIES:
        return
    table = _processes(_proc_root(cfg, jf, next((c for c in cwds if c), "")))
    folders = {os.path.realpath(c) for c in cwds if c}
    running: list[int] = []
    unsure: list[int] = []
    for pid, (_ppid, argv, cwd) in sorted(table.items()):
        if not _is_engine(argv, engine):
            continue
        if any(uuid in a for a in argv) or (cwd and os.path.realpath(cwd) in folders):
            running.append(pid)
        elif cwd is None:
            unsure.append(pid)
    if running or unsure:
        managed = _cct_roots(cfg, world)
        running = [p for p in running if _outside_cct(table, p, managed)]
        unsure = [p for p in unsure if _outside_cct(table, p, managed)]
    if running:
        raise failed(
            f"{verb}: a {engine} process (pid {running[0]}) is still running and may be "
            f"writing conversation {uuid[:8]}. Quit it first, then run this command again."
        )
    if (unsure or not table) and not quit_it:
        raise failed(
            f"{verb}: cannot tell whether {engine} still runs conversation {uuid[:8]}. "
            f"Only the user can know: ask them to quit it. If they say it is quit, add "
            f"--i-quit-it."
        )


def guard_bind(
    cfg: Config, world: World, engine: str, uuid: str, cwd: str, *, quit_it: bool, verb: str
) -> None:
    """The adopt guard for a launch that binds a conversation its name's record does not hold.

    `cct <name> --id <uuid>` (and a resume recovered from a title) is an adopt by another
    spelling: the same second writer, so the same refusal.
    """
    if engine not in _ENGINE_BINARIES:
        return
    folders = [cwd]  # the new launch's, then the conversation's own: its engine may sit there
    if engine == "codex":
        jf, own = _codex_rollout_by_uuid(cfg, uuid) or ("", "")
        folders.append(own)
    else:
        jf = transcripts.find_transcript(cfg, uuid) or ""
        if jf:
            field = transcripts.scan_transcript(jf)[2]
            folders += [field or "", transcripts.derive_resume_cwd(cfg, jf, field)]
    holder = _transcript_holder(jf, _proc_root(cfg, jf)) if jf else None
    if holder:
        raise failed(
            f"{verb}: conversation {uuid[:8]} is OPEN by a live process (pid {holder}). "
            f"Quit it first, then run this command again."
        )
    where = tuple(folders)
    _refuse_running_engine(cfg, world, engine, uuid, where, quit_it=quit_it, jf=jf, verb=verb)


def _capture_codex_ids(cfg: Config, world: World) -> None:
    """Record the id of every running codex agent that still lacks one, where it can be read.

    With its id recorded an agent owns exactly its own rollout; the rest of its folder is free.
    """
    from . import codexid

    active = mapping_mod.load_all_listing(cfg)
    for n in _codex_without_id(cfg, world.live_names(), active):
        with contextlib.suppress(CctError):  # an id the store refuses leaves the agent id-less
            codexid.backstop(cfg, world, n)


def _refuse_running_codex(cfg: Config, world: World, uuid: str, cwd: str) -> None:
    """X15: refuse a rollout that may be the one a codex agent without an id is writing."""
    active = mapping_mod.load_all_listing(cfg)
    for n, folder in _codex_without_id(cfg, world.live_names(), active).items():
        if cwd and folder == os.path.realpath(cwd):
            raise failed(
                f"cct adopt: codex conversation {uuid[:8]} may be the one '{n}' is running "
                f"in {cwd}: its session id is not recorded yet, and adopting it could start a "
                f"second engine on it. Send '{n}' a message (that records its id), then retry."
            )


def adopt(cfg: Config, world: World, target: str, as_name: str, *, quit_it: bool = False) -> int:
    """ADP-03..08: create the mapping, host in tmux, /rename once ready."""
    as_name = names.validate_spawn_name(
        names.slug(as_name), what="--as name", test_mode=cfg.test_mode
    )
    uuid, jf, engine, cwd = _resolve_target(cfg, target)  # #45-B: cross-engine (claude + codex)

    # ONE lock around check-then-create: two concurrent adopts (of one uuid, or to one --as
    # name) both passed has_live/mapping and double-hosted. Held across create_session, which
    # never calls adopt, so it cannot self-deadlock; a different file from every mapping lock.
    cfg.ensure_dirs()
    with locked(os.path.join(cfg.mon_dir, "adopt")):
        # Liveness is asked DIRECTLY, not read off the managed index: a rolled chain can give
        # two names for one conversation and the index keeps whichever enumerates first, which
        # may be the dormant one
        from .resolve import live_owner_of_uuid

        if engine == "codex":
            _capture_codex_ids(cfg, world)
        managed = _managed_uuids(cfg)
        # the target's own chain too: a file that rolled INTO an owned one resolves to it, also
        # when the owner's mapping carries no history of it
        files = [uuid, *transcripts.chain_of(cfg, {"uuid": uuid})]
        owner = live_owner_of_uuid(world, uuid) or next(
            (managed[u] for u in files if u in managed), None
        )
        if owner:
            if world.has_live(owner):
                # The dangerous half: that session is WRITING this file right now, so
                # adopting it is a second writer, not merely a duplicate registration.
                raise failed(
                    f"cct adopt: conversation {uuid[:8]} is LIVE as '{owner}' — adopting it "
                    f"would make a second writer on a file that session is still writing. "
                    f"To work from it safely, FORK: "
                    f"`cct branch --from {owner} <topic> --no-brief`."
                )
            raise failed(
                f"cct adopt: the conversation of uuid {uuid} is already managed as '{owner}' — "
                f"adopting it twice would double-host. Use: cct {owner}"
            )
        if engine == "codex":
            _refuse_running_codex(cfg, world, uuid, cwd)
        if world.has_live(as_name):
            raise failed(
                f"cct adopt: a live session '{as_name}' already exists — pick another --as name"
            )
        if world.mapping(as_name):
            raise failed(
                f"cct adopt: a mapping for '{as_name}' already exists — "
                f"pick another --as name (or resume it: cct {as_name})"
            )
        # ADP-09 single-writer: a LIVE holder of the transcript (manual `claude` in another
        # terminal) refuses; best-effort /proc scan, the engine's own lock is the backstop
        holder = _transcript_holder(jf, _proc_root(cfg, jf))
        if holder:
            raise failed(
                f"cct adopt: transcript {os.path.basename(jf)} is OPEN by a "
                f"live process (pid {holder}) — refusing to double-host. "
                f"Close that session first, then adopt."
            )

        cwd_field: str | None = ""
        if engine == "claude":  # codex cwd already came from the rollout's session_meta
            _title, _sid, cwd_field = transcripts.scan_transcript(jf)
            cwd = transcripts.derive_resume_cwd(cfg, jf, cwd_field)
        folders = (cwd, cwd_field or "")
        _refuse_running_engine(cfg, world, engine, uuid, folders, quit_it=quit_it, jf=jf)
        res = Resolution(name=as_name, mode="resume", uuid=uuid, cwd=cwd)
        sa = SpawnArgs(engine=engine, detach=True, quit_it=quit_it, adopted=True)
        create_session(cfg, world, res, sa, force_title=True)
        print(
            f"cct adopt: '{as_name}' now hosts {uuid} ({engine}, was unmanaged). "
            f"Attach: cct {as_name}",
            flush=True,
        )
        return 0
