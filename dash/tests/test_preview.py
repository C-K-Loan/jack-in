#!/usr/bin/env python3
"""The `preview` plugin (plugins/preview): opt-in Preview tab; GET /preview/<port>/<path> relays a dev server on 127.0.0.1 only.
Fixtures only: a throwaway fake dev server on an ephemeral loopback port; the real home, panes and accounts are never read."""
import _bootstrap  # noqa: F401  # isolate the host profile/DB before importing the app
import http.client, http.server, os, sys, threading, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["CCT_PLUGINS"] = "preview"
STOP = threading.Event()
import app
import _t
check = _t.checker("pv", width=100, cut=300)
P = app.PLUGINS.modules["preview"]


class Dev(http.server.BaseHTTPRequestHandler):
    seen = []

    def log_message(self, *a): pass

    def do_GET(self):
        Dev.seen.append((self.path, self.headers.get("Host"), self.headers.get("Cookie"), self.headers.get("Accept-Encoding")))
        if self.path == "/":
            body, ct = b"<html><head><title>x</title></head><body>hi</body></html>", "text/html; charset=utf-8"
        elif self.path == "/nohead":
            body, ct = b"<p>bare</p>", "text/html"
        elif self.path == "/big":
            body, ct = b"x" * (P.MAX_BYTES + 5), "text/plain"
        elif self.path == "/drip":
            self.send_response(200); self.send_header("Content-Type", "text/plain"); self.end_headers()
            while not STOP.wait(0.2):
                self.wfile.write(b"x"); self.wfile.flush()
            return
        elif self.path.startswith("/go"):
            self.send_response(302); self.send_header("Location", {"/go1": "/next", "/go2": "http://127.0.0.1:%d/abs" % self.server.server_port, "/go3": "http://evil.example/x"}.get(self.path, "")); self.send_header("Set-Cookie", "a=1"); self.end_headers(); return
        else:
            body, ct = b"plain " + self.path.encode(), "text/plain"
        self.send_response(200); self.send_header("Content-Type", ct); self.send_header("Set-Cookie", "sid=secret"); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)


dev = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Dev); threading.Thread(target=dev.serve_forever, daemon=True).start()
dp = dev.server_address[1]
os.environ["CCT_PLUGIN_PREVIEW_PORTS"] = f"{dp}, junk, 80, 70000, {dp}, {P.PORT}"
check("allowed ports: the listed valid ones only (junk, out of range, duplicates and the dash's own dropped)", P.allowed_ports(), [dp])
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
sp = srv.server_address[1]


def get(path, cookie=None, peer=None):
    c = http.client.HTTPConnection("127.0.0.1", sp, timeout=20)
    c.request("GET", path, headers=({"Cookie": cookie} if cookie else {}) | ({"X-Cct-Peer": peer} if peer else {}))
    r = c.getresponse(); b = r.read(); c.close()
    return r.status, b, r


SHUT = "sandbox allow-scripts allow-forms; frame-ancestors 'self'"   # getheader joins duplicates, so a doubled header fails too
st, b, r = get(f"/preview/{dp}/")
check("the page is relayed with a <base> under /preview/<port>/", (st, b"<head><base href=\"/preview/%d/\"><title>x" % dp in b), (200, True))
check("it carries the sandbox CSP, nosniff, and no Set-Cookie from the dev server", (r.getheader("Content-Security-Policy"), r.getheader("X-Content-Type-Options"), r.getheader("Set-Cookie")), (SHUT, "nosniff", None))
get(f"/preview/{dp}/x?q=1", cookie="dashcookie=1")
check("the dev server sees Host 127.0.0.1:<port>, no cookie, identity encoding, the path with its query", Dev.seen[-1], (("/x?q=1", f"127.0.0.1:{dp}", None, "identity")))
check("a sub-path is relayed as is", get(f"/preview/{dp}/a/b.js")[1], b"plain /a/b.js")
check("an HTML page without <head> is left alone", get(f"/preview/{dp}/nohead")[1], b"<p>bare</p>")
check("a relative redirect is kept under the proxy", get(f"/preview/{dp}/go1")[2].getheader("Location"), f"/preview/{dp}/next")
check("an absolute redirect to the same server is kept under the proxy", get(f"/preview/{dp}/go2")[2].getheader("Location"), f"/preview/{dp}/abs")
check("a redirect to another host is dropped to the preview root", get(f"/preview/{dp}/go3")[2].getheader("Location"), f"/preview/{dp}/")
check("a redirect without a Location header relays no Location", get(f"/preview/{dp}/go4")[2].getheader("Location"), None)
check("over 8 MB -> 502", get(f"/preview/{dp}/big")[0], 502)
for label, path, peer, status in (("a 403 page", f"/preview/{dp}/", "203.0.113.9", 403), ("a 400 page", "/preview/80/", None, 400), ("a redirect", f"/preview/{dp}/go1", None, 302)):
    st, b, r = get(path, peer=peer)
    check(f"{label} carries the same header", (st, r.getheader("Content-Security-Policy")), (status, SHUT))
was, app.FRAME_ANCESTORS = app.FRAME_ANCESTORS, "'self' https://kb.example"
check("the preview follows CCT_DASH_FRAME_LOCK", get(f"/preview/{dp}/")[2].getheader("Content-Security-Policy"), "sandbox allow-scripts allow-forms; frame-ancestors 'self' https://kb.example")
app.FRAME_ANCESTORS = was

# ---- non-owner peer, deadline, concurrency
H = lambda ip: type("H", (), {"headers": {}, "client_address": (ip, 1)})()
check("a non-owner peer is refused (403) even though the dash guard only logs", (P.relay(app, H("203.0.113.9"), f"{dp}/")[0], P.ports(app, H("203.0.113.9"))[1]), (403, {"ports": []}))
check("the owner (this machine) sees the opened ports", P.ports(app, H("127.0.0.1"))[1], {"ports": [dp]})
check("... and /api/preview/ports answers over HTTP", __import__("json").loads(get("/api/preview/ports")[1]), {"ports": [dp]})
check("an Accept value with control characters is replaced by */*, not sent", P._fetch(dp, "/", "a\r\nX-Evil: 1")[0], 200)
# behind the front the socket is loopback and X-Cct-Peer names the client: judged in every check mode
for mode in ("", "log", "enforce", "off"):
    os.environ["CCT_DASH_PEER_CHECK"] = mode
    n = len(Dev.seen)
    check(f"mode {mode or 'unset'}: a non-owner behind the front gets no relay and no port list", (get(f"/preview/{dp}/", peer="203.0.113.9")[0], len(Dev.seen) == n, P.ports(app, type("H", (), {"headers": {"X-Cct-Peer": "203.0.113.9"}, "client_address": ("127.0.0.1", 1)})())[1]), (403, True, {"ports": []}))
    check(f"mode {mode or 'unset'}: the owner behind the front (header names this machine) is relayed", get(f"/preview/{dp}/", peer="127.0.0.1")[0], 200)
    check(f"mode {mode or 'unset'}: a junk header is not an owner", get(f"/preview/{dp}/", peer="not-an-ip")[0], 403)
os.environ["CCT_DASH_PEER_CHECK"] = ""
check("a header from a non-loopback socket is ignored: the socket address is judged", (P.relay(app, H("203.0.113.9"), f"{dp}/", )[0], app.peer_is_owner(type("H", (), {"headers": {"X-Cct-Peer": "127.0.0.1"}, "client_address": ("203.0.113.9", 1)})())), (403, False))
P.DEADLINE_S = 1
t0 = time.monotonic()
check("a dev server that drips forever hits the total deadline -> 502", get(f"/preview/{dp}/drip")[0], 502)
check("... within about the deadline, not minutes", time.monotonic() - t0 < 6, True)
P.DEADLINE_S = 15
held = [P._SLOTS.acquire() for _ in range(P.MAX_CONCURRENT)]
check("with every slot busy the next relay gets 503 and never waits", get(f"/preview/{dp}/")[0], 503)
for _ in held: P._SLOTS.release()
check("slots are released: relays work again", get(f"/preview/{dp}/")[0], 200)
STOP.set()
dev.shutdown(); dev.server_close()
st, b, r = get(f"/preview/{dp}/")
check("nothing listening -> 502 page naming the port, still sandboxed", (st, f"127.0.0.1:{dp}".encode() in b, r.getheader("Content-Security-Policy")), (502, True, SHUT))
other = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Dev); threading.Thread(target=other.serve_forever, daemon=True).start()
for label, path in (("port below 1024", "/preview/80/"), ("port above 65535", "/preview/70000/"), ("no port", "/preview/x/"), ("the dash's own port", f"/preview/{P.PORT}/"),
                    ("a live loopback port nobody opened", f"/preview/{other.server_address[1]}/")):
    n = len(Dev.seen)
    check(f"{label} -> 400, nothing contacted", (get(path)[0], len(Dev.seen) == n), (400, True))
os.environ["CCT_PLUGIN_PREVIEW_PORTS"] = ""
check("default (empty list): nothing is relayed, not even the dev server", (get(f"/preview/{dp}/")[0], P.allowed_ports()), (400, []))
os.environ["CCT_PLUGIN_PREVIEW_PORTS"] = str(dp)
check("a bare port with no path means /", P.relay(app, H("127.0.0.1"), f"{dp}")[0], 502)
check("a host in the path is not a port -> 400", get("/preview/evil.example:80/")[0], 400)
check("the Preview tab is in the page", b'data-t="preview"' in get("/")[1], True)
check("the panel holds the three sizes and a sandboxed iframe", all(s.encode() in get("/")[1] for s in ('data-size="phone"', 'data-size="tablet"', 'sandbox="allow-scripts allow-forms"')), True)
check("_page escapes its message", P._page(400, "<b>")[2], b"<!doctype html><meta charset=utf-8><p>&lt;b&gt;</p>")
check.finish()
