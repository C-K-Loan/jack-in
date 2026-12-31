#!/usr/bin/env python3
"""USER 2026-12-11: the Chats list moved agents to the top (and showed '3m') because cct-harness-system nudged them ("Status is stale (>2 h)") and they answered, though USER touched nothing. Now a turn the harness
started (its prompt and the agent's answers to it) is not chat activity: not for the time shown, not for the order. A real USER message, an agent-to-agent message and the agent's own work still count."""
import _bootstrap  # isolate the host profile/DB before importing the app
import _oldnames  # noqa: F401  # made-up old names
import http.server, json, os, sys, tempfile, threading, time
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip: playwright not installed"); sys.exit(0)
import app
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:100} -> {got!r}"[:300] + ("" if ok else f"   expected {want!r}"))
now = int(time.time()); H = 3600
iso = lambda t: time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(t))
def row(kind, t, text): return json.dumps({"type": kind, "timestamp": iso(t), "message": {"role": kind, "content": text}}, separators=(",", ":"))
tmp = tempfile.mkdtemp()
def tx(name, rows):
    p = os.path.join(tmp, name + ".jsonl"); open(p, "w").write("\n".join(rows) + "\n"); return p
# nudged: USER talked 5 h ago, the harness nudged 3 min ago and the agent answered; asked: the same but USER's own message came 3 min ago; peer: an agent-to-agent message 3 min ago; work: own work after the nudge
nudged = tx("nudged", [row("user", now - 5 * H, "hi"), row("assistant", now - 5 * H + 5, "hello"), row("user", now - 190, "[from cct-harness-system] Status is stale (>2 h): refresh"), row("assistant", now - 170, "done")])
asked = tx("asked", [row("user", now - 5 * H, "hi"), row("user", now - 190, "[from cct-harness-system] Status is stale (>2 h): refresh"), row("assistant", now - 170, "done"), row("user", now - 120, "[from oldhuman@iphone] and now this"), row("assistant", now - 100, "ok")])
peer = tx("peer", [row("user", now - 5 * H, "hi"), row("user", now - 190, "[from cct-harness-system] YO"), row("assistant", now - 170, "yo"), row("user", now - 100, "[from other-master] a real peer message")])
reaper = tx("reaper", [row("user", now - 5 * H, "hi"), row("user", now - 190, "[from cct-reaper] can I reap you?"), row("assistant", now - 170, "KEEP")])
f = lambda p, kind: app.last_msg_ts(p, kind=kind)
check("the harness turn is still 'activity' for the nudge clock (msg_ts unchanged)", f(nudged, 0), now - 170)
check("... but not chat activity: the last chat message is USER's, 5 h ago", f(nudged, 1), now - 5 * H + 5)
check("a real USER message after a nudge counts", (f(asked, 1), f(asked, 0)), (now - 100, now - 100))
check("an agent-to-agent message and its reply are WORK (nudge clock) but do not bump the chat", (f(peer, 1), f(peer, 2)), (now - 5 * H, now - 100))
check("a reaper turn is no chat activity either", f(reaper, 1), now - 5 * H)
# the last-message line of the chat payload: the same rule on chat items
it = lambda role, ts, who=None, human=False: {"id": "x", "role": role, "ts": iso(ts), "text": role, **({"who": who, "human_cli": human} if who else {})}
last, _ = app._last_of(200, {"items": [it("user", now - 5 * H), it("assistant", now - 5 * H + 5), it("peer", now - 190, "cct-harness-system"), it("assistant", now - 170)]})
check("chat payload: the nudge's answer is not the last message", (last or {}).get("ts"), now - 5 * H + 5)
last, _ = app._last_of(200, {"items": [it("peer", now - 190, "cct-harness-system"), it("assistant", now - 170), it("peer", now - 120, "oldhuman@iphone", True), it("assistant", now - 100)]})
check("chat payload: a human message after the nudge reopens the chat", (last or {}).get("ts"), now - 100)
last, _ = app._last_of(200, {"items": [it("user", now - 5 * H), {**it("peer", now - 190, "other-master"), "id": "9:relay1"}, it("assistant", now - 170)]})
check("chat payload: a peer message relayed INSIDE a running turn does not end the human's turn", (last or {}).get("ts"), now - 170)
last, _ = app._last_of(200, {"items": [it("user", now - 5 * H), it("peer", now - 190, "other-master"), it("assistant", now - 170), it("note", now - 150), it("assistant", now - 140)]})
check("chat payload: a reply to a peer message (or to a notification) does not bump the chat", (last or {}).get("ts"), now - 5 * H)
# the list on screen
def mk(n, msg, chat): return {"name": n, "engine": "claude", "cwd": "/tmp", "mapping_uuid": "u-" + n, "fleet": "f", "state": "live", "flags": [], "loc": "linux/user", "ram_mb": 10, "procs": 1, "junk": False,
        "msg_ts": msg, "chat_ts": chat, "tx_bytes": 1, "tx_mtime": now - 100, "activity": now - 5, "age_ts": msg, "age_src": "message", "age_txt": "", "model": "m", "live_uuid": "unknown"}
ROWS = [mk("nudged", now - 170, now - 5 * H + 5), mk("asked", now - 100, now - 100), mk("older", now - 8 * H, now - 8 * H)]
app.CACHE["data"] = {"generated": now, "map_dir": "x", "counts": {}, "rows": ROWS}; app.CACHE["t"] = time.time() + 10**9
app.tmux_sessions = lambda: {r["name"]: 1 for r in ROWS}
app.known_rows = lambda: {r["name"]: dict(r) for r in ROWS}
app._row_paths = lambda r: ["/t/" + r["name"]]
for r in ROWS: app.CONV_INDEX.d["/t/" + r["name"]] = {"size": 1, "mtime": now, "lh": r["chat_ts"]}
app._sendlog_last = lambda: {}
app._last_msgs = lambda n: (None, [])
more = {m["name"]: m["ts"] for m in app.dock_payload()["more"]}
check("server list: a nudged agent is dated by its last chat message, not the nudge answer", (more["nudged"], more["asked"]), (now - 5 * H + 5, now - 100))
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
with sync_playwright() as p:
    br = p.chromium.launch(); pg = br.new_page(viewport={"width": 1440, "height": 900})
    pg.goto(f"http://127.0.0.1:{srv.server_address[1]}/"); pg.wait_for_function("window.__dkReady&&rows.length>=3", timeout=30000); pg.evaluate("openFullChat('asked')"); pg.wait_for_function("dkFilterList().length>=3", timeout=20000)
    pg.evaluate("(async()=>{await load();await dkPoll();dkRender()})()"); pg.wait_for_timeout(300)
    check("the page: a chat USER wrote in is above the nudged one, which sits at its 5 h", pg.evaluate("dkFilterList().map(f=>[f.r.name,f.ts])"), [["asked", now - 100], ["nudged", now - 5 * H + 5], ["older", now - 8 * H]])
    br.close()
sys.exit(1 if bad else 0)
