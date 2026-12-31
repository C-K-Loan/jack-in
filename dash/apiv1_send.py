"""/api/v1 send (A5): POST /chats/{name}/send, GET /sends/{client_id}, and the `send.status` stream event.
It reuses the dash's own async send queue (send_message(asyncmode=True): _SENDQ / _SENDJOBS, one worker per target, the same `cct send` path and audit) and only adds
an idempotency map client_id -> send job id (24 h, persisted), the status mapping to the contract's SendStatus, and a hook when a job finishes. `A` is the dash module."""

import json
import os
import re
import sys
import threading
import time

HOME = os.path.expanduser("~")
CID_RE = re.compile(r"[A-Za-z0-9_-]{8,64}")
KEEP_S = 86400.0
MAX_MEDIA = 10
RC_STATUS = {0: "delivered", 5: "unconfirmed", 9: "queued_host", 3: "not_delivered", 2: "blocked", 6: "contested", 4: "needs_login", 8: "held"}
def _body(h):
    return sys.modules["apiv1"]._body(h)  # lazy: apiv1 imports this module


def _err(*a):
    return sys.modules["apiv1"]._err(*a)


def _ok(*a):
    return sys.modules["apiv1"]._ok(*a)


_L = threading.RLock()
_ST = {"map": None, "installed": False}  # map: client_id -> {"sid", "name", "t", "final"}


def store_path():
    return os.environ.get("CCT_DASH_V1_SENDS") or f"{HOME}/.cct/dash-v1-sends.json"


def _load():
    if _ST["map"] is None:
        try:
            with open(store_path()) as f:
                d = json.load(f)
            _ST["map"] = d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            _ST["map"] = {}
    return _ST["map"]


def _save():
    m = _load()
    now = time.time()
    for k in [k for k, v in m.items() if now - v.get("t", 0) > KEEP_S]:
        m.pop(k)
    p = store_path()
    try:
        os.makedirs(os.path.dirname(p), mode=0o700, exist_ok=True)
        tmp = f"{p}.{os.getpid()}.{threading.get_ident()}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(m, f)
        os.replace(tmp, p)
    except OSError:
        pass


def _status(A, cid, rec):
    """The SendStatus of one remembered send, from its job in the dash's queue (or the final status we stored)."""
    base = {"client_id": cid, "ts": time.time()}
    if rec.get("final"):
        return {**rec["final"], "client_id": cid}
    with A._SEND_LOCK:
        job = A._SENDJOBS.get(rec.get("sid") or "")
        j = dict(job) if job else None
    if j is None:  # the dash restarted while it was being delivered: it may have landed, never resend
        return {**base, "status": "unconfirmed", "label": "the dashboard restarted while this was being sent: check the agent, do not resend"}
    if j["state"] != "done":
        return {**base, "status": "accepted", "label": "waking the agent and sending" if j.get("waking") else "queued, sending"}
    res = j.get("result") if isinstance(j.get("result"), dict) else {}
    rc = res.get("rc")
    if res.get("parked") and res.get("ok"):
        status = "parked"
    elif rc is None or rc == 124:  # `cct send` timed out (or the dash errored mid-send): the text may have been typed, so never "failed", never resend
        status = "unconfirmed"
    else:
        status = RC_STATUS.get(rc, "failed")
    out = {**base, "status": status, "label": str(res.get("label") or res.get("error") or ""), "ts": j.get("t") or base["ts"]}
    if isinstance(rc, int):
        out["rc"] = rc
    return out


def _on_done(A, job):
    """Called by the dash when a send job finishes: store the final status and tell the streams."""
    with _L:
        m = _load()
        cid = next((k for k, v in m.items() if v.get("sid") == job.get("id")), None)
        if not cid:
            return
        st = _status(A, cid, {"sid": job.get("id")})
        m[cid]["final"] = st
        _save()
    import apiv1_stream

    apiv1_stream.HUB.emit("send.status", st)


def install(A):
    if not _ST["installed"]:
        _ST["installed"] = True
        A.SEND_HOOKS.append(lambda job: _on_done(A, job))


def _media_lines(A, ids, name=""):
    """[screenshot: path] lines for upload ids, or (None, why). A chat on another host gets the path of the copy on that host (made at upload time, else now)."""
    import apiv1_media
    import apiv1_msgs

    rm = A.REMOTE_NAME_RE.fullmatch(name or "")
    out = []
    for mid in ids:
        m = apiv1_msgs.UP_ID_RE.fullmatch(mid) if isinstance(mid, str) else None
        p = apiv1_msgs._upload_file(A, m.group(1)) if m else None
        if not p:
            return None, "unknown media id"
        if rm:
            p, why = apiv1_media.remote_path(A, mid, rm.group(1), p)
            if p is None:
                return None, f"could not copy the image to {rm.group(1)}: {why}"
        out.append(f"[screenshot: {p}]")
    return out, ""


def send(h, A, dev, name, b, park=False):
    install(A)
    cid, text = b.get("client_id"), b.get("text")
    if not isinstance(cid, str) or not CID_RE.fullmatch(cid) or not isinstance(text, str):
        return _err(h, 400, "bad_request", "client_id (8-64 chars A-Z a-z 0-9 _ -) and text are required")
    media = b.get("media") or []
    if not isinstance(media, list) or len(media) > MAX_MEDIA:
        return _err(h, 400, "bad_request", f"media must be a list of at most {MAX_MEDIA} ids")
    lines, why = _media_lines(A, media, name)
    if lines is None:
        return _err(h, 400 if why == "unknown media id" else 502, "bad_request" if why == "unknown media id" else "copy_failed", why)
    full = (text.strip() + (" " if text.strip() and lines else "") + " ".join(lines)) if lines else text
    slug = dev["label"].split("@", 1)[-1]
    device = A.browser_device({"device_override": slug}, {})
    with _L:  # one lock over check + enqueue: two requests with the same client_id can never both send
        m = _load()
        if cid in m:
            return _ok(h, _status(A, cid, m[cid]), 202)
        code, res = A.send_message(name, full, False, True, park, asyncmode=True, device=device)
        if code != 202:
            err = ("duplicate" if res.get("dup") else "host_unreachable" if res.get("unreachable") else "stopped" if res.get("stopped") else "loading" if res.get("loading")
                   else "not_found" if code == 404 else "bad_request" if code == 400 else "send_refused")
            return _err(h, code if code in (400, 404, 409, 429, 503) else 502, err, str(res.get("error") or "not sent"))
        m[cid] = {"sid": res.get("send_id"), "name": name, "t": time.time()}
        _save()
        st = _status(A, cid, m[cid])
    if b.get("voice_clip"):
        A.VNOTES.sent(name, b["voice_clip"], full)  # the dictated text's chat row gets its voice bubble, as /api/send does with `voice`
    return _ok(h, st, 202)


def dispatch(h, A, dev, method, path):
    """The A5 routes. True when handled."""
    m = re.fullmatch(r"/api/v1/chats/([^/]+)/send", path)
    if m and method == "POST":
        import urllib.parse

        name = urllib.parse.unquote(m.group(1))
        if not A.FAV_NAME_RE.fullmatch(name):
            _err(h, 404, "not_found", "no such chat")
            return True
        b = _body(h)
        if b is None:
            _err(h, 400, "bad_request", "send a JSON object")
            return True
        send(h, A, dev, name, b)
        return True
    m = re.fullmatch(r"/api/v1/sends/([A-Za-z0-9_-]{8,64})", path)
    if m and method == "GET":
        install(A)
        with _L:
            rec = _load().get(m.group(1))
            st = _status(A, m.group(1), rec) if rec else None
        _ok(h, st) if st else _err(h, 404, "not_found", "unknown client_id")
        return True
    return False
