#!/usr/bin/env python3
"""'Message about this task': a roadmap row (click it, then the button) or a needs/lane row opens the dock chat of the row's agent (else the fleet's manager) with a short reference chip;
what the human types goes out through the normal /api/send with the reference in front: [re roadmap: "<item>" (<state>, <note>)] <message>. The reference alone is never sent, the x drops it,
long item text is truncated. Desktop (Chromium, 1300 px) and phone (WebKit, iPhone 15 profile: full screen box, 16 px input, 40 px button). /api/send and /api/chat are mocked: nothing is sent."""
from _port import free_port
from _pageerr import page_errors
import _bootstrap  # isolate the host profile/DB before importing the app
from _phone import to_dashboard, submit_full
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
    print(("ok   " if ok else "FAIL ") + label, "" if ok else extra)
SENT = []; REPORT = []
def send_route(r):
    SENT.append(json.loads(r.request.post_data or "{}")); r.fulfill(status=200, content_type="application/json", body=json.dumps({"ok": True, "label": "sent"}))
def report_route(r):
    REPORT.append(r.request.post_data); r.fulfill(status=200, content_type="application/json", body=json.dumps({"ok": True}))
def chat_route(r):
    name = r.request.url.split("name=")[-1].split("&")[0]
    r.fulfill(status=200, content_type="application/json", body=json.dumps({"name": name, "engine": "claude", "live": True, "can_send": True, "state": None, "source": "transcript", "file": "f",
              "rolled": False, "mtime": 1, "rev": "r", "token": "t", "items": [], "more": False, "capped": False, "limit": 150, "live_now": None}))
def go(pg, path):
    pg.evaluate(f"history.pushState({{}},'','{path}');applyLoc()"); pg.wait_for_timeout(900)
def run(pg, label, phone, vw):
    pg.goto(f"http://127.0.0.1:{PORT}/"); pg.wait_for_function("document.querySelectorAll('#tb tr.row').length>0 && window.__dkReady", timeout=30000); pg.wait_for_timeout(800); to_dashboard(pg)
    # open tasks view -> click the roadmap row -> the button is in the expanded part
    pg.evaluate("setLayout('table');[...document.querySelectorAll('#vmode button')].find(b=>/tasks/.test(b.textContent)).click()"); pg.wait_for_timeout(900)
    row = pg.locator("tr.rmr[data-rmk=alpha][data-ri='parser rewrite']")
    check(f"{label}: the roadmap row is listed", row.count() == 1, row.count())
    check(f"{label}: no button before the row is opened", pg.locator("tr.rmx .tmsg").count() == 0)
    row.locator("td.cl b").first.click(); pg.wait_for_selector("tr.rmx .tmsg", timeout=10000)
    btn = pg.locator("tr.rmx .tmsg")
    check(f"{label}: 'Message about this task' appears when the row is opened", "Message about this task" in btn.inner_text())
    if phone: check(f"{label}: the button is a >= 40 px tap target", btn.bounding_box()["height"] >= 40, btn.bounding_box())
    # every chat is the full chat view: the task reference leads the message as typed text
    want = '[re roadmap: "parser rewrite" (active, see https://example.com/spec)]'
    btn.click(); pg.wait_for_selector(".cw.full .cwin textarea", timeout=10000); pg.wait_for_timeout(400)
    check(f"{label}: the button is not also a report-item action (no /api/report-item call)", not REPORT, REPORT)
    check(f"{label}: it opens the fleet manager's full chat (alpha-manager), no dock box", pg.get_attribute(".cw.full .cwh b", "title") == "alpha-manager" and pg.locator("#dock .dkbox").count() == 0, pg.get_attribute(".cw.full .cwh b", "title"))
    check(f"{label}: the reference is in the composer in front of the cursor", pg.input_value(".cw.full .cwin textarea") == want + " ", pg.input_value(".cw.full .cwin textarea"))
    n0 = len(SENT); pg.focus(".cw.full .cwin textarea"); pg.keyboard.press("End"); pg.keyboard.type("is this on track?"); submit_full(pg); pg.wait_for_timeout(1200)
    s = SENT[-1] if SENT else {}
    check(f"{label}: one /api/send went out, to the manager, with the reference in front of the message", len(SENT) == n0 + 1 and s.get("name") == "alpha-manager" and s.get("text") == want + " is this on track?", s)
    pg.evaluate("leaveFull()"); pg.wait_for_timeout(500)
    go(pg, "/fleet/beta"); to_dashboard(pg); nb = pg.locator("td.ac button.tmsg[data-ref^='[re needs:']")
    # blocked roadmap row (beta 'signing'): opens, button there
    rr = pg.locator("tr.rmr[data-ri=signing]")
    if rr.count():
        rr.first.locator("td").first.click(); pg.wait_for_selector("tr.rmx .tmsg", timeout=10000)
        check(f"{label}: a blocked roadmap row offers the button too", pg.get_attribute("tr.rmx .tmsg", "data-ref").startswith('[re roadmap: "signing" (blocked'), pg.get_attribute("tr.rmx .tmsg", "data-ref"))
    check(f"{label}: a needs row has a message button", nb.count() >= 1, nb.count())
    if nb.count():
        nb.first.scroll_into_view_if_needed(); nb.first.click(); pg.wait_for_selector(".cw.full .cwin textarea", timeout=10000); pg.wait_for_timeout(300)
        check(f"{label}: ... it opens beta-manager with the needs reference", pg.get_attribute(".cw.full .cwh b", "title") == "beta-manager" and pg.input_value(".cw.full .cwin textarea").startswith('[re needs: "signing key"'), pg.input_value(".cw.full .cwin textarea"))
        pg.evaluate("leaveFull()"); pg.wait_for_timeout(400)
    ov = pg.evaluate("document.documentElement.scrollWidth-document.documentElement.clientWidth")
    check(f"{label}: no horizontal page scroll", ov <= 0, ov)
try:
    for _ in range(60):
        try: urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/sessions", timeout=1); break
        except Exception: time.sleep(0.2)
    with sync_playwright() as p:
        errs = []
        b = p.chromium.launch(); ctx = b.new_context(viewport={"width": 1300, "height": 900}); pg = ctx.new_page(); pg.on("pageerror", lambda e: errs.append(str(e)))
        pg.route("**/api/send", send_route); pg.route("**/api/chat*", chat_route); pg.route("**/api/report-item", report_route)
        run(pg, "desktop", False, 1300)
        ref = pg.evaluate("taskRef('roadmap','x'.repeat(300),'active','n'.repeat(300))")
        check("a long item and note are truncated (reference <= 200 chars, ends with ])", len(ref) <= 200 and ref.endswith("…)]") , (len(ref), ref[-20:]))
        b.close()
        b = p.webkit.launch(); ctx = b.new_context(**p.devices["iPhone 15"]); pg = ctx.new_page(); pg.on("pageerror", lambda e: errs.append(str(e)))
        pg.route("**/api/send", send_route); pg.route("**/api/chat*", chat_route); pg.route("**/api/report-item", report_route)
        run(pg, "phone (WebKit)", True, 393)
        check("no page errors", not page_errors(errs), page_errors(errs)[:3])
        b.close()
finally:
    srv.terminate()
sys.exit(1 if bad else 0)
