#!/usr/bin/env python3
"""Tool-call and background-task rows are HIDDEN by default in the chat view (USER 12-06); clicking (tapping) an assistant message shows the steps that led to it inline under it, clicking again hides
them; agent-to-agent runs keep their own visible line; the 'tools' button shows all. Chromium desktop + WebKit iPhone 15. /api/chat is mocked."""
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
iso = lambda t: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))
def it(i, role, text, **k):
    return {"id": i, "ts": iso(now - 1000 + len(i) * 0 + int(i[1:]) * 10), "role": role, "text": text, **k}
ITEMS = [it("i1", "user", "please build it"), it("i2", "assistant", "first answer, no tools before it"),
         it("i3", "tool", "⚙ Bash make"), it("i4", "tool", "   built ok"), it("i5", "note", "background task completed: make test"),
         it("i6", "assistant", "FINAL: it is built"),
         it("i7", "peer", "hello from another agent", who="cct-dev", human_cli=False),
         it("i8", "user", "thanks"), it("i9", "assistant", "LAST: anything else?"), it("i10", "tool", "⚙ Read x"), it("i11", "note", "This session is being continued")]
def chat_route(r):
    name = r.request.url.split("name=")[-1].split("&")[0]
    r.fulfill(status=200, content_type="application/json", body=json.dumps({"name": name, "engine": "claude", "live": True, "can_send": True, "state": None, "source": "transcript", "file": "f",
              "rolled": False, "mtime": 1, "rev": "r", "token": "t", "items": ITEMS, "more": False, "capped": False, "limit": 150, "live_now": None}))
def cnt(pg, sel):
    return pg.evaluate(f"document.querySelectorAll('.cw.full .cwlog {sel}').length")
def run(pg, label, touch):
    pg.goto(f"http://127.0.0.1:{PORT}/"); pg.wait_for_function("document.querySelectorAll('#tb tr.row').length>0 && window.__dkReady", timeout=30000); pg.wait_for_timeout(800)
    pg.evaluate("openFullChat('alpha-manager','')"); pg.wait_for_selector(".cw.full .cwlog .m.assistant", timeout=15000); pg.wait_for_timeout(600)
    act = (lambda sel: pg.tap(sel)) if touch else (lambda sel: pg.click(sel))
    check(f"{label}: no tool-call rows and no background-task rows are shown by default", cnt(pg, ".m.tool") == 0 and pg.evaluate("[...document.querySelectorAll('.cw.full .cwlog .m.note .x')].every(e=>!/^background task/.test(e.textContent.trim().replace(/^·\\s*/,'')))"))
    check(f"{label}: the agent-to-agent line stays visible", cnt(pg, ".m.agrp") == 1)
    check(f"{label}: the session-continued note is still shown (only background tasks are hidden)", pg.evaluate("[...document.querySelectorAll('.cw.full .cwlog .m.note')].some(e=>/continued/.test(e.textContent))"))
    hx = pg.evaluate("[...document.querySelectorAll('.cw.full .cwlog .m.assistant')].map(e=>e.dataset.hx||'')")
    check(f"{label}: the assistant messages that have hidden steps say so (none / 3 / 1 for the trailing call)", hx == ["", "3", "1"], hx)
    check(f"{label}: ... with a small badge", pg.evaluate("document.querySelector('.cw.full .cwlog .m.assistant[data-hx=\"3\"] .hxn').textContent.trim()") == "▸ 3 steps")
    act(".cw.full .cwlog .m.assistant[data-hx='3'] .x"); pg.wait_for_timeout(400)
    rows = pg.evaluate("[...document.querySelectorAll('.cw.full .cwlog .m')].map(e=>e.className.split(' ')[1]+':'+(e.textContent||'').slice(0,18).trim())")
    k = next(i for i, r in enumerate(rows) if r.startswith("assistant:") and "FINAL" in r.replace("●", ""))
    check(f"{label}: clicking it shows its tool calls and the background-task line INLINE under it", [r.split(":")[0] for r in rows[k + 1:k + 4]] == ["tool", "tool", "note"], rows[k:k + 5])
    check(f"{label}: ... the other messages' steps stay hidden", cnt(pg, ".m.tool") == 2, cnt(pg, ".m.tool"))
    act(".cw.full .cwlog .m.assistant[data-hx='3'] .x"); pg.wait_for_timeout(400)
    check(f"{label}: clicking again hides them", cnt(pg, ".m.tool") == 0)
    act(".cw.full .cwlog .m.assistant[data-hx='1'] .x"); pg.wait_for_timeout(400)
    check(f"{label}: the trailing tool call belongs to the last assistant message and opens under it", cnt(pg, ".m.tool") == 1)
    act(".cw.full .cwlog .m.assistant[data-hx='1'] .x"); pg.wait_for_timeout(300)
    act(".cw.full .cwlog .m.agrp"); pg.wait_for_timeout(300)
    check(f"{label}: the agent line still expands on click", cnt(pg, ".m.peer:not(.grp)") == 1)
try:
    with sync_playwright() as p:
        br = p.chromium.launch(); ctx = br.new_context(viewport={"width": 1300, "height": 900}); ctx.route("**/api/chat?*", chat_route); run(ctx.new_page(), "desktop", False)
        pg = ctx.pages[0]
        pg.click(".cw.full .cwh .cwmenu"); pg.wait_for_timeout(200)
        pg.evaluate("document.querySelector('.cw.full .cwmore .cwb[data-a=tools]').click()"); pg.wait_for_timeout(400)
        check("desktop: the 'tools' button shows every step at once", cnt(pg, ".m.tool") == 3, cnt(pg, ".m.tool"))
        br.close()
        br = p.webkit.launch(); ctx = br.new_context(**p.devices["iPhone 15"]); ctx.route("**/api/chat?*", chat_route); run(ctx.new_page(), "iPhone", True); br.close()
finally:
    srv.terminate()
print("\nall passed" if not _check.bad else f"\n{_check.bad} FAILED"); sys.exit(1 if _check.bad else 0)
