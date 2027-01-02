"""`cct calls tool <tool> <json>`: what the Claude app may ask on a call. Only the dash runs it.

Five tools, and all of them only read. The answer is one JSON object, at most ANSWER_MAX long.

Private fleets do not exist here. Every name is looked up in `_visible`, which never holds a
private agent, so a private name and an unknown one take the same path and get the same answer.
Text an agent wrote is cut, stripped of control characters, and always beside its author's name.
"""

from __future__ import annotations

import calendar
import contextvars
import difflib
import json
import os
import time
from collections import Counter
from typing import TYPE_CHECKING, Any

from cct import (
    dbstatus,
    display,
    fleetreport,
    headless,
    items,
    mapping,
    mcp,
    names,
    privacy,
    selfstate,
    status,
    transcripts,
)
from cct.errors import CctError, usage
from cct.resolve import World
from cct.selfstate import STAMP_HOLDS

from . import brief, clones, observe, orders, simcall, summary, toolsock

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence

    from cct.config import Config

ENDED_ROOM = 400  # characters beside it for orders that ended; both fit toolsock.ANSWER_MAX
ANSWER_MAX = 6000  # characters of one answer; toolsock.py refuses one over its own, larger limit
REPLY_MAX = 400
LINE_MAX = 200  # a status line, a headline
SHORT_MAX = 100  # the headline when every fleet is listed
USAGE = (
    "usage: cct calls tool <fleet_overview|needs_human|agent_status|replies|reply_more>"
    " <json arguments>"
)

PANES_END_S = 7.0  # after its start a command looks at no pane; the dash ends it at RUN_S
_BEGAN: contextvars.ContextVar[float | None] = contextvars.ContextVar("began", default=None)

_Agents = dict[str, dict[str, Any]]
_Fact = tuple[dict[str, Any], int | None, str | None]  # own status, minutes since active, pane word


def _flat(text: object) -> str:
    """One line of printable text."""
    return " ".join("".join(c if c.isprintable() else " " for c in str(text or "")).split())


def _clean(text: object, limit: int) -> str:
    """One line of printable text, cut to `limit`."""
    flat = _flat(text)
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def _dump(answer: dict[str, Any]) -> str:
    return json.dumps(answer, ensure_ascii=False)


def _fit(answer: dict[str, Any], *keys: str) -> dict[str, Any]:
    """The answer, cut until it fits: rows go from the end of the first of `keys` that has any.

    It says how many: `not_shown` of the last key, `<key>_not_shown` of one before it.
    """
    while len(_dump(answer)) > ANSWER_MAX:
        key = next(k for k in keys if answer.get(k))
        answer[key].pop()
        left = "not_shown" if key == keys[-1] else f"{key}_not_shown"
        answer[left] = answer.get(left, 0) + 1
    return answer


def _fit_fleets(answer: dict[str, Any]) -> dict[str, Any]:
    """All fleets: the last ones lose their headline before a fleet is left out."""
    for row in reversed(answer["fleets"]):
        if len(_dump(answer)) <= ANSWER_MAX:
            break
        for key in ("headline", "headline_minutes_ago"):
            del row[key]
        answer["without_headline"] = answer.get("without_headline", 0) + 1
    return _fit(answer, "fleets")


def _epoch(stamp: object) -> int | None:
    """The time of a stamp as cct writes it."""
    try:
        return calendar.timegm(time.strptime(str(stamp), "%Y-%m-%dT%H:%M:%SZ"))
    except ValueError:
        return None


def _minutes_ago(stamp: object) -> int | None:
    then = _epoch(stamp)
    return None if then is None else max(0, int(time.time() - then) // 60)


def _visible(cfg: Config) -> _Agents:
    """This host's agents that a call may know of. One nobody can place is not among them."""
    return _filtered(cfg, _mapped(cfg))


def _mapped(cfg: Config) -> _Agents:
    """Every agent of this host, private ones too: only to be handed to `_filtered`."""
    return {n: m for n, m in mapping.load_all_listing(cfg).items() if m}


def _filtered(cfg: Config, agents: _Agents) -> _Agents:
    return {
        name: m
        for name, m in agents.items()
        if not privacy.hidden(cfg, (name,), (m.get("fleet"),), caller="")
    }


def _still_visible(cfg: Config, agents: _Agents) -> _Agents:
    """The filter with fresh sources, after the reads: a fleet may turn private meanwhile."""
    privacy.reset()
    return _filtered(cfg, agents)


def agents(cfg: Config) -> list[str]:
    """The names a call may know of."""
    return list(_visible(cfg))


def _record(cfg: Config, name: str, m: dict[str, Any]) -> dict[str, Any]:
    """The agent's own status, or {} when a private agent of an earlier time wrote it."""
    rec = status.record(cfg, name, str(m.get("uuid") or ""))
    who = (name, rec.get("identifier"))
    return {} if privacy.row_hidden(cfg, rec, who, (m.get("fleet"),), caller="") else rec


def _doing(rec: dict[str, Any], limit: int = LINE_MAX) -> str:
    """The "working on" line: the reason without its `| Q:` parts."""
    return _clean(str(rec.get("reason") or "").split("|", maxsplit=1)[0], limit)


def _unknown(kind: str, asked: str, known: Iterable[str]) -> dict[str, Any]:
    near = difflib.get_close_matches(names.slug(asked.strip()), sorted(known), n=3, cutoff=0.6)
    return {"error": f"no {kind} of that name on this computer", "did_you_mean": near}


def _stale(rec: dict[str, Any], word: str | None, ago: int | None) -> dict[str, Any]:
    """The mark for a self-report that what is seen contradicts (`observed` stays the live word)."""
    now = time.time()
    by = selfstate.stale_by(rec.get("state"), rec.get("updated_at"), word, ago, now)
    if not by:
        return {}
    said = selfstate.said(rec.get("state"), rec.get("updated_at"), by, now)
    return {"status_stale": True, "status_stale_by": by, "said": said}


def agent_status(cfg: Config, args: dict[str, Any]) -> dict[str, Any]:
    """One agent: what it says it does, and since when."""
    agents = _visible(cfg)
    name = names.slug(args["name"].strip())
    if name not in agents:
        return _unknown("agent", args["name"], agents)
    live = {name: agents[name]} if name in World(cfg).live_names() else {}
    rec, ago, word = _facts(cfg, {name: agents[name]}, _look(cfg, list(live)))[name]
    if name not in _still_visible(cfg, agents):
        return _unknown("agent", args["name"], _visible(cfg))
    stale = _stale(rec, word, ago) if live else {}
    return {
        **stale,
        "agent": name,
        "fleet": str(agents[name].get("fleet") or ""),
        "running": bool(live),
        "observed": (word or observe.UNKNOWN) if live else observe.GONE,
        "last_activity_minutes_ago": ago,
        "state": _clean(rec.get("state") or "not reported", SHORT_MAX),
        "reported_minutes_ago": _minutes_ago(rec.get("updated_at")),
        "doing": _doing(rec),
        "task": _clean(rec.get("task"), LINE_MAX),
    }


_RANK = {"blocker": 0, "decision": 1, "question": 2, "review": 3}
_KIND = {"HARD": "blocker", "BLOCKED": "blocker", "Q": "question", "REVIEW": "review"}
_KIND |= {"hard": "blocker", "q": "question", "review": "review"}  # as posted to the Inbox


def _waiting(cfg: Config, agents: _Agents) -> Iterable[tuple[str, str, str, object, object]]:
    """(kind, agent, fleet, since when, text) of all that waits for the human."""
    for row in status.inbox_rows(cfg, World(cfg), show_all=True):
        who = str(row["who"])
        if who in agents and row["text"] != privacy.STUB:
            yield _KIND[row["kind"]], who, _fleet(agents, who), row["updated_at"], row["text"]
    for item in items.rows(cfg):
        who = str(item.get("from"))
        ids = (who, item.get("cct_uuid") or item.get("identifier"))
        if (
            item.get("kind") in _KIND
            and who in agents
            and not privacy.row_hidden(cfg, item, ids, (item.get("fleet"),), caller="")
        ):
            yield _KIND[item["kind"]], who, _fleet(agents, who), item.get("ts"), item.get("text")
    for fleet in sorted({_fleet(agents, n) for n in agents} - {""}):
        report = fleetreport.show(cfg, fleet)[0] or {}
        for need in report.get("needs_human") or []:
            who = str(need.get("agent") or report.get("manager") or "")
            if not _sender_hidden(cfg, who):
                text = ": ".join(str(need[k]) for k in ("item", "why") if need.get(k))
                yield "decision", who, fleet, need.get("since"), text


def _fleet(agents: _Agents, name: str) -> str:
    return str(agents[name].get("fleet") or "")


def needs_human(cfg: Config, args: dict[str, Any]) -> dict[str, Any]:
    """What waits for the human: of live agents first, there blockers first, the newest on top."""
    agents = _visible(cfg)
    live = set(World(cfg).live_names())
    by_slug = {names.slug(f): f for f in {_fleet(agents, n) for n in agents} - {""}}
    only = None
    if "fleet" in args:
        only = by_slug.get(names.slug(args["fleet"].strip()))
        if only is None:
            return _unknown("fleet", args["fleet"], by_slug)
    rows: dict[tuple[str, str, str], dict[str, Any]] = {}  # a blocker is often reported twice
    for kind, who, fleet, since, text in _waiting(cfg, agents):
        said = _clean(text, LINE_MAX)
        if only in (None, fleet):
            row: dict[str, Any] = {"kind": kind, "from": _clean(who, SHORT_MAX), "fleet": fleet}
            row |= {"live": who in live, "text": said, "minutes_ago": _minutes_ago(since)}
            rows.setdefault((kind, who, said), row)
    old = 10**9  # one without a time goes last
    waiting = sorted(
        rows.values(),
        key=lambda r: (
            not r["live"],
            _RANK[r["kind"]],
            old if r["minutes_ago"] is None else r["minutes_ago"],
            r["fleet"],
            r["from"],
        ),
    )
    count = Counter(r["kind"] for r in waiting)
    return _fit({"count": dict(count), "waiting": waiting}, "waiting")


def _asked(cfg: Config) -> dict[str, Counter[str]]:
    """{q: open questions per agent, hard: blockers it posted to the Inbox}.

    A question is an Inbox item or a `| Q:` part of a status.
    """
    count = {"q": Counter[str](), "hard": Counter[str]()}
    for row in status.inbox_rows(cfg, World(cfg), show_all=True):
        count["q"][str(row["who"])] += row["kind"] == "Q"
    for row in items.rows(cfg):
        who = (row.get("from"), row.get("cct_uuid") or row.get("identifier"))
        if row.get("kind") in count and not privacy.row_hidden(
            cfg, row, who, (row.get("fleet"),), caller=""
        ):
            count[str(row["kind"])][str(row.get("from"))] += 1
    return count


def _active_minutes_ago(cfg: Config, m: dict[str, Any]) -> int | None:
    """Minutes since the agent's transcript last grew; None without one: a start is no activity."""
    then = transcripts.recency_epoch(cfg, {**m, "started_at": 0})
    return max(0, int(time.time() - then) // 60) if then else None


def _facts(cfg: Config, live: _Agents, seen: dict[str, str]) -> dict[str, _Fact]:
    """What each agent says, when it was last active, and what its pane showed (`seen`)."""
    with dbstatus.one_connection(cfg), transcripts.scan_once(cfg):
        return {
            n: (_record(cfg, n, m), _active_minutes_ago(cfg, m), seen.get(n))
            for n, m in live.items()
        }


def _look(cfg: Config, order: list[str]) -> dict[str, str]:
    """What the panes of these agents show, in the time that is left for it."""
    began = _BEGAN.get()
    spent = 0.0 if began is None else time.monotonic() - began
    return observe.states(cfg, order, max(0.0, min(observe.BUDGET_S, PANES_END_S - spent)))


def _observed(cfg: Config, facts: dict[str, _Fact]) -> dict[str, _Fact]:
    """The same facts with the panes read now, those of the last active agents first."""
    order = sorted(facts, key=lambda n: (facts[n][1] is None, facts[n][1] or 0, n))
    seen = _look(cfg, order)
    return {n: (rec, ago, seen.get(n)) for n, (rec, ago, _none) in facts.items()}


def _stuck(fact: _Fact) -> bool:
    """Its pane shows it waits, or it wrote `blocked` and has done nothing since."""
    rec, ago, word = fact
    if word in ("blocked", "working", observe.GONE):
        return word == "blocked"
    told = _minutes_ago(rec.get("updated_at"))
    return (
        rec.get("state") == "blocked"
        and told is not None
        and (ago is None or told <= ago + STAMP_HOLDS)
    )


def _fleet_row(cfg: Config, fleet: str, limit: int, facts: dict[str, _Fact]) -> dict[str, Any]:
    """One fleet: the headline of its report, and what its live agents (`facts`) do.

    working + blocked + unread may be less than live: the rest is idle or unknown.
    """
    report = fleetreport.show(cfg, fleet)[0] or {}
    manager = report.get("manager")
    hushed = bool(manager) and _sender_hidden(cfg, manager)  # its words go with its name
    active = [ago for _rec, ago, _word in facts.values() if ago is not None]
    stuck = {n: fact for n, fact in facts.items() if _stuck(fact)}
    unread = sum(word is None and n not in stuck for n, (_rec, _ago, word) in facts.items())
    return {
        "fleet": fleet,
        "live": len(facts),
        "working": sum(word == "working" for _rec, _ago, word in facts.values()),
        **({"unread": unread} if unread else {}),
        "last_activity_minutes_ago": min(active, default=None),
        "headline": "" if hushed else _clean(report.get("cooking"), limit),
        "headline_from": "" if hushed else _clean(manager, SHORT_MAX),
        "headline_minutes_ago": None if hushed else _minutes_ago(report.get("ts")),
        "decisions": sum(
            not _sender_hidden(cfg, need.get("agent") or manager or "")
            for need in report.get("needs_human") or []
        ),
        "blocked": [
            {
                "agent": n,
                "why": _doing(rec),
                "reported_minutes_ago": _minutes_ago(rec.get("updated_at")),
            }
            for n, (rec, _ago, _word) in stuck.items()
        ],
    }


_ORDER = ("blocked", "working", "idle", observe.UNKNOWN, observe.GONE)  # of one fleet's agents


def _agent_row(name: str, fact: _Fact) -> dict[str, Any]:
    """What its pane shows, and `blocked` when it waits: by its pane or by its own last words."""
    row: dict[str, Any] = {"agent": name, "observed": fact[2] or observe.UNKNOWN}
    row |= {"blocked": True} if _stuck(fact) else {}
    return {**row, "last_activity_minutes_ago": fact[1]}


def fleet_counts(cfg: Config, args: dict[str, Any]) -> dict[str, Any]:
    """fleet_overview without a look at any pane: what a test call gets."""
    return fleet_overview(cfg, args, panes=False)


def fleet_overview(cfg: Config, args: dict[str, Any], *, panes: bool = True) -> dict[str, Any]:
    """One fleet, or all that have a live agent: those in trouble first, then the last active.

    Only LIVE agents have their status and transcript read. A fleet keeps hundreds of dormant ones,
    and reading them all took longer than a call waits; what they last said is not news either. Of
    the fleets without a live agent the answer says how many there are and what they still ask.
    """
    asked_for = names.slug(args["fleet"].strip()) if "fleet" in args else None
    mapped = _mapped(cfg)
    live = {n: mapped[n] for n in sorted(World(cfg).live_names()) if n in mapped}
    if asked_for is not None:
        live = {n: m for n, m in live.items() if names.slug(_fleet(live, n)) == asked_for}
    facts = _facts(cfg, _filtered(cfg, live), {})  # who is hidden goes before anything is read
    if panes:
        facts = _observed(cfg, facts)
    asked = _asked(cfg)
    agents = _still_visible(cfg, mapped)
    known = {_fleet(agents, n) for n in agents} - {""}
    by_slug = {names.slug(f): f for f in sorted(known)}
    only = by_slug.get(asked_for) if asked_for is not None else None
    if asked_for is not None and only is None:
        return _unknown("fleet", args["fleet"], by_slug)
    crew: dict[str, dict[str, _Fact]] = {}
    for n in (n for n in facts if n in agents and _fleet(agents, n)):
        crew.setdefault(_fleet(agents, n), {})[n] = facts[n]
    questions, hard = Counter(dict.fromkeys(known, 0)), Counter[str]()
    for n in agents:
        questions[_fleet(agents, n)] += asked["q"][n]
        hard[_fleet(agents, n)] += asked["hard"][n]

    def row(f: str, limit: int) -> dict[str, Any]:
        posted = {"inbox_blockers": hard[f]} if hard[f] else {}
        told = _fleet_row(cfg, f, limit, crew.get(f, {}))
        return {**told, **posted, "open_questions": questions[f]}

    if only is not None:
        members = [_agent_row(n, fact) for n, fact in crew.get(only, {}).items()]
        members.sort(key=lambda m: ("blocked" not in m, _ORDER.index(m["observed"]), m["agent"]))
        return _fit({**row(only, LINE_MAX), "agents": members}, "agents", "blocked")
    rows = [row(f, SHORT_MAX) for f in crew]
    for r in rows:
        r["blocked"] = len(r["blocked"])
        del r["headline_from"]  # one fleet asked alone still says it: the room is for headlines
    rows.sort(key=_first)
    dormant = known - set(crew)
    return _fit_fleets(
        {
            "fleets": rows,
            "dormant_fleets": len(dormant),
            "dormant_open_questions": sum(questions[f] for f in dormant),
            "dormant_inbox_blockers": sum(hard[f] for f in dormant),
        }
    )


def _first(row: dict[str, Any]) -> tuple[int, float, str]:
    """The order of the fleets: a blocker, then what waits for the human, then the last active."""
    ago = row["last_activity_minutes_ago"]
    waits = 1 if row["open_questions"] or row["decisions"] else 2
    rank = 0 if row["blocked"] or row.get("inbox_blockers") else waits
    return rank, float("inf") if ago is None else ago, row["fleet"]


def _sender_hidden(cfg: Config, sender: object) -> bool:
    """True when the sender is private now, whatever it was when it wrote, or cannot be placed."""
    return mcp._voice_target_hidden(cfg, str(sender or privacy.UNPLACED))  # noqa: SLF001 -- one filter for every voice surface


def _part(flat: str, start: int, limit: int) -> dict[str, Any]:
    """`text` from `start` on, cut to `limit`; `more` and `left` when a rest remains."""
    text = flat[start : start + limit]
    left = len(flat) - start - len(text)
    return {"text": text, "more": True, "left": left} if left else {"text": text}


def _reply_row(r: dict[str, Any]) -> dict[str, Any]:
    """One reply as `replies` shows it: its first REPLY_MAX characters, and `more` when cut."""
    return {
        "id": r["seq"],
        "from": _clean(r["from"], SHORT_MAX),
        "minutes_ago": _minutes_ago(r["ts"]),
        **_part(_flat(r["text"]), 0, REPLY_MAX),
    }


def reply_more(cfg: Config, args: dict[str, Any], who: str = "") -> dict[str, Any]:
    """The part of one reply that starts at `offset`, up to what an answer holds.

    Only a reply `replies` may show: the same inbox, the same filter. Any other id, a hidden
    sender's too, and an offset past the end all say the same: not found.
    """
    rows = headless.messages(cfg, who or display.call_name(cfg))
    row = next(
        (r for r in rows if r["seq"] == args["id"] and not _sender_hidden(cfg, r["from"])), None
    )
    flat = _flat(row["text"]) if row else ""
    start = args["offset"]
    if row is None or start >= len(flat):
        return {"error": "not found"}
    base = {
        "id": row["seq"],
        "from": _clean(row["from"], SHORT_MAX),
        "minutes_ago": _minutes_ago(row["ts"]),
        "offset": start,
    }
    cut = len(flat) - start
    while True:
        answer = {**base, **_part(flat, start, cut)}
        if "more" in answer:
            answer["next_offset"] = start + len(answer["text"])
        over = len(_dump(answer)) - ANSWER_MAX
        if over <= 0:
            return answer
        cut = max(1, cut - over)


def _caller(cfg: Config, who: str) -> tuple[str, str]:
    """(name, id) of whose call it is. A clone's name can be used again, its master's id not."""
    if who:
        return who, str((clones.binding(cfg, who) or {}).get("master") or "")
    name = display.call_name(cfg)
    return name, str((mapping.load_listing(cfg, name) or {}).get("cct_uuid") or "")


def _listed(
    cfg: Config, by: tuple[str, str], inbox: list[dict[str, Any]]
) -> list[dict[str, Any]] | None:
    came = [(r["seq"], str(r["from"]), _epoch(r["ts"]) or 0.0) for r in inbox]
    return orders.listed(cfg, by, _visible(cfg), came)


def _inbox(cfg: Config, name: str) -> list[dict[str, Any]]:
    """The replies of the caller that a call may know."""
    return [r for r in headless.messages(cfg, name) if not _sender_hidden(cfg, r["from"])]


def _orders(cfg: Config, by: tuple[str, str], inbox: list[dict[str, Any]]) -> dict[str, Any]:
    """`orders` of the last day for `replies`: {} without any, None when nobody can read them."""
    found = _listed(cfg, by, inbox)
    if found is None:
        return {"orders": None}
    now, rows = time.time(), []
    for o in found[: orders.MOST]:
        row = {"to": o["to"], "status": o["status"], "minutes_ago": int(now - o["ts"]) // 60}
        rows.append({**row, "reply": o["reply"]} if "reply" in o else row)
    more = len(found) - len(rows)
    return {**({"orders": rows} if rows else {}), **({"orders_not_shown": more} if more else {})}


def _with_ended(
    cfg: Config, who: str, answer: dict[str, Any], late: Sequence[str]
) -> dict[str, Any]:
    """The answer, and how the orders `late` ended, which the caller last heard were on their way.

    They have room of their own (ENDED_ROOM), so nothing else is cut for them.
    """
    by = _caller(cfg, who)
    ended = [
        {k: o[k] for k in ("order", "to", "status")}
        for o in _listed(cfg, by, _inbox(cfg, by[0])) or ()
        if o["order"] in late and o["status"] in ("not sent", "not confirmed")
    ]
    while ended and len(_dump({"orders_ended": ended})) > ENDED_ROOM:
        ended.pop()  # it is told with the next answer
    return {**answer, "orders_ended": ended} if ended else answer


def order(cfg: Config, args: dict[str, Any], who: str = "") -> dict[str, Any]:
    """This call sends an order. An agent no call may know is not noted, like an unknown one."""
    name = str(args.get("agent") or "")
    ident = str(_visible(cfg).get(name, {}).get("cct_uuid") or "")
    oid, call = str(args.get("id") or ""), str(args.get("call") or "")
    return {"noted": orders.begin(cfg, _caller(cfg, who), (name, ident), oid, call)}


def order_end(cfg: Config, args: dict[str, Any], _who: str = "") -> dict[str, Any]:
    """The send of that order ended."""
    return {"noted": orders.end(cfg, str(args.get("id") or ""), args.get("rc"))}


def replies(cfg: Config, args: dict[str, Any], who: str = "") -> dict[str, Any]:
    """What reached the call master's inbox after reply `since`, oldest first.

    `next` is the `since` of the next look: the last reply that was shown. A reply that was left out
    does not show in it.
    """
    by = _caller(cfg, who)
    rows = headless.messages(cfg, by[0])
    last = max((r["seq"] for r in rows), default=0)
    since = args.get("since", 0)
    since = 0 if since > last else since  # the inbox was emptied and counts from 1 again
    seen = [r for r in rows if not _sender_hidden(cfg, r["from"])]
    new = [r for r in seen if r["seq"] > since]
    answer = _fit(
        {
            **_orders(cfg, by, seen),
            "replies": [_reply_row(r) for r in new],
            "next": new[-1]["seq"] if new else since,
        },
        "orders",  # they go first: a reply is never left out for them
        "replies",
    )
    if "not_shown" in answer:
        answer["next"] = answer["replies"][-1]["id"]
    return answer


READERS: dict[str, Callable[[Config, dict[str, Any]], dict[str, Any]]] = {
    "fleet_counts": fleet_counts,  # only the dash asks it, for a test call; no tool of the app
    "fleet_overview": fleet_overview,
    "needs_human": needs_human,
    "agent_status": agent_status,
    "replies": replies,
    "reply_more": reply_more,
}


# what the dash asks for a voice clone, beside the readers above: none of it is a tool of the app
CLONE_ONLY = ("check", "brief", "memory")
# what the dash notes of a `route_to`; the app cannot ask it
DASH_ONLY: dict[str, Callable[..., dict[str, Any]]] = {"order": order, "order_end": order_end}


def _clone(cfg: Config, clone: str, tool: str, args: dict[str, Any]) -> dict[str, Any]:
    """One question as a voice clone. Its binding is checked first, here, in the same process."""
    try:
        master = clones.check(cfg, clone)
        headless.pin_call_sender(cfg, clone)
    except CctError as e:
        return {"error": str(e)}
    ident = str((clones.binding(cfg, clone) or {}).get("master"))
    if tool == "check":
        folder = os.path.dirname(summary.path(cfg, master))
        fleet = clones.master_of(cfg, master)[0]
        return {"master": master, "id": ident, "fleet": fleet, "folder": folder}
    call = str(args.get("call", ""))
    if tool == "brief":
        return {"data": brief.data(cfg, master, ident, call, int(args.get("page", 1)))}
    if tool == "memory":
        return brief.remembered(cfg, master, ident, call)
    of_caller = {**DASH_ONLY, "replies": replies, "reply_more": reply_more}
    if tool in of_caller:
        return of_caller[tool](cfg, args, clone)
    return READERS[tool](cfg, args)


def command(cfg: Config, argv: list[str]) -> int:
    """`cct calls tool [--as <clone>] <tool> <json>`, as the call agent or as a voice clone."""
    who = ""
    if argv[:1] == ["--sim"] and len(argv) == 2:
        refused = simcall.why_not(cfg, argv[1])
        print(_dump({"error": refused} if refused else {"ok": True, "agent": argv[1]}))
        return 0
    if argv[:1] == ["--as"] and len(argv) > 1:
        who, argv = argv[1], argv[2:]
    late: list[str] = []
    if argv[:1] == ["--ended"] and len(argv) > 1:
        late, argv = argv[1].split(","), argv[2:]
    if len(argv) != 2:
        raise usage(USAGE)
    _BEGAN.set(time.monotonic())
    try:
        args = json.loads(argv[1])
    except ValueError:
        raise usage(USAGE) from None
    own = argv[0] in (*DASH_ONLY, *(CLONE_ONLY if who else ())) and isinstance(args, dict)
    asked = "fleet_overview" if argv[0] == "fleet_counts" else argv[0]  # the same arguments
    if not own and (why := toolsock.problem(asked, args)):
        raise usage(f"cct calls tool: {why}\n{USAGE}")
    if who:
        answer = _clone(cfg, who, argv[0], args)
        if late and "error" not in answer:
            answer = _with_ended(cfg, who, answer, late)
        print(_dump(answer))
        return 0
    try:
        headless.pin_call_sender(cfg)
    except CctError:
        answer = {
            "error": "the fleet tools are not set up: the call agent is not registered, or"
            " CCT_CALL_NAME cannot be its name"
        }
    else:
        answer = {**READERS, **DASH_ONLY}[argv[0]](cfg, args)
        if late:
            answer = _with_ended(cfg, "", answer, late)
    print(_dump(answer))
    return 0
