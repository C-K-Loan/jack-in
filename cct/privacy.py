"""Private fleets: no pane or transcript TEXT of a private fleet's agents is read, shown or stored.

A fleet is private when its fleet-scope setting `private` is `{"on": true}` (default: not
private). Only the human sets it: `cct org set-private <org> --fleet F on|off`, on the same
human-only gate and `isolation-audit.jsonl` as `cct org set-net` (an agent is refused, both ways).

`is_private(cfg, name)` is the ONE predicate (name -> fleet via the mapping; an unknown name or
fleet is NOT private). Readers that would show or store agent-written text ask it at the SOURCE
and return `STUB` / skip the agent: `cct peek` (and the MCP peek), `cct draft`, `cct rollback`,
panegone, digest and fleet-report status text, and the dash chat view, chat list and chat
search. The dash imports
nothing from cct, so every `set-private` also writes the mirror `~/.cct/private-fleets.json`.

A reader that LISTS rows keeps the row and passes it through `blank` (or asks `hidden`): `log`,
`peek`'s recent messages, `inbox`, `wait --idle` reasons, `who`/`ls` task lines, titles and codex
errors, `task`, `project ls`, `outbox`, `set-task --name`, the child report and `send`'s dialog
hint. That one rule, for every reader:

  * no private fleet exists (and the list is not `undecided`): nothing is hidden;
  * while the list is `undecided` EVERY fleet counts as private: an agent reads only its own text
    and its fleet's. A row written then notes its fleets apart (`undecided_fleet`): the note counts
    only while the list is still undecided or when that fleet is private, never for good;
  * a party is placed by any name, former name, uuid, cct_uuid or earlier conversation uuid of
    an active or archived mapping, by being a fleet's own name, or is a fixed system sender;
  * a party that cannot be placed (or whose mapping is unreadable) counts as PRIVATE;
  * new bus, ledger, task and project rows carry `stamp`, so a reused name stays hidden;
  * the human's labels are system senders; a name on another host is unplaced;
  * a row stamped private stays private while any private fleet exists, whatever it is called now;
  * a PROVEN caller (process tree, never a claimed name; none inside the daemon) reads its own
    text and its fleet's, placed only by its OWN active mapping: never by a former name.

WHERE THE LIST COMES FROM, and what a lost or damaged source means (it fails CLOSED):

  * The settings store (`settings.json`, or the DB when that store is on it) is the primary source.
    A fleet the mirror names is private too, and so is one whose last accepted `set-private` in
    `isolation-audit.jsonl` was `on` while the store has no row for it: a union, so losing one
    source never opens a fleet that another still names.
  * The store cannot be read (no permission, empty, not JSON, no database): nobody can say which
    fleets are private, so EVERY agent and fleet counts as private, with one stderr line that names
    the file. The same when `settings.json` is missing on a host that has had a private fleet: each
    `set-private` leaves an audit row and the mirror, so either one proves the file was lost. With
    neither, this is a fresh host and nothing is private.
  * WHOSE sources: every view `hostcfg` has of this host (its own profile and home first, the
    account's, the caller's last), never the caller's environment alone. `CCT_DIR`, `CCT_MAP_DIR`,
    `HOME`, `CCT_DB` and the like may add a private fleet and never hide one: private in ANY view
    is private, and an agent's fleet is looked up in every view's mappings.
  * WHO MAY READ IT is the other way round: only the host's OWN views (`hostcfg.own_views`) say
    which fleet the caller is in, which text is its own, what the human and this host are called,
    and which agents are known at all. None, or an unreadable one: no member, and nobody is known.
  * Private by inference hides text; it never permits a DELETE (`is_inferred`, asked by `cct
    transcripts purge`), and an undecided store stops the backup instead of copying.

NOT blocked, because delivering to the agent needs them and they show or store nothing: send
verify, the draft guard and queue proof, the monitor/healer/wedge/boxstuck/apierr/autoresume
classification (in memory), and context-token and last-activity metadata. The human can still
attach with `cct <name>` (tmux attach).

The transcript backup does NOT back a private fleet up: a private fleet's `backup` flag defaults to
off and `set-private on` records it off (`cct/backupflag.py`; copies that already exist are
listed by the dry run of `cct transcripts purge`; nothing removes them).
"""

from __future__ import annotations

import contextlib
import json
import os
import socket
import sqlite3
import sys
import time
from typing import TYPE_CHECKING, Any, NamedTuple

from . import db, dbsmall, hostcfg, isolation, legacy, orgs, settings
from . import mapping as mapping_mod
from .errors import EXIT_BLOCKED, EXIT_OK, CctError, usage
from .jsonio import read_json, write_json_atomic

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

    from .config import Config

__all__ = [
    "EXIT_PRIVATE",
    "STAMP_KEYS",
    "STUB",
    "UNPLACED",
    "blank",
    "command",
    "fleets_of",
    "hidden",
    "host_views",
    "is_inferred",
    "is_no_agent",
    "is_private",
    "is_private_fleet",
    "judges",
    "may_be_private",
    "no_caller",
    "private_fleets",
    "proven_caller",
    "proven_fleet",
    "refuse",
    "reset",
    "row_hidden",
    "stamp",
    "stub_for",
    "undecided",
    "views",
]

SETTING_KEY = "private"
EXIT_PRIVATE = 10  # a read refused because the agent's fleet is private: no text, not a failure
STUB = "private agent: content not shown"
CACHE_TTL_S = 3.0  # one sweep's worth: a flag change reaches every reader within this
MIRROR = "private-fleets.json"
AUDIT = "isolation-audit.jsonl"
UNPLACED = "?"  # the fleet of a party nobody can place
STAMP_KEYS = ("private_fleet", "undecided_fleet", "private_ids")  # what `stamp` writes on a row
# Senders that are cct itself or the human, never an agent.
SYSTEM_NAMES = frozenset(
    {
        "human", "cct", "cct-monitor", "cct-digest", "cct auto-alert", "cct-autorevive",
        "cct-sentinel", "cct-reaper", "cct-harness-system",
    }
)  # fmt: skip

_Index = dict[str, tuple[set[str], set[str]]]  # key -> (fleets, cct_uuids)
_INDEX: dict[tuple[Any, ...], tuple[float, _Index]] = {}
_CALLER: dict[str, tuple[float, str]] = {}
_NO_CALLER: list[bool] = []  # non-empty while the daemon runs a verb: its tree is not the client's


@contextlib.contextmanager
def no_caller() -> Iterator[None]:
    """Nobody is the caller in here."""
    _NO_CALLER.append(True)
    try:
        yield
    finally:
        _NO_CALLER.pop()


class _Sources(NamedTuple):
    """What one view says: the fleets its store has on, all named ones, and what was lost."""

    stored: frozenset[str]
    named: frozenset[str]
    lost: str  # the store's file when it cannot say who is private, else ''
    isolated: frozenset[str] = frozenset()  # private because isolation is on (org markers too)
    folders: frozenset[str] = frozenset()  # the folders of isolated orgs


class _Known(NamedTuple):
    """What every view of this host says together."""

    own: _Sources  # the caller's own view: the one a write goes to
    named: frozenset[str]
    lost: tuple[str, ...]
    views: tuple[Config, ...]  # what may HIDE: any of them
    host: tuple[Config, ...]  # what may SHOW: the host's own, nothing of the caller's environment
    isolated: frozenset[str] = frozenset()  # of every view
    folders: frozenset[str] = frozenset()


_CACHE: dict[tuple[Any, ...], tuple[float, _Known]] = {}
_NOTED: set[str] = set()  # the lost files already named on stderr by this process


def reset() -> None:
    """Forget the cached fleet set, mappings and caller (the writer calls it; tests too)."""
    _CACHE.clear()
    _INDEX.clear()
    _CALLER.clear()
    _NOTED.clear()


def _mirrored(cfg: Config) -> frozenset[str]:
    """The fleets the mirror names (none when it is missing or unreadable).

    Not the ones it names for their isolation alone: those are asked live, or they would stay
    private for ever.
    """
    doc = read_json(os.path.join(cfg.cct_dir, MIRROR))
    got = doc.get("fleets") if isinstance(doc, dict) else None
    if not isinstance(got, list):
        return frozenset()
    boxed = doc.get("isolated") if isinstance(doc.get("isolated"), list) else []
    return frozenset(str(f) for f in got) - frozenset(str(f) for f in boxed)


def _audited(cfg: Config) -> dict[str, bool] | None:
    """{fleet: on} of the last accepted `set-private` per fleet; None when the log is unreadable."""
    out: dict[str, bool] = {}
    try:
        with open(os.path.join(cfg.cct_dir, AUDIT), encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if '"set-private"' not in line:
                    continue
                try:
                    r = json.loads(line)
                    if r["verb"] == "set-private" and r["verdict"] == "ok":
                        out[str(r["scope"]).rpartition("/")[2]] = r["to"]["on"] is True
                except (ValueError, KeyError, TypeError):
                    continue  # a torn line says nothing about any fleet
    except FileNotFoundError:
        return {}
    except OSError:
        return None
    return out


def _store_path(cfg: Config) -> str:
    """The file behind the settings store on this host."""
    if db.enabled(cfg, "settings"):
        return db.primary_path(cfg) if db.is_primary(cfg) else db.replica_path(cfg)
    return dbsmall.path(cfg, "settings")


def _registry_path(cfg: Config) -> str:
    """The file behind the org registry on this host."""
    if db.enabled(cfg, "orgs"):
        return db.primary_path(cfg) if db.is_primary(cfg) else db.replica_path(cfg)
    return orgs.path(cfg)


def _read(cfg: Config) -> _Sources:
    """Ask every source of one view (see the module text for the rule)."""
    audited, mirror = _audited(cfg), os.path.join(cfg.cct_dir, MIRROR)
    path = _store_path(cfg)
    rows: dict[str, Any] = {}
    boxed: frozenset[str] = frozenset()
    folders: frozenset[str] = frozenset()
    try:
        listed = settings.rows(cfg, quietly=True)
        for r in listed:
            if r["scope_kind"] == "fleet" and r["key"] == SETTING_KEY:
                rows[str(r["scope"])] = r.get("value")
        # the store reads a missing file as "no settings": right only where none was ever private
        lost = (
            not db.enabled(cfg, "settings")
            and not os.path.exists(path)
            and (audited is None or bool(audited) or os.path.lexists(mirror))
        )
    except Exception:  # noqa: BLE001 -- fail closed: whatever broke, nobody can say who is private
        lost, listed = True, []
    broken = path if lost else ""
    try:
        boxed, folders, unsure = isolation.private_scopes(
            cfg, listed, lambda: orgs.registry_doc(cfg)[0]
        )
    except Exception:  # noqa: BLE001 -- fail closed: the registry cannot say who is isolated
        unsure = True
    if unsure:
        broken = broken or _registry_path(cfg)
    stored = frozenset(f for f, v in rows.items() if isinstance(v, dict) and v.get("on") is True)
    logged = frozenset(f for f, on in (audited or {}).items() if on and f not in rows)
    boxed |= {_org_marker(f) for f in folders}
    named = stored | _mirrored(cfg) | logged | boxed
    return _Sources(stored, named, broken, boxed, folders)


def _org_marker(folder: str) -> str:
    """The "fleet" of an agent that is directly in an isolated org (no fleet name has a colon)."""
    return f"org:{folder}"


def _fleet_of(cfg: Config, m: dict[str, Any]) -> str:
    """The fleet of a mapping; for one without, the isolated org whose folder holds its cwd."""
    if fleet := str(m.get("fleet") or ""):
        return fleet
    folder = _folder_holding(cfg, str(m.get("cwd") or ""), _known(cfg).folders)
    return _org_marker(folder) if folder else ""


def _folder_holding(cfg: Config, cwd: str, folders: frozenset[str]) -> str:
    """The one of the org `folders` that holds `cwd`, where it really is or as written."""
    if not cwd:
        return ""
    for folder in sorted(folders):
        root = os.path.join(os.path.abspath(cfg.agent_root), folder)
        for at, here in (
            (os.path.realpath(root), os.path.realpath(cwd)),
            (root, os.path.abspath(cwd)),
        ):
            if here == at or here.startswith(at + os.sep):
                return folder
    return ""


def _where(cfg: Config) -> tuple[Any, ...]:
    """All that decides which files and tables a view reads."""
    stores = tuple(sorted(cfg.db_stores)) if cfg.db_enabled else ()
    return cfg.home, cfg.cct_dir, cfg.map_dir, cfg.db_dir, cfg.db_primary, stores, _store_path(cfg)


def _views(cfg: Config) -> tuple[tuple[Config, ...], str]:
    """(every distinct view of this host, the caller's last; the profile that cannot be used)."""
    try:
        account = hostcfg.account_view(cfg)
        found = [*(hostcfg.registries(account) if account else []), *hostcfg.registries(cfg)]
    except Exception:  # noqa: BLE001 -- fail closed: the host cannot say where its settings are
        return (cfg,), os.path.join(hostcfg.host_home(cfg), ".cct", "config")
    return tuple({_where(v): v for v in found}.values()), ""


def _host(cfg: Config) -> tuple[Config, ...]:
    """The host's own views, () when it has none or cannot say: nobody is a member then."""
    home = hostcfg.account_home()
    if not home:
        return ()
    try:
        with (
            contextlib.suppress(FileNotFoundError),
            open(os.path.join(home, ".cct", "config"), "rb"),
        ):
            pass  # an unreadable profile would read as an empty one
        return tuple(hostcfg.own_views(cfg))
    except Exception:  # noqa: BLE001 -- fail closed: the host cannot say where its records are
        return ()


def _labels(cfg: Config) -> frozenset[str]:
    """The human's labels that the host's own views AND the caller's agree on.

    The label is the account's own word, but whether an agent holds that name is looked up in the
    view's mappings: with a folder of its own the caller could pass that agent off as the
    human.
    None when the host has no view of its own.
    """
    from .display import human_labels

    if not (own := _known(cfg).host):
        return frozenset()
    return frozenset.intersection(*(human_labels(v) for v in (*own, cfg)))


def _known(cfg: Config) -> _Known:
    """What all views say, read at most once per CACHE_TTL_S; a lost file is named once."""
    now, key = time.monotonic(), _where(cfg)
    hit = _CACHE.get(key)
    if hit and now - hit[0] < CACHE_TTL_S:
        return hit[1]
    views, profile = _views(cfg)
    said = [_read(v) for v in views]
    own = said[[_where(v) for v in views].index(key)]
    lost = tuple(dict.fromkeys(p for p in (profile, *(s.lost for s in said)) if p))
    host, named = _host(cfg), frozenset().union(*(s.named for s in said))
    boxed = frozenset().union(*(s.isolated for s in said))
    folders = frozenset().union(*(s.folders for s in said))
    got = _Known(own, named, lost, views, host, boxed, folders)
    _CACHE[key] = (now, got)
    for path in [p for p in lost if p not in _NOTED]:
        _NOTED.add(path)
        print(
            f"cct privacy: {path} is missing or cannot be read: every fleet counts as private"
            " until it is restored (or set again with `cct org set-private`)",
            file=sys.stderr,
        )
    return got


def _fleets(cfg: Config) -> frozenset[str]:
    """The fleets some source names as private."""
    return _known(cfg).named


def judges(cfg: Config) -> tuple[Config, ...]:
    """The caller's view and the host's own ones: each may hide a row. () when the host has none."""
    host = _known(cfg).host
    return tuple({_where(v): v for v in (*host, cfg)}.values()) if host else ()


def undecided(cfg: Config) -> bool:
    """True when the settings store is lost or unreadable: every fleet then counts as private."""
    return bool(_known(cfg).lost)


def is_inferred(cfg: Config, fleet: str) -> bool:
    """True when `fleet` counts as private but the store does not say so: never DELETE on that."""
    return is_private_fleet(cfg, fleet) and fleet not in _known(cfg).own.stored


def stored_private(cfg: Config) -> frozenset[str]:
    """The fleets the human's set-private flag (not only isolation) says are private."""
    return _known(cfg).own.stored


def private_fleets(cfg: Config) -> frozenset[str]:
    """Every fleet NAMED private by some source. While `undecided`, the others are private too."""
    return _fleets(cfg)


def _in_fleets(cfg: Config, name: str, fleets: frozenset[str]) -> bool:
    """Does this view place `name` in one of `fleets`, or have a mapping that cannot be loaded?"""
    try:
        m = mapping_mod.load(cfg, name)
    except CctError:  # written by a newer cct
        return True
    if m is None:
        return os.path.exists(mapping_mod.path(cfg, name))
    return _fleet_of(cfg, m) in fleets


def fleets_of(cfg: Config, name: str) -> set[str]:
    """Every fleet some view puts agent `name` in; `UNPLACED` for a mapping that cannot be read.

    So a readable mapping in one view never speaks for a damaged one in another. `UNPLACED` alone
    when no view has a mapping of it.
    """
    out = set()
    for v in _known(cfg).views:
        try:
            m = mapping_mod.load(v, name)
        except CctError:  # written by a newer cct
            m = {}
        if m:
            out.add(_fleet_of(v, m))
        elif m is not None or os.path.exists(mapping_mod.path(v, name)):
            out.add(UNPLACED)
    return out or {UNPLACED}


def may_be_private(cfg: Config, name: str) -> bool:
    """`is_private` for a caller about to ACT on the pane: True as well when it cannot be read.

    With a private fleet on this host an agent whose mapping is missing or unreadable could be one
    of its agents, so only mappings that were read and name other fleets say no.
    """
    try:
        if undecided(cfg):
            return True
        fleets = _fleets(cfg)
        return bool(fleets) and bool(fleets_of(cfg, name) & (fleets | {UNPLACED}))
    except Exception:  # noqa: BLE001 an unreadable store is "it may be private"
        return True


def is_private(cfg: Config, name: str) -> bool:
    """True when agent `name` belongs to a private fleet, or its mapping file cannot be read.

    So is EVERY name while the list itself is `undecided`, the human's and '' included: this answers
    for the target of a read too. An agent cct has never heard of is otherwise not private here
    (rows are stricter: see `hidden`).
    """
    if undecided(cfg):
        return True
    fleets = _fleets(cfg)
    if not fleets:  # the default: no mapping read at all
        return False
    # in every view: a caller with other mappings does not know the agent, the host does
    return any(_in_fleets(v, name, fleets) for v in _known(cfg).views)


def is_private_fleet(cfg: Config, fleet: str) -> bool:
    """True when `fleet` itself is private (for readers keyed by fleet, not by agent)."""
    return undecided(cfg) or fleet in _fleets(cfg)


def is_no_agent(cfg: Config, name: str) -> bool:
    """True for a SENDER that is cct itself, the human or nobody; an unplaced name is an agent."""
    return not _norm(cfg, name)


def _index(cfg: Config) -> _Index:
    """Every key that names an agent in this view -> the fleets and cct_uuids it may mean."""
    now, view = time.monotonic(), _where(cfg)
    hit = _INDEX.get(view)
    if hit and now - hit[0] < CACHE_TTL_S:
        return hit[1]
    out: _Index = {}
    for archived in (False, True):
        for name, m in mapping_mod.load_all_listing(cfg, archived=archived).items():
            fleet = _fleet_of(cfg, m) if m else UNPLACED
            ident = str(m.get("cct_uuid") or name)
            history = [h.get("uuid") for h in m.get("history") or [] if isinstance(h, dict)]
            for key in (name, m.get("former_name"), m.get("uuid"), m.get("cct_uuid"), *history):
                if key:
                    fleets, ids = out.setdefault(str(key), (set(), set()))
                    fleets.add(fleet)
                    ids.add(ident)
    _INDEX[view] = (now, out)
    return out


def _norm(cfg: Config, name: object) -> str:
    """The party a row's sender or receiver names: '' for cct and the human, else a local name.

    `name@host` and `host:name` are `name` on THIS host only; elsewhere the same spelling is
    another agent, which nothing here can place.
    """
    from .display import is_voice_label

    s = str(name or "")
    # `<human> via <front end>`: every own view of the host must call that name the human too
    if (own := _known(cfg).host) and all(is_voice_label(v, s) for v in (*own, cfg)):
        return ""
    if s.split("@", 1)[0] in SYSTEM_NAMES | _labels(cfg) | {"human-cli"}:
        return ""
    if "@" in s:
        s, host = s.split("@", 1)
    elif ":" in s:
        host, s = s.split(":", 1)
    else:
        return s
    # by the host's own word: the caller's CCT_HOST could make another host's agent a local one
    here = {"localhost", socket.gethostname(), *(v.host_label for v in _known(cfg).host)}
    return s if host in here | {h.split(".")[0] for h in here} else UNPLACED


def _own_hits(cfg: Config, names: Iterable[str]) -> list[tuple[set[str], set[str]]]:
    """What the host's OWN mappings say `names` mean; [] when they do not know or cannot be read."""
    try:
        return [hit for v in _known(cfg).host for n in names if (hit := _index(v).get(n))]
    except (OSError, CctError, sqlite3.Error, ValueError):
        return []


def _own_fleet(cfg: Config, name: str) -> bool:
    """Is `name` a fleet in the host's own registry?"""
    try:
        return any(orgs.org_of_fleet(v, name) is not None for v in _known(cfg).host)
    except (OSError, CctError, sqlite3.Error, ValueError):
        return False


def _places(cfg: Config, name: str, private: frozenset[str]) -> tuple[set[str], set[str]]:
    """The fleets and cct_uuids `name` may mean in any view.

    `UNPLACED` is among them unless one of the host's OWN views knows the name: a mapping the
    caller planted may add a fleet, never turn an agent the host cannot place into an ordinary one.
    """
    if name in private:
        return {name}, set()
    hits = [hit for v in _known(cfg).views if (hit := _index(v).get(name))]
    fleets, ids = {f for hit in hits for f in hit[0]}, {i for hit in hits for i in hit[1]}
    if not _own_hits(cfg, (name,)):
        fleets.add(name if not hits and _own_fleet(cfg, name) else UNPLACED)
    return fleets, ids


def proven_caller(cfg: Config) -> str:
    """The session the PROCESS TREE says is asking, or '': a claimed name proves nothing."""
    from . import provenance  # local: provenance imports lifecycle
    from .resolve import World

    if _NO_CALLER:
        return ""
    now = time.monotonic()
    hit = _CALLER.get(cfg.cct_dir)
    if hit and now - hit[0] < CACHE_TTL_S:
        return hit[1]
    try:
        name, grade = provenance.decide(provenance.gather(cfg, World(cfg)))
    except CctError:
        name, grade = "", ""
    name = name if grade == provenance.ESTABLISHED else ""
    _CALLER[cfg.cct_dir] = (now, name)
    return name


def _self(cfg: Config, me: str) -> tuple[str, str]:
    """(fleet, cct_uuid) of the caller `me` by its OWN active mapping, never by a former name.

    ('', '') = no member of anything: the host's own views (`_Known.host`) have no mapping of it,
    disagree, or cannot be read. What another view says is not asked: the caller can plant it.
    """
    who = set()
    try:
        for v in _known(cfg).host:
            if m := mapping_mod.load_listing(v, me):
                who.add((_fleet_of(v, m), str(m.get("cct_uuid") or me)))
            elif os.path.exists(mapping_mod.path(v, me)):
                return "", ""
    except (OSError, CctError, sqlite3.Error, ValueError):
        return "", ""
    return who.pop() if len(who) == 1 else ("", "")


def views(cfg: Config) -> tuple[Config, ...]:
    """Every view of this host, the caller's last: for what HIDES, never for what shows."""
    return _known(cfg).views


def host_views(cfg: Config) -> tuple[Config, ...]:
    """The host's own configurations, () when it has none or cannot say (`_host`)."""
    return _known(cfg).host


def proven_fleet(cfg: Config) -> str:
    """The proven caller's fleet by the host's own records; '' = nobody, or no record of it."""
    me = proven_caller(cfg)
    return _self(cfg, me)[0] if me else ""


def _parties(cfg: Config, names: set[str]) -> set[str]:
    """The cct_uuids `names` mean in the host's own mappings: whose OWN text this is."""
    return {i for hit in _own_hits(cfg, names) for i in hit[1]}


def hidden(
    cfg: Config,
    names: Iterable[object] = (),
    fleets: Iterable[object] = (),
    caller: str | None = None,
    ids: Iterable[str] = (),
) -> bool:
    """True when the text these parties touch must not be shown to `caller`.

    `names`: any agent names or uuids the text is from or to. `fleets`: fleet names the caller
    already resolved (`UNPLACED` = one it could not). `caller`: None = whoever the process tree
    says is asking; "" = nobody, for text written where any agent can read it. `ids`: the
    cct_uuids of the private parties when the row recorded them.
    """
    private, everyone = _fleets(cfg), undecided(cfg)
    if not private and not everyone:
        return False
    touched = {str(f) for f in fleets if f}
    parties = {name for raw in names if (name := _norm(cfg, raw))}
    for name in parties:
        touched |= _places(cfg, name, private)[0]
    watched = touched & (private | {UNPLACED}) if private else set()
    if not (touched if everyone else watched):
        return False
    me = proven_caller(cfg) if caller is None else caller
    if not me:
        return True
    fleet, ident = _self(cfg, me)
    if not ident:
        return True
    party = ident in (set(ids) or _parties(cfg, parties - private))
    if watched and not (fleet in private and (party or watched <= {fleet})):
        return True
    return everyone and not (party or (bool(fleet) and touched <= {fleet}))


def _listed(row: dict[str, Any], key: str) -> set[str]:
    """One of a row's `STAMP_KEYS` as a set."""
    return set(filter(None, str(row.get(key) or "").split(",")))


def stamp(cfg: Config, *names: object, prior: dict[str, Any] | None = None) -> dict[str, str]:
    """What a NEW row records about its private parties (`{}` when it has none).

    A name changes hands and mappings go away; the row keeps who it was. `prior` is the row
    being updated, whose earlier parties stay. Never raises: a write must not fail for this.
    While the old names cannot be read, nobody can say who is the human: the row is marked
    `UNPLACED`, which hides it. While `undecided`, a fleet no source names goes under
    `undecided_fleet` (see `blank`): nobody knows yet whether it is private, and `private_fleet`
    would hide the row for good.
    """
    fleets, unsure, ids = (_listed(prior or {}, key) for key in STAMP_KEYS)
    try:
        private, everyone = _fleets(cfg), undecided(cfg)
        for raw in names if private or everyone else ():
            from .messaging import UNKNOWN_AGENT  # local: messaging imports this module

            if name := _norm(cfg, raw):
                if name == UNKNOWN_AGENT:  # an agent that hides who it is may be a private one
                    fleets.add(UNPLACED)
                    continue
                found, who = _places(cfg, name, private)
                if found & private:
                    fleets |= found & private
                    ids |= who
                if everyone and (rest := found - private - {"", UNPLACED}):
                    unsure |= rest
                    ids |= who
    except legacy.LegacyError:
        fleets.add(UNPLACED)
    except (OSError, CctError, sqlite3.Error, ValueError):
        return {}
    if not fleets and not unsure:
        return {}
    said = zip(STAMP_KEYS, (fleets, unsure, ids), strict=True)
    return {k: ",".join(sorted(v)) for k, v in said if v or k == "private_ids"}


def row_hidden(
    cfg: Config,
    row: dict[str, Any],
    names: tuple[object, ...],
    fleets: tuple[object, ...] = (),
    caller: str | None = None,
) -> bool:
    """`hidden` for a stored row: the `stamp` it was written with counts too."""
    # a stamp that names no private fleet any more (renamed) still marks the row private
    private, everyone = _fleets(cfg), undecided(cfg)
    was, unsure, ids = (_listed(row, key) for key in STAMP_KEYS)
    stamped = {f if everyone or f in private else UNPLACED for f in was}
    stamped |= {f for f in unsure if everyone or f in private}  # else that fleet is not private
    return hidden(cfg, names, (*fleets, *stamped), caller, ids)


def blank(
    cfg: Config,
    row: dict[str, Any],
    keys: tuple[str, ...],
    names: tuple[object, ...],
    fleets: tuple[object, ...] = (),
    caller: str | None = None,
) -> dict[str, Any]:
    """`row`, or a copy with its `keys` text hidden (see `hidden`; the row's `stamp` counts).

    A filled string becomes `STUB`, a filled list is emptied; absent and empty values stay.
    """
    if not any(row.get(k) for k in keys):
        return row
    if not row_hidden(cfg, row, names, fleets, caller):
        return row
    return {**row, **{k: [] if isinstance(row[k], list) else STUB for k in keys if row.get(k)}}


def refuse(cfg: Config, name: str, verb: str) -> None:
    """Raise the distinct-rc refusal when `name` is private; return when it is not."""
    if is_private(cfg, name):
        raise CctError(f"cct {verb}: {name}: {STUB}", EXIT_PRIVATE)


def stub_for(cfg: Config, name: str) -> str:
    """`STUB` when `name` is private, else '' (for readers that print a line instead of raising)."""
    return STUB if is_private(cfg, name) else ""


def _mirror_doc(cfg: Config, fleet: str = "", on: bool = False) -> dict[str, Any]:
    """What the dash's file should say now; `fleet`, when given, set-private to `on`."""
    known = _known(cfg)
    said = set(known.own.named - (known.own.isolated - known.own.stored)) - {
        fleet
    }  # never another view's fleets
    if fleet and on:
        said.add(fleet)
    # what is WRITTEN is the host's word: the caller's environment may only hide in memory
    mine = [v for v in known.host if v.cct_dir == cfg.cct_dir]
    every = frozenset().union(*(_read(v).isolated for v in mine)) if mine else known.isolated
    boxed = {f for f in every if not f.startswith("org:")}
    doc: dict[str, Any] = {"v": 1, "fleets": sorted(said | boxed)}
    if only := sorted(boxed - said):
        doc["isolated"] = only
    return doc


def _mirror(cfg: Config, fleet: str, on: bool) -> None:
    """The file the dash reads (it imports nothing from cct), with `fleet` applied."""
    path = os.path.join(cfg.cct_dir, MIRROR)
    write_json_atomic(path, _mirror_doc(cfg, fleet, on), indent=2)


def mirror_carried(cfg: Config, fleet: str) -> None:
    """After `fleet` was given another fleet's rows: a private one is in the dash's file too."""
    reset()
    if fleet in _fleets(cfg):
        _mirror(cfg, fleet, fleet not in _known(cfg).isolated)
    refresh_mirror(cfg)


def refresh_mirror(cfg: Config) -> None:
    """Rewrite the dash's file when a change of isolation or membership moved the answer.

    A fleet that is newly private for its isolation loses its backup (USER: a private fleet is
    backed up only when the human set that on): one log line per such fleet, never silent. An
    unreadable record writes nothing: the file keeps what it said.
    """
    from . import bus

    reset()
    if undecided(cfg):
        return
    path = os.path.join(cfg.cct_dir, MIRROR)
    old = read_json(path)
    if old is None and os.path.lexists(path):
        return
    doc = _mirror_doc(cfg)
    if doc == old or (old is None and not doc["fleets"]):
        return
    before = set(old.get("fleets") or []) if isinstance(old, dict) else set()
    write_json_atomic(path, doc, indent=2)
    for fleet in sorted(set(doc.get("isolated", [])) - before):
        for line in backup_notes(cfg, frozenset({fleet})):
            bus.log_message(cfg, "cct", fleet, "", "normal", "org", line)
    reset()


def isolation_moves(
    cfg: Config, at: tuple[str, str, str], new: dict[str, Any]
) -> tuple[frozenset[str], frozenset[str]]:
    """(fleets this isolation write makes private, fleets whose text it opens)."""
    kind, scope, key = at
    listed = settings.rows(cfg, quietly=True)
    after = [r for r in listed if (r["scope_kind"], r["scope"], r["key"]) != at]
    after.append({"scope_kind": kind, "scope": scope, "key": key, "value": new})
    doc = orgs.registry_doc(cfg)[0]
    was, was_in, _ = isolation.private_scopes(cfg, listed, lambda: doc)
    will, will_in, _ = isolation.private_scopes(cfg, after, lambda: doc)
    known = _known(cfg)
    otherwise = known.named - known.isolated | known.own.stored
    records = mapping_mod.load_all_listing(cfg).values()
    # a fleet nobody is in yet hides nobody
    here = {str(m.get("fleet") or "") for m in records}
    listed_orgs = [r for r in doc.get("orgs", []) if isinstance(r, dict)]
    here |= {str(f) for r in listed_orgs for f in r.get("fleets") or []}
    hides, opens = (will - was - otherwise) & here, (was - will - otherwise) & here
    loose = [str(m.get("cwd") or "") for m in records if not m.get("fleet")]
    for folders, out in ((will_in - was_in, "hides"), (was_in - will_in, "opens")):
        moved = {_org_marker(f) for c in loose if (f := _folder_holding(cfg, c, folders))}
        hides, opens = (hides | moved, opens) if out == "hides" else (hides, opens | moved)
    return frozenset(hides), frozenset(opens)


def move_reasons(hides: frozenset[str], opens: frozenset[str]) -> list[str]:
    """The gate's words for a change that moves who is private."""
    out = []
    for who, words in (
        (hides, "makes {} private (hidden from other agents)"),
        (opens, "lets other agents read the text of {}"),
    ):
        if fleets := sorted(f for f in who if not f.startswith("org:")):
            out.append(words.format(f"fleet {', '.join(fleets)}"))
        out.extend(
            words.format(f"the agents without a fleet in org folder {marker[4:]}")
            for marker in sorted(f for f in who if f.startswith("org:"))
        )
    return out


def backup_notes(cfg: Config, hides: frozenset[str]) -> list[str]:
    """One line per newly private fleet: what happens to its backup."""
    from . import backupflag

    on = backupflag._explicit(cfg)  # noqa: SLF001 -- the one reader of the flag
    return [
        f"cct org: fleet {f} is private (isolated); "
        + (
            "its backup stays on (set by the human)"
            if on.get(f) is True
            else "backup of this fleet is off now (copies so far stay, nothing is deleted)"
        )
        for f in sorted(hides)
        if not f.startswith("org:")  # backup goes by fleet name: theirs is as before
    ]


def command(cfg: Config, rest: list[str], fleet: str) -> int:
    """`cct org set-private <org> --fleet F on|off`: the human-only write of a fleet's flag."""
    if len(rest) != 2 or rest[1] not in ("on", "off") or not fleet:
        raise usage("cct org set-private: <org> --fleet <fleet> on|off")
    org = orgs.resolve_org(cfg, rest[0])
    if org is None:
        raise usage(f"cct org set-private: no such org {rest[0]!r} (cct org ls)")
    if orgs.org_of_fleet(cfg, fleet) != org:
        raise usage(f"cct org set-private: fleet {fleet!r} is not in org {org} (cct org show)")
    new = {"on": rest[1] == "on"}
    who = isolation._not_human(cfg)  # noqa: SLF001 -- the one shared human check
    reset()
    boxed = not new["on"] and fleet in _known(cfg).isolated
    isolation._audit(  # noqa: SLF001 -- the one shared audit file
        cfg,
        {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "scope": f"{org}/{fleet}",
            "verb": "set-private",
            "to": new,
            **isolation.who_fields(who),
            "verdict": "refused" if who or boxed else "ok",  # `_audited` reads every "ok"
            **(
                {"evidence": ev}
                if (ev := isolation._evidence_used(who))  # noqa: SLF001 -- the shared evidence
                else {}
            ),
        },
    )
    if who:
        raise CctError(
            f"cct org set-private: refused: only the human may turn a fleet's privacy on or off"
            f" ({who})",
            EXIT_BLOCKED,
        )
    if boxed:
        raise CctError(
            f"cct org set-private: refused: fleet {fleet} is isolated, and an isolated fleet is"
            " private; nothing stored (first: cct org set-isolation"
            f" {org} --fleet {fleet} off)",
            EXIT_BLOCKED,
        )
    opened = not new["on"] and is_private_fleet(cfg, fleet)
    if opened:
        isolation.warn_unproven(f"set-private off for {org}/{fleet}")
    settings.set_value(cfg, "fleet", fleet, SETTING_KEY, new)
    if new["on"]:  # a private fleet is never backed up, whatever an earlier `set-backup on` said
        settings.set_value(cfg, "fleet", fleet, "backup", {"on": False})
    reset()
    _mirror(cfg, fleet, new["on"])
    reset()  # `_mirror` read the sources again before the mirror had the new flag
    if opened:
        from . import backupflag

        backupflag.note_not_private(cfg, fleet)
    print(f"cct org: fleet {fleet} private: {rest[1]}")
    if not new["on"] and is_private_fleet(cfg, fleet):
        print(
            f"cct org: fleet {fleet} still counts as private: another settings store of this host"
            " names it, or cannot be read",
            file=sys.stderr,
        )
    return EXIT_OK


def fleets_of_org(cfg: Config, org: str) -> list[str]:
    """The private fleets that belong to `org` (for `cct org net` / `cct org show`)."""
    return sorted(f for f in _fleets(cfg) if orgs.org_of_fleet(cfg, f) == org)


def row(cfg: Config, org: str, fleet: str = "") -> dict[str, Any]:
    """The display facts for `cct org net --json`: the fleet's flag, or the org's private fleets."""
    if fleet:
        return {"private": is_private_fleet(cfg, fleet)}
    return {"private_fleets": fleets_of_org(cfg, org)}


def lines(cfg: Config, fleets: list[str]) -> list[str]:
    """`cct org show` lines: one per private fleet of the org (none when no fleet is private)."""
    on = [f for f in fleets if is_private_fleet(cfg, f)]
    return [f"fleet {f}: private (no pane or transcript text shown)" for f in on]
