#!/usr/bin/env python3
"""A phone opens a #chat= address BEFORE /api/sessions answers: the chat lives in its own small table (#chost), not under the agent's row of the fleet table, and the boot
script's /api/chat answer proves the agent exists. Chromium + WebKit, iPhone 15; the session list is held back until the test lets it go. Checked: the chat is usable without the
list, the list landing moves nothing (same element, scroll, typed text), the read mark still goes out, a name the list does not have closes the chat, an error answer waits for
the list, a private fleet shows its stub, back gives the list, and a desktop keeps the table mount."""
from _port import free_port
from _pageerr import page_errors
import _bootstrap  # noqa: F401  (isolates the host profile/DB before the app is imported)
import json, os, subprocess, sys
D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip: no playwright"); sys.exit(0)
PORT = free_port()
srv = subprocess.Popen([sys.executable, f"{D}/fixture.py", "--port", str(PORT)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
import _check
from _check import check
BASE, NAME = f"http://127.0.0.1:{PORT}/", "alpha-dev-1"
LOG = [{"id": f"i{i}", "ts": 1796660000 + i * 60, "role": "assistant" if i % 2 else "user", "text": f"message {i} " + "words " * 20} for i in range(60)]
OK = {"engine": "claude", "live": True, "can_send": True, "state": None, "source": "transcript", "file": "f", "rolled": False, "mtime": 1, "rev": "r", "token": "t", "items": LOG, "more": False, "capped": False, "limit": 150, "live_now": None}
PRIVATE = {"engine": "claude", "live": True, "can_send": True, "private": True, "source": "private", "note": "private agent: content not shown", "items": []}
OPEN = "!!document.querySelector('.cw.full')"
def page(ctx, answer, status=200, dock=None):
    """-> (page, held, posts): /api/sessions waits in `held` until the test continues it."""
    pg, held, posts = ctx.new_page(), [], []
    pg.on("pageerror", lambda e: ERRS.append(str(e)))
    pg.route("**/api/sessions*", lambda r: held.append(r))
    pg.route("**/api/chat?*", lambda r: r.fulfill(status=status, content_type="application/json", body=json.dumps(answer)))   # `answer` is read at every request: a test changes it in place
    def dock_route(r):
        if r.request.method == "POST":
            posts.append(r.request.post_data_json)
        r.fulfill(status=200, content_type="application/json", body=json.dumps({"ok": True, **(dock or {})}))
    pg.route("**/api/dock", dock_route)
    return pg, held, posts
def let_go(pg, held, rows=None):
    pg.unroute("**/api/sessions*")
    for r in held:
        if rows is None:
            r.continue_()
        else:
            r.fulfill(status=200, content_type="application/json", body=json.dumps({"rows": rows, "counts": {}}))
    pg.wait_for_function("ldDone>0", timeout=30000)
def later_answer(ctx, label, later):
    answer = {"name": NAME, **OK}
    pg, held, _ = page(ctx, answer)
    code = {"status": 200}
    pg.unroute("**/api/chat?*"); pg.route("**/api/chat?*", lambda r: r.fulfill(status=code["status"], content_type="application/json", body=json.dumps(answer)))
    pg.goto(f"{BASE}#chat={NAME}"); pg.wait_for_selector(".cw.full .cwlog .m[data-i]", timeout=30000); let_go(pg, held)
    pg.evaluate("""(()=>{const c=CH.get('alpha-dev-1');c.view='pane';paneText(c.pane,'message on the screen');c.liveEl.hidden=false;c.liveEl.textContent='message being written'})()""")
    answer.clear(); answer.update({"name": NAME, **PRIVATE} if later == "private" else {"error": "unknown session"}); code["status"] = 200 if later == "private" else 404
    pg.evaluate("(()=>{const c=CH.get('alpha-dev-1');c.token='';return loadChat('alpha-dev-1')})()")
    pg.wait_for_function("!CH.get('alpha-dev-1').items.length", timeout=15000)
    left = pg.evaluate("({t:/message (\\d|on the screen|being written)/.test(document.querySelector('.cw.full').textContent),snap:SNAP.size,log:document.querySelector('.cw.full .cwlog').innerText.trim()})")
    check(f"{label}: a later {later} answer takes the messages, the screen view and the live strip away", not left["t"] and left["snap"] == 0 and (PRIVATE["note"] if later == "private" else "unknown session") in left["log"], left)
    pg.close()
ERRS = []
def phone(ctx, label):
    dock = {"stuck": {}, "seen": {}, "archived": [], "more": [], "human": {}, "recent": [{"name": NAME, "ts": 1796663540, "last": {"role": "assistant", "text": "x", "ts": 1796663540}, "unread": 1, "sendq": 0, "queued": 0}]}
    pg, held, posts = page(ctx, {"name": NAME, **OK}, dock=dock)
    pg.goto(f"{BASE}#chat={NAME}")
    pg.wait_for_selector(".cw.full .cwlog .m[data-i]", timeout=30000)
    pg.wait_for_function("!document.getElementById('bootchat')", timeout=10000)
    st = pg.evaluate("({rows:rows.length,dis:document.querySelector('.cw.full textarea').disabled,host:!!document.querySelector('#chost .cw.full'),table:!!document.querySelector('#tb .cw')})")
    check(f"{label}: the chat is open and its box usable while the session list is still out", st == {"rows": 0, "dis": False, "host": True, "table": False}, st)
    pg.wait_for_timeout(500)
    check(f"{label}: the chat is marked read though it opened before the dock answer", [p for p in posts if (p.get("seen") or {}).get(NAME)], posts)
    pg.fill(".cw.full textarea", "typed early")
    pg.evaluate("(()=>{const l=document.querySelector('.cw.full .cwlog');window.__cw=document.querySelector('.cw.full');l.scrollTop=300})()"); pg.wait_for_timeout(300)
    let_go(pg, held); pg.wait_for_timeout(500)
    st = pg.evaluate("({same:window.__cw===document.querySelector('.cw.full'),n:document.querySelectorAll('.cw').length,typed:document.querySelector('.cw.full textarea').value,top:document.querySelector('.cw.full .cwlog').scrollTop,rm:document.querySelector('.cw.full .rmbtn').hidden,fleet:!!agentFleet('alpha-dev-1')})")
    check(f"{label}: the list landing keeps the chat as it was (same element, text, scroll)", st["same"] and st["n"] == 1 and st["typed"] == "typed early" and abs(st["top"] - 300) < 3, st)
    check(f"{label}: ... and fills the roadmap button", st["fleet"] and not st["rm"], st)
    pg.evaluate("leaveFull()"); pg.wait_for_timeout(500)
    st = pg.evaluate("({open:document.querySelectorAll('.cw').length,host:!!document.getElementById('chost'),ch:CH.size,rows:rows.length,hash:location.hash})")
    check(f"{label}: leaving closes it completely", st["open"] == 0 and not st["host"] and st["ch"] == 0 and st["rows"] > 0 and not st["hash"], st)
    pg.evaluate(f"openFullChat('{NAME}','')"); pg.wait_for_selector("#chost .cw.full .cwlog .m[data-i]", timeout=10000)
    check(f"{label}: a chat opened from the running page is hosted too, the draft kept", pg.evaluate("document.querySelector('.cw.full textarea').value") == "typed early")
    pg.close()
    pg, held, _ = page(ctx, {"name": "gone-agent", **OK})
    pg.goto(f"{BASE}#chat=gone-agent"); pg.wait_for_function(OPEN, timeout=30000)
    let_go(pg, held); pg.wait_for_function("!" + OPEN, timeout=10000)
    check(f"{label}: a name the list does not have closes, with the note", "gone-agent" in pg.inner_text("#toasts") and pg.evaluate("!location.hash&&!CH.size&&!document.getElementById('bootchat')"))
    pg.close()
    for status, answer in ((404, {"error": "unknown session"}), (503, {"error": "loading", "loading": True}), (200, {"name": "another-agent", **OK})):
        pg, held, _ = page(ctx, answer, status=status)
        pg.goto(f"{BASE}#chat={NAME}"); pg.wait_for_function("window.__dkReady", timeout=30000); pg.wait_for_timeout(700)
        what = f"{status} for {answer.get('name', NAME)}"
        check(f"{label}: an answer {what} opens nothing early", not pg.evaluate(OPEN))
        let_go(pg, held); pg.wait_for_function(OPEN, timeout=20000)
        check(f"{label}: {what}: the list then opens it, as before", pg.evaluate("location.hash") == f"#chat={NAME}")
        pg.close()
    pg, held, _ = page(ctx, {"name": NAME, **PRIVATE})
    pg.goto(f"{BASE}#chat={NAME}"); pg.wait_for_function(OPEN, timeout=30000); pg.wait_for_timeout(500)
    st = pg.evaluate("({msgs:document.querySelectorAll('.cw.full .cwlog .m[data-i]').length,note:document.querySelector('.cw.full .cwlog').innerText.trim(),snap:SNAP.size,boot:!!document.getElementById('bootchat')})")
    check(f"{label}: a private agent shows its stub only and nothing is kept", st == {"msgs": 1, "note": PRIVATE["note"], "snap": 0, "boot": False}, st)
    pg.close()
    for later in ("private", "404"):
        later_answer(ctx, label, later)
try:
    with sync_playwright() as p:
        for eng, label in ((p.chromium, "chromium"), (p.webkit, "webkit")):
            br = eng.launch(); phone(br.new_context(**p.devices["iPhone 15"]), label); br.close()
        br = p.chromium.launch(); pg, held, _ = page(br.new_context(viewport={"width": 1300, "height": 900}), {"name": NAME, **OK})
        pg.goto(f"{BASE}#chat={NAME}"); pg.wait_for_function("window.__dkReady", timeout=30000); pg.wait_for_timeout(700)
        check("desktop: nothing opens before the list", not pg.evaluate(OPEN))
        let_go(pg, held); pg.wait_for_function(OPEN, timeout=20000)
        check("desktop: the chat stays in the fleet table", pg.evaluate("!!document.querySelector('#tb .cw.full')&&!document.getElementById('chost')"))
        br.close()
    check("no page errors", not page_errors(ERRS), page_errors(ERRS)[:3])
finally:
    srv.terminate()
print("\nall passed" if not _check.bad else f"\n{_check.bad} FAILED"); sys.exit(1 if _check.bad else 0)
