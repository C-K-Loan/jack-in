#!/usr/bin/env python3
"""(Voice-note bubble) A kept/failed voice note on a phone is a red ! bubble IN the chat log; tapping it opens a small sheet with retry / play / send as audio / discard; it disappears when the note is gone. The state is the one voiceRestore sets (class vnk on the result line).
The phone chat's bottom is ONE slim row like WhatsApp/Telegram: [attach] [pill input] [mic/send]; call and send options live in the header ... menu; the notices are
one-line chips ABOVE the composer (live strip = the spinner line only, tap to open; the queued notice fades after 6 s; a kept voice note = one red line, tap opens its buttons); the composer is
the LAST thing: its bottom is the screen's bottom minus the ONE safe-area inset (no second gap). Chromium and, when installed, WebKit at an iPhone viewport. SHOT_DIR=<dir> saves screenshots."""
import _bootstrap  # isolate the host profile/DB before importing the app
import json, os, subprocess, sys, time
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE); sys.path.insert(0, os.path.join(HERE, "tests"))
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip: playwright not installed"); sys.exit(0)
from _port import free_port
bad = 0
def check(label, ok, extra=""):
    global bad
    ok = bool(ok); bad += not ok
    print(("ok   " if ok else "FAIL ") + label, "" if ok else repr(extra)[:300])
PORT = free_port()
srv = subprocess.Popen([sys.executable, os.path.join(HERE, "fixture.py"), "--port", str(PORT)], cwd=HERE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
now = time.time(); iso = lambda t: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))
items = [{"id": f"m{i}", "role": "user" if i % 2 == 0 else "assistant", "text": f"message {i} " + "words " * 6, "ts": iso(now - 600 + i * 20)} for i in range(14)]
def route(r):
    name = r.request.url.split("name=")[-1].split("&")[0]
    r.fulfill(status=200, content_type="application/json", body=json.dumps({"name": name, "engine": "claude", "live": True, "can_send": True, "state": {"state": "idle", "sub": "queued"}, "source": "transcript", "file": "f", "rolled": False, "mtime": 1, "rev": "r", "token": "t", "items": items, "more": False, "capped": False, "limit": 150, "live_now": {"spinner": "✻ Whisking… (12s)", "tail": ["● Pin Mac config", "  └ $ ssh mac 'bash -s'", "design-master (2)"]}, "model": "claude-opus-5-5"}))
JS = """()=>{const q=s=>document.querySelector(s),f=e=>{if(!e)return null;const b=e.getBoundingClientRect(),cs=getComputedStyle(e);return{y:b.y,h:b.height,b:b.bottom,d:cs.display}};
 return{vh:innerHeight,cwin:f(q('.cw.full .cwin')),live:f(q('.cw.full .cwlive')),hint:f(q('.cw.full .cwhint')),res:f(q('.cw.full .cwres')),call:f(q('.cw.full .cwcall')),cfg:f(q('.cw.full .cwcfg')),att:f(q('.cw.full .cwatt')),mic:f(q('.cw.full .cwmic')),send:f(q('.cw.full .cwsend')),menucall:f(q('.cw.full .cwmcall')),ta:f(q('.cw.full textarea')),
  ln:[...document.querySelectorAll('.cw.full .cwlive .ln')].map(e=>e.getBoundingClientRect().height),btns:[...document.querySelectorAll('.cw.full .cwres button')].map(e=>getComputedStyle(e).display)}}"""
try:
    with sync_playwright() as p:
        for eng in ("chromium", "webkit"):
            try: br = getattr(p, eng).launch()
            except Exception as e: print("skip", eng, str(e)[:60]); continue
            ctx = br.new_context(**p.devices["iPhone 14"]); ctx.route("**/api/chat?*", route); pg = ctx.new_page()
            pg.goto(f"http://127.0.0.1:{PORT}/"); pg.wait_for_timeout(2000)
            pg.evaluate("openFullChat('alpha-manager','')"); pg.wait_for_selector(".cw.full .cwlog .m", timeout=20000); pg.wait_for_timeout(600)
            t = eng
            check(f"{t}: no kept note: no bubble", pg.evaluate("document.querySelectorAll('.cw.full .vnfail').length") == 0)
            pg.evaluate("""()=>{const c=CH.get('alpha-manager');c.res.className='cwres bad';c.res.textContent='✗ a voice note from Dec 6 was not sent; the recording is kept. ';for(const x of ['retry','play','send as audio','discard']){const b=document.createElement('button');b.className='cwb';b.textContent=x;c.res.appendChild(b)}c.res.dataset.vn='Dec 6';c.res.classList.add('vnk')}""")
            pg.wait_for_timeout(500)
            if os.environ.get("SHOT_DIR"): pg.screenshot(path=f"{os.environ['SHOT_DIR']}/vn-{eng}.png")
            info = pg.evaluate("""()=>{const b=document.querySelector('.cw.full .cwlog .vnfail'),r=document.querySelector('.cw.full .cwres');return{b:!!b,txt:b&&b.textContent,last:b&&b===document.querySelector('.cw.full .cwlog').lastElementChild,res:getComputedStyle(r).display}}""")
            check(f"{t}: the failed note is a red ! bubble, the LAST entry of the log", info["b"] and info["last"] and "!" in info["txt"] and "Dec 6" in info["txt"], info)
            check(f"{t}: nothing above the composer (the old block is gone)", info["res"] == "none", info)
            pg.tap(".cw.full .vnfail"); pg.wait_for_timeout(300)
            check(f"{t}: tapping the bubble opens the sheet with all four buttons", pg.evaluate("(()=>{const r=document.querySelector('.cw.full .cwres');return getComputedStyle(r).display!=='none'&&[...r.querySelectorAll('button')].filter(b=>getComputedStyle(b).display!=='none').length===4})()"))
            pg.tap(".cw.full .vnfail"); pg.wait_for_timeout(300)
            check(f"{t}: tapping again closes it", pg.evaluate("getComputedStyle(document.querySelector('.cw.full .cwres')).display") == "none")
            pg.evaluate("(()=>{const c=CH.get('alpha-manager');c.res.dataset.vnold='3'})()"); pg.evaluate("renderLog(CH.get('alpha-manager'))"); pg.wait_for_timeout(300)
            check(f"{t}: notes older than a day collapse into ONE bubble with a count (no bubble per note)", pg.evaluate("[document.querySelectorAll('.cw.full .vnfail').length,document.querySelector('.cw.full .vnfail').textContent.includes('3 old voice notes')]") == [1, True], pg.evaluate("document.querySelector('.cw.full .vnfail').textContent"))
            pg.evaluate("document.querySelector('.cw.full .cwres').dataset.vnold=''")
            pg.evaluate("(()=>{const c=CH.get('alpha-manager');c.res.className='cwres';c.res.textContent='recording discarded'})()"); pg.wait_for_timeout(500)
            check(f"{t}: the note is gone (discarded / sent): the bubble goes with it", pg.evaluate("document.querySelectorAll('.cw.full .vnfail').length") == 0)
            ctx.close(); br.close()
finally:
    srv.terminate()
sys.exit(1 if bad else 0)
