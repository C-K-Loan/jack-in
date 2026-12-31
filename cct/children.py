"""`cct wait --children`: block on the sessions this one spawned (PARENT-CHILD, slice 1).

The tree already exists in the mappings: a spawn and a fork record `spawned_by` (the spawner's
cct_uuid, rename-proof). `parent_cct_uuid` says what a fork was copied FROM; it names the owner
only of a fork nobody is recorded for (`_owner`). This module only READS it:

  * `children_of`  the sessions `name` spawned or forked;
  * `wait`         poll them until all (default) or any is FINISHED, or the timeout passes;
  * `orphans`      live children whose spawner is no longer a live session (the metric a
                   manager can watch: workers that outlived the agent that owned them).

A child is finished when its agent-status state is `done` (`--idle` also accepts `idle`) or it
is no longer a live session ("exited"). `--any` watches only the children that are live when the
wait begins: one stopped last week is not news. A manager stops polling with `cct peek`: the child
says `cct agent-status done "<what>"` and the parent's `cct wait --children` returns.

Exit codes are their OWN block, clear of cct's send language (3 retry, 4 login, 5 unconfirmed:
never reused here): 0 finished, 20 a child needs an answer (`_asking`), 21 timed out,
22 refused (no children, or not inside a session), 23 no signal (the stragglers never published
a status at all, so "still running" cannot be told from "never started").
Every wait appends one row to children-waits.jsonl (name, mode, children, waited_s, result), so
wait latency is measurable without instrumenting the callers.
Read-only: it never sends, kills or edits a record.

PEERS: `cct wait --idle <name>...` watches ANY named local session the same way (zero tokens
spent in the watched session: it reads the same agent-status record the dash reads, at the same
5 s poll, and sends nothing). An already-idle peer returns at once. Same exit codes, plus 24:
a watched peer is gone or stopped (not a live session), so it will never go idle. A name with no
session at all is refused (22). Idle needs no `--children`; `--any` / `--all` / `--timeout` /
`--fresh` / `--since-turn` / `--json` behave as for children.
"""

from __future__ import annotations

import itertools
import json
import os
import sys
import time
from typing import TYPE_CHECKING, Any

from . import mapping as mapping_mod
from . import messaging, privacy, ptyholder, remotels
from . import status as status_mod
from .errors import CctError, usage
from .jsonio import append_jsonl

if TYPE_CHECKING:
    from collections.abc import Callable
    from typing import TextIO

    from .config import Config
    from .resolve import World

__all__ = [
    "children_of",
    "metrics_path",
    "orphans",
    "parent_of",
    "parse",
    "report_done",
    "reports_path",
    "run",
    "wait",
]

EXIT_NEEDS_ANSWER = 20
EXIT_TIMEOUT = 21
EXIT_REFUSED = 22
EXIT_NO_SIGNAL = 23
EXIT_GONE = 24
DEFAULT_TIMEOUT_S = 600
GRACE_S = 120.0  # a fresh session reads idle before its agent starts
POLL_S = 5.0
EXIT_HELP = (
    "exit codes: 0 done | 20 a child needs an answer (blocked, or waiting on a human/agent) | "
    "21 timed out | "
    "22 refused (no children, or not in a session) | "
    "23 no signal (children never published a status) | "
    "24 a watched peer is gone or stopped"
)
USAGE = (
    "usage: cct wait --children [--any|--all] [--timeout SECONDS] [--idle]\n"
    "           [--fresh | --since-turn N] [--name <me>] [--json]\n"
    "       cct wait --idle <name>... [--any|--all] [--timeout SECONDS]\n"
    "           [--fresh | --since-turn N] [--json]\n"
    "       cct wait --orphans [--json]"
)


def metrics_path(cfg: Config) -> str:
    """One row per finished wait; host state, beside the other jsonl logs."""
    return os.path.join(cfg.cct_dir, "children-waits.jsonl")


def reports_path(cfg: Config) -> str:
    """One row per done-report attempt (sent / failed): the report-delivery metric."""
    return os.path.join(cfg.cct_dir, "child-reports.jsonl")


def _rows(cfg: Config) -> dict[str, dict[str, Any]]:
    return {n: m for n, m in mapping_mod.load_all_listing(cfg).items() if isinstance(m, dict)}


def _owner(m: dict[str, Any]) -> str:
    """The cct_uuid of the agent this one belongs to: its spawner, else what it was forked from."""
    return str(m.get("spawned_by") or m.get("parent_cct_uuid") or "")


def children_of(cfg: Config, name: str) -> list[dict[str, Any]]:
    """Mappings spawned or branched by `name`, sorted by name: ``[{name, uuid, mapping}]``."""
    rows = _rows(cfg)
    me = str((rows.get(name) or {}).get("cct_uuid") or "")
    if not me:
        return []
    return [
        {"name": n, "uuid": str(m.get("uuid") or ""), "mapping": m}
        for n, m in sorted(rows.items())
        if _owner(m) == me
    ]


def _peer_kids(cfg: Config, names: list[str]) -> tuple[list[dict[str, Any]], list[str]]:
    """``(watch list, names with no session at all)`` for `wait --idle <name>...`."""
    rows = _rows(cfg)
    uniq = list(dict.fromkeys(names))
    kids = [
        {"name": n, "uuid": str(rows[n].get("uuid") or ""), "mapping": rows[n]}
        for n in uniq
        if n in rows
    ]
    return kids, [n for n in uniq if n not in rows]


def parent_of(cfg: Config, name: str) -> str:
    """The CURRENT name of the session that spawned or branched `name`, or ''."""
    rows = _rows(cfg)
    want = _owner(rows.get(name) or {})
    if not want:
        return ""
    return next((n for n, r in rows.items() if r.get("cct_uuid") == want), "")


def _reason(cfg: Config, name: str, uuid: str) -> str:
    """The status reason a waiter is shown: agent-written text, so hidden for a private agent."""
    rec = status_mod.record(cfg, name, uuid)
    return str(privacy.blank(cfg, rec, ("reason",), (name,)).get("reason") or "")


def _for_the_parent(reason: str) -> str:
    """A status reason without its `| Q:` / `| REVIEW:` segments: they are for the human."""
    parts = [p.strip() for p in reason.split("|")]
    return " | ".join(p for p in parts if p and not p.startswith(("Q:", "REVIEW:")))


def report_done(
    cfg: Config,
    world: World,
    name: str,
    reason: str,
    *,
    env: Any = None,
    prev_state: str = "",
) -> bool:
    """A child that just stamped `done` tells its LIVE parent, once, parked for when it wakes.

    OPT-IN (CCT_CHILD_REPORT=1; default off, so live agents behave as before). Only the
    transition INTO done reports, so a re-stamp every 30 minutes never repeats it. Never raises:
    a report is a courtesy on top of the status write, which has already succeeded.
    """
    env = cfg.env if env is None else env
    if env.get("CCT_CHILD_REPORT") != "1" or prev_state == "done":
        return False
    try:
        parent = parent_of(cfg, name)
        if not parent or not world.has_live(parent):
            return False
        said = _for_the_parent(reason)
        said = privacy.blank(cfg, {"text": said}, ("text",), (name,), caller=parent)["text"]
        text = f"[child done] {name}" + (f": {said}" if said else "")
        result = "sent"
        try:
            rc = messaging.send(cfg, world, parent, text, on_wake=True)
            if rc not in (0, 5):
                result = "failed"
        except CctError:
            result = "failed"
        append_jsonl(
            reports_path(cfg),
            {"ts": time.time(), "child": name, "parent": parent, "result": result},
        )
    except Exception as e:  # noqa: BLE001 -- a courtesy must never fail agent-status
        print(f"cct agent-status: child report skipped: {e}", file=sys.stderr)
        return False
    return result == "sent"


def orphans(cfg: Config, world: World) -> list[dict[str, Any]]:
    """Live children whose owner is not live: stopped, archived, or gone without a record ("").

    An owner that MOVED to another host is not gone.
    """
    rows = _rows(cfg)
    by_uuid = {str(m.get("cct_uuid") or ""): n for n, m in rows.items() if m.get("cct_uuid")}
    retired = mapping_mod.load_all_listing(cfg, archived=True)
    was = {str(m.get("cct_uuid") or ""): (n, m) for n, m in retired.items()}
    found = []
    for n, m in sorted(rows.items()):
        owner = _owner(m)
        if not owner or not world.has_live(n):
            continue
        parent = by_uuid.get(owner)
        if parent is None:
            parent, old = was.get(owner, ("", {}))
            if (old.get("archive") or {}).get("moved_to"):
                continue
        elif world.has_live(parent):
            continue
        found.append({"name": n, "parent": parent})
    return found


def _alive(cfg: Config, world: World, child: dict[str, Any]) -> bool:
    """Is an engine still there? Not the same as "a tmux session exists", in both directions.

    A cell pane is kept after its engine died (`remain-on-exit`); a pty engine is kept after its
    pane died (an orphan holder).
    """
    m = child["mapping"]
    if world.has_live(child["name"]):
        dead = getattr(world, "pane_dead", None)  # an in-process fake has no panes to keep
        return bool(m.get("pty")) or dead is None or not dead(child["name"])
    ident = mapping_mod.session_ident(m, child["name"])
    return bool(m.get("pty")) and ptyholder.orphan_record(cfg, ident) is not None


def _look(cfg: Config, world: World, child: dict[str, Any]) -> tuple[str, int, bool]:
    """``(state, turn, needs an answer)`` of one child, from ONE read of its record."""
    rec = status_mod.record(cfg, child["name"], child["uuid"])
    turn = int(rec.get("turn") or 0)
    if not _alive(cfg, world, child):
        return "exited", turn, False
    if not _known_engine(child):
        return "no_signal", turn, False  # cct cannot read this agent at all: never a fake idle
    state = str(rec.get("state") or "unknown")
    return state, turn, _asking(state, str(rec.get("on") or ""))


def _asking(state: str, on: str) -> bool:
    """Does somebody have to answer this child? `waiting` alone is a gate or a long run cooking.

    A `blocked` that names no target counts: it means someone must act.
    """
    if state == "blocked":
        return on not in ("machine", "other")
    return state == "waiting" and on in ("human", "agent")


def _turn(cfg: Config, child: dict[str, Any]) -> int:
    return int(status_mod.record(cfg, child["name"], child["uuid"]).get("turn") or 0)


def _known_engine(child: dict[str, Any]) -> bool:
    from .engines import ENGINES

    return str(child["mapping"].get("engine") or "claude") in ENGINES


def _watch_list(cfg: Config, me: str, peers: list[str] | None) -> tuple[list[dict[str, Any]], str]:
    """``(sessions to watch, why refused or '')``: `me`'s children, or the named peers."""
    if not peers:
        kids = children_of(cfg, me)
        away = _elsewhere(cfg, me)
        if kids and away:
            print(f"cct wait: on other hosts, not watched here: {away}", file=sys.stderr)
        why = f"'{me}' has no children (spawned or branched sessions)"
        return kids, "" if kids else why + (f" on this host; on others: {away}" if away else "")
    kids, missing = _peer_kids(cfg, peers)
    if missing:
        return kids, "no such session: " + ", ".join(missing)
    return kids, "cannot watch itself" if me in peers else ""


def _elsewhere(cfg: Config, me: str) -> str:
    """`host:name` of `me`'s children on other hosts (this host's replica knows them), or ''."""
    ident = str((mapping_mod.load_listing(cfg, me) or {}).get("cct_uuid") or "")
    rows = remotels.remote_agents(cfg) if ident else []
    return ", ".join(sorted(f"{r['host']}:{r['name']}" for r in rows if r["spawned_by"] == ident))


def _verdict(met: bool, asking: bool, late_states: list[str]) -> tuple[str, int]:
    """``(result, exit code)`` once the wait loop stops."""
    if met:
        return "ok", 0
    if asking:
        return "needs_answer", EXIT_NEEDS_ANSWER
    if all(s in ("unknown", "no_signal") for s in late_states):
        return "no_signal", EXIT_NO_SIGNAL
    return "timeout", EXIT_TIMEOUT


def _settled(state: str, finished: set[str], fenced_ok: bool, started: bool) -> bool:
    """Is this state a real finish?

    `exited` always; `done`/`idle` only behind the turn fence, and `idle` also only once the agent
    was seen working or the startup grace is over.
    """
    if state == "exited":
        return True
    if state not in finished or not fenced_ok:
        return False
    return state != "idle" or started


def wait(
    cfg: Config,
    world: World,
    me: str,
    *,
    mode: str = "all",
    timeout: float = DEFAULT_TIMEOUT_S,
    idle_ok: bool = False,
    as_json: bool = False,
    fresh: bool = False,
    since_turn: int | None = None,
    peers: list[str] | None = None,
    grace: float = GRACE_S,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    out: TextIO | None = None,
) -> int:
    """Wait for `me`'s children, or for `peers`; exit codes 20-24, see the module docstring."""
    out = sys.stdout if out is None else out
    kids, refusal = _watch_list(cfg, me, peers)
    if refusal:
        print(f"cct wait: {refusal}", file=out)
        return EXIT_REFUSED
    if mode == "any" and not peers:
        # a child that was down before this wait began did not finish IN it; with nobody left to
        # watch they all count, as they do for `--all`
        kids = [k for k in kids if _alive(cfg, world, k)] or kids
    finished = {"done", "exited"} | ({"idle"} if idle_ok or peers else set())
    start = clock()
    # TURN FENCE: a finished state only counts once the child's turn is HIGHER than the baseline
    # (`--since-turn N`, or the turn seen when this wait began with `--fresh`): an idle/done read
    # from before the send ran is stale, whatever its timestamp says.
    base = {k["name"]: since_turn if since_turn is not None else _turn(cfg, k) for k in kids}
    seen_working: set[str] = set()
    while True:
        seen = {k["name"]: _look(cfg, world, k) for k in kids}
        states = {n: s for n, (s, _t, _a) in seen.items()}
        turns = {n: t for n, (_s, t, _a) in seen.items()}
        seen_working |= {n for n, s in states.items() if s == "working"}
        waited = clock() - start
        settled = {
            n: _settled(
                s,
                finished,
                turns[n] > base[n] if (fresh or since_turn is not None) else True,
                n in seen_working or turns[n] > 0 or waited >= grace,
            )
            for n, s in states.items()
        }
        n_done = sum(settled.values())
        met = n_done >= 1 if mode == "any" else n_done == len(states)
        asking = [n for n, (_s, _t, asks) in seen.items() if asks]
        blind = all(s == "no_signal" for n, s in states.items() if not settled[n])
        if met or asking or blind or waited >= timeout:
            break
        sleep(min(POLL_S, max(0.0, timeout - waited)))
    late = [n for n in states if not settled[n]]
    result, rc = _verdict(met, bool(asking), [states[n] for n in late])
    if peers and rc == 0 and "exited" in {states[n] for n in states if settled[n]}:
        result, rc = "gone", EXIT_GONE
    reasons = {k["name"]: _reason(cfg, k["name"], k["uuid"]) for k in kids}
    try:
        append_jsonl(
            metrics_path(cfg),
            {
                "ts": time.time(),
                "name": me or "-",
                "mode": f"peers-{mode}" if peers else mode,
                "children": len(kids),
                "waited_s": round(waited, 1),
                "result": result,
            },
        )
    except OSError as e:  # a metric must never fail the wait
        print(f"cct wait: metric not written: {e}", file=sys.stderr)
    if as_json:
        print(
            json.dumps(
                {
                    "result": result,
                    "waited_s": round(waited, 1),
                    "children": states,
                    "turns": turns,
                    **({"reasons": reasons} if peers else {}),
                }
            ),
            file=out,
        )
    else:
        for n, s in states.items():
            print(f"{n}\t{s}" + (f"\t{reasons[n]}" if peers and reasons[n] else ""), file=out)
        if result == "gone":
            gone = [n for n, s in states.items() if s == "exited"]
            print(f"cct wait: gone or stopped, will never go idle: {', '.join(gone)}", file=out)
        elif result == "needs_answer":
            print(f"cct wait: needs an answer: {', '.join(asking)}", file=out)
        elif not met:
            why = "no status published by" if result == "no_signal" else "still running:"
            print(f"cct wait: {result} after {int(waited)}s, {why} {', '.join(late)}", file=out)
    return rc


def _take_value(o: dict[str, Any], flag: str, value: str) -> None:
    if flag == "--name":
        o["name"] = value
        return
    if flag == "--since-turn":
        try:
            o["since_turn"] = int(value)
        except ValueError:
            raise usage(f"cct wait: --since-turn wants a number, got '{value}'") from None
        return
    try:
        o["timeout"] = float(value)
    except ValueError:
        raise usage(f"cct wait: --timeout wants seconds, got '{value}'\n{USAGE}") from None


def parse(argv: list[str]) -> dict[str, Any]:
    """Options for run: mode, timeout, idle_ok, name, as_json, orphans."""
    o: dict[str, Any] = {
        "mode": "all",
        "timeout": DEFAULT_TIMEOUT_S,
        "idle_ok": False,
        "name": "",
        "as_json": False,
        "fresh": False,
        "since_turn": None,
        "peers": [],
        "orphans": False,
        "help": False,
    }
    seen = False
    i = 0
    while i < len(argv):
        a = argv[i]
        if a in ("--help", "-h"):
            o["help"] = True
            seen = True
        elif a == "--children":
            seen = True
        elif a == "--orphans":
            o["orphans"] = seen = True
        elif a in ("--any", "--all"):
            o["mode"] = a[2:]
        elif a == "--idle":
            o["idle_ok"] = True
            names = list(itertools.takewhile(lambda x: not x.startswith("-"), argv[i + 1 :]))
            o["peers"] += names
            i += len(names)
            seen = seen or bool(names)
        elif a == "--fresh":
            o["fresh"] = True

        elif a == "--json":
            o["as_json"] = True
        elif a in ("--timeout", "--name", "--since-turn") and i + 1 < len(argv):
            i += 1
            _take_value(o, a, argv[i])
        else:
            raise usage(f"cct wait: unknown arg '{a}'\n{USAGE}")
        i += 1
    if not seen:
        raise usage(f"cct wait: say what to wait on\n{USAGE}")
    if o["peers"] and "--children" in argv:
        raise usage(f"cct wait: --children and --idle <name>... are separate waits\n{USAGE}")
    return o


def run(cfg: Config, world: World, opts: dict[str, Any], out: TextIO | None = None) -> int:
    """Dispatch a parsed `cct wait`."""
    from .lifecycle import self_session_name

    out = sys.stdout if out is None else out
    if opts["help"]:
        print(f"{USAGE}\n{EXIT_HELP}", file=out)
        return 0
    if opts["orphans"]:
        rows = orphans(cfg, world)
        if opts["as_json"]:
            print(json.dumps({"orphans": rows}), file=out)
        else:
            for r in rows:
                print(f"{r['name']}\tparent {r['parent'] or '(no record)'} is gone", file=out)
            print(f"{len(rows)} orphan(s)", file=out)
        return 0
    me = opts["name"] or self_session_name(cfg, world)
    if not me and not opts["peers"]:
        print(f"cct wait: not inside a session (pass --name <session>)\n{EXIT_HELP}", file=out)
        return EXIT_REFUSED
    return wait(
        cfg,
        world,
        me,
        mode=opts["mode"],
        timeout=opts["timeout"],
        idle_ok=opts["idle_ok"],
        as_json=opts["as_json"],
        fresh=opts["fresh"],
        since_turn=opts["since_turn"],
        peers=opts["peers"],
        out=out,
    )
