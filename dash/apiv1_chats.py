"""/api/v1 chats list, host states, wake and per-chat flags (A2). Reads only data the dash already holds (rows, STATE, declared, recent/dock, favs):
no ssh, tmux or ps in the request path. `A` is the dash module (app.py), passed in by the dispatcher so this file never imports it."""

import hashlib
import json
import os
import re
import socket
import sys
import threading
import time
import urllib.error
import urllib.request

import private
from srv.cctnames import HUMAN_ROLE
from srv.profile import _profile_value

HOME = os.path.expanduser("~")


def _csv(raw: str) -> frozenset[str]:
    return frozenset(h for h in (s.strip() for s in raw.split(",")) if h)


def _host_labels(raw: str) -> dict[str, str]:
    """`host=label,host=label` from `CCT_DASH_HOST_LABELS` (profile/env); empty = no overrides."""
    out: dict[str, str] = {}
    for pair in raw.split(","):
        host, sep, label = pair.partition("=")
        if sep and host.strip() and label.strip():
            out[host.strip()] = label.strip()
    return out


# No lab host, IP or URL is shipped as a default: the profile (~/.cct/config) names them.
WAKE_URL = _profile_value("CCT_DASH_WAKE_URL")  # the power API's wake URL; unset = no wake calls
HOST_LABELS = _host_labels(_profile_value("CCT_DASH_HOST_LABELS"))
WAKEABLE = _csv(_profile_value("CCT_DASH_WAKE_HOSTS"))  # wakeable hosts; else down is `unreachable`
WAKING_S, WAKE_EVERY_S = 180.0, 60.0
STATES = ("working", "waiting", "idle", "blocked", "asleep", "dead")
_L = threading.Lock()
_WAKE = {}  # host -> when the last wake was requested
_PREFS_L = threading.Lock()


def prefs_path():
    return os.environ.get("CCT_DASH_CHAT_PREFS") or f"{HOME}/.cct/dash-chat-prefs.json"


def _prefs():
    try:
        with open(prefs_path()) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def set_prefs(name, **kv):
    with _PREFS_L:
        d = _prefs()
        d.setdefault(name, {}).update(kv)
        p = prefs_path()
        os.makedirs(os.path.dirname(p), mode=0o700, exist_ok=True)
        tmp = f"{p}.{os.getpid()}.{threading.get_ident()}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(d, f)
        os.replace(tmp, p)


# ---- hosts -----------------------------------------------------------------------------------------------------------------
def _host_up(A, host, rows):
    return f"{host}: (unreachable)" not in rows


def hosts(A, rows=None):
    """One Host per remote host plus this machine. Down = the poll marker the dash already holds; never a fresh probe."""
    rows = rows if rows is not None else A.known_rows()
    now = time.time()
    me = A.HOST_META.get(socket.gethostname(), ("", "this machine"))[1]
    out = [{"host": "", "label": me, "state": "up", "can_wake": False}]
    for h in A._remote_hosts():
        up = _host_up(A, h, rows)
        with _L:
            t = _WAKE.get(h)
            if up:
                _WAKE.pop(h, None)
            elif t and now - t > WAKING_S:
                _WAKE.pop(h, None)
                t = None
        if up:
            state, since = "up", A._REMOTE["host_t"].get(h)
        elif t:
            state, since = "waking", t
        else:
            state, since = ("asleep" if h in WAKEABLE else "unreachable"), None
        d = {"host": h, "label": HOST_LABELS.get(h) or A.HOST_META.get(h, ("", h))[1], "state": state,
             "can_wake": h in WAKEABLE and state == "asleep"}
        if since:
            d["since"] = int(since)
        out.append(d)
    return out


def wake(A, host, label):
    """(code, Host or error). 202 + the Host. A repeat inside a minute returns the current Host without a second WoL."""
    hs = {h["host"]: h for h in hosts(A)}
    host = next((k for k, v in hs.items() if k and v["label"] == host), host)  # the app may say the label or the host
    h = hs.get(host)
    if not h or host not in WAKEABLE or h["state"] not in ("asleep", "waking"):
        return 404, {"code": "not_found", "message": "no such host, or it is not asleep and wakeable"}
    if not WAKE_URL:  # wakeable host configured but no power API URL: refuse, never guess one
        return 503, {"code": "wake_url_unset", "message": "CCT_DASH_WAKE_URL is not configured (profile); no power API to call"}
    now = time.time()
    with _L:
        last = _WAKE.get(host)
        if last and now - last < WAKE_EVERY_S:
            return 202, h
        _WAKE[host] = now
    print(f"wake {host} requested by {label}", file=sys.stderr, flush=True)
    try:
        r = urllib.request.Request(WAKE_URL, data=b"", method="POST", headers={"X-Requested-With": "dashboard"})
        urllib.request.urlopen(r, timeout=5).close()
    except urllib.error.HTTPError as e:
        if e.code != 409:  # 409 = a wake job is already running: that is fine
            print(f"wake {host}: power API said {e.code}", file=sys.stderr, flush=True)
    except (OSError, ValueError) as e:
        print(f"wake {host}: power API unreachable ({type(e).__name__})", file=sys.stderr, flush=True)
    return 202, next(x for x in hosts(A) if x["host"] == host)


# ---- chats -----------------------------------------------------------------------------------------------------------------
def _icon(icons, fleet):
    return f"/fleet-icons/{fleet}.svg" if fleet and fleet in icons else ""


def _ask(dv):
    qs = ((dv.get("parsed") or {}).get("qs")) or []
    for q in qs:
        t = q if isinstance(q, str) else (q.get("text") or q.get("q") or "") if isinstance(q, dict) else ""
        if t:
            return t[:200]
    return (dv.get("reason") or "")[:200]


def chat_state(r, st, dv, host_asleep):
    """The contract's Chat.state from a row, the observed STATE and what the agent declared."""
    if r.get("state") not in ("live", "dormant"):
        return "dead"
    if host_asleep or r.get("state") == "dormant":
        return "asleep"
    obs = (r.get("remote_state") if r.get("remote") else (st or {}).get("state")) or ""
    if obs == "working":  # a running turn is never hidden by an open question: the app shows the working dot plus the ask line
        return "working"
    if dv.get("needs_human") or dv.get("open_q") or obs == "blocked":  # an open Q for the human or a dialog waiting for an answer
        return "waiting"
    if (dv.get("state") or "") == "blocked":
        return "blocked"
    return "idle"


def build(A, want_all=False, only=None):
    """(chats, hosts). `only`: a set of names to return whatever the filter would say (PATCH replies)."""
    rows = A.known_rows()
    hs = hosts(A, rows)
    down = {h["host"] for h in hs if h["state"] != "up" and h["host"]}
    asleep = {h["host"] for h in hs if h["state"] in ("asleep", "waking")}
    sp = A.state_payload()
    declared = sp.get("declared") or {}
    rc = A.recent_chats()
    recent = {x["name"]: x for x in rc["recent"]}
    arch = {x["name"]: x for x in rc["archived"]}
    favs = set(A.get_favs()[1]["favs"])
    prefs = _prefs()
    icons = set(A.fleet_icon_names())  # one listdir per request, not per chat
    names = set(rows) if want_all else set(recent) | set(arch) | favs
    if only is not None:
        names = set(only)
    out = []
    for n in names:
        r = rows.get(n)
        if r is None or (r.get("name", "").endswith(": (unreachable)")):
            continue
        host = n.split(":", 1)[0] if r.get("remote") and ":" in n else ""
        x = recent.get(n) or arch.get(n) or {}
        dv = declared.get(n) or {}
        state = chat_state(r, A.STATE.get(n), dv, host in asleep or host in down)
        lm = x.get("last")
        p = prefs.get(n) or {}
        live = r.get("state") == "live" and host not in down
        c = {
            "name": n, "title": n.split(":", 1)[1] if host else n, "host": host, "fleet": r.get("fleet") or "", "org": r.get("org") or "",
            "icon": _icon(icons, r.get("fleet")), "engine": r.get("engine") or "", "model": r.get("model") or "", "state": state,
            "state_text": (dv.get("reason") or "")[:300], "task": dv.get("task") or "", "live": live,
            "wakes_on_send": (not live) and host not in down and not A._human_stopped(n, rows), "pinned": n in favs, "archived": n in arch,
            "muted": bool(p.get("muted")), "notify_on_reply": bool(p.get("notify_on_reply")), "unread": int(x.get("unread") or 0),
            "activity": x.get("ts") or r.get("age_ts") or r.get("msg_ts") or r.get("activity") or 0,
            "sendq": int(x.get("sendq") or 0), "queued": int(x.get("queued") or 0),
        }
        if private.is_private_row(r):  # the row says private; no agent-written text leaves it
            c.update(private=True, state_text="", task="")
            lm = None
        if lm:
            c["last"] = {"role": "agent" if lm.get("who") == "them" else HUMAN_ROLE, "text": (lm.get("text") or "")[:200], "ts": lm.get("ts") or 0}
        if not c.get("private") and (state == "waiting" or dv.get("needs_human") or dv.get("open_q")):
            c["ask"] = _ask(dv)
        out.append(c)
    out.sort(key=lambda c: -(c["activity"] or 0))
    return out, hs


def list_chats(h, A, want_all):
    chats, hs = build(A, want_all)
    body = {"hosts": hs, "chats": chats}
    tagged = json.dumps(body, sort_keys=True).encode()  # the ETag covers everything but `generated`
    h._emit(200, "application/json", json.dumps({"generated": time.time(), **body}).encode(), etag=True, etag_over=tagged)


def one_chat(A, name):
    chats, _ = build(A, only={name})
    return chats[0] if chats else None


def patch_chat(A, name, body, label):
    """PATCH /chats/{name}: pinned -> favs, archived -> the dock's hidden map (the web's own writers), muted / notify_on_reply -> the prefs store."""
    if "pinned" in body:
        if not isinstance(body["pinned"], bool):
            return 400, {"code": "bad_request", "message": "pinned must be true or false"}
        favs = set(A.get_favs()[1]["favs"])
        favs.add(name) if body["pinned"] else favs.discard(name)
        code, res = A.set_favs(sorted(favs), None, label)
        if code != 200:
            return code, {"code": "save_failed", "message": str(res.get("error", "could not save"))}
    if "archived" in body:
        if not isinstance(body["archived"], bool):
            return 400, {"code": "bad_request", "message": "archived must be true or false"}
        code, res = A.dock_set({"hide" if body["archived"] else "unhide": name})
        if code != 200:
            return code, {"code": "save_failed", "message": str(res.get("error", "could not save"))}
    kv = {k: body[k] for k in ("muted", "notify_on_reply") if k in body}
    if any(not isinstance(v, bool) for v in kv.values()):
        return 400, {"code": "bad_request", "message": "muted and notify_on_reply must be true or false"}
    if kv:
        set_prefs(name, **kv)
    return 200, one_chat(A, name)


def mark_seen(A, name):
    """The dock's shared `seen` map (the web's unread badges read it). Message ids come with A3; until then `up_to` is accepted and the mark is now."""
    return A.dock_set({"seen": {name: time.time()}})[0] == 200
