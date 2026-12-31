#!/usr/bin/env python3
"""Request-guard tests for chat/send/kill: this machine, or a Tailscale device owned by the same login; nothing else.
Never talks to the real Tailscale daemon (a synthetic self and whois answers), so it never skips; checks that the guard fails closed without Tailscale. Run: python3 tests/test_guard.py"""
import _bootstrap  # isolate the host profile/DB before importing the app
import json, os, subprocess, sys, types
LAN = subprocess.run(["hostname", "-I"], capture_output=True, text=True).stdout.split()[0]  # this machine's own LAN address
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["CCT_DASH_ORIGINS"] = "dash-a.example,dash-b.example"  # no built-in private names: the test names its proxy hosts
os.environ["CCT_DASH_LOCAL_CHECK"] = "off"  # the stub requests have no socket; the local-user check: test_local_user.py
import app

REAL_RUN = subprocess.run
NO_DAEMON = types.SimpleNamespace(returncode=1, stdout="")  # what an unexpected `tailscale` call gets: no answer, so unknown = refused
STATUS = types.SimpleNamespace(returncode=0, stdout=json.dumps({"Self": {"UserID": 1000001, "DNSName": "Dash-Node.tail1234.ts.net.",
                               "HostName": "Dash-Node", "TailscaleIPs": ["2001:db8::1", "100.64.0.1"]}}))
def stand_in(cmd, *a, **k):
    if cmd[0] != "tailscale":
        return REAL_RUN(cmd, *a, **k)
    return STATUS if cmd[1] == "status" else NO_DAEMON
subprocess.run = stand_in
import time as _t
me = {"uid": 1000001, "dns": "dash-node.tail1234.ts.net", "host": "dash-node", "ip4": "100.64.0.1"}  # this node, synthetic
check_self = app.ts_self()  # the real parse of the made-up `tailscale status --json`
app._TS["self"] = (_t.time() + 10**6, me)
app._ADDRS["v"] = app.own_addrs() | {me["ip4"]}; app._ADDRS["t"] = _t.time() + 10**6  # the tailnet address is one of this machine's own
MAC = "100.64.0.61"    # a synthetic same-login laptop (RFC 6598 range; its whois verdict is pre-seeded below, so no real peer is needed)
app._TS["who"][MAC] = (_t.time() + 10**6, True)  # a cached "same login" whois answer that never expires during the run
class Stub:
    def __init__(s, ip, host, origin="", ctype="application/json", extra=None):
        s.client_address = (ip, 5555); s._h = {"Host": host, **({"Origin": origin} if origin else {}), "Content-Type": ctype, "X-Dash": app.DASH_TOKEN, **(extra or {})}
        s.headers = s
    def get(s, k, d=""): return s._h.get(k, d)
G = lambda ip, host, post=False, **kw: app.H._guard(Stub(ip, host, **kw), post)[0]
bad = 0
def check(label, got, want):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:80} -> {got!r}" + ("" if ok else f"  expected {want!r}"))

check("`tailscale status` is read right: user id, DNS name without its dot, lower-case names, the IPv4 address", check_self, me)
TSIP = me["ip4"]    # this node's own tailnet IP
DNS = me["dns"]
check("the Mac (same login) reading chat via this node's tailnet IP", G(MAC, f"{TSIP}:8765"), True)
check("the Mac via the MagicDNS name", G(MAC, f"{DNS}:8765"), True)
check("the Mac via the short host name", G(MAC, f"{me['host']}:8765"), True)
check("the Mac sending (POST, same origin, JSON)", G(MAC, f"{TSIP}:8765", True, origin=f"http://{TSIP}:8765"), True)
check("the Mac POST from another origin is refused (CSRF)", G(MAC, f"{TSIP}:8765", True, origin="http://evil.example"), False)
check("POST via https://dash-a.example (tailnet reverse proxy) with its own origin is allowed", G(MAC, "dash-a.example", True, origin="https://dash-a.example"), True)
check("POST via https://dash-b.example is allowed", G(MAC, "dash-b.example", True, origin="https://dash-b.example"), True)
check("dash-a.example Host with a foreign origin is refused", G(MAC, "dash-a.example", True, origin="https://evil.example"), False)
check("dash-a.example Host with the other listed origin is refused", G(MAC, "dash-a.example", True, origin="https://dash-b.example"), False)
check("an unlisted listed name is refused outright", G(MAC, "evil.example", True, origin="https://evil.example"), False)
check("https origin is not accepted for a non-listed Host", G(MAC, f"{TSIP}:8765", True, origin=f"https://{TSIP}:8765"), False)
check("the Mac POST as text/plain is refused", G(MAC, f"{TSIP}:8765", True, ctype="text/plain"), False)
check("the Mac POST without the page token is refused (#24 C1)", G(MAC, f"{TSIP}:8765", True, origin=f"http://{TSIP}:8765", extra={"X-Dash": ""}), False)
check("the Mac with a foreign Host header is refused (DNS rebinding)", G(MAC, "evil.example:8765"), False)
check("a LAN device is refused", G("192.0.2.50", f"{LAN}:8765"), False)
check("a public address is refused", G("8.8.8.8", f"{TSIP}:8765"), False)
check("an unknown tailnet address is refused", G("100.64.0.201", f"{TSIP}:8765"), False)
check("this machine itself still works", G("127.0.0.1", "127.0.0.1:8765"), True)
check("this machine via its LAN address still works", G(LAN, f"{LAN}:8765"), True)
check("garbage client address is refused, not crashed", G("not-an-ip", f"{TSIP}:8765"), False)

# No Origin header (B11): ALLOWED with the page token. A browser puts Origin on every cross-origin POST, so its absence is not another site's
# page; the per-boot token, which only the served page carries, is the check. `Origin: null` (sandboxed frame, file: page) IS a foreign origin.
P = lambda **kw: app.H._guard(Stub(MAC, f"{TSIP}:8765", **kw), True)
check("POST with the page token and NO Origin header is allowed (the token is the check)", P()[0], True)
check("POST with no Origin and no token is refused", P(extra={"X-Dash": ""})[0], False)
check("POST with no Origin and a wrong token is refused", P(extra={"X-Dash": "0" * 32})[0], False)
check("POST with `Origin: null` is refused as cross-origin, even with the page token", P(origin="null"), (False, "cross-origin request refused (null)"))

for hdr in ("X-Forwarded-For", "X-Real-IP", "Forwarded", "X-Forwarded-Host"):
    check(f"a request through a reverse proxy ({hdr}) is refused even from 127.0.0.1", app.H._guard(Stub("127.0.0.1", "127.0.0.1:8765", extra={hdr: "192.0.2.50"}), False)[0], False)
check("positive control: the same request without the proxy header is allowed", G("127.0.0.1", "127.0.0.1:8765"), True)

# who the dashboard may claim to be on a send: a browser at its own page, never a bare script
B = lambda **h: app.browser_like({"Host": "100.64.0.7:8765", **h})
UA = "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 Safari/604.1"
check("a phone browser's POST (same-origin Origin + Mozilla UA) is human-attributed", B(Origin="http://100.64.0.7:8765", **{"User-Agent": UA}), True)
check("a browser POST via https://dash-a.example is human-attributed", B(Host="dash-a.example", Origin="https://dash-a.example", **{"User-Agent": UA}), True)
check("plain curl (no Origin, curl UA) is not", B(**{"User-Agent": "curl/8.5.0"}), False)
check("a script with a browser UA but NO Origin is not", B(**{"User-Agent": UA}), False)
check("a script with a same-origin Origin but a curl UA is not", B(Origin="http://100.64.0.7:8765", **{"User-Agent": "curl/8.5.0"}), False)
check("a cross-origin Origin is not, even with a browser UA", B(Origin="http://evil.example", **{"User-Agent": UA}), False)
check("no Host header at all is not", app.browser_like({"Origin": "http://x", "User-Agent": UA}), False)

# fail closed
orig = subprocess.run
def boom(*a, **k): raise FileNotFoundError("no tailscale")
app._TS["who"].clear(); subprocess.run = boom
try:
    check("tailscale CLI missing -> a tailnet client is refused (fails closed)", app.tailnet_owner_ok("100.64.0.202"), False)
finally:
    subprocess.run = orig
app._TS["who"].clear(); app._TS["self"] = (0.0, None); subprocess.run = boom  # nothing cached: the daemon itself is gone
try:
    check("`tailscale status` unavailable -> no self, and the same-login Mac is refused", (app.ts_self(), app.tailnet_owner_ok(MAC), G(MAC, f"{TSIP}:8765")), (None, False, False))
finally:
    subprocess.run = orig
    app._TS["self"] = (_t.time() + 10**6, me)
# a different user's node and a tagged node are refused (whois answers faked)
def fake(user, tags, rc=0):
    def run(cmd, **k):
        if cmd[:2] == ["tailscale", "whois"]:
            return types.SimpleNamespace(returncode=rc, stdout=json.dumps({"Node": {"Tags": tags}, "UserProfile": {"ID": user}}))
        return orig(cmd, **k)
    return run
app._TS["who"].clear(); subprocess.run = fake(999, None)
check("a node owned by a DIFFERENT user is refused", app.tailnet_owner_ok("100.64.0.101"), False)
app._TS["who"].clear(); subprocess.run = fake(me["uid"], ["tag:server"])
check("a TAGGED node (even with the right user id) is refused", app.tailnet_owner_ok("100.64.0.102"), False)
app._TS["who"].clear(); subprocess.run = fake(me["uid"], None, rc=1)
check("a failed whois (rc 1) is refused even with a same-user JSON answer", app.tailnet_owner_ok("100.64.0.4"), False)
app._TS["who"].clear(); subprocess.run = fake(me["uid"], None)
check("positive control: same user, untagged -> allowed", app.tailnet_owner_ok("100.64.0.103"), True)
subprocess.run = orig; app._TS["who"].clear()
print("\nFAILED:", bad) if bad else print("\nall passed")
sys.exit(1 if bad else 0)
