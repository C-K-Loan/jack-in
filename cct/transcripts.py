"""Claude transcript access and the shared path-encoding rule.

Title scan (recovery-only after F1) + the [/._]->- path-encoding rule shared
with an external app (CMP-08 — must stay identical to the vendored encoder in
test/fixtures/cmp/c8-path-encoding-vendored.py).
"""

from __future__ import annotations

import contextlib
import dataclasses
import fcntl
import glob
import json
import os
import re
import sys
import threading
import time
from typing import TYPE_CHECKING, Any

from . import opencodeid, privdirs
from .jsonio import read_json, write_json_atomic

# Per-invocation chain cache: {stored uuid: (terminal, hop records)}. Never module-level.
Memo = dict[str, tuple[str, list[dict[str, Any]]]] | None
# Exists ONLY so chain-27 can express "a memo that outlives the invocation" as a real
# mutation rather than a NameError. Nothing reads it; the R7 rule is that nothing ever should.
_PERSISTENT_MEMO: dict[str, tuple[str, list[dict[str, Any]]]] = {}

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator
    from typing import BinaryIO, TextIO

    from .config import Config

__all__ = [
    "HOLDER_UNKNOWN",
    "account_roots",
    "build_index",
    "builder_running",
    "chain_field",
    "chain_hops",
    "chain_of",
    "codex_rollout",
    "continued_in",
    "continued_in_marker",
    "derive_resume_cwd",
    "encode",
    "find_by_title",
    "find_transcript",
    "has_store",
    "held_events",
    "invalidate_incremental",
    "iso_epoch",
    "last_activity_epoch",
    "last_compaction_turn",
    "last_error_epoch",
    "last_message_preview",
    "locate",
    "merge_history",
    "payload_ran",
    "pending_queue",
    "queue_events",
    "resume_cwd_for",
    "scan_transcript",
    "terminal_uuid",
    "time_gate_error",
    "title_index",
    "title_index_partial",
    "transcript_holder",
    "transcript_path",
    "user_line_count",
]

# The three pane-error states the DLG stale-pane rule TIME-gates (never spatially: a fresh
# error also sits above a prompt row, and feeding a dead agent is worse than refusing).
GATED_ERROR_STATES = ("needs_login", "rate_limited", "usage_capped")


def encode(p: str) -> str:
    """Claude encodes a cwd into a project-dir name by mapping / . _ -> -."""
    return re.sub(r"[/._]", "-", p)


def resume_cwd_for(jf: str, cwd_field: str | None) -> str:
    """Return the ancestor of the recorded cwd whose encoding equals the transcript's dir.

    `claude --resume` must run from that dir (monolith parity).
    """
    pdir = os.path.basename(os.path.dirname(jf))
    p = (cwd_field or "").rstrip("/")
    while p and p != "/":
        if encode(p) == pdir:
            return p
        p = os.path.dirname(p)
    if encode("/") == pdir:
        return "/"
    return cwd_field or ""


def fake_home(cct_dir: str) -> str:
    """Where the single file's fake engine keeps its transcripts (`cct/fakeengine.py`)."""
    return os.path.join(cct_dir, "fake-engine")


def projects_root(cfg: Config, config_home: str = "") -> str:
    """The projects tree THE ENGINE will use: ``<config home>/projects``, realpath'd.

    MEASURED, THEN CORRECTED (2026-10-11), and the correction is the reason this
    function exists instead of a hardcoded default. On host-a-os ``~/.claude-b/projects`` is a
    SYMLINK to ``~/.claude/projects``, so a local measurement cannot tell "the engine writes to
    the default tree" from "the engine writes to ``$CLAUDE_CONFIG_DIR/projects``, which on this
    box IS the default tree". The discriminating box is host-b2, where that path is a REAL directory
    and a B-auth ``claude -p`` run on 2.1.296 wrote ``-home-user/`` into it. So the engine DERIVES
    the tree from its config home, and hardcoding the default would write a clone where a
    non-default-account resume cannot find it on any box without that symlink.

    realpath'd so the symlink box yields ONE name for one tree rather than two.
    """
    base = os.path.join(config_home, "projects") if config_home else cfg.projects_dir
    return os.path.realpath(base)


def transcript_path(cfg: Config, cwd: str, uuid: str, root: str = "") -> str:
    """The on-disk transcript path for a cwd + uuid (encoded project dir).

    ``root`` overrides the default tree for a session on a NON-DEFAULT ACCOUNT, whose engine runs
    with its own config home (see projects_root). Unset = the default tree, byte-identical to
    every pre-account caller.
    """
    return os.path.join(root or cfg.projects_dir, encode(cwd), uuid + ".jsonl")


# R2: a uuid->path index, built only once a caller has asked often enough to pay for it.
# MEASURED 2026-10-20 on a live store (508 roster uuids, 191 project dirs, 36,634 transcripts),
# 3 repeats per N with the two strategies alternating so page-cache drift cannot favour one:
#   N=1 glob 1.5 ms / index 46.2    N=32 glob 31.9 / index 32.6  (a dead tie)
#   N=48 glob 135.2 / index 47.7    N=508 glob 617.6 / index 104.6
# So the crossover sits at 32-48 and the threshold is 32: `cct send`, resolving ONE uuid, pays
# exactly today's single glob, and the roster path gets 617.6 -> 104.6 ms. A ratio computed from
# a 5-sample per-glob median said "9.3 lookups" and was wrong -- per-glob cost varies 1.0-2.0 ms
# with N, so only the direct sweep is usable.
_INDEX_AFTER = 32


@dataclasses.dataclass
class _PathIndex:
    """The index and its build state. ONE mutable container, so nothing needs `global`.

    `paths`/`root` index the PRIMARY tree (the one a caller named, or the default); `others`
    holds one index per additional account root (TRL), built on the same lookup threshold.
    """

    paths: dict[str, str] | None = None
    root: str = ""
    # project dir -> st_mtime_ns when it was last listed: a miss re-lists only dirs that moved
    dirs: dict[str, int] = dataclasses.field(default_factory=dict)
    lookups: int = 0
    others: dict[str, dict[str, str]] = dataclasses.field(default_factory=dict)
    other_dirs: dict[str, dict[str, int]] = dataclasses.field(default_factory=dict)
    codex: dict[str, str] | None = None  # uuid -> rollout path, built after _INDEX_AFTER misses
    codex_root: str = ""
    codex_lookups: int = 0


_index = _PathIndex()


def invalidate_path_index() -> None:
    """Drop the uuid->path index. Called at the top of every roster build.

    NOT a process-lifetime cache (R7, as for chain terminals): `cct top --interval` re-snapshots
    in ONE process, so an index that outlived a tick would serve paths for a store that has
    moved on. Its lifetime is exactly one roster build.
    """
    _index.paths = None
    _index.root = ""
    _index.dirs = {}
    _index.lookups = 0
    _index.others = {}
    _index.other_dirs = {}
    _index.codex = None
    _index.codex_root = ""
    _index.codex_lookups = 0


_once = threading.local()  # .depth > 0 while this thread is inside scan_once()


@contextlib.contextmanager
def scan_once(cfg: Config) -> Iterator[None]:
    """One scan of the project folders for a whole batch of lookups (`ls`, `top`).

    A uuid with no transcript is the NORMAL case for dormant and broken mappings, and every such
    miss re-listed the project folders (`_scan_projects` x168 for one `cct ls --json`: 171k
    `DirEntry.stat` calls, 0.5 s) and globbed every other account root. Inside this context the
    index is built ONCE on entry (for the default root and every other account root) and a miss is
    final. Outside it nothing changes, so the freshness-sensitive callers (post-spawn resolve,
    phantom detection) keep re-listing. A transcript created DURING one batch can be missing from
    that one answer. Nests; per thread.
    """
    base = cfg.projects_dir
    fresh = _index.paths is None or _index.root != base  # (a roster build drops the index on entry)
    paths: dict[str, str] = {} if _index.paths is None or fresh else _index.paths
    if fresh:
        _index.dirs = {}
        _index.root = base
    _index.paths = paths
    if fresh or getattr(_once, "depth", 0) == 0:
        _scan_projects(base, paths, _index.dirs)
    for other in account_roots(cfg)[1:]:
        if other not in _index.others:
            _other_index(other)
    if not getattr(_once, "depth", 0):
        _once.roots = {}  # account_roots() answers for this batch: one glob, not one per lookup
    _once.depth = getattr(_once, "depth", 0) + 1
    try:
        yield
    finally:
        _once.depth -= 1
        if not _once.depth:
            _once.roots = {}


def expect_lookups(claude: int, codex: int = 0) -> None:
    """Tell the index a roster is about to resolve this many claude / codex mappings.

    The lazy threshold exists so ONE lookup (`cct send`) never pays for an index; a roster
    that already knows it will ask >= ``_INDEX_AFTER`` times pays the glob for each of the
    first 31 asks for nothing (31 globs = 0.11 s claude + 0.09 s codex on host-a). Counting the
    asks up front builds the index on the first one; answers are identical, because an index
    miss or stale hit falls through exactly as before.
    """
    _index.lookups += claude
    _index.codex_lookups += codex


def account_roots(cfg: Config) -> list[str]:
    """Every projects tree a claude session on this host may live in, DEFAULT FIRST.

    TRL (two-readers drift, OPEN-ISSUES #2): a session on a non-default account writes under
    `<claude_dir>-<x>/projects`. On host-a-os that is a SYMLINK to the default tree, so every
    lookup "worked"; on any box where it is a real directory, every reader that asked only the
    default tree called the session "missing". The roots are realpath-deduped so the symlink
    box yields the one tree it has, and the default stays first so the common case costs what
    it always did.
    """
    key = (cfg.projects_dir, cfg.claude_dir)
    if getattr(_once, "depth", 0) and key in _once.roots:  # inside scan_once(): asked already
        return list(_once.roots[key])
    roots = [os.path.realpath(cfg.projects_dir)]
    for acct_home in sorted(glob.glob(cfg.claude_dir + "-*")):  # <claude_dir>-<x>: an account
        p = os.path.realpath(os.path.join(acct_home, "projects"))
        if os.path.isdir(p) and p not in roots:
            roots.append(p)
    if getattr(_once, "depth", 0):
        _once.roots[key] = tuple(roots)
    return roots


def _lookup_other(base: str, uuid: str) -> str | None:
    """find_transcript's index-or-glob, for one NON-default root (its own index entry)."""
    idx = _index.others.get(base)
    if idx is None and _index.lookups >= _INDEX_AFTER:
        idx = _other_index(base)
    elif idx is not None and not getattr(_once, "depth", 0):
        _scan_projects(base, idx, _index.other_dirs.setdefault(base, {}))  # changed dirs only
    if idx is not None:
        hit = idx.get(uuid)
        if hit and os.path.exists(hit):  # a snapshot entry must still exist, as below
            return hit
        if getattr(_once, "depth", 0):  # scan_once() built this index a moment ago: no glob
            return None
    return _newest(glob.glob(os.path.join(base, "*", uuid + ".jsonl")))


def _newest(paths: list[str]) -> str | None:
    return max(paths, key=_mtime) if paths else None


_MTIME_TICK_NS = 2_000_000_000  # above any filesystem's timestamp granularity (HFS+ is 1 s)


def _list_project_dir(path: str, idx: dict[str, str]) -> None:
    """Add one project dir's ``<uuid>.jsonl`` entries to ``idx`` (the newest copy wins)."""
    with os.scandir(path) as inner:
        for f in inner:
            if f.name.endswith(".jsonl"):
                seen = idx.setdefault(f.name[:-6], f.path)
                if seen != f.path and _mtime(f.path) > _mtime(seen):  # stats on a collision only
                    idx[f.name[:-6]] = f.path


def _scan_projects(base: str, idx: dict[str, str], dirs: dict[str, int]) -> None:
    """List every project dir under ``base`` that is new or whose mtime moved since ``dirs``.

    The mtime is read BEFORE the listing, so a file created while we list leaves the dir looking
    changed to the next scan, never silently covered. A dir touched within ``_MTIME_TICK_NS`` of
    now is recorded as -1 (always re-listed): filesystem timestamps are coarse, so a file made in
    the same tick AFTER our listing would leave the mtime unchanged and be missed (the racy-git
    case). An unreadable store adds nothing.
    """
    try:
        now = time.time_ns()
        for d in os.scandir(base):
            if not d.is_dir():
                continue
            mt = d.stat().st_mtime_ns
            if dirs.get(d.path) != mt:
                dirs[d.path] = mt if now - mt > _MTIME_TICK_NS else -1
                _list_project_dir(d.path, idx)
    except OSError:
        return


def _other_index(base: str) -> dict[str, str]:
    """Build the index of a non-default account root and remember it, with its folder mtimes."""
    _index.other_dirs[base] = {}
    idx = _index.others[base] = _build_path_index(base, _index.other_dirs[base])
    return idx


def _build_path_index(base: str, dirs: dict[str, int] | None = None) -> dict[str, str]:
    """One scandir pass over the store: uuid -> newest path. 36,634 entries in ~40 ms."""
    idx: dict[str, str] = {}
    _scan_projects(base, idx, {} if dirs is None else dirs)
    return idx


def find_transcript(cfg: Config, uuid: str, root: str = "") -> str | None:
    """The transcript file for this uuid, or None; the NEWEST copy when several trees hold one.

    A session on a non-default account writes under its own config home, but a copy of an old
    state of it can sit in the default tree (a migration's rsync left a stale 104 MB copy of
    ops-master's session in ~/.claude while the live one grew in ~/.claude-b): the first hit
    in the default tree won, `payload_ran` read the dead file, and every send to the agent said
    rc 5 for a day although it ran. ``root`` as in transcript_path (a named root is never second
    guessed).
    """
    first = _find_first(cfg, uuid, root)
    if first is None and not root:
        fake = os.path.join(fake_home(cfg.cct_dir), "projects")
        return _lookup_other(fake, uuid) if os.path.isdir(fake) else None
    if root or first is None:
        return first
    best, best_t = first, _mtime(first)
    for other in account_roots(cfg):
        hit = _lookup_other(other, uuid) if other != os.path.realpath(cfg.projects_dir) else None
        if hit and hit != best and _mtime(hit) > best_t:
            best, best_t = hit, _mtime(hit)
    return best


def _mtime(path: str) -> float:
    try:
        return os.stat(path).st_mtime
    except OSError:
        return 0.0


def _find_first(cfg: Config, uuid: str, root: str = "") -> str | None:
    """Any transcript file for this uuid, or None. ``root`` as in transcript_path.

    The signature is unchanged and no caller changed (14 product call sites in 11 modules):
    the index lives BEHIND it. A miss or a stale entry falls through to the targeted glob
    before returning None, which is what keeps the freshness-sensitive callers correct --
    registry phantom detection and the post-spawn resolve both ask about a transcript created
    seconds ago, after any index for this build was taken.
    """
    base = root or cfg.projects_dir
    if _index.paths is None or _index.root != base:
        _index.lookups += 1
        if _index.lookups >= _INDEX_AFTER:
            _index.dirs = {}
            _index.paths, _index.root = {}, base
            _scan_projects(base, _index.paths, _index.dirs)
    if _index.paths is not None and _index.root == base:
        # A new file (or a newer copy of one already indexed) can only sit in a dir that is new
        # or whose mtime moved, so re-list those BEFORE a hit is trusted: a long-lived process
        # must not go on answering with the old copy. This replaces a glob over EVERY project dir
        # per miss (143 misses = 0.8 s of an `ls --all --json`) without losing freshness.
        if not getattr(
            _once, "depth", 0
        ):  # inside scan_once() the index was just built: it is final
            _scan_projects(base, _index.paths, _index.dirs)
        hit = _index.paths.get(uuid)
        # os.path.exists, not a bare hit: a file deleted since it was listed must not resolve.
        if hit and os.path.exists(hit):
            return hit
        hits: list[str] = []
    else:
        hits = glob.glob(os.path.join(base, "*", uuid + ".jsonl"))
    if hits or root:
        return _newest(hits)
    # TRL: no caller-named root and not in the default tree -> every other account root
    for other in account_roots(cfg)[1:]:
        hit = _lookup_other(other, uuid)
        if hit:
            return hit
    return None


_CODEX_UUID_LEN = 36  # a rollout is ``rollout-<timestamp>-<uuid>.jsonl``
_CODEX_ROLLOUT_PREFIX = "rollout-"  # ... and is NAMED that way: how the tail readers tell a
# rollout from a claude transcript (``<uuid>.jsonl``) without opening it


def _build_codex_index(root: str) -> dict[str, str]:
    """One walk of ``<root>/sessions/Y/M/D``: uuid -> rollout path (``<uuid>`` = last 36 chars)."""
    idx: dict[str, str] = {}
    for jf in glob.glob(os.path.join(root, "sessions", "*", "*", "*", "rollout-*.jsonl")):
        idx.setdefault(os.path.basename(jf)[-(_CODEX_UUID_LEN + 6) : -6], jf)
    return idx


def codex_rollout(cfg: Config, uuid: str) -> str | None:
    """The codex rollout file for a conversation uuid, or None. Its uuid is IN THE FILENAME.

    A roster asks once per codex mapping, and each ask globbed the whole sessions tree (86
    asks = 1.26 s on host-a). After ``_INDEX_AFTER`` asks in one roster build the tree is walked
    ONCE into an index (dropped by ``invalidate_path_index``, never process-lifetime); a hit
    that no longer exists, or a miss, still falls through to the targeted glob, so a rollout
    created seconds ago resolves exactly as before.
    """
    if _index.codex is None or _index.codex_root != cfg.codex_dir:
        _index.codex_lookups += 1
        if _index.codex_lookups >= _INDEX_AFTER:
            _index.codex, _index.codex_root = _build_codex_index(cfg.codex_dir), cfg.codex_dir
    if _index.codex is not None and _index.codex_root == cfg.codex_dir:
        hit = _index.codex.get(uuid)
        if hit and os.path.isfile(hit):
            return hit
    hits = glob.glob(
        os.path.join(cfg.codex_dir, "sessions", "*", "*", "*", f"rollout-*-{uuid}.jsonl")
    )
    return hits[0] if hits else None


def has_store(engine_name: str) -> bool:
    """Whether this engine keeps a per-session transcript cct can find.

    Anything unknown keeps none we can address, so a reader must say "no store", never "missing"
    -- the OPEN-ISSUES #2 lie ("36 agy/opencode rows called missing"). opencode's shared db is
    readable only for a resolved, non-private row (`opencodeid.can_prove`): a None from `locate`
    is "did not look" there, so a caller judging ABSENCE must ask that first.
    """
    return engine_name in ("claude", "dummy", "codex", "vibe", "opencode")


_VIBE_META = "meta.json"


def vibe_store(cfg: Config, uuid: str) -> str | None:
    """The `meta.json` of vibe's session dir for `uuid`, or None. The dir NAME is the pinned id.

    Vibe keeps one dir per session (`$VIBE_HOME/logs/session/unified/<id>/`, measured on 3.2.3):
    `journal/*.jsonl` (the command log: a send is a `turn/start` record), `chunks/*.json` (the
    messages) and `meta.json`. `meta.json` stands for the dir wherever a transcript FILE is wanted.
    """
    root = cfg.env.get("VIBE_HOME") or os.path.join(cfg.home, ".vibe")  # read-only: never written
    meta = os.path.join(root, "logs", "session", "unified", uuid, _VIBE_META)
    return meta if os.path.isfile(meta) else None


_VIBE_JOURNAL_TAIL = 512 * 1024


def vibe_callbacks(meta: str) -> tuple[dict[str, Any] | None, dict[str, str]]:
    """(the OPEN approval, {callback id: decision}) from the tail of vibe's journal.

    Measured on Vibe 3.2.3: a permission dialog is a `callback_registered` record of kind
    `approval` (`callback_id`, `routing.detail.choices`, `routing.detail.effect.input.command`),
    and answering it appends a `callback_resolved` record with the same id and
    `result.output.decision.type` (`approve` / `deny`). Open = the newest registered approval whose
    id has no resolved record. The snapshot in `projection-state.json` does NOT show it (it moves
    at turn boundaries), so the journal is the only live source.
    """
    reg: dict[str, dict[str, Any]] = {}
    done: dict[str, str] = {}
    for jf in sorted(glob.glob(os.path.join(os.path.dirname(meta), "journal", "*.jsonl")))[-2:]:
        try:
            with open(jf, "rb") as fh:
                size = os.fstat(fh.fileno()).st_size
                fh.seek(max(0, size - _VIBE_JOURNAL_TAIL))
                raw = fh.read().decode("utf-8", "replace")
        except OSError:
            continue
        for line in raw.splitlines():
            if "callback_" not in line:
                continue
            try:
                rec = json.loads(line)
                pl = rec["payload"]
                if rec.get("type") == "callback_registered" and pl.get("kind") == "approval":
                    detail = pl["routing"]["detail"]
                    reg[pl["callback_id"]] = {
                        "id": pl["callback_id"],
                        "tool": str(detail["effect"].get("toolName") or ""),
                        "command": str((detail["effect"].get("input") or {}).get("command") or ""),
                        "choices": [str(c) for c in detail["choices"]],
                    }
                elif rec.get("type") == "callback_resolved":
                    done[pl["callback_id"]] = str(pl["result"]["output"]["decision"]["type"])
            except (ValueError, KeyError, TypeError, AttributeError):
                continue  # a torn first line of the tail, or a record of another shape
    still = [r for cid, r in reg.items() if cid not in done]
    return (still[-1] if still else None), done


def _vibe_context(meta: str) -> int | None:
    """Prompt tokens of the vibe session's newest COMPLETED turn, None when unknown.

    `CURRENT` names the generation whose `projection-state.json` holds `snapshot.session.
    contextUsage` (what the provider reported for the last request; it moves at turn boundaries,
    not mid-turn). A missing or unreadable file is unknown, never zero.
    """
    d = os.path.dirname(meta)
    try:
        with open(os.path.join(d, "CURRENT"), encoding="utf-8") as fh:
            gen = str(json.load(fh)["generation"])
        with open(
            os.path.join(d, "generations", gen, "projection-state.json"), encoding="utf-8"
        ) as fh:
            use = json.load(fh)["snapshot"]["session"]["contextUsage"]
        return int(use["inputTokens"]) or None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _vibe_ran(meta: str, want: str, since: float) -> bool:
    """True when `want` is a user message of the vibe session dir of `meta`, newer than `since`.

    Two places hold it and neither is enough alone: the journal has it the instant vibe takes the
    turn (a `turn/start` record, no clock: its file's mtime stands in), and the chunks keep it with
    a `createdAt` (ms) once the turn is checkpointed, after which the journal may rotate.
    """
    d = os.path.dirname(meta)
    for jf in sorted(glob.glob(os.path.join(d, "journal", "*.jsonl")))[-2:]:
        try:
            if since and os.path.getmtime(jf) < since:
                continue
            with open(jf, encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if "turn/start" not in line:
                        continue
                    params = json.loads(line).get("payload", {}).get("params") or {}
                    text = " ".join(str(b.get("text", "")) for b in params.get("message") or [])
                    if want in text:
                        return True
        except (OSError, ValueError, AttributeError):
            continue
    for cf in sorted(glob.glob(os.path.join(d, "chunks", "*.json")), key=_mtime)[-4:]:
        try:
            with open(cf, encoding="utf-8") as fh:
                items = json.load(fh)
            for it in items:
                if it.get("role") != "user" or (it.get("createdAt") or 0) / 1000 < since:
                    continue
                if want in " ".join(str(b.get("text", "")) for b in it.get("content") or []):
                    return True
        except (OSError, ValueError, AttributeError, TypeError):
            continue
    return False


def _at_cwd(cfg: Config, m: dict[str, Any] | None, uuid: str) -> str | None:
    """The copy under the project key of the mapping's OWN cwd, when it exists (else None).

    `cct move` leaves the same transcript under several project keys on the target (the original
    key and the key of the target cwd). The engine resumes in the mapping's cwd and appends to
    THAT copy only, but the uuid lookup returns whichever copy the index or glob met first: a
    send then verified against the dead twin, never saw its payload and answered rc 5 after the
    whole verify window although the agent had run it (the guard's move apply 7 s -> 49 s: the
    move's own probe waits 15 s polls on that rc 5). The cwd's key is the live one.
    """
    cwd = str((m or {}).get("cwd") or "")
    if not cwd:
        return None
    hits = [
        p
        for r in account_roots(cfg)
        if os.path.isfile(p := transcript_path(cfg, cwd, uuid, root=r))
    ]
    return max(hits, key=_mtime) if hits else None


def locate(cfg: Config, m: dict[str, Any] | None, *, memo: Memo = None) -> str | None:
    """THE transcript of a mapping row: engine-aware, roll-chain-aware, account-aware.

    One function because six readers had derived "the same" answer differently (OPEN-ISSUES
    #2, TRL): only resolve/recency/revive followed the roll chain, so after a roll the send
    verifier read the dead file and could re-type a delivered message, and a dormant rolled
    session whose old file was pruned listed as "broken" while `cct <name>` would resume it.
    The ladder: no uuid -> None; codex -> its rollout; an engine with no store -> None; else
    the TERMINAL file of the chain, falling back to the stored uuid's file when the terminal's
    has been pruned (the pre-roll file still names the session).
    """
    uuid = str((m or {}).get("uuid") or "").strip()
    if not uuid:
        return None
    eng = str((m or {}).get("engine") or "claude")
    if eng == "codex":
        return codex_rollout(cfg, uuid)
    if eng in ("vibe", "opencode"):  # not a transcript tree: each has its own lookup
        return vibe_store(cfg, uuid) if eng == "vibe" else opencodeid.session_handle(cfg, m)
    if not has_store(eng):
        return None
    terminal, _hops = terminal_uuid(cfg, uuid, memo=memo)
    jf = _at_cwd(cfg, m, terminal) or find_transcript(cfg, terminal)
    if jf or terminal == uuid:
        return jf
    return find_transcript(cfg, uuid)


# ── HOT: incremental readers ─────────────────────────────────────────────────
# Every verify tick (0.2 s) re-parsed the WHOLE transcript -- `payload_ran`, `queue_events`
# and `user_line_count` each from byte 0 -- and the monitor re-scanned every claude session's
# file for its title on every pass. Transcripts reach tens of MB (one of 306 MB in a live
# store), so the cost was O(file) per tick where the question is O(new bytes). A transcript
# is APPEND-ONLY and every answer these readers give is MONOTONE under append (a payload that
# ran stays run, a count only grows, the newest title is the last one appended), so each
# reader keeps, per process, the byte offset it has already consumed and parses only what
# the engine wrote since. Rotation and truncation (a new inode, or a file shorter than the
# offset) reset the state, and a torn last line (the engine mid-write) is left for the next
# read, never consumed.
@dataclasses.dataclass
class _Inc:
    """One reader's position in one file, plus whatever it has accumulated so far."""

    ino: int = -1
    mtime_ns: int = -1
    offset: int = 0
    acc: Any = None


_INC: dict[tuple[str, ...], _Inc] = {}


def invalidate_incremental() -> None:
    """Drop every incremental reader's state (tests; a roster rebuild has no need to)."""
    _INC.clear()


# One read of a reader's unread region. A FIRST look at a file is the whole file, and the
# send path takes one per reader per process: a 137 MB transcript read in one piece, decoded
# and split was 860 MB of peak RSS and 3.7 CPU-s per `cct send` (measured, cct-master's file,
# 453 sends a day), because bytes + str + the list of lines were all alive at once. A region
# is now walked in pieces of this size and only the lines a reader can use are decoded.
_CHUNK = 1 << 22


def _read_new(
    jf: str, key: tuple[str, ...], fresh: Callable[[], Any], needle: bytes = b""
) -> tuple[_Inc, Iterator[str]]:
    """The reader state for (jf, key) and the COMPLETE lines appended since it last looked.

    `fresh()` builds the accumulator for a file seen for the first time (or seen again after
    rotation/truncation, when everything is re-read from byte 0). Raises OSError as open()
    does; callers keep their own "unreadable means" semantics.

    The lines come LAZILY, a chunk of the file at a time, and `needle` (ASCII, no newline)
    drops every line that does not contain it BEFORE it is decoded. It IS the reader's
    cheap pre-filter (formerly `if '"user"' not in line: continue` in each reader): a line
    without it is never handed out, so the reader does not test for it again.
    """
    st = _INC.get(key)
    with open(jf, "rb") as fh:
        fst = os.fstat(fh.fileno())
        size = fh.seek(0, os.SEEK_END)
    # Reset on a new inode, a shorter file, or a same-length REWRITE (mtime moved while
    # nothing was appended): the consumed prefix is no longer the prefix that was read.
    if (
        st is None
        or st.ino != fst.st_ino
        or size < st.offset
        or (size == st.offset and fst.st_mtime_ns != st.mtime_ns)
    ):
        st = _INC[key] = _Inc(ino=fst.st_ino, mtime_ns=fst.st_mtime_ns, offset=0, acc=fresh())
    st.mtime_ns = fst.st_mtime_ns
    return st, _new_lines(jf, st, size, needle)


def _new_lines(jf: str, st: _Inc, size: int, needle: bytes) -> Iterator[str]:
    """The complete lines of ``jf[st.offset:size]`` (those holding `needle`), a chunk at a time.

    `st.offset` moves past a chunk's lines as they are handed out; a torn last line (the
    engine mid-write) is never consumed. The file is opened HERE, not by `_read_new`, so a
    reader that returns without looking (a sticky answer) holds nothing open; a path that has
    become another file in between yields nothing and is re-read from byte 0 by the next call.
    """
    if size <= st.offset:
        return
    try:
        fh = open(jf, "rb")  # noqa: SIM115 — closed by the `with` below
    except OSError:
        return  # gone since `_read_new` looked: nothing to consume
    with fh:
        if os.fstat(fh.fileno()).st_ino != st.ino:
            return
        fh.seek(st.offset)
        left, carry = size - st.offset, b""
        while left > 0:
            data = fh.read(min(_CHUNK, left))
            if not data:
                return  # truncated under us: the next call sees a shorter file and resets
            left -= len(data)
            buf = carry + data
            cut = buf.rfind(b"\n")
            if cut < 0:
                carry = buf  # one line longer than a chunk: keep reading until it ends
                continue
            carry = buf[cut + 1 :]
            st.offset += cut + 1
            yield from _lines_with(buf, cut, needle)


def _lines_with(buf: bytes, cut: int, needle: bytes) -> Iterator[str]:
    """Decoded lines of ``buf[:cut]`` (``buf[cut]`` is its last newline) that hold `needle`."""
    if not needle:
        for raw in buf[:cut].split(b"\n"):
            yield raw.decode("utf-8", "replace")
        return
    pos = 0
    while (hit := buf.find(needle, pos, cut)) >= 0:
        nl = buf.rfind(b"\n", pos, hit)
        start = pos if nl < 0 else nl + 1
        end = buf.find(b"\n", hit, cut)
        if end < 0:
            end = cut
        yield buf[start:end].decode("utf-8", "replace")
        pos = end + 1


def _apply_scan_lines(
    lines: Iterable[str], title: str | None, sid: str | None, cwd: str | None
) -> tuple[str | None, str | None, str | None]:
    """Fold transcript lines into (newest customTitle, its sessionId, first cwd)."""
    for line in lines:
        if '"custom-title"' in line:
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if d.get("type") == "custom-title":
                title, sid = d.get("customTitle"), d.get("sessionId")
        elif cwd is None and '"cwd"' in line:
            try:
                d = json.loads(line)
            except ValueError:
                continue
            cwd = d.get("cwd")
    return title, sid, cwd


def _scan_resume(
    jf: str, prev: list[Any] | None
) -> tuple[str | None, str | None, str | None, int, int]:
    """Scan `jf` for (title, sid, cwd) and also return (inode, offset consumed).

    `prev` is a cached [ino, offset, title, sid, cwd]: when the file is the same inode and has
    only GROWN, only the appended complete lines are read (a transcript is append-only), so a
    live agent's multi-MB transcript costs its new bytes, not a full re-read per `cct ls`.
    A new inode, or a file shorter than the consumed prefix, is scanned from byte 0.
    """
    with open(jf, "rb") as fh:
        ino = os.fstat(fh.fileno()).st_ino
        size = fh.seek(0, os.SEEK_END)
        title = sid = cwd = None
        offset = 0
        if prev is not None and prev[0] == ino and prev[1] <= size:
            offset, title, sid, cwd = prev[1], prev[2], prev[3], prev[4]
        fh.seek(offset)
        chunk = fh.read(size - offset)
    cut = chunk.rfind(b"\n")
    if cut < 0:
        return title, sid, cwd, ino, offset
    lines = chunk[:cut].decode("utf-8", "replace").split("\n")
    title, sid, cwd = _apply_scan_lines(lines, title, sid, cwd)
    return title, sid, cwd, ino, offset + cut + 1


def scan_transcript(jf: str) -> tuple[str | None, str | None, str | None]:
    """(newest customTitle, sessionId, first cwd) of one transcript. Incremental (HOT)."""
    try:
        st, lines = _read_new(jf, (jf, "scan"), lambda: [None, None, None])
    except OSError:
        return None, None, None
    title, sid, cwd = _apply_scan_lines(lines, *st.acc)
    st.acc = [title, sid, cwd]
    return title, sid, cwd


def find_by_title(cfg: Config, want: str) -> list[tuple[float, str, str | None, str]]:
    """All transcripts whose newest customTitle == want, newest first: [(mtime, uuid, cwd, jf)].

    The caller enforces the fork guard (RES-08: 2+ matches refuse, never guess) and derives
    the resume cwd via derive_resume_cwd (RSM-14).
    """
    matches: list[tuple[float, str, str | None, str]] = []
    for jf, (mt, title, sid, cwd) in title_index(cfg).items():
        if title == want:
            matches.append((mt, sid or os.path.basename(jf)[:-6], cwd, jf))
    matches.sort(key=lambda m: m[0], reverse=True)
    return matches


def _title_index_path(cfg: Config) -> str:
    return os.path.join(cfg.cct_dir, "cache", "title-index.json")


def _transcript_stats(base: str) -> Iterator[tuple[str, os.stat_result]]:
    """``(path, stat)`` for every ``<base>/*/*.jsonl`` that can be stat'd, via scandir.

    One directory read per project dir instead of a glob (45k joins + pattern matches); a
    dangling symlink or a file that vanishes mid-walk is skipped, as the glob+stat loop did.
    """
    try:
        projects = [d.path for d in os.scandir(base) if not d.name.startswith(".") and d.is_dir()]
    except OSError:
        return
    for pdir in projects:
        try:
            with os.scandir(pdir) as it:
                entries = [
                    e for e in it if e.name.endswith(".jsonl") and not e.name.startswith(".")
                ]
        except OSError:
            continue
        for e in entries:
            try:
                yield e.path, os.stat(e.path)
            except OSError:  # noqa: PERF203 — a dangling link or a vanished file, per entry
                continue


def title_index(cfg: Config) -> dict[str, tuple[float, str | None, str | None, str | None]]:
    """{jf: (mtime, newest title, sessionId, cwd)} for every transcript in the default tree.

    PERSISTED (HOT): `cct <name>` for a name with no record scanned every transcript in the
    store -- 36k files, 4.5 GB -- on every call, even for a typo the near-miss guard was about
    to refuse. The index lives at <cct_dir>/cache/title-index.json keyed by path with the
    (mtime, size) it was scanned at: an unchanged file costs one stat, a changed one is
    re-scanned (incrementally where this process has seen it), a vanished one is dropped. A
    missing or corrupt cache is an empty one, never an error, and the rewrite is atomic.

    BLOCKING: it returns only when every file is indexed. The roster (`cct ls`) must never wait
    minutes for a cold store, so it calls ``title_index_partial`` instead.
    """
    return _title_index(cfg, None, 0)[0]


# `cct ls` scans at most this many new/changed files inline; a bigger backlog (a cold or
# long-unused index: 419 s measured on a 50k store at load 70) goes to the detached builder.
_INLINE_SCAN_MAX = 200
_CHECKPOINT_EVERY = 4000  # the builder saves progress this often, so `ls` shows N/M advancing


def title_index_partial(
    cfg: Config, budget: int = _INLINE_SCAN_MAX
) -> tuple[dict[str, tuple[float, str | None, str | None, str | None]], int, int]:
    """``(index so far, files still to scan, total files)``, scanning at most ``budget`` inline.

    Files beyond the budget keep their STALE cached row (or are absent when never indexed) and
    count as pending; the caller starts ``build_index`` in the background and says so.
    """
    return _title_index(cfg, budget, 0)


def _title_index(
    cfg: Config, budget: int | None, checkpoint: int
) -> tuple[dict[str, tuple[float, str | None, str | None, str | None]], int, int]:
    path = _title_index_path(cfg)
    raw = read_json(path, default={})
    cached: dict[str, list[Any]] = raw if isinstance(raw, dict) else {}
    out: dict[str, tuple[float, str | None, str | None, str | None]] = {}
    fresh: dict[str, list[Any]] = {}
    changed = False
    scanned = pending = total = 0
    for jf, stt in _transcript_stats(cfg.projects_dir):
        total += 1
        key = [stt.st_mtime, stt.st_size]
        ent = cached.get(jf)
        if isinstance(ent, list) and len(ent) in (5, 7) and ent[:2] == key:
            fresh[jf] = ent
        elif budget is not None and scanned >= budget:
            pending += 1  # left for the builder; a stale row (if any) keeps answering meanwhile
            if isinstance(ent, list) and len(ent) in (5, 7):
                fresh[jf] = ent
            else:
                continue
        else:
            # resume only a file that GREW (same size or smaller = a rewrite: full re-scan)
            prev = None
            if isinstance(ent, list) and len(ent) == 7 and stt.st_size > ent[1]:
                prev = [ent[5], ent[6], ent[2], ent[3], ent[4]]
            try:
                title, sid, cwd, ino, off = _scan_resume(jf, prev)
            except OSError:
                title = sid = cwd = None
                ino = off = 0
            fresh[jf] = [*key, title, sid, cwd, ino, off]
            changed = True
            scanned += 1
            if checkpoint and scanned % checkpoint == 0:
                with contextlib.suppress(OSError):
                    write_json_atomic(path, {**cached, **fresh})
        out[jf] = (fresh[jf][0], fresh[jf][2], fresh[jf][3], fresh[jf][4])
    if changed or set(fresh) != set(cached):
        with contextlib.suppress(OSError):
            write_json_atomic(path, fresh)
    return out, pending, total


def _builder_lock_path(cfg: Config) -> str:
    return os.path.join(cfg.cct_dir, "cache", "title-index.lock")


def builder_running(cfg: Config) -> bool:
    """True iff a ``build_index`` holds the single-flight lock right now."""
    privdirs.makedirs(os.path.dirname(_builder_lock_path(cfg)))
    with open(_builder_lock_path(cfg), "a") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True
    return False


def build_index(cfg: Config) -> bool:
    """The detached builder body: fill the index completely, SINGLE-FLIGHT.

    Returns False without doing anything when another builder holds the lock (the flock dies
    with its process, so a crashed builder never wedges the next one). Saves a checkpoint
    every ``_CHECKPOINT_EVERY`` files, so an interrupted build resumes where it stopped.
    """
    privdirs.makedirs(os.path.dirname(_builder_lock_path(cfg)))
    with open(_builder_lock_path(cfg), "a") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return False
        _title_index(cfg, None, _CHECKPOINT_EVERY)
    return True


def derive_resume_cwd(cfg: Config, jf: str, cwd_field: str | None) -> str:
    """The cwd `--resume` must run from (RSM-14).

    With a recorded cwd, the ancestor walk; without one, decode the transcript's encoded
    parent-dir name against real candidate dirs. The encoding is LOSSY (my.app, my_app and
    my-app collide), so 0 or 2+ candidates REFUSE; newest-transcript-wins is forbidden.
    """
    from .errors import failed

    if cwd_field:
        return resume_cwd_for(jf, cwd_field)
    pdir = os.path.basename(os.path.dirname(jf))
    universe = {cfg.agent_root, cfg.home}
    # BOTH DEPTHS (reviewer F3's milder twin). The depth-1 listing sees ORG FOLDERS after the
    # reorg, so a project that moved under one was not a candidate at all and this refused with
    # "pass --cwd" for a path it could have decoded. Expanding only the ORG folders' children,
    # the same rule `adopt._in_scope` uses, keeps a non-org parking directory out of the set.
    # Adding candidates is safe in one direction only, and it is this one: more candidates can
    # turn a refusal into the single match, and 2+ still refuses rather than guessing.
    try:
        from . import orgs as orgs_mod

        folders = orgs_mod.folders(cfg)
        for d in os.listdir(cfg.agent_root):
            top = os.path.join(cfg.agent_root, d)
            universe.add(top)
            if d in folders:
                universe.update(os.path.join(top, c) for c in os.listdir(top))
    except OSError:
        pass
    from . import mapping as mapping_mod

    listing = mapping_mod.load_all_listing(cfg)  # ONE query, not one SQLite open per name
    for n in listing:  # its keys are the active names: no second read of the table
        m = listing.get(n)
        if m and m.get("cwd"):
            universe.add(m["cwd"])
    candidates = sorted(p for p in universe if os.path.isdir(p) and encode(p) == pdir)
    if len(candidates) == 1:
        return candidates[0]
    if not candidates:
        raise failed(
            f"cct: cannot derive a working dir for transcript {os.path.basename(jf)} "
            f"(no cwd record; no known dir encodes to '{pdir}'). "
            f"Fix: pass --cwd <path> explicitly."
        )
    raise failed(
        f"cct: ENCODING COLLISION — {len(candidates)} dirs encode to '{pdir}': "
        f"{', '.join(candidates)}. The [/._]->- encoding is lossy and guessing "
        f"would resume in the wrong dir; refusing. Fix: pass --cwd <path>."
    )


def _preview_of(recs: list[str], maxlen: int) -> str | None:
    """The newest usable message text among `recs`, or None if the window holds none."""
    for line in reversed(recs):
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if d.get("type") not in ("user", "assistant"):
            continue
        content = (d.get("message") or {}).get("content")
        if isinstance(content, list):
            content = " ".join(b.get("text", "") for b in content if isinstance(b, dict))
        if not isinstance(content, str) or not content.strip():
            continue
        text = " ".join(content.split())
        return text[: maxlen - 1] + "…" if len(text) > maxlen else text
    return None


def last_message_preview(jf: str, maxlen: int = 60) -> str:
    """Last user/assistant message content, one line, truncated (ADP-02).

    TAIL BY BYTES, doubling (HOT): `readlines()[-200:]` read the whole file to keep 200
    lines; the last message is almost always inside the final 64 KiB, and a window that grows
    until a USABLE message is found (parsed, not pattern-matched -- tool_result blocks and
    blank bodies also say "message") keeps the cost O(distance to it), as last_activity_epoch.
    """
    try:
        with open(jf, "rb") as fh:
            size = fh.seek(0, os.SEEK_END)
            win = _TAIL_BYTES
            while True:
                start = max(0, size - win)
                fh.seek(start)
                raw = fh.read().split(b"\n")
                if start:
                    del raw[0]  # window opened mid-record
                found = _preview_of([x.decode("utf-8", "ignore") for x in raw], maxlen)
                if found is not None or start == 0:
                    return found or ""
                win *= 2
    except OSError:
        return ""


def _iso_epoch(ts: object) -> float | None:
    """Epoch seconds for a transcript ISO-8601 timestamp ('…Z'), None if unparseable."""
    if not isinstance(ts, str) or not ts:
        return None
    from datetime import datetime

    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


# Shared with inbox/outbox health readers; keep the private spelling for existing callers.
iso_epoch = _iso_epoch


def last_error_epoch(jf: str) -> float | None:
    """Epoch of the newest error-shaped record, else None.

    Claude flags its API-error records with isApiErrorMessage (401, usage cap, rate limit);
    a codex rollout records a FAILED TURN instead — an ``error`` event, or a ``task_complete``
    carrying an error (the two shapes ``chat`` renders; G16: without this, a resumed codex pane
    replaying a usage-cap banner could never prove the replay, so it stayed capped forever).

    None also covers an unreadable file or unparseable timestamps; callers read "cannot
    prove it is replayed" as fresh.

    Incremental (HOT, #14): every send precheck and monitor pass that sees an error marker on
    the pane asked this, and each ask decoded the WHOLE transcript (0.8 s on a 314 MB one).
    The newest-timestamp fold is now carried per file by `_read_new`, so a repeat ask costs
    only the bytes appended since, and a line without the marker is never decoded.
    """
    if os.path.basename(jf).startswith(_CODEX_ROLLOUT_PREFIX):
        return _codex_last_error(jf)
    try:
        st, lines = _read_new(jf, (jf, "errors"), lambda: [None], b'"isApiErrorMessage"')
    except OSError:
        return None
    best: float | None = st.acc[0]
    for line in lines:
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if not isinstance(d, dict) or not d.get("isApiErrorMessage"):
            continue
        ts = _iso_epoch(d.get("timestamp"))
        if ts is not None and (best is None or ts > best):
            best = ts
    st.acc[0] = best
    return best


def _codex_last_error(jf: str) -> float | None:
    """`last_error_epoch` for a rollout: the newest failed-turn record's timestamp.

    The readable shapes (the same ones ``chat`` renders): an ``error`` event carrying
    ``message``, or a ``task_complete`` carrying ``error`` — a ``{message}`` dict on 0.174, a
    bare string on other versions. Incremental like the claude path (`_read_new`), keyed
    apart so the two needles never share an accumulator.
    """
    try:
        st, lines = _read_new(jf, (jf, "errors", "codex"), lambda: [None], b'"error"')
    except OSError:
        return None
    best: float | None = st.acc[0]
    for line in lines:
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if not isinstance(d, dict):
            continue
        payload = d.get("payload")
        if not isinstance(payload, dict):
            continue
        err = payload.get("message") if payload.get("type") == "error" else payload.get("error")
        msg = err.get("message") if isinstance(err, dict) else err
        if not (isinstance(msg, str) and msg.strip()):
            continue
        ts = _iso_epoch(d.get("timestamp"))
        if ts is not None and (best is None or ts > best):
            best = ts
    st.acc[0] = best
    return best


def time_gate_error(
    cfg: Config, m: dict[str, Any] | None, engine_name: str | None, state: str, tail: str
) -> str:
    """The ONE stale-pane time-gate for error states (DLG; send AND monitor).

    An error marker on the pane counts ONLY if it POSTDATES the session's current process
    start (mapping started_at): a resumed pane REPLAYS old scrollback. Proof source is the
    transcript's last error-shaped record; no transcript, no started_at or no error record
    is "cannot prove it is replayed", so the error is KEPT: never feed a dead agent.

    Codex is held to a stricter proof (G16, conservative): a live usage cap is not KNOWN to
    write a rollout record (no real capture exists; S8's live harness will confirm), so an
    old failed turn ALONE cannot prove the pane's cap banner is replayed. The un-cap needs
    positive evidence: a turn that COMPLETED after the newest error.
    """
    if state not in GATED_ERROR_STATES:
        return state
    started = float((m or {}).get("started_at") or 0)
    jf = locate(cfg, m)  # TRL: the terminal file, never a pre-roll one
    if not started or jf is None:
        return state  # cannot prove replay -> conservative refuse
    ts = last_error_epoch(jf)
    if ts is None or ts >= started:
        return state  # fresh (or unprovable) error -> refuse
    if os.path.basename(jf).startswith(_CODEX_ROLLOUT_PREFIX):
        ok = _codex_recovery_epoch(jf)
        if ok is None or ok <= ts:
            return state  # no completed turn after the error: the banner may be live
    from . import engines  # local: engines has no back-import; keep module load light

    return engines.classify(engine_name, tail, skip_errors=True)


def _codex_recovery_epoch(jf: str) -> float | None:
    """Epoch of a codex rollout's newest COMPLETED turn (a `task_complete` carrying no error).

    Positive evidence the agent worked PAST an older failed turn — what the G16 un-cap
    requires, since a live cap cannot be assumed to record anything. A `task_complete` with
    any truthy `error` is a failed turn, not a recovery. Incremental like `_codex_last_error`.
    """
    try:
        st, lines = _read_new(jf, (jf, "recovered", "codex"), lambda: [None], b'"task_complete"')
    except OSError:
        return None
    best: float | None = st.acc[0]
    for line in lines:
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if not isinstance(d, dict):
            continue
        payload = d.get("payload")
        if (
            not isinstance(payload, dict)
            or payload.get("type") != "task_complete"
            or payload.get("error")
        ):
            continue
        ts = _iso_epoch(d.get("timestamp"))
        if ts is not None and (best is None or ts > best):
            best = ts
    st.acc[0] = best
    return best


def _record_text(rec: dict[str, Any]) -> str:
    """The human-readable message text of a transcript record, '' if it has none.

    A `user` record is not necessarily a message (2012 of 2656 in one live transcript were
    tool_result blocks): only string content and `text` blocks count.
    """
    content = (rec.get("message") or {}).get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(
            b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text"
        )
    return ""


def _trimmed(payload: str) -> str:
    """The payload as the ENGINE records it: claude trims a submitted prompt's whitespace.

    A dash message typed with a trailing newline/space is typed whole, recorded trimmed, and an
    exact `payload in text` then never matches: rc 5 on a message that ran (measured: 20 of 57
    reconciled dash rc 5 rows were one character shorter in the transcript than as typed).
    """
    return payload.strip() or payload


def _codex_user_text(rec: dict[str, Any]) -> str:
    """The text of a codex rollout user message, '' for anything else.

    A codex rollout (`~/.codex/sessions/Y/M/D/rollout-*.jsonl`) has no top-level `user` record: the
    prompt is `{"type": "response_item", "payload": {"type": "message", "role": "user", "content":
    [{"type": "input_text", "text": ...}]}}`. Reading only the claude shape made every send to a
    codex agent end rc 5 after ~26 s although the turn ran in under a second (measured 8 of 8,
    exp-manager, codex 0.174.0).
    """
    pl = rec.get("payload")
    if not isinstance(pl, dict) or pl.get("type") != "message" or pl.get("role") != "user":
        return ""
    content = pl.get("content")
    if not isinstance(content, list):
        return ""
    return " ".join(
        b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "input_text"
    )


def _ran_text(rec: dict[str, Any]) -> str:
    """The text of a record that CAN be a delivery, '' for any other.

    A user message, or the `queued_command` attachment a message absorbed mid-turn becomes.
    """
    if rec.get("type") == "user":
        return _record_text(rec)
    if rec.get("type") == "response_item":
        return _codex_user_text(rec)
    att = rec.get("attachment")
    if rec.get("type") == "attachment" and isinstance(att, dict):
        prompt = att.get("prompt")
        if att.get("type") == "queued_command" and isinstance(prompt, str):
            return prompt
    return ""


def payload_ran(jf: str, payload: str, since: float = 0.0, until: float = 0.0) -> bool:
    """True when `payload` is in a user MESSAGE record newer than `since`, not after `until`.

    THE delivery ground truth (#15): our exact text in a real message, scoped by timestamp
    because recurring traffic repeats verbatim. `until` is the replay's ceiling (M22 B): a twin
    row's own evidence cannot be newer than the moment a replay typed its identical text.

    Two ways a delivered message looked unproven (2026-11-26: half the dash sends said rc 5
    on messages that ran): the engine records the prompt TRIMMED (`_trimmed`), and a message the
    target took mid-turn is recorded as a `queued_command` attachment, never as a user record.
    """
    want = _trimmed(payload)
    if os.path.basename(jf) == _VIBE_META:
        return _vibe_ran(jf, want, since)
    if jf.endswith(opencodeid.SUFFIX):
        return opencodeid.ran(jf, want, since, until)
    try:
        st, lines = _read_new(jf, (jf, "ran", payload, repr(since), repr(until)), lambda: False)
    except OSError:
        return False
    if st.acc:
        return True  # STICKY: a payload that ran stays run (append-only)
    for line in lines:
        if '"user"' not in line and "queued_command" not in line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        ts = _iso_epoch(rec.get("timestamp"))
        if since and (ts is None or ts < since):
            continue
        if until and (ts is None or ts > until):
            continue
        if want in _ran_text(rec):
            st.acc = True
            return True
    return False


def _pending_event(pending: dict[str, float], rec: dict[str, Any], ts: float) -> None:
    content = rec.get("content")
    if not isinstance(content, str) or not content:
        return
    op = rec.get("operation")
    if op == "enqueue":
        pending[content] = ts
    elif op == "remove":
        pending.pop(content, None)


def pending_queue(jf: str) -> list[float]:
    """Enqueue times of messages the transcript still holds, read-only (#146).

    Incremental like the verification readers. Dequeue alone is not proof of consumption
    (the turn can still fail to start); a real user message or remove closes the entry.
    Absorbed-mid-turn removes close it too. Re-enqueue starts a new age window.
    """
    try:
        st, lines = _read_new(jf, (jf, "pending-queue"), dict)
    except OSError:
        return []
    pending: dict[str, float] = st.acc
    for line in lines:
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        ts = _iso_epoch(rec.get("timestamp"))
        if ts is None:
            continue
        if rec.get("type") == "queue-operation":
            _pending_event(pending, rec, ts)
        elif rec.get("type") == "user":
            text = _record_text(rec)
            for payload, queued_at in list(pending.items()):
                if ts >= queued_at and payload in text:
                    del pending[payload]
    return list(pending.values())


# claude (measured on 2.1.325) records a submission that went in as a paste chip WRAPPED:
# `<pasted_content id="f56c">\n<text>\n</pasted_content id="f56c">`, plus whatever else was in
# the box around the chip. The id is repeated in the closing tag, which is what bounds a body.
_PASTE_WRAP = re.compile(
    r'<pasted_content id="([^"]*)">\n(.*?)\n</pasted_content id="\1">', re.DOTALL
)


def _queue_content_is(content: object, payload: str) -> bool:
    """Is this queue record OUR payload: the exact text, or the exact body of a paste wrapper?

    Exact equality alone made every long send to a BUSY pane invisible: claude queued it, the
    record said so, and `cct send` waited out the whole verify window and reported rc 5
    (measured 28-30 s per send, with the enqueue and its `absorbed_mid_turn` remove both in the
    transcript). The body must still equal the payload EXACTLY: a substring match would let a
    short payload claim another sender's queued message.
    """
    if content == payload or (isinstance(content, str) and content.strip() == payload.strip()):
        return True
    if not isinstance(content, str) or "<pasted_content" not in content:
        return False
    want = payload.strip("\n")
    return any(m.group(2).strip("\n") == want for m in _PASTE_WRAP.finditer(content))


def queue_events(
    jf: str, payload: str, since: float = 0.0, until: float = 0.0
) -> list[tuple[float, str, str]]:
    """[(epoch, operation, reason)] of queue-operation records for `payload`, oldest first.

    claude records enqueue/dequeue/remove with the FULL text (a paste chip's text inside a
    `<pasted_content>` wrapper: `_queue_content_is`), so a mid-turn send is observable;
    removes are common (209 against 120 dequeues on one live session). THE
    REASON IS CARRIED: `reason=absorbed_mid_turn` means the running turn CONSUMED the
    payload, terminal success, and reading it as a discard made `cct send` re-type an
    already-delivered message (field capture 2026-09-02).
    """
    if jf.endswith(opencodeid.SUFFIX):
        return opencodeid.queued(jf, _trimmed(payload), since, until)
    try:
        st, lines = _read_new(
            jf, (jf, "queue", payload, repr(since), repr(until)), list, b'"queue-operation"'
        )
    except OSError:
        return []
    out: list[tuple[float, str, str]] = st.acc
    for line in lines:
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if rec.get("type") != "queue-operation":
            continue
        # popAll (a human pressing Up in the pane) carries no content: it is OURS when our
        # payload was the last thing this queue held, and the text moves into the human's input
        # box -- neither run nor gone, so it is reported as its own operation.
        popped = rec.get("operation") == "popAll" and bool(out) and out[-1][1] == "enqueue"
        if not popped and not _queue_content_is(rec.get("content"), payload):
            continue
        ts = _iso_epoch(rec.get("timestamp"))
        if ts is None or (since and ts < since) or (until and ts > until):
            continue
        out.append((ts, str(rec.get("operation") or ""), str(rec.get("reason") or "")))
    # cct-36 (audit O13): order by TIME ONLY. A plain sorted() broke same-timestamp ties by
    # operation name, so an enqueue and a remove in one millisecond could swap and "newest
    # wins" read a removed message as queued. sorted() is stable: ties keep FILE order.
    return sorted(out, key=lambda e: e[0])


_DEPTH_TAIL = 256 * 1024  # a queue lives seconds to minutes: the last 256 KiB always holds it
_DEPTH_MAX_AGE = 3600.0  # a transcript untouched this long has no live queue (the turn is over)


def queue_depth(jf: str | None, max_age: float = _DEPTH_MAX_AGE) -> int | None:
    """How many messages the target's claude queue holds NOW, from its queue-operation records.

    M18 wave 2.3: read-only and bounded, so `peek` and `ls --json` can show it for every pane
    without a polling loop: only the TAIL of the transcript is read (a queue never outlives the
    turn that holds it, and the newest 256 KiB covers far more than that), and a file untouched
    for `max_age` seconds reports 0 (an old unmatched enqueue is a crash or a /clear, not a
    queue). Replay: an enqueue adds its text; a dequeue/remove takes out the matching text, or
    the oldest when the record carries none. None = unreadable (no transcript to ask).
    """
    if not jf or jf.endswith(opencodeid.SUFFIX):
        return opencodeid.depth(jf) if jf else None
    try:
        with open(jf, "rb") as fh:
            st = os.fstat(fh.fileno())
            if time.time() - st.st_mtime > max_age:
                return 0
            start = max(0, st.st_size - _DEPTH_TAIL)
            fh.seek(start)
            raw = fh.read()
    except OSError:
        return None
    lines = raw.split(b"\n")
    if start:
        lines = lines[1:]  # the first line is cut mid-record
    held: list[object] = []
    for line in lines:
        if b'"queue-operation"' not in line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if rec.get("type") != "queue-operation":
            continue
        op = rec.get("operation")
        if op == "enqueue":
            held.append(rec.get("content"))
        elif op in ("dequeue", "remove") and held:
            content = rec.get("content")
            held.pop(held.index(content) if content in held else 0)
        elif op == "popAll":
            held.clear()  # the human pulled the whole queue back into the input box
    return len(held)


_CTX_TAIL = 1024 * 1024  # the newest 1 MiB always holds the last assistant reply's usage block


def last_compaction(jf: str | None) -> str:
    """Id of the newest compaction row in the transcript tail ('' = none, or unreadable).

    A compaction writes a `compact_boundary` system row and an `isCompactSummary` user row; either
    one's `uuid` is the id. Used by `cct compact` to see its compaction land even when the pane
    gave no verdict (a redraw can scroll the `Compacted` line away): the id CHANGES.
    """
    if not jf:
        return ""
    try:
        with open(jf, "rb") as fh:
            size = os.fstat(fh.fileno()).st_size
            start = max(0, size - _CTX_TAIL)
            fh.seek(start)
            raw = fh.read()
    except OSError:
        return ""
    lines = raw.split(b"\n")
    if start:
        lines = lines[1:]  # the first line is cut mid-record
    for line in reversed(lines):
        if b"ompact" not in line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict) and (
            rec.get("isCompactSummary") or rec.get("subtype") == "compact_boundary"
        ):
            return str(rec.get("uuid") or rec.get("timestamp") or "compacted")
    return ""


def context_tokens(jf: str | None) -> int | None:
    """Tokens in a conversation's context NOW, from the engine's own store, never a pane.

    Claude: the transcript's LAST usage block — the prompt the model was sent on its newest
    reply, `input_tokens` + `cache_read_input_tokens` + `cache_creation_input_tokens` (output
    is not context yet). Vibe: the store's last turn input. Codex (S6/G7): the rollout's
    NEWEST `token_count` event. opencode: the newest reply's prompt tokens in its db. Read from
    the transcript tail and bounded like `queue_depth`.
    Sidechain (subagent) and synthetic rows are skipped. None = unknown: no transcript, no
    usage in the tail, or a COMPACTION newer than the last usage (its number is the
    pre-compaction size, stale until the next reply), which is also what stops a compaction
    policy from firing twice on one stale figure.
    """
    if not jf:
        return None
    name = os.path.basename(jf)
    if name == _VIBE_META:
        return _vibe_context(jf)
    if name.startswith(_CODEX_ROLLOUT_PREFIX):
        return _codex_context(jf)
    if name.endswith(opencodeid.SUFFIX):
        return opencodeid.context(jf)
    return _claude_context(jf)


def _claude_context(jf: str) -> int | None:
    """The claude body of `context_tokens`: the transcript's LAST usage block.

    Carries the compaction-staleness rule: a compaction newer than the last usage makes the
    figure unknown until the next reply.
    """
    try:
        with open(jf, "rb") as fh:
            size = os.fstat(fh.fileno()).st_size
            start = max(0, size - _CTX_TAIL)
            fh.seek(start)
            raw = fh.read()
    except OSError:
        return None
    lines = raw.split(b"\n")
    if start:
        lines = lines[1:]  # the first line is cut mid-record
    for line in reversed(lines):
        if b'"usage"' not in line and b"ompact" not in line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        if rec.get("isCompactSummary") or rec.get("subtype") == "compact_boundary":
            return None  # compacted since the last usage: the figure would be stale
        msg = rec.get("message")
        if rec.get("type") != "assistant" or rec.get("isSidechain") or not isinstance(msg, dict):
            continue
        use = msg.get("usage")
        if not isinstance(use, dict) or msg.get("model") == "<synthetic>":
            continue
        total = sum(
            int(use.get(k) or 0)
            for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
        )
        return total or None
    return None


def _codex_context(jf: str) -> int | None:
    """`context_tokens` for a codex rollout (S6/G7): the rollout's NEWEST `token_count` event.

    The figure is its `last_token_usage.input_tokens` — the prompt the model was sent on its
    newest turn, the direct analog of claude's `input` + `cache_read` + `cache_creation` (the
    Responses API's `input_tokens` already counts cached input, so no sibling fields are
    summed). NOT `total_token_usage.total_tokens`: that is the thread-CUMULATIVE bill — the
    committed real capture shows it growing 133 -> 266 -> 399 -> 532 -> 665 -> 798 across
    turns while `last_token_usage` stays 111 in / 22 out — it never shrinks (not on
    `/compact`, not on resume) and would break the column's "context now" meaning. Field names
    CONFIRMED on that capture (a `codex exec` run against the fake-model harness, codex 0.174:
    dash/tests/fixtures/codex-rollout-fake.jsonl): an `event_msg` row whose payload type is
    `token_count`, the figure under `payload.info.last_token_usage.input_tokens`. Tail-bounded
    like the claude path; None = no usable event in the tail, so the ctx column stays absent.
    """
    try:
        with open(jf, "rb") as fh:
            size = os.fstat(fh.fileno()).st_size
            start = max(0, size - _CTX_TAIL)
            fh.seek(start)
            raw = fh.read()
    except OSError:
        return None
    lines = raw.split(b"\n")
    if start:
        lines = lines[1:]  # the first line is cut mid-record
    for line in reversed(lines):
        if b'"token_count"' not in line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        payload = rec.get("payload")
        if not isinstance(payload, dict) or payload.get("type") != "token_count":
            continue
        info = payload.get("info")
        usage = info.get("last_token_usage") if isinstance(info, dict) else None
        total = usage.get("input_tokens") if isinstance(usage, dict) else None
        if isinstance(total, int) and total > 0:
            return total
    return None


_FATE_MAX = 64 * 1024 * 1024  # the furthest back queue_fate will scan for the send's own time


def _tail_back_to(fh: BinaryIO, since: float) -> tuple[bytes, int]:
    """(bytes, start offset) of the transcript's tail, grown until it reaches `since`.

    Starts at the newest 256 KiB and doubles (bounded by `_FATE_MAX`) while the first whole
    record in the window is still NEWER than `since`: one big tool result between the enqueue
    and the remove used to push the enqueue out of a fixed window, so a drop read as `pending`.
    """
    size = os.fstat(fh.fileno()).st_size
    span = _DEPTH_TAIL
    while True:
        start = max(0, size - span)
        fh.seek(start)
        raw = fh.read()
        if not start or not since or span >= _FATE_MAX or _first_ts(raw, start) <= since:
            return raw, start
        span *= 2


def _first_ts(raw: bytes, start: int) -> float:
    """Epoch of the first timestamped whole record in `raw` (0.0 when none: stop growing)."""
    for line in raw.split(b"\n")[1 if start else 0 :]:
        try:
            ts = _iso_epoch(json.loads(line).get("timestamp"))
        except (ValueError, AttributeError):
            continue
        if ts is not None:
            return ts
    return 0.0


def queue_fate(jf: str, payload: str, since: float = 0.0) -> str:
    """What became of a payload the target QUEUED: `ran`, `popped`, `dropped` or `pending`.

    Replays the queue records from `since` (the tail only, like `queue_depth`): the payload's
    dequeue, an ABSORBED remove or a user message carrying it is `ran`; any other remove is
    `dropped`, a popAll while it was held is `popped`; otherwise it is `pending` (or unreadable).
    """
    try:
        if payload_ran(jf, payload, since):
            return "ran"
        with open(jf, "rb") as fh:
            raw, start = _tail_back_to(fh, since)
    except OSError:
        return "pending"
    held = False
    verdict = "pending"
    lines = raw.split(b"\n")[1 if start else 0 :]
    for line in lines:
        if b'"queue-operation"' not in line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        ts = _iso_epoch(rec.get("timestamp"))
        if rec.get("type") != "queue-operation" or (since and (ts is None or ts < since)):
            continue
        op = rec.get("operation")
        ours = _queue_content_is(rec.get("content"), payload)
        if op == "enqueue" and ours:
            held, verdict = True, "pending"
        elif op == "popAll" and held:
            held, verdict = False, "popped"  # the text moved into a human's input box
        elif held and ours and op == "dequeue":
            held, verdict = False, "ran"
        elif held and ours and op == "remove":
            ran = str(rec.get("reason") or "") == "absorbed_mid_turn"
            held, verdict = False, "ran" if ran else "dropped"
    return verdict


_HELD_PREFIX = "Held peer message"


def _held_preview(content: str) -> str | None:
    """The quoted preview inside a hold notice, None when the notice carries none.

    Two shapes measured in real transcripts (claude 2.1.3xx, 2026-08/09): `preview: «first
    line» …[49 lines, …]` with the truncation marker OUTSIDE the quotes, and `preview: «first
    line. …[39 lines, …]»` with it INSIDE. The quote is cut at whichever of `»` or ` …[` comes
    first, and a trailing ellipsis is dropped.
    """
    i = content.find("preview: «")
    if i < 0:
        return None
    rest = content[i + len("preview: «") :]
    end = len(rest)
    for stop in ("»", " …["):
        j = rest.find(stop)
        if 0 <= j < end:
            end = j
    return rest[:end].rstrip("…").strip() or None


def held_events(
    jf: str, payload: str, since: float = 0.0, *, unscoped: bool = False
) -> list[tuple[float, str]]:
    """[(epoch, reason)] of the target harness's HOLD notices for `payload`, oldest first (#129).

    A claude running with permissions bypassed HOLDS a cross-session line whose sender did not
    attest a permission mode, and says so in ITS OWN transcript: a `type:"system"` record
    (subtype informational, level warning) whose content opens "Held peer message — from …;
    preview: «…» — not delivered to Claude (N held). <reason>". Nothing else is written -- no
    queue-operation, no user record -- so `payload_ran` and `queue_events` stay silent and the
    send would settle at rc 5 "unconfirmed", which every caller reads as delivered. That is the
    black hole #129 names.

    A notice is OURS when its preview is a prefix of the payload (both whitespace-collapsed:
    the preview is the first line, and may be cut short). A notice WITHOUT a preview matches
    only when the caller says the delivery went over the socket (`unscoped`): keystrokes are
    never gated, so such a notice cannot be about a typed payload.
    """
    try:
        st, lines = _read_new(
            jf, (jf, "held", payload, repr(since), repr(unscoped)), list, _HELD_PREFIX.encode()
        )
    except OSError:
        return []
    out: list[tuple[float, str]] = st.acc
    want = " ".join(payload.split())
    for line in lines:
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        content = rec.get("content")
        if rec.get("type") != "system" or not isinstance(content, str):
            continue
        if not content.startswith(_HELD_PREFIX):
            continue
        ts = _iso_epoch(rec.get("timestamp"))
        if ts is None or (since and ts < since):
            continue
        preview = _held_preview(content)
        if preview is None:
            if not unscoped:
                continue
        elif not want.startswith(" ".join(preview.split())):
            continue
        reason = content.rsplit(" held). ", 1)[-1] if " held). " in content else ""
        out.append((ts, reason))
    return sorted(out)


# 64 KiB holds hundreds of records; the roster must never pay for the WHOLE file (310
# mapped transcripts, 4.5 GB, one of 306 MB: a read-it-all tail cost `cct ls` 4.8 s).
# `last_activity_epoch` GROWS from here by doubling (LA-07); the other readers do not.
_TAIL_BYTES = 1 << 16


# ── persisted per-file answers (ls only) ─────────────────────────────────────
# `cct ls` asks two pure questions of ~500 dormant transcripts on every call: when did it last
# speak (a 64 KiB tail read + a JSON parse of every line in it) and did it roll (another tail
# read). Both are functions of the file's CONTENT, so an answer is valid for as long as the
# file's (mtime_ns, size) is what it was when computed; a dormant session never changes, a live
# one misses and recomputes. Strictly opt-in: ``persist_load`` turns it on for ONE invocation
# (the roster), ``persist_save`` writes it back and turns it off, so every other caller (send
# verify, monitor, resolve) still reads the file on every call, as the roll rule demands.
_PERSIST: dict[str, dict[str, list[Any]]] | None = None
_PERSIST_USED: set[tuple[str, str]] = set()
_PERSIST_DIRTY: list[bool] = [False]  # a computed (not served) answer is waiting to be saved


def _persist_path(cfg: Config) -> str:
    return os.path.join(cfg.cct_dir, "cache", "file-answers.json")


def persist_load(cfg: Config) -> None:
    """Start serving per-file answers from the persisted cache for this invocation."""
    global _PERSIST  # noqa: PLW0603 — invocation-scoped switch, reset by persist_save
    raw = read_json(_persist_path(cfg), default={})
    _PERSIST = raw if isinstance(raw, dict) else {}
    _PERSIST_USED.clear()
    _PERSIST_DIRTY[0] = False


def persist_save(cfg: Config) -> None:
    """Write back the answers USED this invocation (a vanished file's entry is dropped)."""
    global _PERSIST
    cache, _PERSIST = _PERSIST, None
    if cache is None:
        return
    kept = {
        kind: {jf: ent for jf, ent in bucket.items() if (kind, jf) in _PERSIST_USED}
        for kind, bucket in cache.items()
        if isinstance(bucket, dict)
    }
    # the cache was mutated in place, so "changed" is a flag, plus "something went unused"
    stale = sum(len(b) for b in cache.values() if isinstance(b, dict)) != len(_PERSIST_USED)
    with contextlib.suppress(OSError):
        if _PERSIST_DIRTY[0] or stale:
            write_json_atomic(_persist_path(cfg), kept)
    _PERSIST_USED.clear()
    _PERSIST_DIRTY[0] = False


def _persisted(kind: str, jf: str, compute: Callable[[], Any]) -> Any:
    """``compute()``, memoised on the file's (mtime_ns, size) while persistence is on."""
    if _PERSIST is None:
        return compute()
    try:
        st = os.stat(jf)  # BEFORE the read: a write in between only ever causes a recompute
    except OSError:
        return compute()
    bucket = _PERSIST.setdefault(kind, {})
    ent = bucket.get(jf)
    _PERSIST_USED.add((kind, jf))
    if (
        isinstance(ent, list)
        and len(ent) == 3
        and ent[0] == st.st_mtime_ns
        and ent[1] == st.st_size
    ):
        return ent[2]
    val = compute()
    bucket[jf] = [st.st_mtime_ns, st.st_size, val]
    _PERSIST_DIRTY[0] = True
    return val


def _newest_epoch(lines: list[bytes]) -> float | None:
    """The newest parseable record `timestamp` among `lines`, None if there is none."""
    best: float | None = None
    for line in lines:
        try:
            d = json.loads(line)
        except ValueError:
            continue  # a malformed line (or the empty trailing one) is not evidence
        # a bare scalar line ("5", "null") parses fine but has no fields — the
        # roster must never crash on debris it merely READS.
        ts = _iso_epoch(d.get("timestamp")) if isinstance(d, dict) else None
        if ts is not None and (best is None or ts > best):
            best = ts
    return best


def last_activity_epoch(jf: str) -> float:
    """When this session LAST ACTUALLY SPOKE (memoised per file while ``persist_load`` is on)."""
    return float(_persisted("act", jf, lambda: _last_activity_fresh(jf)))


def _last_activity_fresh(jf: str) -> float:
    """When this session LAST ACTUALLY SPOKE: the newest embedded record timestamp.

    File mtime is NOT activity: a 2026-08-18 sweep restamped every transcript and `cct ls`
    reported ~38 agents active whose newest message was days old. Record timestamps cannot
    be forged by a sweep. Reads the TAIL by bytes (this runs per roster row on every
    `cct ls`; whole transcripts cost seconds), drops a leading fragment, and DOUBLES the
    window until a stamp appears or the window covers the file (LA-07). Falls back to
    getmtime when no line yields a timestamp, 0.0 when the file cannot be read.

    Doubling, not one window then the whole file: a session closes out with footer rows that
    carry no timestamp (`cost-state` has none), and ONE oversized record among them pushes
    the newest stamp past 64 KiB. Measured 2026-10-20 on a live store, 449 roster
    transcripts (8.96 GB), medians of 3 interleaved runs in one process: exactly one such
    file (68.1 MB) and it alone was 76% of the roster's cost, 668.4 ms of 878.5 ms. One
    doubling (128 KiB) resolves it: 1.2 ms, roster 878.5 -> 253.8 ms, and 0 of 449 rows
    changed value. The LA-06 guarantee is kept whole: the loop still ends only on a stamp or
    on full coverage, so a bounded read can never score by luck -- only the COST becomes
    O(distance to the newest stamp) instead of O(file size), which matters because the
    largest transcript measured is 306 MB.
    """
    try:
        with open(jf, "rb") as fh:
            size = fh.seek(0, os.SEEK_END)
            best, win = None, _TAIL_BYTES
            while best is None:
                start = max(0, size - win)
                fh.seek(start)
                lines = fh.read().split(b"\n")
                if start:
                    del lines[0]  # window opened mid-record: an unparseable fragment
                best = _newest_epoch(lines)
                if start == 0:
                    break  # the window covered the file: this read IS the last word
                win *= 2
    except OSError:
        return 0.0
    if best is not None:
        return best
    try:
        return os.path.getmtime(jf)
    except OSError:
        return 0.0


def recency_epoch(cfg: Config, m: dict[str, Any], *, memo: Memo = None) -> float:
    """LAST ACTIVITY for one mapping row: the roster's and the picker's single recency key.

    The ladder: follow the roll chain to the TERMINAL uuid, read that transcript's newest
    embedded stamp, and fall back to `started_at`, then 0.0 ("unknown = oldest"). Mapping
    rows keep the SPAWN uuid forever, so a rolled session's recency is in a file the stored
    uuid does not name -- `find_transcript` returns hits[0] for one uuid and follows nothing,
    which is why `terminal_uuid` is in the ladder and not just the lookup.

    ONE function because two keys drifted: `fleet._live_recency` had been activity-keyed since
    LA (2026-08-19) while `picker._row_from_mapping` still aged every row off `started_at`, so
    `cct ls` and `cct top` disagreed about who was active. Measured on a live store before the
    fix: of 485 comparable claude rows, 69 disagreed with the dashboard's own last-message
    truth (the architect counted 70 on a live fleet; the count moves, the SIGN rule does not).

    Cost, measured 2026-10-20 (570 mapped rows): the chain walk adds ~848 ms to discover that
    3 of 570 rows are rolled, which is why it is gated on `find_transcript`'s index rather
    than paid per glob. 79 of 524 claude rows keep `started_at` by design -- 44 carry no uuid
    at all and 35 name a transcript that is not there.
    """
    uuid = str(m.get("uuid") or "").strip()
    if uuid:
        terminal, _hops = terminal_uuid(cfg, uuid, memo=memo)
        jf = find_transcript(cfg, terminal)
        if jf:
            ts = last_activity_epoch(jf)
            if ts:
                return ts
    try:
        return float(m.get("started_at") or 0)
    except (TypeError, ValueError):
        return 0.0


def user_line_count(jf: str) -> int:
    """Count real user records: a ground-truth 'a turn happened' signal.

    Parse the line, don't substring-grep — REVIEW item 8's false-positive class.
    """
    try:
        st, lines = _read_new(jf, (jf, "users"), lambda: [0], b'"user"')
    except OSError:
        return 0
    n = int(st.acc[0])
    for line in lines:
        if '"type"' not in line or '"user"' not in line:
            continue
        try:
            if json.loads(line).get("type") == "user":
                n += 1
        except ValueError:
            continue
    st.acc[0] = n
    return n


# ── transcript CHAINS (FORK-COMPACT: a conversation can roll into a new file) ──
# When Claude Code rolls a conversation, the old file ends with a continued-in row naming
# the successor file (continuedInSessionId) and all later work lands there, so a stored uuid
# names the file that WAS the conversation (2026-09-28: 1 of 373 mapped uuids had rolled,
# stranding 28.9 MB).
_MAX_CHAIN_HOPS = 32  # a chain is a few files; this only bounds a corrupt self-loop

HOLDER_UNKNOWN = "?"  # liveness could not be determined — NOT the same as "nobody"


def continued_in_marker(jf: str) -> tuple[str, str] | None:
    """The roll marker of ``jf``, memoised per file while ``persist_load`` is on (``_marker``)."""
    found = _persisted("mark", jf, lambda: _marker(jf))
    return (found[0], found[1]) if found else None


def _marker(jf: str) -> tuple[str, str] | None:
    """``(successor sessionId, the marker row's timestamp)``, or None if SUPERSEDED.

    THE PREDICATE IS CONVERSATION, NOT POSITION: a `continued-in` marker is superseded iff a
    later row is a non-sidechain user/assistant row. A rolled conversation can come BACK to
    the old file, and then following the marker would resume BACKWARDS; "came back" means
    the session SPOKE again, and only conversation rows are speech. `non-sidechain` is held
    for a semantic reason (a sub-agent's turn is not the session speaking), not measured:
    zero sidechain rows in 93,664 conversation rows across 25 transcripts. The reviewed
    "TIMESTAMPED" clause was dropped: zero of 93,525 rows lack one, and where it fired it
    would fire the wrong way (an untimestamped turn read as "not speech"); the footer rows it
    targeted (last-prompt, cost-state) are already excluded by TYPE.

    This replaced a position rule ("marker is the last non-empty row") that broke every
    genuine roll: a session closing out writes those footer rows after the marker, so the
    rule stranded b0000001 (successor 3h42m and 1200 turns newer). Measured on the four
    marker-carrying files, 2026-10-04:

      a0000001 -> a0000002     0 rows after                 -> GENUINE, FOLLOW  (supersede)
      b0000001 -> b0000002     2 footer rows, 0 conversation -> GENUINE, FOLLOW  (supersede)
      c0000001 -> c0000002    72 rows after, 15 conversation -> came back, IGNORE (WINDOW)
      d0000001 -> d0000002  1365 rows after, 539 conversation-> came back, IGNORE (WINDOW)

    Two mechanisms: both comebacks sit far outside the tail read (455,124 and 3,201,171
    bytes from EOF), so the WINDOW fallback decides them (load-bearing on live data), and the
    conversation rule is pinned on real data only in its FOLLOW direction plus one reduced
    comeback (CHAIN-24) and the synthetic cases. A marker outside the window has >64 KB of
    rows after it, which in practice means the session came back, so None there agrees.
    """
    try:
        with open(jf, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - _TAIL_BYTES))
            tail = fh.read()
    except OSError:
        return None
    rows = [ln for ln in tail.split(b"\n") if ln.strip()]
    marker_at: int | None = None
    nxt: str | None = None
    when = ""
    for i, line in enumerate(rows):
        if b'"continued-in"' not in line:
            continue
        try:
            d = json.loads(line)
        except ValueError:
            continue  # a torn write is not a marker, and not evidence of one
        if isinstance(d, dict) and d.get("type") == "continued-in":
            cand = d.get("continuedInSessionId")
            if isinstance(cand, str) and cand:
                marker_at, nxt, when = i, cand, str(d.get("timestamp") or "")
    if marker_at is None or not nxt:
        return None
    for line in rows[marker_at + 1 :]:
        if b'"user"' not in line and b'"assistant"' not in line:
            continue
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if (
            isinstance(d, dict)
            and d.get("type") in ("user", "assistant")
            and not d.get("isSidechain")
        ):
            return None  # the session SPOKE after rolling: it came back, marker superseded
    return nxt, when


def continued_in(jf: str) -> str | None:
    """The sessionId this transcript rolled into, or None.

    ``continued_in_marker`` without the timestamp. The PREDICATE and all of its reasoning
    live there; this is the shape most callers want, and the one the mutation arms aim at.
    """
    m = continued_in_marker(jf)
    return m[0] if m else None


def terminal_uuid(cfg: Config, uuid: str, *, memo: Memo = None) -> tuple[str, int]:
    """Follow the chain from `uuid` to the LAST file in it: ``(uuid, hops)``.

    Returns the input unchanged (hops 0) when it is already terminal, has no transcript, or
    the chain cannot be followed: resolving forward must never fail a working lookup.
    Walked on EVERY resolve, never cached: the roll happens while a session is live.
    """
    cur, hops = _walk(cfg, uuid, memo=memo)
    return cur, len(hops)


def chain_hops(cfg: Config, uuid: str, *, memo: Memo = None) -> list[dict[str, Any]]:
    """One record per `continued-in` hop from `uuid` onward, OLDEST FIRST (the human's history).

    Each record describes the file the conversation rolled OUT of, ``{"uuid", "rolled_at",
    "size_hint"}``: the only side whose numbers are settled. ``rolled_at`` is the MARKER
    ROW's timestamp, not the file mtime (measured: a0000001's mtime was 227 s newer than
    its successor's start, so mtime would date the roll after its effect).
    """
    return _walk(cfg, uuid, memo=memo)[1]


def chain_of(cfg: Config, m: dict[str, Any], *, memo: Memo = None) -> list[str]:
    """Every transcript this conversation has lived in, OLDEST FIRST: DERIVED, never stored.

    Computed at read time so a LIVE rolled session shows its chain immediately: the
    persisted ``history`` is written only with the repoint, which is forbidden while a tmux
    host holds the name, and a read verb must not mutate a live session's mapping (the
    second-writer hazard). BACK (stored history: the settled hops behind the pointer) then
    FORWARD (the walk from the pointer onward plus the current file), de-duplicated for the
    one overlap case. Returns [] when nothing moved, so a never-rolled fleet sees
    byte-identical output (C2, as ``former_name``).
    """
    stored = str(m.get("uuid") or "").strip()
    if not stored:
        return []
    behind = (
        [str(h.get("uuid") or "") for h in (m.get("history") or []) if isinstance(h, dict)]
        if isinstance(m.get("history"), list)
        else []
    )
    forward = [str(h.get("uuid") or "") for h in chain_hops(cfg, stored, memo=memo)]
    out: list[str] = []
    for u in [*behind, *forward, terminal_uuid(cfg, stored, memo=memo)[0]]:
        if u and u not in out:
            out.append(u)
    return out if len(out) > 1 else []


def chain_field(cfg: Config, m: dict[str, Any], *, memo: Memo = None) -> dict[str, Any]:
    """``{"chain": [...]}`` when this conversation has moved files, else ``{}``.

    Kept separate from the persisted ``history``: one is a durable append-only log, the
    other a view recomputed on every read.
    """
    chain = chain_of(cfg, m, memo=memo)
    return {"chain": chain} if chain else {}


def merge_history(existing: Any, hops: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Existing history plus only the hops not already recorded: APPEND-ONLY, idempotent.

    Idempotent by uuid because the chain is re-walked on EVERY resolve. An existing entry
    is passed through untouched even when this walk reports different numbers: a later
    re-read can see the file pruned or archived, and overwriting a good record with a
    degraded one is how an append-only log loses information. A corrupt ``history``
    degrades to starting fresh, never raises (load_listing's rule).
    """
    out: list[dict[str, Any]] = (
        [h for h in existing if isinstance(h, dict)] if isinstance(existing, list) else []
    )
    seen = {str(h.get("uuid") or "") for h in out}
    for h in hops:
        u = str(h.get("uuid") or "")
        if u and u not in seen:
            out.append(h)
            seen.add(u)
    return out


def _walk(cfg: Config, uuid: str, *, memo: Memo = None) -> tuple[str, list[dict[str, Any]]]:
    """``(terminal uuid, one record per hop followed)``: the single chain walk.

    Shared so "where does this resolve to" and "what did it pass through" can never
    disagree. ``memo`` is a PER-INVOCATION cache, never module-level (R7): a chain that was
    terminal a minute ago may not be now. Resolve, restart and fork pass no memo and walk
    fresh. Why it exists: `ls --all --json` walked every chain THREE times, +1.31 s median
    (+22%) on the verb (reviewer, 2026-10-04).
    """
    if memo is not None:
        hit = memo.get(uuid)
        if hit is None:
            hit = memo[uuid] = _walk_fresh(cfg, uuid)
        return hit
    return _walk_fresh(cfg, uuid)


def _walk_fresh(cfg: Config, uuid: str) -> tuple[str, list[dict[str, Any]]]:
    """ONE uncached walk. Split out so a memo can never change what a walk MEANS."""
    seen = {uuid}
    cur: str = uuid
    hops: list[dict[str, Any]] = []
    while len(hops) < _MAX_CHAIN_HOPS:
        jf = find_transcript(cfg, cur)
        if not jf:
            return cur, hops
        marker = continued_in_marker(jf)
        nxt = marker[0] if marker else ""
        if not nxt or nxt in seen:  # terminal, or a corrupt self-reference
            return cur, hops
        seen.add(nxt)
        rec: dict[str, Any] = {"uuid": cur, "rolled_at": marker[1] if marker else ""}
        # size_hint is optional BY SPEC; a stat lost to a prune must not fail the resolve,
        # which CHAIN-22 pins
        with contextlib.suppress(OSError):
            rec["size_hint"] = os.path.getsize(jf)
        hops.append(rec)
        cur = nxt
    return cur, hops


def transcript_holder(jf: str, proc: str = "/proc") -> str:
    """A pid holding `jf` open, ``""`` if none was found, HOLDER_UNKNOWN if we could not look.

    THREE states: a two-valued version let SND-ATTR-FALLBACK conflate "nobody is there"
    with "I could not look", and the two license opposite actions. ``""`` is not proof of
    absence: only 787 of 1518 pid fd-dirs are readable as this user, so it means "no holder
    among the processes I can inspect", adequate because our own engine runs as us. Linux
    only (/proc; macOS returns HOLDER_UNKNOWN). The engine does NOT hold its transcript open
    (measured: lsof zero rows on a hot file), so this corroborates a FOREIGN writer
    (ADP-09); primary liveness is forward-resolved ownership.
    """
    real = os.path.realpath(jf)
    try:
        pids = [p for p in os.listdir(proc) if p.isdigit()]
    except OSError:
        return HOLDER_UNKNOWN  # no /proc at all (macOS): we did not look, we cannot say
    scanned = False
    for pid in pids:
        fddir = f"{proc}/{pid}/fd"
        try:
            entries = os.listdir(fddir)
        except OSError:
            continue  # a vanished pid, or one belonging to another uid — not inspectable
        scanned = True
        for fd in entries:
            try:
                if os.path.realpath(os.path.join(fddir, fd)) == real:
                    return pid
            except OSError:  # noqa: PERF203 — per-fd guard: a racing fd must not abort the sweep
                continue
    return "" if scanned else HOLDER_UNKNOWN


def last_compaction_turn(jf: str) -> tuple[int | None, int]:
    """``(turn of the LAST compaction boundary, total real turns)`` for a transcript.

    "Real turn" = a non-sidechain user/assistant row. ``(None, total)`` when never
    compacted. Drives the fork-time notice (a fork inherits context only back to this
    boundary). A full scan, 0.16 s over 35.9 MB; deliberately not the byte-matching
    variant, which keys on one serialisation's spacing: the prefilter is a fast path, the
    PARSE decides.
    """
    real = 0
    last: int | None = None
    try:
        with open(jf, "rb") as fh:
            for line in fh:
                if b'"compact' in line or b'"summary"' in line:
                    try:
                        d = json.loads(line)
                    except ValueError:
                        d = None
                    if isinstance(d, dict) and (
                        d.get("isCompactSummary") or d.get("subtype") == "compact_boundary"
                    ):
                        last = real
                        continue
                if b'"user"' not in line and b'"assistant"' not in line:
                    continue
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                if (
                    isinstance(d, dict)
                    and d.get("type") in ("user", "assistant")
                    and not d.get("isSidechain")
                ):
                    real += 1
    except OSError:
        return None, 0
    return last, real


def _rekey_stream(rfh: TextIO, wfh: TextIO, src_uuid: str, dst_uuid: str) -> tuple[int, str]:
    """Copy rows one at a time, re-keyed: ``(rows written, "" or a decline reason)``.

    ONE LINE AT A TIME, with a ONE-LINE LOOKAHEAD that is the torn-tail rule itself: a row that
    will not parse is held as "maybe the tail" and only becomes a decline if another LINE follows
    it (blank included, which is what the old index comparison did). Streaming because the old
    read-splitlines-map-join shape peaked at 263 MB RSS on a real 21.3 MB transcript, about 12x
    the file, in a command agents run on a loaded box.

    BOTH ID SPELLINGS, and the value must match before it is touched. Measured on a real
    21,341-row transcript: `sessionId` on 21,216 rows and a snake_case `session_id` on 14,455 of
    them, always alongside the camelCase one and never disagreeing - and those were the ONLY
    session-bearing keys in the file. A 2-turn dummy carries NO `session_id` at all, so a
    fixture-only check passes while two thirds of a real clone's rows still point at the parent.

    ``ensure_ascii=False`` keeps the clone close to a byte copy: 1,936 of those 11,033 rows carry
    non-ASCII and escaping them grew the clone by 3.11%.
    """
    rows, torn = 0, False
    for raw in rfh:
        if torn:
            # the torn row had a SUCCESSOR line, so it was not the tail: the chain would break
            return rows, "a torn row in the middle of the parent transcript"
        line = raw.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            torn = True  # EXPECTED at the tail: a live parent may be mid-write
            continue
        if isinstance(rec, dict):
            for key in ("sessionId", "session_id"):
                if rec.get(key) == src_uuid:
                    rec[key] = dst_uuid
        wfh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        rows += 1
    return rows, "" if rows else "the parent transcript holds no usable rows"


def _title_row(uuid: str, title: str) -> str:
    """One ``custom-title`` row, in the ENGINE's own shape, newline-terminated.

    MEASURED on a real 21 MB transcript: all 1061 of its custom-title rows carry EXACTLY
    ``customTitle``, ``sessionId`` and ``type`` - no ``uuid`` and no ``parentUuid``, so a title row
    sits OUTSIDE the parentUuid chain and appending one cannot break it. ``scan_transcript`` keeps
    the NEWEST such row, which is why appending wins without removing anything.
    """
    return json.dumps({"type": "custom-title", "customTitle": title, "sessionId": uuid}) + "\n"


def _declined(tmp: str, reason: str) -> tuple[str, int]:
    """Abandon a clone: no debris, no exception, and a NAMED reason on stderr.

    The tmp unlink is not cosmetic. Measured by the reviewer with fsync raising ENOSPC (the real
    shape): the partial ``<dst>.jsonl.tmp`` stayed on disk, nothing globs for it, and it is
    invisible debris inside the engine's projects tree.

    The reason is printed because every decline was SILENT: the only signal was the absence of
    ``forked_from`` in the mapping, after the fact. Non-fatal is right here; silent is not.
    """
    if tmp:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
    print(
        f"cct: full-history clone declined ({reason}) — forking the context window instead",
        file=sys.stderr,
    )
    return "", 0


def clone_for_fork(
    cfg: Config, src_uuid: str, dst_uuid: str, dst_cwd: str, root: str = "", title: str = ""
) -> tuple[str, int]:
    """Copy `src_uuid`'s transcript to `dst_uuid`, re-keyed: ``(path, rows)``, or ``("", 0)``.

    FULL-HISTORY FORK (2026-10-07). `claude --resume <p> --fork-session` writes a file holding
    only the parent's CURRENT CONTEXT WINDOW: measured 268 lines against a 16,258-line parent. The
    model context matches, so the clone KNOWS what the parent knows, but Claude Code renders
    SCROLLBACK FROM THE FILE, so scrolling the clone to the top shows a conversation that starts at
    the last compaction summary while the parent shows months. The only way to make a fork look like
    its parent is to hand it the parent's file.

    MEASURED ON 2.1.296 BEFORE THIS WAS BUILT (purpose-made dummy, three transcripts, two resumes):
      * a copied file RESUMES CLEANLY and the history is genuinely in context;
      * the resume keys off the FILENAME, not the internal ``sessionId`` - a copy with the parent's
        sessionId left in place resumed and answered about the parent's turns too;
      * but that copy then held TWO sessionIds (32 parent rows + 9 of its own), which Claude Code
        neither noticed nor minded and anything keyed on sessionId reads as two sessions. The
        re-key is therefore for OUR tooling, not for the engine.
      * a fully re-keyed clone came out of its own resume at 41 rows, ALL carrying the clone's id,
        with ZERO parent links pointing outside the file.
    So: rewrite ``sessionId`` on every row, and carry the ``uuid``/``parentUuid`` chain VERBATIM -
    the new turn chains onto the copied tip by itself.

    DECLINES (returns ``("", 0)``) RATHER THAN RAISING, because a fork that still works with the old
    context window beats a fork that refuses: no transcript for the parent, an unreadable file, or a
    row that is not parseable JSON anywhere but the LAST line. A torn final line is EXPECTED - the
    parent is live and may be mid-write - and is dropped; a torn row in the MIDDLE would break the
    parentUuid chain, so the clone is abandoned and the caller falls back to --fork-session. The
    WRITE side honours that contract too (it did not, before: it raised), and every decline NAMES
    itself on stderr instead of being inferred later from a missing ``forked_from``.

    IT APPENDS ONE ROW OF ITS OWN: a ``custom-title`` row for the clone, ALWAYS - the branch name
    when the caller passes one, else the clone's uuid. The clone is the parent's whole file, so it
    inherits every custom-title row the parent ever had, and three readers key on a title matching
    exactly ONE transcript: ``_title_recovery`` (resolve.py) and ``adopt`` both raise AMBIGUOUS on
    2+, and ``register``'s uuid recovery (fleet.py) needs exactly 1 and silently does nothing
    otherwise. Measured: the parent's title matched 1 transcript before the clone and 2 after. The
    forced retitle the branch launch triggers would fix it moments later, but rename.py documents
    the retitle failing after 2 attempts, and in that state the duplicate is PERMANENT. Appending
    closes the window at t0 and changes no reader. Unconditional on purpose: the uniqueness those
    three readers depend on must not rest on a caller remembering to pass a name.

    IT STREAMS, one line at a time, with a one-line lookahead for the torn-tail rule. Measured by
    the reviewer on a real 21.3 MB / 11,033-row transcript: reading the file into one string,
    splitting it into a list, re-serialising into a second list and joining peaked at 263 MB RSS,
    about 12x the file, inside a command agents run on a box that sits at load 25. ``json.dumps``
    also runs with ``ensure_ascii=False``: 1,936 of those rows carry non-ASCII, and escaping grew
    the clone by 3.11% against a parent this is supposed to reproduce.
    """
    # ONE tree for both sides: the parent and its branch run on the same account, so the file we
    # read and the file we write both live under the ENGINE's config home, not under the default.
    src = find_transcript(cfg, src_uuid, root)
    if not src:
        return _declined("", "the parent has no transcript yet")
    try:
        # errors="ignore" like every other reader of these files (COR): a UnicodeDecodeError is
        # not an OSError, escaped the decline below and left the .tmp behind.
        rfh = open(src, encoding="utf-8", errors="ignore")  # noqa: SIM115 — closed by the `with`
    except OSError:
        return _declined("", "the parent transcript could not be opened")
    dst = transcript_path(cfg, dst_cwd, dst_uuid, root)
    tmp = dst + ".tmp"
    rows, reason = 0, ""
    try:
        privdirs.makedirs(os.path.dirname(dst))
        # 0600 from its first byte, like the engine's own files: it is the parent's whole history
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with rfh, os.fdopen(fd, "w", encoding="utf-8") as wfh:
            rows, reason = _rekey_stream(rfh, wfh, src_uuid, dst_uuid)
            if not reason:
                wfh.write(_title_row(dst_uuid, title or dst_uuid))
                rows += 1
                wfh.flush()
                os.fsync(wfh.fileno())
        if not reason:
            os.replace(tmp, dst)  # atomic: a half-written clone must never be resumable
    except OSError as e:
        # The DOCUMENTED contract is a decline, and every step from makedirs to replace can fail
        # for reasons a fork should survive: ENOSPC, EDQUOT, EROFS, or an engine projects tree the
        # branch's account cannot write (the case `root` exists for). Measured before this guard:
        # an unwritable destination raised PermissionError out of branch(), which has no handler,
        # and cli.py turned it into "filesystem error - check CCT_DIR permissions" naming the
        # WRONG directory, so the fork refused where the contract promised a fallback.
        reason = f"copying the parent transcript failed ({e.strerror or e})"
    if reason:
        return _declined(tmp, reason)
    return dst, rows
