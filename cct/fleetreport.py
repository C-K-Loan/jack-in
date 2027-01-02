"""cct fleet-report — the manager's board card, written through a verb, never by hand (#60, #101).

`~/.cct/fleet-reports/<fleet>.json` (FLEET-REPORT-SPEC v1, contract `fleet-report`) is what
cct.user renders per fleet. Nothing prompted or validated it, so fleets had no card until told.
`set` MERGES partial updates (cooking, roadmap add/state/done, lanes, needs-human add/done) into
the file, or REPLACES the whole card with `--fresh` (#101: the re-derive the schema's rule 1 asks
for); validates the result against the contract's rules before writing, keys the file on the
CALLER's fleet (or a sub-fleet of it, `_parent_grant`), and refuses a caller whose registry
role is not a manager's. The dash keeps
reading the same file: the contract does not move, and the writer catches up to the parser
(`dash/app.py clean_report`): its caps, its per-row `agent` / `answer_type` / `since` fields, its
tolerance of a legacy file whose rows are not objects.
"""

from __future__ import annotations

import difflib
import hashlib
import os
import platform
import re
import time
from typing import TYPE_CHECKING, Any

from . import asktimes, db, legacy, names, privdirs, registry
from . import mapping as mapping_mod
from .errors import CctError, usage
from .jsonio import locked, read_json, write_json_atomic

if TYPE_CHECKING:
    from .config import Config
    from .resolve import World

__all__ = [
    "CAPS",
    "COOKING_MAX",
    "MANAGER_ROLES",
    "ROADMAP_STATES",
    "check_since",
    "render",
    "report_path",
    "sanitize",
    "set_report",
    "show",
    "validate",
]

ROADMAP_STATES = ("queued", "active", "blocked", "done")
MANAGER_ROLES = ("manager", "master", "lead", "architect", "co-manager")
_FLEET_RE = re.compile(r"[A-Za-z0-9._-]{1,100}")
# The PARSER's limits (dash/app.py clean_report): it truncates cooking at 160 and each section at
# these row counts, silently. The writer refuses the same limits so a manager learns at write time
# that a row would never render, instead of the dash dropping it (#101 items 3 and 4).
COOKING_MAX = 160
CAPS = {"roadmap": 20, "lanes": 12, "needs_human": 20}
_KEY = {"roadmap": "item", "lanes": "lane", "needs_human": "item"}
# The way out of a full section: rows that are gone for good are RETIRED with these flags (a
# `done` roadmap item still occupies a row), or the card is re-derived with --fresh.
_RETIRE = {"roadmap": "--roadmap-drop", "lanes": "--lane-done", "needs_human": "--needs-done"}
# `since` is "when the row entered its CURRENT state": a persisting row keeps it across a write
# only while that state holds (roadmap: the state word; lanes: what it is doing; an ask: always).
_SINCE_SCOPE: dict[str, str | None] = {"roadmap": "state", "lanes": "doing", "needs_human": None}
_NEEDS_FLAG = {
    "blocks": "--needs-blocks",
    "task": "--needs-task",
    "agent": "--needs-agent",
    "since": "--needs-since",
    "answer_type": "--needs-yn",
    "recommendation": "--needs-recommendation",
}
_STAMP = "%Y-%m-%dT%H:%M:%SZ"

Extra = tuple[str, str, "str | None"]  # (row key, field, value; None = leave the field alone)


def report_path(cfg: Config, fleet: str) -> str:
    """`<fleet_report_dir>/<fleet>.json`: the file key IS the fleet tag."""
    return os.path.join(cfg.fleet_report_dir, f"{fleet}.json")


def _now() -> str:
    return time.strftime(_STAMP, time.gmtime())


def check_since(value: str, flag: str) -> str:
    """The stamp the dash can age, or a usage refusal naming the two shapes it reads.

    `dash/app.py _iso` accepts a date (`YYYY-MM-DD`, midnight UTC) or anything whose first 19
    characters are `YYYY-MM-DDTHH:MM:SS` (a trailing `Z` or offset is ignored). A stamp in any
    other shape renders as "no age", so backdating with it would be dishonest by accident.
    """
    v = value.strip()
    try:
        if len(v) == 10:
            time.strptime(v, "%Y-%m-%d")
        else:
            time.strptime(v[:19], "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        raise usage(
            f"cct fleet-report: {flag}: since must be YYYY-MM-DD or YYYY-MM-DDTHH:MM:SSZ "
            f"(got {value!r})"
        ) from None
    return v


def _agent_name(value: object) -> bool:
    """Is `value` an agent name? The one validator (`names.validate_name`) says."""
    if not isinstance(value, str):
        return False
    try:
        names.validate_name(value, what="agent name")
    except CctError:
        return False
    return True


def _check_head(rep: dict[str, Any]) -> list[str]:
    """The scalar rules: version, the required strings, the fleet pattern, cooking's length."""
    p = [f"{k} must be a non-empty string" for k in ("fleet", "manager", "ts") if not rep.get(k)]
    p += [
        f"{k} must be a string" for k in ("host", "cooking") if not isinstance(rep.get(k, ""), str)
    ]
    if rep.get("v") != 1:
        p.append("v must be 1")
    if "updated_by" in rep and not _agent_name(rep["updated_by"]):
        p.append("updated_by must be an agent name")
    if isinstance(rep.get("fleet"), str) and not _FLEET_RE.fullmatch(rep["fleet"]):
        p.append("fleet must match [A-Za-z0-9._-]{1,100}")
    if isinstance(rep.get("cooking"), str) and len(rep["cooking"]) > COOKING_MAX:
        p.append(f"cooking is over {COOKING_MAX} chars (the dash shows {COOKING_MAX})")
    return p


def _check_entries(rep: dict[str, Any], key: str) -> list[str]:
    """Every entry of `rep[key]` is an object carrying its key string; the rest per section."""
    field = _KEY[key]
    p: list[str] = []
    rows = rep.get(key) or []
    if len(rows) > CAPS[key]:
        p.append(
            f"{key} has {len(rows)} rows, the dash shows at most {CAPS[key]} — retire rows with "
            f"{_RETIRE[key]} <{field}> or re-derive the whole card with --fresh"
        )
    for e in rows:
        if not isinstance(e, dict) or not isinstance(e.get(field), str):
            p.append(f"{key} entries need a `{field}` string")
        elif key == "roadmap" and e.get("state") not in ROADMAP_STATES:
            p.append(f"roadmap {e['item']!r}: state must be one of {ROADMAP_STATES}")
        elif key == "lanes" and not all(isinstance(a, str) for a in e.get("agents", [])):
            p.append(f"lane {e['lane']!r}: agents must be strings")
        elif key != "lanes" and e.get("answer_type", "") not in ("", "yn"):
            p.append(f"{key} {e[field]!r}: answer_type must be '' or 'yn'")
    return p


def validate(rep: Any) -> list[str]:
    """The contract's rules (contracts/schemas/fleet-report.json), as a list of problems."""
    if not isinstance(rep, dict):
        return ["report must be an object"]
    return _check_head(rep) + [p for key in CAPS for p in _check_entries(rep, key)]


def sanitize(rep: dict[str, Any]) -> list[str]:
    """Make a report AS READ safe to merge into and render; the repairs, one line each.

    A legacy file (pre-verb, or hand-edited) can carry `needs_human: ["plain string", ...]`, a
    section that is not a list, a row without its key, a roadmap state the enum never had. The
    parser skips all of it silently; the writer used to crash on `.get` of a str (#101 item 2),
    which left a manager unable to even READ the card the tooling had broken on. Nothing here
    deletes a file: a dropped row is named on stderr and gone from the NEXT write only.
    """
    fixes: list[str] = []
    for k in ("host", "cooking"):
        if not isinstance(rep.get(k, ""), str):
            fixes.append(f"{k} was not a string ({rep[k]!r}), cleared")
            del rep[k]
    for key, field in _KEY.items():
        rows = rep.get(key)
        if rows is None:
            continue
        if not isinstance(rows, list):
            fixes.append(f"{key} was not a list ({rows!r}), cleared")
            rep[key] = []
            continue
        kept = []
        for e in rows:
            if not isinstance(e, dict) or not isinstance(e.get(field), str):
                fixes.append(f"{key} row {e!r} has no `{field}` string, dropped")
                continue
            if key == "roadmap" and e.get("state") not in ROADMAP_STATES:
                fixes.append(f"roadmap {e[field]!r}: state {e.get('state')!r} read as 'queued'")
                e["state"] = "queued"
            if key == "lanes" and not isinstance(e.get("agents", []), list):
                fixes.append(f"lane {e[field]!r}: agents {e['agents']!r} read as none")
                e["agents"] = []
            if key != "lanes" and e.get("answer_type", "") not in ("", "yn"):
                fixes.append(f"{key} {e[field]!r}: answer_type {e['answer_type']!r} read as ''")
                e["answer_type"] = ""
            kept.append(e)
        rep[key] = kept
    return fixes


def _caller_role(cfg: Config, name: str) -> str:
    """The caller's registry role, '' when no registry names it."""
    for reg in registry.all_paths(cfg):
        d = read_json(reg)
        if not isinstance(d, dict):
            continue
        for e in registry.rows(d, reg).values():
            if e.get("name") == name:
                return str(e.get("role") or "")
    return ""


def _agent_caller(cfg: Config, world: World) -> str:
    """The agent behind this process: its session, `unknown-agent` for a detached one, or ''."""
    from . import provenance
    from .lifecycle import agent_runtime_env
    from .messaging import UNKNOWN_AGENT

    marked = UNKNOWN_AGENT if agent_runtime_env(cfg.env) else ""
    return provenance.tree_name(cfg, world) or marked


def refuse_import(cfg: Config, fleets: list[str]) -> None:
    """`import --apply` from inside a session writes only the cards that session may `set`."""
    from .resolve import World

    world = World(cfg)
    who = _agent_caller(cfg, world)
    if not who:
        return  # a person or a scheduled generator
    home = str((mapping_mod.load_listing(cfg, who) or {}).get("fleet") or "")
    role = _caller_role(cfg, who)
    for fleet in fleets:
        _refuse_other_writer(
            cfg, world, who, home, role if role in MANAGER_ROLES else "", fleet, force=False
        )


def _parent_grant(cfg: Config, stored: str, home: str, fleet: str) -> bool:
    """A manager of the PARENT fleet may `set` a sub-fleet's card (FLEET-REPORT-SPEC 1b).

    `stored` is the mapping's own `role`, which only the human-gated `cct role` writes: a name, a
    registry row or a tag give nothing here. The link is the org registry's (`cct org set-parent`,
    one hop). No grant when either side is private: a write reads the card back.
    """
    from . import orgs, privacy

    if stored not in MANAGER_ROLES or not home or orgs.fleet_links(cfg)[0].get(fleet) != home:
        return False
    return not (privacy.is_private_fleet(cfg, fleet) or privacy.is_private_fleet(cfg, home))


def _refuse_other_writer(
    cfg: Config,
    world: World,
    who: str,
    home: str,
    role: str,
    fleet: str,
    force: bool,
    stored: str = "",
) -> None:
    """One writer per fleet: its own manager. `home` is the fleet `who` belongs to.

    A manager writes its own fleet's card, or one it already manages. A caller no registry gives a
    role may only start a card or carry on its own. `--force` is a person's flag: a process inside
    an agent's session cannot use it.
    """
    if force:
        real = _agent_caller(cfg, world)
        if not real:
            return
        raise usage(
            f"cct fleet-report: --force is for a person at a terminal; this process runs in "
            f"'{real}'. Ask the manager of '{fleet}' to publish it."
        )
    if role and home == fleet:
        return  # before the card is read: in DB mode that read is a hop to the primary
    holder = str((show(cfg, fleet)[0] or {}).get("manager") or "")
    if holder in ("", who) or _parent_grant(cfg, stored, home, fleet):
        return
    raise usage(
        f"cct fleet-report: the '{fleet}' card belongs to '{holder}' and '{who}' is not a "
        f"registered manager of that fleet; ask '{holder}' to publish it"
    )


def _upsert(lst: list[dict[str, Any]], key: str, value: str, **fields: Any) -> None:
    """Set the given fields on the row keyed `value`, adding the row; a None field is 'leave'."""
    for e in lst:
        if e.get(key) == value:
            e.update({k: v for k, v in fields.items() if v is not None})
            return
    lst.append({key: value, **{k: v for k, v in fields.items() if v is not None}})


def item_id(item: str) -> str:
    """A short stable handle for a row's text: `#<id>` names it where the text is too long.

    The dash computes the same value (dash/app.py `_item_id`; a test pins the two together), so
    its nudge can name a row whose text it had to shorten.
    """
    return hashlib.sha1(item.encode("utf-8")).hexdigest()[:8]  # noqa: S324 -- a label, not a secret


def pick_item(items: list[str], token: str, flag: str, section: str) -> str:
    """The ONE row text `token` names: exact text, `#<id>`, else an unambiguous prefix.

    A token that names nothing, or several rows, is an error that lists the candidates: a
    check/done/drop that silently matched nothing used to print "applied" and leave the nudge
    firing daily.
    """
    if token in items:
        return token
    if token.startswith("#") and len(token) > 1:
        hits = [i for i in items if item_id(i) == token[1:]]
    else:
        hits = [i for i in items if token and i.startswith(token)]
    if len(hits) == 1:
        return hits[0]
    if hits:
        shown = "\n".join(f"  #{item_id(i)}  {i[:100]}" for i in hits[:8])
        raise usage(
            f"cct fleet-report: {flag} {token!r} is ambiguous in {section} "
            f"({len(hits)} rows) — give more of the text or the #id:\n{shown}"
        )
    # score the token against the row's LEADING text: a typo'd prefix of a long row is close to
    # its head, not to its whole length
    ranked = sorted(
        items,
        key=lambda i: -difflib.SequenceMatcher(None, token, i[: len(token) + 8]).ratio(),
    )
    close = ranked[:3]
    shown = "\n".join(f"  #{item_id(i)}  {i[:100]}" for i in close)
    raise usage(
        f"cct fleet-report: {flag} {token!r} matches nothing in {section} — nothing was changed"
        + (f". Closest rows:\n{shown}" if shown else f" ({section} is empty)")
    )


def _resolve(
    rows: list[dict[str, Any]],
    added: list[str],
    tokens: list[str] | None,
    flag: str,
    section: str,
    field: str = "item",
) -> list[str] | None:
    """`tokens` as the full texts of the rows they name (existing rows plus this call's adds)."""
    if not tokens:
        return tokens
    items = [str(e[field]) for e in rows if isinstance(e.get(field), str)]
    items += [a for a in added if a not in items]
    return [pick_item(items, t, flag, section) for t in tokens]


def _merge_roadmap(
    rm: list[dict[str, Any]],
    roadmap: list[tuple[str, str, str]] | None,
    roadmap_done: list[str] | None,
    roadmap_extra: list[Extra] | None,
    roadmap_drop: list[str] | None,
) -> list[dict[str, Any]]:
    for item, state, note in roadmap or []:
        # no explicit state: an EXISTING item keeps its state; only a new one is queued
        known = any(e.get("item") == item for e in rm)
        new_state = state or (None if known else "queued")
        _upsert(rm, "item", item, state=new_state, note=note or None)
    for item in roadmap_done or []:
        _upsert(rm, "item", item, state="done")
    # the per-row columns and owner fields (additive); an unknown item is added queued
    for item, field, value in roadmap_extra or []:
        known = any(e.get("item") == item for e in rm)
        _upsert(rm, "item", item, state=None if known else "queued", **{field: value})
    # --roadmap-drop: the row leaves the card (schema rule 4: retire old `done` items)
    return [e for e in rm if e.get("item") not in set(roadmap_drop or [])]


def _merge_lanes(
    ln: list[dict[str, Any]],
    lanes: list[tuple[str, list[str], str]] | None,
    lane_extra: list[Extra] | None,
    lane_done: list[str] | None,
) -> list[dict[str, Any]]:
    for lane, agents, doing in lanes or []:
        _upsert(ln, "lane", lane, agents=agents, doing=doing or None)
    for lane, field, value in lane_extra or []:  # --lane-since
        if not any(e.get("lane") == lane for e in ln):
            raise usage(
                f"cct fleet-report: --lane-{field}: no lane {lane!r} (add it with --lane first)"
            )
        _upsert(ln, "lane", lane, **{field: value})
    return [e for e in ln if e.get("lane") not in set(lane_done or [])]


def _merge_needs(
    nk: list[dict[str, Any]],
    needs: list[tuple[str, str]] | None,
    needs_extra: list[Extra] | None,
    needs_done: list[str] | None,
) -> list[dict[str, Any]]:
    for item, why in needs or []:
        _upsert(nk, "item", item, why=why or None)
    for item, field, value in needs_extra or []:  # blocks/task/agent/since/answer_type
        # unlike the roadmap, a typo here would create a phantom ask on the human's board
        if not any(e.get("item") == item for e in nk):
            raise usage(
                f"cct fleet-report: {_NEEDS_FLAG[field]}: no needs-human item {item!r} "
                f"(add it with --needs-human first)"
            )
        _upsert(nk, "item", item, **{field: value})
    return [e for e in nk if e.get("item") not in set(needs_done or [])]


def _carry_since(prev: list[dict[str, Any]], rows: list[dict[str, Any]], key: str) -> None:
    """A row that persists keeps the `since` the old card had for it, unless set explicitly.

    The age of an ask (or of a lane's task, or of a roadmap state) is a fact about the row, not
    about the write that re-listed it. Re-adding a needs row used to re-stamp it to now, so the
    AGE column never grew; under --fresh every row is re-added, so without this a re-derived
    card would reset every age. Scope per section: `_SINCE_SCOPE`.
    """
    scope = _SINCE_SCOPE[key]
    old = {e[_KEY[key]]: e for e in prev if e.get("since")}
    for e in rows:
        o = old.get(e[_KEY[key]])
        if o is not None and "since" not in e and (scope is None or o.get(scope) == e.get(scope)):
            e["since"] = o["since"]


def _stamp_checked(
    prev: dict[str, Any], rep: dict[str, Any], now: str, needs: set[str], roadmap: set[str]
) -> None:
    """`checked`: when the manager last CONFIRMED an ask (needs_human row) or a blocked roadmap row.

    Set when the row is added and whenever the same item is listed again (--needs-human / --roadmap
    / --roadmap-done); any other write leaves it alone, so an unrelated `set` cannot launder an
    old ask into a fresh one. A row from before this field carries its `since` as the best
    available proof; a roadmap row that is not blocked has no `checked` at all.
    """
    for key, touched in (("needs_human", needs), ("roadmap", roadmap)):
        old = {e.get("item"): e for e in prev.get(key) or [] if isinstance(e, dict)}
        for e in rep[key]:
            if key == "roadmap" and e.get("state") != "blocked":
                e.pop("checked", None)
                continue
            o = old.get(e["item"]) or {}
            if e["item"] in touched or not (e.get("checked") or o.get("checked") or o.get("since")):
                e["checked"] = now
            else:
                e["checked"] = e.get("checked") or o.get("checked") or o.get("since")


def _members(cfg: Config, fleet: str) -> dict[tuple[str, str], str]:
    """(name, host) -> stored role (`cct role`) of each unarchived mapping in `fleet`.

    With the mappings in the DB every host's rows count; in file mode only this host's exist.
    """
    from . import dbmappings

    if dbmappings.enabled(cfg):
        return dbmappings.fleet_roles(cfg, fleet)
    return {
        (name, cfg.host_label): str(m.get("role") or "")
        for name, m in mapping_mod.load_all_listing(cfg).items()
        if m.get("fleet") == fleet
    }


def _all_hosts(cfg: Config) -> bool:
    from . import dbmappings

    return dbmappings.enabled(cfg)


def _address(
    cfg: Config, card: dict[str, Any], fleet: str, who: str, member: bool
) -> tuple[str, str]:
    """(manager, host) of the card after a write by `who`: one address, never just the writer's.

    The fleet's ONE stored-role manager; with none or several the holder while it is still there,
    else the writer if it belongs to the fleet (`member`) or the card is new.
    """
    node = platform.node()
    holder, at = str(card.get("manager") or ""), str(card.get("host") or "")
    local = at in ("", node, cfg.host_label)
    rows = _members(cfg, fleet)
    managers = [key for key, role in rows.items() if role in MANAGER_ROLES]
    if holder and not local and not _all_hosts(cfg):
        # another host's agents cannot be seen here: only its own one manager takes the card
        return (who, node) if managers == [(who, cfg.host_label)] else (holder, at)
    # a card says platform.node(), a row says the host's label: across hosts only the name matches
    if local:
        there = (holder, cfg.host_label) in rows
    else:
        there = sum(n == holder and h != cfg.host_label for n, h in rows) == 1
    if len(managers) == 1:
        name, host = managers[0]
        if not (there and name == holder and (host == cfg.host_label) == local):
            return name, node if host == cfg.host_label else host  # a new holder
    if there:
        return holder, at or node  # `at` stays as written
    if member or not holder:
        return who, node
    return holder, at


def _stamps(
    cfg: Config, card: dict[str, Any], fleet: str, who: str, member: bool
) -> tuple[str, str, dict[str, str]]:
    """The card's (manager, host), and what to tell `compose` about a writer that is not them."""
    manager, host = _address(cfg, card, fleet, who, member)
    node = platform.node()
    if manager == who and host in ("", node, cfg.host_label):
        return manager, host or node, {}
    extra = {"updated_by": who}
    if member:  # a new ask with no owner named is the asker's, so the answer reaches it
        extra["asker"] = who if host in ("", node, cfg.host_label) else f"{cfg.host_label}:{who}"
    return manager, host or node, extra


def compose(
    prev: dict[str, Any],
    fleet: str,
    who: str,
    host: str,
    stamp: str | None,
    *,
    cooking: str | None = None,
    roadmap: list[tuple[str, str, str]] | None = None,
    roadmap_done: list[str] | None = None,
    roadmap_drop: list[str] | None = None,
    roadmap_extra: list[Extra] | None = None,
    lanes: list[tuple[str, list[str], str]] | None = None,
    lane_done: list[str] | None = None,
    lane_extra: list[Extra] | None = None,
    needs: list[tuple[str, str]] | None = None,
    needs_done: list[str] | None = None,
    needs_extra: list[Extra] | None = None,
    needs_check: list[str] | None = None,
    roadmap_check: list[str] | None = None,
    fresh: bool = False,
    updated_by: str = "",
    asker: str = "",
) -> tuple[dict[str, Any], list[str]]:
    """Compose a card against the authoritative previous row (also used by file mode)."""
    warnings = sanitize(prev)
    # --fresh: the flags of THIS invocation compose the whole card; nothing merges in. The
    # old card is read only so a persisting row keeps its age (_carry_since).
    rep: dict[str, Any] = {} if fresh else prev
    rep["v"], rep["fleet"], rep["manager"], rep["host"] = 1, fleet, who, host
    rep.pop("updated_by", None)  # says who wrote LAST: never carried over
    if updated_by:
        rep["updated_by"] = updated_by
    if asker and not _agent_name(asker.rpartition(":")[2]):
        raise usage("cct fleet-report: refused — asker must be an agent name")
    if cooking is not None:
        rep["cooking"] = cooking.strip()
    # Resolve the check/done/drop tokens (text, #id or unambiguous prefix) against THIS card
    # first: a token that names nothing is an error, never a silent "applied".
    rm_rows, nk_rows, ln_rows = (
        rep.get("roadmap") or [],
        rep.get("needs_human") or [],
        rep.get("lanes") or [],
    )
    roadmap_done = _resolve(
        rm_rows, [r[0] for r in roadmap or []], roadmap_done, "--roadmap-done", "roadmap"
    )
    roadmap_drop = _resolve(
        rm_rows, [r[0] for r in roadmap or []], roadmap_drop, "--roadmap-drop", "roadmap"
    )
    roadmap_check = _resolve(
        rm_rows, [r[0] for r in roadmap or []], roadmap_check, "--roadmap-check", "roadmap"
    )
    needs_done = _resolve(
        nk_rows, [n[0] for n in needs or []], needs_done, "--needs-done", "needs-human"
    )
    needs_check = _resolve(
        nk_rows, [n[0] for n in needs or []], needs_check, "--needs-check", "needs-human"
    )
    lane_done = _resolve(
        ln_rows, [x[0] for x in lanes or []], lane_done, "--lane-done", "lanes", field="lane"
    )
    if needs_extra:  # a recommendation may name its ask by #id (the hint does)
        added = [n[0] for n in needs or []]
        flag = _NEEDS_FLAG["recommendation"]
        needs_extra = [
            (pick_item([*(e["item"] for e in nk_rows), *added], k, flag, "needs-human"), f, v)
            if f == "recommendation" and k.startswith("#")
            else (k, f, v)
            for k, f, v in needs_extra
        ]
    rep["roadmap"] = _merge_roadmap(
        rep.get("roadmap") or [], roadmap, roadmap_done, roadmap_extra, roadmap_drop
    )
    rep["lanes"] = _merge_lanes(rep.get("lanes") or [], lanes, lane_extra, lane_done)
    rep["needs_human"] = _merge_needs(rep.get("needs_human") or [], needs, needs_extra, needs_done)
    for key in _KEY:
        _carry_since(prev.get(key) or [], rep[key], key)
    _stamp_checked(
        prev,
        rep,
        stamp or _now(),
        {e[0] for e in needs or []} | set(needs_check or []),
        {e[0] for e in roadmap or []} | set(roadmap_done or []) | set(roadmap_check or []),
    )
    for e in rep["needs_human"]:
        e.setdefault("since", stamp or _now())  # a NEW ask is aged from this write
        e.setdefault("agent", asker or who)  # who asked owns an ask nobody else was given
    rep["ts"] = stamp or _now()
    problems = validate(rep)
    if problems:
        raise usage("cct fleet-report: refused — " + "; ".join(problems))
    return rep, warnings


def set_report(
    cfg: Config,
    world: World,
    *,
    cooking: str | None = None,
    roadmap: list[tuple[str, str, str]] | None = None,
    roadmap_done: list[str] | None = None,
    roadmap_drop: list[str] | None = None,
    roadmap_extra: list[Extra] | None = None,
    lanes: list[tuple[str, list[str], str]] | None = None,
    lane_done: list[str] | None = None,
    lane_extra: list[Extra] | None = None,
    needs: list[tuple[str, str]] | None = None,
    needs_done: list[str] | None = None,
    needs_extra: list[Extra] | None = None,
    needs_check: list[str] | None = None,
    roadmap_check: list[str] | None = None,
    fleet: str | None = None,
    name: str | None = None,
    force: bool = False,
    fresh: bool = False,
) -> tuple[str, dict[str, Any], list[str]]:
    """Merge (or with `fresh`, replace) the card's sections and write it validated.

    Returns (path, report, warnings): the warnings name what a legacy file lost on the way in.
    """
    from . import provenance
    from . import status as status_mod  # local: status imports lifecycle

    provenance.refuse_foreign(cfg, world, name, "fleet-report")
    who, _ident = status_mod.identity(cfg, world, name, "fleet-report")
    m = mapping_mod.load_listing(cfg, who) or {}
    home = str(m.get("fleet") or "")
    fleet = fleet or home
    if not fleet:
        raise usage(f"cct fleet-report: '{who}' carries no fleet — pass --fleet <f>")
    if not _FLEET_RE.fullmatch(fleet):
        raise usage(f"cct fleet-report: bad fleet name {fleet!r}")
    role = str(m.get("role") or "") or _caller_role(cfg, who)  # what `cct role` set wins
    if role and role not in MANAGER_ROLES and not force:
        raise usage(
            f"cct fleet-report: '{who}' is registered as {role!r}, not a manager — the report "
            f"has one writer per fleet (FLEET-REPORT-SPEC §1b); --force overrides"
        )
    stored = str(m.get("role") or "")  # on its own: `role` may come from the registry
    _refuse_other_writer(cfg, world, who, home, role, fleet, force, stored)
    member = home == fleet
    path = report_path(cfg, fleet)
    if db.enabled(cfg, "fleet_reports"):
        from . import dbreports

        try:
            card = show(cfg, fleet)[0] or {}
        except CctError:  # no replica and no primary: a member's write may still go through
            if not member:  # an unread card is not a new one: an outsider would take it
                raise
            card = {}
        had = _need_items(card)
        manager, host, extra = _stamps(cfg, card, fleet, who, member)
        done = dbreports.set_report(
            cfg,
            fleet,
            manager,
            host,
            _now(),
            {
                "cooking": cooking,
                "roadmap": roadmap,
                "roadmap_done": roadmap_done,
                "roadmap_drop": roadmap_drop,
                "roadmap_extra": roadmap_extra,
                "lanes": lanes,
                "lane_done": lane_done,
                "lane_extra": lane_extra,
                "needs": needs,
                "needs_done": needs_done,
                "needs_extra": needs_extra,
                "fresh": fresh,
                **extra,  # only for a writer that is not the manager
                # only when asked: an older primary refuses a patch key it does not know
                **({"needs_check": needs_check} if needs_check else {}),
                **({"roadmap_check": roadmap_check} if roadmap_check else {}),
            },
        )
        _log_asks(cfg, fleet, had, done[1])
        return done
    privdirs.makedirs(cfg.fleet_report_dir)
    with locked(path):
        prev = read_json(path)
        prev = legacy.read_report(prev) if isinstance(prev, dict) else {}
        had = _need_items(prev)  # before compose: it edits the old rows in place
        manager, host, extra = _stamps(cfg, prev, fleet, who, member)
        rep, warnings = compose(
            prev,
            fleet,
            manager,
            host,
            None,
            cooking=cooking,
            roadmap=roadmap,
            roadmap_done=roadmap_done,
            roadmap_drop=roadmap_drop,
            roadmap_extra=roadmap_extra,
            lanes=lanes,
            lane_done=lane_done,
            lane_extra=lane_extra,
            needs=needs,
            needs_done=needs_done,
            needs_extra=needs_extra,
            needs_check=needs_check,
            roadmap_check=roadmap_check,
            fresh=fresh,
            **extra,
        )
        write_json_atomic(path, rep, indent=2)
        _log_asks(cfg, fleet, had, rep)
    return path, rep, warnings


def _need_items(rep: dict[str, Any]) -> set[str]:
    """The words of every `needs_human` row of a card (a legacy plain-string row included)."""
    card = rep.get("needs_human")
    rows = card if isinstance(card, list) else []
    items = [e.get("item") if isinstance(e, dict) else e for e in rows]
    return {i for i in items if isinstance(i, str) and i}


def _log_asks(cfg: Config, fleet: str, had: set[str], rep: dict[str, Any]) -> None:
    """Log each new ask of the human as raised, each removed one as withdrawn (no words)."""
    rows = {e["item"]: e for e in rep.get("needs_human") or [] if isinstance(e, dict)}
    for item, e in rows.items():
        if item not in had:
            names = (str(e.get("agent") or rep.get("manager") or ""), str(rep.get("manager") or ""))
            asktimes.raised(cfg, asktimes.need_key(fleet, item), "needs", names, fleet)
    for item in had - set(rows):
        asktimes.answered(cfg, asktimes.need_key(fleet, item), "owner")


def _read_card(cfg: Config, fleet: str) -> tuple[dict[str, Any] | None, list[str]]:
    """The fleet's report as the writer reads it (None when there is none, a legal state).

    Never raises on a malformed file and never touches it: the second element names what
    `sanitize` had to skip, so the manager can rewrite the card through the verb.
    """
    if db.enabled(cfg, "fleet_reports"):
        from . import dbreports

        return dbreports.show(cfg, fleet), []
    rep = read_json(report_path(cfg, fleet))
    if not isinstance(rep, dict):
        return None, []
    return rep, sanitize(legacy.read_report(rep))


def show(cfg: Config, fleet: str) -> tuple[dict[str, Any] | None, list[str]]:
    """The card as a reader gets it: `updated_by` is left out once that agent is private."""
    from . import privacy

    rep, warnings = _read_card(cfg, fleet)
    if rep and rep.get("updated_by") and privacy.is_private(cfg, str(rep["updated_by"])):
        del rep["updated_by"]
    return rep, warnings


def missing_recommendations(rep: dict[str, Any]) -> list[str]:
    """One hint per needs row with no recommendation: flagged, never refused."""
    flag = _NEEDS_FLAG["recommendation"]
    return [
        f"needs row {e['item'][:80]!r} has no recommendation; add it: "
        f"{flag} '#{item_id(e['item'])}=<what you recommend>'"
        for e in rep.get("needs_human") or []
        if not str(e.get("recommendation") or "").strip()
    ]


def _owner(e: dict[str, Any]) -> str:
    """The owner / answer-type suffix of a row: `  [agent, yn]`, nothing when neither is set."""
    bits = [b for b in (e.get("agent"), "yn" if e.get("answer_type") == "yn" else "") if b]
    return f"  [{', '.join(bits)}]" if bits else ""


def render(rep: dict[str, Any]) -> str:
    """The card as text, the way the dash lays it out: cooking, roadmap, lanes, needs."""
    lines = [f"fleet {rep.get('fleet')}  manager {rep.get('manager')}  ts {rep.get('ts')}"]
    if _agent_name(rep.get("updated_by")):
        lines.append(f"  updated by {rep['updated_by']}")
    if rep.get("cooking"):
        lines.append(f"  cooking: {rep['cooking']}")
    for e in rep.get("roadmap") or []:
        note = f"  — {e['note']}" if e.get("note") else ""
        lines.append(f"  roadmap  {e.get('state', '?'):<8} {e.get('item')}{note}{_owner(e)}")
    for e in rep.get("lanes") or []:
        doing = f"  — {e['doing']}" if e.get("doing") else ""
        lines.append(f"  lane     {e.get('lane')}: {', '.join(e.get('agents') or [])}{doing}")
    for e in rep.get("needs_human") or []:
        why = f"  — {e['why']}" if e.get("why") else ""
        rec = e.get("recommendation")
        flag = "" if rec else "  (no recommendation)"
        lines.append(f"  needs    {e.get('item')}{why}{_owner(e)}{flag}")
        if rec:
            lines.append(f"           recommend: {rec}")
    return "\n".join(lines)
