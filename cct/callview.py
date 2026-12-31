"""What a phone call may hear of `ls`, `who`, `top`, `peek`, `draft`, `task` and `project`.

What a call hears is said aloud and leaves the computer. So on a call these verbs end here or pass
through here, and the rows are built from an allow list: a column of the normal listings cannot
come along by accident, and no private agent is among them. It is a filter against saying a name by
chance, not a wall: a shell on the call can still find names (tmux, ps, files).
"""

from __future__ import annotations

import json
import sys
from typing import TYPE_CHECKING, Any, TextIO

from . import machines, mapping, orgs, privacy, remotels
from .errors import failed, usage

if TYPE_CHECKING:
    from collections.abc import Callable

    from .config import Config
    from .lsfilter import LsFilter
    from .resolve import World

NOTE = "private agents are not listed on a call"
TEST_CALL = "CCT_CALL_TEST"  # a test call counts what it hears: it gets the rows without NOTE
UNKNOWN = "no agent of that name that a call may know of"
NOT_SHOWN = "not shown"
TASK_NOTE = "tasks of private agents are not listed on a call"
_TOP = ("name", "engine", "fleet", "state", "age", "pid", "rss_kb")  # no folder, tag or account
_NOT_HERE = ("--archived", "--no-fleet", "--write-cache")

Row = dict[str, str]


def on_call(cfg: Config) -> bool:
    """Whether a call's tool runs this (the dash sets AI_AGENT for every command of a call)."""
    return cfg.process_env.get("AI_AGENT") == "cct-call"


def _rows(cfg: Config, names: list[str], scan: dict[str, Any]) -> list[Row]:
    """The rows of `names` a call may know of: one that cannot be placed is not among them."""
    out = []
    for name in names:
        m = scan.get(name) or {}
        if not privacy.hidden(cfg, (name,), (m.get("fleet"),), caller=""):
            row = {"name": name, "engine": str(m.get("engine") or "claude")}
            out.append({**row, "fleet": str(m.get("fleet") or "")})
    return out


def _other_hosts(cfg: Config, flt: LsFilter | None) -> list[str]:
    """The other computers that have agents. This one cannot say which of those are private.

    By the computer alone (`--host`): a filter by fleet or role would answer yes or no about a
    fleet that is private over there.
    """
    if flt is not None and not flt.remote_wanted:
        return []
    hosts = {e["host"] for e in remotels.remote_agents(cfg)}
    if flt is not None:
        hosts = {h for h in hosts if flt.wants_host(h)}
    return sorted(machines.friendly(cfg, h) for h in hosts)


def hidden_name(cfg: Config, name: object) -> bool:
    """Whether a call may not know of this name; one that cannot be placed counts too."""
    return privacy.hidden(cfg, (name,), (), caller="")


def gate(cfg: Config, world: World, verb: str, name: str, argv: list[str]) -> None:
    """`peek` and `draft` on a call: a private name answers like one that nobody has."""
    if "--host" in argv:
        raise usage(f"cct {verb}: --host is refused on a call")
    known = name in mapping.load_all_listing(cfg) or name in world.tmux.list_session_names()
    if not known or hidden_name(cfg, name):
        raise failed(f"cct {verb}: {UNKNOWN}")


def rows_to_hear(
    cfg: Config,
    rows: list[Any],
    names: Callable[[Any], tuple[object, ...]],
    fleets: Callable[[Any], tuple[object, ...]] = lambda _r: (),
) -> list[Any]:
    """Bus or ledger rows; on a call without those from or to a private agent."""
    if not on_call(cfg):
        return rows
    return [r for r in rows if not privacy.row_hidden(cfg, r, names(r), fleets(r), caller="")]


def say_note(cfg: Config) -> None:
    """On a call: that something was left out goes to stderr, so `--json` stays what it was."""
    if on_call(cfg) and not cfg.process_env.get(TEST_CALL):
        print(NOTE, file=sys.stderr)


def card(cfg: Config, rep: dict[str, Any]) -> dict[str, Any]:
    """A fleet card as a call may hear it: a private agent's name says `NOT_SHOWN`.

    The rows stay, so the card still counts right. Free text in a row is not searched for names.
    """
    if not on_call(cfg):
        return rep

    def said(name: object) -> object:
        return NOT_SHOWN if name and hidden_name(cfg, name) else name

    out = dict(rep)
    out["manager"] = said(rep.get("manager"))
    for part in [p for p in ("roadmap", "lanes", "needs_human") if p in rep]:
        rows = []
        for stored in rep[part] or []:
            row = dict(stored)
            if "agent" in row:
                row["agent"] = said(row["agent"])
            if "agents" in row:
                row["agents"] = [said(a) for a in row["agents"] or []]
            rows.append(row)
        out[part] = rows
    return out


def task(cfg: Config, rec: dict[str, Any]) -> dict[str, Any] | None:
    """A task (already through `tasks.shown`) as a call may hear it, None = not at all.

    It is not there when a private agent or fleet is named anywhere in it: assignee, creator,
    fleet, or any row of its history (one that was private's and went to an ordinary agent).
    """
    history = [h for h in rec.get("history") or [] if isinstance(h, dict)]
    named = [rec.get("assigned_to"), rec.get("created_by")]
    named += [h.get("by") for h in history]
    parties = tuple(n for n in named if n)
    fleets = (rec.get("project"), rec.get("fleet"))
    if privacy.row_hidden(cfg, rec, parties, fleets, caller=""):  # its stamp counts too
        return None
    return rec


def project(cfg: Config, rec: dict[str, Any]) -> bool:
    """Whether a call may know of this project row."""
    who_wrote = (rec["registered_by"],) if rec.get("registered_by") else ()
    fleets = (rec.get("fleet"), rec.get("name"))
    return not privacy.row_hidden(cfg, rec, who_wrote, fleets, caller="")


def top(cfg: Config, world: World, argv: list[str], out: TextIO | None = None) -> int:
    """`cct top` on a call: this computer's agents, the columns of `_TOP` only."""
    from .top import _parse, snapshot

    out = sys.stdout if out is None else out
    args = _parse(argv)  # as off a call: a mistyped flag is refused, not dropped
    if args["hosts"] or args["all"]:
        flag = "--all" if args["all"] else "--host"
        raise usage(f"cct top: {flag} is refused on a call, another computer is not asked")
    found = snapshot(cfg, world, fleet=args["fleet"], tags=args["tags"], include_unmanaged=False)
    privacy.reset()
    rows = [
        {k: r[k] for k in _TOP}
        for r in found
        if r["kind"] != "unmanaged"
        and not privacy.hidden(cfg, (r["name"],), (r["fleet"],), caller="")
    ]
    note = "" if cfg.process_env.get(TEST_CALL) else NOTE
    if args["json"]:
        print(json.dumps(rows), file=out)
        print(note, file=sys.stderr)
        return 0
    for r in rows:
        print(
            f"  {r['name']:28} {r['state']:11} {r['engine']:8} {r['fleet']}  {r['age']}", file=out
        )
    for line in _tail([], note):
        print(line, file=out)
    return 0


def who(
    cfg: Config,
    world: World,
    target: str | None,
    tag: list[str] | None,
    *,
    as_json: bool,
    out: TextIO | None = None,
) -> int:
    """`cct who [target]` on a call. A private target answers like one that nobody has."""
    from .fleet import _who_roster

    out = sys.stdout if out is None else out
    target = target or orgs.project_of_cwd(cfg, world.cwd())
    agents, listing, _repo = _who_roster(cfg, target, tag)
    up = set(world.tmux.list_session_names())
    privacy.reset()  # after the reads, as for `ls`
    rows = []
    for e in sorted(agents, key=lambda x: str(x.get("name", ""))):
        name = str(e.get("tmux") or e.get("name") or "")
        m = listing.get(name) or {}
        if not privacy.hidden(cfg, (name,), (m.get("fleet"), e.get("fleet")), caller=""):
            row = {"name": name, "engine": str(m.get("engine") or e.get("engine") or "claude")}
            rows.append({**row, "fleet": str(m.get("fleet") or e.get("fleet") or "")})
    note = "" if cfg.process_env.get(TEST_CALL) else NOTE
    if as_json:
        print(json.dumps([{**r, "live": r["name"] in up} for r in rows]), file=out)
        print(note, file=sys.stderr)
        return 0
    if rows:
        print(f"# {target} — {len(rows)} agent(s)", file=out)
    else:
        print(f"cct who: nothing registered for '{target}'", file=out)
    for r in rows:
        mark = "●live" if r["name"] in up else "○dormant"
        fleet = f"  fleet={r['fleet']}" if r["fleet"] else ""
        print(f"  {mark:8} {r['name']:26} [{r['engine']}]{fleet}", file=out)
    for line in _tail([], note):
        print(line, file=out)
    return 0


def ls(
    cfg: Config, world: World, argv: list[str], flt: LsFilter | None, out: TextIO | None = None
) -> int:
    """Every form of `cct ls` on a call."""
    from .fleet import classify_dormant

    out = sys.stdout if out is None else out
    if bad := next((a for a in _NOT_HERE if a in argv), ""):
        raise usage(f"cct ls: {bad} is not listed on a call")
    flt = flt if flt is not None and flt.any else None
    scan = mapping.load_all_listing(cfg)
    up = [n for n in world.tmux.list_session_names() if not n.endswith("-grid")]
    mine = {n: m for n, m in scan.items() if flt is None or flt.match_local(n, m, live=n in up)}
    live = [n for n in up if flt is None or n in mine]
    dormant: list[str] = []
    broken: list[str] = []
    if flt is None or not flt.active:
        asleep, lost, paneless = classify_dormant(cfg, mine, set(up))
        dormant = [e["name"] for e in (*paneless, *asleep)]
        broken = [e["name"] for e in lost]
    others = _other_hosts(cfg, flt)
    privacy.reset()  # after the reads: a fleet may have turned private meanwhile
    note = "" if cfg.process_env.get(TEST_CALL) else NOTE
    if "--names" in argv:
        wanted = [] if "--remote" in argv else live if "--live" in argv else sorted(mine)
        names = [row["name"] for row in _rows(cfg, wanted, scan)]
        tail = _tail(others if "--remote" in argv else [], note)
        if "--json" in argv:  # a list has no room for the note: a call hears stderr too
            print(json.dumps(names), file=out)
            print("\n".join(tail), file=sys.stderr)
        else:
            print("\n".join([*names, *tail]), file=out)
        return 0
    rows = {"live": _rows(cfg, live, scan), "dormant": _rows(cfg, dormant, scan)}
    rows["broken"] = _rows(cfg, broken, scan)
    if "--json" in argv:
        report = {"schema": 1, **rows, "adoptable": [], "paneless": [], "runs": []}
        print(json.dumps({**report, "not_shown_hosts": others, "note": note}), file=out)
        return 0
    for word, mark in (("live", "●"), ("dormant", "○"), ("broken", "✗")):
        if word == "broken" and not rows[word]:
            continue
        print(f"# {word} ({len(rows[word])}) {machines.friendly(cfg, cfg.host_label)}", file=out)
        for r in rows[word]:
            fleet = f"  fleet={r['fleet']}" if r["fleet"] else ""
            print(f"  {mark} {r['name']:28} {r['engine']}{fleet}", file=out)
    for line in _tail(others, note):
        print(line, file=out)
    return 0


def _tail(others: list[str], note: str) -> list[str]:
    away = [f"not shown: the agents of {', '.join(others)} (another computer)"] if others else []
    return [*away, *([note] if note else [])]
