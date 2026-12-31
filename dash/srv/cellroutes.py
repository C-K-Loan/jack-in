"""srv.cellroutes: the HTTP side of the cell view: hand out a ticket, and take the websocket that shows it.

app.py has run its `_guard` before anything here. The main page asks for the ticket; the picture is shown in a sandboxed
iframe, whose origin is `null`, and only such a page may open the websocket. See srv/cellview.py for the view itself.
"""

import json
import os
import select
import sys
import time

from srv import cctnames  # noqa: F401  puts the repo root on the path
from srv import cellframe, cellview, rfb, ws

from cct import cellbrowser, orgs
from cct.config import Config
from cct.jsonio import append_jsonl

TICKET_WAIT_S = 5.0
LOOPBACK = ("127.0.0.1", "::1")
TICKETS, SLOTS, REFUSALS = cellview.Tickets(), cellview.Slots(), cellview.Refusals()


class Refused(Exception):
    """This request gets no view. The text may be shown."""


def log(text):
    print(f"cct-dash: {text}", file=sys.stderr, flush=True)


def peer_of(h, mode):
    """Who asks, as the guard judges it. `mode` is CCT_DASH_PEER_CHECK.

    Behind the front every socket is loopback, and only `enforce` makes sure that the peer the front names was judged.
    """
    sock, named = h.client_address[0], (h.headers.get("X-Cct-Peer") or "").strip()
    if sock in LOOPBACK and named:
        if mode != "enforce":
            raise Refused("to watch or control a cell through the front, set CCT_DASH_PEER_CHECK=enforce")
        return named
    return sock


def audit(row):
    """One line per event: who, which cell, how long and why it ended. Never a ticket, a key or a pixel."""
    cfg = Config.from_env()
    os.makedirs(cfg.cct_dir, mode=0o700, exist_ok=True)
    path = os.path.join(cfg.cct_dir, "cellview-audit.jsonl")
    os.close(os.open(path, os.O_CREAT | os.O_WRONLY, 0o600))
    append_jsonl(path, {"ts": time.time(), **row})


def cell(fleet):
    """{"org": ...} when this fleet's cell can be watched now, else {"org": ""}: never why not."""
    cfg = Config.from_env()
    try:
        org = orgs.org_of_fleet(cfg, fleet) or ""
    except Exception:  # noqa: BLE001  what cannot be read is not offered
        org = ""
    return {"org": org if org and not cellbrowser.view_refusal(cfg, org, fleet) else ""}


def ticket(h, req, mode):
    """(code, answer) for the main page's request for a ticket."""
    org, fleet = (req.get("org"), req.get("fleet")) if isinstance(req, dict) else (None, None)
    if not (isinstance(org, str) and isinstance(fleet, str) and req.get("mode") in ("watch", "control")):
        return 400, {"ok": False, "error": "bad request body"}
    try:
        peer = peer_of(h, mode)
    except Refused as e:
        return 403, {"ok": False, "error": str(e)}
    why = cellbrowser.view_refusal(Config.from_env(), org, fleet)
    if why:
        return 409, {"ok": False, "error": why}
    why = SLOTS.busy((org, fleet))  # said here, on the main page: the frame has no way to tell it a text
    if why:  # `busy`: it may be the page's own last view, which is just ending
        return 409, {"ok": False, "error": why, "busy": True}
    token = TICKETS.make((org, fleet), peer, req["mode"])
    if token is None:
        return 429, {"ok": False, "error": "too many views were asked for: try again in 30 seconds"}
    return 200, {"ok": True, "ticket": token}


def _shown(browser, peer):
    """(cell, mode) of the ticket the browser shows within 5 s as its first and only message, else None."""
    until = time.monotonic() + TICKET_WAIT_S
    while (left := until - time.monotonic()) > 0:
        if select.select([browser.sock], [], [], left)[0]:
            got = browser.read()
            if got:
                kind, body = got[0]
                alone = len(got) == 1 and kind == "text"
                return TICKETS.take(body.decode("ascii", "replace"), peer) if alone else None
    return None


def frame(h):
    """The page of the sandboxed iframe."""
    code, headers, body = cellframe.answer(h.headers.get("Host", ""))
    h.send_response(code)
    for name, value in headers.items():
        h.send_header(name, value)
    h.send_header("Content-Length", str(len(body)))
    h.end_headers()
    h.wfile.write(body)


def connect(h, mode):
    """The websocket. Returns None when it was served here, else (code, text) for a plain answer."""
    if h.headers.get("Origin") != "null":  # also our own origin: the main page is never the viewer
        return 403, "refused: only the view's own frame may open this"
    try:
        peer = peer_of(h, mode)
        answer = ws.accept(h.headers)
    except (Refused, ws.WsError) as e:
        return 403, str(e)
    if _early(h):
        return 400, "refused: this client speaks before the answer"
    if not SLOTS.wait():
        return 503, "too many views are waiting"
    h.close_connection = True
    browser = shown = None
    try:
        h.connection.settimeout(cellview.MODES["watch"].write)
        h.connection.sendall(
            b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
            b"Sec-WebSocket-Accept: " + answer.encode() + b"\r\n\r\n"
        )
        browser = cellview.Browser(h.connection)
        shown = _shown(browser, peer)
    except (OSError, ws.WsError, rfb.RfbError, cellview.End):
        pass  # no ticket was shown: refused below
    finally:
        SLOTS.waited()
    if shown is None:
        _refuse(h.connection, peer)
    else:
        _view(browser, Config.from_env(), *shown, peer)
    return None


def _early(h):
    """True when the client sent something after its headers: the handler's buffer has it, where `select` cannot see it."""
    h.connection.setblocking(False)
    return bool(h.rfile.peek(1))


def _refuse(sock, peer):
    """One answer for every reason, and a row now and then."""
    try:
        n = REFUSALS.note()
        if n:
            audit({"event": "refused", "count": n, "peer": peer})
    finally:
        _last_word(sock, "this view is not open: ask for a new one")


def _last_word(sock, text):
    try:
        sock.sendall(ws.frame("text", json.dumps({"ok": False, "error": text}).encode()))
    except OSError:
        pass
    cellview.hang_up(sock)


def _view(browser, cfg, cell, mode, peer):
    why = SLOTS.enter(cell)
    if why:
        return _last_word(browser.sock, why)
    if cellbrowser.view_refusal(cfg, *cell):  # asked after the place is taken, right before the start
        SLOTS.leave(cell)
        return _refuse(browser.sock, peer)
    who = {"org": cell[0], "fleet": cell[1], "mode": mode, "peer": peer}

    def spawn():
        browser.send("text", json.dumps({"ok": True, "mode": mode}).encode())  # first: when this fails there is no child yet
        return cellview.hop(cellbrowser.view_argv(cfg, *cell), cfg.child_env())

    cellview.serve(
        browser,
        spawn,
        lambda: cellbrowser.view_refusal(Config.from_env(), *cell),
        lambda row: audit({**row, **who}),
        log,
        lambda: SLOTS.leave(cell),
        mode=mode,
    )
