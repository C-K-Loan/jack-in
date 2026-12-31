#!/usr/bin/env python3
"""A sleeping host (user) is not an error. Its agents stay in the list marked ASLEEP (never live), the host's one '(unreachable)' row says asleep and carries a 'wake' button; a send to one of those agents is not
refused (cct holds it, rc 9 QUEUED, delivered when the host is back) while a send to an unknown agent of a down host still is; the wake button calls the host's wake hook (once per 20 s, browser only).
Part 1: the rows and the send gate (fake ssh failing). Part 2: wake_host with a fake runner. Part 3 (Chromium): the state cell of an asleep row and the button's POST. Skips part 3 without playwright."""
import _bootstrap  # isolate the host profile/DB before importing the app
import http.server, json, os, subprocess, sys, threading, time
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import app
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:104} -> {got!r}"[:250] + ("" if ok else f"   expected {want!r}"))
# ---- part 1: user answered once (2 agents, one live), then stops answering
app._remote_hosts = lambda: ["user"]
UP = [{"name": "user:bot", "remote": True, "state": "live", "remote_state": "idle", "flags": []}, {"name": "user:old", "remote": True, "state": "dormant", "remote_state": "", "flags": []}]
app._publish_host_rows("user", UP)
class Fail:   # sshmux.run failing the way a sleeping host does
    returncode = 255; stdout = b""; stderr = b"ssh: connect to host user port 22: No route to host"
app.sshmux.run = lambda *a, **k: Fail()
rows = app._remote_rows_host("user")
by = {r["name"]: r for r in rows}
check("asleep: both agents are still listed, marked asleep + dormant (never live), plus the host's own row", sorted(by) == ["user: (unreachable)", "user:bot", "user:old"] and all(by[n]["asleep"] and by[n]["state"] == "dormant" and by[n]["remote_state"] == "asleep" for n in ("user:bot", "user:old")))
check("... and it remembers that bot was running when the host fell asleep", (by["user:bot"]["was_live"], by["user:old"]["was_live"]), (True, False))
check("the host row itself says asleep", by["user: (unreachable)"].get("asleep"), True)
app._publish_host_rows("user", rows)
again = {r["name"]: r for r in app._remote_rows_host("user")}
check("still asleep on the NEXT failed poll (the kept rows are kept again, was_live survives)", (sorted(again), again["user:bot"]["was_live"]), (["user: (unreachable)", "user:bot", "user:old"], True))
app._publish_host_rows("user", list(again.values()))
app.known_rows = lambda: {r["name"]: r for r in app._REMOTE["rows"]}
app.host_down = lambda name: "user did not answer the last poll over ssh"
r, err = app._send_target("user:bot", False, False, "hi", revive=True)
check("send to an agent that was running on the sleeping host: accepted (cct holds it), not refused", (err, bool(r and r.get("asleep"))), (None, True))
r, err = app._send_target("user:nobody", False, False, "hi", revive=True)
check("send to an unknown agent of the down host: still refused (nothing to hold it for)", (r, err and err[0], err and err[1].get("unreachable")), (None, 409, True))
# ---- the message WAITS in the dashboard (visible, cancellable) and goes the moment the host answers
app.SENDQ_ON = False; app._sendq_save = lambda: None
DOWN = {"v": True}; app.host_down = lambda name: "user did not answer" if DOWN["v"] else None
app._REMOTE["rows"] = [dict(r, asleep=True, state="dormant", was_live=r["name"] == "user:bot") for r in UP]
app.known_rows = lambda: {r["name"]: r for r in app._REMOTE["rows"]}
sent = []
app._deliver = lambda name, text, *a, **k: (app._SENDING.discard(name), sent.append(text), (200, {"ok": True, "label": "delivered"}))[2]
app._dup_check = lambda *a, **k: None
c, b = app.send_message("user:bot", "wake up call", human=True)
st = app.send_status(b.get("send_id"))[1]
check("human send to the sleeping host's agent: 202, held in the dash as 'waiting_host' (names the host), nothing delivered", (c, b.get("pending"), st["state"], st["host"], sent), (202, True, "waiting_host", "user", []))
time.sleep(2.6)
check("... and it keeps waiting while the host is down (the drain asks again, nothing typed)", (app.send_status(b["send_id"])[1]["state"], sent), ("waiting_host", []))
check("the Chats list knows the message is waiting: send_waits names the host (empty for any other agent)", (app.send_waits("user:bot"), app.send_waits("user:old")), ("user", ""))
c2, b2 = app.send_message("user:bot", "second", human=True)
c3, r3 = app.send_cancel(b2["send_id"])
check("cancel: the waiting message is called back, it never goes out, and its status says cancelled", (c3, app.send_status(b2["send_id"])[1]["result"].get("cancelled")), (200, True))
check("cancel of one that already left (or is unknown) is refused cleanly", (app.send_cancel("nope")[0],), (404,))
DOWN["v"] = False
t0 = time.time()
while not sent and time.time() - t0 < 12: time.sleep(0.2)
check("the host answers: the first message is delivered at once, the cancelled one never", sent, ["wake up call"])
check("... and the row stops saying it waits", app.send_waits("user:bot"), "")
check("cancel of a message that was already delivered is refused (409), nothing is recalled", app.send_cancel(b["send_id"])[0], 409)
check("an AUTOMATED sender (not a human) to the sleeping host is still refused, never queued", app._send_target("user:bot", False, False, "hi", revive=False)[1][0] if (setattr(app, "host_down", lambda n: "down") or True) else 0, 409)
# a host that never answered keeps nothing
app._REMOTE["rows"] = []
check("a host never heard from: only its unreachable row", [r["name"] for r in app._remote_rows_host("user")], ["user: (unreachable)"])
# ---- part 2: the wake hook
app.WAKE_HOOKS = {"user": ["/bin/true", "--no-wait"]}
ran = []
class P: pass
def runner(cmd, **k): ran.append(cmd); return P()
app._WAKE.clear()
check("wake: runs the hook once", (app.wake_host("user", runner, now=1000.0)[1].get("started"), ran), (True, [["/bin/true", "--no-wait"]]))
check("wake: a second click within 20 s does not run it again", (app.wake_host("user", runner, now=1010.0)[1].get("started"), len(ran)), (False, 1))
check("wake: after 20 s it may run again", (app.wake_host("user", runner, now=1030.0)[1].get("started"), len(ran)), (True, 2))
check("wake: a host without a hook is a 404, nothing runs", (app.wake_host("elsewhere", runner, now=5000.0)[0], len(ran)), (404, 2))
def boom(cmd, **k): raise OSError("no such file")
app._WAKE.clear(); c, b = app.wake_host("user", boom, now=9000.0)
check("wake: a hook that cannot start is a clean 500, not a crash, and does not start the cooldown", (c, b["ok"], app._WAKE.get("user")), (500, False, None))
# ---- part 3: the browser
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip browser part: no playwright"); sys.exit(1 if bad else 0)
calls = []
class H(app.H):
    pass
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
B = f"http://127.0.0.1:{srv.server_address[1]}"
app.wake_host = lambda host, *a, **k: (calls.append(host) or (200, {"ok": True, "started": True}))
with sync_playwright() as p:
    br = p.chromium.launch(); pg = br.new_page(viewport={"width": 1200, "height": 800}); errs = []; pg.on("pageerror", lambda e: errs.append(str(e)))
    pg.goto(B + "/"); pg.wait_for_function("window.__dkReady", timeout=30000)
    html = pg.evaluate("[stateCell({name:'user:bot',remote:true,asleep:true,state:'dormant',remote_state:'asleep'}),stateCell({name:'user: (unreachable)',remote:true,asleep:true,state:'dormant'}),stateCell({name:'x',state:'dormant'})]")
    check("asleep agent row: an 'asleep' chip and a wake button, not 'dormant'", ("asleep" in html[0] and "wakeb" in html[0] and 'data-wake="user"' in html[0]))
    check("the host's unreachable row: asleep chip + wake button", ("asleep" in html[1] and "wakeb" in html[1]))
    check("an ordinary dormant row is unchanged", ("dormant" in html[2] and "wakeb" not in html[2]))
    pg.evaluate("document.body.insertAdjacentHTML('beforeend','<div id=wt>'+stateCell({name:\"user: (unreachable)\",remote:true,asleep:true,state:\"dormant\"})+'</div>')")
    pg.click("#wt .wakeb"); pg.wait_for_timeout(600)
    check("clicking the wake button POSTs the host once (and the button says waking)", (calls, "waking" in pg.inner_text("#wt .wakeb")), (["user"], True))
    rowh = pg.evaluate("dkRowHtml('user:bot',{x:{waits:'user',sendq:1}})+'|'+dkRowHtml('user:bot',{x:{sendq:1}})").split("|")
    check("Chats list / phone list row: a waiting message shows the hourglass badge naming the host; a plain queued one does not", ("waits for user" in rowh[0] and "⏳" in rowh[0], "⏳" in rowh[1]), (True, False))
    check("no page errors", errs, [])
    br.close()
sys.exit(1 if bad else 0)
