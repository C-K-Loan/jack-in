"""Codex session-id capture (CODEX-ID).

Codex takes no session id at spawn, so cct resumed with ``codex resume --last``: the globally
newest conversation, which with two live codex sessions resumes the WRONG one and reports
success (372 rollouts, 71 adoptable, on one host when written). The id is recoverable: a live
codex process holds its rollout file OPEN and the file name ends in the session id (measured
2026-10-04 on a live session: pane pid -> codex child -> descriptor onto
``~/.codex/sessions/.../rollout-<ts>-<uuid>.jsonl``).

Two rulings the obvious implementation gets wrong: match the TARGET PATH, never a descriptor
NUMBER (fd 52 was where codex happened to land, and threads share one fd table); and take the
ANCHORED trailing uuid, never a hyphen split (the ISO timestamp also uses hyphens, so
``split("-")[1]`` yields a plausible, wrong "2026").
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import sys
from typing import TYPE_CHECKING

from .errors import CctError, NoMappingError

if TYPE_CHECKING:
    from collections.abc import Iterable

    from .config import Config

__all__ = [
    "ID_UNKNOWN",
    "ROLLOUT_ID",
    "backstop",
    "capture",
    "capture_after_send",
    "capture_by_text",
    "id_from_history",
    "session_id_for_pane",
]

# "we could not look", distinct from "" = "we looked and nothing is open" (SND-ATTR-FALLBACK:
# "nobody is there" permits a decision, "cannot tell" must not)
ID_UNKNOWN = "?"

# A shared snapshot of {pid: (ppid, tty)} for callers inspecting several panes at once.
Parents = dict[int, tuple[int, str]] | None

ROLLOUT_ID = re.compile(
    r"rollout-.*?([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.jsonl$"
)


def _proc_descendants(root: int) -> set[int] | None:
    """`root` and every process under it, walked DOWN through /proc; None means "ask `ps`".

    The fast half of `_descendants` (M25: it saves the ~50 ms `ps -e` a send otherwise forks).
    The kernel documents ``task/*/children`` as not race-safe: a child reparented mid-read can be
    MISSED. That is the safe direction here -- every reader treats the set as "pids we may trust"
    (the ipc socket owner, the pen's peer check, the engine pid), so a pid left out is a pid not
    trusted, and a socket / peer / engine simply is not found. The set can never gain a pid that
    is not under `root`, because it is built only from `root`'s own children files.

    None, for the whole walk, when the root cannot be read at all (not Linux, a kernel without
    CONFIG_PROC_CHILDREN, the root gone) or any read fails other than a pid that exited mid-walk.
    """
    if not sys.platform.startswith("linux"):
        return None
    seen = {root}
    stack = [root]
    while stack:
        pid = stack.pop()
        try:
            tids = os.listdir(f"/proc/{pid}/task")
            kids: list[int] = []
            for tid in tids:
                with open(f"/proc/{pid}/task/{tid}/children", encoding="ascii") as fh:
                    kids.extend(int(x) for x in fh.read().split())
        except FileNotFoundError:
            if pid == root or os.path.exists(f"/proc/{pid}"):
                # No such root / no children files on this kernel, OR a LIVE process lost a thread
                # between listdir and open: its children may already sit under a sibling thread
                # that was read, so skipping the dead thread is not enough. Ask ps for the walk.
                return None
            continue  # the process itself exited mid-walk: its subtree is simply not trusted
        except (OSError, ValueError):
            return None
        # branch-free: a repeat (a thread listing a shared child) adds nothing
        fresh = set(kids) - seen
        seen |= fresh
        stack.extend(fresh)
    return seen


def _descendants(pane_pid: int, parents: Parents = None, *, exact: bool = False) -> set[int] | None:
    """`pane_pid` and every process under it, or None if the table could not be read.

    Uses lifecycle's POSIX ``ps`` reader (ONE process-table source; {} on a host without ps
    becomes None here, then ID_UNKNOWN). ``parents`` lets `ls` read the table ONCE for every
    pane; caller-supplied and per-invocation, never module-level: a stale snapshot would
    attribute an id to a pane whose process has died.

    ``exact=True`` is for a reader that DRAWS A CONCLUSION from the set being complete
    (`session_id_for_pane` reads "one rollout found" as the answer and "two" as unknown, so a
    MISSED holder would turn two into a confident one): it always takes the ps table. Readers
    that only ever TRUST members of the set (ipc socket owner, the pen's peer check) leave it off
    and take the /proc down-walk, where a miss means "not trusted".
    """
    from .lifecycle import _ps_parents

    if parents is None and not exact and (fast := _proc_descendants(pane_pid)) is not None:
        return fast
    parents = parents if parents is not None else _ps_parents()
    if not parents:
        return None
    kids: dict[int, list[int]] = {}
    for pid, (ppid, _tty) in parents.items():
        kids.setdefault(ppid, []).append(pid)
    seen = {pane_pid}
    stack = [pane_pid]
    while stack:
        for child in kids.get(stack.pop(), ()):
            if child not in seen:
                seen.add(child)
                stack.append(child)
    return seen


def _open_targets(pid: int) -> list[str] | None:
    """Every path this pid holds open, or None if its fd table is not readable.

    A named seam so tests need not fake ``os.listdir`` for the whole process.
    """
    fddir = f"/proc/{pid}/fd"
    try:
        entries = os.listdir(fddir)
    except OSError:
        return None
    out = []
    for fd in entries:
        # per-fd guard: a descriptor can vanish mid-sweep and must not abort the scan
        with contextlib.suppress(OSError):
            out.append(os.path.realpath(os.path.join(fddir, fd)))
    return out


def session_id_for_pane(
    cfg: Config, pane_pid: int, *, parents: Parents = None, extra_roots: Iterable[int] = ()
) -> str:
    """The codex session id this pane's process tree holds open.

    THREE states, like ``transcripts.transcript_holder``: the id; ``""`` when we looked and
    nothing matched; ``ID_UNKNOWN`` when we could not look (no process table, no /proc) OR the
    answer is ambiguous. Treating "could not look" as "no id" would refuse a safe resume.
    Precision is bounded by the pane pid passed (descendants of pid 1 are the whole box), so
    the only caller is the pane table and two ids collapse to ID_UNKNOWN. Scoped to the
    configured codex dir: the id has to come from codex's own store.
    """
    if pane_pid <= 0:
        return ID_UNKNOWN  # no pane pid means we were never able to look
    pids = _descendants(pane_pid, parents, exact=True)
    if pids is None:
        return ID_UNKNOWN
    for extra in extra_roots:  # #112 PR-3: a pen's engine, reparented out from under the pane
        pids = pids | (_descendants(extra, parents, exact=True) or {extra})
    root = os.path.realpath(cfg.codex_dir)
    looked = False
    found: set[str] = set()
    for pid in sorted(pids):
        targets = _open_targets(pid)
        if targets is None:
            continue  # vanished, or another uid's process: not inspectable, not evidence
        looked = True
        for target in targets:
            if not target.startswith(root + os.sep):
                continue
            m = ROLLOUT_ID.search(os.path.basename(target))
            if m:
                found.add(m.group(1))
    if len(found) == 1:
        return found.pop()
    if found:
        # TWO OR MORE open rollout files under one pane. "Found several and cannot tell which is
        # this session's" is a species of CANNOT TELL, not of "here is the answer" — returning the
        # lowest pid's would be a coin flip wearing a result, and the refusal path exists exactly
        # so an undecidable case stops instead of guessing. Reachable with a nested codex or a
        # codex sub-process, and it is how the brief's "fd 52" assumption would have failed.
        return ID_UNKNOWN
    return "" if looked else ID_UNKNOWN


def capture(
    cfg: Config,
    name: str,
    pane_pid: int,
    *,
    parents: Parents = None,
    extra_roots: Iterable[int] = (),
) -> tuple[str, str]:
    """Read the pane's id and reconcile it with the mapping. ``(id_in_force, note)``.

    PERSIST ONCE, VERIFY FOREVER (architect ruling): the first successful read is written,
    later reads only check. A stored id is NEVER overwritten with a different one (a silent
    repoint lands the next resume somewhere else); a disagreement is surfaced as DRIFT.
    ``note`` is "" when there is nothing to say, else a short reason for `ls`.
    """
    observed = session_id_for_pane(cfg, pane_pid, parents=parents, extra_roots=extra_roots)
    return _settle(cfg, name, observed)


def _settle(cfg: Config, name: str, observed: str) -> tuple[str, str]:
    """`_reconcile`, for a name a rename may retire between its read and its write (X7).

    The id is still the pane's, so it is returned; the next capture under the current name
    records it.
    """
    try:
        return _reconcile(cfg, name, observed)
    except NoMappingError:
        return observed, ""


def _reconcile(cfg: Config, name: str, observed: str) -> tuple[str, str]:
    """`_record_id`, with a refused write as a note: one agent's damaged record never stops a sweep.

    The monitor and `cct ls` ask for every session, so a raise here would hide all the others.
    """
    try:
        return _record_id(cfg, name, observed)
    except NoMappingError:
        raise  # renamed since it was read, not damaged: `_settle` answers that
    except CctError as e:
        from . import errlog
        from . import mapping as mapping_mod

        errlog.note(cfg, "codexid", "codex id not recorded", f"{name}: {e}", throttle_s=3600)
        stored = str((mapping_mod.load_listing(cfg, name) or {}).get("uuid") or "").strip()
        return stored or observed, f"codex id not recorded: {e}"


def _record_id(cfg: Config, name: str, observed: str) -> tuple[str, str]:
    """The persist-once / verify-forever / drift-flagged policy, in ONE place for both sources."""
    from . import mapping as mapping_mod

    saved = mapping_mod.load_listing(cfg, name)
    m = saved or {}
    stored = str(m.get("uuid") or "").strip()
    if observed in ("", ID_UNKNOWN):
        return stored, ""  # nothing learned; a stored id (or the lack of one) stands as it was
    if saved is None:
        return observed, ""  # nowhere to record it: a write would create a ghost name (X7)
    if not stored:
        try:
            mapping_mod.set_fields(cfg, name, uuid=observed, journal_op="codex-id")
        except NoMappingError:
            raise  # renamed since the read above: `_settle` answers that
        except CctError:
            if not mapping_mod.uuid_owner(cfg, observed, exclude=name):
                raise  # not a shared id but a record nobody can write: `_reconcile` says so
            # another name already owns that conversation (SPN-15): treat it as drift, never share
            return "", f"codex id {observed[:8]} is already mapped to another name"
        return observed, ""
    if stored != observed:
        # DRIFT: recorded as a rider for `ls`, deliberately NOT written over the stored uuid
        if str(m.get("codex_id_drift") or "") != observed:
            mapping_mod.set_fields(cfg, name, codex_id_drift=observed, journal_op="codex-id-drift")
        return stored, f"codex id drift (stored {stored[:8]}, pane {observed[:8]})"
    if m.get("codex_id_drift"):
        # It agrees again: clear the flag rather than leave a stale warning shouting forever.
        mapping_mod.set_fields(cfg, name, codex_id_drift="", journal_op="codex-id")
    return stored, ""


def backstop(cfg: Config, world: object, name: str) -> None:
    """Fill a missing codex id for `name` if its pane can still be read. Silent, never raises.

    The LAZY half of ruling (a) for the pane-pid paths that are not `ls` (send, kill, restart,
    peek, monitor); `kill` matters most, since the descriptor dies with the process. Skips
    when the id is stored (free on the common path) and does NOT verify a stored id: that
    belongs where its outcome is SEEN, `ls` (fleet.resume_risks calls capture).
    """
    from . import mapping as mapping_mod
    from .tmuxctl import pane_target

    m = mapping_mod.load_listing(cfg, name) or {}
    if (m.get("engine") or "claude") != "codex" or str(m.get("uuid") or "").strip():
        return
    try:
        tmux = world.tmux  # type: ignore[attr-defined]
        r = tmux.run("list-panes", "-t", pane_target(name), "-F", "#{pane_pid}")
    except (AttributeError, OSError):
        return
    if getattr(r, "returncode", 1) != 0:
        return
    lines = (r.stdout or "").strip().splitlines()
    try:
        pane = int(lines[0]) if lines else 0
    except ValueError:
        return
    if pane:
        capture(cfg, name, pane)


HISTORY_TAIL_BYTES = 4 << 20  # how much of ~/.codex/history.jsonl id_from_history reads


def id_from_history(cfg: Config, text: str) -> str:
    """The codex session whose history records EXACTLY this prompt text. Tri-state as above.

    THE DAEMON-ERA CAPTURE PATH. Codex writes one ``{"session_id", "ts", "text"}`` row to
    ``~/.codex/history.jsonl`` per prompt; when the prompt is a string CCT ITSELF INJECTED
    (`[from <sender>] <msg>`), matching it is cct recognising its own payload. It works on
    BOTH codex topologies because it reads codex's own record, which the open-descriptor
    scan cannot once a shared app-server daemon owns the file.
    Measured 2026-10-04: 1,526 rows, 1,476 distinct texts, 14 (about 1%) under more than one
    session_id. So EXACTLY ONE match is required; a repeated message is undecidable, not
    attributed (the two-open-rollouts rule). cwd and timestamp were rejected as guesses.
    """
    if not text:
        return ""
    path = os.path.join(cfg.codex_dir, "history.jsonl")
    try:
        # TAIL ONLY (GRW): the prompt matched here was injected moments ago, and history.jsonl
        # grows for the life of the codex install; reading all of it on every send that lacks an
        # id cost more each month. A match older than the window is "not found", as it always
        # was for a prompt codex never recorded.
        with open(path, "rb") as fh:
            size = fh.seek(0, os.SEEK_END)
            fh.seek(max(0, size - HISTORY_TAIL_BYTES))
            raw = fh.read()
        rows = raw.decode("utf-8", errors="replace").splitlines()
        if size > HISTORY_TAIL_BYTES:
            rows = rows[1:]  # the window starts mid-line
    except OSError:
        return ID_UNKNOWN  # we could not look; NOT "no such session"
    found = set()
    for ln in rows:
        if not ln.strip():
            continue
        try:
            d = json.loads(ln)
        except ValueError:
            continue  # a torn append is not a record
        if isinstance(d, dict) and d.get("text") == text:
            sid = str(d.get("session_id") or "")
            if sid:
                found.add(sid)
    if len(found) == 1:
        return found.pop()
    return ID_UNKNOWN if found else ""


def capture_by_text(cfg: Config, name: str, text: str) -> tuple[str, str]:
    """Reconcile the id implied by an injected prompt with the mapping. ``(id, note)``.

    Same rules as `capture`, only the SOURCE differs; shares `_reconcile` so the two paths
    cannot drift apart in how they treat a disagreement.
    """
    return _settle(cfg, name, id_from_history(cfg, text))


def capture_after_send(cfg: Config, m: dict[str, object] | None, name: str, text: str) -> str:
    """Capture from a just-injected prompt, if this session is a codex one still lacking an id.

    Decision AND capture live here, not at the call site, so both are testable without driving
    a live codex `send` (which stalls in the sandbox on pane-progress verification). Returns
    the id in force, or "" when nothing to do. Never raises: a send that SUCCEEDED must not
    be reported as failed.
    """
    mm = m or {}
    if mm.get("engine") != "codex" or str(mm.get("uuid") or "").strip():
        return ""
    try:
        return capture_by_text(cfg, name, text)[0]
    except OSError:
        return ""
