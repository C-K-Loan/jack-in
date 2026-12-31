"""Name resolution — TEST_SPEC section 1 (RES), lookup-only since #50-B (plan D2).

Pure logic: all environment access goes through a World so unit tests inject
fakes.

Single-arg `cct <X>` (2 rules + gated create — the 5-rule ladder is DEAD):
  1. X is a LIVE tmux session               -> attach (tmux authoritative, D6.9)
  2. X matches a record's name (v2-first via the mapping facade; title-scan
     recovery when NO record claims X)      -> resume. A BROKEN record on a
     session-id engine (empty engine_uuid / missing transcript) is an EXPLICIT
     ERROR naming the record — never silent-create (fork guard). Engines
     without session ids (codex/agy/opencode) revive through their own
     resume/continue path — empty engine_uuid is first-class there.
  3. else CREATE a session named X VERBATIM, gated by:
     a. bare role words REFUSE with the two-arg hint (exit 2);
     b. similar-name guard (edit distance vs live+records+registry, D6.7) —
        refusal exits 2 (#48b), --new overrides;
     c. exact-repo-name X adds a hint line only (not a block by itself).
Name synthesis (<X>-dev and friends) survives ONLY in zero-arg `cct`, two-arg
`cct <project> <role>`, and `cct up`. Role-word single-arg preemption DELETED.
CWD rule (owner, 2026-07-11): EVERY fresh spawn cwd=CCT_ROOT unless --project/--cwd;
the two-arg form counts as explicit project. Prefix-dir cwd inference is DEAD.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from . import mapping as mapping_mod
from . import names, orgs, registry, transcripts
from .errors import EXIT_BLOCKED, EXIT_FAILED, EXIT_USAGE, CctError, usage
from .tmuxctl import Tmux

if TYPE_CHECKING:
    from .config import Config

__all__ = ["Resolution", "SpawnArgs", "World", "guard_new_name", "resolve"]


@dataclass
class SpawnArgs:
    """Parsed spawn/attach arguments: a positional ladder plus flags."""

    positionals: list[str] = field(default_factory=list)
    id_uuid: str = ""
    quit_it: bool = False  # --i-quit-it: the user says the engine of an --id conversation quit
    engine: str = ""
    model: str = ""
    effort: str = ""  # --effort: reasoning effort, codex only (see Engine.supports_effort)
    project: str = ""
    cwd: str = ""  # --cwd <abs path>
    allow_topdir: bool = False  # --allow-topdir: human override of the non-org top-level refusal
    fleet: str = ""
    bench: bool = False  # --bench: the spawner's fleet's ONE bench sub-fleet (fleetreq.bench_fleet)
    account: str = ""
    force_new: bool = False
    force_new_identity: bool = False  # --force-new-identity: `--new` may reuse an ARCHIVED name
    # --would-accept: run every guard, spawn NOTHING (the `cct move` preflight)
    would_accept: bool = False
    allow_last: bool = False  # --last: resume codex by newest conversation anyway
    yolo: bool = False
    no_accept_inbound: bool = False
    detach: bool = False
    brief: str = ""
    tags: list[str] = field(default_factory=list)
    # --mcp (#101 Unit B): hand the NEW claude session cct's MCP server via `--mcp-config`
    # (a cct-owned file under CCT_DIR; no human config is written). Sticky in the mapping.
    mcp: bool = False
    # None inherits a recorded boolean on resume, else the host default.
    # Explicit --pty / --no-pty wins over both.
    pty: bool | None = None
    ttl: str = ""  # --ttl <dur|none> (cct-ident): kill+archive after this long; see cct/ttl.py
    test: bool = False  # --test: a test/sandbox agent, default TTL
    role: str = ""  # --role <profile>: which context docs a NEW agent is told to read (roles.py)
    host: str = ""  # --host <alias> spawns there; --local / --host here pins THIS host
    worktree: bool = False  # --worktree: own git worktree + branch (worktree.py)
    base: str = ""  # --base <ref>: the ref that worktree branches from (default HEAD)
    # M23 REVIVE: the recorded launch command a send-triggered revive replays ("" = this env).
    engine_cmd: str = ""
    engine_arg: str = ""  # --engine-arg (human only; cct/engineargs.py)
    adopted: bool = False  # `cct adopt`: the journal records this write as "adopt", not "spawn"


@dataclass
class Resolution:
    """Resolved spawn decision: name + mode (attach|resume|fresh) + cwd/uuid."""

    name: str
    mode: str  # attach | resume | fresh
    uuid: str = ""
    cwd: str = ""
    resume_status: str = ""  # set by lifecycle
    explicit_project: str = ""
    notes: list[str] = field(default_factory=list)


class World:
    """Real environment access; unit tests substitute a fake with the same API."""

    def __init__(self, cfg: Config) -> None:
        """Bind the config and its tmux wrapper."""
        self.cfg = cfg
        self.tmux = Tmux(cfg)

    def cwd(self) -> str:
        """Current working directory of the process."""
        return os.getcwd()

    def has_live(self, name: str) -> bool:
        """True if a live tmux session named `name` exists."""
        return self.tmux.has_session(name)

    def pane_dead(self, name: str) -> bool:
        """True if `name`'s pane holds a dead process that `remain-on-exit` kept."""
        return self.tmux.pane_dead(name)

    def live_names(self) -> list[str]:
        """Names of all live tmux sessions."""
        return self.tmux.list_session_names()

    def mapping(self, name: str) -> dict[str, Any] | None:
        """Mapping dict for `name`, or None."""
        return mapping_mod.load(self.cfg, name)

    def scan_title(self, title: str) -> list[tuple[Any, ...]]:
        """Transcripts whose newest customTitle == `title` (newest first)."""
        return transcripts.find_by_title(self.cfg, title)

    def is_repo(self, name: str) -> bool:
        """True if `<agent_root>/<name>` is a directory."""
        return os.path.isdir(os.path.join(self.cfg.agent_root, name))

    def known_names(self) -> set[str]:
        """Every known name (live sessions + mappings + registry)."""
        s = set(self.live_names())
        s.update(mapping_mod.all_names(self.cfg))
        s.update(registry.all_agent_names(self.cfg))
        return s


def _record_res(
    cfg: Config, name: str, m: dict[str, Any], *, force_new: bool, allow_last: bool = False
) -> Resolution | None:
    """Resolution for a name CLAIMED by a record, or None to fall to create (--new).

    Session-id engines (claude/dummy): a usable record (engine uuid + findable transcript)
    resumes; a BROKEN one (empty uuid, #35 fork debris, or transcript gone, #44 rot) raises
    the explicit fork-guard ERROR naming the record; silent-create over a claimed name is
    the incident class D2 exists to kill. Engines WITHOUT session ids (codex/agy/opencode):
    empty engine_uuid is first-class, and mode=resume hands the revive to the driver.
    """
    from . import engines

    uuid = (m.get("uuid") or "").strip()
    # FORK-COMPACT: the stored uuid names the file the conversation STARTED in and goes
    # stale while the session is live, so resolve forward on every lookup, never cached
    rolled = 0
    if uuid:
        uuid, rolled = transcripts.terminal_uuid(cfg, uuid)
    eng = engines.ENGINES.get(m.get("engine") or "claude")
    if eng is None or eng.supports_session_id:
        jf = transcripts.find_transcript(cfg, uuid) if uuid else None
        if uuid and jf:
            note = f"cct: resuming '{name}' via mapping uuid"
            if rolled:
                note = (
                    f"cct: resuming '{name}' via mapping uuid (followed {rolled} "
                    f"continued-in hop{'s' if rolled > 1 else ''} to {uuid[:8]})"
                )
            return Resolution(
                name=name,
                mode="resume",
                uuid=uuid,
                cwd=m.get("cwd") or "",
                notes=[note],
            )
        if uuid and _never_booted(m):
            # #50-B.1: a conversation that NEVER MATERIALIZED (mid-spawn crash) is COMPLETED,
            # not refused: a FRESH launch pinned to the same uuid via --session-id (not
            # --resume, which errors in-pane), loud by contract. Genuine #44 rot stays rc 3.
            return Resolution(
                name=name,
                mode="fresh",
                uuid=uuid,
                cwd=m.get("cwd") or "",
                notes=[
                    f"cct: recovering '{name}': record present, no conversation "
                    f"on disk — starting empty under the same identity"
                ],
            )
        if force_new:
            return None  # explicit override: create verbatim over the broken record
        why = (
            f"its transcript ({uuid}) is missing — #44 rot; it can never resume"
            if uuid
            else "it records NO conversation id (empty uuid — #35 fork debris)"
        )
        raise CctError(
            f"cct: '{name}' has a record (engine={m.get('engine') or 'claude'}"
            + (f", cct_uuid={m['cct_uuid']}" if m.get("cct_uuid") else "")
            + f") but it is BROKEN: {why}. Refusing to silently create a NEW "
            f"session over a claimed name (fork guard). Fix: `cct {name} --new` "
            f"to start fresh under this name, `cct adopt` to re-bind a "
            f"transcript.",
            EXIT_FAILED,
        )
    if eng.name in _REFUSE_WITHOUT_ID and not uuid and not allow_last:
        if force_new:
            return None  # `--new`: a launch that died left no id to resume, start fresh over it
        # CODEX-ID ruling (b): REFUSE, never fall back to --last, which takes the GLOBALLY
        # newest conversation (measured 2026-10-04: a daemon's conversation would have resumed
        # under cct-neutral-review's name). rc 1, not 3: no retry can fix it.
        raise CctError(
            f"cct: no session id captured for '{name}': cannot resume safely. "
            f"`codex resume --last` by hand if you accept the risk (it resumes the newest "
            f"codex conversation on this box, which may not be this one), "
            f"`cct {name} --last` to do the same through cct, "
            f"`cct {name} --new` to start an empty conversation under this name, "
            f"or `cct adopt <uuid> --as {name}` to bind the right conversation.",
            EXIT_USAGE,
        )
    note = f"cct: reviving '{name}' via engine '{eng.name}' (engine-owned resume)"
    if eng.name in _REFUSE_WITHOUT_ID and not uuid:
        note = (
            f"cct: --last OVERRIDE for '{name}': resuming the NEWEST codex conversation on this "
            f"box, which may not be this session's. Recorded as resume_status=last-override."
        )
    return Resolution(
        name=name,
        mode="resume",
        uuid=uuid,
        cwd=m.get("cwd") or "",
        notes=[note],
    )


# Engines whose session id IS capturable and whose "resume without one" is a cross-session
# hazard rather than a documented limitation. agy is NOT here: its id is not capturable today, so
# it keeps `--continue` and `ls` says the risk out loud instead (CODEX-ID ruling b).
_REFUSE_WITHOUT_ID = frozenset(["codex"])


# A mid-spawn crash is retried promptly; past this window a transcript-less record reads
# as rot and keeps the explicit rc-3 refusal (the SAFE arm, with --new/adopt hints).
_NEVER_BOOTED_WINDOW = 600.0  # seconds


def _never_booted(m: dict[str, Any]) -> bool:
    """True iff this record matches the mid-spawn-crash signature (#50-B.1).

    resume_status still 'none', the record seconds-old, the transcript never written. A
    garbled, ancient or future started_at fails the check and falls to the refusal arm.
    """
    if (m.get("resume_status") or "none") != "none":
        return False
    import time

    try:
        age = time.time() - float(m.get("started_at") or 0)
    except (TypeError, ValueError):
        return False
    return 0 <= age <= _NEVER_BOOTED_WINDOW


def _held_names(cfg: Config, live: dict[str, dict[str, Any]]) -> list[str]:
    """Names with a living pty holder or engine but no pane (`live`: the mappings that have one).

    `cct recover`'s rule, not only the "orphaned" state: a holder that has just lost its pane, or
    is still shutting its engine down, has not said so yet and the engine may still write.
    """
    from . import ptyholder, ptyhost

    try:
        files = os.listdir(cfg.pty_dir)
    except OSError:
        return []
    idents = {f[:-5] for f in files if f.endswith(".json") and ptyholder._IDENT.match(f[:-5])}  # noqa: SLF001
    idents -= {mapping_mod.session_ident(m, n) for n, m in live.items()}
    held = {i for i in idents if ptyhost.holder_pid(cfg, i) or ptyhost.engine_pid(cfg, i)}
    if not held:  # the normal case: no other mapping is read
        return []
    listing = mapping_mod.load_all_listing(cfg)
    return [n for n, m in listing.items() if mapping_mod.session_ident(m, n) in held]


def live_owner_of_uuid(world: World, uuid: str, *, exclude: str = "") -> str | None:
    """The LIVE session whose conversation this uuid IS, if any (RNI-03).

    FORK-COMPACT: compares against each live session's TERMINAL uuid, not its stored one.
    A rolled conversation is still that session's under a new id, and a stored-only
    comparison reports the hot file as unowned and licenses a second writer (the exact
    near-miss this unit came from). Scoped to live names, read through load_listing so a
    forward-refused mapping degrades to a skip.

    BOTH sides are resolved forward: `--id` may name an OLDER file of a rolled conversation.
    Live also means a HELD engine: its pane is gone, but it may still write the conversation.
    """
    if not uuid:
        return None
    uuid = transcripts.terminal_uuid(world.cfg, uuid)[0]
    live = {n: mapping_mod.load_listing(world.cfg, n) or {} for n in world.live_names()}
    for n in [*live, *_held_names(world.cfg, live)]:
        if n == exclude:
            continue
        m = live[n] if n in live else mapping_mod.load_listing(world.cfg, n) or {}
        stored = (m.get("uuid") or "").strip()
        if not stored:
            continue
        if stored == uuid:
            return n
        if transcripts.terminal_uuid(world.cfg, stored)[0] == uuid:
            return n
    return None


def _refuse_leaving_kept_engine(cfg: Config, name: str, uuid: str) -> None:
    """Refuse to point `name` at another conversation while its KEPT engine writes the old one.

    The launch would reattach that engine, not open `uuid`: the human gets the wrong conversation,
    and the mapping no longer says who writes the old one, so a second writer is let in later.
    Refused rather than stopped: the kept engine may be in the middle of a turn.
    """
    from . import ptyholder

    m = mapping_mod.load_listing(cfg, name) or {}
    if not m.get("pty") or not ptyholder.orphan_record(cfg, mapping_mod.session_ident(m, name)):
        return
    writes = transcripts.terminal_uuid(cfg, (m.get("uuid") or "").strip())[0]
    if writes != transcripts.terminal_uuid(cfg, uuid)[0]:
        raise CctError(
            f"cct: '{name}' lost its pane but its engine still runs, on conversation "
            f"{writes[:8] or '(unknown)'}, not {uuid[:8]}. Refusing to leave that engine "
            f"unrecorded. `cct {name}` opens it; or `cct kill {name}` stops it, then retry.",
            EXIT_FAILED,
        )


def refuse_second_writer(world: World, name: str, res: Resolution) -> None:
    """LIVE-ELSEWHERE IS A REFUSAL, on every path that opens a conversation under `name`.

    If a DIFFERENT live session's conversation IS this uuid, opening it makes a second writer
    on a hot file. The refusal names the fork that IS safe rather than silently handing back
    a clone. Asked by `resolve` (so `--would-accept` hears it too) and again by
    `lifecycle.prepare_session`, the one gate every launch, revive and restart goes through.
    """
    if res.uuid:
        _refuse_leaving_kept_engine(world.cfg, name, res.uuid)
    owner = live_owner_of_uuid(world, res.uuid, exclude=name)
    if owner:
        raise CctError(
            f"cct: '{name}' resolves to conversation {res.uuid[:8]}, which is ALREADY "
            f"LIVE as '{owner}' — opening it would make a second writer on a file that "
            f"session is still writing. Refusing. To work from it safely, FORK: "
            f"`cct branch --from {owner} <topic> --no-brief`.",
            EXIT_FAILED,
        )


def settle_rolled_pointer(world: World, name: str, res: Resolution) -> None:
    """Two rules that must fire together whenever a resolution lands on a uuid.

    1. LIVE-ELSEWHERE IS A REFUSAL (``refuse_second_writer``).
    2. PERSIST THE CORRECTED POINTER ONLY WHEN DORMANT: following ``continued-in`` is done
       fresh on every resolve, so the write is only an optimisation, and it is UNSAFE while
       a tmux host holds the name (publishing the id invites the second writer rule 1
       prevents).
    """
    refuse_second_writer(world, name, res)
    if res.mode != "resume" or not res.uuid:
        return
    m = mapping_mod.load_listing(world.cfg, name) or {}
    stored = (m.get("uuid") or "").strip()
    if stored and stored != res.uuid and not world.has_live(name):
        # The owner's history, written in the SAME write as the repoint and nowhere else; a live
        # rolled session gains its entry when it next settles (read verbs stay read-only)
        hist = transcripts.merge_history(
            m.get("history"), transcripts.chain_hops(world.cfg, stored)
        )
        mapping_mod.set_fields(world.cfg, name, uuid=res.uuid, history=hist, journal_op="repoint")


def _title_recovery(
    world: World, name: str, *, force_new: bool = False
) -> tuple[str | None, str, str]:
    """Title-scan recovery when NO record claims `name`: (uuid, cwd, note).

    Lookup, not synthesis (RES-07/09). Ambiguous titles REFUSE (RES-08); a title owned by
    a LIVE session REFUSES too (RNI-03: an unreconciled bare /rename, and --resume on a
    running conversation forks it). `--new` over a live-owned title is no match at all: the
    refusal offers it for "a genuinely new session", so it must never land on the live one.
    """
    matches = world.scan_title(name)
    if len(matches) >= 2:
        raise CctError(
            f"cct: AMBIGUOUS — {len(matches)} transcripts share the title '{name}'; "
            f"refusing to guess which to resume (a wrong pick forks the conversation). "
            f"Fix: open the right one manually and /rename it, then retry.",
            EXIT_FAILED,
        )
    if len(matches) == 1:
        _, uuid, cwd_field, jf = matches[0]
        owner = live_owner_of_uuid(world, uuid)
        if owner and force_new:
            return None, "", ""
        if owner:
            raise CctError(
                f"cct: '{name}' is the in-TUI title of the LIVE session '{owner}' — a "
                f"bare /rename cct has not reconciled yet. Resuming it under '{name}' "
                f"would FORK a running conversation. Fix: `cct {owner}` to attach it, "
                f"`cct rename {owner} {name}` to make the rename real, or "
                f"`cct {name} --new` for a genuinely new session.",
                EXIT_FAILED,
            )
        cwd = transcripts.derive_resume_cwd(world.cfg, jf, cwd_field)
        return uuid, cwd, f"resuming dormant '{name}' via transcript title"
    return None, "", ""


def former_name_owners(cfg: Config, name: str) -> list[str]:
    """Every session a rename moved AWAY from `name` (RNI-03), the record store's first.

    ONE RAW PASS over the store, not the per-name facade (~2.6 ms per name on a 387-record
    store, a full second on every fresh spawn, measured). Sound because ``former_name`` is
    written to BOTH surfaces: the v2 record is the authority, the mirror pass covers
    legacy / CCT_IDV2=off.
    """
    from . import ids as ids_mod
    from .jsonio import read_json

    found: list[str] = []
    if ids_mod.enabled(cfg):
        for _cid, rec in ids_mod.iter_raw_records(cfg):
            if rec.get("former_name") == name and rec.get("name"):
                found.append(str(rec["name"]))
    try:
        entries = sorted(os.listdir(cfg.map_dir))
    except OSError:
        entries = []
    for fn in entries:
        if not fn.endswith(".json"):
            continue
        m = read_json(os.path.join(cfg.map_dir, fn))
        if isinstance(m, dict) and m.get("former_name") == name:
            found.append(fn[:-5])
    return list(dict.fromkeys(found))


def _former_name_owner(cfg: Config, name: str) -> str | None:
    """The first of `former_name_owners`, or None."""
    owners = former_name_owners(cfg, name)
    return owners[0] if owners else None


def _impostor_guard(cfg: Config, name: str, sa: SpawnArgs) -> None:
    """Refuse a verbatim create over a name a RECORD still answers to (RNI-03).

    Incident 2026-08-19/20: a half-landed rename left the mapping under the OLD name, cct
    created a BLANK session under the NEW one and the owner found the history "gone". A name a
    record was renamed away from is not free. --new is the sanctioned override.
    """
    if sa.force_new or sa.id_uuid:
        return
    n = _former_name_owner(cfg, name)
    if n:
        raise CctError(
            f"cct: '{name}' is the FORMER name of '{n}' — a rename moved that "
            f"session away from this name. Creating '{name}' fresh would hand you a "
            f"BLANK session while the conversation you want sits under '{n}' "
            f"(the 2026-08-19 history-loss incident). Fix: `cct {n}` to open it, "
            f"`cct rename {n} {name}` to move the name back, or `cct {name} --new` "
            f"if you really do want a new, empty session here.",
            EXIT_BLOCKED,
        )


def default_host(cfg: Config, world: World, sa: SpawnArgs, name: str) -> str:
    """CCT_SPAWN_HOST when the fresh agent `name` is to be spawned there, else ''.

    Never for an explicit --host/--local, a `--would-accept` preflight, a name with a record
    here, or a hop already routed here (else two configured hosts bounce a spawn).
    """
    from . import where

    if sa.host or sa.would_accept or not cfg.spawn_host or where.already_routed(cfg):
        return ""
    return "" if world.mapping(name) is not None else cfg.spawn_host


def _fresh_cwd(
    cfg: Config,
    world: World,
    sa: SpawnArgs,
    explicit_project: str,
    name: str = "",
) -> str:
    """The CWD rule (RES-12..15). Only explicit signals move cwd off CCT_ROOT.

    A spawn bound for the default host is not checked here: its directories are on that host.
    """
    if name and default_host(cfg, world, sa, name):
        return sa.cwd
    if sa.cwd:
        p = sa.cwd
        if not os.path.isabs(p):
            raise usage(f"cct: --cwd must be an absolute path (got '{p}')")
        if not os.path.isdir(p):
            raise usage(f"cct: --cwd '{p}' does not exist — create it or fix the path")
        if not sa.allow_topdir and (why := orgs.topdir_refusal(cfg, p)):
            raise usage(why)
        return p
    if sa.project:
        p = _project_cwd(cfg, sa.project, sa.fleet)
        if not os.path.isdir(p):
            raise usage(
                f"cct: --project '{sa.project}' refers to {p} which does not exist. "
                f"Create the project dir or check the spelling. Refusing to launch."
            )
        return p
    if explicit_project:
        p = os.path.join(cfg.agent_root, explicit_project)
        if os.path.isdir(p):
            return p
        try:
            p = orgs.project_dir(cfg, explicit_project)
        except CctError:
            p = ""  # a RECORDED project with no org is not an error here; fall through
        if p and os.path.isdir(p):
            return p
    return _root_cwd(cfg)


def _project_cwd(cfg: Config, project: str, fleet: str) -> str:
    """Where `--project` points: the legacy depth-1 path if it is still there, else the org one.

    LEGACY FIRST and deliberately: the reorg left compat symlinks at the root, so a stored or
    typed depth-1 path still resolves and nothing that worked yesterday stops working. When it
    is NOT there the project lives at `<root>/<org folder>/<project>`, and `orgs.project_dir`
    refuses when no org knows the fleet or the project -- which is the message the operator
    needs instead of a path that cannot exist.

    WHAT THAT REFUSAL OFFERS depends on which name failed, and this sentence used to get it
    wrong: it named `cct org add-fleet` for both. A FLEET resolves through MEMBERSHIP, so that
    command ends its refusal. A PROJECT resolves by MEASUREMENT -- exactly one org folder already
    holding a directory of that name -- so no membership command can end it, and since d60320d
    the project-only refusal names the measurable fact and offers NO command (reviewer E1, and
    this docstring is reviewer G2: my own fix is what made it stale).
    """
    legacy = os.path.join(cfg.agent_root, project)
    if os.path.isdir(legacy):
        return legacy
    _folder, note = orgs.after_pull(
        cfg, lambda: orgs.org_folder_for(cfg, fleet=fleet, project=names.slug(project))
    )
    try:
        return orgs.project_dir(cfg, project, fleet=fleet)
    except CctError as e:
        raise CctError(f"{e}{note}", e.exit_code) from e


def _root_cwd(cfg: Config) -> str:
    """The agent root as a cwd, or a refusal when it is write-locked.

    `CCT_START_IN=here` asks for the current directory instead, root or not.

    THE PERMISSION DECIDES, not a policy constant. `~/Agent` is chmod a-w and holds only org
    folders (owner, 2026-11-09), so a session launched there cannot write a single file it needs.
    It used to launch ANYWAY and crash later, after the engine was already up, on the first
    makedirs -- the failure this unit exists for. Keyed on `os.access` so a host without the
    lock, and the test sandbox, keep the pre-lock behaviour byte for byte: the refusal appears
    exactly where the root is actually unusable.
    """
    start_here = cfg.env.get("CCT_START_IN") == "here"
    if not start_here and os.access(cfg.agent_root, os.W_OK):
        return cfg.agent_root
    if start_here or not os.path.isdir(cfg.agent_root):
        # No agent root on this host (a fresh install): the shell's own directory is the
        # project. The lock text below is only true where the root exists.
        here = os.getcwd()
        if os.access(here, os.W_OK):
            return here
        why = "CCT_START_IN=here" if start_here else f"no agent root at {cfg.agent_root}"
        raise usage(
            f"cct: {why} and the current directory is not writable. Pass --cwd <absolute path>"
            f"{'' if start_here else ' or set CCT_ROOT'}."
        )
    raise usage(
        f"cct: {cfg.agent_root} is write-locked and holds only org folders, so there is no "
        f"project to work in. Pass one: --project <repo> or --fleet <name> (both resolve "
        f"through the org registry), or --cwd <absolute path>."
    )


def _typo_guard(world: World, name: str, sa: SpawnArgs) -> None:
    """Refuse a fresh spawn near an existing name (RES-16..18): live + records + registry.

    Exits BLOCKED=2 (#48b: a refusal that prints suggestions must never look like
    success to a calling agent). --new bypasses it.
    """
    if sa.force_new or sa.id_uuid:
        return
    near = names.near_misses(name, world.known_names(), maxd=2)
    if near:
        live = set(world.live_names())
        lines = [f"cct: no existing session '{name}'. Did you mean:"]
        lines.extend(f"        cct {n}" + ("   (live)" if n in live else "") for n in near)
        lines.append(f"      …or create a NEW session named '{name}':  cct {name} --new")
        raise CctError("\n".join(lines), EXIT_BLOCKED)


def guard_new_name(cfg: Config, world: World, name: str, sa: SpawnArgs) -> None:
    """Every gate a name must pass before cct MINTS a session under it (BRANCH-AS).

    The two refusals `resolve` runs before a verbatim create, behind one name so a path
    that mints a name WITHOUT resolve (`cct branch --as`) refuses identically; a guard that
    fires on one entrance has a back door (SND-18, one layer up). Order unchanged: the
    former-name claim first (the more specific answer), then the near-miss list. `--new` /
    `--id` bypass both.
    """
    mapping_mod.refuse_archived(
        cfg,
        name,
        force_new=sa.force_new,
        ident=sa.id_uuid,
        check=sa.would_accept,
        new_identity=sa.force_new_identity,
    )
    _impostor_guard(cfg, name, sa)
    _typo_guard(world, name, sa)


def _refuse_paneless(cfg: Config, name: str) -> None:
    """Refuse a registered pane-less identity (CALLS, kind=call) on every resolve path.

    It has no pane to attach to and no transcript to resume: falling through would START one
    under its name. Asked ahead of has_live on purpose: even a rogue live session with that
    name must not shadow the registered identity.
    """
    from . import headless

    headless.refuse_verb(
        cfg,
        name,
        "attach",
        "its body is not a tmux pane, so there is nothing to attach to, resume or spawn",
    )


def _forced_res(cfg: Config, world: World, name: str, uuid: str) -> Resolution:
    """`--id <uuid>` under `name` (RES-24): lookup by definition, refused when live elsewhere."""
    res = Resolution(
        name=name,
        mode="resume",
        uuid=uuid,
        cwd=(world.mapping(name) or {}).get("cwd")
        or _resume_cwd_from_transcript(cfg, uuid)
        or cfg.agent_root,
        notes=[f"cct: forcing resume of {uuid} as '{name}'"],
    )
    refuse_second_writer(world, name, res)
    return res


def resolve(cfg: Config, world: World, sa: SpawnArgs) -> Resolution:  # noqa: C901, PLR0911, PLR0912
    """SpawnArgs -> Resolution. Raises CctError on every refusal path."""
    if sa.id_uuid:
        sa.id_uuid = names.validate_uuid(sa.id_uuid)
    if sa.project:
        names.validate_name(sa.project, what="--project value")
    pos = [p for p in sa.positionals if p != ""]
    if len(pos) > 2:
        raise usage(
            f"cct: too many arguments ({' '.join(pos)}) — usage: "
            f"cct [<project>] [<role>|<name>] [flags]"
        )

    explicit_project = ""
    name = None

    if len(pos) == 2:
        p, r = names.slug(pos[0]), names.slug(pos[1])
        names.validate_name(p, what="project")
        names.validate_name(r, what="role")
        notes = []
        if not names.is_role(r):
            notes.append(f"cct: warn — role '{r}' off-standard ({' '.join(names.VALID_ROLES)})")
        name = f"{p}-{r}"
        explicit_project = p
        res = _mode_for(cfg, world, sa, name, explicit_project)
        res.notes = notes + res.notes
        return res

    if len(pos) == 1:
        X = names.slug(pos[0])  # noqa: N806 — X mirrors the D2 <X> in the module docstring
        names.validate_name(X)
        mapping_mod.refuse_archived(
            cfg,
            X,
            force_new=sa.force_new,
            ident=sa.id_uuid,
            check=sa.would_accept,
            new_identity=sa.force_new_identity,
        )
        _refuse_paneless(cfg, X)
        if world.has_live(X):  # D2.1 live -> attach (tmux authoritative, D6.9;
            # grandfathers live sessions named like role words — RES-04 class)
            return Resolution(
                name=X, mode="attach", notes=[f"cct: attaching to live session '{X}'"]
            )
        if sa.id_uuid:  # RES-24 forced uuid — lookup by definition
            return _forced_res(cfg, world, X, sa.id_uuid)
        m = world.mapping(X)  # D2.2 record lookup (v2-first via the facade)
        if m is not None:
            rec_res = _record_res(cfg, X, m, force_new=sa.force_new, allow_last=sa.allow_last)
            if rec_res is not None:
                rec_res.cwd = rec_res.cwd or cfg.agent_root
                settle_rolled_pointer(world, X, rec_res)
                return rec_res
        else:
            # no record: RES-07/08/09 (+ RNI-03 live-title refusal)
            uuid, cwd, note = _title_recovery(world, X, force_new=sa.force_new)
            if uuid:
                return Resolution(
                    name=X,
                    mode="resume",
                    uuid=uuid,
                    cwd=cwd or cfg.agent_root,
                    notes=[f"cct: {note}"],
                )
        # D2.3 create VERBATIM (no synthesis), gated:
        if names.is_role(X):  # a. bare role word -> refuse + the two-arg hint
            raise CctError(
                f"cct: '{X}' is a role word, and single-arg role spawning is "
                f"gone (#50-B) — use `cct <project> {X}` (explicit), or bare "
                f"`cct` from the project dir (infers <project>-dev).",
                EXIT_BLOCKED,
            )
        notes = []
        if world.is_repo(X):  # c. repo name is a HINT, never a block by itself
            notes.append(
                f"cct: note — '{X}' is a repo in {os.path.basename(cfg.agent_root)}/; "
                f"did you mean `cct {X} dev`? (creating a session named '{X}' verbatim)"
            )
        names.validate_spawn_name(X, test_mode=cfg.test_mode)  # RES-27, after grandfathers
        guard_new_name(cfg, world, X, sa)  # RNI-03 former-name + b. near-miss, exit 2
        return Resolution(
            name=X,
            mode="fresh",
            uuid="",
            cwd=_fresh_cwd(cfg, world, sa, "", X),
            notes=notes,
        )

    # zero args: project from $PWD, role=dev
    name = f"{orgs.project_of_cwd(cfg, world.cwd())}-dev"
    return _mode_for(cfg, world, sa, name, "")


def _resume_cwd_from_transcript(cfg: Config, uuid: str) -> str:
    jf = transcripts.find_transcript(cfg, uuid)
    if not jf:
        return ""
    _, _, cwd = transcripts.scan_transcript(jf)
    return transcripts.derive_resume_cwd(cfg, jf, cwd)


def _mode_for(
    cfg: Config, world: World, sa: SpawnArgs, name: str, explicit_project: str
) -> Resolution:
    """Attach-or-resume-or-fresh for a SYNTHESIZED name (two-arg / zero-arg / up).

    Same record semantics as the single-arg path (SPN-05): never fresh while a record
    claims the name (RES-06/SPN-04); a BROKEN record is _record_res's explicit error.
    """
    names.validate_name(name)
    mapping_mod.refuse_archived(
        cfg,
        name,
        force_new=sa.force_new,
        ident=sa.id_uuid,
        check=sa.would_accept,
        new_identity=sa.force_new_identity,
    )
    _refuse_paneless(cfg, name)
    if world.has_live(name):
        return Resolution(
            name=name,
            mode="attach",
            explicit_project=explicit_project,
            notes=[f"cct: attaching to existing '{name}'"],
        )
    if sa.id_uuid:
        forced = _forced_res(cfg, world, name, sa.id_uuid)
        forced.explicit_project = explicit_project
        return forced
    m = world.mapping(name)
    if m is not None:
        res = _record_res(cfg, name, m, force_new=sa.force_new, allow_last=sa.allow_last)
        if res is not None:
            settle_rolled_pointer(world, name, res)
        if res is not None:
            res.cwd = res.cwd or cfg.agent_root
            res.explicit_project = explicit_project
            return res
    else:
        uuid, cwd, note = _title_recovery(world, name, force_new=sa.force_new)
        if uuid:
            return Resolution(
                name=name,
                mode="resume",
                uuid=uuid,
                cwd=cwd or cfg.agent_root,
                explicit_project=explicit_project,
                notes=[f"cct: {note}"],
            )
    # RES-27: a FRESH spawn into a reserved name is refused, but only AFTER the attach and
    # resume checks, so a grandfathered session named like a reserved word still resolves
    names.validate_spawn_name(name, test_mode=cfg.test_mode)
    guard_new_name(cfg, world, name, sa)  # RNI-03 + near-miss, synthesized-name path
    return Resolution(
        name=name,
        mode="fresh",
        uuid="",
        cwd=_fresh_cwd(cfg, world, sa, explicit_project, name),
        explicit_project=explicit_project,
    )
