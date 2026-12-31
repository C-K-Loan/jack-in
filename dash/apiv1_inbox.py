"""/api/v1 inbox and permission prompts (A8): the human's open items for the phone, from the same sources the web Inbox reads.

Items come from the memoised state payload (`A.state_payload()["inbox"]`: the inbox store with the agents' Q / REVIEW / HARD segments, FYIs, typed items) and
`A.prompts_view()` (agents waiting on a permission prompt). Nothing here walks disks, ssh or tmux. Answers reuse the web's own functions
(`answer_questions`, `answer_prompt`) so the send path, the lifecycle store and the engine close stay one implementation. `A` is the dash module, passed in."""

import hashlib
import json
import os
import re
import threading
import time

import apiv1_stream
import chat as dashchat

KINDS = ("q", "review", "hard", "fyi")  # the web's `nudge` (and anything unknown) shows as fyi
TEXT_MAX = 20000
CID_RE = re.compile(r"[A-Za-z0-9._:-]{8,80}")
RV_ID_RE = re.compile(r"rv-([0-9a-f]{12})-(\d{1,2})")
PROMPT_ID_RE = re.compile(r"pr-([0-9a-f]{8})-([0-9a-f]{8,64})")
ANSWER_WAIT_S = 200.0  # the web's answer worker may run several `cct send`s of up to 150 s each
KEEP_S, KEEP_MAX = 86400.0, 2000
RC_STATUS = {0: "delivered", 5: "unconfirmed", 9: "queued_host", 3: "not_delivered", 2: "blocked", 6: "contested", 4: "needs_login", 8: "held"}
_L = threading.Lock()
_SENDS = {}  # client_id -> {"t", "item", "code", "body": the HTTP answer, "status": the latest SendStatus}; mirrored to store_path() so a restart never re-sends
_LOADED = [False]


def store_path():
    return os.environ.get("CCT_DASH_V1_INBOX_SENDS") or os.path.expanduser("~/.cct/dash-v1-inbox-sends.json")


def _load():
    """Caller holds _L. Read once per process. An entry still `accepted` was in flight when the dash stopped: it may or may not have reached the agent, so it
    reports unconfirmed and is never sent again."""
    if _LOADED[0]:
        return
    _LOADED[0] = True
    try:
        with open(store_path()) as f:
            d = json.load(f)
    except (OSError, ValueError):
        return
    for cid, v in (d.items() if isinstance(d, dict) else []):
        if isinstance(v, dict) and isinstance(v.get("status"), dict) and isinstance(v.get("t"), (int, float)):
            if v["status"].get("status") == "accepted":
                v["status"] = {**v["status"], "status": "unconfirmed", "label": "the dashboard restarted while this was being sent: check the agent, do not resend"}
                if v.get("code") == 202:
                    v["body"] = v["status"]
            _SENDS[cid] = v


def _save():
    """Caller holds _L. Atomic, 0600, best effort."""
    p = store_path()
    tmp = f"{p}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        os.makedirs(os.path.dirname(p), mode=0o700, exist_ok=True)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(_SENDS, f)
        os.replace(tmp, p)
    except OSError:
        pass


def _h(s):
    return hashlib.sha1(str(s).encode()).hexdigest()


def _dev_ctx(dev):
    label = dev.get("label") or f"{dashchat.HUMAN_NAME}@app"
    return {"device": label.split("@")[-1][:20] or "app", "sender": label}


# ---- items -----------------------------------------------------------------------------------------------------------------
def review_media_id(item_id, k):
    return f"rv-{_h(item_id)[:12]}-{k}"


def _artifact(A, rec, item_id):
    """The first attachment the web would preview (same review_file safety checks), as {url, mime, title}; the other ones ride in `artifacts`."""
    out = []
    for k in range(min(len(rec.get("files") or []), 8)):
        path, _kind, ctype, _cap, err = A.review_file(rec, k)
        if err:
            continue
        out.append({"url": f"/api/v1/media/{review_media_id(item_id, k)}", "mime": ctype, "title": os.path.basename(path)})
    return out


def map_inbox(A, iid, rec):
    kind = rec.get("kind")
    it = {"id": iid, "kind": kind if kind in KINDS else "fyi", "name": str(rec.get("name") or ""), "fleet": str(rec.get("fleet") or ""),
          "text": str(rec.get("text") or ""), "created": float(rec.get("first_seen") or time.time())}
    if kind == "hard" and rec.get("on"):
        it["on"] = str(rec["on"])
    if kind == "review":
        arts = _artifact(A, rec, iid)
        if arts:
            it["artifact"] = arts[0]
            if len(arts) > 1:
                it["artifacts"] = arts
    return it


def prompt_id(r):
    return f"pr-{_h(r['target'])[:8]}-{(r.get('hash') or _h(r.get('tail')))[:12]}"


def map_prompt(r):
    now = time.time()
    it = {"id": prompt_id(r), "kind": "prompt", "name": r["target"], "text": (r.get("tail") or "")[-1500:],
          "created": float(r.get("since") or (now - float(r.get("age_s") or 0))),
          "options": [{"id": str(o["n"]), "label": o["label"]} for o in r.get("options") or []],
          "multi": bool(r.get("multi"))}
    if r.get("free_text"):
        it["free_text"] = True
    if r.get("secret"):
        it["secret"] = True  # the app must send the user to the terminal: the server refuses text for a secret prompt
    return it


def items(A):
    """Prompts first (an agent is stuck on them), then the inbox in the web's own order. Open items only (not snoozed, not answered)."""
    out = [map_prompt(r) for r in (A.prompts_view().get("rows") or []) if r.get("hash") or r.get("tail")]
    inbox = (A.state_payload().get("inbox") or {}).get("items") or []
    out += [map_inbox(A, x["id"], x) for x in inbox if x.get("status") == "open"]
    return out


def serve_list(h, A):
    body = json.dumps({"items": items(A)}).encode()
    h._emit(200, "application/json", body, etag=True)


# ---- review artifacts through the media route --------------------------------------------------------------------------------
def review_media(A, mid):
    """(bytes, mime) for an opaque `rv-<hash>-<k>` id, or None. The file path comes from the stored item (never the client) and goes through the web's review_file."""
    m = RV_ID_RE.fullmatch(mid or "")
    if not m:
        return None
    k = int(m.group(2))
    for src in (A.load_inbox_store(), A.load_saved()):
        for iid, rec in src.items():
            if rec.get("kind") == "review" and _h(iid)[:12] == m.group(1):
                path, kind, ctype, cap, err = A.review_file(rec, k)
                if err:
                    return None
                try:
                    size = os.path.getsize(path)
                    if kind not in ("md", "txt") and size > cap:
                        return None
                    with open(path, "rb") as f:
                        return f.read(cap if kind in ("md", "txt") else size), ctype
                except OSError:
                    return None
    return None


# ---- answers -----------------------------------------------------------------------------------------------------------------
def _status(cid, st, label="", rc=None):
    d = {"client_id": cid, "status": st, "ts": time.time()}
    if label:
        d["label"] = label[:300]
    if rc is not None:
        d["rc"] = rc
    return d


def _prune():
    _load()
    t = time.time()
    for k in [k for k, v in _SENDS.items() if t - v["t"] > KEEP_S]:
        _SENDS.pop(k, None)
    while len(_SENDS) > KEEP_MAX:
        _SENDS.pop(next(iter(_SENDS)))


def lookup(cid):
    """The latest SendStatus of an inbox answer by client_id, or None (for GET /sends/{client_id} to fall back on)."""
    with _L:
        _load()
        v = _SENDS.get(cid)
        return dict(v["status"]) if v else None


def _set(cid, st):
    with _L:
        v = _SENDS.get(cid)
        if v:
            v["status"] = st
            if v["code"] == 202:
                v["body"] = st
            _save()
    apiv1_stream.HUB.emit("send.status", st)


def _map_answer_result(cid, res):
    """A finished web answer job -> SendStatus. One item, one asker: look at that asker's send result."""
    r = next(iter((res.get("results") or {}).values()), {}) if isinstance(res, dict) else {}
    if r.get("ok") and r.get("parked"):
        return _status(cid, "parked", r.get("label") or "held until the agent wakes", r.get("rc"))
    rc = r.get("rc")
    if isinstance(rc, int) and rc in RC_STATUS:
        return _status(cid, RC_STATUS[rc], r.get("label") or r.get("error") or "", rc)
    if r.get("ok"):
        return _status(cid, "delivered", r.get("label") or "", rc)
    return _status(cid, "failed", str(r.get("error") or r.get("label") or "the answer was not sent"), rc if isinstance(rc, int) else None)


def _watch_job(A, cid, aid):
    end = time.time() + ANSWER_WAIT_S
    while time.time() < end:
        code, res = A.answer_status(aid)
        if code == 404:
            break
        if res.get("state") == "done":
            return _set(cid, _map_answer_result(cid, res.get("result") or {}))
        time.sleep(0.5)
    _set(cid, _status(cid, "unconfirmed", "no answer from the send worker; look at the agent before answering again"))


def _reserve(cid, item_id):
    """First call with this client_id reserves it and returns None; a repeat returns the stored (code, body)."""
    with _L:
        _prune()
        v = _SENDS.get(cid)
        if v:
            return v["code"], v["body"]
        st = _status(cid, "accepted")
        _SENDS[cid] = {"t": time.time(), "item": item_id, "code": 202, "body": st, "status": st}
        _save()  # before the send starts: a crash after this point reports unconfirmed, never a second send
    return None


def _finish(cid, code, body):
    with _L:
        v = _SENDS.get(cid)
        if v:
            v["code"], v["body"] = code, body
            _save()


def _err(code, name, msg):
    return code, {"ok": False, "error": {"code": name, "message": msg}}


def answer(A, dev, item_id, b):
    """-> (http code, body). 202 + SendStatus, or the contract's error shape."""
    if not isinstance(b, dict) or not isinstance(b.get("client_id"), str) or not CID_RE.fullmatch(b["client_id"]):
        return _err(400, "bad_request", "need client_id (8 to 80 characters: letters, digits, . _ : -)")
    cid = b["client_id"]
    pm = PROMPT_ID_RE.fullmatch(item_id)
    if pm:
        return _answer_prompt(A, dev, cid, item_id, pm, b)
    text = b.get("text")
    if not isinstance(text, str) or not text.strip() or len(text) > TEXT_MAX:
        return _err(400, "bad_request", f"text must be 1 to {TEXT_MAX} characters")
    rec = A.load_inbox_store().get(item_id)
    with _L:
        _load()
        known = cid in _SENDS
    if not known and (not rec or rec.get("status") not in ("open", "snoozed")):
        return _err(404, "not_found", "no such open inbox item")
    first = _reserve(cid, item_id)
    if first:
        return first
    code, res = A.answer_questions({"mode": "each", "items": [{"id": item_id, "answer": text}]}, human=True, asyncmode=True, device=_dev_ctx(dev))
    if code != 202 or not res.get("answer_id"):
        with _L:
            _SENDS.pop(cid, None)  # nothing was sent: the app may try again with the same client_id
            _save()
        bad = code == 400
        return _err(400 if bad else 502, "bad_request" if bad else "unavailable", str(res.get("error") or "could not start the answer"))
    threading.Thread(target=_watch_job, args=(A, cid, res["answer_id"]), daemon=True, name="v1-inbox-answer").start()
    return 202, _status(cid, "accepted")


def _answer_prompt(A, dev, cid, item_id, pm, b):
    row = next((r for r in A.prompts_view().get("rows") or [] if prompt_id(r) == item_id), None)
    if row is None:
        with _L:
            _load()
            prior = _SENDS.get(cid)
        if prior:
            return prior["code"], prior["body"]
        same = [r for r in A.prompts_view().get("rows") or [] if _h(r["target"])[:8] == pm.group(1)]
        if same:
            return _err(409, "prompt_moved", "the prompt changed on screen; read it again")
        return _err(404, "not_found", "that prompt is gone")
    pick, text = b.get("pick"), b.get("text")
    req = {"name": row["target"], "hash": row["hash"]}
    if pick is not None:
        ok = {str(o["n"]) for o in row["options"]}
        if not (isinstance(pick, list) and pick and len(pick) <= 40 and all(isinstance(p, str) and p in ok for p in pick)) or (len(pick) > 1 and not row["multi"]):
            return _err(400, "bad_request", "pick must be option ids of this prompt (several only if it allows multiple)")
        req["picks"] = [int(p) for p in pick]
    elif isinstance(text, str):
        req["text"] = text
    else:
        return _err(400, "bad_request", "send pick (option ids) or text")
    first = _reserve(cid, item_id)
    if first:
        return first
    code, res = A.answer_prompt(req, True, device=_dev_ctx(dev))
    err = str(res.get("error") or "")
    if code == 200 and res.get("ok"):
        st = _status(cid, "delivered", "pressed on the agent's screen")
        out = (202, st)
    elif code == 200:  # cct answer timed out: it may or may not have pressed
        st = _status(cid, "unconfirmed", err or "look at the agent before pressing again")
        out = (202, st)
    elif code == 409:
        st = _status(cid, "failed", err or "the screen moved")
        out = _err(409, "prompt_moved", err or "the prompt changed on screen; read it again")
    elif code in (400, 403):
        st = _status(cid, "blocked", err)
        out = _err(code, "secret_prompt" if res.get("secret") else ("bad_request" if code == 400 else "forbidden"), err or "refused")
    else:
        st = _status(cid, "failed", err)
        out = _err(502, "unavailable", err or "could not answer the prompt")
    _finish(cid, *out)
    with _L:
        if cid in _SENDS:
            _SENDS[cid]["status"] = st
            _save()
    if out[0] == 202:
        apiv1_stream.HUB.emit("send.status", st)
    return out


def done(A, dev, item_id):
    if PROMPT_ID_RE.fullmatch(item_id):
        return _err(400, "bad_request", "a prompt is answered, not dismissed")
    rec = A.load_inbox_store().get(item_id)
    if not rec or rec.get("status") not in ("open", "snoozed"):
        return _err(404, "not_found", "no such open inbox item")
    code, res = A._answer_questions({"mode": "mark", "ids": [item_id]}, True, _dev_ctx(dev))
    if code != 200:
        return _err(404 if code == 400 else 502, "not_found" if code == 400 else "unavailable", str(res.get("error") or "could not dismiss"))
    return 200, {"ok": True}
