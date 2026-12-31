#!/usr/bin/env python3
"""A page that just opened (X-State-Cold) is not held up by the state build, which the 1.5 s memo had always dropped by then (live: up to 1 s). Real handler; the build is replaced by one made slow on purpose.
The kept build is served only if it is at most SP_STALE_S old, no write reset it and no privacy input changed."""
import _bootstrap  # noqa: F401  (isolate the host profile/DB before importing the app)
import http.client, http.server, json, os, sys, tempfile, threading, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:96} -> {got!r}"[:230] + ("" if ok else f"   expected {want!r}"))
tmp = tempfile.mkdtemp()
app.HIDDEN_FILE, app.ORGS_FILE = os.path.join(tmp, "hidden.json"), os.path.join(tmp, "orgs.json")
os.environ["CCT_DASH_PRIVATE"] = os.path.join(tmp, "private.json")
real, builds, SLOW = app._state_payload, [], 0.6
def slow():
    time.sleep(SLOW); builds.append(1)
    return dict(real(), build_no=len(builds))
app._state_payload = slow
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
def get(**h):
    c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=30); t0 = time.time(); c.request("GET", "/api/state", headers=h); r = c.getresponse()
    return json.loads(r.read())["build_no"], time.time() - t0
def age(s):   # make the kept build s seconds old
    app._SP["t"] = time.time() - s
cold = {"X-State-Cold": "1"}
n, dt = get(**cold); check("nothing kept yet: the cold open waits for the build", (n, dt >= SLOW), (1, True))
age(8)
n, dt = get(**cold); check("cold open, build 8 s old: the kept one, at once", (n, dt < SLOW / 2), (1, True))
n, dt = get(); check("a poll (no header) still gets a new build", (n, dt >= SLOW), (2, True))
age(app.SP_STALE_S + 1)
check("older than the bound: rebuilt", get(**cold)[0], 3)
app._SP["t"] = 0.0
check("a write reset the memo: rebuilt", get(**cold)[0], 4)
for i, p in enumerate((app.HIDDEN_FILE, app.ORGS_FILE, os.environ["CCT_DASH_PRIVATE"])):
    age(8)
    with open(p, "w") as f:
        f.write('{"v": 1, "fleets": []}')
    check(f"{os.path.basename(p)} changed: the kept build is not served", get(**cold)[0], 5 + i)
age(1); app.warm_once(); check("warmer: a young payload is left alone", len(builds), 7)
age(app.SP_WARM_S + 1); app.warm_once(); check("warmer: an older one is rebuilt, and pre-serialised", (len(builds), app._SBODY["e"][0] is app._SP["v"]), (8, True))
n, dt = get(**cold); check("so the cold open after it does not wait", (n, dt < SLOW / 2), (8, True))
# a write while a build is running: that build is not served to a cold open
for label, before in (("t 0.0 before the build", lambda: app._SP.update(t=0.0)), ("a kept build 6 s old", lambda: age(6))):
    get(); before()
    started, go = threading.Event(), threading.Event()
    def held(started=started, go=go):
        started.set(); go.wait(10); return slow()
    app._state_payload = held
    th = threading.Thread(target=app.state_payload); th.start(); started.wait(10)
    app._SP["t"] = 0.0; go.set(); th.join(30)
    app._state_payload = slow
    n0 = len(builds); get(**cold); check(f"a write during a build ({label}): the cold open builds again", len(builds), n0 + 1)
errs = []
app.dasherr.record_exception = lambda *a, **k: errs.append((k.get("where"), k.get("throttle_s")))
app._state_payload = lambda: {}["boom"]
app._SP["t"] = 0.0; app.warm_once(); app.warm_once(); check("warmer: a failing build is recorded once, not raised, not retried at once", errs, [("state warmer", 3600)])
app.warm_once(time.time() + app.SP_WARM_S + 1); check("warmer: tried again after SP_WARM_S", len(errs), 2)
class Twice:
    left = 2
    def wait(self, s):
        self.left -= 1
        return self.left < 1
ran = []
app.warm_once = lambda: ran.append(1)
app.state_warmer(Twice()); check("warmer loop: one step per tick until stopped", ran, [1])
sys.exit(1 if bad else 0)
