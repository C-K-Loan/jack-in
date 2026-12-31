#!/usr/bin/env python3
"""M34 revive bench (cct-experiments-manager): POST /api/send accepts `host-c:<name>` as an alias of `host-b:<name>` (the host spelling CLI users write; rows carry host-b); a real row is never redirected; and a send from a
client with no browser hint is signed `user@dash`, not `user@unknown`. send_message is recorded (no cct)."""
import _bootstrap  # isolate the host profile/DB before importing the app
import http.client, json, os, sys, threading, http.server
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["CCT_DASH_HOST_ALIASES"] = "host-c=host-b"   # the lab's profile line; no alias ships as a default
import app
import _check
from _check import check
app.known_rows = lambda: {"host-b:alpha": {"name": "host-b:alpha"}, "host-c:real": {"name": "host-c:real"}, "plain": {"name": "plain"}}
check("host-c:<name> -> host-b:<name>", app.canon_host_name("host-c:alpha") == "host-b:alpha", app.canon_host_name("host-c:alpha"))
check("host-b:<name>, a bare name and a mac: name are unchanged", [app.canon_host_name(n) for n in ("host-b:alpha", "plain", "mac:x", "")] == ["host-b:alpha", "plain", "mac:x", ""])
check("a row that really is named host-c:<x> is NOT redirected", app.canon_host_name("host-c:real") == "host-c:real")
check("no hint -> device 'dash' (sender user@dash); a phone UA keeps its device", app.browser_device({}, {})["sender"] == "user@dash" and app.browser_device({}, {"User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17)"})["sender"] == "user@iphone", app.browser_device({}, {})["sender"])
GOT = []
app.send_message = lambda name, text, now=False, human=False, park=False, asyncmode=False, device=None, verb=None: (GOT.append((name, device and device["sender"])), (202, {"ok": True}))[1]
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
def post(name):
    c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=10)
    c.request("POST", "/api/send", body=json.dumps({"name": name, "text": "hi"}), headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0 (Mystery)", "Origin": f"http://127.0.0.1:{srv.server_address[1]}", "X-Dash": app.DASH_TOKEN})
    r = c.getresponse(); b = r.read(); return r.status
st = post("host-c:alpha")
check("POST /api/send name=host-c:alpha reaches send_message as host-b:alpha", GOT and GOT[-1][0] == "host-b:alpha", (st, GOT))
check("... and a hint-less browser send is signed user@dash, not user@unknown", GOT and GOT[-1][1] == "user@dash", GOT)
sys.exit(1 if _check.bad else 0)
