#!/usr/bin/env python3
"""Window tiling, step 3: ONE shared poll for N tiles. Part 1 (server): chat_batch answers N chats in one call, holds while every one is unchanged and returns the moment ANY changes, never holds without
tokens / without wait / for an unprobeable chat, caps the batch at 6. Part 2 (Chromium): with 3 tiles open the page sends /api/chats (one request) and NO per-chat /api/chat polls; a change in ONE chat's
transcript shows up in its tile; a one-tile chat still polls /api/chat exactly as before."""
from _pageerr import page_errors
import _bootstrap  # isolate the host profile/DB before importing the app
import http.server, json, os, sys, threading, time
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
    print(f"{'ok  ' if ok else 'FAIL'} {label:100} -> {got!r}"[:250] + ("" if ok else f"   expected {want!r}"))
VER = {"abot": 1, "bbot": 1, "cbot": 1}
def payload(name, view="", since="", anchor=None, limit=0):
    tok = f"t{VER[name]}"
    base = {"name": name, "engine": "claude", "live": True, "can_send": True, "state": {"state": "idle"}, "source": "transcript", "file": "f", "live_now": None}
    if since == tok: return 200, {**base, "unchanged": True}
    return 200, {**base, "token": tok, "rev": tok, "more": False, "items": [{"id": "1", "role": "assistant", "text": f"{name} says v{VER[name]}", "ts": "2026-01-01T00:00:00Z"}]}
app.chat_payload = payload
# ---- part 1: server
clock = [0.0]; slept = [0]
def sleep(s):
    clock[0] += s; slept[0] += 1
    if slept[0] == 5: VER["bbot"] += 1   # one chat changes while held
probe = lambda n, l: (VER[n],)
r = app.chat_batch([("abot", "t1", 0), ("bbot", "t1", 0), ("cbot", "t1", 0)], 0)
check("no wait: answered at once, every chat unchanged", [bool(r[n].get("unchanged")) for n in r], [True, True, True])
VER["bbot"] = 1; clock[0] = 0; slept[0] = 0
r = app.chat_batch([("abot", "t1", 0), ("bbot", "t1", 0), ("cbot", "t1", 0)], 25, sleep=sleep, clock=lambda: clock[0], probe=probe)
check("held while all unchanged; returns when ONE changes (after 5 steps, well before 25 s) with its new items, the others unchanged", (slept[0], clock[0] < 2, "v2" in json.dumps(r["bbot"]), r["abot"].get("unchanged"), r["bbot"].get("held")), (5, True, True, True, True))
clock[0] = 0; slept[0] = 0; VER["bbot"] = 1
r = app.chat_batch([("abot", "", 0), ("bbot", "t1", 0)], 25, sleep=sleep, clock=lambda: clock[0], probe=probe)
check("a chat without a token (first load) is answered at once, never held", (slept[0], "items" in r["abot"]), (0, True))
r = app.chat_batch([("abot", "t1", 0), ("bbot", "t1", 0)], 25, sleep=sleep, clock=lambda: clock[0], probe=lambda n, l: None)
check("an unprobeable chat (remote) means no hold", slept[0], 0)
r = app.chat_batch([(f"abot", "t1", 0)] * 3 + [("bbot", "t1", 0), ("cbot", "t1", 0)] * 3, 0)
check("the batch is capped at 6 chats", len(app.chat_batch([("abot", "t1", 0)] * 9 + [("bbot", "t1", 0)] * 9, 0)) <= 6, True)
# ---- part 2: browser
now = int(time.time()); NAMES = ["abot", "bbot", "cbot"]
def mk(n): return {"name": n, "engine": "claude", "cwd": "/tmp", "mapping_uuid": "", "fleet": "t", "state": "live", "flags": [], "loc": "linux/host-c", "ram_mb": 10, "procs": 1, "junk": False, "msg_ts": now, "tx_bytes": 1, "tx_mtime": now, "age_ts": now, "age_src": "message", "age_txt": "", "model": "m", "live_uuid": "unknown"}
app.CACHE["data"] = {"generated": now, "map_dir": "x", "counts": {}, "rows": [mk(n) for n in NAMES]}; app.CACHE["t"] = time.time() + 10**9
app.tmux_sessions = lambda: {n: 1 for n in NAMES}
app.known_rows = lambda: {n: {"name": n, "engine": "claude", "mapping_uuid": "u-" + n} for n in NAMES}
app._chat_probe = lambda n, l: (VER[n],)
VER.update({"abot": 1, "bbot": 1, "cbot": 1})
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
B = f"http://127.0.0.1:{srv.server_address[1]}"
with sync_playwright() as p:
    br = p.chromium.launch(); pg = br.new_page(viewport={"width": 1440, "height": 900}); errs = []; pg.on("pageerror", lambda e: errs.append(str(e)))
    reqs = []; pg.on("request", lambda r: reqs.append(r.url.split("?")[0].replace(B, "")) if "/api/chat" in r.url else None)
    pg.goto(B + "/"); pg.wait_for_function("window.__dkReady", timeout=30000)
    pg.evaluate("openFullChat('abot')"); pg.wait_for_selector(".cw.full .cwin textarea", timeout=20000); pg.wait_for_timeout(3500)
    one = [x for x in reqs if x == "/api/chat"]
    check("one tile: the normal per-chat poll (/api/chat) runs, no batch", (len(one) >= 1, "/api/chats" in reqs), (True, False))
    for n in ("bbot", "cbot"): pg.evaluate("n=>dkPush({touch:n})", n)
    pg.wait_for_selector('#dock .dkrow[data-dk="cbot"]', timeout=20000)
    m0 = len(reqs)
    for n, k in (("bbot", "Alt+Backslash"), ("cbot", "Alt+Minus")):
        pg.keyboard.press(k); pg.click(f'#dock .dkrow[data-dk="{n}"]'); pg.wait_for_function("k=>document.querySelectorAll('.cw.full.tile').length===k", arg=2 if n == "bbot" else 3, timeout=20000)
    pg.wait_for_timeout(2500); mark = len(reqs); pg.wait_for_timeout(6000)
    seen = reqs[mark:]
    check("three tiles: the page polls through /api/chats and sends NO per-chat /api/chat", (reqs[m0:].count("/api/chats") >= 1, seen.count("/api/chat")), (True, 0))
    check("... and not N polls a second: at most 8 requests in 6 s for three tiles (held, 1 per change/second)", len(seen) <= 8, True)
    VER["bbot"] += 1
    pg.wait_for_function("[...document.querySelectorAll('.cw.tile .cwlog')].some(l=>l.textContent.includes('bbot says v2'))", timeout=8000)
    check("a change in ONE chat's transcript shows in its tile within seconds, through the shared poll", True, True)
    check("no page errors", page_errors(errs), [])
    br.close()
sys.exit(1 if bad else 0)
