"""Per-fleet transcript-backup flag: a private fleet's transcripts are NOT backed up by default.

A fleet is backed up unless its fleet-scope setting `backup` says `{"on": false}`, or the fleet is
private (`cct/privacy.py`) and nobody turned backup on for it. `cct org set-backup <org> --fleet F
on|off` writes it. Turning it OFF (any fleet: no new history is kept) and turning it ON for a
PRIVATE fleet are human-only, on the same gate and `isolation-audit.jsonl` as `set-private` /
`set-net` (an agent is refused and audited); ON for any other fleet is free. `cct org set-private
... on` also records backup OFF, so a fleet that was made private never keeps an earlier ON.

`Whose` is the ONE answer to "which fleets' text may this transcript file hold", asked by the
backup, the purge, `find` and `restore`: the agent that owns its session, else the PLACE it lies in
(the cell home, or the project folder): a rolled or child session has a uuid no mapping holds.
Privacy follows the CONVERSATION, not the agent's fleet of today: a file tagged with a fleet stays
that fleet's, and `transcripts-private.jsonl` (in the cct dir; ids, folders and homes, never text)
keeps what was a private fleet's when its agent changes fleet or folder. A tag holds the fleet's
ID (`Ids`), not only its name: a name may be given to another fleet later.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import time
from typing import TYPE_CHECKING, Any

from . import db, isolation, orgs, privacy, settings
from . import mapping as mapping_mod
from .errors import EXIT_BLOCKED, EXIT_OK, CctError, failed, usage
from .jsonio import append_jsonl

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable

    from .config import Config

__all__ = [
    "SETTING_KEY",
    "UNKNOWN",
    "Exclusion",
    "Whose",
    "command",
    "is_off_fleet",
    "lines",
    "note_not_private",
    "note_rename",
    "off_agents",
    "off_fleets",
    "off_users",
    "refuse_undecided",
    "remember_leaving",
    "row",
    "tagged",
]

SETTING_KEY = "backup"
IDENT_KEY = "fleet_id"  # a fleet name's history, written by a rename and `set-private off` (`Ids`)
LEDGER = "transcripts-private.jsonl"  # rows {kind, id, fleet}; kind = an engine, folder or home
_UUID = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
_HOME = re.compile(r"/(cct-org-[^/]+)/state/")  # a contained agent's home, by its Linux user
_PROJECT = re.compile(r".*/projects/([^/]+)/")  # claude's folder for one cwd
# The index `owner` value may end with `fleet:<name>` items: the fleets whose text the file may
# hold, as its SOURCE host knew them (no other host has its mappings): fleet ids (`Ids`). `fleet:`
# alone = also sessions of no fleet, `fleet:?` = also some fleet that host could not tell. An agent
# or fleet name never holds a colon, a comma or an `@`.
FLEET_TAG = "fleet:"
UNKNOWN = "?"  # in a set of fleets: some fleet, and this host cannot tell which


def _flag(row: dict[str, Any]) -> bool | None:
    """The stored flag; None when the value is not one `set-backup` writes."""
    val = row.get("value")
    on = val.get("on") if isinstance(val, dict) else None
    return on if isinstance(on, bool) else None


def _rows(cfg: Config) -> list[dict[str, Any]]:
    return [r for r in settings.rows(cfg) if r["scope_kind"] == "fleet" and r["key"] == SETTING_KEY]


def _explicit(cfg: Config) -> dict[str, bool]:
    """{fleet: on} for every fleet that carries a `backup` row. A damaged one reads as off."""
    out = {}
    for r in _rows(cfg):
        if _flag(r) is None:
            settings.note_damaged(r, "reads as backup off", "backup")
        out[str(r["scope"])] = _flag(r) is True
    return out


def is_damaged(cfg: Config, fleet: str) -> bool:
    """True when `fleet`'s backup row is damaged: off, but too little to DELETE on."""
    return any(r["scope"] == fleet and _flag(r) is None for r in _rows(cfg))


def off_fleets(cfg: Config) -> frozenset[str]:
    """The fleets whose transcripts are not backed up: explicit off, or private without an ON."""
    explicit = _explicit(cfg)
    off = {f for f, on in explicit.items() if not on}
    off |= {f for f in privacy.private_fleets(cfg) if explicit.get(f) is not True}
    return frozenset(off)


def is_off_fleet(cfg: Config, fleet: str) -> bool:
    """True when `fleet` is backup-off (an unknown or empty fleet is backed up)."""
    return bool(fleet) and fleet in off_fleets(cfg)


def _records(cfg: Config) -> list[tuple[str, dict[str, Any]]]:
    """Every live and archived mapping record as (name, record), the live ones first."""
    return [
        *mapping_mod.load_all_listing(cfg).items(),
        *mapping_mod.load_all_listing(cfg, archived=True).items(),
    ]


def _other_hosts(cfg: Config) -> list[tuple[str, dict[str, Any]]]:
    """(host, record) for every mapping of ANOTHER host that this host's DB holds."""
    from . import dbmappings

    con = db.open_local(cfg)
    if con is None:
        return []
    with contextlib.closing(con):
        if db._user_version(con) < dbmappings.VERSION:  # noqa: SLF001 -- schema of this open inode
            return []
        rows = con.execute("SELECT host, body FROM mappings WHERE host != ?", (cfg.host_label,))
        return [(str(r[0]), json.loads(r[1])) for r in rows]


def off_agents(cfg: Config, fleets: Collection[str] | None = None) -> dict[str, str]:
    """{agent name: fleet} for the agents of backup-off fleets (only `fleets` when given)."""
    want = off_fleets(cfg) if fleets is None else frozenset(fleets)
    if not want:  # the default: no mapping is read at all
        return {}
    return {n: f for n, r in _records(cfg) if (f := str(r.get("fleet") or "")) in want}


def _cell_user(cfg: Config, rec: dict[str, Any]) -> str:
    """The Linux user whose home holds a contained agent's engine state ('' = not contained)."""
    from . import containerrunner

    fleet = str(rec.get("fleet") or "")
    org = (orgs.org_of_fleet(cfg, fleet) if fleet else None) or containerrunner._org_of_cwd(  # noqa: SLF001
        cfg, str(rec.get("cwd") or "")
    )
    if not org or containerrunner.effective(cfg, org, fleet) != "container":
        return ""
    cell = isolation.cell_fleet(cfg, org, fleet)
    return containerrunner._org_dirs(cfg, org, cell)[0]  # noqa: SLF001


class Ids:
    """Which fleet a transcript tag means.

    The first fleet of a name has the name as its id. When the name is released (the fleet is
    renamed, or removed from its org) a later fleet of that name gets the id `<name>@<time>`. A
    renamed fleet keeps its ids: they are `carried` to the new name.
    """

    def __init__(self, cfg: Config) -> None:
        """Read the settings once, and the primary's record of removed fleets."""
        self.rows: dict[str, dict[str, Any]] = {
            str(r["scope"]): r["value"]
            for r in settings.rows(cfg)
            if r["scope_kind"] == "fleet" and r["key"] == IDENT_KEY and isinstance(r["value"], dict)
        }
        self.gone: dict[str, list[int]] = {}
        if db.enabled(cfg, "orgs"):
            with contextlib.closing(db.open_read(cfg)) as con:
                for key, value in con.execute(
                    "SELECT key, value FROM meta WHERE key LIKE ?", (db.FLEET_GONE + "%",)
                ):
                    self.gone[key[len(db.FLEET_GONE) :]] = json.loads(value)
        # ids that were private when their fleet lost its name: private until a human says not
        self.private = frozenset(i for r in self.rows.values() for i in r.get("private_ids", ()))

    def _stamps(self, name: str) -> list[int]:
        return sorted({*self.rows.get(name, {}).get("gone", ()), *self.gone.get(name, ())})

    def every(self, name: str) -> list[str]:
        """Every id a fleet called `name` has had, the present one last."""
        return [name, *(f"{name}@{s}" for s in self._stamps(name))]

    def now(self, name: str) -> str:
        """The id of the fleet called `name` today ("" and UNKNOWN stay what they are)."""
        return self.every(name)[-1]

    def _carried(self, name: str) -> list[str]:
        row = self.rows.get(name, {})
        return list(row.get("carried", ())) if row.get("into") == self.now(name) else []

    def of(self, name: str) -> list[str]:
        """Every id that means the fleet called `name` today."""
        return [self.now(name), *self._carried(name)]

    def since(self, name: str) -> int:
        """An agent started before this may belong to an EARLIER fleet called `name` (0: none)."""
        # a fleet renamed INTO an unused name brought all its agents along
        return 0 if self._carried(name) else (self._stamps(name) or [0])[-1]

    def older(self, rec: dict[str, Any]) -> bool:
        """True when agent `rec` may belong to an earlier fleet of its fleet's name."""
        since = self.since(str(rec.get("fleet") or ""))
        return bool(since) and int(rec.get("started_at") or 0) <= since

    def then(self, rec: dict[str, Any]) -> str:
        """The id its fleet's name had when agent `rec` was started."""
        name, started = str(rec.get("fleet") or ""), int(rec.get("started_at") or 0)
        at = [s for s in self._stamps(name) if s < started]
        return f"{name}@{at[-1]}" if at else name

    def holder(self, ident: str) -> str:
        """The name of the fleet that has `ident` today ('' = none: it is gone, or unknown)."""
        name = ident.partition("@")[0]
        if self.now(name) == ident:
            return name
        return next((n for n in self.rows if ident in self._carried(n)), "")


def _put_ident(cfg: Config, ids: Ids, name: str, **changes: Any) -> None:
    ids.rows[name] = {**ids.rows.get(name, {}), **changes}
    settings.set_value(cfg, "fleet", name, IDENT_KEY, ids.rows[name])


def refuse_undecided(cfg: Config, fleet: str) -> None:
    """Refuse a rename of `fleet` while nobody can say whether it is private.

    Asked before anything is written, and by the dry run: a write would also make a new store, one
    that names no fleet.
    """
    if privacy.undecided(cfg):
        raise failed(
            "cct rename-fleet: refused: the settings store is missing or cannot be read, so nobody"
            f" can say whether fleet {fleet} is private: restore it first"
        )


def note_rename(cfg: Config, old: str, new: str, *, dry_run: bool = False) -> None:
    """Before a rename: fleet `old` takes its ids to the name `new`, and its name is released.

    Not when `new` already has agents: two fleets' transcripts never become one fleet's, because
    `cct transcripts purge` goes by what a private fleet owns (it lists that; nothing removes it).
    """
    if old == new or dry_run:
        return
    refuse_undecided(cfg, old)
    ids = Ids(cfg)
    mine = ids.of(old)
    if all(r.get("fleet") != new for _, r in [*_records(cfg), *_other_hosts(cfg)]):
        carried = dict.fromkeys([*mine, *ids._carried(new)])  # noqa: SLF001
        _put_ident(cfg, ids, new, carried=list(carried), into=ids.now(new))
    row = ids.rows.get(old, {})
    last = (ids._stamps(old) or [0])[-1]  # noqa: SLF001
    changes: dict[str, Any] = {"gone": [*row.get("gone", ()), max(int(time.time()), last + 1)]}
    if privacy.is_private_fleet(cfg, old):
        changes["private_ids"] = [*row.get("private_ids", ()), *mine]
    _put_ident(cfg, ids, old, **changes)


def note_not_private(cfg: Config, fleet: str) -> None:
    """The human turned `fleet`'s privacy off: that is this fleet, not earlier ones of its name."""
    ids = Ids(cfg)
    mine = ids.of(fleet)
    for name, row in list(ids.rows.items()):
        had = row.get("private_ids", [])
        if keep := [i for i in had if i in mine]:
            _put_ident(cfg, ids, name, private_ids=[i for i in had if i not in keep])
    dead = [i for i in ids.every(fleet) if i not in mine and not ids.holder(i)]
    if dead:
        had = ids.rows.get(fleet, {}).get("private_ids", [])
        _put_ident(cfg, ids, fleet, private_ids=list(dict.fromkeys([*had, *dead])))


def _own_cells(cfg: Config, fleets: Iterable[str], ids: Ids) -> dict[str, str]:
    """{Linux user: fleet} of the cell each of `fleets` has, or would have, to itself.

    A cell made under a fleet's earlier name may still hold its text.
    """
    from . import containerrunner

    out = {}
    for fleet in fleets:
        org = orgs.org_of_fleet(cfg, fleet)
        for name in {i.partition("@")[0] for i in ids.of(fleet)} if org else ():
            out[containerrunner._org_dirs(cfg, str(org), name)[0]] = fleet  # noqa: SLF001
    return out


def off_users(cfg: Config, fleets: Collection[str] | None = None) -> frozenset[str]:
    """The org users whose home holds an agent of a backup-off fleet (only `fleets` when given)."""
    agents = off_agents(cfg, fleets)
    if not agents:
        return frozenset()
    users = {_cell_user(cfg, r) for n, r in _records(cfg) if n in agents}
    return frozenset(users - {""})


def _ledger(cfg: Config) -> set[tuple[str, str, str]]:
    """Every (kind, id, fleet) this host has seen as a private fleet's."""
    out = set()
    with contextlib.suppress(FileNotFoundError), open(os.path.join(cfg.cct_dir, LEDGER)) as fh:
        for line in fh:
            with contextlib.suppress(ValueError, KeyError):  # a line torn by a crash
                r = json.loads(line)
                out.add((str(r["kind"]), str(r["id"]), str(r["fleet"])))
    return out


def _remember(cfg: Config, rows: set[tuple[str, str, str]]) -> None:
    """Append what the ledger does not hold yet; nothing is ever taken out of it."""
    for kind, ident, fleet in sorted(rows - _ledger(cfg) if rows else ()):
        append_jsonl(os.path.join(cfg.cct_dir, LEDGER), {"kind": kind, "id": ident, "fleet": fleet})


def _agent_places(
    cfg: Config, rec: dict[str, Any], user: str, ids: Ids
) -> set[tuple[str, str, str]]:
    """The ledger rows of one agent: its sessions, and its home or folder."""
    from . import transcripts

    fleet, engine = str(rec.get("fleet") or ""), str(rec.get("engine") or "claude")
    ident = ids.then(rec) if ids.older(rec) else ids.now(fleet)
    uuids = {str(rec.get("uuid") or "")}
    uuids |= {str(h.get("uuid") or "") for h in rec.get("history") or [] if isinstance(h, dict)}
    if engine == "claude":
        uuids |= set(transcripts.chain_of(cfg, rec))
    places = {("home", user)} if user else {("folder", f) for f in _folders(rec, here=True)}
    return {(kind, i, ident) for kind, i in {*((engine, u) for u in uuids - {""}), *places}}


def remember_leaving(cfg: Config, name: str, fields: dict[str, Any]) -> None:
    """Called before a mapping's `fields` change: a private agent's conversations stay private.

    Only a change of fleet or folder matters, and only when the agent is in a private fleet now
    (every fleet may be one while the list is lost).
    """
    if not (privacy.private_fleets(cfg) or privacy.undecided(cfg)):
        return
    rec = mapping_mod.load_listing(cfg, name) or {}
    leaves = any(k in fields and (fields[k] or "") != (rec.get(k) or "") for k in ("fleet", "cwd"))
    if leaves and rec.get("fleet") and privacy.is_private_fleet(cfg, str(rec["fleet"])):
        ids = Ids(cfg)
        places = _agent_places(cfg, rec, _cell_user(cfg, rec), ids)
        if not any(ids.holder(i) == fields.get("fleet") for _, _, i in places):  # not a rename
            places |= {(kind, i, ids.now(str(rec["fleet"]))) for kind, i, _ in places}
        _remember(cfg, places)


def _folder(path: str) -> str:
    """A project folder's name with every separator as `-` (claude's own rule for a cwd)."""
    return re.sub(r"[^A-Za-z0-9]", "-", path)


def _folders(rec: dict[str, Any], *, here: bool) -> set[str]:
    """The project folder names of an agent's cwd (its resolved spelling too, on this host)."""
    cwd = str(rec.get("cwd") or "").rstrip("/")
    return {_folder(p) for p in ((cwd, os.path.realpath(cwd)) if here else (cwd,)) if cwd}


def _ids(engine: str, path: str) -> list[str]:
    """The conversation ids a file name carries (a subagent's file lies below its parent's id)."""
    home = _HOME.search(path) if engine == "opencode" else None
    if home:  # one file for the whole home
        return []
    project = _PROJECT.match(path) if engine == "claude" else None
    return _UUID.findall(path[project.end() :] if project else path) or [path]


def tagged(names: Iterable[str], ids: Iterable[str]) -> str:
    """The index `owner` value: agent names, then the fleet ids (`Whose.tags`).

    A file of no agent and no fleet says so (`fleet:`): a row without a tag is one nobody judged.
    """
    names, known = list(names), sorted(set(ids))
    return ",".join([*names, *(FLEET_TAG + f for f in known if any(known) or not names)])


def still_tagged(new: str, before: Iterable[str], *, doubt: bool) -> str:
    """`new` with every fleet an earlier version of the file was tagged with: its text is in there.

    `doubt` (some text is private): an earlier version nobody could place may have been a private
    fleet's, and the row says so.
    """
    names, ids = owner_parts(new)
    for owner in before:
        tags = owner_parts(owner)[1]
        ids |= (tags or {UNKNOWN}) if doubt else tags - {UNKNOWN}
    return tagged(names, ids)


def owner_parts(owner: str) -> tuple[list[str], frozenset[str]]:
    """(agent names, fleets) of an index `owner` value; a row from before the tags has no fleets."""
    parts = [p for p in owner.split(",") if p]
    return (
        [p for p in parts if not p.startswith(FLEET_TAG)],
        frozenset(p[len(FLEET_TAG) :] for p in parts if p.startswith(FLEET_TAG)),
    )


class Whose:
    """Which fleets' text a transcript file, checkpoint or index row may hold."""

    def __init__(
        self,
        cfg: Config,
        owners: dict[tuple[str, str], list[str]],
        fleets: Collection[str] = (),
        *,
        everywhere: bool = False,
        heads: bool = True,
    ) -> None:
        """Read the mappings once.

        `owners` maps this host's (engine, session uuid) to its agents; `fleets` are the ones whose
        own cell is recognised without any mapping. `everywhere` adds the other hosts' mappings
        the DB holds. Then rows of every host are judged, and one without a tag is never certain:
        its agent may have changed fleets before the tags existed. `heads=False` never opens a
        codex rollout.
        """
        self.cfg = cfg
        self.heads = heads
        self.private = privacy.private_fleets(cfg)
        self.asked = frozenset(fleets)
        self.ids = Ids(cfg)
        self.guarded = bool(self.private or self.ids.private)  # some text is private at all
        self.strict = everywhere
        self.cells = _own_cells(cfg, fleets, self.ids)
        self.hosts = {cfg.host_label}
        self.agents: dict[tuple[str, str], str] = {}  # (host, agent) -> fleet
        self.older: set[tuple[str, str]] = set()  # agents that may be of an earlier such fleet
        self.homes: dict[tuple[str, str], set[str]] = {}  # (host, Linux user) -> fleet ids
        self.folders: dict[tuple[str, str], set[str]] = {}  # (host, project folder) -> fleet ids
        self.sessions: dict[tuple[str, str, str], set[str]] = {
            (cfg.host_label, e, u): set(names) for (e, u), names in owners.items() if u
        }
        users: dict[tuple[str, str], str] = {}
        self.seen: set[tuple[str, str, str]] = set()  # what the ledger must hold after this run
        for name, rec in _records(cfg):
            user = self._add(cfg.host_label, name, rec, users)
            if str(rec.get("fleet") or "") in self.private:
                self.seen |= _agent_places(cfg, rec, user, self.ids)
        for host, rec in _other_hosts(cfg) if everywhere else []:
            self.hosts.add(host)
            self._add(host, str(rec["name"]), rec, users)
            for uuid in [rec["engine_uuid"], *(h.get("uuid") for h in rec.get("history") or [])]:
                if uuid:
                    key = (host, str(rec["engine"]), str(uuid))
                    self.sessions.setdefault(key, set()).add(str(rec["name"]))
        self.members = frozenset(self.agents.values())
        self.once: dict[tuple[str, str], set[str]] = {}  # (engine, id) -> fleet ids
        here = cfg.host_label
        for kind, ident, fleet in _ledger(cfg) | self.seen:
            if kind == "home":
                self.homes.setdefault((here, ident), set()).add(fleet)
            elif kind == "folder":
                self.folders.setdefault((here, ident), set()).add(fleet)
            else:
                self.once.setdefault((kind, ident), set()).add(fleet)

    def _add(
        self, host: str, name: str, rec: dict[str, Any], users: dict[tuple[str, str], str]
    ) -> str:
        fleet, cwd = str(rec.get("fleet") or ""), str(rec.get("cwd") or "")
        self.agents.setdefault((host, name), fleet)
        ids = {self.ids.now(fleet)}
        if self.ids.older(rec):
            self.older.add((host, name))
            ids.add(UNKNOWN)
        if (fleet, cwd) not in users:
            users[fleet, cwd] = _cell_user(self.cfg, rec)
        user = users[fleet, cwd]
        if user:
            self.homes.setdefault((host, user), set()).update(ids)
        else:
            for folder in _folders(rec, here=host == self.cfg.host_label):
                self.folders.setdefault((host, folder), set()).update(ids)
        return user

    def save(self) -> None:
        """Write what this run saw as private to the ledger."""
        _remember(self.cfg, self.seen)

    def home(self, host: str, user: str) -> frozenset[str]:
        """The fleets whose agents live in `user`'s home on `host` (empty: none is known)."""
        if user in self.cells:
            return frozenset({self.cells[user]})
        if host not in self.hosts:
            return frozenset({UNKNOWN})
        return self._now(self.homes.get((host, user), ()))

    def tags(self, fleets: Iterable[str]) -> set[str]:
        """The ids to tag a file of `fleets` with."""
        return {self.ids.now(f) for f in fleets}

    def _now(self, ids: Iterable[str]) -> frozenset[str]:
        """The fleets that have `ids` today; UNKNOWN for an id no fleet has any more.

        UNKNOWN is added for a fleet nobody is in, private or in no org (it may have been renamed
        by a cct that kept no ids), and for text that was private under a fleet that is not.
        """
        out: set[str] = set()
        for one in ids:
            name = self.ids.holder(one)
            out.add(name or (UNKNOWN if one else ""))
            if name in self.private:
                sure = name in self.asked | self.members
            else:
                sure = one not in self.ids.private and (
                    name in self.asked | self.members | {"", UNKNOWN}
                    or bool(orgs.org_of_fleet(self.cfg, name))
                )
            if not sure:
                out.add(UNKNOWN)
        return frozenset(out)

    def _claims(self, host: str, name: str, tags: Collection[str]) -> set[str]:
        """The fleet of agent `name`; of an earlier fleet of that name, the row's tag knows."""
        fleet = self.agents.get((host, name), UNKNOWN)
        if (host, name) not in self.older:
            return {fleet}
        return set() if fleet in {t.partition("@")[0] for t in tags} else {fleet, UNKNOWN}

    def _place(self, host: str, engine: str, path: str, *, head: bool) -> frozenset[str]:
        """The fleets of the place a file lies in: its cell home, else the deepest agent folder."""
        contained = _HOME.search(path)
        if contained:
            return self.home(host, contained.group(1)) or frozenset({""})
        if host not in self.hosts:
            return frozenset({UNKNOWN})
        project = _PROJECT.match(path) if engine == "claude" else None
        folder = _folder(project.group(1)) if project else ""
        if engine == "codex" and self.heads and head and host == self.cfg.host_label:
            from . import adopt

            folder = _folder(adopt._codex_head(path)[1].rstrip("/"))  # noqa: SLF001 -- one reader
        if not folder:
            return frozenset({UNKNOWN if engine == "codex" else ""})
        if (host, folder) in self.folders:
            return self._now(self.folders[host, folder])
        while "-" in folder:  # a folder BELOW an agent's: probably its child, not provably
            folder = folder.rpartition("-")[0]
            if (host, folder) in self.folders:
                return self._now(self.folders[host, folder]) | {""}
        return frozenset({""})

    def judge(self, engine: str, path: str, names: Iterable[str]) -> frozenset[str]:
        """`fleets` for a file on this host, kept for `save` when a private one is among them.

        Whole, so that a guess (a folder below an agent's) stays one and is never purged.
        """
        got = self.fleets({"engine": engine, "local_path": path, "owner": ",".join(names)})
        if got & self.private:
            tags = self.tags(got - {UNKNOWN})
            self.seen |= {(engine, i, f) for i in _ids(engine, path) for f in tags}
        return got

    def fleets(
        self, rec: dict[str, Any], *, past: bool = False, head: bool = True
    ) -> frozenset[str]:
        """The fleets whose text `rec`'s file may hold: "" = of no fleet, UNKNOWN = cannot tell.

        Everyone with a claim counts: the fleets the row was tagged with, the private ones the
        ledger knows, every agent that names the session, and the agent the row names (its name
        may be another agent's by now). `past` judges a superseded record by its own words alone;
        `head=False` never opens the file (it is a link).
        """
        host, engine = str(rec.get("host") or self.cfg.host_label), str(rec.get("engine") or "")
        path = str(rec.get("local_path") or "")
        names, tags = owner_parts(str(rec.get("owner") or ""))
        # a row from before the tags: whoever it names may have been in another fleet by then
        # (a `live` row is no such row: `find` made it from today's mapping just now)
        old = self.strict and not tags and rec.get("state") != "live"
        doubt = {UNKNOWN} if old else set()
        home = _HOME.search(path) if engine == "opencode" else None
        if home:  # one file for the whole home, whoever is named in a row
            if tags:
                return self._now(tags)
            user = home.group(1)
            if user in self.cells:
                return self.home(host, user) | doubt
            named = {f for n in names for f in self._claims(host, n, ())}
            return (self.home(host, user) | named or frozenset({""})) | doubt
        ids = [] if past else _ids(engine, path)
        by_id = {n for i in ids for n in self.sessions.get((host, engine, i), ())}
        now = {f for n in by_id for f in self._claims(host, n, tags)}
        for name in names:
            if (host, name) in self.agents:
                now |= self._claims(host, name, tags)
            elif not by_id and not tags:
                now.add(UNKNOWN)
        once = set(tags)
        if host == self.cfg.host_label:
            once |= {f for i in ids for f in self.once.get((engine, i), ())}
        now |= self._now(once)
        if now:
            return frozenset(now | doubt)
        place = self._place(host, engine, path, head=head) | doubt
        contained = _HOME.search(path)
        if not rec.get("backup_path") or (contained and contained.group(1) in self.cells):
            return place
        return place | {UNKNOWN}  # an index row nobody tagged: its folder may be another's by now


class Exclusion:
    """What the backup must skip: files and org-user homes of backup-off fleets."""

    def __init__(
        self,
        cfg: Config,
        owners: dict[tuple[str, str], list[str]],
        fleets: Collection[str] | None = None,
        *,
        heads: bool = True,
    ) -> None:
        """Resolve the off fleets and homes once; `owners`: (engine, session uuid) -> agents."""
        if fleets is None and privacy.undecided(cfg):  # a private transcript might be copied
            raise failed(
                "cct transcripts: the settings store is missing or cannot be read, so nobody can"
                " say which fleets are private: nothing is backed up until it is restored"
            )
        self.fleets = off_fleets(cfg) if fleets is None else frozenset(fleets)
        self.agents = frozenset(off_agents(cfg, fleets))
        self.whose = Whose(cfg, owners, self.fleets, heads=heads or bool(self.fleets))
        self.users = off_users(cfg, fleets) | self.whose.cells.keys()
        self.skipped = 0

    def __bool__(self) -> bool:
        """False for the default (no off fleet): every check below can be skipped."""
        return bool(self.agents or self.fleets or self.whose.ids.private)

    def user_off(self, user: str) -> bool:
        """True when `user`'s home is shared with an off agent (so none of it is backed up)."""
        return user in self.users

    def held_back(self, fleets: Collection[str]) -> bool:
        """True when a file that may hold these fleets' text is not backed up (unknown: neither)."""
        return bool(self) and bool(self.fleets & {*fleets} or UNKNOWN in fleets)

    def record_off(self, rec: dict[str, Any]) -> bool:
        """True when an index/checkpoint record may hold an off fleet's text."""
        return bool(self.fleets & self.whose.fleets(rec))


def command(cfg: Config, rest: list[str], fleet: str) -> int:
    """`cct org set-backup <org> --fleet F on|off`: off, and on for a private fleet, are human."""
    if len(rest) != 2 or rest[1] not in ("on", "off") or not fleet:
        raise usage("cct org set-backup: <org> --fleet <fleet> on|off")
    org = orgs.resolve_org(cfg, rest[0])
    if org is None:
        raise usage(f"cct org set-backup: no such org {rest[0]!r} (cct org ls)")
    if orgs.org_of_fleet(cfg, fleet) != org:
        raise usage(f"cct org set-backup: fleet {fleet!r} is not in org {org} (cct org show)")
    new = {"on": rest[1] == "on"}
    loosens = new["on"] and privacy.is_private_fleet(cfg, fleet)
    who = isolation._not_human(cfg)  # noqa: SLF001 -- the one shared human check
    refused = bool((loosens or not new["on"]) and who)
    isolation._audit(  # noqa: SLF001 -- the one shared audit file
        cfg,
        {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "scope": f"{org}/{fleet}",
            "verb": "set-backup",
            "to": new,
            **isolation.who_fields(who),
            "verdict": "refused" if refused else "ok",
            **(
                {"evidence": ev}
                if (ev := isolation._evidence_used(who))  # noqa: SLF001 -- the shared evidence
                else {}
            ),
        },
    )
    if refused:
        raise CctError(
            "cct org set-backup: refused: a human must run this: only the human may turn backup"
            f" off, or turn it ON for a private fleet ({who})",
            EXIT_BLOCKED,
        )
    if loosens:
        isolation.warn_unproven(f"set-backup on for private fleet {org}/{fleet}")
    settings.set_value(cfg, "fleet", fleet, SETTING_KEY, new)
    print(f"cct org: fleet {fleet} backup: {rest[1]}")
    return EXIT_OK


def row(cfg: Config, org: str, fleet: str = "") -> dict[str, Any]:
    """The display facts for `cct org net --json`: the fleet's flag, or the org's off fleets."""
    off = off_fleets(cfg)
    if fleet:
        return {"backup": fleet not in off}
    return {"backup_off_fleets": sorted(f for f in off if orgs.org_of_fleet(cfg, f) == org)}


def lines(cfg: Config, fleets: list[str]) -> list[str]:
    """`cct org show` lines: one per backup-off fleet of the org (none when every fleet is on)."""
    off = off_fleets(cfg)
    return [f"fleet {f}: backup off (transcripts are not backed up)" for f in fleets if f in off]
