#!/usr/bin/env python3
"""Animated avatars by agent state (USER 12-20): the avatar of a Recent chats row and of the chat header carries ONE state class (avs-work / wait / bad / idle / done, from the AVS table in index.html);
reduced motion switches the keyframes off but keeps the ring + badge; an unknown state stays plain. SHOTS=<dir> also writes a screenshot per viewport (the five states side by side)."""
from _port import free_port
from _pageerr import page_errors
import _bootstrap  # noqa: F401  isolate the host profile/DB before importing the app
import json, os, subprocess, sys, time, urllib.request
D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip: no playwright"); sys.exit(0)
import _check
from _check import check
PORT = free_port()
srv = subprocess.Popen([sys.executable, f"{D}/fixture.py", "--port", str(PORT)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
B = f"http://127.0.0.1:{PORT}"
# live state (ST) / declared badge (DECL) -> the visual state class the table must give
CASES = [("working", None, "avs-work"), ("input-busy", None, "avs-wait"), ("blocked", None, "avs-bad"), ("idle", None, "avs-idle"), ("idle", "done", "avs-done"), ("error", None, "avs-bad"), ("dead-pane", None, "avs-bad"), ("unknown", None, "")]
SET = "([names,cases])=>{names.forEach((n,i)=>{const c=cases[i],r=rows.find(x=>x.name===n);r.state='live';ST[n]={state:c[0]};DECL[n]=c[1]?{badge:c[1]}:{};});DK.lhtml=null;dkRender()}"
try:
    for _ in range(60):
        try: urllib.request.urlopen(B + "/api/sessions", timeout=1); break
        except Exception: time.sleep(0.2)
    names = []
    def dock_route(r):
        rec = [{"name": n, "ts": 1780000000 - i, "last": {"role": "assistant", "text": "hi", "ts": 1780000000 - i}, "unread": 0, "sendq": 0, "queued": 0} for i, n in enumerate(names)]
        body = {"ok": True, "open": [], "min": [], "expanded": True, "rev": 1, "stuck": {}, "seen": {}, "recent": rec}
        r.fulfill(status=200, content_type="application/json", body=json.dumps(body))
    def run(pg, label, phone):
        pg.goto(B + "/"); pg.wait_for_function("window.__dkReady && rows.length>=8", timeout=30000)
        if not names:
            names.extend(pg.evaluate("rows.filter(r=>!r.junk).slice(0,8).map(r=>r.name)")); pg.reload(); pg.wait_for_function("window.__dkReady && rows.length>=8", timeout=30000)
        if not phone: pg.wait_for_selector("#dock .dkpill"); pg.click("#dock .dkpill")
        pg.wait_for_selector("#dock .dkrow", timeout=10000)
        pg.evaluate(SET, [names, CASES]); pg.wait_for_selector("#dock .dkrow .dkav")
        got = pg.evaluate("names=>names.map(n=>{const e=document.querySelector('#dock .dkrow[data-dk=\"'+n+'\"] .dkav');return e?[...e.classList].filter(c=>c.startsWith('avs-')).join(' '):null})", names)
        check(f"{label}: every Recent chats row avatar gets the class of its state (work / wait / bad x3 / idle / done / none)", got == [c[2] for c in CASES], got)
        anim = pg.evaluate("n=>['avs-work','avs-wait','avs-bad','avs-idle'].map(c=>{const e=document.querySelector('#dock .dkav.'+c);return e?getComputedStyle(e).animationName:'missing'})", names)
        check(f"{label}: working pulses, waiting bounces, blocked shakes, idle is still", anim == ["avpulse", "avbounce", "avshake", "none"], anim)
        badge = pg.evaluate("['avs-wait','avs-bad','avs-done'].map(c=>getComputedStyle(document.querySelector('#dock .dkav.'+c),'::after').content)")
        check(f"{label}: wait / blocked / done carry a small badge (?, !, check)", badge == ['"?"', '"!"', '"\u2713"'], badge)
        dim = pg.evaluate("getComputedStyle(document.querySelector('#dock .dkav.avs-idle')).opacity")
        check(f"{label}: idle is slightly dimmed", float(dim) < 1, dim)
        # one state class at a time: a state change swaps it
        pg.evaluate("n=>{ST[n]={state:'blocked'};DK.lhtml=null;dkRender()}", names[0]); pg.wait_for_timeout(100)
        cls = pg.evaluate("n=>document.querySelector('#dock .dkrow[data-dk=\"'+n+'\"] .dkav').className", names[0])
        check(f"{label}: a state change swaps the class (never two)", "avs-bad" in cls and "avs-work" not in cls, cls)
        pg.evaluate(SET, [names, CASES])
        if os.environ.get("SHOTS"):
            os.makedirs(os.environ["SHOTS"], exist_ok=True); pg.wait_for_timeout(250)
            pg.locator("#dock .dklist").screenshot(path=os.path.join(os.environ["SHOTS"], f"avatars-{label.split()[0]}.png"))
        # the chat header avatar follows the live state
        pg.evaluate(f"openFullChat({names[1]!r},'')"); pg.wait_for_selector(".cw.full .cwav", timeout=15000)
        pg.evaluate("n=>{ST[n]={state:'input-busy'};chatBanner(n)}", names[1])
        check(f"{label}: the chat header avatar takes the waiting class", pg.evaluate("document.querySelector('.cw.full .cwav').classList.contains('avs-wait')"))
        pg.evaluate("n=>{ST[n]={state:'working'};chatBanner(n)}", names[1])
        check(f"{label}: ... and swaps it when the agent works again", pg.evaluate("[...document.querySelector('.cw.full .cwav').classList].filter(c=>c.startsWith('avs-')).join()") == "avs-work")
        if os.environ.get("SHOTS"):
            for s_ in ("working", "input-busy", "blocked", "idle"):
                pg.evaluate("([n,s])=>{ST[n]={state:s};chatBanner(n)}", [names[1], s_]); pg.wait_for_timeout(120)
                pg.locator(".cw.full .cwh").screenshot(path=os.path.join(os.environ["SHOTS"], f"avatars-header-{label.split()[0]}-{s_}.png"))
        pg.emulate_media(reduced_motion="reduce"); pg.wait_for_timeout(100)
        rm = pg.evaluate("n=>['avs-work','avs-wait','avs-bad'].map(c=>{const e=document.querySelector('#dock .dkav.'+c)||document.querySelector('.cw.full .cwav.'+c);return e?[getComputedStyle(e).animationName,getComputedStyle(e).boxShadow!=='none']:['gone',0]})", names)
        pg.evaluate("n=>{ST[n]={state:'working'};chatBanner(n)}", names[1])
        hd = pg.evaluate("[getComputedStyle(document.querySelector('.cw.full .cwav')).animationName,getComputedStyle(document.querySelector('.cw.full .cwav')).boxShadow!=='none']")
        check(f"{label}: prefers-reduced-motion: no animation anywhere, the ring stays", all(a == "none" and b for a, b in rm if a != "gone") and hd == ["none", True], (rm, hd))
        pg.emulate_media(reduced_motion="no-preference")
    errs = []
    with sync_playwright() as p:
        def page(ctx):
            pg = ctx.new_page(); pg.on("pageerror", lambda e: errs.append(str(e))); pg.route("**/api/dock", dock_route); return pg
        b = p.chromium.launch(); pg = page(b.new_context(viewport={"width": 1300, "height": 900}))
        run(pg, "desktop", False); b.close()
        b = p.webkit.launch(); pg = page(b.new_context(**p.devices["iPhone 15"]))
        run(pg, "iPhone 15", True)
        check("no page errors", not page_errors(errs), page_errors(errs)[:3]); b.close()
finally:
    srv.terminate()
sys.exit(1 if _check.bad else 0)
