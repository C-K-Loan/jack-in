"""srv.journal: the roadmap journal, report snapshots and the history view, dash refactor slice S4.

Moved verbatim out of app.py, which re-exports every name.
"""

import hashlib
import json
import os
import threading
import time

import errlog as dasherr
import reportdb
from srv.common import FLEET_NAME_RE, _json, _txt, keep_rows, rotate_keep
from srv.config import HOME
from srv.reports import clean_report, db_doc


# ---------------------------------------------------------------------------
# ROADMAP HISTORY (derived): every report refresh is diffed against the last one seen for that fleet and the TRANSITIONS are appended
# to ~/.cct/fleet-reports-journal/<fleet>.jsonl: item appeared, state changed, item vanished (dropped if it was never done, pruned if it was done: the
# managers' 48 h pruning), cooking changed. Managers get no new duties. Appends are single O_APPEND writes; a journal past its cap is rewritten (tmp+rename).
# ---------------------------------------------------------------------------
JOURNAL_DIR = os.environ.get("CCT_DASH_JOURNAL", f"{HOME}/.cct/fleet-reports-journal")
JOURNAL_MAX_LINES, JOURNAL_KEEP_LINES = 2000, 1200
_JLOCK = threading.Lock()
_JSEEN: dict = {}  # fleet -> report ts last journaled (skip identical refreshes without touching disk)


def journal_diff(prev, cur, ts):
    """Events for the change prev -> cur (snapshots {"cooking", "items": {item: state}}; prev None = first sight, seeded). Pure."""
    ev = []
    if prev is None:
        ev += [
            {"ts": ts, "k": "appeared", "item": i, "state": st, "seed": True}
            for i, st in cur["items"].items()
        ]
        if cur["cooking"]:
            ev.append({"ts": ts, "k": "cooking", "to": cur["cooking"], "seed": True})
        return ev
    for i, st in cur["items"].items():
        if i not in prev["items"]:
            ev.append({"ts": ts, "k": "appeared", "item": i, "state": st})
        elif prev["items"][i] != st:
            ev.append({"ts": ts, "k": "state", "item": i, "from": prev["items"][i], "to": st})
    for i, st in prev["items"].items():
        if i not in cur["items"]:
            ev.append(
                {"ts": ts, "k": "pruned" if st == "done" else "dropped", "item": i, "last": st}
            )  # vanished while done = normal pruning; otherwise it was DROPPED
    if cur["cooking"] != prev["cooking"] and cur["cooking"]:
        ev.append({"ts": ts, "k": "cooking", "from": prev["cooking"], "to": cur["cooking"]})
    return ev


def _snap(rep):
    items = {}
    for x in rep.get("roadmap") or []:
        items.setdefault(x["item"], x["state"])
    return {"cooking": rep.get("cooking") or "", "items": items}


def _jappend(path, events):
    data = "".join(json.dumps(e, separators=(",", ":")) + "\n" for e in events).encode()
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        pos = 0
        while (
            pos < len(data)
        ):  # one write per whole-line chunk <= 3500 bytes (a concurrent reader never sees half a line)
            end = min(pos + 3500, len(data))
            if end < len(data):
                end = data.rfind(b"\n", pos, end) + 1 or data.index(b"\n", end) + 1
            os.write(fd, data[pos:end])
            pos = end
    finally:
        os.close(fd)


_JDKEY: dict = {}  # fleet -> (history length, last seq) the _JD entry was derived from


_EVENTS: dict = {}  # fleet -> (the history rows they were derived from, the events)


_VERSIONS: dict = {}  # (fleet, stored body) -> its cleaned report. A stored version never changes and the history grows forever: parse each one ONCE, not on every new version or minute


def clean_version(fleet, body):
    """clean_report of one stored history body (None when it is no report). The result is shared: read it, never change it."""
    key = (fleet, body)
    if key not in _VERSIONS:
        doc = db_doc(body, need_fleet=False)
        _VERSIONS[key] = clean_report(doc, fleet, doc.get("host", "")) if doc else None
    return _VERSIONS[key]


def journal_load(fleet, database_rows=None):
    database_rows = reportdb.rows(fleet) if database_rows is None else database_rows
    if database_rows is not None:
        hit = _EVENTS.get(fleet)
        if hit and hit[0] is database_rows:
            return list(hit[1])
        out, previous = [], None
        for body, seq in database_rows:
            rep = clean_version(fleet, body)
            if rep:
                current = _snap(rep)
                out.extend(
                    {**event, "seq": seq} for event in journal_diff(previous, current, rep["ts"])
                )
                previous = current
        _EVENTS[fleet] = (database_rows, out)
        return list(out)
    out = []
    try:
        with open(f"{JOURNAL_DIR}/{fleet}.jsonl", "rb") as fh:
            for ln in fh:
                try:
                    e = json.loads(ln)
                except ValueError:
                    continue
                if isinstance(e, dict) and e.get("k") in (
                    "appeared",
                    "state",
                    "dropped",
                    "pruned",
                    "cooking",
                ):
                    out.append(e)
    except OSError:
        # silence is right: a journal that cannot be read yields what was read so far
        pass
    return out


def journal_update(reports):
    """Diff each fleet's current report against the last snapshot (rebuilt from the journal after a restart) and append the transitions. Never raises."""
    if reportdb.config() is not None:
        for fleet, rep in (reports or {}).items():  # noqa: B007 moved verbatim; rep unused in the database branch
            hist = reportdb.rows(fleet) or []
            key = (
                len(hist),
                hist[-1][1] if hist else None,
            )  # the history only ever grows: same length + last seq = nothing to re-derive
            if _JDKEY.get(fleet) == key and fleet in _JD:
                continue  # M19: every state recompute re-parsed EVERY stored version of EVERY fleet's report (~5000 clean_report calls, 1-2 s on host-a)
            lanes = {}
            for body, _seq in hist:
                old = clean_version(fleet, body)
                if old is None:
                    continue  # a body journal_load skips too (not v1, no valid fleet)
                lanes = {
                    lane["lane"]: lanes[lane["lane"]]
                    if lane["lane"] in lanes and lanes[lane["lane"]]["doing"] == lane["doing"]
                    else {"doing": lane["doing"], "since": lane.get("since") or old["ts"]}
                    for lane in old["lanes"]
                }
            _JD[fleet] = {"items": _item_since(journal_load(fleet, hist)), "lanes": lanes}
            _JDKEY[fleet] = key
        return  # journal_load derives every transition from replicated history
    for fleet, rep in (reports or {}).items():
        try:
            if (
                not FLEET_NAME_RE.fullmatch(fleet)
                or rep.get("ts") is None
                or _JSEEN.get(fleet) == rep["ts"]
            ):
                continue
            with _JLOCK:
                os.makedirs(JOURNAL_DIR, mode=0o700, exist_ok=True)
                path = f"{JOURNAL_DIR}/{fleet}.jsonl"
                prev = _journal_state(journal_load(fleet)) if os.path.exists(path) else None
                ev = journal_diff(prev, _snap(rep), rep["ts"])
                if ev:
                    _jappend(path, ev)
                    _jrotate(path)
                _JD[fleet] = {
                    "items": _item_since(journal_load(fleet)),
                    "lanes": _lanes_since(fleet, rep),
                }
                snapshot_update(fleet, rep)
                _JSEEN[fleet] = rep["ts"]
        except Exception:
            continue


SNAP_DIR = os.environ.get(
    "CCT_DASH_SNAPSHOTS", f"{HOME}/.cct/history/dash-fleet-reports"
)  # append-only, local only, outlives the fleet (never inside the fleet's own dirs)
SNAP_MAX_BYTES = (
    16 * 1024 * 1024
)  # one rotation to .1 past this; effectively forever (a snapshot is ~1-4 KB and is written only when CONTENT changes)
SNAP_ON = False  # set by main() at server start
_SNAPH: dict = {}  # fleet -> hash of the last stored snapshot


def _snap_body(rep):
    """The manager-written content only (no derived/dash fields, no ts): what 'the report changed' means."""
    return {
        "manager": rep.get("manager") or "",
        "host": rep.get("host") or "",
        "cooking": rep.get("cooking") or "",
        "roadmap": rep.get("roadmap") or [],
        "lanes": rep.get("lanes") or [],
        "needs_human": rep.get("needs_human") or [],
    }


def snapshot_load(fleet, limit=None):
    out = []
    try:
        with open(f"{SNAP_DIR}/{fleet}.jsonl", "rb") as fh:
            for ln in fh:
                try:
                    e = json.loads(ln)
                except ValueError:
                    continue
                if isinstance(e, dict) and isinstance(e.get("report"), dict):
                    out.append(e)
    except OSError:
        # silence is right: a journal that cannot be read yields what was read so far
        pass
    return out[-limit:] if limit else out


def snapshot_update(fleet, rep):
    """Append one snapshot row when the report's CONTENT differs from the last stored one. Never raises."""
    if not SNAP_ON:  # opt-in: only the running server writes; importing the module (tests, tools) never touches the real history store
        return
    try:
        body = _snap_body(rep)
        h = hashlib.sha1(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest()[:16]
        if fleet not in _SNAPH:
            last = snapshot_load(fleet, 1)
            _SNAPH[fleet] = last[-1].get("h") if last else None
        if _SNAPH[fleet] == h:
            return
        os.makedirs(SNAP_DIR, mode=0o700, exist_ok=True)
        path = f"{SNAP_DIR}/{fleet}.jsonl"
        if os.path.exists(path):
            rotate_keep(path, SNAP_MAX_BYTES)  # every older generation stays, numbered
        _jappend(
            path,
            [
                {
                    "ts": rep.get("ts"),
                    "seen": int(time.time()),
                    "fleet": fleet,
                    "h": h,
                    "report": body,
                }
            ],
        )
        _SNAPH[fleet] = h
    except Exception as e:
        dasherr.record_exception("dash", e, where="report snapshot write failed", throttle_s=3600, key=str(fleet))


def snapshot_changes(fleet, limit=20):
    """Newest first: what changed between consecutive snapshots, as short plain lines (items added/removed/moved, needs added/dropped, cooking)."""
    snaps = snapshot_load(fleet)
    out = []
    for a, b in zip(snaps, snaps[1:]):  # noqa: B905 moved verbatim; the pairs are consecutive snapshots
        ra, rb = a["report"], b["report"]
        ia = {x.get("item"): x.get("state") for x in ra.get("roadmap") or []}
        ib = {x.get("item"): x.get("state") for x in rb.get("roadmap") or []}
        ln = [f"+ {_txt(i, 90)} ({st})" for i, st in ib.items() if i not in ia]
        ln += [f"- {_txt(i, 90)}" for i in ia if i not in ib]
        ln += [
            f"{_txt(i, 90)}: {ia[i]} \u2192 {st}" for i, st in ib.items() if i in ia and ia[i] != st
        ]
        na, nb = (
            {x.get("item") for x in ra.get("needs_human") or []},
            {x.get("item") for x in rb.get("needs_human") or []},
        )
        ln += [f"NEEDS HUMAN + {_txt(i, 90)}" for i in nb - na] + [
            f"NEEDS HUMAN - {_txt(i, 90)}" for i in na - nb
        ]
        if (rb.get("cooking") or "") != (ra.get("cooking") or ""):
            ln.append("cooking: " + _txt(rb.get("cooking"), 120))
        if ln:
            out.append({"ts": b.get("ts"), "lines": ln[:12], "more": max(0, len(ln) - 12)})
    return out[::-1][:limit]


_JD: dict = {}  # fleet -> {"items": {item: ts its current state began}, "lanes": {lane: {"doing", "since"}}}, refreshed when the report changes


def _item_since(events):
    out = {}
    for e in events:
        k = e.get("k")
        if k == "appeared" or k == "state":
            out[e.get("item")] = e.get("ts")
        elif k in ("dropped", "pruned"):
            out.pop(e.get("item"), None)
    return out


def _lanes_since(fleet, rep):
    """Per lane: when its doing-line last CHANGED (first sight = the report's ts). Kept in a side file so a restart does not reset the clock."""
    path = f"{JOURNAL_DIR}/{fleet}.lanes.json"
    prev = _json(path) if os.path.isfile(path) else {}
    prev = prev if isinstance(prev, dict) else {}
    cur = {}
    for l in rep.get("lanes") or []:
        p = prev.get(l["lane"])
        cur[l["lane"]] = (
            p
            if isinstance(p, dict) and p.get("doing") == l["doing"] and p.get("since")
            else {"doing": l["doing"], "since": rep["ts"]}
        )
    if cur != prev:
        tmp = path + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(cur, fh)
        os.replace(tmp, path)
    return cur


def _jrotate(path):
    try:
        with open(path, "rb") as fh:
            lines = fh.readlines()
        if len(lines) > JOURNAL_MAX_LINES:
            keep_rows(path, lines[:-JOURNAL_KEEP_LINES])  # the roadmap history itself: archived first, and no trim if that fails
            tmp = path + ".tmp"
            with open(tmp, "wb") as fh:
                fh.writelines(lines[-JOURNAL_KEEP_LINES:])
            os.replace(tmp, path)
    except OSError as e:
        dasherr.record_exception("dash", e, where="journal trim failed", throttle_s=3600)


def _journal_state(events):
    """The last snapshot implied by a journal: items that appeared/changed and have not vanished, and the latest cooking line."""
    items, cooking = {}, ""
    for e in events:
        k = e["k"]
        if k == "appeared":
            items[e["item"]] = e.get("state", "queued")
        elif k == "state":
            items[e["item"]] = e.get("to", "queued")
        elif k in ("dropped", "pruned"):
            items.pop(e["item"], None)
        elif k == "cooking":
            cooking = e.get("to") or cooking
    return {"cooking": cooking, "items": items}


def history_view(fleet):
    """Reverse-chronological series for the UI: one entry per item lifetime ({"item","end":done|dropped|pruned|active|queued|blocked,"path":[[state,ts]...],"ts"}) and one per cooking change."""
    cur, done, out = {}, [], []
    for e in journal_load(fleet):
        k = e["k"]
        if k == "cooking":
            out.append(
                {
                    "kind": "cooking",
                    "ts": e.get("ts"),
                    "text": _txt(e.get("to"), 160),
                    "seed": bool(e.get("seed")),
                }
            )
            continue
        i = _txt(e.get("item"), 120)
        if k == "appeared":
            if i in cur:
                done.append(cur.pop(i))
            cur[i] = {
                "kind": "item",
                "item": i,
                "path": [[e.get("state", "queued"), e.get("ts")]],
                "end": None,
                "ts": e.get("ts"),
                "seed": bool(e.get("seed")),
            }
        elif i in cur:
            if k == "state":
                cur[i]["path"].append([e.get("to", "queued"), e.get("ts")])
            else:  # pruned = it was done and the manager's 48 h cleanup removed it: still a DONE item. dropped = it vanished WITHOUT ever being done
                if k == "dropped":
                    cur[i]["end"] = "dropped"
                    cur[i]["path"].append(["gone", e.get("ts")])
                done.append(cur.pop(i))
    for s in done + list(cur.values()):
        s["ts"] = s["path"][-1][1]
        s["end"] = s["end"] or s["path"][-1][0]
        out.append(s)
    out.sort(key=lambda x: x.get("ts") or 0, reverse=True)
    return {
        "fleet": fleet,
        "n": sum(1 for x in out if x["kind"] == "item"),
        "entries": out[:80],
        "changes": snapshot_changes(fleet),
    }
