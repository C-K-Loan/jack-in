"""/api/v1: device pairing and bearer auth for the native apps (contract: cct-apps/contract/openapi.yaml).

Everything here sits behind the dash's NETWORK guard (proxy refusal, peer/owner check, Host). The app routes then need
`Authorization: Bearer <device token>`; the pairing-code route is for the web page and needs the full browser guard.
Only the sha256 of a token is stored; a token is never written to disk or to a log."""

import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
import sys
import urllib.parse

import apiv1_chats
import fleetgroups as dashgroups
import apiv1_inbox
import apiv1_media
import apiv1_msgs
import apiv1_send
import apiv1_stream
import apiv1_voice
import chat as dashchat
from srv.profile import public_host

HOME = os.path.expanduser("~")
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0 O 1 I lookalikes
CODE_LEN, CODE_TTL_S, MAX_OPEN_CODES = 8, 120, 3
FAIL_LIMIT, FAIL_WINDOW_S, BLOCK_S = 5, 60, 60
LAST_SEEN_EVERY_S = 60
BODY_MAX = 16384
# the device label after the `<human>@`: the human is CCT_HUMAN (chat.HUMAN_NAME), the same name `cct send` stamps
LABELS = {p: f"{dashchat.HUMAN_NAME}@{d}" for p, d in (("ios", "iphone-app"), ("android", "android-app"), ("desktop", "desktop-app"))}
DEV_ID_RE = re.compile(r"dev_[0-9a-f]{6,16}")
CODE_RE = re.compile(r"[A-Z2-9]{8}")

_now = time.time  # tests replace this
_L = threading.Lock()
_ST = {"codes": {}, "fails": [], "blocked_until": 0.0}  # codes: {code: expires_at}


def devices_path():
    return os.environ.get("CCT_DASH_DEVICES") or f"{HOME}/.cct/dash-devices.json"


def _load():
    try:
        with open(devices_path()) as f:
            d = json.load(f)
        return d["devices"] if isinstance(d.get("devices"), list) else []
    except (OSError, ValueError, AttributeError, KeyError):
        return []


def _save(devs):
    path = devices_path()
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"devices": devs}, f)
    os.replace(tmp, path)


def _public(d):
    """The contract's Device: never the hash."""
    out = {k: d[k] for k in ("id", "label", "platform", "device_name", "paired_at", "last_seen") if k in d}
    if d.get("revoked_at"):
        out["revoked_at"] = d["revoked_at"]
    return out


def _hash(tok):
    return hashlib.sha256(tok.encode()).hexdigest()


def _err(h, code, name, msg, extra=None):
    h._emit(code, "application/json", json.dumps({"ok": False, "error": {"code": name, "message": msg}}).encode(), extra=extra)


def _ok(h, obj, code=200):
    h._emit(code, "application/json", json.dumps(obj).encode())


def v1_device(h):
    """The paired device behind this request's bearer token, or None (missing, unknown or revoked). Bumps last_seen at most once a minute.
    A bearer request is the human acting from `device["label"]`."""
    auth = h.headers.get("Authorization", "")
    if not auth.lower().startswith("bearer "):
        return None
    given = _hash(auth[7:].strip())
    with _L:
        devs = _load()
        hit = None
        for d in devs:  # no early exit: constant time over the stored hashes
            if hmac.compare_digest(str(d.get("token_sha256", "")), given) and not d.get("revoked_at"):
                hit = d
        if hit is None:
            return None
        t = _now()
        if t - hit.get("last_seen", 0) >= LAST_SEEN_EVERY_S:
            hit["last_seen"] = t
            try:
                _save(devs)
            except OSError:
                pass
        return _public(hit)


def check_text(obj):
    """ValueError when a parsed JSON body holds text that cannot be written as UTF-8 (a lone surrogate): it would break a later file, argv or answer."""
    stack = [obj]
    while stack:
        x = stack.pop()
        if isinstance(x, str):
            x.encode()  # UnicodeEncodeError is a ValueError
        elif isinstance(x, dict):
            stack += x.keys()
            stack += x.values()
        elif isinstance(x, list):
            stack += x


def _body(h):
    try:
        n = int(h.headers.get("Content-Length", "0"))
        if not 0 < n <= BODY_MAX:
            return None
        b = json.loads(h.rfile.read(n))
        check_text(b)
        return b if isinstance(b, dict) else None
    except (ValueError, TypeError, RecursionError):  # RecursionError: a few thousand "[" nest too deep
        return None


def new_code():
    t = _now()
    with _L:
        codes = {c: e for c, e in _ST["codes"].items() if e > t}
        while len(codes) >= MAX_OPEN_CODES:  # the 4th drops the oldest
            codes.pop(min(codes, key=codes.get))
        code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LEN))
        codes[code] = t + CODE_TTL_S
        _ST["codes"] = codes
    return {"code": code, "expires_at": t + CODE_TTL_S, "qr": f"cctapp://pair?host={public_host()}&code={code}"}


def _pair(h):
    t = _now()
    with _L:
        if t < _ST["blocked_until"]:
            return _err(h, 429, "rate_limited", "too many wrong codes, wait a minute", {"Retry-After": str(BLOCK_S)})
    b = _body(h)
    if not b or not isinstance(b.get("code"), str) or not isinstance(b.get("platform"), str) or b["platform"] not in LABELS:
        return _err(h, 400, "bad_request", "need code, platform (ios|android|desktop) and device_name")
    name = str(b.get("device_name") or "")[:60]
    code = b["code"].strip()
    code = code.upper() if code.isascii() else ""  # upper() turns a long s or a dotless i into S or I
    with _L:
        hit = None
        if CODE_RE.fullmatch(code):  # a wrong format never reaches compare_digest (non-ASCII raises TypeError) and counts as a failed attempt
            for c, exp in _ST["codes"].items():
                if hmac.compare_digest(c, code) and exp > t:
                    hit = c
        if hit is None:
            _ST["fails"] = [x for x in _ST["fails"] if t - x < FAIL_WINDOW_S] + [t]
            if len(_ST["fails"]) >= FAIL_LIMIT:
                _ST["blocked_until"], _ST["fails"] = t + BLOCK_S, []
            return _err(h, 410, "code_invalid", "pairing code expired, already used or unknown")
        del _ST["codes"][hit]  # single use
        devs = _load()
        base = LABELS[b["platform"]]
        taken = {d.get("label") for d in devs if not d.get("revoked_at")}
        label, n = base, 1
        while label in taken:
            n += 1
            label = f"{base}-{n}"
        ids = {d.get("id") for d in devs}
        did = "dev_" + secrets.token_hex(4)
        while did in ids:
            did = "dev_" + secrets.token_hex(4)
        token = secrets.token_urlsafe(32)
        dev = {"id": did, "label": label, "platform": b["platform"], "device_name": name, "paired_at": t, "last_seen": t,
               "revoked_at": None, "token_sha256": _hash(token)}
        devs.append(dev)
        _save(devs)
    _ok(h, {"token": token, "device": _public(dev)})


def handle(h, method, path, build=""):
    """Serve one /api/v1 request. `h` is the dash handler (its _guard, _emit and headers are used)."""
    path = urllib.parse.urlsplit(path).path.rstrip("/")
    if path == "/api/v1/pair-codes":
        if method != "POST":
            return _err(h, 405, "method_not_allowed", "POST only")
        ok, why = h._guard(True)  # the web page: same-origin, JSON, X-Dash page token
        if ok and not sys.modules[type(h).__module__].browser_like(h.headers):  # a paired app speaks as the human: same check as his other routes
            ok, why = False, "pairing codes are made in the browser"
        if not ok:
            return _err(h, 403, "forbidden", why)
        return _ok(h, new_code())
    ok, why = h._guard(False)  # network part only: proxy refusal, peer/owner, Host
    if not ok:
        return _err(h, 403, "forbidden", why)
    if path == "/api/v1/pair":
        return _pair(h) if method == "POST" else _err(h, 405, "method_not_allowed", "POST only")
    web = False
    if path.startswith("/api/v1/devices") and h.headers.get("X-Dash", ""):
        # the web dash lists and revokes with its page token (same browser guard as pair-codes); it has no device token
        ok, why = h._guard(True)
        if not ok:
            return _err(h, 403, "forbidden", why)
        web = True
    dev = {"id": "web", "label": f"{dashchat.HUMAN_NAME}@web", "platform": "web", "paired_at": 0} if web else v1_device(h)
    if dev is None:
        return _err(h, 401, "unauthorized", "unknown or revoked device token")
    if path == "/api/v1/me" and method == "GET":
        return _ok(h, {"device": dev, "server": {"build": build, "features": ["pair", "devices"]}})
    if path == "/api/v1/devices" and method == "GET":
        with _L:
            return _ok(h, {"devices": [_public(d) for d in _load() if not d.get("revoked_at")]})
    m = re.fullmatch(r"/api/v1/devices/([^/]+)", path)
    if m and method == "DELETE":
        if not DEV_ID_RE.fullmatch(m.group(1)):
            return _err(h, 404, "not_found", "no such device")
        with _L:
            devs = _load()
            for d in devs:
                if d.get("id") == m.group(1) and not d.get("revoked_at"):
                    d["revoked_at"] = _now()
                    _save(devs)
                    return _ok(h, {"ok": True})
        return _err(h, 404, "not_found", "no such device")
    A = sys.modules[type(h).__module__]  # the dash module (app.py); apiv1_chats never imports it
    qs = urllib.parse.parse_qs(urllib.parse.urlsplit(h.path).query)
    if path == "/api/v1/chats" and method == "GET":
        return apiv1_chats.list_chats(h, A, (qs.get("all") or [""])[0] in ("1", "true"))
    if path == "/api/v1/groups" and method == "GET":
        return _ok(h, {"generated": time.time(), **dashgroups.build(A)})
    m = re.fullmatch(r"/api/v1/chats/([^/]+?)(/seen)?", path)
    if m and method in ("PATCH", "POST") and (method == "PATCH") == (m.group(2) is None):
        name = urllib.parse.unquote(m.group(1))
        if not A.FAV_NAME_RE.fullmatch(name) or name not in A.known_rows():
            return _err(h, 404, "not_found", "no such chat")
        b = _body(h) if method == "PATCH" or m.group(2) else {}
        if b is None:
            return _err(h, 400, "bad_request", "send a JSON object")
        if m.group(2):
            return _ok(h, {"ok": True}) if apiv1_chats.mark_seen(A, name) else _err(h, 503, "save_failed", "could not save the read mark")
        code, res = apiv1_chats.patch_chat(A, name, b, dev["label"])
        return _ok(h, res) if code == 200 else _err(h, code, res["code"], res["message"])
    m = re.fullmatch(r"/api/v1/chats/([^/]+)/messages", path)
    if m and method == "GET":
        name = urllib.parse.unquote(m.group(1))
        if not A.FAV_NAME_RE.fullmatch(name):
            return _err(h, 404, "not_found", "no such chat")
        try:
            lim = int((qs.get("limit") or ["60"])[0])
        except ValueError:
            return _err(h, 400, "bad_request", "limit must be a number")
        code, res = apiv1_msgs.page(A, name, (qs.get("after") or [None])[0], (qs.get("before") or [None])[0], lim)
        if code == 200:
            return _ok(h, res)
        return _err(h, code if code in (404, 503) else 502, "not_found" if code == 404 else "unavailable", str(res.get("error") or "chat unavailable"))
    m = re.fullmatch(r"/api/v1/media/([A-Za-z0-9._-]{1,120})", path)
    if m and method == "GET":
        return apiv1_msgs.serve_media(h, A, m.group(1), _err)
    if path == "/api/v1/stream" and method == "GET":
        return apiv1_stream.serve(h, A, dev, qs)
    m = re.fullmatch(r"/api/v1/stream/(st_[0-9a-f]{8})/watch", path)
    if m and method == "POST":
        b = _body(h)
        names = b.get("names") if b else None
        if not isinstance(names, list) or len(names) > apiv1_stream.MAX_WATCH or not all(isinstance(n, str) and A.FAV_NAME_RE.fullmatch(n) for n in names):
            return _err(h, 400, "bad_request", f"names must be a list of at most {apiv1_stream.MAX_WATCH} chat names")
        if not apiv1_stream.HUB.set_watch(A, m.group(1), dev["id"], names):
            return _err(h, 404, "not_found", "stream gone; reconnect")
        return _ok(h, {"ok": True})
    # ---- A5/A6 (send, media upload) ---- one block; keep other dispatch lines out of it
    if apiv1_send.dispatch(h, A, dev, method, path) or apiv1_media.dispatch(h, A, dev, method, path):
        return
    # ---- end A5/A6 ----
    m = re.fullmatch(r"/api/v1/hosts/([^/]+)/wake", path)
    if m and method == "POST":
        code, res = apiv1_chats.wake(A, urllib.parse.unquote(m.group(1)), dev["label"])
        return _ok(h, res, code) if code == 202 else _err(h, code, res["code"], res["message"])
    # ---- A8 inbox (kept in one block so the send / upload routes merge cleanly) ----
    if path == "/api/v1/inbox" and method == "GET":
        return apiv1_inbox.serve_list(h, A)
    m = re.fullmatch(r"/api/v1/inbox/([^/]+)/(answer|done)", path)
    if m and method == "POST":
        iid = urllib.parse.unquote(m.group(1))
        if not re.fullmatch(r"[A-Za-z0-9._:@=-]{1,200}", iid):
            return _err(h, 404, "not_found", "no such inbox item")
        if m.group(2) == "done":
            code, res = apiv1_inbox.done(A, dev, iid)
        else:
            b = _body(h)
            if b is None:
                return _err(h, 400, "bad_request", "send a JSON object")
            code, res = apiv1_inbox.answer(A, dev, iid, b)
        return _ok(h, res, code) if code in (200, 202) else _err(h, code, res["error"]["code"], res["error"]["message"])
    # ---- end A8 ----
    # ---- A7 voice ----
    if path == "/api/v1/voice":
        return apiv1_voice.handle(h, A, _err, _ok) if method == "POST" else _err(h, 405, "method_not_allowed", "POST only")
    # ---- end A7 ----
    return _err(h, 404, "not_found", "no such route")
