#!/usr/bin/env python3
"""srv/cellroutes.py through the dash's own handler: who gets a ticket, and what a websocket must show before anything starts."""
import http.client
import json
import os
import socket
import sys
import tempfile
import threading
import time
from http.server import ThreadingHTTPServer

import _bootstrap  # noqa: F401  isolate the host profile/DB before importing the app

here = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(here))
import app
from srv import cellroutes as cr, cellview

from cct.config import Config

bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:100} -> {got!r}"[:260] + ("" if ok else f"   expected {want!r}"))

tmp = tempfile.TemporaryDirectory(prefix="cellroutes-")
KID = os.path.join(tmp.name, "kid.py")
with open(KID, "w") as fh:   # a cell that says hello and waits for the end
    fh.write("import os,sys\nopen(sys.argv[1],'a').write('x')\nos.write(1,b'RFB 003.008\\n\\1\\1'+bytes(4)+b'\\1\\x40\\0\\xf0'+bytes(20))\nwhile os.read(0,99): pass\n")
RAN = os.path.join(tmp.name, "ran")
def ran(): return os.path.getsize(RAN) if os.path.exists(RAN) else 0
refusal = {}
cr.cellbrowser.view_refusal = lambda cfg, org, fleet: refusal.get((org, fleet), "" if org == "acme" else "no such cell")
cr.cellbrowser.view_argv = lambda cfg, org, fleet: [sys.executable, "-I", KID, RAN]
said = []; real_log, cr.log = cr.log, said.append
srv = ThreadingHTTPServer(("127.0.0.1", 0), app.H); srv.daemon_threads = True
threading.Thread(target=srv.serve_forever, daemon=True).start()
PORT = srv.server_address[1]; HOST = f"127.0.0.1:{PORT}"
AUDIT = os.path.join(Config.from_env().cct_dir, "cellview-audit.jsonl")
def rows():
    return [json.loads(line) for line in open(AUDIT)] if os.path.exists(AUDIT) else []
def wait(what, seconds=10):
    end = time.monotonic() + seconds
    while not what() and time.monotonic() < end: time.sleep(0.02)
    return bool(what())

def post(body, **headers):
    c = http.client.HTTPConnection("127.0.0.1", PORT, timeout=15)
    c.request("POST", "/api/cellview/ticket", json.dumps(body), {"Content-Type": "application/json", "X-Dash": app.DASH_TOKEN, "Origin": f"http://{HOST}", **headers})
    r = c.getresponse(); got = json.loads(r.read()); c.close()
    return r.status, got
CELL = {"org": "acme", "fleet": "f1", "mode": "watch"}
def ticket(**kw): return post({**CELL, **kw})[1]["ticket"]

code, got = post(CELL)
check("the main page gets a ticket", (code, got["ok"], len(got["ticket"]) >= 43), (200, True, True))
check("without the page's token none", post(CELL, **{"X-Dash": "x"})[0], 403)
check("another site gets none", post(CELL, Origin="http://evil.example")[0], 403)
check("nor does the frame itself", post(CELL, Origin="null")[0], 403)
for label, body in (("no cell", {"mode": "watch"}), ("a cell that is no text", {**CELL, "fleet": ["f1"]}), ("a strange mode", {**CELL, "mode": "Control"}), ("a mode that is no text", {**CELL, "mode": ["control"]}), ("no mode", {"org": "acme", "fleet": "f1"})):
    check(f"refused: {label}", post(body), (400, {"ok": False, "error": "bad request body"}))
check("... a list", cr.ticket(None, [], "log")[0], 400)
check("a cell that may not be watched, with the reason", post({**CELL, "org": "x"}), (409, {"ok": False, "error": "no such cell"}))

def offered(fleet):
    c = http.client.HTTPConnection("127.0.0.1", PORT, timeout=15); c.request("GET", "/api/cellview/cell?fleet=" + fleet); got = json.loads(c.getresponse().read()); c.close()
    return got
owner = cr.orgs.org_of_fleet; cr.orgs.org_of_fleet = lambda cfg, f: {"f1": "acme", "f2": "acme"}.get(f)
refusal[("acme", "f2")] = "the fleet is private"
check("the page hears which cell can be watched, never why another cannot", [offered(f) for f in ("f1", "f2", "f3", "")], [{"org": "acme"}] + [{"org": ""}] * 3)
cr.orgs.org_of_fleet = lambda *a: 1 / 0; check("... nor when that cannot be read", offered("f1"), {"org": ""}); cr.orgs.org_of_fleet = owner; refusal.clear()

class Asks:
    """A request as `peer_of` sees it."""
    def __init__(self, sock, named=None): self.client_address, self.headers = (sock, 1), {"X-Cct-Peer": named} if named else {}
def peer(sock, named, mode):
    try: return cr.peer_of(Asks(sock, named), mode)
    except cr.Refused as e: return str(e)
SET = "to watch or control a cell through the front, set CCT_DASH_PEER_CHECK=enforce"
check("a direct connection is its own peer", (peer("127.0.0.1", None, "log"), peer("192.0.2.7", None, "off")), ("127.0.0.1", "192.0.2.7"))
check("behind the front it is the peer the front names, if that is enforced", [peer("127.0.0.1", " 192.0.2.9 ", m) for m in ("enforce", "log", "off")], ["192.0.2.9", SET, SET])
check("a peer named by anybody else is ignored", peer("192.0.2.7", "192.0.2.9", "enforce"), "192.0.2.7")
check("the ticket route says so", cr.ticket(Asks("127.0.0.1", "192.0.2.9"), CELL, "log"), (403, {"ok": False, "error": SET}))

GOOD = {"Host": HOST, "Upgrade": "websocket", "Connection": "Upgrade", "Sec-WebSocket-Version": "13", "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ==", "Origin": "null"}
def dial(**change):
    s = socket.create_connection(("127.0.0.1", PORT), 15); s.settimeout(15)
    s.sendall(("GET /cellview/ws HTTP/1.1\r\n" + "".join(f"{k}: {v}\r\n" for k, v in {**GOOD, **change}.items() if v is not None) + "\r\n").encode())
    head = b""
    while b"\r\n\r\n" not in head:
        got = s.recv(1)
        if not got: break
        head += got
    return s, head
def msg(op, body): return bytes([0x80 | op, 0x80 | len(body)]) + bytes(4) + body
def rest(s):
    got = b""
    try:
        while d := s.recv(4096): got += d
    except OSError: pass
    s.close()
    return got
def status(**change):
    s, head = dial(**change); s.close()
    return int(head.split()[1])
NO = b'{"ok": false, "error": "this view is not open: ask for a new one"}'
def frames(raw):
    out = []
    while raw:
        n = raw[1]; out.append((raw[0] & 15, raw[2:2 + n])); raw = raw[2 + n:]
    return out

for label, change, want in (("no origin", {"Origin": None}, 403), ("our own origin", {"Origin": f"http://{HOST}"}, 403), ("no upgrade", {"Upgrade": None}, 403), ("a strange host", {"Host": "evil.example"}, 403), ("the front without enforce", {"X-Cct-Peer": "127.0.0.1"}, 403)):
    check(f"no websocket: {label}", status(**change), want)
s = socket.create_connection(("127.0.0.1", PORT), 15); s.sendall(("GET /cellview/ws HTTP/1.1\r\n" + "".join(f"{k}: {v}\r\n" for k, v in GOOD.items()) + "\r\n").encode() + msg(1, b"x"))
check("a client that speaks before the answer", rest(s)[:12], b"HTTP/1.0 400")
s, head = dial()
check("the frame's websocket opens", (head.startswith(b"HTTP/1.1 101 "), b"Sec-WebSocket-Accept: s3pPLMBiTxaQ9kYGzzhZRbK+xOo=" in head), (True, True))
s.settimeout(0.4)
try: early = s.recv(1)
except OSError: early = "silence"
check("... and says nothing before the ticket", (early, ran()), ("silence", 0)); s.settimeout(15)
s.sendall(msg(1, b"wrong")); check("a wrong ticket: one answer, then the end", frames(rest(s)), [(1, NO), (8, b"")])
check("... one row, without the ticket", ([(r["event"], r["count"], r["peer"]) for r in rows()], "wrong" in open(AUDIT).read()), ([("refused", 1, "127.0.0.1")], False))
check("the audit file is ours only", os.stat(AUDIT).st_mode & 0o777, 0o600)
for label, data in (("a binary message", lambda t: msg(2, t)), ("two messages at once", lambda t: msg(1, t) + msg(2, b"x")), ("a broken frame", lambda t: b"\x01\x00"), ("a close", lambda t: msg(8, b"")), ("a spent ticket", lambda t: (cr.TICKETS.take(t.decode(), "127.0.0.1"), msg(1, t))[1])):
    s, _ = dial(); s.sendall(data(ticket().encode())); check(f"the same answer to {label}", frames(rest(s)), [(1, NO), (8, b"")])
t = ticket(); refusal[("acme", "f1")] = "the fleet is private"
s, _ = dial(); s.sendall(msg(1, t.encode())); check("... and to a cell that has changed since", frames(rest(s)), [(1, NO), (8, b"")]); refusal.clear()
check("nothing was started so far, and no more rows", (ran(), len(rows())), (0, 1))
cr.TICKET_WAIT_S = 0.3
s, _ = dial(); s.sendall(msg(10, b"")); check("no ticket in time", frames(rest(s)), [(1, NO), (8, b"")]); cr.TICKET_WAIT_S = 5.0
s, _ = dial(); s.sendall(msg(10, b"") * 401); check("401 empty frames before the ticket", (frames(rest(s)), len(rows()), said), ([(1, NO), (8, b"")], 1, []))
s, _ = dial(); s.close(); check("a socket that goes away frees its place", wait(lambda: cr.SLOTS._waiting == 0))
four = [dial()[0] for _ in range(4)]; check("a fifth socket without a ticket is closed at once", status(), 503)
for s in four: s.close()
check("... their places come back", wait(lambda: cr.SLOTS._waiting == 0))
cr.TICKETS._open.clear(); [ticket() for _ in range(8)]; check("a ninth ticket", post(CELL)[0], 429); cr.TICKETS._open.clear()

s, _ = dial(); s.sendall(msg(1, ticket().encode()))
first = b""
while len(first) < 31 + 14 and (d := s.recv(45 - len(first))): first += d
check("a good ticket: ok, then the picture's protocol", frames(first), [(1, b'{"ok": true, "mode": "watch"}'), (2, b"RFB 003.008\n")])
check("the hop ran once", ran(), 1)
BUSY = "somebody watches this cell already"
check("while it is watched the main page hears why there is no ticket", post(CELL), (409, {"ok": False, "error": BUSY, "busy": True}))
s2, _ = dial(); s2.sendall(msg(1, cr.TICKETS.make(("acme", "f1"), "127.0.0.1").encode()))
check("a second view of the cell is refused, with the reason", frames(rest(s2)), [(1, b'{"ok": false, "error": "somebody watches this cell already"}'), (8, b"")])
refusal[("acme", "f1")] = ""; s.sendall(msg(8, b"")); rest(s)
check("the end is written", wait(lambda: rows()[-1]["event"] == "end"))
check("start and end name the cell, the mode, the peer and the reason", [(r["event"], r["org"], r["fleet"], r["mode"], r["peer"], r.get("why")) for r in rows()[-2:]], [("start", "acme", "f1", "watch", "127.0.0.1", None), ("end", "acme", "f1", "watch", "127.0.0.1", "the browser closed the view")])
check("the place is free again", wait(lambda: not cr.SLOTS._cells))
s, _ = dial(); s.sendall(msg(1, ticket(mode="control").encode()))
check("a ticket for control says so on the websocket", s.recv(33), b"\x81\x1f" + b'{"ok": true, "mode": "control"}')
check("... one place for both modes", post(CELL)[1].get("busy"), True); s.close()
check("... and so do its rows", (wait(lambda: rows()[-1]["event"] == "end"), [(r["event"], r["mode"]) for r in rows()[-2:]]), (True, [("start", "control"), ("end", "control")])); wait(lambda: not cr.SLOTS._cells)
t = ticket(mode="control"); refusal[("acme", "f1")] = "the fleet is private"; s, _ = dial(); s.sendall(msg(1, t.encode()))
check("control too is refused when the cell has changed since", frames(rest(s)), [(1, NO), (8, b"")]); refusal.clear()
cellview.LIVE_S = 0.0; s, _ = dial(); t = ticket(); calls = []
cr.cellbrowser.view_refusal = lambda *a: calls.append(1) or ("the cell has no desktop" if len(calls) > 1 else "")
s.sendall(msg(1, t.encode())); rest(s)
check("the setting is asked again during the view", wait(lambda: rows()[-1].get("why") == "the cell has no desktop"))
a, b = socket.socketpair(); b.close(); a.close(); cr._last_word(a, "x"); check("the last word to a closed socket is no error", True)
import contextlib, io
out = io.StringIO()
with contextlib.redirect_stderr(out): real_log("hi")
check("the log goes to the journal", out.getvalue(), "cct-dash: hi\n")
srv.shutdown(); tmp.cleanup()
print("\nall passed" if not bad else f"\n{bad} FAILED"); sys.exit(1 if bad else 0)
