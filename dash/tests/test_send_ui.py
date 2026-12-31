#!/usr/bin/env python3
"""Headless-browser test of the chat widget send path (async send). The real handler + page run in-process on loopback; only `cct send`
is faked (a gate we control), so nothing reaches a real agent or store. Asserts: the echo shows < 500 ms after Enter while delivery is
still blocked, the chip goes pending -> delivered (and -> unconfirmed / refused for rc 5 / rc 3), no console or page errors.
Skipped when playwright is missing. Run: python3 tests/test_send_ui.py"""
import _bootstrap  # isolate the host profile/DB before importing the app
import http.server, json, os, subprocess, sys, threading, time, types
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip: playwright not installed"); sys.exit(0)
os.environ["CCT_DASH_FS_RETRY_DELAYS"] = "0.3,0.3"; os.environ["CCT_DASH_FAILED_SENDS"] = "/tmp/test_send_ui_failed.jsonl"
import app

import _check
from _check import check

gate, rc, dr = threading.Event(), {"v": 0}, {"t": "half typed"}
retry_gate, proof, calls3 = threading.Event(), threading.Event(), {"n": 0}   # the test, not a clock, decides how long the retry / the transcript check stay in flight
sent_env = []
os.environ["CCT_HOST"] = "host-a"
real = subprocess.run
def run(cmd, **kw):
    if cmd[:2] == ["cct", "draft"]:
        return types.SimpleNamespace(returncode=0, stdout=f"cct draft: 'benchbot' [idle] 9 chars\n{dr['t']}\n", stderr="")
    if "send" in cmd[:4]:
        sent_env.append((cmd, kw["env"]))
        gate.wait(20)
        if rc["v"] == 3:
            calls3["n"] += 1
            if calls3["n"] > 1:   # the dashboard's retries of the refused send: held until the test has seen the 'retries it' chip
                retry_gate.wait(20)
        return types.SimpleNamespace(returncode=rc["v"], stdout="", stderr="")
    return real(cmd, **kw)
app.subprocess = types.SimpleNamespace(run=run, TimeoutExpired=subprocess.TimeoutExpired)
now = int(time.time())
row = {"name": "benchbot", "engine": "claude", "cwd": "/tmp", "mapping_uuid": "", "fleet": "t", "state": "live", "flags": [], "loc": "linux/user", "ram_mb": 10,
       "procs": 1, "junk": False, "msg_ts": now, "tx_bytes": 1, "tx_mtime": now, "age_ts": now, "age_src": "message", "age_txt": "", "model": "m", "live_uuid": "unknown"}
app.CACHE["data"] = {"generated": now, "map_dir": "x", "counts": {}, "rows": [row]}
app.CACHE["t"] = time.time() + 10**9
app.tmux_sessions = lambda: {"benchbot": 1}
app._capture = lambda n: "screen"
app.live_tail = lambda n, e: None
app.DUP_WINDOW_S = 0
app.RECONCILE_POLL_S = 0.5; app.RECONCILE_S = 5.0
app.known_rows = lambda: {"benchbot": {"name": "benchbot", "engine": "claude", "mapping_uuid": "u-b"}}
first_seen = {}
def fake_verify(att, now, t_next=None):   # 'hello five': the proof appears only after the test released it (the reconcile has to find it later, not on its first look)
    first_seen.setdefault(att["payload"], time.time())
    if att["payload"].startswith("hello five") and proof.is_set():
        return {"v": "delivered", "note": "found", "at": time.time()}
    return {"v": "pending", "note": "", "at": None}
app.verify_attempt = fake_verify
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
base = f"http://127.0.0.1:{srv.server_address[1]}"

def chip(pg, text):
    return pg.evaluate("t=>{const m=[...document.querySelectorAll('.m.pend')].find(e=>e.textContent.includes(t));const c=m&&m.querySelector('.chip');return c?c.dataset.st:null}", text)
def wait_chip(pg, text, st, ms=4000):
    t = time.time()
    while time.time() - t < ms / 1000:
        if chip(pg, text) == st:
            return True
        time.sleep(0.05)
    return False

def wait_text(pg, frag, ms):
    t = time.time()
    while time.time() - t < ms / 1000:
        if frag in pg.inner_text(".m.pend:last-child"):
            return True
        time.sleep(0.05)
    return False

with sync_playwright() as p:
    b = p.chromium.launch(); pg = b.new_page(viewport={"width": 1400, "height": 900})
    errs = []
    pg.on("pageerror", lambda e: errs.append(str(e)))
    # Chrome words a failed load "Failed to load resource: ... 404" with NO url in the text: report the url (m.location), so a flake names its culprit.
    # /api/send-status answering 404 for an unknown/pruned send id is a documented answer the page handles; it is the one 404 allowed here.
    def _console(m):
        if m.type != "error":
            return
        u = (m.location or {}).get("url", "")
        if "favicon" in m.text or "favicon" in u or "/api/send-status" in u:
            return
        errs.append(f"{m.text} [{u}]")
    pg.on("console", _console)
    pg.goto(base + "/")
    pg.wait_for_selector("tr.row[data-n=benchbot]", timeout=30000)
    pg.get_by_label("This device").fill("My Desk!!")
    pg.reload()
    check("device name survives reload in this browser", pg.get_by_label("This device").input_value() == "My Desk!!")
    pg.click("tr.row[data-n=benchbot] td:first-child")   # a row click opens the full chat view
    pg.wait_for_selector(".cw.full", timeout=10000)
    pg.wait_for_selector(".cw textarea", timeout=10000)
    for text, code, want in (("hello one", 0, "ok"), ("hello two", 5, "pending"), ("hello four", 5, "unsubmitted"), ("hello five", 5, "pending"), ("hello three", 3, "pending")):
        gate.clear(); rc["v"] = code; dr["t"] = "hello four" if text == "hello four" else "half typed"
        pg.fill(".cw textarea", text)
        # echo latency taken INSIDE the page (Enter keydown -> the pending bubble inserted): Playwright's round trips and this process's scheduling
        # are not part of it. The wait below only waits for the real state; the 500 ms bound is the assertion.
        pg.evaluate("t=>{window.__echo={};document.querySelector('.cw textarea').addEventListener('keydown',e=>{if(e.key==='Enter'&&!window.__echo.t0)window.__echo.t0=performance.now()},true);"
                    "const mo=new MutationObserver(()=>{if(window.__echo.t0&&!window.__echo.t1&&[...document.querySelectorAll('.m.pend')].some(e=>e.textContent.includes(t))){window.__echo.t1=performance.now();mo.disconnect()}});"
                    "mo.observe(document.body,{subtree:true,childList:true,characterData:true})}", text)
        pg.press(".cw textarea", "Enter")
        pg.wait_for_function("t=>[...document.querySelectorAll('.m.pend')].some(e=>e.textContent.includes(t))", arg=text, timeout=30000)
        pg.wait_for_function("window.__echo.t1!==undefined", timeout=5000)
        echo_ms = pg.evaluate("window.__echo.t1-window.__echo.t0")
        check(f"[{text}] echo within 500 ms while cct send is still blocked", echo_ms < 500, f"{echo_ms:.0f} ms")
        check(f"[{text}] chip is pending while delivery is blocked", wait_chip(pg, text, "pending", 30000))
        time.sleep(1.0)
        check(f"[{text}] still pending after 1 s (no request spans the delivery)", chip(pg, text) == "pending")
        gate.set()
        check(f"[{text}] chip -> {want} after delivery (rc {code})", wait_chip(pg, text, want, 5000), str(chip(pg, text)))
        if text in ("hello two", "hello five"):   # FINDINGS-send M1: rc 5 is NEUTRAL while the transcript check runs (a third of them were fine), a warning only when the check ends unconfirmed
            check(f"[{text}] rc5 reads 'sent, waiting for the agent to pick it up', not a warning, while the check runs", wait_text(pg, "waiting for the agent", 30000), pg.inner_text(".m.pend:last-child"))
        if text == "hello two":
            check("rc5 whose check ends unconfirmed turns into the warning", wait_chip(pg, text, "warn", 14000) and "unconfirmed" in pg.inner_text(".m.pend:last-child").lower(), pg.inner_text(".m.pend:last-child"))
            check("... and the result line under the box says so too (it said 'waiting' until then)", "UNCONFIRMED" in pg.inner_text(".cw .cwres"), pg.inner_text(".cw .cwres"))
        if text == "hello five":
            proof.set()
            check("rc5 chip upgrades to 'confirmed by transcript' once the proof lands", wait_chip(pg, text, "ok", 14000) and "confirmed by transcript" in pg.inner_text(".m.pend:last-child"), pg.inner_text(".m.pend:last-child"))
        if want == "unsubmitted":
            check("unsubmitted chip says typed but NOT submitted", "NOT submitted" in pg.inner_text(".m.pend:last-child"))
        if code == 3:   # rc 3 = nothing typed: the dashboard keeps the message and retries it (USER: a human message is never lost); the chip says so, and the last retry failing turns it into a refusal
            check("refused send (rc 3) is QUEUED for retry, not dropped: the chip says so", wait_text(pg, "retries it", 30000), pg.inner_text(".m.pend:last-child"))
            retry_gate.set()
            check("...and after the retries are used up it becomes a refusal", wait_chip(pg, text, "fail", 20000), str(chip(pg, text)))
            check("refused send shows the agent's draft", "half typed" in pg.inner_text(".m.pend.fail"))
            pg.evaluate("document.querySelector('.m.pend.fail button[data-pa=dismiss]').click()")
        time.sleep(0.3)
    check("no console or page errors", not errs, str(errs))
    check("browser sends use the existing origin and a sanitized display slug",
          all(e.get("CCT_SEND_ORIGIN") == "user" and e.get("CCT_SEND_DEVICE") == "my-desk"
              and "--from" not in cmd for cmd, e in sent_env) and len(sent_env) == 7)   # 5 sends + the dashboard's 2 retries of the refused one (same human origin and device)
    audit = [json.loads(line) for line in open(app.SENDLOG) if '"device_hint"' in line]
    check("send audit includes raw device hints and the final label",
          len(audit) == 7 and all(r["device_hint"] and r["device_override"] == "My Desk!!"
                                 and r["sender"] == "user@my-desk" for r in audit))
    pg.get_by_label("This device").fill("")
    check("clearing the name restores detection",
          pg.evaluate("localStorage.getItem('dashDeviceName')") is None and
          bool(pg.get_by_label("This device").get_attribute("placeholder")))
    b.close()
srv.shutdown()
sys.exit(1 if _check.bad else 0)
