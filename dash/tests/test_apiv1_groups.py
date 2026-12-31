#!/usr/bin/env python3
"""/api/groups and /api/v1/groups (parity gap 4) over a real loopback server with the dash's data stubbed. Run: python3 tests/_bootstrap.py tests/test_apiv1_groups.py"""
import _bootstrap  # noqa: F401
import _t
import http.client, http.server, json, os, sys, tempfile, threading, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
TMP = tempfile.mkdtemp()  # every store path is set BEFORE the dash is imported: a dash test must never write into the live ~/.cct
os.environ.update(CCT_DASH_DEVICES=os.path.join(TMP, "dev.json"), CCT_DASH_CHAT_PREFS=os.path.join(TMP, "prefs.json"),
                  CCT_DASH_FAVS=os.path.join(TMP, "favs.json"), CCT_DASH_DOCK=os.path.join(TMP, "dock.json"),
                  # synthetic site values: the shipped defaults for these are EMPTY (no lab host/IP/URL)
                  CCT_DASH_WAKE_URL="http://100.64.0.9:8894/wake", CCT_DASH_WAKE_HOSTS="host-a",
                  CCT_DASH_HOST_LABELS="host-a=lab-a")
import app, apiv1, apiv1_chats, fleetgroups
app.FAVS_FILE = os.environ["CCT_DASH_FAVS"]; app.DOCK_FILE = os.environ["CCT_DASH_DOCK"]  # belt and braces: the module reads these at import
app.smallstores.enabled = lambda *_: False
NOW = int(time.time())
def row(name, state="live", **kw): return {"name": name, "engine": "claude", "fleet": "cct", "org": "USER", "model": "m", "state": state, "age_ts": NOW - 100, **kw}
ROWS = {r["name"]: r for r in [
    row("working-a"), row("idle-b"), row("asking-c"), row("blocked-d"), row("dialog-e"), row("dormant-f", "dormant"), row("broken-g", "weird"),
    row("pinned-h", "dormant"), row("busy-q"), row("hidden-i"), row("never-j", "dormant"),
    row("host-a:far-k", "dormant", remote=True), row("host-b:far-l", "dormant", remote=True), row("mac:far-m", "live", remote=True, remote_state="working"),
]}
STATE = {"working-a": {"state": "working"}, "idle-b": {"state": "idle"}, "asking-c": {"state": "idle"}, "blocked-d": {"state": "idle"}, "dialog-e": {"state": "blocked"}, "hidden-i": {"state": "idle"}, "busy-q": {"state": "working"}}
DECL = {"busy-q": {"state": "waiting", "reason": "q open", "needs_human": True, "open_q": 1, "parsed": {"qs": ["Pick A or B?"]}}, "asking-c": {"state": "waiting", "reason": "which disk?", "needs_human": True, "parsed": {"qs": ["Which disk should the backup use?"]}}, "blocked-d": {"state": "blocked", "reason": "waiting on infra", "task": "t"},
        "working-a": {"state": "working", "reason": "doing it", "task": "the task"}}
RECENT = [{"name": n, "ts": NOW - i, "last": {"who": "them" if i % 2 else "me", "text": "x" * 300, "ts": NOW - i}, "unread": i % 3, "sendq": 0, "queued": 0}
          for i, n in enumerate(["working-a", "idle-b", "asking-c", "blocked-d", "dialog-e", "dormant-f", "broken-g", "host-a:far-k", "host-b:far-l", "mac:far-m", "busy-q"])]
MARK = lambda h: {"name": f"{h}: (unreachable)", "state": "dormant", "remote": True}
DOWN = {"host-a: (unreachable)": MARK("host-a"), "host-b: (unreachable)": MARK("host-b")}
def known(): return {**ROWS, **DOWN}
app.known_rows = known
app._remote_hosts = lambda: ["host-a", "host-b", "mac"]
app.state_payload = lambda: {"declared": DECL}
app.STATE.clear(); app.STATE.update(STATE)
app.recent_chats = lambda *a, **k: {"recent": RECENT, "archived": [{"name": "hidden-i", "ts": NOW - 500, "last": None}]}
app._norevive_names = lambda: set()
DECL["idle-b"] = {"state": "done", "reason": "finished", "parsed": {"reviews": []}}
DECL["hidden-i"] = {"state": "idle", "reason": "see plan | REVIEW: look", "parsed": {"reviews": [{"text": "look", "files": []}]}}
app.prompts_view = lambda: {"rows": [{"target": "working-a"}]}  # an open dialog on a running agent
app._REMOTE["host_t"] = {"mac": NOW}

app.own_addrs(); app.ts_self()  # the guard's own 60 s caches (hostname -I) are warmed first: they are not part of the chats route
# nothing in the request path may fork
def boom(*a, **k): raise AssertionError("subprocess in the request path: %r" % (a[:1],))
app.subprocess.run = boom; app.subprocess.Popen = boom; app.subprocess.check_output = boom

WAKES = []
class FakeResp:
    def close(self): pass
def fake_open(r, timeout=0):
    WAKES.append((r.full_url, r.get_method(), r.get_header("X-requested-with"))); return FakeResp()
apiv1_chats.urllib.request.urlopen = fake_open

srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
PORT = srv.server_address[1]; HOST = f"127.0.0.1:{PORT}"
def req(method, path, body=None, headers=None, web=False):
    h = {"Host": HOST, **(headers or {})}
    if body is not None: h["Content-Type"] = "application/json"
    c = http.client.HTTPConnection("127.0.0.1", PORT, timeout=10)
    c.request(method, path, body=json.dumps(body) if body is not None else None, headers=h)
    r = c.getresponse(); raw = r.read(); hd = dict(r.getheaders()); c.close()
    try: j = json.loads(raw)
    except ValueError: j = None
    return r.status, j, hd
check = _t.checker("gw", width=72, sep=' expected ', want_default=False)

# pair a device through the real routes
code = apiv1.new_code()["code"]
c = http.client.HTTPConnection("127.0.0.1", PORT); c.request("POST", "/api/v1/pair", json.dumps({"code": code, "platform": "ios", "device_name": "p"}), {"Host": HOST, "Content-Type": "application/json"})
TOK = json.loads(c.getresponse().read())["token"]; B = {"Authorization": f"Bearer {TOK}"}

B2 = {"Host": HOST}
s, j, _ = req("GET", "/api/v1/groups"); check("v1 groups without a bearer -> 401", s, 401)
s, j, _ = req("GET", "/api/v1/groups", headers=B)
check("v1 groups: 200, schema 1, every group present", (s, j["schema"], list(j["groups"])), (200, 1, list(fleetgroups.GROUPS)))
g = {k: [r["name"] for r in v] for k, v in j["groups"].items()}
check("needs-input: a dialog beats working, open Q / dialog / blocked agents", g["needs-input"], ["asking-c", "blocked-d", "dialog-e", "working-a"])
check("ready-for-review: declared done and an open REVIEW item", g["ready-for-review"], ["hidden-i", "idle-b"])
check("working: busy-q (an open Q never hides a running turn) and the remote working row", g["working"], ["busy-q", "mac:far-m"])
check("idle is empty here; asleep and dead rows are in no group", (g["idle"], any(n in sum(g.values(), []) for n in ("dormant-f", "broken-g"))), ([], False))
check("counts match the lists", j["counts"], {k: len(v) for k, v in g.items()})
check("the ask line rides along", [r.get("ask") for r in j["groups"]["needs-input"] if r["name"] == "asking-c"], ["Which disk should the backup use?"])
s, w, _ = req("GET", "/api/groups")
check("the dash's own /api/groups serves the same groups", (s, w["groups"], w["counts"]), (200, j["groups"], j["counts"]))
check("group_of: asleep/dead -> None, idle fallthrough", (fleetgroups.group_of("asleep", {}, True), fleetgroups.group_of("dead", {}, False), fleetgroups.group_of("idle", {}, False)), (None, None, "idle"))
c = http.client.HTTPConnection("127.0.0.1", PORT); c.request("GET", "/groupsview.js", headers={"Host": HOST}); r = c.getresponse(); body = r.read().decode(); ct = r.getheader("Content-Type"); c.close()
check("/groupsview.js is served as javascript", (r.status, ct.startswith("text/javascript"), "/api/groups" in body), (200, True, True))
print("\nFAILED:", check.bad) if check.bad else print("\nall passed")
check.finish()
