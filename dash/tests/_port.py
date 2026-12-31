"""One free-port helper for every dash test that starts a server. A hard-coded port breaks the gate whenever a foreign server (a bench viewer, a demoproj preview) sits on it (#415, 2026-11-22 test_sort_recent on 8797)."""
import socket
import subprocess
import time


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_listening(port, proc, timeout=60):
    """Return once the server `proc` (started on `port`) accepts a connection. A test that starts fixture.py and goes straight to `page.goto` raced the server's startup (a loaded box:
    python + the app import take seconds) and died with net::ERR_CONNECTION_REFUSED. Waits on the CONDITION (a connect), and on the process itself: a server that died says so at once instead of timing out."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            socket.create_connection(("127.0.0.1", port), 1).close()
            return
        except OSError:
            pass
        try:
            proc.wait(0.1)  # the pause between two tries, cut short when the server exits
        except subprocess.TimeoutExpired:
            continue
        raise RuntimeError(f"the test server exited ({proc.returncode}) before it listened on port {port}")
    raise RuntimeError(f"nothing listened on port {port} after {timeout} s")
