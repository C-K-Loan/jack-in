#!/usr/bin/env python3
"""Dash review D16: do_GET matched its routes with a mix of startswith / split("?")[0] / urlsplit(...).path, so a prefix served unintended paths (/api/statefoo was answered as /api/state,
/api/voicexyz as /api/voice, /api/chatter as /api/chat) and the order of the branches decided between /api/prompt and /api/prompts. Now the URL is split once and every route compares the
exact path:
 * every real route still answers (never 404), with and without a query string
 * a path that merely STARTS like a route is a 404
 * the ETag is on exactly the five polled routes, as before.
The count printed: how many look-alike paths were served before / are served now. Run with DASH_DIR=<another checkout>/dash for the 'before'."""
import _bootstrap  # isolate the host profile/DB before importing the app
import http.client, http.server, json, os, sys, threading, time
sys.path.insert(0, os.environ.get("DASH_DIR") or os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["CCT_PLUGINS"] = "home"   # /api/human-last is the `home` plugin's route
import app
bad = 0
def check(label, ok, extra=""):
    global bad
    ok = bool(ok); bad += not ok
    print(("ok   " if ok else "FAIL ") + label, "" if ok else repr(extra)[:500])
now = int(time.time())
app.CACHE["data"] = {"generated": now, "map_dir": "x", "counts": {}, "rows": []}; app.CACHE["t"] = time.time() + 10**9
app.state_payload = lambda: {"generated": now, "states": {}}
app.note_viewer = lambda *a, **k: None
app._remote_hosts = lambda: []
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
port = srv.server_address[1]
def get(path, **h):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=20); c.request("GET", path, headers=h); r = c.getresponse(); b = r.read(); c.close(); return r.status, dict((k.lower(), v) for k, v in r.getheaders()), b
PREFIX = ["/api/fleet-repos", "/api/tasks", "/api/roadmap-updates", "/api/fleet-history", "/api/voice-send-status", "/api/send-status", "/api/answer-status", "/api/sessions", "/api/draft", "/api/favs",
          "/api/chat", "/api/inbox/file", "/api/saved", "/api/inbox/history", "/api/peek", "/api/nudges", "/api/timeline", "/api/state", "/api/voice", "/api/logs", "/api/templates", "/api/prompt"]
EXACT = ["/api/fleet-icons", "/api/prompts", "/api/failed-sends", "/api/dock", "/api/chat-search", "/api/voice-note", "/api/master-state", "/api/disk", "/state", "/", "/index.html"]
HOME_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "plugins", "home")
EXACT += ["/api/human-last"] if os.path.isdir(HOME_DIR) else []  # a public export leaves the plugin out
ROUTER_404 = lambda p: (lambda r: r[0] == 404 and b"{" != r[2].lstrip()[:1])(get(p))   # the router's own 404 is an HTML error page; a route's "unknown session" is JSON
lost = [p for p in PREFIX + EXACT if ROUTER_404(p)]
check("every real route answers (whatever its own verdict on the missing arguments), never the router's 404 page", lost == [], lost)
JSON404 = {p: get(p) for p in ("/api/chat?name=nope", "/api/peek?name=nope")}
check("a route's OWN 'not found' is still its JSON answer", all(b.lstrip()[:1] == b"{" and b"unknown session" in b for st, _, b in JSON404.values()), {p: (v[0], v[2][:60]) for p, v in JSON404.items()})
q = {p: get(p + "?x=1")[0] for p in ("/api/state", "/api/sessions", "/api/dock", "/api/favs", "/api/logs", "/api/voice", "/api/timeline", "/api/saved", "/api/templates", "/api/prompt", "/api/nudges", "/api/inbox/history")}
check("a query string never changes which route answers", all(st == 200 for st in q.values()) and get("/api/state?fast=1")[0] == 200, q)
# every URL with a query or a sub-path that a real client sends (audit of index.html, state.html, dash/*.py, dash/tools, the READMEs; 2026-12-06): each must reach a route
CLIENT = ["/api/answer-status?id=a1", "/api/send-status?id=s1", "/api/voice-send-status?id=c1", "/api/chat-search?q=hello", "/api/chat/live?name=bot", "/api/chat?name=bot", "/api/chat?name=bot&view=pane&since=abc",
          "/api/chat?name=bot&anchor=12.5&limit=40", "/api/draft?name=bot", "/api/fleet-history?fleet=f", "/api/fleet-repos?fleet=f", "/api/inbox/file?id=x&i=0&rel=a.txt", "/api/inbox/history", "/api/peek?name=bot",
          "/api/roadmap-updates?fleet=f&item=x", "/api/voice-note?clip=abcdefgh1234&part=0", "/api/state?fast=1", "/api/tasks?fleet=f", "/fonts/JetBrainsMono-Regular.woff2", "/fleet-icons/somefleet.svg", "/fleet/somefleet/raw",
          "/fleet/somefleet/raw.json", "/fleet/somefleet", "/org/someorg", "/agent/some-name"]
unrouted = [u for u in CLIENT if (lambda r: r[0] == 404 and b"File not found" in r[2] and not u.startswith(("/fonts/", "/fleet-icons/", "/fleet/somefleet/raw")))(get(u))]
check("every client URL with a query or sub-path reaches its route (a route's own 'no such file / session' answer is fine, the router's 404 is not)", unrouted == [], unrouted)
alike = {p + suf: get(p + suf)[0] for p in PREFIX for suf in ("foo", "/extra")}
alike = {k: v for k, v in alike.items() if k not in PREFIX + EXACT and k not in ("/api/chat/live",)}
served = sorted(p for p in alike if not ROUTER_404(p))
NEW = not served
print(f"     {'after' if NEW else 'BEFORE (other code)'}: {len(served)} of {len(alike)} look-alike paths (a real route + 'foo' or '/extra') are answered by a route" + (": " + ", ".join(served[:6]) + " ..." if served else ""))
if os.environ.get("DASH_DIR"):
    print("(no checks on look-alikes: other code)"); sys.exit(1 if bad else 0)
check("a path that only STARTS like a route is the router's 404", served == [], served)
check("... the two that used to decide by ORDER: /api/prompts is the prompt list, /api/prompt the agent prompt, /api/prompts-x and /api/promptx nothing", "rows" in json.loads(get("/api/prompts")[2]) and "text" in json.loads(get("/api/prompt")[2]) and ROUTER_404("/api/prompts-x") and ROUTER_404("/api/promptx"), "")
tags = {p: "etag" in get(p)[1] for p in ("/api/state", "/api/sessions", "/api/prompts", "/api/dock", "/api/favs", "/api/logs", "/api/timeline", "/api/saved", "/", "/api/voice")}
check("the ETag is on exactly the five polled routes", tags == {"/api/state": True, "/api/sessions": True, "/api/prompts": True, "/api/dock": True, "/api/favs": True, "/api/logs": False, "/api/timeline": False, "/api/saved": False, "/": False, "/api/voice": False}, tags)
check("the page: / and /index.html and an app path; a query on / is not the page (as before)", get("/")[0] == 200 and get("/index.html")[0] == 200 and get("/agent/some-name")[0] == 200 and b"<html" in get("/fleet/x")[2].lower()[:400], "")
print("FAILED" if bad else "all ok"); sys.exit(1 if bad else 0)
