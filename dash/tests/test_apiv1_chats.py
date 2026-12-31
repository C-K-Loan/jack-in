#!/usr/bin/env python3
"""/api/v1 chats list, hosts, wake, seen, PATCH (A2) over a real loopback server with the dash's data stubbed. Run: python3 tests/_bootstrap.py tests/test_apiv1_chats.py"""
import _bootstrap  # noqa: F401
import _oldnames  # noqa: F401  # made-up old names
import _t
import http.client, http.server, json, os, subprocess, sys, tempfile, threading, time, urllib.request
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
TMP = tempfile.mkdtemp()  # every store path is set BEFORE the dash is imported: a dash test must never write into the live ~/.cct
os.environ.update(CCT_DASH_DEVICES=os.path.join(TMP, "dev.json"), CCT_DASH_CHAT_PREFS=os.path.join(TMP, "prefs.json"),
                  CCT_DASH_FAVS=os.path.join(TMP, "favs.json"), CCT_DASH_DOCK=os.path.join(TMP, "dock.json"),
                  # synthetic site values: the shipped defaults for these are EMPTY (no lab host/IP/URL)
                  CCT_DASH_WAKE_URL="http://100.64.0.9:8894/wake", CCT_DASH_WAKE_HOSTS="host-a",
                  CCT_DASH_HOST_LABELS="host-a=lab-a")
import app, apiv1, apiv1_chats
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

s, j, _ = req("GET", "/api/v1/chats"); check("chats without a bearer -> 401", s, 401)
s, j, hd = req("GET", "/api/v1/chats", headers=B)
by = {c["name"]: c for c in j["chats"]}
check("200 and top-level keys", (s, sorted(j)), (200, ["chats", "generated", "hosts"]))
REQ = {"name", "title", "host", "state", "unread"}
check("every chat has the required keys, a known state", all(REQ <= set(c) and c["state"] in apiv1_chats.STATES for c in j["chats"]), True)
check("every host has required keys", all({"host", "label", "state", "can_wake"} <= set(h) for h in j["hosts"]), True)
for n, st in (("working-a", "working"), ("idle-b", "idle"), ("asking-c", "waiting"), ("blocked-d", "blocked"), ("dialog-e", "waiting"), ("dormant-f", "asleep"),
              ("broken-g", "dead"), ("host-a:far-k", "asleep"), ("host-b:far-l", "asleep"), ("mac:far-m", "working")):
    check(f"state of {n}", by[n]["state"], st)
check("working + needs_human stays working, with the ask line", (by["busy-q"]["state"], by["busy-q"].get("ask")), ("working", "Pick A or B?"))
check("idle + no question has no ask", "ask" in by["idle-b"], False)
check("ask text for a waiting chat", by["asking-c"]["ask"], "Which disk should the backup use?")
check("state_text and task mapped", (by["working-a"]["state_text"], by["working-a"]["task"]), ("doing it", "the task"))
check("remote chat: host and title", (by["host-a:far-k"]["host"], by["host-a:far-k"]["title"]), ("host-a", "far-k"))
check("last: role + 200-char preview", (by["working-a"]["last"]["role"], len(by["working-a"]["last"]["text"])), ("oldhuman", 200))
check("archived chat is listed with archived:true", (by["hidden-i"]["archived"], by["working-a"]["archived"]), (True, False))
check("unread comes from the dock list", by["asking-c"]["unread"], 2)
check("not in recent/pinned/unread: absent without ?all", "never-j" in by, False)
check("asleep local chat wakes on send", (by["dormant-f"]["wakes_on_send"], by["working-a"]["wakes_on_send"]), (True, False))
check("a chat on a down host does not wake on send", by["host-b:far-l"]["wakes_on_send"], False)
hs = {h["host"]: h for h in j["hosts"]}
check("local host", (hs[""]["state"], hs[""]["can_wake"]), ("up", False))
check("down host-a -> asleep + can_wake, label lab-a", (hs["host-a"]["state"], hs["host-a"]["can_wake"], hs["host-a"]["label"]), ("asleep", True, "lab-a"))
check("down other host -> unreachable, no wake", (hs["host-b"]["state"], hs["host-b"]["can_wake"]), ("unreachable", False))
check("up remote host", (hs["mac"]["state"], hs["mac"]["can_wake"]), ("up", False))

# the stop list cannot be read, then an agent stopped in a terminal (cct's own mark): the list still answers, a send wakes neither
app._norevive_names = lambda: None
s, j, _ = req("GET", "/api/v1/chats", headers=B); by = {c["name"]: c for c in j["chats"]}
check("unreadable stop list: 200, no local chat wakes on send", (s, [n for n, c in by.items() if c["wakes_on_send"] and not c["host"]]), (200, []))
app._norevive_names = lambda: set()
real_mark, app._cct_human_stopped = app._cct_human_stopped, lambda name, rows: name == "dormant-f" and rows.keys() >= ROWS.keys()
s, j, _ = req("GET", "/api/v1/chats", headers=B); by = {c["name"]: c for c in j["chats"]}
check("stopped in a terminal: does not wake on send", (s, by["dormant-f"]["wakes_on_send"]), (200, False))
app._cct_human_stopped = real_mark

# pinned and ?all
check("PATCH pinned", req("PATCH", "/api/v1/chats/pinned-h", {"pinned": True}, B)[1]["pinned"], True)
s, j, _ = req("GET", "/api/v1/chats", headers=B); by = {c["name"]: c for c in j["chats"]}
check("pinned chat now listed", by.get("pinned-h", {}).get("pinned"), True)
check("web favs see the pin", "pinned-h" in app.get_favs()[1]["favs"], True)
s, j, _ = req("GET", "/api/v1/chats?all=1", headers=B); check("?all=1 returns every known chat", sorted(c["name"] for c in j["chats"]), sorted(ROWS))

# etag
s, j, hd = req("GET", "/api/v1/chats", headers=B); tag = hd.get("ETag")
s2, _, _ = req("GET", "/api/v1/chats", headers={**B, "If-None-Match": tag}); check("ETag -> 304 when unchanged (generated is not part of it)", (bool(tag), s2), (True, 304))
RECENT[0]["unread"] = 5
s3, _, hd3 = req("GET", "/api/v1/chats", headers={**B, "If-None-Match": tag}); check("a change -> 200 with a new ETag", (s3, hd3.get("ETag") != tag), (200, True))

# archive / seen / prefs reach the web's stores
s, j, _ = req("PATCH", "/api/v1/chats/idle-b", {"archived": True}, B)
check("PATCH archived -> dock hidden (web reads it)", (s, j["name"], "idle-b" in app._dock_doc()["hidden"]), (200, "idle-b", True))
req("PATCH", "/api/v1/chats/idle-b", {"archived": False}, B); check("unarchive", "idle-b" in app._dock_doc()["hidden"], False)
s, j, _ = req("PATCH", "/api/v1/chats/idle-b", {"muted": True, "notify_on_reply": True}, B)
check("muted / notify_on_reply stored in the prefs file", (j["muted"], j["notify_on_reply"], json.load(open(os.environ["CCT_DASH_CHAT_PREFS"]))["idle-b"]), (True, True, {"muted": True, "notify_on_reply": True}))
check("bad flag type -> 400", req("PATCH", "/api/v1/chats/idle-b", {"pinned": "yes"}, B)[0], 400)
check("PATCH unknown chat -> 404", req("PATCH", "/api/v1/chats/nope", {"pinned": True}, B)[0], 404)
s, j, _ = req("POST", "/api/v1/chats/asking-c/seen", {"up_to": "a-1:0"}, B)
check("seen -> the dock's shared seen map", (s, app._dock_doc()["seen"].get("asking-c", 0) >= NOW), (200, True))
check("seen on unknown chat -> 404", req("POST", "/api/v1/chats/nope/seen", {"up_to": "x"}, B)[0], 404)

# wake
s, j, _ = req("POST", "/api/v1/hosts/host-a/wake"); check("wake without a bearer -> 401", s, 401)
s, j, _ = req("POST", "/api/v1/hosts/host-a/wake", {}, B)
check("wake: 202 + Host waking, power API called once with the CSRF header", (s, j["state"], j["can_wake"], WAKES), (202, "waking", False, [("http://100.64.0.9:8894/wake", "POST", "dashboard")]))
s, j, _ = req("POST", "/api/v1/hosts/host-a/wake", {}, B); check("repeat inside a minute: same Host, no second WoL", (s, j["state"], len(WAKES)), (202, "waking", 1))
s, j, _ = req("GET", "/api/v1/chats", headers=B); check("host shows waking in the list", {h["host"]: h["state"] for h in j["hosts"]}["host-a"], "waking")
DOWN.pop("host-a: (unreachable)"); s, j, _ = req("GET", "/api/v1/chats", headers=B); check("host answers -> up", {h["host"]: h["state"] for h in j["hosts"]}["host-a"], "up")
check("a non-wakeable host -> 404", req("POST", "/api/v1/hosts/host-b/wake", {}, B)[0], 404)
check("an unknown host -> 404", req("POST", "/api/v1/hosts/nope/wake", {}, B)[0], 404)
check("an up host -> 404", req("POST", "/api/v1/hosts/host-a/wake", {}, B)[0], 404)
DOWN["host-a: (unreachable)"] = MARK("host-a"); apiv1_chats._WAKE.clear(); WAKES.clear()
check("wake by label (lab-a) works", req("POST", "/api/v1/hosts/lab-a/wake", {}, B)[0], 202)
apiv1_chats.WAKE_URL = ""  # unset in the profile: refuse, never guess a URL
check("wake with no CCT_DASH_WAKE_URL -> 503", req("POST", "/api/v1/hosts/host-a/wake", {}, B)[0], 503)
apiv1_chats.WAKE_URL = os.environ["CCT_DASH_WAKE_URL"]
apiv1_chats._WAKE["host-a"] = time.time() - 200
s, j, _ = req("GET", "/api/v1/chats", headers=B); check("waking expires after 3 minutes -> asleep again", {h["host"]: h["state"] for h in j["hosts"]}["host-a"], "asleep")
print("\nFAILED:", check.bad) if check.bad else print("\nall passed")
check.finish()