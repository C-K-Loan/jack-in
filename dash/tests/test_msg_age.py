#!/usr/bin/env python3
"""The per-message time column in the chat view shows how long ago (12s / 5m / 3h / 2d / 3w / 4mo / 1y), not a clock time that cannot tell today from 24 days ago (USER 12-06); it keeps itself fresh, and
the exact date + time stays in the hover tooltip. Chromium desktop (WhatsApp view) + WebKit iPhone 15. /api/chat is mocked."""
from _port import free_port
import _bootstrap  # isolate the host profile/DB before importing the app
import json, os, subprocess, sys, time
D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip: no playwright"); sys.exit(0)
PORT = free_port()
srv = subprocess.Popen([sys.executable, f"{D}/fixture.py", "--port", str(PORT)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
import _check
from _check import check
now = time.time()
AGES = [("12s", 12), ("5m", 5 * 60 + 5), ("3h", 3 * 3600 + 60), ("2d", 2 * 86400 + 60), ("3w", 22 * 86400), ("4mo", 125 * 86400), ("1y", 400 * 86400)]
iso = lambda t: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))
ITEMS = [{"id": f"i{k}", "ts": iso(now - a), "role": "user" if k % 2 else "assistant", "text": f"message {k}"} for k, (_, a) in enumerate(reversed(AGES))]
def chat_route(r):
    name = r.request.url.split("name=")[-1].split("&")[0]
    r.fulfill(status=200, content_type="application/json", body=json.dumps({"name": name, "engine": "claude", "live": True, "can_send": True, "state": None, "source": "transcript", "file": "f",
              "rolled": False, "mtime": 1, "rev": "r", "token": "t", "items": ITEMS, "more": False, "capped": False, "limit": 150, "live_now": None}))
def run(pg, label, phone):
    pg.goto(f"http://127.0.0.1:{PORT}/"); pg.wait_for_function("document.querySelectorAll('#tb tr.row').length>0 && window.__dkReady", timeout=30000); pg.wait_for_timeout(800)
    pg.evaluate("openFullChat('alpha-manager','')"); pg.wait_for_selector(".cw.full .cwlog .m", timeout=15000); pg.wait_for_timeout(800)
    got = pg.evaluate("[...document.querySelectorAll('.cw.full .cwlog span.t[data-ts]')].map(e=>e.textContent)")
    import re
    want = [x[0] for x in reversed(AGES)]
    check(f"{label}: the time column is the age (seconds 5m 3h 2d 3w 4mo 1y), not HH:MM", len(got) == 7 and got[:-1] == want[:-1] and re.fullmatch(r"\d+s", got[-1]) is not None, got)
    if not phone:
        w = pg.evaluate("Math.max(...[...document.querySelectorAll('.cw.full .cwlog span.t')].map(e=>e.scrollWidth-e.clientWidth))")
        check(f"{label}: the column stays narrow (the longest age does not overflow it)", w <= 1, w)
        el = pg.locator(".cw.full .cwlog span.t[data-ts]").nth(5); el.scroll_into_view_if_needed(); el.hover(); pg.wait_for_timeout(300)
        t = el.get_attribute("data-tip") or el.get_attribute("title") or ""
        check(f"{label}: the hover tooltip still has the exact date and time", ("ago" in t) and any(ch.isdigit() for ch in t) and ":" in t, repr(t))
    pg.evaluate("document.querySelector('.cw.full .cwlog span.t[data-ts]').textContent='stale'")
    pg.wait_for_timeout(11500)
    check(f"{label}: the ages refresh by themselves (a stale cell is corrected within ~10 s)", pg.evaluate("document.querySelector('.cw.full .cwlog span.t[data-ts]').textContent") != "stale")
try:
    with sync_playwright() as p:
        br = p.chromium.launch(); ctx = br.new_context(viewport={"width": 1300, "height": 900}); ctx.route("**/api/chat?*", chat_route); run(ctx.new_page(), "desktop", False); br.close()
        br = p.webkit.launch(); ctx = br.new_context(**p.devices["iPhone 15"]); ctx.route("**/api/chat?*", chat_route); run(ctx.new_page(), "iPhone", True); br.close()
finally:
    srv.terminate()
print("\nall passed" if not _check.bad else f"\n{_check.bad} FAILED"); sys.exit(1 if _check.bad else 0)
