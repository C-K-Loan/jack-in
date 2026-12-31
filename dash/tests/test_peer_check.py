#!/usr/bin/env python3
"""X-Cct-Peer owner-device check behind the dash-a.example proxy (A1). tailscale whois is stubbed, the real one is never called.
Run: python3 tests/_bootstrap.py tests/test_peer_check.py"""
import _bootstrap  # noqa: F401
import io, json, os, sys, tempfile, types, contextlib
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["CCT_DASH_ORIGINS"] = "dash-a.example"  # no built-in proxy names: this test names its own
os.environ["CCT_DASH_LOCAL_CHECK"] = "off"  # the stub requests have no socket; the local-user check: test_local_user.py
import app

UID = 4242
TMP = tempfile.mkdtemp()
app.ts_self = lambda: {"uid": UID, "ip4": "100.64.0.2", "dns": "host-a.tail.ts.net", "host": "host-a"}
app.own_addrs = lambda: {"127.0.0.1", "::1", "192.0.2.84", "100.64.0.2"}
app.PEERS_FILE = os.path.join(TMP, "peers.json")
app.PEER_FLUSH_S = 0
ALLOW = os.path.join(TMP, "allow.json")
OWN, TV, TAG, SHARED, ROUTEB = "100.64.0.10", "100.64.0.13", "100.64.0.11", "100.64.0.12", "192.0.2.14"
WHO = {OWN: (UID, None, "iphone.tail.ts.net"), TV: (UID, None, "bravia-tv.tail.ts.net"),
       TAG: (UID, ["tag:server"], "srv.tail.ts.net"), SHARED: (999, None, "friend.tail.ts.net")}
CALLS = []
def run(cmd, **k):
    CALLS.append(cmd)
    ip = cmd[-1]
    if ip in WHO:
        u, t, n = WHO[ip]
        return types.SimpleNamespace(returncode=0, stdout=json.dumps({"Node": {"Tags": t, "Name": n}, "UserProfile": {"ID": u}}))
    return types.SimpleNamespace(returncode=1, stdout="")
app.subprocess.run = run

class Stub:
    def __init__(s, ip, peer=None):
        s.client_address = (ip, 5555); s._h = {"Host": "dash-a.example"}
        if peer is not None: s._h["X-Cct-Peer"] = peer
        s.headers = s
    def get(s, k, d=""): return s._h.get(k, d)
def G(ip, peer=None, mode="log"):
    os.environ["CCT_DASH_PEER_CHECK"] = mode
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        ok, why = app.H._guard(Stub(ip, peer), False)
    return ok, err.getvalue()

bad = 0
def check(label, got, want):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:72} -> {got!r}" + ("" if ok else f" expected {want!r}"))
def reset():
    app._PEER["seen"].clear(); app._TS["who"].clear(); app._PEER["peers"] = {}; app._PEER["spoofed"] = {}
    os.environ.pop("CCT_DASH_PEER_ROUTE_B", None); os.environ.pop("CCT_DASH_PEER_ALLOW", None)
LOGW = lambda mode: {"log": (True, True), "enforce": (False, False), "off": (True, False)}[mode]

for mode in ("log", "enforce", "off"):
    reset()
    ok, log = G("127.0.0.1", OWN, mode); check(f"[{mode}] 1 own peer allowed, no log", (ok, log), (True, ""))
    for name, ip, nm in (("2 tagged", TAG, "srv.tail.ts.net"), ("3 shared-in", SHARED, "friend.tail.ts.net")):
        reset(); ok, log = G("127.0.0.1", ip, mode)
        check(f"[{mode}] {name}: served / logged with node name", (ok, f"would reject {ip} ({nm})" in log), LOGW(mode))
    ok, log = G("127.0.0.1", None, mode); check(f"[{mode}] 4 no header allowed as today", (ok, log), (True, ""))
    reset(); ok, _ = G(OWN, "127.0.0.1", mode); check(f"[{mode}] 5 spoof from owner tailnet socket still served", ok, True)
    reset(); ok, _ = G(TAG, "127.0.0.1", mode); check(f"[{mode}] 5 spoof from tagged socket: real peer judged", ok, False)
    reset(); ok, log = G("127.0.0.1", "172.21.3.4", mode); check(f"[{mode}] no 172.21 allowance anymore", (ok, "would reject" in log), LOGW(mode))
    reset(); os.environ["CCT_DASH_PEER_ROUTE_B"] = ROUTEB
    ok, log = G("127.0.0.1", ROUTEB, mode); check(f"[{mode}] 6 route B key set: allowed", (ok, log), (True, ""))
    reset(); ok, log = G("127.0.0.1", ROUTEB, mode); check(f"[{mode}] 6 route B key empty: would reject", (ok, "would reject" in log), LOGW(mode))
    reset(); ok, log = G("127.0.0.1", "not-an-ip", mode); check(f"[{mode}] 7 garbage header", (ok, "would reject" in log), LOGW(mode))
    reset(); ok, log = G("127.0.0.1", "192.0.2.84", mode); check(f"[{mode}] own machine address allowed", (ok, log), (True, ""))
    # allowlist
    reset(); json.dump(["iphone"], open(ALLOW, "w")); os.environ["CCT_DASH_PEER_ALLOW"] = ALLOW
    ok, log = G("127.0.0.1", TV, mode)
    check(f"[{mode}] 6b untagged same-user TV not on list: with node name", (ok, f"would reject {TV} (bravia-tv.tail.ts.net)" in log), LOGW(mode))
    reset(); os.environ["CCT_DASH_PEER_ALLOW"] = ALLOW
    ok, log = G("127.0.0.1", OWN, mode); check(f"[{mode}] 6d allowlisted by node name: allowed, no log", (ok, log), (True, ""))
    json.dump([TV], open(ALLOW, "w")); reset(); os.environ["CCT_DASH_PEER_ALLOW"] = ALLOW
    ok, log = G("127.0.0.1", TV, mode); check(f"[{mode}] 6d allowlisted by ip: allowed, no log", (ok, log), (True, ""))
    reset(); ok, log = G("127.0.0.1", TV, mode); check(f"[{mode}] 6b allowlist OFF: TV passes (documented limit)", (ok, log), (True, ""))
    reset(); os.environ["CCT_DASH_PEER_ALLOW"] = os.path.join(TMP, "missing.json")
    ok, log = G("127.0.0.1", TV, mode)
    check(f"[{mode}] 6c allowlist unreadable: served, warns once", (ok, log.count("unreadable") if mode != "off" else 0), (True, 1 if mode != "off" else 0))
    if mode != "off":
        ok, log = G("127.0.0.1", OWN, mode); check(f"[{mode}] 6c second request: no second warning", log.count("unreadable"), 0)

reset(); n = 0
for _ in range(5):
    ok, log = G("127.0.0.1", TAG, "log"); n += log.count("would reject")
check("9 rate limit: five hits, one log line", n, 1)
ok, log = G("127.0.0.1", SHARED, "log"); check("9 a different peer logs on its own", "would reject" in log, True)
app._PEER["seen"][("w", TAG)] -= app.PEER_LOG_EVERY_S + 1
ok, log = G("127.0.0.1", TAG, "log"); check("9 after the window it logs again", "would reject" in log, True)
reset(); ok, log = G(OWN, "127.0.0.1", "log"); check("spoof is logged once", "ignored X-Cct-Peer" in log, True)
# 6e peers summary
reset(); G("127.0.0.1", OWN, "log"); G("127.0.0.1", OWN, "log"); G("127.0.0.1", TAG, "log")
d = json.load(open(app.PEERS_FILE))
check("6e peers file: one entry per peer, counts", (len(d["peers"]), d["peers"][OWN]["requests"], d["peers"][TAG]["would_reject"], d["peers"][OWN]["name"]), (2, 2, 1, "iphone.tail.ts.net"))
t1 = d["peers"][OWN]["last_seen"]; d["peers"][OWN]["last_seen"] = 1; app._PEER["peers"][OWN]["last_seen"] = 1; G("127.0.0.1", OWN, "log")
d = json.load(open(app.PEERS_FILE)); check("6e last_seen updated, first_seen kept", (d["peers"][OWN]["last_seen"] >= t1, d["peers"][OWN]["requests"]), (True, 3))
check("6e spoofed counted in file", "spoofed" in d, True)
# flush while other threads note peers and spoofs: no RuntimeError, file stays valid JSON
import threading
reset(); errs = []
def hammer(k):
    try:
        for i in range(300):
            app.peer_note(f"100.64.{k}.{i % 250}", "n", True, i % 3 == 0)
            with app._PEER["lock"]: app._PEER["spoofed"][f"10.0.{k}.{i}"] = i
    except Exception as e: errs.append(repr(e))
th = [threading.Thread(target=hammer, args=(k,)) for k in range(4)]
[t.start() for t in th]; [t.join() for t in th]
check("concurrent peer_note + flush: no exception", errs, [])
check("peers file still valid JSON after the race", isinstance(json.load(open(app.PEERS_FILE))["peers"], dict), True)
reset(); CALLS.clear(); G("127.0.0.1", TAG, "off"); check("off mode never asks whois", CALLS, [])
ok, _ = G("127.0.0.1", TAG, "bogus"); check("unknown mode falls back to log (served)", ok, True)
s = Stub("127.0.0.1", OWN); s._h["X-Forwarded-For"] = "1.2.3.4"
check("X-Forwarded-For still refused", app.H._guard(s, False)[0], False)
print("\nFAILED:", bad) if bad else print("\nall passed")
sys.exit(1 if bad else 0)
