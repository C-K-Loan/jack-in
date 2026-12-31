"""Private-by-construction: the server listens on loopback only (test mode; live adds the Tailscale address, never 0.0.0.0) and every
GET is behind the guard. Starts a throwaway instance on a free port and kills it by pid."""
from _port import free_port
import _bootstrap  # isolate the host profile/DB before importing the app
import _t
import http.client, os, signal, socket, subprocess, sys, tempfile, time
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PORT = free_port()
LAN = subprocess.run(["hostname", "-I"], capture_output=True, text=True).stdout.split()[0]
tmp = tempfile.mkdtemp()
env = {**os.environ, "CCT_DASH_PORT": str(PORT), "CCT_DASH_BIND": "loopback", "CCT_DASH_FAVS": f"{tmp}/favs.json"}
proc = subprocess.Popen([sys.executable, os.path.join(HERE, "app.py")], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
check = _t.checker("gw", width=78, sep='  expected ', want_default=False)
def get(path, host=None, headers=None, addr="127.0.0.1"):
    c = http.client.HTTPConnection(addr, PORT, timeout=60)
    c.putrequest("GET", path, skip_host=True); c.putheader("Host", host or f"127.0.0.1:{PORT}")
    for k, v in (headers or {}).items(): c.putheader(k, v)
    c.endheaders(); return c.getresponse().status
try:
    for _ in range(60):
        try: socket.create_connection(("127.0.0.1", PORT), timeout=1).close(); break
        except OSError: time.sleep(0.5)
    for path in ("/", "/api/sessions", "/api/state", "/api/logs", "/api/prompt", "/api/favs", "/fonts/OFL.txt"):
        check(f"loopback GET {path} is allowed", get(path), 200)
    for path in ("/", "/api/sessions", "/api/state", "/api/logs", "/api/prompt", "/api/favs", "/fonts/OFL.txt"):
        check(f"GET {path} through a proxy header is refused", get(path, headers={"X-Forwarded-For": "1.2.3.4"}), 403)
    for path in ("/", "/api/sessions", "/api/logs", "/api/prompt"):
        check(f"GET {path} with a foreign Host (DNS rebinding) is refused", get(path, host="evil.example"), 403)
    try: socket.create_connection((LAN, PORT), timeout=3).close(); lan = "reachable"
    except OSError: lan = "refused"
    check(f"the LAN address {LAN} does not even accept a connection", lan, "refused")
    out = subprocess.run(["ss", "-ltn"], capture_output=True, text=True).stdout
    check("nothing listens on a wildcard address for this port", any(l.split()[3] in (f"0.0.0.0:{PORT}", f"*:{PORT}", f"[::]:{PORT}") for l in out.splitlines()[1:] if len(l.split()) > 3), False)
finally:
    proc.send_signal(signal.SIGTERM); proc.wait(timeout=10)
print("all passed" if not check.bad else f"FAILED: {check.bad}")
check.finish()