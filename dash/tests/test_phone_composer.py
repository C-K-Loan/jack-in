#!/usr/bin/env python3
"""The phone chat's bottom is ONE slim row like WhatsApp/Telegram: [attach] [pill input] [mic/send]; call and send options live in the header ... menu; the notices are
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
            ctx = br.new_context(**p.devices["iPhone 14"]); ctx.route("**/api/chat?*", route); ctx.route("**/api/voice", lambda r: r.fulfill(status=200, content_type="application/json", body='{"enabled": true}')); pg = ctx.new_page()
            pg.goto(f"http://127.0.0.1:{PORT}/"); pg.wait_for_timeout(2000)
            pg.evaluate("openFullChat('alpha-manager','')"); pg.wait_for_selector(".cw.full .cwlog .m", timeout=20000); pg.wait_for_timeout(600)
            pg.evaluate("""()=>{const c=CH.get('alpha-manager');const h0=hintSet;window.hintSet=(cc,tt)=>tt?h0(cc,tt):0;hintSet(c,'Messages are already queued in that terminal: yours goes in behind them.');c.res.className='cwres bad';c.res.textContent='✗ a voice note from Dec 6 was not sent; the recording is kept. ';for(const t of ['retry','play','send as audio','discard']){const b=document.createElement('button');b.className='cwb';b.textContent=t;c.res.appendChild(b)}}""")
            pg.wait_for_timeout(300); m = pg.evaluate(JS); t = eng
            if os.environ.get("SHOT_DIR"): pg.screenshot(path=f"{os.environ['SHOT_DIR']}/{eng}.png")
            check(f"{t}: ONE slim row: the composer is <= 56 px (was ~87 with the gap)", m["cwin"]["h"] <= 56, m["cwin"])
            check(f"{t}: the MIC is visible on open, at the right end of the row, after the pill (voice on)", m["mic"]["d"] != "none" and m["mic"]["h"] > 0 and m["mic"]["y"] >= m["cwin"]["y"] - 1 and m["send"]["d"] == "none", (m["mic"], m["send"]))
            check(f"{t}: call and the ... options button are not in the bar (header menu)", m["call"]["d"] == "none" and m["cfg"]["d"] == "none", (m["call"], m["cfg"]))
            check(f"{t}: the composer is the LAST thing: its bottom is the screen bottom (nothing under it; the single safe-area inset is the .cw's own padding, not observable in headless)", abs(m["vh"] - m["cwin"]["b"]) <= 4, (m["vh"], m["cwin"]))
            check(f"{t}: the queued notice is shown (a chip), and all notices sit ABOVE the composer", m["hint"]["h"] > 0 and all(m[k]["b"] <= m["cwin"]["y"] + 1 for k in ("live", "hint", "res")), m)
            check(f"{t}: live strip = one line (the step lines are hidden), <= 26 px", m["live"]["h"] <= 26 and all(h == 0 for h in m["ln"]), (m["live"], m["ln"]))
            check(f"{t}: the kept voice note is ONE line with its buttons folded", m["res"]["h"] <= 24 and set(m["btns"]) == {"none"}, (m["res"], m["btns"]))
            pg.tap(".cw.full .cwres"); pg.wait_for_timeout(200)
            check(f"{t}: tapping it opens the buttons (retry / play / send as audio / discard)", pg.evaluate("[...document.querySelectorAll('.cw.full .cwres button')].every(b=>getComputedStyle(b).display!=='none')"))
            pg.fill(".cw.full textarea", "hi"); pg.wait_for_timeout(200)
            check(f"{t}: with text the mic turns into the send arrow", pg.evaluate("[getComputedStyle(document.querySelector('.cw.full .cwmic')).display,getComputedStyle(document.querySelector('.cw.full .cwsend')).display]") == ["none", "inline-flex"] or pg.evaluate("getComputedStyle(document.querySelector('.cw.full .cwsend')).display") != "none")
            pg.fill(".cw.full textarea", ""); pg.wait_for_timeout(200)
            pg.tap(".cw.full .cwlive"); pg.wait_for_timeout(200)
            check(f"{t}: tapping the live strip opens the steps", pg.evaluate("document.querySelector('.cw.full .cwlive .ln').getBoundingClientRect().height")>0)
            pg.evaluate("document.querySelector('.cw.full .cwlive').classList.remove('open')")
            pg.tap(".cw.full .cwh .cwmenu"); pg.wait_for_timeout(200)
            check(f"{t}: the header ... menu has 'send options' (and call when voice is on)", pg.evaluate("getComputedStyle(document.querySelector('.cw.full .cwmopts')).display")=="flex")
            pg.tap(".cw.full .cwmopts"); pg.wait_for_timeout(200)
            check(f"{t}: ... and it opens the send-now / review popover", pg.evaluate("document.querySelector('.cw.full .cwin').classList.contains('cfg')"))
            pg.wait_for_timeout(5800)
            check(f"{t}: the queued notice faded by itself after 6 s (text still set, hidden)", pg.evaluate("(()=>{const h=document.querySelector('.cw.full .cwhint');return h.textContent.includes('already queued')&&getComputedStyle(h).display==='none'})()"))
            ctx.close(); br.close()
finally:
    srv.terminate()
sys.exit(1 if bad else 0)
