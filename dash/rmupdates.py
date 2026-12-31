"""Roadmap row update series, derived from data the fleet already keeps (no new duty for any agent):
  - the fleet-report history (every stored version of the manager's report): a row appearing, its state moving, its note / why / unblock task / eta / owner changing, it leaving;
  - the owner agent's agent-status history (the 30-minute `cct agent-status` lines, kept in the DB op log): the owner's status lines that are ABOUT the row.
A status line belongs to a row when its text names the row (a ref like #339 / R2.7, or enough of the row's words); and, when the row has its OWN owner (not the manager by default), every status line
that owner wrote while the row was open counts (agent + time window). Pure functions: the callers hand in the history. Times are epoch seconds."""
import re

TRACKED = ("note", "why", "task", "eta", "agent")
_LABEL = {"note": "note", "why": "blocked because", "task": "unblocks with", "eta": "eta", "agent": "owner"}
_STOP = {"with", "that", "this", "from", "into", "your", "have", "task", "item", "will", "when", "then", "than", "them", "they", "were", "been", "also", "just", "over", "only", "some", "more"}
_REF = re.compile(r"#\d+|\b[A-Za-z]\d+(?:\.\d+)+\b")
_WORD = re.compile(r"[a-z0-9][a-z0-9._-]{3,}")
TEXT_MAX = 200


def _clip(s, n=TEXT_MAX):
    s = re.sub(r"\s+", " ", str(s or "")).strip()
    return s if len(s) <= n else s[: n - 1].rstrip() + "…"


def about(item, text):
    """Does a status line talk about this roadmap row? A shared ref, or enough shared words (every word when the row has only one or two)."""
    t = (text or "").lower()
    refs = {r.lower() for r in _REF.findall(item or "")}
    if refs and any(r in t for r in refs):
        return True
    words = {w for w in _WORD.findall((item or "").lower()) if w not in _STOP}
    if not words:
        return False
    hit = sum(1 for w in words if w in t)
    return hit >= (len(words) if len(words) <= 2 else 2)


def row_events(reps):
    """{item: [events oldest first]} from consecutive report versions. reps = [(ts, roadmap rows)] oldest first. Event: {ts, kind, text}; kind = added|seen|state|detail|removed."""
    out, prev = {}, None
    for n, (ts, rows) in enumerate(reps):
        cur = {r["item"]: r for r in rows if isinstance(r, dict) and r.get("item")}
        for item, r in cur.items():
            ev = out.setdefault(item, [])
            p = None if prev is None else prev.get(item)
            if p is None:   # the first version we hold lists it ("listed": it may be older than our history) or it appeared / came back later
                first = prev is None
                ev.append({"ts": ts, "kind": "seen" if first else "added", "state": r.get("state"),
                           "text": f"{'listed' if first else 'added'} as {r.get('state') or 'queued'}" + (f": {_clip(r['note'], 120)}" if r.get("note") else "")})
                continue
            if p.get("state") != r.get("state"):
                ev.append({"ts": ts, "kind": "state", "text": f"{p.get('state')} → {r.get('state')}", "state": r.get("state")})
            for f in TRACKED:
                if (p.get(f) or "") != (r.get(f) or ""):
                    ev.append({"ts": ts, "kind": "detail", "text": f"{_LABEL[f]}: {_clip(r.get(f)) or '(cleared)'}"})
        if prev is not None:
            for item, p in prev.items():
                if item not in cur:
                    out.setdefault(item, []).append({"ts": ts, "kind": "removed", "text": "removed from the roadmap" + (" (done, pruned)" if p.get("state") == "done" else ""), "state": "gone"})
        prev = cur
    return out


def status_events(statuses, owner, item, start, end, explicit):
    """The owner's status lines inside [start, end] that belong to the row. statuses = [(ts, state, text)] oldest first (consecutive duplicates already folded)."""
    out = []
    for t, state, text in statuses or []:
        if t < start or (end is not None and t > end) or not (text or "").strip():
            continue
        if explicit or about(item, text):
            out.append({"ts": t, "kind": "status", "text": _clip(text), "state": state, "who": owner, "match": "window" if explicit and not about(item, text) else "text"})
    return out


def series(reps, statuses_by_agent, manager, now, events=None):
    """{item: {"owner", "updates": [newest first], "last": epoch|None}} for every row of the LATEST report version.
    statuses_by_agent = {agent name: [(ts, state, text)]}. The window of a row runs from when it was first seen to when it left or went done."""
    ev = row_events(reps) if events is None else events   # `events`: row_events(reps), when the caller holds it
    latest = {r["item"]: r for r in (reps[-1][1] if reps else []) if isinstance(r, dict) and r.get("item")}
    out = {}
    for item, r in latest.items():
        mine = ev.get(item, [])
        own = (r.get("agent") or "").strip()
        explicit = bool(own) and own != manager
        owner = own or manager or ""
        start = mine[0]["ts"] if mine else (r.get("since") or now)
        end = next((e["ts"] for e in reversed(mine) if e.get("state") == "done" or e["kind"] == "removed"), None) if r.get("state") == "done" else None
        sts = status_events(statuses_by_agent.get(owner), owner, item, start, end, explicit)
        allv = sorted(mine + sts, key=lambda e: e["ts"], reverse=True)
        out[item] = {"owner": owner, "explicit": explicit, "updates": allv[:60], "last": allv[0]["ts"] if allv else None}
    return out
