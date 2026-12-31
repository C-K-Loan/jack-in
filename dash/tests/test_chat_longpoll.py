#!/usr/bin/env python3
"""M19/M20: the open chat no longer polls /api/chat every second. An UNCHANGED answer is HELD by the server (long-poll, `wait=`) until the transcript token / the chat state changes or 25 s pass (1 s while the
agent works: its strip moves without a transcript write); the browser chains the next poll at once. So a reply shows within ~100 ms of the transcript write and an idle chat costs ~1 request / 25 s.
Part 1: chat_payload_wait on a fake clock. Part 2 (browser, Chromium): request count while idle + latency of a new message. Skips part 2 without playwright."""
import _bootstrap  # isolate the host profile/DB before importing the app
from _phone import seed_dock
import http.server, json, os, sys, tempfile, threading, time, types, subprocess
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import app
bad = 0
def check(label, got, want=True):
    global bad
    if want is True or want is False: pass
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:100} -> {got!r}"[:240] + ("" if ok else f"   expected {want!r}"))
# ---- part 1: the hold, on a fake clock
T = {"now": 0.0, "tok": "t1", "state": "idle", "src": "transcript"}
calls = []
def fake_payload(name, view="", since="", anchor=None, limit=150):
    calls.append(T["now"])
    base = {"name": name, "live": True, "can_send": True, "state": {"state": T["state"]}, "source": T["src"]}
    if since and since == T["tok"]: return 200, {**base, "unchanged": True, "token": T["tok"]}
    return 200, {**base, "token": T["tok"], "items": [{"id": "1"}]}
def clock(): return T["now"]
def sleep(s): T["now"] += s; HOOK[0](T["now"])
HOOK = [lambda t: None]
real = app.chat_payload; app.chat_payload = fake_payload
PROBES = []
def fake_probe(name, limit):
    PROBES.append(T["now"]); return (T["tok"], T["state"])
W = lambda **k: app.chat_payload_wait("a", "", k.get("since", "t1"), None, 150, k.get("wait", 25), sleep, clock, gone=k.get("gone"), probe=fake_probe)
c, r = W(wait=0); check("no wait: answered at once, not held", (r.get("unchanged"), r.get("held"), T["now"]), (True, None, 0.0))
c, r = app.chat_payload_wait("a", "", "", None, 150, 25, sleep, clock, probe=fake_probe); check("no `since` (first load): answered at once", (r.get("held"), "items" in r, T["now"]), (None, True, 0.0))
T["now"] = 0.0; calls.clear(); c, r = W(); check("idle + unchanged: held for the full 25 s, then answers unchanged", (r.get("unchanged"), r.get("held"), round(T["now"])), (True, True, 25))
check("... and the payload was built only TWICE in the whole 25 s hold (before and at the end), the rest were stat probes (it was ~250 builds)", len(calls) <= 2 and len(PROBES) > 200)
print("     (builds:", len(calls), "probes:", len(PROBES), ")")
T["now"] = 0.0; calls.clear(); c, r = W(gone=lambda: T["now"] >= 0.5); check("the browser aborted the request (gone): the hold stops at once, no build", (round(T["now"], 1) <= 0.6, len(calls)), (True, 1))
T["now"] = 0.0; calls.clear(); HOOK[0] = lambda t: T.update(tok="t2") if t >= 0.3 else None
c, r = W(); check("the transcript changes 0.3 s in: answered within 0.1 s of it (reply latency), with the new items", (round(T["now"], 1), "items" in r, r.get("held")), (0.3, True, True))
HOOK[0] = lambda t: None; T.update(tok="t1", now=0.0)
HOOK[0] = lambda t: T.update(state="working") if t >= 0.5 else None
c, r = W(); check("the chat's STATE changes (idle -> working) while held: answered at once", (round(T["now"], 1) <= 0.6, r["state"]["state"]), (True, "working"))
HOOK[0] = lambda t: None; T.update(now=0.0, state="working")
c, r = W(); check("an agent that is WORKING is held only ~2 s (its live strip has no transcript token; WO-A3: was 1 s)", (1.9 <= T["now"] <= 2.1, r.get("held")), (True, True))
T.update(now=0.0, state="working"); c, r = app.chat_payload_wait("a", "", "t1", None, 150, 25, sleep, clock, probe=fake_probe, pushed=True)
check("WO-A3: a working agent whose strip rides the live stream (es=1) is held like an idle one (25 s, not 1 s)", (round(T["now"]), r.get("held")), (25, True))
T.update(now=0.0); HOOK[0] = lambda t: T.update(tok="t2") if t >= 0.3 else None; c, r = app.chat_payload_wait("a", "", "t1", None, 150, 25, sleep, clock, probe=fake_probe, pushed=True)
check("... and a transcript write still answers it within 0.1 s (reply-shown latency does not move)", (round(T["now"], 1), "items" in r), (0.3, True)); HOOK[0] = lambda t: None; T.update(tok="t1", now=0.0)
T.update(now=0.0, state="idle", src="pane"); c, r = W(); check("a pane view / remote chat is not held", (r.get("held"), T["now"]), (None, 0.0))
T.update(src="transcript"); c, r = W(wait=100); T["now"] = 0.0
c, r = app.chat_payload_wait("a", "", "t1", None, 150, 100, sleep, clock, probe=fake_probe); check("the wait is capped at 25 s whatever the client asks", round(T["now"]), 25)
import socket as _so
sa, sb = _so.socketpair()
check("client_gone on a real socket: open and quiet = not gone", app.client_gone(sa), False)
sb.send(b"GET /next"); check("... a pipelined next request (bytes pending) is not 'gone'", app.client_gone(sa), False)
sa.recv(100); sb.close(); check("... the peer closed (browser aborted): gone", app.client_gone(sa), True)
sa.close()
# the lost wake-up: a transcript write that lands WHILE the payload is built. The baseline of the hold was read after the build, so it swallowed that write and the hold sat out its whole wait.
def racy_payload(name, view="", since="", anchor=None, limit=150):
    out = fake_payload(name, view, since, anchor, limit)
    if T.get("race"): T.update(tok="t2", race=False)   # the write lands after the build looked, before the hold took its baseline
    return out
app.chat_payload = racy_payload
T.update(now=0.0, tok="t1", state="idle", src="transcript", race=True); c, r = W()
check("a write DURING the payload build still answers the hold (within 0.1 s, new items), it does not sit out 25 s", (round(T["now"], 1), "items" in r, r.get("held")), (0.1, True, True))
T.update(now=0.0, tok="t1", race=True); first = []
def late_probe(name, limit):
    first.append(1); return None if len(first) == 1 else (T["tok"], T["state"])
c, r = app.chat_payload_wait("a", "", "t1", None, 150, 25, sleep, clock, probe=late_probe)
check("a chat not probeable before the build but probeable after it is still held on a fresh baseline (old behaviour)", (round(T["now"]), r.get("held")), (25, True))
T.update(now=0.0, tok="t1", race=False, src="pane"); c, r = app.chat_payload_wait("a", "pane", "t1", None, 150, 25, sleep, clock, probe=fake_probe)
check("a pane view takes no baseline at all", (r.get("held"), T["now"]), (None, 0.0)); T.update(src="transcript")
T.update(tok="t1", now=0.0, race=True)
def probe_n(name, limit): return (T["tok"], T["state"])
r = app.chat_batch([("a", "t1", 0)], 25, sleep=sleep, clock=clock, probe=probe_n)
check("chat_batch: a write DURING the build answers the hold within 0.1 s too", (round(T["now"], 1), r["a"].get("held"), "items" in r["a"]), (0.1, True, True))
T.update(race=False)
app.chat_payload = real
if os.environ.get("DASH_NO_BROWSER"): sys.exit(1 if bad else 0)
# ---- part 2: the browser
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip browser part: playwright not installed"); sys.exit(1 if bad else 0)
now = int(time.time())
NAMES = ["qbot"]
rows = [{"name": "qbot", "engine": "claude", "cwd": "/tmp", "mapping_uuid": "u-qbot", "fleet": "t", "state": "live", "flags": [], "loc": "linux/host-c", "ram_mb": 10, "procs": 1, "junk": False, "msg_ts": now,
         "tx_bytes": 1, "tx_mtime": now, "age_ts": now, "age_src": "message", "age_txt": "", "model": "m", "live_uuid": "unknown"}]
d = tempfile.mkdtemp(); app.SENDLOG = os.path.join(d, "sends.jsonl"); app.DOCK_FILE = os.path.join(d, "dock.json")
open(app.SENDLOG, "w").write(json.dumps({"ts": now - 100, "name": "qbot", "sender": "user", "rc": 0}) + "\n")
app.CACHE["data"] = {"generated": now, "map_dir": "x", "counts": {}, "rows": rows}; app.CACHE["t"] = time.time() + 10**9
app.tmux_sessions = lambda: {"qbot": 1}; app._capture = lambda n: "screen"; app.live_tail = lambda n, e: None
app.known_rows = lambda: {r["name"]: {**r, "mapping_uuid": "u-" + r["name"]} for r in rows}
app.agent_queued = lambda n: 0; app.SENDQ_ON = False
iso = lambda t: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))
ST = {"n": 1, "t": 0.0}
def payload(name, view="", since="", anchor=None, limit=150):
    tok = f"tok{ST['n']}"
    base = {"name": name, "engine": "claude", "live": True, "can_send": True, "state": {"state": "idle"}, "source": "transcript", "file": "f", "model": "m", "live_now": None, "live_reply": False}
    if since and since == tok: return 200, {**base, "unchanged": True, "token": tok}
    items = [{"id": str(i), "role": "assistant" if i % 2 else "user", "text": f"message {i}", "ts": iso(now - 100 + i)} for i in range(ST["n"] + 1)]
    return 200, {**base, "token": tok, "rev": "r%d" % ST["n"], "items": items, "more": False, "capped": False, "limit": 150, "mtime": 1}
app.chat_payload = payload
app._chat_probe = lambda name, limit: (ST["n"], True, "idle", None, 0)   # (the stat token of the fake transcript: it changes when the test adds a message)
REQ = []
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
B = f"http://127.0.0.1:{srv.server_address[1]}"
with sync_playwright() as p:
    br = p.chromium.launch(); pg = br.new_page(viewport={"width": 1300, "height": 900})
    pg.on("request", lambda r: REQ.append((time.time(), r.url)) if "/api/chat?" in r.url else None)
    seed_dock(pg, [], [], True); pg.goto(B + "/"); pg.wait_for_selector("#dock", timeout=30000); pg.wait_for_timeout(1500)
    pg.evaluate("openFullChat('qbot','')"); pg.wait_for_selector(".cw.full .cwlog .m", timeout=15000); pg.wait_for_timeout(1500)
    n0 = len(REQ); pg.wait_for_timeout(4000); n1 = len(REQ)
    check("an idle open chat: at most 2 /api/chat requests in 4 s (it polled ~4 before: one per second)", n1 - n0 <= 2, True)
    print("     (requests in 4 s:", n1 - n0, ")")
    t0 = time.time(); ST["n"] = 2
    try: pg.wait_for_function("document.querySelectorAll('.cw.full .cwlog .m').length>=3", timeout=5000)
    except Exception: pass
    dt = time.time() - t0
    check("a new message (transcript changed) shows up within 1 s (the held request answers at once)", dt < 1.0 and pg.evaluate("document.querySelectorAll('.cw.full .cwlog .m').length") >= 3, True)
    print("     (latency s:", round(dt, 2), ")")
    check("one held request per tab, for the chat on screen only: alone it may hold; with another chat already holding it may not; a chat that is not on screen may not", pg.evaluate("(()=>{const c=CH.get('qbot'),z={holding:false};const a=chatMayHold('qbot',c);CH.set('zz',{holding:true});const b=chatMayHold('qbot',c);CH.delete('zz');CH.set('zz',z);const d=chatMayHold('zz',z);CH.delete('zz');return [a,b,d]})()"), [True, False, False])
    # a send forces a refresh (token cleared): it must cut the held request short, with the transcript UNCHANGED
    pg.wait_for_timeout(500); n = len(REQ); pg.evaluate("(()=>{const c=CH.get('qbot');c.rev='';c.token='';loadChat('qbot')})()"); pg.wait_for_timeout(700)
    fresh = [u for _, u in REQ[n:] if "since=" not in u]
    check("a FORCED refresh (token cleared, e.g. after a send) is not stuck behind the held request: a fresh full load goes out within 0.7 s", len(fresh) >= 1, True)
    print("     (fresh loads:", len(fresh), ")")
    br.close()
sys.exit(1 if bad else 0)
