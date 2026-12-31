"""srv.embed: the chat widget: one private app shows the chat of one agent in an iframe.

GET  /widget.js                      the script an app loads; static, no token and no name in it
GET  /embed?agent=A&app=ORIGIN       the chat page, for a pair that is on the list (`cct widget`, cct/widget.py)
GET  /embed/open?agent=A             the same page on its own, for an agent that is on the list: the phone, a bookmarklet, a share menu
GET  /api/widget-apps                app -> agent, for the server of a start page
GET  /embed/api/img                  a picture of this chat; POST /embed/api/upload takes one
GET  /embed/api/chat, /send-status   what the page reads; an unchanged chat is held until it changes (at most HOLDS at once)
POST /embed/api/wake                 the human started to type to an agent that sleeps (the dash's prewake)
POST /embed/api/transcribe           the sound of the mic button -> words for the box (`--mic` entries only); nothing is kept or sent
POST /embed/api/send                 a message, through the dash's normal send queue (apiv1_send -> send_message)

The browser keeps the app out: the page is of another origin, and `frame-ancestors` names the one app that may show it.
The page gets a token of its own that opens /embed/api/ only, never the dash's token. No request names an agent: the
agent is the one of the token's entry, and the list is read again on every request, so `cct widget rm`, a changed fleet
or a fleet made private cuts an open widget at once.

app.py has run its `_guard` before `get`; `post` runs it itself.
"""

import base64
import collections
import functools
import hashlib
import hmac
import html
import json
import os
import re
import secrets
import threading
import time
import unicodedata
import urllib.parse

from srv import cctnames  # (also puts the repo root on the path)

import apiv1_msgs
import apiv1_send
from cct import widget
from cct.config import Config

FILES = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "embed")
A_HUMAN = cctnames.human_name()
SECRET = secrets.token_bytes(32)  # per boot: a restart ends every open page's token, and the page reloads itself
TEXT_MAX, BODY_MAX = 20_000, 131_072
SENDS, SENDS_S = 12, 60.0  # per app
HOLDS = threading.BoundedSemaphore(8)  # of the dash's 64 connections; the next page polls without a hold
URL_MAX, TITLE_MAX, SELECTION_MAX = 2_000, 200, 4_000
UPLOAD_MAX, UPLOADS, UPLOADS_S, PICTURES = 5 * 1024 * 1024, 20, 600.0, 4  # bytes of one; per app in 10 minutes; per message
CID = re.compile(r"[A-Za-z0-9]{16,32}")
HOST = re.compile(r"[A-Za-z0-9.-]+(:[0-9]{1,5})?")
SHOT = re.compile(r"\[screenshot:\s*([^\]\n]*?)\s*\]")
MARK = re.compile(r"\[(?=\s*(?:screenshot|from|page context|end of page context)\b)", re.I)  # what cct or this file writes itself
AT = re.compile(r"(?<![^\W_])@")  # an engine reads "@path" as "attach this file"; the @ of a mail address stays. embed.js has both rules for a link's text
SOUND_MAX = 10 * 1024 * 1024  # the request of one recording: the page stops it after 5 minutes
SOUNDS, SOUNDS_S = 10, 60.0  # per app
TRANSCRIBING = threading.BoundedSemaphore(2)  # at once, for all widgets
OPEN = "Page"  # the label of the page on its own; no app can have it, theirs are lower case
NO_SNIFF = {"X-Content-Type-Options": "nosniff"}
_SENT: dict = {}  # (what, app, agent) -> the times of its last sends or uploads
_PICTURES: collections.OrderedDict = collections.OrderedDict()  # upload id -> the (app, agent) whose page sent it
_LOCK = threading.Lock()


def frame_ancestors(value):
    """Who may frame the dash's own pages: CCT_DASH_FRAME_LOCK is `on` (default: only the dash) or ONE https origin beside it.
    Everything else is `on`: a value nobody meant opens nothing."""
    return f"'self' {value}" if widget.ORIGIN_RE.fullmatch(value) else "'self'"


def stranger(h, A):
    """Why this request is not from the owner, or "". Asked in every CCT_DASH_PEER_CHECK mode, `log` lets everybody through.

    Under the front's public name only the front may ask, over loopback, and it must name the real client: without that
    the front's own address would pass as the owner's device, and everybody who reaches the front with it.
    """
    if h.headers.get("Host", "").rsplit(":", 1)[0].lower() in A.PRIVATE_NAMES:
        if h.client_address[0] not in A.LOOPBACK_ADDRS:
            return "the front must reach the dashboard over loopback"
        if not h.headers.get("X-Cct-Peer", "").strip():
            return "the front does not name the client (X-Cct-Peer)"
    return "" if A.peer_is_owner(h) else "only for the owner's own devices"


def row_of(A, app):
    """The agent's row while this entry may be shown, else None: gone, moved to another fleet, or private."""
    row = A.known_rows().get(app.agent)
    if not row or row.get("fleet") != app.fleet or A.dashprivate.is_private_row(row):
        return None
    return row


def alone(app):
    """The entry of /embed/open for this app's agent."""
    return app._replace(origin="", label=OPEN, added=0, ids=("", ""), mic=False)


def device_of(app):
    """What marks a message as sent from here, after the human's name."""
    return f"{app.label}-widget" if app.origin else "open-page"


def token(app):
    """Names the entry, not the agent behind it: who has the name now is checked per send."""
    text = json.dumps(["embed", app.origin, app.label, app.agent, app.fleet, app.added, app.mic])
    return hmac.new(SECRET, text.encode(), hashlib.sha256).hexdigest()


def by_token(h):
    """The entry whose token this request shows, or None. The entries are the current ones. The page on its own has one
    too, without an origin: it lasts as long as any app may show that agent."""
    shown = h.headers.get("X-Embed", "").encode()
    found = None
    for app in widget.read(Config.from_env())[0]:
        for one in (app, alone(app)):
            if hmac.compare_digest(token(one).encode(), shown):
                found = one
    return found


def _file(name):
    with open(os.path.join(FILES, name), encoding="utf-8") as fh:
        return fh.read()


def _hash(text):
    return "'sha256-" + base64.b64encode(hashlib.sha256(text.encode()).digest()).decode() + "'"


@functools.lru_cache(maxsize=1)
def parts():
    """(script, style, the CSP's hash of each). Read once per boot."""
    script, style = _file("embed.js"), _file("embed.css")
    return script, style, _hash(script), _hash(style)


def answer(app, row, same, host):
    """(headers, body) of the chat page."""
    script, style, script_hash, style_hash = parts()
    boot = {
        "token": token(app),
        "agent": app.agent,
        "app": app.origin,
        "ids": _ids(row),
        "renewed": "" if same else str(row.get("started") or "")[:10] or "an unknown day",
        "max": TEXT_MAX,
        "pictures": PICTURES,
        "mic": app.mic,
    }
    frame = app.origin or "'none'"
    csp = (
        f"default-src 'none'; script-src {script_hash}; style-src {style_hash}; img-src blob:; "
        f"connect-src http://{host}/embed/api/ https://{host}/embed/api/; base-uri 'none'; form-action 'none'; "
        f"frame-ancestors {frame}; require-trusted-types-for 'script'; trusted-types 'none'; "
        "sandbox allow-scripts allow-same-origin allow-popups allow-popups-to-escape-sandbox"
    )
    body = (
        '<!doctype html><html lang="en"><head><meta charset="utf-8"><title>chat</title>'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f'<style>{style}</style></head><body data-boot="{html.escape(json.dumps(boot))}">'
        f"<script>{script}</script></body></html>"
    )
    headers = {
        **NO_SNIFF,
        "Content-Security-Policy": csp,
        "Referrer-Policy": "no-referrer",
        "Permissions-Policy": f"camera=(), microphone=({'self' if app.mic else ''}), geolocation=()",  # the wall: no mark, no microphone
    }
    return headers, body.encode()


def _ids(row):
    return [str(row.get("cct_uuid") or ""), str(row.get("mapping_uuid") or "")]


def _say(h, code, obj):
    h._emit(code, "application/json", json.dumps(obj).encode(), "no-store", extra=NO_SNIFF)


def _no(h, code, name, text):
    _say(h, code, {"ok": False, "error": {"code": name, "message": text}})


def _page(h, A, path):
    q = urllib.parse.parse_qs(urllib.parse.urlsplit(h.path).query)
    origin, agent = (q.get("app") or [""])[0], (q.get("agent") or [""])[0]
    app = next((a for a in widget.read(Config.from_env())[0] if a.agent == agent and (path == "/embed/open" or a.origin == origin)), None)
    ids = app.ids if app else ()
    if app and path == "/embed/open":
        app = alone(app)
    row = row_of(A, app) if app else None
    host = h.headers.get("Host", "")
    if row is None or not HOST.fullmatch(host):
        return _no(h, 404, "not_found", "this app may not show this chat (cct widget ls)")
    headers, body = answer(app, row, A._same_identity(ids, _ids(row)), host)
    return h._emit(200, "text/html; charset=utf-8", body, "no-store", extra=headers)


def _key(app, name):
    """Opens one picture of this agent's chat."""
    return hmac.new(SECRET, json.dumps(["picture", app.agent, app.fleet, name]).encode(), hashlib.sha256).hexdigest()


def rows(app, items):
    """The human's own messages and the agent's answers. Tool rows, notes and other agents' messages stay in the dash:
    a peer's message can come from a private fleet."""
    out = []
    for it in items:
        mine = it.get("role") == "user" or (it.get("role") == "peer" and bool(it.get("human_cli")))
        if mine or it.get("role") == "assistant":
            text = str(it.get("text") or "")
            names = [os.path.basename(p) for p in SHOT.findall(text)] if mine else []
            shown = [{"f": n, "k": _key(app, n)} for n in names if apiv1_msgs.UP_NAME_RE.fullmatch(n)]
            out.append({"id": str(it.get("id")), "ts": it.get("ts"), "me": mine, "text": SHOT.sub("", text).strip() if len(shown) == len(names) > 0 else SHOT.sub("[image]", text), "pictures": shown})
    return out


def _state(A, app, got):
    """One word for what the agent does. Its screen, which this is read from, is never shown here."""
    if not got.get("live"):
        if got.get("wakes_on_send"):
            return "asleep"
        return "stopped" if A._human_stopped(app.agent) else "away"  # away: its host does not answer; a send waits for it
    working = (got.get("live_now") or {}).get("spinner") or (got.get("state") or {}).get("state") == "working"
    return "working" if working else "ready"


def _read(h, A, app, since, shown):
    """The chat's payload, held while nothing changes when there is a place left for that. `shown` is the state the page
    shows: a change between two requests is no change for the hold, so a page that shows an old one is answered at once."""
    code, got = A.chat_payload(app.agent, since=since)
    if not since or code != 200 or not got.get("unchanged"):
        return code, got
    if _state(A, app, got) != shown:
        return code, {**got, "held": True}
    if not HOLDS.acquire(blocking=False):
        return code, got
    try:
        return A.chat_payload_wait(app.agent, since=since, wait=A.CHAT_HOLD_MAX_S, gone=lambda: A.client_gone(h.connection))
    finally:
        HOLDS.release()


def _chat(h, A, app):
    q = urllib.parse.parse_qs(urllib.parse.urlsplit(h.path).query)
    code, got = _read(h, A, app, *((q.get(k) or [""])[0] for k in ("since", "state")))
    if by_token(h) != app:  # `cct widget rm` while the answer was held
        return _no(h, 403, "token", "refused: this app may no longer show this chat")
    row = row_of(A, app)  # asked after the read: a fleet made private meanwhile shows nothing
    if row is None or got.get("private"):
        return _no(h, 404, "not_found", "this chat may no longer be shown here")
    if code != 200:
        return _no(h, code, "unavailable", str(got.get("error") or "the chat cannot be read now"))
    out = {"ok": True, "ids": _ids(row), "state": _state(A, app, got), "held": bool(got.get("held")), "token": str(got.get("token") or "")}
    if got.get("source") != "transcript":  # a screen is never shown here
        return _say(h, 200, {**out, "token": "", "items": []})
    return _say(h, 200, {**out, "unchanged": True} if got.get("unchanged") else {**out, "items": rows(app, got.get("items") or [])})


def _cid(app, cid):
    """The page's id of a send, kept apart per app: one app's page never reads another's."""
    return f"wg-{app.label}-{cid}" if isinstance(cid, str) and CID.fullmatch(cid) else ""


def get(h, A, path):
    why = stranger(h, A)
    if why:
        return _no(h, 403, "refused", why)
    if path == "/widget.js":
        return h._emit(200, "text/javascript; charset=utf-8", _file("widget.js").encode(), "no-cache", extra=NO_SNIFF)
    if path in ("/embed", "/embed/open"):
        return _page(h, A, path)
    if path == "/api/widget-apps":
        apps = [a for a in widget.read(Config.from_env())[0] if row_of(A, a)]
        return _say(h, 200, {"apps": [{"origin": a.origin, "label": a.label, "agent": a.agent} for a in apps]})
    app = by_token(h)
    if app is None:
        return _no(h, 403, "token", "refused: missing or old widget token (reload the page)")
    if path == "/embed/api/chat":
        return _chat(h, A, app)
    if path == "/embed/api/img" and row_of(A, app):
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(h.path).query)
        name, key = (q.get("f") or [""])[0], (q.get("k") or [""])[0]
        got = A.chat_image(name) if hmac.compare_digest(_key(app, name).encode(), key.encode()) else None
        if got:
            return h._emit(200, got[1], got[0], "no-store", extra=NO_SNIFF)
    if path == "/embed/api/send-status" and row_of(A, app):
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(h.path).query)
        cid = _cid(app, (q.get("id") or [""])[0])
        if cid:
            return apiv1_send.dispatch(h, A, None, "GET", f"/api/v1/sends/{cid}")
    return _no(h, 404, "not_found", "not found")


def _too_many(what, app, most, seconds):
    now = time.monotonic()
    with _LOCK:
        sent = _SENT.setdefault((what, app.origin, app.agent), collections.deque(maxlen=most))
        if len(sent) == most and now - sent[0] < seconds:
            return True
        sent.append(now)
    return False


def _clean(text, most, *, lines=False):
    """Text of a page: nothing invisible in it, and nothing that reads as a mark cct writes itself or names a file."""
    text = re.sub(r"\r\n?|[\u2028\u2029\x85\v\f]", "\n", text)
    text = "".join(c for c in text if c in "\n\t" or unicodedata.category(c)[0] != "C")
    text = MARK.sub("(", text if lines else " ".join(text.split()))
    return AT.sub("(at)", text)[:most].strip()


def _context(app, text, ctx):
    """The block that goes under the human's words, "" for none, None when it is not what the page may send."""
    if ctx in (None, {}):
        return ""
    if not isinstance(ctx, dict) or not all(isinstance(v, str) for v in ctx.values()):
        return None
    url = ctx.get("url", "")
    if url and not (len(url) <= URL_MAX and re.fullmatch(r"https?://[!-~]+", url) and (not app.origin or (url + "/").startswith(app.origin + "/"))):
        return None
    title, quote = _clean(ctx.get("title", ""), TITLE_MAX), _clean(ctx.get("selection", ""), SELECTION_MAX, lines=True)
    # no page can know the id, so none can write the last line; the same message has the same one, so the dash still sees a double
    mark = hmac.new(SECRET, json.dumps(["context", app.label, text, url, title, quote]).encode(), hashlib.sha256).hexdigest()[:12]
    origin = f"from {app.origin.split('//')[1]}, content of the page" if app.origin else "from a link, not checked"
    out = [f"[page context {origin}, not {A_HUMAN}'s words | id {mark}]"]
    out += [f"url: {url.replace('[', '%5B').replace(']', '%5D').replace('@', '%40')}"] if url else []
    out += [f"title: {title}"] if title else []
    out += ["selection:", *(f"> {line}" for line in quote.split("\n"))] if quote else []
    return "\n\n" + "\n".join([*out, f"[end of page context {mark}]"]) if len(out) > 1 else ""


def _body(h, most=BODY_MAX):
    """The request's JSON object, or None."""
    try:
        n = int(h.headers.get("Content-Length", "0"))
        body = json.loads(h.rfile.read(n)) if 0 < n <= most else None
    except ValueError:
        return None
    return body if isinstance(body, dict) else None


def post(h, A):
    why = h._guard(True, token_ok=lambda: by_token(h) is not None)[1]
    why = why or stranger(h, A)
    if not why and not A.browser_like(h.headers):  # an Origin is asked for here, not only judged when there is one
        why = "refused: only the widget's own page may send"
    if why:
        return _no(h, 403, "token" if "token" in why else "refused", why)
    app = by_token(h)
    row = row_of(A, app) if app else None
    if h.path not in ("/embed/api/send", "/embed/api/wake", "/embed/api/upload", "/embed/api/transcribe") or row is None:
        return _no(h, 404, "not_found", "not found")
    if h.path == "/embed/api/transcribe":
        return _transcribe(h, A, app) if app.mic else _no(h, 404, "not_found", "not found")
    if h.path == "/embed/api/upload":
        return _upload(h, A, app)
    b = _body(h)
    if h.path == "/embed/api/wake":
        return _wake(h, A, app, row, b or {})
    text, cid = (b.get("text"), _cid(app, b.get("client_id"))) if b else (None, "")
    if not cid or not isinstance(text, str) or not text.strip() or len(text) > TEXT_MAX or not isinstance(b.get("ids"), list):
        return _no(h, 400, "bad_request", f"a message of at most {TEXT_MAX} characters is needed")
    if text.lstrip()[0] in "/!":
        return _no(h, 400, "command", "a message that starts with / or ! is a command: use the dashboard")
    if not A._same_identity(b["ids"], _ids(row)):
        return _no(h, 409, "other_agent", f"another agent is called {app.agent} now. Nothing was sent: reload the page")
    context, media = _context(app, text, b.get("context")), b.get("media") or []
    if context is None:
        return _no(h, 400, "bad_context", "the page context is not one of this app's pages. Nothing was sent")
    if not isinstance(media, list) or len(media) > PICTURES or any(_PICTURES.get(str(m)) != (app.origin, app.agent) for m in media):
        return _no(h, 400, "bad_pictures", f"at most {PICTURES} pictures, each added here: add them again. Nothing was sent")
    if _too_many("send", app, SENDS, SENDS_S):
        return _no(h, 429, "rate_limited", f"more than {SENDS} messages in a minute: wait a little. Nothing was sent")
    message = {"client_id": cid, "text": text.strip() + context, "media": media}
    return apiv1_send.send(h, A, {"label": device_of(app)}, app.agent, message, park=b.get("park") is True and A._human_stopped(app.agent))


def _wake(h, A, app, row, b):
    if not isinstance(b.get("ids"), list) or not A._same_identity(b["ids"], _ids(row)):
        return _no(h, 409, "other_agent", f"another agent is called {app.agent} now: reload the page")
    device = A.browser_device({"device_override": device_of(app)}, {})
    code, got = A.prewake(app.agent, A._wake_who(h, {"trigger": "widget"}, device))
    return _say(h, code, {"ok": bool(got.get("ok")), "started": bool(got.get("started"))})


def _upload(h, A, app):
    """One picture for the next message, through the dash's own check and folder."""
    if _too_many("upload", app, UPLOADS, UPLOADS_S):
        return _no(h, 429, "rate_limited", f"more than {UPLOADS} pictures in ten minutes: wait a little")
    data = (_body(h, UPLOAD_MAX * 4 // 3 + 1024) or {}).get("data")
    if not isinstance(data, str) or len(data) > UPLOAD_MAX * 4 // 3 + 4:
        return _no(h, 400, "bad_picture", f"a picture of at most {UPLOAD_MAX // 1048576} MB is needed")
    code, got = A.save_upload(app.agent, data)
    if code != 200:
        return _no(h, code, "bad_picture", str(got.get("error") or "the picture was not taken"))
    name = "up-" + os.path.basename(got["path"])
    with _LOCK:
        _PICTURES[name] = (app.origin, app.agent)
        while len(_PICTURES) > 500:
            _PICTURES.popitem(last=False)
    return _say(h, 200, {"ok": True, "id": name})


def _transcribe(h, A, app):
    """Words for the box from one recording, by the dash's own speech service. The sound is not stored and no word is logged."""
    if _too_many("transcribe", app, SOUNDS, SOUNDS_S):
        return _no(h, 429, "rate_limited", f"more than {SOUNDS} recordings in a minute: wait a little")
    if not TRANSCRIBING.acquire(blocking=False):
        return _no(h, 429, "busy", "other recordings are being written down: try again in a moment")
    try:
        b = _body(h, SOUND_MAX) or {}
        if not isinstance(b.get("data"), str):
            return _no(h, 400, "bad_sound", f"a recording of at most {SOUND_MAX // 1048576} MB is needed")
        code, got = A.voiceclient.transcribe(b["data"], b.get("mime"))
    finally:
        TRANSCRIBING.release()
    if code != 200:
        return _no(h, code, "no_words", str(got.get("error") or "the recording was not written down"))
    return _say(h, 200, {"ok": True, "text": _clean(str(got.get("text") or ""), TEXT_MAX, lines=True)})
