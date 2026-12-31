#!/usr/bin/env python3
"""Plain agent names in the UI: an agent on another host arrives as '<host>:<name>' (the routing address). Names are unique across hosts, so the dash never SHOWS the host prefix as part of the name
(lists, cards, tree, dock pill list, dock search results, dock box and chat titles, placeholders); the host is a small muted tag / tooltip. Routing still uses the real address.
Fixture row: 'host-a:remote-1' (fleet gamma). Desktop Chromium + WebKit iPhone 15. /api/send and /api/chat are mocked."""
from _port import free_port
from _pageerr import page_errors
import _bootstrap
from _phone import submit_full  # isolate the host profile/DB before importing the app
import json, os, re, socket, subprocess, sys, time, urllib.request
D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip: no playwright"); sys.exit(0)
PORT = free_port()
srv = subprocess.Popen([sys.executable, f"{D}/fixture.py", "--port", str(PORT)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
import _check
from _check import check

SENT = []
def send_route(r):
    SENT.append(json.loads(r.request.post_data or "{}")); r.fulfill(status=200, content_type="application/json", body=json.dumps({"ok": True, "label": "sent"}))
def chat_route(r):
    name = r.request.url.split("name=")[-1].split("&")[0]
    r.fulfill(status=200, content_type="application/json", body=json.dumps({"name": name, "engine": "claude", "live": True, "can_send": True, "state": None, "source": "transcript", "file": "f",
              "rolled": False, "mtime": 1, "rev": "r", "token": "t", "items": [], "more": False, "capped": False, "limit": 150, "live_now": None}))
# every visible text node (not attributes) that still reads host:name
SCAN = """(()=>{const w=document.createTreeWalker(document.body,NodeFilter.SHOW_TEXT),out=[];let n;while(n=w.nextNode()){const t=n.nodeValue;if(/\\b(host-a|host-b|mac|host-c):[A-Za-z0-9]/.test(t)&&!n.parentElement.closest('script,style,textarea'))out.push(t.trim().slice(0,60))}return out})()"""
def run(pg, label, phone):
    pg.goto(f"http://127.0.0.1:{PORT}/"); pg.wait_for_function("document.querySelectorAll('#tb tr.row').length>0 && window.__dkReady", timeout=30000); pg.wait_for_timeout(900)
    pg.evaluate("setLayout('table')"); pg.wait_for_timeout(500)
    check(f"{label}: agents table: the row is 'remote-1', not 'host-a:remote-1'", pg.evaluate("[...document.querySelectorAll('#tb tr.row b')].some(b=>b.textContent==='remote-1')") and not pg.evaluate(SCAN), pg.evaluate(SCAN))
    check(f"{label}: ... the real address is still the routing key (data-k) and the tooltip", pg.evaluate("!!document.querySelector('#tb tr.row [data-k=\"host-a:remote-1\"], #tb tr.row[data-name=\"host-a:remote-1\"], #tb [title=\"host-a:remote-1\"]')"))
    pg.evaluate("setLayout('cards')"); pg.wait_for_timeout(600)
    check(f"{label}: cards view shows no host prefix", not pg.evaluate(SCAN), pg.evaluate(SCAN))
    pg.goto(f"http://127.0.0.1:{PORT}/fleet/gamma"); pg.wait_for_selector("#cards .prof h2", timeout=30000); pg.wait_for_timeout(900)
    check(f"{label}: fleet profile (gamma, which has the host-a agent) shows no host prefix",  not pg.evaluate(SCAN), (pg.evaluate("[...document.querySelectorAll('#cards .pnm')].map(x=>x.textContent)"), pg.evaluate(SCAN)))
    pg.evaluate("history.pushState({},'','/');applyLoc()"); pg.wait_for_timeout(500)
    pg.evaluate("setLayout('tree')"); pg.wait_for_timeout(800)
    check(f"{label}: tree shows no host prefix", not pg.evaluate(SCAN), pg.evaluate(SCAN))
    pg.evaluate("setLayout('table')"); pg.wait_for_timeout(400)
    # dock: list, search, chat (every chat is the full chat view: the desktop one has the list on its left)
    pg.evaluate("dkOpen('host-a:remote-1')"); pg.wait_for_selector(".cw.full .cwin textarea", timeout=15000); pg.wait_for_timeout(500)
    check(f"{label}: chat title is 'remote-1'", pg.inner_text(".cw.full .cwh b") == "remote-1", pg.inner_text(".cw.full .cwh b"))
    check(f"{label}: chat placeholder says 'message remote-1'", pg.get_attribute(".cw.full .cwin textarea", "placeholder").lower().startswith("message"), pg.get_attribute(".cw.full .cwin textarea", "placeholder"))
    n = len(SENT); pg.fill(".cw.full .cwin textarea", "hi"); pg.focus(".cw.full .cwin textarea"); submit_full(pg); pg.wait_for_timeout(900)
    check(f"{label}: a send still goes to the real address", len(SENT) == n + 1 and SENT[-1].get("name") == "host-a:remote-1", SENT[-2:])
    pg.evaluate("leaveFull()"); pg.wait_for_timeout(500)
    pg.evaluate("DK.expanded=true;dkRender()"); pg.wait_for_selector("#dock .dkpanel", timeout=5000); pg.wait_for_timeout(300)
    check(f"{label}: dock list shows no host prefix", not pg.evaluate(SCAN), pg.evaluate(SCAN))
    pg.evaluate("dkSearchOpen(true)"); pg.wait_for_selector("#dock .dksi", timeout=5000); pg.fill("#dock .dksi", "remote"); pg.wait_for_timeout(500)
    rows = pg.evaluate("[...document.querySelectorAll('#dock .dkrow')].map(r=>r.querySelector('b').textContent)")
    check(f"{label}: search 'remote' finds 'remote-1' (plain), first", rows[:1] == ["remote-1"] and not pg.evaluate(SCAN), (rows, pg.evaluate(SCAN)))
    pg.fill("#dock .dksi", "host-a"); pg.wait_for_timeout(400)
    rows = pg.evaluate("[...document.querySelectorAll('#dock .dkrow')].map(r=>r.querySelector('b').textContent)")
    check(f"{label}: search by host 'host-a' still finds it (host is searchable, just not part of the name)", "remote-1" in rows, rows)
    pg.keyboard.press("Enter"); pg.wait_for_timeout(600)
    check(f"{label}: Enter opens that agent's chat by its real address", pg.evaluate("!!document.querySelector('.cw.full .cwh b[title=\"host-a:remote-1\"]')"))
    pg.evaluate("if(document.querySelector('.cw.full'))leaveFull()"); pg.wait_for_timeout(300)
    # full chat header
    pg.evaluate("openFullChat('host-a:remote-1')"); pg.wait_for_selector(".cw.full .cwh b", timeout=15000); pg.wait_for_timeout(500)
    check(f"{label}: chat title is 'remote-1' with a small muted host tag 'host-a'", pg.inner_text(".cw.full .cwh b") == "remote-1" and pg.inner_text(".cw.full .cwhost") == "host-a", (pg.inner_text(".cw.full .cwh b"), pg.evaluate("(document.querySelector('.cw.full .cwhost')||{}).textContent")))
    check(f"{label}: chat placeholder is plain", (pg.get_attribute(".cw.full .cwin textarea", "placeholder").startswith("message remote-1 ") or pg.get_attribute(".cw.full .cwin textarea", "placeholder") == "Message…"), pg.get_attribute(".cw.full .cwin textarea", "placeholder"))
    check(f"{label}: no host-prefixed name anywhere in the visible text", not pg.evaluate(SCAN), pg.evaluate(SCAN))
    ov = pg.evaluate("document.documentElement.scrollWidth-document.documentElement.clientWidth")
    check(f"{label}: no horizontal page scroll", ov <= 0, ov)
try:
    for _ in range(60):
        try: urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/sessions", timeout=1); break
        except Exception: time.sleep(0.2)
    with sync_playwright() as p:
        errs = []
        def page(ctx):
            pg = ctx.new_page(); pg.on("pageerror", lambda e: errs.append(str(e))); pg.route("**/api/send", send_route); pg.route("**/api/chat*", chat_route); return pg
        b = p.chromium.launch(); run(page(b.new_context(viewport={"width": 1300, "height": 900})), "desktop", False); b.close()
        b = p.webkit.launch(); run(page(b.new_context(**p.devices["iPhone 15"])), "iPhone 15 (WebKit)", True)
        check("no page errors", not page_errors(errs), page_errors(errs)[:3]); b.close()
finally:
    srv.terminate()
sys.exit(1 if _check.bad else 0)
