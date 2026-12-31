#!/usr/bin/env python3
"""Over a real loopback server: nosniff is on every reply, once; the dash's pages say who may frame them in one header, and nothing sends X-Frame-Options (it cannot name the
frame lock's https origin). The preview's own header: test_preview.py. Run: python3 tests/_bootstrap.py tests/test_frame_headers.py"""
import _bootstrap  # noqa: F401
import _t
import http.client, http.server, os, sys, threading
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["CCT_DASH_LOCAL_CHECK"] = "off"  # the local-user check: test_local_user.py
import app

srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
PORT = srv.server_address[1]

def headers(method, path):
    c = http.client.HTTPConnection("127.0.0.1", PORT, timeout=10)
    c.request(method, path, headers={"Host": f"127.0.0.1:{PORT}"})
    r = c.getresponse(); r.read(); c.close()
    return r.status, *(r.getheader(k) for k in ("Content-Security-Policy", "X-Content-Type-Options", "X-Frame-Options"))   # getheader joins duplicates

check = _t.checker("fh", width=72, sep=' expected ', want_default=False)
for path in ("/", "/state"):
    check(f"{path}: framed by the dash alone, nosniff once, no X-Frame-Options", headers("GET", path), (200, "frame-ancestors 'self'", "nosniff", None))
for label, method, path, status in (("a hand-written reply", "GET", "/favicon.ico", 204), ("a JSON reply", "GET", "/api/tasks", 200),
                                    ("a stdlib error", "DELETE", "/nothing", 501), ("a reply that sets nosniff itself", "GET", "/widget.js", 200)):
    s, _, sniff, xfo = headers(method, path)
    check(f"{label}: nosniff once, no X-Frame-Options", (s, sniff, xfo), (status, "nosniff", None))
_, csp, _, xfo = headers("GET", "/cellview/frame?name=x")
check("/cellview/frame keeps its own rule alone", (csp.count("frame-ancestors"), "frame-ancestors 'none'" in csp, xfo), (1, False, None))
srv.shutdown()
print("\nFAILED:", check.bad) if check.bad else print("\nall passed")
check.finish()
