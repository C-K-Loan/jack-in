#!/usr/bin/env python3
"""#25 leftovers: /api/kill no longer holds a request for a 45 s `cct kill`; the server caps concurrent connections; one `_cct`
helper builds every captured `cct` call; fonts are read once; review.py is the REVIEW-file module app re-exports.
Run: python3 tests/test_hardening25.py"""
import _bootstrap  # isolate the host profile/DB before importing the app
import os, socket, subprocess, sys, threading, time, types
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import app
import review
bad = 0
def check(label, got, want):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:84} -> {got!r}" + ("" if ok else f"  expected {want!r}"))

real_run, real_ts = subprocess.run, app.tmux_sessions
app.tmux_sessions = lambda: {"alive"}
calls = []

def fake(rc=0, delay=0.0, boom=None):
    def run(argv, **kw):
        calls.append((argv, kw))
        time.sleep(delay)
        if boom:
            raise boom
        return types.SimpleNamespace(returncode=rc, stdout="out", stderr="")
    return run

try:
    subprocess.run = fake()
    code, res = app.kill_session("alive")
    check("a quick kill answers 200 with its result, as before", (code, res["ok"], res["rc"]), (200, True, 0))
    check("... through the shared helper: `cct kill alive`, no TMUX vars", (calls[-1][0], "TMUX" in calls[-1][1]["env"]), (["cct", "kill", "alive"], False))
    subprocess.run = fake(rc=1)
    check("a failed kill is a 500 with the rc", app.kill_session("alive")[0], 500)
    subprocess.run = fake(boom=OSError("no cct"))
    code, res = app.kill_session("alive")
    check("a missing cct is a 500 naming the error, never a dead thread", (code, res["ok"], "no cct" in res["error"]), (500, False, True))
    app.KILL_WAIT_S = 0.2
    subprocess.run = fake(delay=1.0)
    t = time.time(); code, res = app.kill_session("alive"); dt = time.time() - t
    check("a slow kill is answered 202 pending inside the wait, not after it", (code, res.get("pending"), dt < 0.8), (202, True, True))
    check("an unknown session is a 404 before anything runs", app.kill_session("ghost")[0], 404)
    time.sleep(1.0)   # let the slow thread finish before the next check
finally:
    subprocess.run, app.tmux_sessions = real_run, real_ts

# connection cap: with every slot taken the server closes the new connection at once instead of starting a thread
srv = app.QuietServer(("127.0.0.1", 0), app.H)
taken = 0
while srv._slots.acquire(blocking=False):
    taken += 1
check("the cap is MAX_CONNS", taken, app.MAX_CONNS)
t = threading.Thread(target=srv.serve_forever, daemon=True); t.start()
c = socket.create_connection(srv.server_address, timeout=3)
c.sendall(b"GET /api/state HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
check("a connection over the cap is closed with no reply", c.recv(100), b"")
c.close()
srv._slots.release()   # one slot back: the next connection is served again
c = socket.create_connection(srv.server_address, timeout=5)
c.sendall(b"GET /nope HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n")
check("... and with a free slot it is answered", c.recv(100).startswith(b"HTTP/1."), True)
c.close()
srv.shutdown(); srv.server_close()

# fonts: read once per mtime
import tempfile
fp = os.path.join(tempfile.mkdtemp(), "f.woff2")
open(fp, "wb").write(b"one")
check("a font is read from disk", app._font_bytes(fp), b"one")
open(fp, "wb").write(b"two"); os.utime(fp, (1, 1))
check("... re-read when its mtime changes", app._font_bytes(fp), b"two")
orig_open, opened = open, []
import builtins
builtins.open = lambda *a, **k: opened.append(a) or orig_open(*a, **k)
try:
    app._font_bytes(fp); app._font_bytes(fp)
finally:
    builtins.open = orig_open
check("... and served from memory otherwise", opened, [])

check("app re-exports the review module's names (one list object)", (app.review_file is review.review_file, app.REVIEW_ROOTS is review.REVIEW_ROOTS), (True, True))
sys.exit(1 if bad else 0)
