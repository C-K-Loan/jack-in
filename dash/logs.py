"""cct-dash log merger: reads every cct activity source directly and normalizes it into one event list.

Imports nothing from cct and writes nothing. Each event:
  ts (UTC iso), src, kind, actor, target, project, text, rc, extra
"""

import json
import os
import threading
import time

import busdb
from srv.config import MAP_DIR  # the shared session-dir resolver (#1311): the journal is a sibling of ids/ under it, as in cct/config.py

HOME = os.path.expanduser("~")
BUS = f"{HOME}/.claude/bus-messages.jsonl"
JDIR = f"{MAP_DIR}/journal"
IDJ = f"{JDIR}/identity.jsonl"
COMM = f"{JDIR}/comm.jsonl"
REAP = f"{HOME}/.claude/cct-monitor/reap.log"
OLD_MON = f"{HOME}/.claude/cct-monitor/monitor.log"
BUS_TAIL = 12 * 1024 * 1024
KEEP = 30000
UNKNOWN = "(not recorded)"
# the bus got a `status` field on sends at the earliest row measured 2026-10-04 (first delivered-unconfirmed row):
# a send row WITHOUT status after this is a confirmed delivery; before it, the confirmation state is unrecorded
STATUS_SINCE = "2026-07-31T05:08:11Z"
# from this instant cct stamps detached helpers as "unknown-agent" instead of the human, so the human's rows after it are genuinely the human
SENDER_FIXED_SINCE = "2026-10-06T06:00:00Z"


def delivery_of(d):
    """confirmed | unconfirmed | queued | unrecorded, for send/broadcast rows; None for every other kind."""
    if d.get("kind") not in ("send", "broadcast"):
        return None
    st = d.get("status", "")
    if st == "delivered-unconfirmed":
        return "unconfirmed"
    if st == "delivered-queued":
        return "queued"
    if st == "held-by-inbound-gate":
        return "held"  # #129: reached the target's harness, NOT Claude; never a delivery
    if st:
        return st
    return "confirmed" if d.get("ts", "") >= STATUS_SINCE else "unrecorded"


STATE_RING = None  # set by app.py: in-memory ring of live-state changes
_bus = {"off": 0, "size": 0, "ev": []}
_cache: dict = {}


def iso(epoch):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))


def _bus_event(d, *, database=False):
    event = {
        "ts": d.get("ts", ""), "src": "bus", "kind": d.get("kind", ""),
        "actor": d.get("from", ""), "target": d.get("to", ""),
        "project": d.get("project", ""), "text": str(d.get("text", ""))[:600],
        "rc": None, "delivery": delivery_of(d),
        "target_state": str(d.get("target_state") or ""),
        "confirm": str(d.get("confirm") or ""),
        "extra": d.get("status", "") or ("high" if d.get("priority") == "high" else ""),
    }
    if database:
        event["host"] = d["bus_host"]
        event["seq"] = d.get("bus_seq")
    return event


def _read_new_bus():
    try:
        size = os.path.getsize(BUS)
    except OSError:
        return
    if size < _bus["size"]:  # rotated or truncated: start over
        _bus.update(off=0, size=0, ev=[])
    with open(BUS, "rb") as fh:
        if _bus["off"] == 0:
            start = max(0, size - BUS_TAIL)
            fh.seek(start)
            if start:
                fh.readline()  # drop the partial first line
        else:
            fh.seek(_bus["off"])
        data = fh.read()
        _bus["off"] = fh.tell()
    _bus["size"] = size
    for line in data.splitlines():
        try:
            d = json.loads(line)
        except ValueError:
            continue
        _bus["ev"].append(_bus_event(d))
    if len(_bus["ev"]) > KEEP:
        del _bus["ev"][: len(_bus["ev"]) - KEEP]


def _jsonl(path):
    """Parsed rows of a small jsonl, cached by (size, mtime)."""
    try:
        st = os.stat(path)
    except OSError:
        return []
    key = (st.st_size, int(st.st_mtime))
    hit = _cache.get(path)
    if hit and hit[0] == key:
        return hit[1]
    rows = []
    with open(path) as fh:
        for line in fh:
            try:
                rows.append(json.loads(line))
            except ValueError:
                pass
    _cache[path] = (key, rows)
    return rows


def _journal_events():
    rows = _jsonl(IDJ)
    by_uuid = {}
    for d in rows:
        pi = d.get("post_image") or {}
        if pi.get("cct_uuid"):
            by_uuid[pi["cct_uuid"]] = pi.get("name", "")
    ev = []
    undated = 0
    spawn_total = spawn_with_actor = 0
    for d in rows:
        op = d.get("op")
        pi = d.get("post_image") or {}
        if op in ("spawn", "adopt"):
            spawn_total += op == "spawn"  # an adopted conversation was started outside cct
            # who spawned it; a fork made before forks recorded that: the agent it was forked from
            made_by = pi.get("spawned_by") or pi.get("parent_cct_uuid") or ""
            parent = by_uuid.get(made_by, "") if made_by else ""
            if parent and op == "spawn":
                spawn_with_actor += 1
            ev.append(
                {
                    "ts": iso(pi["started_at"]) if pi.get("started_at") else "",
                    "src": "identity-journal",
                    "kind": "branch" if op == "spawn" and pi.get("is_branch") else op,
                    "actor": parent or UNKNOWN,
                    "target": pi.get("name", ""),
                    "project": pi.get("project", ""),
                    "text": f"engine={pi.get('engine','')} fleet={pi.get('fleet') or '-'}"
                    f" account={pi.get('account') or 'a'} cwd={pi.get('cwd','')}"
                    + (f" parent={parent}" if parent else ""),
                    "rc": None,
                    "extra": pi.get("fleet", ""),
                }
            )
        elif op == "rename":
            ev.append(
                {
                    "ts": iso(pi["renamed_at"]) if pi.get("renamed_at") else "",
                    "src": "identity-journal",
                    "kind": "rename",
                    "actor": UNKNOWN,
                    "target": d.get("new_name", ""),
                    "project": pi.get("project", ""),
                    "text": f"{d.get('old_name','')} -> {d.get('new_name','')}",
                    "rc": None,
                    "extra": "",
                }
            )
        elif op == "repoint":
            undated += 1
    return ev, {"spawn_total": spawn_total, "spawn_with_actor": spawn_with_actor, "repoint_undated": undated}


def _comm_events():
    ev = []
    for d in _jsonl(COMM):
        if d.get("kind") != "inbound-blocked":
            continue
        ev.append(
            {
                "ts": d.get("ts", ""),
                "src": "comm-journal",
                "kind": "send-blocked",
                "actor": d.get("from", ""),
                "target": d.get("to", ""),
                "project": "",
                "text": f"{d.get('reason','')}: {d.get('text_head','')}",
                "rc": d.get("rc"),
                "extra": d.get("reason", ""),
            }
        )
    return ev


def _stat(path):
    try:
        st = os.stat(path)
        return {"path": path, "mb": round(st.st_size / 1e6, 2), "mtime": iso(st.st_mtime)}
    except OSError:
        return {"path": path, "mb": None, "mtime": None}


def _signature(limit):
    ring = list(STATE_RING or [])[-1:]
    cfg = busdb.reportdb.config("bus")   # DB mode: the replica / primary (+ WAL) changing is what changes the rows
    return (limit, _sig(BUS), _sig(IDJ), _sig(COMM), len(STATE_RING or []), ring[0].get("ts") if ring else None,
            (_sig(cfg[0]), _sig(cfg[0] + "-wal")) if cfg else None)


_bg = {"running": False}
_bg_lock = threading.Lock()


def _kick(limit):
    """Rebuild the snapshot in a background thread (at most one at a time); never raises, never blocks the caller."""
    with _bg_lock:
        if _bg["running"]:
            return
        _bg["running"] = True

    def run():
        try:
            snapshot(limit)
        except Exception as e:   # a failed build keeps serving the last good snapshot
            print("logs snapshot build failed:", repr(e), flush=True)
        finally:
            _bg["running"] = False
    threading.Thread(target=run, daemon=True, name="logs-snapshot").start()


def _building():
    z = {"confirmed": 0, "queued": 0, "unconfirmed": 0, "held": 0, "unrecorded": 0}
    return {"generated": int(time.time()), "total": 0, "kinds": {}, "delivery_all_loaded": dict(z), "delivery_last_24h": dict(z), "sources": [], "gaps": [], "events": [], "building": True}


def snapshot_nowait(limit=3000):
    """For the HTTP route: NEVER builds inline (the cold build took 48 s on a busy host-a while the dash was still starting). A fresh memo is returned as is; a stale or
    changed one is returned at once (stale-while-revalidate) and rebuilt in the background; with nothing built yet a `building: true` placeholder comes back and the page retries."""
    hit = _snap.get("v")
    if hit and hit[0] == _signature(limit) and time.time() - hit[1] < SNAP_TTL_S:
        return hit[2]
    _kick(limit)
    return hit[2] if hit else _building()


def snapshot(limit=3000):
    now = time.time()
    sig = _signature(limit)
    hit = _snap.get("v")
    if hit and hit[0] == sig and now - hit[1] < SNAP_TTL_S:
        return hit[2]   # M19: /api/logs took 1.4 s on a busy host: it rebuilt 30000 events + the whole summary on every request
    res = _snapshot(limit)
    _snap["v"] = (sig, now, res)
    return res


def _sig(path):
    try:
        st = os.stat(path)
        return st.st_ino, st.st_size, st.st_mtime_ns
    except OSError:
        return None


SNAP_TTL_S = 30.0   # real changes invalidate through the source signature; the TTL only ages the 24 h delivery counts
_snap: dict = {}
_evc: dict = {}   # (bus host, seq) -> normalized event: a database row never changes, so each is converted once and only NEW rows cost anything


def _db_events(database):
    out, keep = [], {}
    for d in database:
        k = (d.get("bus_host"), d.get("bus_seq"))
        e = _evc.get(k) if k[1] is not None else None
        if e is None:
            e = _bus_event(d, database=True)
        if k[1] is not None:
            keep[k] = e
        out.append(e)
    _evc.clear()
    _evc.update(keep)
    return out


def _snapshot(limit):
    database = busdb.rows(BUS, KEEP)
    if database is None:
        _read_new_bus()
        bus_events = _bus["ev"]
    else:
        bus_events = _db_events(database)
    jev, jmeta = _journal_events()
    cev = _comm_events()
    sev = [
        {"ts": r["ts"], "src": "dash-state (memory)", "kind": "state", "actor": "cct-dash", "target": r["name"],
         "project": "", "text": f"{r['old']} -> {r['new']}" + (f": {r['text'][:200]}" if r["text"] else ""), "rc": None, "extra": ""}
        for r in list(STATE_RING or [])
    ]
    everything = bus_events + jev + cev + sev
    dated = [e for e in everything if e["ts"]]
    dated.sort(key=lambda e: e["ts"], reverse=True)
    kinds: dict = {}
    dcount = {"confirmed": 0, "queued": 0, "unconfirmed": 0, "held": 0, "unrecorded": 0}
    d24 = dict.fromkeys(dcount, 0)
    cut24 = iso(time.time() - 86400)
    for e in dated:
        dv = e.get("delivery")
        e["kkey"] = e["kind"] if dv in (None, "confirmed") else f"{e['kind']} ({dv})"
        kinds[e["kkey"]] = kinds.get(e["kkey"], 0) + 1
        if dv in dcount:
            dcount[dv] += 1
            if e["ts"] >= cut24:
                d24[dv] += 1
    srcs = [
        {**_stat(BUS), "name": "message bus", "covers": "send, dm, broadcast, kill, restart, reap (rename: old only)",
         "note": f"loaded the last {BUS_TAIL // 1_000_000} MB; never rotated"},
        {**_stat(IDJ), "name": "identity journal", "covers": "spawn, adopt, branch, rename (time from the record, no actor)",
         "note": f"{jmeta['repoint_undated']} repoint rows have no timestamp and are not shown"},
        {**_stat(COMM), "name": "comm journal", "covers": "sends that were BLOCKED (rc 2/3/6), with reason",
         "note": "successful sends are not here"},
        {**_stat(REAP), "name": "reaper log", "covers": "reaper sweep text and 'REAPED x' lines",
         "note": "no timestamps, so not merged; bus 'reap' rows cover reaps through 2026-09-28"},
        {**_stat(OLD_MON), "name": "old monitor log", "covers": "monitor board snapshots", "note": "stale since 2026-07-11, not merged"},
    ]
    sp = jmeta["spawn_total"]
    gaps = [
        f"WHO SPAWNED WHOM: only branches record a parent. {sp - jmeta['spawn_with_actor']} of {sp} spawn events have no recorded spawner (shown as '{UNKNOWN}').",
        "SEND EXIT CODE: sends are on the bus with no exit code; only blocked sends (comm journal) carry rc.",
        f"DELIVERY STATUS: cct writes a bus row for UNCONFIRMED and QUEUED sends too, identical in from/to/ts/text to a confirmed one except for the status field. Last 24 h: {d24['confirmed']} confirmed, {d24['unconfirmed']} unconfirmed, {d24['queued']} queued, {d24['held']} held by the target's inbound gate (#129: the line reached a bypass-permissions session's harness, not Claude; never counted as delivered). Rows before 2026-07-31 have no status field and cannot be classified (shown as 'unrecorded'). Only 'confirmed' is counted as delivered anywhere in this tab. Since prod b49b930 (2026-10-06 06:00Z) send rows also carry target_state (the classifier verdict when typed) and confirm (what the confirmation step saw), shown under the delivery badge; older rows leave them blank. From that instant rows from the human are genuine (detached helpers are stamped unknown-agent), older ones are ambiguous.",
        "NOT LOGGED AT ALL: switch, heartbeat set/stop, cct up (only its resulting spawns appear), and the act of branching beyond the child's spawn row.",
        "ACTOR on kill and restart is always 'cct', never the calling agent or human (dashboard kills look the same as CLI kills).",
        f"{jmeta['repoint_undated']} identity 'repoint' events (resume/switch/fork re-pointing a conversation) carry no timestamp or actor, so they cannot be placed on the timeline.",
        f"RETENTION: nothing is rotated or capped. The bus is {_stat(BUS)['mb']} MB and growing; there is no per-session log.",
    ]
    return {
        **({"bus_db": dict(busdb.READ_STATE)} if database is not None else {}),
        "generated": int(time.time()),
        "total": len(dated),
        "kinds": kinds,
        "delivery_all_loaded": dcount,
        "delivery_last_24h": d24,
        "sources": srcs,
        "gaps": gaps,
        "events": dated[:limit],
    }
