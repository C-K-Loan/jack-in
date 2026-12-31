#!/usr/bin/env python3
"""The chat of a SLEEPING agent (a message to a sleeping agent should wake it). can_send false + wakes_on_send true: the box says sending will wake it, a plain send
POSTs WITHOUT park, the row shows 'waking it' while the server resumes the agent, then delivered. The explicit opt-in 'don't wake it' ticks -> POST park:true. A session the human stopped
(wakes_on_send false) parks by default and says so. A failed resume that cct parked shows the warning, not a delivered tick. A running agent has no checkbox. Chromium + WebKit
phone. /api/send, /api/send-status and /api/chat are mocked: nothing is sent."""
from _port import free_port
from _pageerr import page_errors
import _bootstrap  # isolate the host profile/DB before importing the app
from _phone import submit_full
import json, os, subprocess, sys, time, urllib.request
D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip: no playwright"); sys.exit(0)
PORT = free_port()
srv = subprocess.Popen([sys.executable, f"{D}/fixture.py", "--port", str(PORT)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
bad = 0
def check(label, ok, extra=""):
    global bad
    bad += not ok
    print(("ok   " if ok else "FAIL ") + label, "" if ok else repr(extra)[:300])
SENT = []; MODE = {"chat": "asleep", "hold": False, "result": None}
def chat_route(r):
    asleep = MODE["chat"] in ("asleep", "stopped")
    r.fulfill(status=200, content_type="application/json", body=json.dumps({"name": "alpha-manager", "engine": "claude", "live": not asleep, "can_send": not asleep, "wakes_on_send": MODE["chat"] == "asleep",
              "state": None, "source": "transcript", "file": "f", "rolled": False, "mtime": 1, "rev": "r%d" % time.time(), "token": "t-" + MODE["chat"], "items": [], "more": False, "capped": False, "limit": 150, "live_now": None}))
def send_route(r):
    SENT.append(json.loads(r.request.post_data or "{}"))
    r.fulfill(status=202, content_type="application/json", body=json.dumps({"ok": True, "pending": True, "queued": True, "ahead": 0, "send_id": "sid%d" % len(SENT)}))
POLLS = {}
def status_route(r):
    sid = r.request.url.split("id=")[-1]; n = POLLS[sid] = POLLS.get(sid, 0) + 1
    if MODE["hold"] or n < 3:   # "hold": the agent stays 'waking' until the test has looked at the row (not for a number of polls: a loaded host can miss those)
        body = {"state": "sending", "waking": True}
    else:
        body = {"state": "done", "code": 200, "result": MODE["result"] or {"ok": True, "rc": 0, "kind": "ok", "label": "woke it (it was asleep), then delivered and verified", "woke": True, "payload": "x", "sent_as": "me"}}
    r.fulfill(status=200, content_type="application/json", body=json.dumps(body))
GUARD = 60   # seconds: only the last guard, every wait below ends on a state the page or a mock route sets
def until(pg, what, f):
    """Wait for a Python-side state (what a mock route recorded) by pumping the page's events; on the guard it says what it waited for and falls through, so the check after it reports."""
    end = time.time() + GUARD
    while not f() and time.time() < end: pg.wait_for_timeout(20)
    f() or print(f"gave up after {GUARD}s waiting for: {what}")
def settle(pg, what, js):
    """Wait for a page-side state; on the guard it says what it waited for."""
    ok = False
    try:
        pg.wait_for_function(js, timeout=GUARD * 1000); ok = True
    finally:
        ok or print(f"gave up after {GUARD}s waiting for: {what} [{js}]")
C = "CH.get('alpha-manager')"
def chat_is(pg, mode):
    """the page has processed a /api/chat answer of this mode (placeholder and hint are painted in the same task as the token)"""
    settle(pg, f"the page to process the '{mode}' chat answer", f"!!{C}&&{C}.token==='t-{mode}'")
def result_shown(pg):
    settle(pg, "the send's final result under the box", "document.querySelector('.cw.full .cwres').textContent!==''")
def sends_done(pg):
    settle(pg, "every send to finish", f"!({C}.pend||[]).some(p=>!p.done&&!p.fail)")
def open_chat(pg):
    pg.goto(f"http://127.0.0.1:{PORT}/agent/alpha-manager?full=1", timeout=GUARD * 1000)
    pg.wait_for_selector(".cw.full .cwin textarea", timeout=GUARD * 1000)
def run(pg, label):
    open_chat(pg); chat_is(pg, "asleep")
    ta = ".cw.full .cwin textarea"
    ph = pg.get_attribute(ta, "placeholder")
    check(f"{label}: asleep box says sending will wake it", "wake" in ph.lower() and "parked" not in ph.lower(), ph)
    check(f"{label}: the 'don't wake it' opt-in is offered", pg.is_visible(".cw.full .cwparkl"))
    check(f"{label}: hint says it will be woken", "wake" in pg.inner_text(".cw.full .cwhint").lower(), pg.inner_text(".cw.full .cwhint"))
    MODE["hold"] = True; n = len(SENT); pg.fill(ta, "hello sleeper"); submit_full(pg)
    until(pg, "the send's POST", lambda: len(SENT) > n)
    until(pg, "a second status poll (so the page has handled a 'waking' answer)", lambda: POLLS.get(f"sid{n + 1}", 0) >= 2)
    check(f"{label}: plain send POSTs WITHOUT park", SENT and SENT[-1].get("text") == "hello sleeper" and not SENT[-1].get("park"), SENT[-1:])
    check(f"{label}: the row shows 'waking it' while the server resumes the agent", "waking it" in pg.inner_text(".cw.full .pend"), pg.inner_text(".cw.full .pend"))
    MODE["hold"] = False; result_shown(pg)
    check(f"{label}: ... then the result says it woke it, then delivered", "woke it" in pg.inner_text(".cw.full .cwres"), pg.inner_text(".cw.full .cwres"))
    # explicit opt-in
    pg.check(".cw.full .cwparkc"); n = len(SENT); pg.fill(ta, "later please"); submit_full(pg); until(pg, "the parked send's POST", lambda: len(SENT) > n); sends_done(pg)
    check(f"{label}: ticking 'don't wake it' POSTs park:true", SENT[-1].get("text") == "later please" and SENT[-1].get("park") is True, SENT[-1])
    pg.uncheck(".cw.full .cwparkc")
    # a failed resume that cct parked
    MODE["result"] = {"ok": True, "rc": 1, "kind": "warn", "parked": True, "label": "could NOT wake it (no mapping uuid): your message is PARKED and is delivered when it next wakes", "payload": "x", "sent_as": "me"}
    pg.fill(ta, "will park"); submit_full(pg)
    result_shown(pg)
    check(f"{label}: a failed resume shows the warning (parked), not a plain delivered", "PARKED" in pg.inner_text(".cw.full .cwres"), pg.inner_text(".cw.full .cwres"))
    MODE["result"] = None
    # stopped by the human: parks by default
    MODE["chat"] = "stopped"; pg.evaluate("loadChat('alpha-manager')"); chat_is(pg, "stopped")
    check(f"{label}: a session the human stopped: no wake opt-in, hint says parked", not pg.is_visible(".cw.full .cwparkl") and "stopped" in pg.inner_text(".cw.full .cwhint").lower(), pg.inner_text(".cw.full .cwhint"))
    n = len(SENT); pg.fill(ta, "stopped one"); submit_full(pg); until(pg, "the stopped agent's POST", lambda: len(SENT) > n)
    check(f"{label}: ... its send POSTs park:true", len(SENT) == n + 1 and SENT[-1].get("park") is True, SENT[-1])
    # running agent: nothing special
    MODE["chat"] = "live"; pg.evaluate("loadChat('alpha-manager')"); chat_is(pg, "live")
    check(f"{label}: a running agent: no checkbox, normal hint", not pg.is_visible(".cw.full .cwparkl") and "wake" not in pg.inner_text(".cw.full .cwhint").lower(), pg.inner_text(".cw.full .cwhint"))
    n = len(SENT); pg.fill(ta, "live one"); submit_full(pg); until(pg, "the live agent's POST", lambda: len(SENT) > n)
    check(f"{label}: ... plain send, no park", len(SENT) == n + 1 and not SENT[-1].get("park"), SENT[-1])
LOADING = {"n": 0, "mode": "once"}
def loading_route(r):
    LOADING["n"] += 1
    if LOADING["mode"] == "always" or LOADING["n"] == 1:
        r.fulfill(status=503, content_type="application/json", body=json.dumps({"ok": False, "loading": True, "error": "remote hosts are still loading, retry in a few seconds"}))
    else:
        send_route(r)
def run_loading(pg, label):
    pg.unroute("**/api/send"); pg.route("**/api/send", loading_route); MODE["chat"] = "live"
    open_chat(pg); chat_is(pg, "live")
    ta = ".cw.full .cwin textarea"; n0 = len(SENT)
    pg.fill(ta, "after restart"); submit_full(pg)
    until(pg, "the retried POST", lambda: len(SENT) > n0)
    check(f"{label}: 503 'still loading' -> ONE quiet retry, the message goes out (2 POSTs, 1 delivered), no error shown", LOADING["n"] == 2 and len(SENT) == n0 + 1 and "still loading" not in pg.inner_text(".cw.full .cwlog"), (LOADING, SENT[-1:]))
    LOADING.update(n=0, mode="always"); pg.fill(ta, "still down"); submit_full(pg); settle(pg, "the send to fail after its one retry", f"({C}.pend||[]).some(p=>p.fail)")
    check(f"{label}: still loading after the retry -> exactly 2 POSTs, then a clear error with retry", LOADING["n"] == 2 and "still loading" in pg.inner_text(".cw.full .cwlog"), (LOADING, pg.inner_text(".cw.full .cwlog")[-200:]))
    LOADING.update(n=0, mode="once")
try:
    end = time.time() + GUARD
    while time.time() < end:
        try: urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/sessions", timeout=1); break
        except Exception: time.sleep(0.2)
    with sync_playwright() as p:
        errs = []
        for kind, ctxkw in (("chromium", {"viewport": {"width": 1300, "height": 900}}), ("webkit", p.devices["iPhone 15"])):
            MODE.update(chat="asleep", hold=False, result=None); POLLS.clear()
            b = getattr(p, kind).launch(); pg = b.new_context(**ctxkw).new_page(); pg.on("pageerror", lambda e: errs.append(str(e)))
            pg.route("**/api/send", send_route); pg.route("**/api/send-status*", status_route); pg.route("**/api/chat*", chat_route)
            run(pg, kind); run_loading(pg, kind)
            # inbox answers: wake by default, park only when the box is ticked
            ANS = []
            pg.route("**/api/answer", lambda r: (ANS.append(json.loads(r.request.post_data or "{}")), r.fulfill(status=200, content_type="application/json", body=json.dumps({"ok": True, "answered": []})))[1])
            pg.goto(f"http://127.0.0.1:{PORT}/"); settle(pg, "the dashboard's dock to be ready", "window.__dkReady")
            pg.evaluate("inbPost({mode:'each',items:[]})"); pg.evaluate("document.getElementById('inbpark').checked=true"); pg.evaluate("inbPost({mode:'each',items:[]})"); pg.evaluate("inbPost({mode:'mark',ids:[]})")
            check(f"{kind}: inbox answer: plain by default (wakes a sleeping agent), park:true only when 'don't wake sleeping agents' is ticked, never on mark",
                  len(ANS) == 3 and not ANS[0].get("park") and ANS[1].get("park") is True and not ANS[2].get("park"), ANS)
            b.close()
        check("no page errors", not page_errors(errs), page_errors(errs)[:3])
finally:
    srv.terminate()
sys.exit(1 if bad else 0)
