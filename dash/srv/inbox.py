"""srv.inbox: the inbox (one triage stream of items the human must act on: store, sync, verify, order, view) and the answers that resolve them, dash refactor slice S6b.

Moved verbatim out of app.py, which re-exports every name. CACHE, NAME_RE, NUDGE_LOG, NUDGE_TEXT, REMOTE_NAME_RE, _RSTAT, _SP, _asleep, _cct, known_rows, send_message, transcript_index_cached still live in app.py:
app hands them over through bind() once they exist (same objects, so `app.X = ...` patches reach this module through the facade).
"""

import collections
import glob
import hashlib
import json
import os
import re
import secrets
import subprocess
import threading
import time

from review import review_fileinfo
import errlog as dasherr
from srv.common import _ANS_LOCK, keep_rows, move_aside, parse_ts, read_store, Unread
from srv.config import HOME, PHRASES, human_ref
from srv.declared import (
    _hidx,
    declared_for,
    declared_view,
    load_registry,
    load_status_files,
    status_index,
)
from srv.livestate import _ANSI_ANY, _BOX, SPINNER
from srv.transcripts import terminal, tmux_sessions
from srv.wake import wake_agent

CACHE = NAME_RE = NUDGE_LOG = NUDGE_TEXT = REMOTE_NAME_RE = _RSTAT = _SP = _asleep = _cct = _dash_proof = known_rows = send_message = transcript_index_cached = None  # bound by app through bind()


def bind(**names):
    """Receive the app-resident names this module reads (the names listed in the module docstring)."""
    globals().update(names)


ANS_FILE = os.environ.get(
    "CCT_DASH_ANSWERS", f"{HOME}/.cct/dash-answers.json"
)  # question ids the human has answered or dismissed


def qid(key, q):
    return key + ":" + hashlib.sha1(q.strip().encode()).hexdigest()[:10]


# ---------------------------------------------------------------------------
# INBOX: one triage stream of items the human must act on. kind q = a `| Q:` question, hard = a HARD blocker, nudge = a failed auto-nudge.
# Every item has a lifecycle kept in ANS_FILE: open -> answered | dismissed | gone ("no longer asked": the asker dropped it or went done)
# and snoozed (hidden from the badge until its time). The same text asked again re-opens it and keeps the earlier resolution in `hist`.
# ---------------------------------------------------------------------------
INBOX_KEEP_S = 30 * 86400
_STORE_KEYS = (
    "status",
    "first_seen",
    "answered_at",
    "answer",
    "rc",
    "label",
    "how",
    "snooze_until",
    "resolved_at",
    "present",
    "hist",
    "reopened",
    "attempt",
    "close_refused",
)


def load_inbox_store():
    d = read_store(ANS_FILE)
    if isinstance(d, Unread) or (d.get("v") == 2 and isinstance(d.get("items"), dict)):
        return d if isinstance(d, Unread) else d["items"]
    if d:  # the v1 file (id -> answered marker only): those questions show once more, the file is kept aside
        move_aside(ANS_FILE)
    return {}


SAVED_FILE = os.environ.get(
    "CCT_DASH_SAVED", f"{HOME}/.cct/dash-saved.json"
)  # REVIEW items the human chose to remember; survive the item leaving the Inbox
SAVED_KEEP = ("kind", "name", "host", "fleet", "text", "files", "task", "first_seen")


def load_saved():
    d = read_store(SAVED_FILE)
    if isinstance(d, Unread) or (d.get("v") == 1 and isinstance(d.get("items"), dict)):
        return d if isinstance(d, Unread) else d["items"]
    if d:
        move_aside(SAVED_FILE)
    return {}


def set_saved(mode, item_id, now=None):
    """remember/forget one REVIEW item. The content is copied from the Inbox store, never from the client."""
    if mode not in ("save", "unsave") or not isinstance(item_id, str):
        return 400, {"ok": False, "error": "bad request"}
    with _ANS_LOCK:
        saved = load_saved()
        store = load_inbox_store()
        if isinstance(saved, Unread) or isinstance(store, Unread):
            return 503, {"ok": False, "error": "the saved items cannot be read right now: nothing was changed, try again"}
        if mode == "save":
            rec = store.get(item_id)
            if not rec or rec.get("kind") != "review":
                return 404, {"ok": False, "error": "no such review item"}
            saved[item_id] = {**{k: rec.get(k) for k in SAVED_KEEP}, "saved_at": now or time.time()}
        elif item_id not in saved:
            return 404, {"ok": False, "error": "not saved"}
        else:
            keep_rows(SAVED_FILE, [{"id": item_id, **saved.pop(item_id)}])
        os.makedirs(os.path.dirname(SAVED_FILE) or ".", mode=0o700, exist_ok=True)
        tmp = f"{SAVED_FILE}.{os.getpid()}.tmp"
        with open(tmp, "w") as fh:
            json.dump({"v": 1, "items": saved}, fh)
        os.replace(tmp, SAVED_FILE)
    return 200, {"ok": True, "saved": sorted(saved)}


def saved_view():
    items = sorted(
        ({**r, "id": i} for i, r in load_saved().items()), key=lambda x: -(x.get("saved_at") or 0)
    )
    for x in items:
        x["fileinfo"] = [review_fileinfo(x, k) for k in range(len(x.get("files") or []))]
    return {"items": items}


def save_inbox_store(items):
    if isinstance(items, Unread):  # what is on disk was not read: writing now would erase every answer in it
        return
    os.makedirs(os.path.dirname(ANS_FILE) or ".", mode=0o700, exist_ok=True)
    tmp = f"{ANS_FILE}.{os.getpid()}.tmp"
    with open(tmp, "w") as fh:
        json.dump({"v": 2, "items": items}, fh)
    os.replace(tmp, ANS_FILE)


# ---- delivery verification: did the payload really land in the target's transcript? ----
# Matches the FULL attributed payload ("[from <sender>] <text>") at a message boundary in a main-chain user row (or a queued_command
# attachment, which is how a mid-turn message lands), inside the attempt's own time window. A substring of a longer message, the same text
# from an earlier attempt, or a sidechain row never confirms.
_PASTE_TAG = re.compile(r"</?pasted_content[^>]*>")
_VMEMO: dict = {}
VERIFY_GRACE_S = {
    2: 120,
    3: 120,
    4: 120,
    6: 120,
    8: 120,
    9: 600,
}  # cct said nothing reached Claude (8 = held by the inbound gate, #129): a short wait; unconfirmed/timeouts may land after the running turn


def _vnorm(t):
    return " ".join(_PASTE_TAG.sub(" ", t).split())


def _row_user_texts(d):
    if d.get("isSidechain"):
        return []
    if d.get("type") == "user":
        c = (d.get("message") or {}).get("content")
        if isinstance(c, str):
            return [c]
        if isinstance(c, list):
            return [
                "\n".join(
                    b.get("text", "") for b in c if isinstance(b, dict) and b.get("type") == "text"
                )
            ]
    elif d.get("type") == "attachment":
        a = d.get("attachment") or {}
        if a.get("type") == "queued_command" and isinstance(a.get("prompt"), str):
            return [a["prompt"]]
    return []


_SCANNED: dict = {}  # (path, inode, expected, window) -> (hit or None, the offset after the last whole line looked at): a transcript only grows, so only the new rows are ever read again


def payload_in_transcript(path, expected, t_from, t_to=None):
    """Epoch of the first main-chain row in [t_from, t_to) whose text carries `expected` (already _vnorm'ed) at a boundary, else None."""
    pat = re.compile(r"(?:^|\s)" + re.escape(expected) + r"(?:$|\s\[from )")
    try:
        st = os.stat(path)
    except OSError:
        return None
    size = st.st_size
    key = (path, st.st_ino, expected, t_from, t_to)
    found, seen = _SCANNED.get(key, (None, 0))
    if size < seen:   # rewritten shorter: nothing held about it is true any more
        found, seen = None, 0
    if found is None:
        found, seen = _scan_tail(path, size, seen, pat, t_from, t_to)
        _SCANNED[key] = (found, seen)
        if len(_SCANNED) > 1000:
            _SCANNED.pop(next(iter(_SCANNED)))
    return found


def _scan_tail(path, size, seen, pat, t_from, t_to):
    """payload_in_transcript's reading: the last 256 KB, 2 MB, 16 MB of [seen, size). -> (hit or None, where the next look starts)."""
    for span in (262144, 2 * 1024 * 1024, 16 * 1024 * 1024):
        start = max(seen, size - span)
        with open(path, "rb") as fh:
            fh.seek(start)
            data = fh.read(size - start)
        lines = data.split(b"\n")
        whole = size - len(lines[-1])   # an unfinished last line is read again next time
        if start > seen:
            lines = lines[1:]
        last_ts, first_ts, hit = None, None, None
        for ln in lines:
            if b'"timestamp"' in ln:
                m = re.search(rb'"timestamp"\s*:\s*"([^"]+)"', ln)
                ts = parse_ts(m.group(1).decode()) if m else None
                if ts:
                    last_ts = ts
                    first_ts = first_ts or ts
            if (
                hit is None
                and b"[from " in ln
                and last_ts is not None
                and last_ts >= t_from
                and (t_to is None or last_ts < t_to)
            ):
                try:
                    d = json.loads(ln)
                except ValueError:
                    continue
                if any(pat.search(_vnorm(t)) for t in _row_user_texts(d)):
                    hit = last_ts
        if hit is not None or start <= seen or (first_ts is not None and first_ts < t_from):
            break
    return hit, max(seen, whole)


def verify_attempt(att, now, t_next=None):
    """att: {key, host, payload, senders[], t0, rc}. -> {"v": delivered|not-delivered|unverifiable|pending, "note": str, "at": epoch|None}."""
    if att.get("host") or REMOTE_NAME_RE.fullmatch(att.get("key") or ""):
        return {
            "v": "unverifiable",
            "note": "agent runs on another machine: its transcript is not readable from here",
            "at": None,
        }
    idx = transcript_index_cached()
    key = att.get("key") or ""
    if key not in idx:
        return {
            "v": "unverifiable",
            "note": "no Claude transcript found for this session (codex/other engine, never started, or unknown id)",
            "at": None,
        }
    paths = [idx[key][0]]
    term, _ = terminal(key, idx)
    if term != key and idx.get(term):
        paths.append(idx[term][0])
    t0 = float(att.get("t0") or 0)
    sig = (
        key,
        int(t0),
        hashlib.sha1((att.get("payload") or "").encode()).hexdigest()[:12],
        t_next,
        tuple((q, os.stat(q).st_size) for q in paths if os.path.exists(q)),
    )
    hit = _VMEMO.get(sig)
    if hit is None:
        hit = None
        for sender in att.get("senders") or []:
            exp = _vnorm(f"[from {sender}] {att.get('payload') or ''}")
            for q in paths:
                try:
                    at = payload_in_transcript(q, exp, t0 - 5, t_next)
                except OSError:
                    at = None
                if at:
                    hit = (at, sender)
                    break
            if hit:
                break
        _VMEMO[sig] = hit or False
        if len(_VMEMO) > 500:
            _VMEMO.pop(next(iter(_VMEMO)))
    if hit:
        return {
            "v": "delivered",
            "note": f"found in its transcript as a user message from {hit[1]}",
            "at": hit[0],
        }
    grace = VERIFY_GRACE_S.get(att.get("rc"), 600)
    if now - max(t0, float(att.get("t_grace") or 0)) < grace:
        return {
            "v": "pending",
            "note": "not in its transcript yet; checking (a mid-turn message lands when the turn ends)",
            "at": None,
        }
    return {
        "v": "not-delivered",
        "note": "checked its transcript: no user message with this exact text arrived after the attempt",
        "at": None,
    }


NUDGE_SENDERS = [
    "cct-harness-system",
    "unknown-agent",
]  # unknown-agent: the first nudges, before the --from label


def nudge_attempt(n, nxt=None):
    return {
        "key": n.get("key") or "",
        "host": "",
        "payload": n.get("payload") or NUDGE_TEXT,
        "senders": [n["sender"]] if n.get("sender") else NUDGE_SENDERS,
        "t0": n.get("epoch") or 0,
        "rc": n.get("rc"),
    }


def _local_rows():
    """name -> the FIRST local (not remote) row of that name in the cached collect: the row a scan of the rows for one name stops at. One pass, for a caller that asks for many names
    (live_items asked once per declared row, each time scanning every row: rows x rows dict reads per /api/state build)."""
    first = {}
    for r in (CACHE["data"] or {}).get("rows", []):
        if not r.get("remote"):
            first.setdefault(r.get("name"), r)
    return first


def _row_cwd(name, first=None):
    """The cwd cct recorded for `name` (mapping row), '' when unknown or remote: declared_view carries no cwd, and a status file is agent-written anyway. `first`: a _local_rows()
    the caller already holds."""
    r = (_local_rows() if first is None else first).get(name)
    if r is None:
        return ""
    w = os.path.realpath(r.get("cwd") or "/")
    return (
        w if w.count("/") >= 3 and w != HOME else ""
    )  # a root like /, /tmp or $HOME would make most of the machine previewable


ITEMS_DIR = os.environ.get(
    "CCT_DASH_INBOX_ITEMS", f"{HOME}/.cct/inbox-items"
)  # #61: the engine's typed items (contract inbox-item), one json per item
_ITEM_KINDS = ("q", "review", "hard", "fyi")
_ITEM_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_CLOSE_PENDING: dict = {}  # item id -> answer: `cct inbox done` failed, retried every inbox poll (the card is already answered/dismissed here)


def _local_host_labels():
    """Names this machine is known by in a record's `host` (CCT_HOST, else the hostname; short and full)."""
    import socket

    h = os.environ.get("CCT_HOST") or socket.gethostname()
    return {"", h, h.split(".")[0], socket.gethostname().split(".")[0]}


def typed_items(now, items_dir=None):
    """#61: the engine's OPEN typed items (`cct inbox post` / `send-human`) as live inbox items keyed item:<id>. A corrupt or
    closed file is skipped; `artifacts` become the card's files (validated against the review roots like a REVIEW's)."""
    out, local = {}, _local_rows()
    for path in sorted(glob.glob(f"{items_dir or ITEMS_DIR}/*.json")):
        try:
            with open(path, encoding="utf-8") as fh:
                rec = json.load(fh)
        except (OSError, ValueError):
            continue
        if (
            not isinstance(rec, dict)
            or rec.get("status") != "open"
            or rec.get("kind") not in _ITEM_KINDS
            or not isinstance(rec.get("id"), str)
        ):
            continue
        if (
            not _ITEM_ID_RE.fullmatch(rec["id"]) or rec["id"] in _CLOSE_PENDING
        ):  # the id reaches argv of `cct inbox done`; one we could not close yet must not re-open
            continue
        name = str(rec.get("from") or "")
        host = str(rec.get("host") or "")
        remote = (
            bool(host) and host not in _local_host_labels()
        )  # the poster's CCT_HOST: another machine's agent is answered as host:name over the relay
        if remote:
            name = f"{host}:{name}"
        ts = parse_ts(rec.get("ts"))
        out[f"item:{rec['id']}"] = {
            "name": name,
            "host": host if remote else "",
            "fleet": str(rec.get("fleet") or ""),
            "uuid": str(rec.get("identifier") or name),
            "task": "",
            "state": "blocked" if rec["kind"] == "hard" else "",
            "on": str(rec.get("on") or ""),
            "continuing": "",
            "age_s": max(0, now - ts) if ts else 0,
            "cwd": "" if remote else _row_cwd(name, local),
            "kind": rec["kind"],
            "text": str(rec.get("text") or ""),
            "files": [a for a in (rec.get("artifacts") or []) if isinstance(a, str)],
            "item_id": rec["id"],
        }
    return out


_NOT_CONFIGURED_RE = re.compile(r"poster host .* is not configured")
_NOT_OURS_RE = re.compile(r"only its poster or the human may close")


def close_engine_item(item_id, answer=""):
    """Tell the engine an item is closed (`cct inbox done`), so `cct inbox` and the next poll agree with the card. Never raises.
    -> True (closed), False (transient: rc 3 or anything else, retry) or "refused" (rc 2 = PERMANENT, e.g. the poster's host is not configured: never retry).
    Only a person's close comes here: the engine accepts one from the poster or the human, and the one-time token (stdin) says this is the human's."""
    try:
        proof = _dash_proof()
        args = ["inbox", "done", *(["--dash-proof"] if proof else []), item_id, *(["--answer", answer] if answer else [])]
        r = _cct(args, 10, proof or None)
        err = r.stderr or ""
        # rc 2 alone is also a broken install: only the engine's own refusal is permanent. The owner refusal is permanent only when no token
        # was sent; with one it means the token was lost or expired, and a retry sends a fresh one
        if r.returncode == 2 and (_NOT_CONFIGURED_RE.search(err) or (not proof and _NOT_OURS_RE.search(err))):
            return "refused"
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def close_engine_items(pairs, human=True):
    """Close (id, answer) pairs in the engine, OUTSIDE the store lock (each call can take 10 s); transient failures are queued and retried by the next poll.
    A PERMANENT refusal drops the id from the queue and RE-OPENS its card: an item the engine will not close is never hidden.
    `human` False (the request came from no browser): the engine is not asked, the item is not that caller's to close."""
    refused = []
    for i, a in pairs:
        v = close_engine_item(i, a) if human else "refused"
        if v == "refused":
            _CLOSE_PENDING.pop(i, None)
            refused.append(i)
        elif v:
            _CLOSE_PENDING.pop(i, None)
        else:
            _CLOSE_PENDING[i] = a
    if refused:

        def f(st):
            for i in refused:
                rec = st.get(f"item:{i}")
                if rec and rec.get("status") in ("answered", "dismissed"):
                    had = rec.get("status") == "answered" and rec.get("answer")
                    rec.update(
                        status="open",
                        answered_at=None,
                        rc=None,
                        how=None,
                        resolved_at=None,
                        attempt=None,
                        close_refused=True,
                        label=(
                            "your answer WAS delivered to the agent; only the engine close failed (engine refused to close this item), so the card stays open"
                            if had
                            else "engine refused to close this item, so the card stays open"
                        ),
                    )

        _inbox_store_update(f)


NUDGE_SURFACE_ATTEMPTS = 3  # a failed auto-nudge is mentioned only after this many attempts in a row...
NUDGE_SURFACE_S = 2 * 3600  # ...spread over at least this long, and only when its transcript was checked and the message is NOT there


def live_items(declared, nudges, now, verify=None):
    """Fresh items from the declared views ({name: view with uuid/host/fleet}) and the nudge log. Pure."""
    out = {}
    first = _local_rows()  # once for all names; the rows are read here, where the first _row_cwd of the loop read them
    for name, dv in declared.items():
        if dv.get("src") != "status-file":
            continue
        pr = dv.get("parsed") or {}
        key = dv.get("uuid") or name
        base = {
            "name": name,
            "host": dv.get("host") or "",
            "fleet": dv.get("fleet") or "",
            "uuid": key,
            "task": dv.get("task") or "",
            "state": dv.get("badge") or "",
            "on": dv.get("waiting_on") or "",
            "continuing": pr.get("continuing") or "",
            "age_s": dv.get("age_s") or 0,
            "cwd": _row_cwd(name, first),
        }  # #24 C2: the item's own project (the mapping row, not the agent-written status) is a review root
        for q in pr.get("qs") or []:
            out[qid("q:" + key, q)] = {**base, "kind": "q", "text": q}
        for rv in pr.get("reviews") or []:
            out[qid("review:" + key, rv["text"] + "\0" + "\0".join(rv["files"]))] = {
                **base,
                "kind": "review",
                "text": rv["text"],
                "files": rv["files"],
            }
        if (
            dv.get("badge") == "blocked" and pr.get("kind") != "soft"
        ):  # a legacy plain `blocked` is hard too
            t = pr.get("blocker") or dv.get("reason") or "(no reason given)"
            out[qid("hard:" + key, t)] = {**base, "kind": "hard", "text": t}
    by, stuck = {}, []
    for n in nudges:
        if n.get("key") and n.get("epoch") and now - n["epoch"] < 86400:
            by.setdefault(n["key"], []).append(n)
    for (
        key,
        lst,
    ) in (
        by.items()
    ):  # repeats of one undelivered nudge collapse into ONE card with an attempt count
        lst.sort(key=lambda n: n["epoch"])
        run, vd = [], None
        for k in range(len(lst) - 1, -1, -1):
            n = lst[k]
            if n.get("rc") == 0 or (verify is None and n.get("ok")):
                break
            v = (
                verify(nudge_attempt(n), now, lst[k + 1]["epoch"] if k + 1 < len(lst) else None)
                if verify
                else {"v": "unverifiable", "note": "not checked", "at": None}
            )
            if v["v"] == "delivered":
                break
            if not run:
                vd = v
            run.append(n)
        if not run:
            continue
        last, first = run[0], run[-1]
        # a failed AUTOMATED nudge is housekeeping, not the human's problem: "host unreachable", "nothing sent" and "unverifiable" never make a card (the nudger retries
        # quietly). Only an agent whose nudges stay NOT delivered (its transcript was checked) over several attempts for hours is mentioned, in ONE line for all of them.
        if (
            vd["v"] == "not-delivered"
            and len(run) >= NUDGE_SURFACE_ATTEMPTS
            and last["epoch"] - first["epoch"] >= NUDGE_SURFACE_S
        ):
            stuck.append((last.get("name") or key, len(run), first["epoch"], last))
    if stuck:
        stuck.sort(key=lambda x: x[2])
        names = ", ".join(f"{n} ({k} attempts)" for n, k, _, _ in stuck[:8]) + (
            f" and {len(stuck) - 8} more" if len(stuck) > 8 else ""
        )
        out["nudge:stuck"] = {
            "name": "auto-nudges",
            "host": "",
            "fleet": "",
            "uuid": "nudge:stuck",
            "task": "",
            "state": "",
            "on": "",
            "continuing": "",
            "age_s": now - stuck[0][2],
            "kind": "nudge",
            "text": f"auto-nudges still not delivered after {NUDGE_SURFACE_S // 3600}h+ of retries: {names}",
        }
    return out


def inbox_sync(store, live, now, polled_all=True, polled_hosts=()):
    """Advance every record's lifecycle against the fresh items. Mutates `store`; returns True if anything changed.
    An item whose host did not answer this round is never judged gone (it may just be unreachable)."""
    changed = False   # noted at every write below: comparing two dumps of the whole store (1.3 MB) took a quarter of each /api/state build
    for i, it in live.items():
        rec = store.get(i)
        first = now - (it.get("age_s") or 0)
        if rec is None:
            store[i] = {**it, "status": "open", "first_seen": first, "present": True, "hist": []}
            changed = True
            continue
        if not rec.get("present", True) and rec.get("status") in (
            "answered",
            "dismissed",
            "gone",
        ):  # asked again: re-open, remember the earlier outcome
            rec.setdefault("hist", []).append(
                {
                    k: rec.get(k)
                    for k in (
                        "status",
                        "answered_at",
                        "answer",
                        "rc",
                        "label",
                        "how",
                        "resolved_at",
                    )
                }
            )
            rec.update(
                status="open",
                first_seen=first,
                answer=None,
                answered_at=None,
                rc=None,
                label=None,
                how=None,
                resolved_at=None,
                reopened=True,
                attempt=None,
            )
        changed = changed or rec.get("present") is not True   # (a re-opened item was not present)
        rec["present"] = True
        for k, v in it.items():
            if k not in _STORE_KEYS and k != "age_s":
                if not changed and (k not in rec or (rec[k] != v and json.dumps(rec[k]) != json.dumps(v))):   # as the file would hold it: a tuple is the list it was stored as
                    changed = True
                rec[k] = v
    for i, rec in store.items():
        if i in live or not rec.get("present", True):
            continue
        if (
            rec.get("host")
            and rec["host"] not in polled_hosts
            and rec.get("kind") != "nudge"
            and not rec.get("item_id")
        ):  # a typed item is read from the local items dir, whatever host posted it
            continue
        if not rec.get("host") and not polled_all:
            continue
        rec["present"] = False
        changed = True
        if rec.get("status") in ("open", "snoozed"):
            rec.update(status="gone", how="gone", resolved_at=now)
    for rec in store.values():
        if rec.get("status") == "snoozed" and (rec.get("snooze_until") or 0) <= now:
            rec["status"] = "open"
            changed = True
    old = [
        i
        for i, r in store.items()
        if not r.get("present", True)
        and r.get("status") != "open"
        and now - (r.get("resolved_at") or r.get("answered_at") or r.get("first_seen") or 0)
        > INBOX_KEEP_S
    ]
    try:  # resolved long ago: out of the live store, into its archive (the answer and its history are chat history)
        keep_rows(ANS_FILE, [{"id": i, **store[i]} for i in old])
    except OSError as e:
        dasherr.record_exception("dash", e, where="inbox archive write failed", throttle_s=3600)
    else:
        for i in old:
            del store[i]
            changed = True
    return changed


def inbox_unpark(store, now, is_live=None):
    """An answer parked for a sleeping agent stays visible as PARKED until the agent is running again; then the transcript check takes over."""
    is_live = is_live or (lambda n: n in tmux_sessions())
    changed = False
    for rec in store.values():
        if rec.get("parked") and rec.get("name") and is_live(rec["name"]):
            rec["parked"] = False
            if rec.get("attempt"):
                rec["attempt"].update(
                    woke_at=now,
                    verdict="pending",
                    note="the agent woke; waiting for the parked message to reach its transcript",
                )
            changed = True
    return changed


_VSTALE: dict = {}  # item id -> last time a settled "not-delivered" attempt was re-scanned
VERIFY_STALE_AFTER_S = 3600  # an attempt this old with a not-delivered verdict is re-checked only every VERIFY_STALE_EVERY_S
VERIFY_STALE_EVERY_S = 60


def inbox_verify(store, now):
    """Check the transcript for every answer whose send failed or was unconfirmed. Delivered -> the open item is answered (it did arrive)."""
    changed = False
    for i, rec in store.items():
        at = rec.get("attempt")
        if (
            not at
            or rec.get("parked")
            or (at.get("rc") == 0 and not at.get("woke_at"))
            or at.get("verdict") == "delivered"
            or rec.get("kind") == "nudge"
            or now - (at.get("t0") or 0) > 86400 * 3
        ):
            continue
        if (
            at.get("verdict") == "not-delivered"
            and now - (at.get("t0") or 0) > VERIFY_STALE_AFTER_S
            and now - _VSTALE.get(i, 0) < VERIFY_STALE_EVERY_S
        ):
            continue  # settled and old: do not rescan up to 16 MB of transcript on every state compute
        if at.get("verdict") == "not-delivered":
            _VSTALE[i] = now
        v = verify_attempt(
            {
                "key": rec.get("uuid") or "",
                "host": rec.get("host") or "",
                "payload": at.get("payload"),
                "senders": [at.get("sender")],
                "t0": at.get("t0"),
                "t_grace": at.get("woke_at"),
                "rc": at.get("rc"),
            },
            now,
        )
        if (v["v"], v["note"]) != (at.get("verdict"), at.get("note")):
            at.update(verdict=v["v"], note=v["note"])
            changed = True
        if v["v"] == "delivered" and rec.get("status") in ("open", "snoozed"):
            rec.update(
                status="answered",
                how="answered",
                answered_at=v["at"] or now,
                resolved_at=now,
                answer=at.get("raw") or "",
                rc=at.get("rc"),
                label="verified delivered in its transcript (the send had reported: "
                + (at.get("label") or "no result")
                + ")",
            )
            changed = True
    return changed


def inbox_order(it):
    """HARD --on human first, other HARD next, then questions oldest first, failed nudges last."""
    return (
        0
        if it["kind"] == "hard" and it.get("on") == "human"
        else 1
        if it["kind"] == "hard"
        else 2
        if it["kind"] == "q"
        else 3
        if it["kind"] == "review"
        else 4
        if it["kind"] == "fyi"
        else 5,
        it.get("first_seen") or 0,
    )


def inbox_view(declared, now, nudges=None, polled_hosts=(), polled_all=True):
    """Sync the stored lifecycle with the live items and return what the page shows."""
    if _CLOSE_PENDING:
        close_engine_items(
            list(_CLOSE_PENDING.items())
        )  # before the lock: a slow engine must not stall every viewer
    with _ANS_LOCK:
        store = load_inbox_store()
        if declared:  # never judge anything gone from an empty snapshot (startup, collect failure)
            live = live_items(
                declared, nudges if nudges is not None else nudge_recent(), now, verify_attempt
            )
            live.update(
                typed_items(now)
            )  # #61: the engine's typed items ride the same lifecycle (open -> answered/dismissed/gone)
            ch = inbox_sync(store, live, now, polled_all, polled_hosts)
            ch = inbox_unpark(store, now) or ch
            ch = inbox_verify(store, now) or ch
            if ch:
                save_inbox_store(store)
    items = [
        {
            **r,
            "id": i,
            "age_s": max(0, now - (r.get("first_seen") or now)),
            "activity": max(r.get("first_seen") or 0, r.get("answered_at") or 0, r.get("resolved_at") or 0),
        }
        for i, r in store.items()
    ]
    act = sorted(
        (
            x
            for x in items
            if x["status"] in ("open", "snoozed") or (x["status"] == "answered" and x.get("parked"))
        ),
        key=inbox_order,
    )
    for x in act:
        if x["kind"] == "review":
            x["fileinfo"] = [review_fileinfo(x, k) for k in range(len(x.get("files") or []))]
    return {
        "items": act,
        "open": sum(1 for x in act if x["status"] == "open"),
        "parked": sum(1 for x in act if x.get("parked")),
        "snoozed": sum(1 for x in act if x["status"] == "snoozed"),
        "hard_open": sum(1 for x in act if x["status"] == "open" and x["kind"] == "hard"),
        "saved_ids": sorted(load_saved()),
    }


def inbox_history(now, limit=200):
    store = load_inbox_store()
    res = [
        {**r, "id": i}
        for i, r in store.items()
        if r.get("status") in ("answered", "dismissed", "gone")
    ]
    res.sort(key=lambda r: r.get("answered_at") or r.get("resolved_at") or 0, reverse=True)
    return {"history": res[:limit]}


def nudge_recent():
    try:
        with open(NUDGE_LOG) as fh:
            return [json.loads(x) for x in fh.readlines()[-100:] if x.strip()]
    except (OSError, ValueError):
        return []


def _inbox_store_update(fn):
    with _ANS_LOCK:
        store = load_inbox_store()
        fn(store)
        save_inbox_store(store)


def current_declared(now):
    """{row name: declared view + uuid/host/fleet} for every known row, local and remote."""
    statuses, registry = load_status_files(), load_registry()
    sidx, hidx = status_index(statuses), {}
    rst = _RSTAT.get("hosts") or {}
    out = {}
    for r in (CACHE["data"] or {}).get("rows") or []:
        if r.get("remote"):
            h, _, base = r["name"].partition(":")
            dv = (
                declared_view(declared_for(base, None, rst.get(h) or [], None, _hidx(hidx, h, rst)), now)
                if h in rst
                else None
            )
        else:
            dv = declared_view(
                declared_for(r["name"], r.get("mapping_uuid"), statuses, registry, sidx), now
            )
        if dv:
            out[r["name"]] = {
                **dv,
                "uuid": r.get("mapping_uuid") or (r["name"] if r.get("remote") else ""),
                "fleet": r.get("fleet") or "",
                "host": r["name"].partition(":")[0] if r.get("remote") else "",
            }
    return out


_DONE_ROW = re.compile(r"^\s*[✻✶✳✢✽·]\s+\S+ for \d+\s*[smh]\b")
CHROME_SUB = (
    "jump to bottom",
    "ctrl+end",
    "restart to update",
    "update installed",
    "press up to edit queued",
    "esc to interrupt",
    "? for shortcuts",
    "to send now",
)


def screen_content(text, eng="claude", n=10):
    """The last `n` CONTENT rows of a pane capture: tmux/claude chrome (separator and title bars, the input box, spinner row, update and
    shortcut hints, the permissions footer) is dropped. Same primitives as live_tail (_BOX, PHRASES, SPINNER); the page shows the result in the
    main tab's screen element."""
    ph = PHRASES.get(eng) or PHRASES["claude"]
    rows = [r.rstrip() for r in (text or "").splitlines() if r.strip()]
    sep = [
        bool(r.replace(" ", "")) and len(_BOX.findall(r)) / len(r.replace(" ", "")) > 0.5
        for r in rows
    ]
    out, skip = [], False
    for k, r in enumerate(rows):
        low = r.lower()
        if skip:  # the spinner row wraps: its tail ("thought for 4s)") is not content either
            skip = False
            if len(r.strip()) < 60 and ")" in r:
                continue
        if sep[k] or any(f in low for f in ph["footer"]) or any(c in low for c in CHROME_SUB):
            continue
        if SPINNER.match(r):
            skip = ")" not in r
            continue
        if _DONE_ROW.match(r):  # "✻ Churned for 1m 37s · done 2:08 AM": the turn-end summary line
            continue
        if (
            ph["prompt"]
            and r.lstrip().startswith(ph["prompt"])
            and ((k > 0 and sep[k - 1]) or (k + 1 < len(rows) and sep[k + 1]))
        ):
            continue  # the input box (a prompt row between separators); an echoed prompt higher up stays
        out.append(r)
    return out[-n:]


def peek_text(name):
    """Read-only last lines of a session's pane via `cct peek` (never types). Local or host:name."""
    if (
        not (NAME_RE.fullmatch(name or "") or REMOTE_NAME_RE.fullmatch(name or ""))
        or name not in known_rows()
    ):
        return 404, {"ok": False, "error": f"unknown session {name!r}"}
    try:
        r = _cct(["peek", name, "60", "--full"], 15)
    except subprocess.TimeoutExpired:
        return 200, {"ok": False, "error": "peek timed out"}
    txt = _ANSI_ANY.sub("", r.stdout or r.stderr)
    eng = (known_rows().get(name) or {}).get("engine") or "claude"
    return 200, {
        "ok": r.returncode == 0,
        "text": "\n".join(
            screen_content(txt, eng, 10) or [x for x in txt.splitlines() if x.strip()][-10:]
        )[:4000],
    }


_ANSJOBS: dict = {}  # answer_id -> job for the async /api/answer (#25 C6), pruned after 10 min
_ANSJOBS_LOCK = threading.Lock()


def answer_questions(req, human=True, asyncmode=False, device=None):
    """POST /api/answer. Modes: each {items:[{id,answer}]} one send per asker with its answers composed; compose {groups:[{ids,text}]} the
    exact (possibly edited) text per asker; bulk {ids,text} one text to every asker involved; mark {ids}; snooze {ids,until}; unsnooze {ids}.
    The asker and the question text always come from the stored item, never from the client. Answered only when cct accepted the send.
    asyncmode (#25 C6): the sending modes return 202 + answer_id at once and a worker runs the sends (each `cct send` can take up to
    150 s; the request used to span all of them -- the 504 class the async /api/send fixed). /api/answer-status reports the result."""
    if not asyncmode or req.get("mode") in ("mark", "snooze", "unsnooze", "unpark", "wake"):
        return _answer_questions(req, human, device)
    aid = secrets.token_hex(6)
    job = {"id": aid, "state": "pending", "t": time.time()}
    with _ANSJOBS_LOCK:
        for k in [k for k, j in _ANSJOBS.items() if time.time() - j["t"] > 600]:
            _ANSJOBS.pop(k, None)
        _ANSJOBS[aid] = job

    def run():
        try:
            code, res = _answer_questions(req, human, device)
        except Exception as e:  # never leave a job pending forever
            code, res = 500, {"ok": False, "error": f"dashboard error while answering: {e}"}
        job.update(state="done", code=code, result=res)

    threading.Thread(target=run, daemon=True, name="answer-" + aid).start()
    return 202, {"ok": True, "pending": True, "answer_id": aid}


def answer_status(aid):
    with _ANSJOBS_LOCK:
        j = _ANSJOBS.get(aid or "")
    if not j:
        return 404, {"ok": False, "error": "unknown answer id"}
    if j["state"] == "pending":
        return 200, {"state": "pending", "age_s": round(time.time() - j["t"], 1)}
    _SP["t"] = 0.0  # the job wrote its stores: the next /api/state must recompute
    return 200, {"state": "done", "code": j["code"], "result": j["result"]}


def _answer_questions(req, human=True, device=None):
    mode = req.get("mode")
    now = time.time()
    inbox_view(current_declared(now), now)
    store = load_inbox_store()
    opn = {i: r for i, r in store.items() if r.get("status") in ("open", "snoozed")}
    ids_in = [i for i in (req.get("ids") or []) if isinstance(i, str) and i in opn]
    if mode == "mark":
        if not ids_in:
            return 400, {"ok": False, "error": "no such open item"}
        eng = []

        def f(st):
            for i in ids_in:
                st[i].update(status="dismissed", how="dismissed", resolved_at=now, answered_at=now)
                if st[
                    i
                ].get(
                    "item_id"
                ):  # #61: a typed item is closed in the engine too (after the lock), or the next poll re-opens it
                    eng.append((st[i]["item_id"], ""))

        _inbox_store_update(f)
        close_engine_items(eng, human)
        return 200, {"ok": True, "marked": ids_in}
    if mode in ("wake", "unpark"):
        pk = [
            i
            for i in (req.get("ids") or [])
            if isinstance(i, str) and (store.get(i) or {}).get("parked")
        ]
        if not pk:
            return 400, {"ok": False, "error": "no parked answer with that id"}
        if mode == "unpark":

            def f(st):
                for i in pk:
                    st[i]["parked"] = False

            _inbox_store_update(f)
            return 200, {"ok": True, "ids": pk}
        res = {
            nm: wake_agent(nm)
            for nm in collections.OrderedDict.fromkeys(store[i]["name"] for i in pk)
        }
        return 200, {"ok": all(r.get("ok") for r in res.values()), "results": res}
    if mode in ("snooze", "unsnooze"):
        until = req.get("until")
        if not ids_in or (
            mode == "snooze"
            and (
                isinstance(until, bool)
                or not isinstance(until, (int, float))
                or not now < until < now + 30 * 86400
            )
        ):
            return 400, {
                "ok": False,
                "error": "need open item ids and an until time within 30 days",
            }

        def f(st):
            for i in ids_in:
                st[i].update(
                    status="snoozed" if mode == "snooze" else "open",
                    snooze_until=until if mode == "snooze" else None,
                )

        _inbox_store_update(f)
        return 200, {"ok": True, "ids": ids_in}
    msgs = {}  # asker name -> (ids, text, answers-by-id)
    if mode == "each":
        by = collections.OrderedDict()
        for x in req.get("items") or []:
            if (
                isinstance(x, dict)
                and x.get("id") in opn
                and isinstance(x.get("answer"), str)
                and x["answer"].strip()
            ):
                by.setdefault(opn[x["id"]]["name"], []).append(
                    (x["id"], opn[x["id"]]["text"], opn[x["id"]]["kind"], x["answer"].strip())
                )
        if not by:
            return 400, {"ok": False, "error": "give at least one answer to an open item"}
        for nm, lst in by.items():
            lab = lambda k: (
                "blocker"
                if k == "hard"
                else "review"
                if k == "review"
                else "note"
                if k == "fyi"
                else "question"
            )
            if len(lst) == 1:
                msgs[nm] = (
                    [lst[0][0]],
                    f'{human_ref(True)} answers your {lab(lst[0][2])} "{lst[0][1]}":\n{lst[0][3]}',
                    {lst[0][0]: lst[0][3]},
                )
            else:
                msgs[nm] = (
                    [x[0] for x in lst],
                    f"{human_ref(True)} answers your open items:\n\n"
                    + "\n\n".join(
                        f"{n}. {lab(k).capitalize()}: {q}\n   A: {a}"
                        for n, (_, q, k, a) in enumerate(lst, 1)
                    ),
                    {x[0]: x[3] for x in lst},
                )
    elif mode == "compose":
        for g in req.get("groups") or []:
            gi = (
                [i for i in (g.get("ids") or []) if isinstance(i, str) and i in opn]
                if isinstance(g, dict)
                else []
            )
            txt = g.get("text") if isinstance(g, dict) else None
            if (
                gi
                and isinstance(txt, str)
                and txt.strip()
                and len({opn[i]["name"] for i in gi}) == 1
            ):
                msgs[opn[gi[0]]["name"]] = (gi, txt.strip(), {i: txt.strip() for i in gi})
        if not msgs:
            return 400, {
                "ok": False,
                "error": "nothing to send: each group needs open item ids from one asker and a text",
            }
    elif mode == "bulk":
        text = req.get("text")
        if not ids_in or not isinstance(text, str) or not text.strip():
            return 400, {"ok": False, "error": "select open items and write the answer text"}
        for nm in collections.OrderedDict.fromkeys(opn[i]["name"] for i in ids_in):
            msgs[nm] = (
                [i for i in ids_in if opn[i]["name"] == nm],
                f"{human_ref(True)} answers your open items in one message (the items are quoted in it; read all of it, parts may concern other agents):\n\n"
                + text.strip(),
                {i: text.strip() for i in ids_in if opn[i]["name"] == nm},
            )
    else:
        return 400, {
            "ok": False,
            "error": "mode must be each, compose, bulk, mark, snooze or unsnooze",
        }
    results = {}

    def one(nm):
        try:
            code, res = send_message(
                nm,
                msgs[nm][1],
                False,
                human,
                bool(req.get("park")) and _asleep(nm),   # a sleeping asker is WOKEN by the answer; parked only when the human ticked "don't wake sleeping agents"
                device=device,
            )
        except Exception as e:  # keep the other askers' sends going
            code, res = 500, {"ok": False, "error": repr(e)}
        results[nm] = {**res, "http": code}

    th = [threading.Thread(target=one, args=(nm,)) for nm in msgs]
    [t.start() for t in th]
    [t.join() for t in th]
    done, eng_close = [], []

    def f(st):
        for nm, (ids, _text, raw) in msgs.items():
            r = results.get(nm, {})
            if r.get(
                "t0"
            ):  # cct was actually run: keep what went out, so a failure or an unconfirmed send can be checked against the transcript
                for i in ids:
                    if i in st:
                        st[i]["attempt"] = {
                            "payload": r.get("payload"),
                            "sender": r.get("sender"),
                            "t0": r["t0"],
                            "rc": r.get("rc"),
                            "label": r.get("label") or "",
                            "raw": raw.get(i, ""),
                            "verdict": "pending" if r.get("rc") != 0 else "delivered",
                            "note": "",
                        }
            if r.get("ok"):
                for i in ids:
                    if i in st:
                        st[i].update(
                            status="answered",
                            how="answered",
                            answered_at=now,
                            resolved_at=now,
                            answer=raw.get(i, ""),
                            rc=r.get("rc"),
                            label=r.get("label") or "",
                        )
                        done.append(i)
                        if st[
                            i
                        ].get(
                            "item_id"
                        ):  # #61: the engine's record carries the answer as well (closed after the lock)
                            eng_close.append((st[i]["item_id"], raw.get(i, "")))
                        if r.get(
                            "parked"
                        ):  # held by cct for a sleeping agent: NOT yet seen by it. Stays on the card until it wakes
                            st[i]["parked"] = True
                            if st[i].get("attempt"):
                                st[i]["attempt"].update(
                                    verdict="parked", note="held by cct until the agent next wakes"
                                )

    _inbox_store_update(f)
    close_engine_items(eng_close, human)
    return 200, {
        "ok": all(r.get("ok") for r in results.values()),
        "answered": done,
        "results": results,
    }
