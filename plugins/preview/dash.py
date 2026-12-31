"""The `preview` plugin's dash side: an agent's local dev server shown in the dash (opt-in tab "Preview").

GET /preview/<port>/<path>  -> the page the dev server on 127.0.0.1:<port> answers for <path>, relayed by the dash.
The panel holds a port box, a path box and size buttons (desktop, tablet, phone) around an iframe pointing at that URL.
Guards, all in this file:
  * the target is always http://127.0.0.1:<port>, and the port must be in CCT_PLUGIN_PREVIEW_PORTS (comma list, default empty = nothing is relayed), so the
    cct daemon, egress broker, boxd, db or any other local service is never reachable; no host, scheme or public URL is ever read from a request;
  * only the owner's own devices (same machine or their tailnet devices) may use it, even when the dash's peer check only logs: app.peer_is_owner judges X-Cct-Peer
    (the real client behind the front) in every check mode;
  * one deadline for the whole answer (DEADLINE_S) and at most MAX_CONCURRENT relays at once (the next gets 503), so slow dev servers cannot lock the dash up;
  * GET only, redirects are not followed (a Location is rewritten under /preview/<port>/ or dropped when it leaves the server), no cookies in either direction;
  * 10 s and 8 MB per response; a refused connection, a timeout or an oversize body is a plain 502 page;
  * the relayed page runs in a sandboxed iframe AND carries `Content-Security-Policy: sandbox allow-scripts allow-forms`, so it gets an opaque origin:
    its scripts cannot read the dash's pages, token or API. Every answer also ends that header in `frame-ancestors` (CCT_DASH_FRAME_LOCK). Limits: fetch()/XHR from the preview to its own server is cross-origin and refused, and
    absolute paths ("/app.js") leave the prefix; relative URLs work (a <base> is added to HTML).
The dash's own network guard (same machine or the owner's devices) already ran before this code.
"""

import contextlib
import html
import http.client
import os
import re
import socket
import threading

from srv.config import PORT
from srv.profile import _profile_value

PORT_MIN, PORT_MAX = 1024, 65535
TIMEOUT_S = 10   # connect and each read
DEADLINE_S = 15   # the whole answer
MAX_CONCURRENT = 4
_SLOTS = threading.BoundedSemaphore(MAX_CONCURRENT)
MAX_BYTES = 8 * 1024 * 1024
_REST = re.compile(r"(\d{1,5})(/[^\x00-\x20\x7f]*)?")
_HERE = os.path.dirname(os.path.abspath(__file__))
_CSP = {"Content-Security-Policy": "sandbox allow-scripts allow-forms", "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer"}


def _page(code, msg):
    return code, "text/html; charset=utf-8", f"<!doctype html><meta charset=utf-8><p>{html.escape(msg)}</p>".encode(), dict(_CSP)


def _location(loc, port):
    """A redirect target kept under the proxy, or '' when it points anywhere but this dev server."""
    m = re.fullmatch(r"(?:http://(?:127\.0\.0\.1|localhost):%d)?(/[^\x00-\x20\x7f]*)" % port, loc or "")
    return f"/preview/{port}{m.group(1)}" if m else ""


def allowed_ports():
    """The ports the owner opened for preview (CCT_PLUGIN_PREVIEW_PORTS), read per request; junk entries, the dash's own port and ports outside range are dropped."""
    out = []
    for w in map(str.strip, _profile_value("CCT_PLUGIN_PREVIEW_PORTS").split(",")):
        if w.isdigit() and PORT_MIN <= int(w) <= PORT_MAX and int(w) != PORT and int(w) not in out:
            out.append(int(w))
    return out


def ports(app, h):
    return 200, {"ports": allowed_ports() if app.peer_is_owner(h) else []}


def _fetch(port, target, accept):
    """(status, content type, Location, body), all within DEADLINE_S: a timer shuts the socket down at the deadline, whatever phase the dev server is stuck in
    (connect, headers or a body it drips). Raises OSError/HTTPException/TimeoutError."""
    if not re.fullmatch(r"[\x20-\x7e]{1,200}", accept):
        accept = "*/*"
    sock = socket.create_connection(("127.0.0.1", port), timeout=TIMEOUT_S)
    late = threading.Event()

    def cut():
        late.set()
        with contextlib.suppress(OSError):
            sock.shutdown(socket.SHUT_RDWR)

    timer = threading.Timer(DEADLINE_S, cut)
    timer.start()
    try:
        sock.sendall(f"GET {target} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nAccept: {accept}\r\nAccept-Encoding: identity\r\nConnection: close\r\n\r\n".encode("latin-1"))
        resp = http.client.HTTPResponse(sock)
        resp.begin()
        chunks, got = [], 0
        while got <= MAX_BYTES:
            c = resp.read1(65536)   # one recv at most; b"" is the end of the body
            if not c:
                break
            chunks.append(c)
            got += len(c)
        if late.is_set():
            raise TimeoutError("deadline")
        return resp.status, resp.getheader("Content-Type") or "application/octet-stream", resp.getheader("Location"), b"".join(chunks)
    finally:
        timer.cancel()
        sock.close()


def relay(app, h, rest):
    """_relay()'s answer, framable only by who may frame the dash (app.FRAME_ANCESTORS): another site's frame would take clicks and form submits into the dev app. One place,
    so no return path of _relay can miss it."""
    code, ctype, body, hdrs = _relay(app, h, rest)
    return code, ctype, body, {**hdrs, "Content-Security-Policy": f"{hdrs['Content-Security-Policy']}; frame-ancestors {app.FRAME_ANCESTORS}"}


def _relay(app, h, rest):
    if not app.peer_is_owner(h):
        return _page(403, "the preview is for the owner's own devices only")
    m = _REST.fullmatch(rest)
    port = int(m.group(1)) if m else 0
    if not m or port not in allowed_ports():
        return _page(400, "need /preview/<port>/<path>; the port must be listed in CCT_PLUGIN_PREVIEW_PORTS (default: none)")
    target = m.group(2) or "/"
    if not _SLOTS.acquire(blocking=False):
        return _page(503, "too many preview requests at once; try again")
    try:
        status, ctype, loc, body = _fetch(port, target, h.headers.get("Accept") or "*/*")
    except (OSError, http.client.HTTPException):   # TimeoutError is an OSError
        return _page(502, f"nothing answered on 127.0.0.1:{port} in time (is the dev server running?)")
    finally:
        _SLOTS.release()
    if len(body) > MAX_BYTES:
        return _page(502, "the dev server's answer is over 8 MB")
    hdrs = dict(_CSP)
    if loc:
        hdrs["Location"] = _location(loc, port) or "/preview/%d/" % port
    if ctype.lower().startswith("text/html"):
        body = re.sub(rb"(?i)(<head[^>]*>)", rb'\1<base href="/preview/%d/">' % port, body, count=1) if re.search(rb"(?i)<head[\s>]", body) else body
    return status, ctype, body, hdrs


raw_routes = {"/preview/": relay}
get_routes = {"/api/preview/ports": ports}
with open(os.path.join(_HERE, "preview.js"), encoding="utf-8") as _f:
    _JS = _f.read()
_BAR = (
    '<div id="pv-root" class="prof"><h2 style="margin:0 0 6px;color:var(--acc)">Browser preview</h2>'
    '<div class="sub">An agent\'s dev server on this machine (127.0.0.1), shown through the dash.</div>'
    '<div style="margin:6px 0"><input id="pv-port" type="number" min="1024" max="65535" placeholder="port" list="pv-ports"><datalist id="pv-ports"></datalist> '
    '<input id="pv-path" placeholder="/" value="/"> <button id="pv-go">Open</button> '
    '<span id="pv-sizes"><button data-size="desktop">Desktop</button> <button data-size="tablet">Tablet</button> <button data-size="phone">Phone</button></span></div>'
    '<div id="pv-msg" class="sub">no port is open for preview yet (CCT_PLUGIN_PREVIEW_PORTS)</div>'
    '<iframe id="pv-frame" sandbox="allow-scripts allow-forms" referrerpolicy="no-referrer" title="preview" style="border:1px solid var(--bd,#444);background:#fff;max-width:100%"></iframe></div>'
)
panel = {"path": "preview", "tab": "Preview", "script": _JS, "html": _BAR}
