"""srv.declared: what each agent declares about itself (status files, the per-repo registry, summaries, the reason convention), dash refactor slice S6a.

Moved verbatim out of app.py, which re-exports every name (so `app.X` patches reach them through the facade).
"""

import glob
import json
import os
import re
import time

import statusdb

from srv.common import _json, parse_ts
from srv.config import HOME, resolve_status_dirs


# ---------------------------------------------------------------------------
# DECLARED STATE ("Agent state" / "Working on"): what the agent itself says, from
# <status dir>/<id>.json (srv.config.resolve_status_dirs) {session_name, identifier, state, reason, updated_at[, task, waiting_on]}.
# Pure functions below; read-only. Fallback for "Working on": the per-repo registry's working_on (old role text).
# ---------------------------------------------------------------------------
STATUS_DIRS = resolve_status_dirs()
STATUS_DIR = STATUS_DIRS[0]  # where cct writes
SUMM_DIR = os.environ.get(
    "CCT_DASH_SUMMARIES_DIR", f"{HOME}/.claude/agent-summaries"
)  # written by the Mac-side summarizer loop
SUMM_CFG = os.environ.get(
    "CCT_DASH_SUMMARIZER_CONFIG", f"{HOME}/.claude/summarizer-config.json"
)  # written by this dashboard, polled by that loop
SUMM_STALE_S = (
    15 * 60
)  # a summary older than its session's transcript by more than this is shown as nothing
SUMM_INTERVALS = (60, 120, 300)
_ROSTERS = os.environ.get("CCT_DASH_ROSTERS_DIR", f"{HOME}/Agent")  # its folders hold the per-repo registries
REG_GLOB = f"{_ROSTERS}/*/agents.json"
REG_GLOB_NEW = f"{_ROSTERS}/*/cct-agents.json"
DECL_KNOWN = (
    "working",
    "waiting",
    "blocked",
    "idle",
    "done",
)  # anything else is shown as plain grey text
WAIT_ON = ("human", "agent", "machine", "other")
GREY_AFTER_S = 2 * 3600  # a claim older than this is shown grey
STRIKE_AFTER_S = 24 * 3600  # older than this is struck through: a stale claim is worse than none
DISAGREE_S = 30 * 60
FRESH_S = (
    30 * 60
)  # a WORKING claim must be re-stamped at least this often (CCT-AGENT-PROMPT.md); older = overdue
_DC: dict = {"st": (0.0, []), "reg": (0.0, {})}
# INTERIM (remove once prod `cct agent-status` writes the `on` field; cct-dev will say which sha): prod still takes
# `<state> [reason]`, so the convention's `--on human|agent|machine|other` ends up inside the reason string.
_ON_IN_REASON = re.compile(r"(?<![\w-])--on[ \t]+(human|agent|machine|other)\b", re.I)


_STAMP_TICK_NS = 50_000_000  # a directory changed within this long ago is not recorded as "clean": two writes can land in one timestamp tick


def status_stamp():
    """Change stamp of where a status write lands: the mtime_ns of the marker directory (store on) and of each of STATUS_DIRS (the status json). None = a write landed within the last 50 ms, so this stamp
    cannot yet prove 'nothing changed' (the next read must re-read). WO-1: a status write now reaches the page in well under a second instead of waiting out two time-based caches (5 s + 1.5 s)."""
    ns = []
    try:
        d = statusdb.marker_dir()
    except Exception:
        d = None
    for p in (d, *STATUS_DIRS):
        try:
            ns.append(os.stat(p).st_mtime_ns if p else 0)
        except OSError:
            ns.append(0)
    return None if time.time_ns() - max(ns) < _STAMP_TICK_NS else tuple(ns)


def _record_time(path, d):
    """When a status record was written, epoch seconds: its own `updated_at` (ISO) or `set_at` (ms, the older writer), else the file's mtime."""
    t = parse_ts(d.get("updated_at"))
    if t is not None:
        return t
    if isinstance(d.get("set_at"), (int, float)):
        return d["set_at"] / 1000
    try:
        return os.path.getmtime(path)
    except OSError:  # gone since it was read
        return 0.0


def _newest_per_agent(found):
    """`found` = [(dir number, path, record)]. An agent with a record in two directories keeps the NEWER one, whichever directory
    holds it. Same agent: same identifier, or same session_name where one of the two has no identifier. Records of one directory
    are never merged."""
    if len({n for n, _, _ in found}) < 2:
        return [d for _, _, d in found]
    by_ident, by_name, kept = {}, {}, []
    for i in sorted(range(len(found)), key=lambda i: -_record_time(found[i][1], found[i][2])):
        n, _, d = found[i]
        ident, name = str(d.get("identifier") or ""), str(d.get("session_name") or "")
        newer = by_name.get(name, []) if name else []
        if ident:
            newer = [m for m, has_ident in newer if not has_ident] + by_ident.get(ident, [])
        else:
            newer = [m for m, _ in newer]
        if any(m != n for m in newer):
            continue
        kept.append(i)
        if ident:
            by_ident.setdefault(ident, []).append(n)
        if name:
            by_name.setdefault(name, []).append((n, bool(ident)))
    return [found[i][2] for i in sorted(kept)]


def load_status_files():
    stamp = status_stamp()   # taken BEFORE the read: a write that lands during it moves the stamp and is seen on the next call
    t, v = _DC["st"]
    if time.time() - t < 5 and stamp is not None and stamp == _DC.get("st_stamp"):
        return v
    _DC["st_stamp"] = stamp
    database = statusdb.rows()
    if database is not None:
        mine = statusdb.local_hosts()   # once, not once per host (each call read the profile)
        out = [r for host, recs in database.items() if host in mine for r in recs]
        _DC["st"] = (time.time(), out)
        return out
    found = []
    for n, base in enumerate(STATUS_DIRS):
        for p in glob.glob(f"{base}/*.json"):
            d = _json(p)
            if isinstance(d, dict):
                found.append((n, p, d))
    out = _newest_per_agent(found)
    _DC["st"] = (time.time(), out)
    return out


def load_registry():
    """{'name': {name: (working_on, updated_at)}, 'sid': {session_id: (working_on, updated_at)}} from every per-repo registry."""
    t, v = _DC["reg"]
    if v and time.time() - t < 60:
        return v
    by_name, by_sid = {}, {}
    for p in sorted({*glob.glob(REG_GLOB), *glob.glob(REG_GLOB_NEW)}):
        d = _json(p)
        agents = d.get("agents") if isinstance(d, dict) else None
        for e in agents.values() if isinstance(agents, dict) else []:
            w = e.get("working_on") if isinstance(e, dict) else None
            if not w:
                continue
            item = (str(w), str(e.get("updated_at") or ""))
            n, sid = e.get("name"), e.get("session_id")
            if n and (n not in by_name or item[1] > by_name[n][1]):
                by_name[n] = item
            if sid and (sid not in by_sid or item[1] > by_sid[sid][1]):
                by_sid[sid] = item
    _DC["reg"] = (time.time(), {"name": by_name, "sid": by_sid})
    return _DC["reg"][1]


def status_index(statuses):
    """{"ident": {identifier: [(pos, d)]}, "sname": {session_name: [(pos, d)]}} over one status list, so declared_for does a dict lookup
    per row instead of two scans of every status file (the /api/state build was rows x statuses: ~1600 scans, half its cost)."""
    ident, sname = {}, {}
    for pos, d in enumerate(statuses):
        for key, tab in (("identifier", ident), ("session_name", sname)):
            v = d.get(key)
            if isinstance(v, (str, int, float)) and not isinstance(v, bool):
                tab.setdefault(v, []).append((pos, d))
    return {"ident": ident, "sname": sname}


def _declared_hits(name, mapping_uuid, statuses, sidx):
    """The status files that declare for this row, in file order (the linear scan's answer, from the index when there is one)."""
    if sidx is None or not isinstance(name, (str, int, float)) or isinstance(name, bool):
        hits = [d for d in statuses if mapping_uuid and d.get("identifier") == mapping_uuid]
        if not hits:
            hits = [d for d in statuses if d.get("session_name") == name or d.get("identifier") == name]
        return hits
    if mapping_uuid:
        hits = [d for _, d in sidx["ident"].get(mapping_uuid, ())]
        if hits:
            return hits
    both = {pos: d for pos, d in (*sidx["sname"].get(name, ()), *sidx["ident"].get(name, ()))}
    return [both[pos] for pos in sorted(both)]


def _hidx(cache, host, rst):
    """status_index of one remote host's status list, built once per pass (cache = the pass's dict)."""
    if host not in cache:
        cache[host] = status_index(rst.get(host) or [])
    return cache[host]


def declared_for(name, mapping_uuid, statuses, registry, sidx=None):
    """Match a row to what the agent declared. Status file: identifier == mapping uuid, else session_name == name
    (newest wins). No status file: the registry's working_on (stale role text). Else None. `sidx` = status_index(statuses), optional."""
    hits = _declared_hits(name, mapping_uuid, statuses, sidx)
    if hits:
        d = max(hits, key=lambda x: str(x.get("updated_at") or ""))
        reason, waiting_on = (
            str(d.get("reason") or ""),
            str(d.get("waiting_on") or d.get("on") or ""),
        )
        if (
            not waiting_on
        ):  # INTERIM: recover `--on <x>` from the reason and keep it out of the displayed text
            m = _ON_IN_REASON.search(reason)
            if m:
                waiting_on = m.group(1).lower()
                reason = re.sub(r"\s{2,}", " ", (reason[: m.start()] + reason[m.end() :])).strip(
                    " \t-:,;"
                )
        return {
            "src": "status-file",
            "state": str(d.get("state") or ""),
            "reason": reason,
            "task": str(d.get("task") or ""),
            "waiting_on": waiting_on,
            "updated_at": str(d.get("updated_at") or ""),
        }
    reg = registry or {"name": {}, "sid": {}}
    r = reg["sid"].get(mapping_uuid) if mapping_uuid else None
    r = r or reg["name"].get(name)
    if r:
        return {
            "src": "registry",
            "state": "",
            "reason": "",
            "task": "",
            "waiting_on": "",
            "updated_at": r[1],
            "working_on": r[0],
        }
    return None


def load_summaries():
    """{identifier: record} from ~/.claude/agent-summaries/*.json (an interim store; cctd will replace it). Bad files are skipped."""
    out = {}
    for p in glob.glob(f"{SUMM_DIR}/*.json"):
        d = _json(p)
        if isinstance(d, dict) and str(d.get("summary") or "").strip():
            out[os.path.basename(p)[:-5]] = d
    return out


def summary_for(row, summaries, now):
    """The inferred one-phrase summary for a row, or None. Matched like the agent-status files (identifier == mapping uuid,
    else the session name). Blank when absent, empty, or STALE: older than the session's transcript by more than 15 min,
    because showing nothing beats showing a phrase about what the agent did long ago. With no transcript time to compare
    (dormant, or an engine without one) there is nothing newer to contradict it, so it is shown."""
    rec = (row.get("mapping_uuid") and summaries.get(row["mapping_uuid"])) or summaries.get(
        row.get("name")
    )
    if not rec:
        return None
    text = str(rec.get("summary") or "").strip()
    ts = parse_ts(rec.get("updated_at"))
    if not text or ts is None:
        return None
    txm = row.get("tx_mtime")
    if txm and txm - ts > SUMM_STALE_S:
        return None
    return {
        "summary": text,
        "source": str(rec.get("source") or "inferred"),
        "model": str(rec.get("model") or ""),
        "age_s": max(0.0, now - ts),
        "updated_at": rec.get("updated_at"),
    }


def summarizer_state(now):
    cfg = _json(SUMM_CFG) if os.path.isfile(SUMM_CFG) else None
    cfg = cfg if isinstance(cfg, dict) else {}
    newest = None
    for p in glob.glob(f"{SUMM_DIR}/*.json"):
        try:
            m = os.stat(p).st_mtime
        except OSError:
            continue
        newest = m if newest is None or m > newest else newest
    iv = cfg.get("interval_seconds")
    return {
        "enabled": cfg.get("enabled") is True,
        "interval_seconds": iv if iv in SUMM_INTERVALS else 120,
        "config_exists": os.path.isfile(SUMM_CFG),
        "newest_summary_age_s": None if newest is None else max(0, int(now - newest)),
    }


def set_summarizer(enabled, interval):
    """Validate and write ~/.claude/summarizer-config.json atomically, keeping any other keys the file has."""
    if (
        not isinstance(enabled, bool)
        or isinstance(interval, bool)
        or interval not in SUMM_INTERVALS
    ):
        return 400, {
            "ok": False,
            "error": f"enabled must be true/false and interval_seconds one of {list(SUMM_INTERVALS)}",
        }
    cur = _json(SUMM_CFG) if os.path.isfile(SUMM_CFG) else None
    cur = dict(cur) if isinstance(cur, dict) else {}
    cur.update(enabled=enabled, interval_seconds=interval)
    os.makedirs(os.path.dirname(SUMM_CFG) or ".", mode=0o700, exist_ok=True)
    tmp = f"{SUMM_CFG}.{os.getpid()}.tmp"
    with open(tmp, "w") as fh:
        json.dump(cur, fh, indent=1)
    os.replace(tmp, SUMM_CFG)
    return 200, {"ok": True, "enabled": enabled, "interval_seconds": interval}


_KIND_RE = re.compile(r"^\s*(HARD|SOFT)\s*:\s*", re.I)
_Q_RE = re.compile(r"^\s*Q\s*:\s*(.+)$", re.I | re.S)
_REVIEW_RE = re.compile(r"^\s*REVIEW\s*:\s*(.+)$", re.I | re.S)
_FILE_RE = re.compile(r"(?:^|\s)file:(/\S+)")
_CONT_RE = re.compile(r"^\s*continuing\s*:\s*(.+)$", re.I | re.S)


def parse_reason(reason):
    """INTERIM text convention inside an agent-status reason (until agent-status v2 has real fields):
    `HARD: <blocker>` | `SOFT: <blocker> | continuing: <work>` | any number of `| Q: <question>` segments.
    Returns {kind: ''|hard|soft, blocker, continuing, qs: [str], plain}: `plain` is the reason with the Q segments removed."""
    segs = [x.strip() for x in str(reason or "").split("|")]
    kind, qs, cont, rest, reviews = "", [], "", [], []
    for i, seg in enumerate(segs):  # noqa: B007  (moved verbatim: AST-equal move; `i` was already unused)
        if not seg:
            continue
        mr = _REVIEW_RE.match(seg)
        if mr:  # `| REVIEW: <what to look at> file:/abs/a.md file:/abs/b.png`: non-blocking, files are local absolute paths (never URLs)
            body = mr.group(1)
            files = [f[:500] for f in _FILE_RE.findall(" " + body)][:8]
            txt = _FILE_RE.sub(" ", " " + body).strip()
            if txt and not any(r["text"] == txt and r["files"] == files for r in reviews):
                reviews.append({"text": txt[:1000], "files": files})
            continue
        mq = _Q_RE.match(seg)
        if mq:
            q = mq.group(1).strip()
            if q and q not in qs:
                qs.append(q[:1000])
            continue
        mc = _CONT_RE.match(seg)
        if mc and not cont:
            cont = mc.group(1).strip()
            continue
        mk = _KIND_RE.match(seg) if not rest and not kind else None
        if mk:
            kind = mk.group(1).lower()
            seg = seg[mk.end() :]  # noqa: PLW2901  (moved verbatim: AST-equal move)
        rest.append(seg)
    return {
        "kind": kind,
        "blocker": " | ".join(rest),
        "continuing": cont,
        "qs": qs,
        "reviews": reviews,
        "plain": " | ".join(rest + ([f"continuing: {cont}"] if cont else [])),
    }


def declared_view(d, now):
    """Derived display facts: text (task beats reason), badge, age, staleness class, needs_human. None -> None."""
    if not d:
        return None
    ts = parse_ts(d["updated_at"])
    age = None if ts is None else max(0.0, now - ts)
    if d["src"] == "registry":
        return {
            **d,
            "text": d["working_on"],
            "badge": "",
            "age_s": age,
            "stale": "registry",
            "needs_human": False,
            "updated_ts": ts,
        }
    st = d["state"].strip().lower()
    stale = (
        "fresh"
        if age is None or age <= GREY_AFTER_S
        else ("old" if age <= STRIKE_AFTER_S else "stale")
    )
    on = d["waiting_on"].strip().lower()
    pr = parse_reason(d["reason"])
    return {
        **d,
        "parsed": pr,
        "text": d["task"] or pr["plain"],
        "badge": st if st in DECL_KNOWN else "",
        "raw_state": d["state"],
        "waiting_on": on if on in WAIT_ON else d["waiting_on"],
        "age_s": age,
        "stale": stale,
        "overdue": st == "working" and age is not None and age > FRESH_S,
        "needs_human": st == "blocked" and on == "human" and pr["kind"] != "soft",
        "updated_ts": ts,
    }


def disagreement(obs_state, pane_idle_s, dv):
    """Marker for observed-vs-declared mismatch (no judgement about which is right), else None.
    A: observed working, declared idle for over 30 min.  B: declared working (not a stale claim), pane idle over 30 min."""
    if not dv or dv.get("src") != "status-file" or dv.get("age_s") is None:
        return None
    if obs_state == "working" and dv["badge"] == "idle" and dv["age_s"] > DISAGREE_S:
        return {"observed": "working", "declared": f"idle for {int(dv['age_s'] // 60)} min"}
    if (
        dv["badge"] == "working"
        and dv["stale"] != "stale"
        and obs_state == "idle"
        and pane_idle_s is not None
        and pane_idle_s > DISAGREE_S
    ):
        return {"observed": f"idle, pane quiet {int(pane_idle_s // 60)} min", "declared": "working"}
    return None
