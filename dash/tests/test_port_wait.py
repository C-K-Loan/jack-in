#!/usr/bin/env python3
"""_port.wait_listening: the wait a test makes between starting fixture.py and its first page.goto (the net::ERR_CONNECTION_REFUSED flake). It returns the moment the port accepts, says so when the server
process died instead of listening, and gives up with the port in the message. Real sockets and real child processes (python -c), no browser."""
import _bootstrap  # noqa: F401  (isolates the host profile/DB)
import _t
import socket, subprocess, sys, threading, time
from _port import free_port, wait_listening
check = _t.checker("oe")

def raised(port, proc, **kw):
    try: wait_listening(port, proc, **kw)
    except RuntimeError as e: return str(e)
    return ""

# 1. a server that starts listening LATE (after the wait began): the wait returns once it does, not before and not never
port = free_port()
srv = socket.socket(); srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
started = []
def listen_later():
    time.sleep(0.3); srv.bind(("127.0.0.1", port)); srv.listen(); started.append(time.monotonic())
t = threading.Thread(target=listen_later); t.start()
# a stand-in for the server process: alive, so the wait is about the PORT only
alive = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
try:
    wait_listening(port, alive, timeout=20); done = time.monotonic()
    t.join()
    check("returns once the port accepts (after it started listening, not before)", bool(started) and done >= started[0])
    # 2. nothing ever listens: a clear error naming the port after the timeout
    dead_port = free_port(); t0 = time.monotonic()
    msg = raised(dead_port, alive, timeout=0.5)
    check("a port nobody listens on: gives up with the port in the message", f"nothing listened on port {dead_port}" in msg and time.monotonic() - t0 < 10, msg)
finally:
    alive.kill(); alive.wait(); srv.close()
# 3. the server process itself exited: said at once (not after the whole timeout)
died = subprocess.Popen([sys.executable, "-c", "raise SystemExit(3)"], stdout=subprocess.DEVNULL); died.wait()
t0 = time.monotonic(); msg = raised(free_port(), died, timeout=30)
check("a server that exited before listening is reported with its exit code, long before the timeout", "exited (3)" in msg and time.monotonic() - t0 < 10, msg)
check.finish()
