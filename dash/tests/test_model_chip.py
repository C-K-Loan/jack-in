#!/usr/bin/env python3
"""Model chip in the fullscreen chat header: the model actually in use, read from the transcript (claude-opus-5-5 -> "Opus 5.5"), a menu to switch it for claude
agents (POST /api/model, queued like a send: "after this turn"), confirmed from the transcript, errors shown; non-claude engines show their model without a menu; no model -> no chip;
the phone header shows an icon only. /api/chat, /api/model and /api/send-status are mocked: nothing is sent. Chromium + WebKit (phone)."""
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
bad = 0
def check(label, ok, extra=""):
    global bad
    bad += not ok
    print(("ok   " if ok else "FAIL ") + label, "" if ok else repr(extra)[:300])
ST = {"engine": "claude", "model": "claude-opus-5-5", "items": [], "state": None}
POSTED = []; MODEL_JOB = {"polls": 0, "result": None, "refuse": None}
def iso(t): return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))
def chat_route(r):
    body = {"name": "alpha-manager", "engine": ST["engine"], "live": True, "can_send": True, "state": ST["state"], "source": "transcript", "file": "f", "rolled": False, "mtime": 1,
            "rev": "r%d" % time.time(), "token": "t%d" % time.time(), "items": ST["items"], "more": False, "capped": False, "limit": 150, "live_now": None}
    if ST["model"] is not None: body["model"] = ST["model"]
    r.fulfill(status=200, content_type="application/json", body=json.dumps(body))
def model_route(r):
    POSTED.append(json.loads(r.request.post_data or "{}")); MODEL_JOB["polls"] = 0
    if MODEL_JOB["refuse"]:
        r.fulfill(status=403, content_type="application/json", body=json.dumps({"ok": False, "error": MODEL_JOB["refuse"]})); return
    r.fulfill(status=202, content_type="application/json", body=json.dumps({"ok": True, "pending": True, "queued": True, "ahead": 0, "send_id": "m%d" % len(POSTED)}))
def status_route(r):
    MODEL_JOB["polls"] += 1
    if MODEL_JOB["polls"] < 3:
        body = {"state": "queued" if MODEL_JOB["polls"] < 2 else "sending", "ahead": 1}
    else:
        body = {"state": "done", "code": 200, "result": MODEL_JOB["result"] or {"ok": True, "rc": 0, "kind": "ok", "label": "typed", "payload": "x"}}
    r.fulfill(status=200, content_type="application/json", body=json.dumps(body))
def chip(pg): return pg.inner_text(".cw.full .cwmodel") if pg.is_visible(".cw.full .cwmodel") else None
def open_page(br, w, label):
    ctx = br.new_context(viewport={"width": w, "height": 800}); pg = ctx.new_page(); errs = []
    pg.on("pageerror", lambda e: errs.append(str(e)))
    pg.route("**/api/chat*", chat_route); pg.route("**/api/model", model_route); pg.route("**/api/send-status*", status_route)
    pg.goto(f"http://127.0.0.1:{PORT}/agent/alpha-manager?full=1"); pg.wait_for_selector(".cw.full .cwin textarea", timeout=30000); pg.wait_for_timeout(900)
    return pg, errs
def desktop(br):
    pg, errs = open_page(br, 1300, "desktop")
    check("opus-5-5 shows as 'Opus 5.5'", chip(pg) == "◆Opus 5.5" or (chip(pg) or "").endswith("Opus 5.5"), chip(pg))
    for mid, want in (("claude-sonnet-5-5", "Sonnet 5.5"), ("claude-haiku-5-5", "Haiku 5.5"), ("claude-fable-5-2", "Fable 5.2"), ("claude-opus-5-5[1m]", "Opus 5.5"), ("claude-opus-4-20250514", "Opus 4"), ("claude-3-5-sonnet-20241022", "Sonnet 3.5")):
        ST["model"] = mid; pg.evaluate("CH.forEach(c=>{c.rev='';c.token=''})"); pg.wait_for_function("(l)=>(document.querySelector('.cw.full .cwmodel')||{}).innerText&&document.querySelector('.cw.full .cwmodel').innerText.endsWith(l)", arg=want, timeout=15000)
        check(f"{mid} -> {want}", (chip(pg) or "").endswith(want), chip(pg))
    ST["model"] = "claude-opus-5-5"; pg.wait_for_function("document.querySelector('.cw.full .cwmodel').innerText.endsWith('Opus 5.5')", timeout=15000)
    # menu
    pg.click(".cw.full .cwmodel"); pg.wait_for_selector(".cw.full .cwmodelmenu button", timeout=5000)
    opts = pg.eval_on_selector_all(".cw.full .cwmodelmenu button", "bs=>bs.map(b=>b.innerText.trim())")
    check("the menu offers the four Claude models, the current one ticked", opts == ["Fable 5.2", "✓ Opus 5.5", "Sonnet 5.5", "Haiku 5.5"], opts)
    pg.click(".cw.full .cwlogw", position={"x": 5, "y": 5}); pg.wait_for_timeout(200)
    check("a click elsewhere closes the menu", not pg.is_visible(".cw.full .cwmodelmenu"))
    # switch: queued -> "after this turn" -> done -> the transcript shows the new model
    pg.click(".cw.full .cwmodel"); pg.click(".cw.full .cwmodelmenu button[data-m=claude-sonnet-5-5]")
    pg.wait_for_function("document.querySelector('.cw.full .cwmodel').classList.contains('pend')", timeout=10000)
    check("POST /api/model with the agent and the model id", POSTED[-1].get("name") == "alpha-manager" and POSTED[-1].get("model") == "claude-sonnet-5-5" and POSTED[-1].get("device_hint") is not None, POSTED[-1:])
    check("pending: shows the target and 'after this turn'", "→ Sonnet 5.5" in chip(pg) and "after this turn" in pg.get_attribute(".cw.full .cwmodel", "title") or "switching" in pg.get_attribute(".cw.full .cwmodel", "title"), (chip(pg), pg.get_attribute(".cw.full .cwmodel", "title")))
    pg.wait_for_timeout(4500)   # the job is done (typed); the model has not changed yet: still pending, no error
    check("typed but not yet confirmed: still pending, no error", pg.evaluate("(()=>{const m=document.querySelector('.cw.full .cwmodel');return m.classList.contains('pend')&&!m.classList.contains('bad')})()"), chip(pg))
    ST["model"] = "claude-sonnet-5-5"; ST["items"] = [{"id": "a1", "role": "assistant", "text": "hi", "ts": iso(time.time() + 5)}]
    pg.evaluate("CH.forEach(c=>{c.rev='';c.token=''})")
    pg.wait_for_function("document.querySelector('.cw.full .cwmodel').innerText.includes('✓')", timeout=15000)
    check("the next turn's transcript shows Sonnet 5.5: confirmed with a tick", "Sonnet 5.5 ✓" in chip(pg).replace("\n", " "), chip(pg))
    pg.wait_for_function("!document.querySelector('.cw.full .cwmodel').innerText.includes('✓')", timeout=20000)
    check("the tick fades; the chip shows the plain model", chip(pg).endswith("Sonnet 5.5"), chip(pg))
    # refused by the server (e.g. not a browser)
    MODEL_JOB["refuse"] = "switching a model is for the person at the dashboard only"
    pg.click(".cw.full .cwmodel"); pg.click(".cw.full .cwmodelmenu button[data-m=claude-haiku-5-5]")
    pg.wait_for_function("document.querySelector('.cw.full .cwmodel').classList.contains('bad')", timeout=10000)
    check("a refused switch shows the error on the chip", "person at the dashboard" in pg.get_attribute(".cw.full .cwmodel", "title"), pg.get_attribute(".cw.full .cwmodel", "title"))
    MODEL_JOB["refuse"] = None
    # cct refused / failed to type it
    MODEL_JOB["result"] = {"ok": False, "rc": 2, "kind": "bad", "label": "cct model: agent is on a dialog, nothing typed", "payload": "x"}
    pg.click(".cw.full .cwmodel"); pg.click(".cw.full .cwmodelmenu button[data-m=claude-fable-5-2]")
    pg.wait_for_function("document.querySelector('.cw.full .cwmodel').getAttribute('title').includes('dialog')", timeout=15000)
    check("a failed send of the switch shows what cct said", "nothing typed" in pg.get_attribute(".cw.full .cwmodel", "title"))
    MODEL_JOB["result"] = None
    # typed fine, the agent answered a new turn, but the engine is still on the old model
    ST["model"] = "claude-sonnet-5-5"; ST["items"] = []
    pg.evaluate("CH.forEach(c=>{c.rev='';c.token='';c.mpend=null})")
    pg.click(".cw.full .cwmodel"); pg.click(".cw.full .cwmodelmenu button[data-m=claude-fable-5-2]")
    pg.wait_for_timeout(4500)
    ST["items"] = [{"id": "a2", "role": "assistant", "text": "again", "ts": iso(time.time() + 30)}]
    pg.evaluate("CH.forEach(c=>{c.rev='';c.token=''})")
    pg.wait_for_function("document.querySelector('.cw.full .cwmodel').classList.contains('bad')", timeout=15000)
    check("a new turn on the OLD model: the chip says the engine did not take the switch", "did not take the switch" in pg.get_attribute(".cw.full .cwmodel", "title"), pg.get_attribute(".cw.full .cwmodel", "title"))
    # non-claude engine: model shown, no menu; no model: no chip
    ST.update(engine="codex", model="gpt-5-codex", items=[]); pg.evaluate("CH.forEach(c=>{c.rev='';c.token='';c.mpend=null;c.model=''})")
    pg.wait_for_function("(document.querySelector('.cw.full .cwmodel')||{}).innerText&&document.querySelector('.cw.full .cwmodel').innerText.includes('gpt-5-codex')", timeout=15000)
    pg.click(".cw.full .cwmodel"); pg.wait_for_timeout(300)
    check("codex: the model is shown as is, and there is no switch menu", not pg.is_visible(".cw.full .cwmodelmenu"))
    ST.update(engine="claude", model=None); pg.evaluate("CH.forEach(c=>{c.rev='';c.token='';c.mpend=null;c.model=''})"); pg.wait_for_timeout(2500)
    check("no model known: no chip", not pg.is_visible(".cw.full .cwmodel"))
    check("no page errors (desktop)", not errs, errs)
    pg.context.close()
def phone(br, label):
    ST.update(engine="claude", model="claude-opus-5-5", items=[])
    pg, errs = open_page(br, 390, label)
    pg.wait_for_function("(document.querySelector('.cw.full .cwmodel')||{}).title", timeout=15000)
    m = pg.evaluate("(()=>{const b=document.querySelector('.cw.full .cwmodel'),r=b.getBoundingClientRect(),l=b.querySelector('.ml');return {w:Math.round(r.width),label:getComputedStyle(l).display,icon:getComputedStyle(b.querySelector('.mi')).display,over:document.documentElement.scrollWidth-document.documentElement.clientWidth,title:b.title}})()")
    pg.click(".cw.full .cwh .cwmenu"); pg.wait_for_timeout(300)
    inmenu = pg.evaluate("(()=>{const b=document.querySelector('.cw.full .cwmodel');return !!b.closest('.cwmore')&&b.getClientRects().length>0})()")
    check(f"{label}: on a phone the model switch is an item of the ... menu (not in the header), full model in the tooltip", inmenu and "Opus 5.5" in m["title"], (inmenu, m))
    check(f"{label}: no sideways overflow of the page", m["over"] <= 0, m)
    check(f"{label}: no page errors", not errs, errs)
    pg.context.close()
try:
    for _ in range(60):
        try:
            import urllib.request; urllib.request.urlopen(f"http://127.0.0.1:{PORT}/", timeout=2); break
        except Exception: time.sleep(0.5)
    with sync_playwright() as p:
        br = p.chromium.launch(); desktop(br); phone(br, "chromium phone"); br.close()
        wb = p.webkit.launch(); phone(wb, "webkit phone"); wb.close()
finally:
    srv.terminate()
sys.exit(1 if bad else 0)
