#!/usr/bin/env python3
"""Tap-to-copy in the chat: a plain click/tap on an inline code span copies its exact text (no backticks); on a fenced block (or its copy icon, top-right) the raw content (no fence); a flash shows 'copied'; a drag-select (non-empty selection) still just selects and copies nothing. The clipboard write is recorded (navigator.clipboard.writeText wrapper; real read-back in Chromium); the no-clipboard fallback (plain http, old Safari) goes through a hidden textarea + execCommand('copy'). Chromium + WebKit (desktop and iPhone viewport)."""
import _bootstrap  # isolate the host profile/DB before importing the app
import _t
import json, os, subprocess, sys, time
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE); sys.path.insert(0, os.path.join(HERE, "tests"))
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip: playwright not installed"); sys.exit(0)
from _port import free_port
check = _t.checker("oe", extra='repr', coerce=True)
PORT = free_port()
srv = subprocess.Popen([sys.executable, os.path.join(HERE, "fixture.py"), "--port", str(PORT)], cwd=HERE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
now = time.time(); iso = lambda t: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))
TXT = "Run `cct send x` now:\n```bash\nline one\n  line two $X\n```\ndone"
items = [{"id": "t1", "role": "tool", "text": "⚙ Bash  ls", "ts": iso(now - 61)}, {"id": "a1", "role": "assistant", "text": TXT, "ts": iso(now - 60)}]
def route(r):
    name = r.request.url.split("name=")[-1].split("&")[0]
    r.fulfill(status=200, content_type="application/json", body=json.dumps({"name": name, "engine": "claude", "live": True, "can_send": True, "state": None, "source": "transcript", "file": "f", "rolled": False, "mtime": 1, "rev": "r", "token": "t", "items": items, "more": False, "capped": False, "limit": 150, "live_now": None, "model": "claude-opus-5-5"}))
REC = "window.__cp=[];const w=navigator.clipboard.writeText.bind(navigator.clipboard);navigator.clipboard.writeText=t=>{window.__cp.push(t);return w(t).catch(()=>{})};0"
try:
    with sync_playwright() as p:
        for eng in ("chromium", "webkit"):
            try: br = getattr(p, eng).launch()
            except Exception as e: print("skip", eng, str(e)[:60]); continue
            for dev in ("desktop", "iPhone 14"):
                kw = p.devices[dev] if dev != "desktop" else {"viewport": {"width": 1200, "height": 800}}
                ctx = br.new_context(**kw)
                if eng == "chromium": ctx.grant_permissions(["clipboard-read", "clipboard-write"])
                ctx.route("**/api/chat?*", route); pg = ctx.new_page(); t = f"{eng}/{dev}"
                pg.goto(f"http://127.0.0.1:{PORT}/"); pg.wait_for_timeout(2000)
                pg.evaluate("openFullChat('alpha-manager','')"); pg.wait_for_selector(".cw.full .cwlog code", timeout=20000); pg.wait_for_timeout(500)
                try: pg.evaluate(REC)
                except Exception as e: pg.evaluate("window.__cp=[];navigator.clipboard={writeText:t=>{window.__cp.push(t);return Promise.resolve()}}")
                tap = pg.tap if dev != "desktop" else pg.click
                EXP = "(()=>{const c=CH.get('alpha-manager');return [...c.exp]})()"
                check(f"{t}: (setup) the message has hidden tool calls and starts collapsed", pg.evaluate(EXP) == [], pg.evaluate(EXP))
                tap(".cw.full .cwlog .x p code, .cw.full .cwlog .x > code, .cw.full .cwlog .x code:not(.mdpre code)"); pg.wait_for_timeout(300)
                check(f"{t}: a tap on inline code copies ONLY: the bubble did not expand", pg.evaluate(EXP) == [], pg.evaluate(EXP))
                got = pg.evaluate("window.__cp")
                check(f"{t}: tapping an inline code span copies exactly its text (no backticks)", got == ["cct send x"], got)
                check(f"{t}: ... and it flashes 'copied'", pg.evaluate("!!document.querySelector('.cw.full .cwlog .cpd')"))
                pg.wait_for_timeout(1100)
                pg.evaluate("window.__cp.length=0")
                tap(".cw.full .cwlog .mdpre code"); pg.wait_for_timeout(300)
                check(f"{t}: a tap on a code block copies ONLY: the bubble did not expand", pg.evaluate(EXP) == [], pg.evaluate(EXP))
                check(f"{t}: tapping a fenced block copies its raw content (no fence, no language tag)", pg.evaluate("window.__cp") == ["line one\n  line two $X"], pg.evaluate("window.__cp"))
                pg.wait_for_timeout(1100); pg.evaluate("window.__cp.length=0")
                tap(".cw.full .cwlog .mdcp"); pg.wait_for_timeout(300)
                check(f"{t}: the copy icon (top-right of the block) copies it too and says 'copied'", pg.evaluate("window.__cp") == ["line one\n  line two $X"] and pg.evaluate("document.querySelector('.cw.full .cwlog .mdcp').textContent") == "copied", pg.evaluate("window.__cp"))
                pg.wait_for_timeout(1100)
                check(f"{t}: the icon is back after the flash", pg.evaluate("document.querySelector('.cw.full .cwlog .mdcp').textContent") == "⧉")
                pg.evaluate("window.__cp.length=0")
                tap(".cw.full .cwlog .mdcp"); pg.wait_for_timeout(1100); pg.evaluate("window.__cp.length=0")
                check(f"{t}: the copy icon does not expand it either", pg.evaluate(EXP) == [], pg.evaluate(EXP))
                pg.evaluate("(()=>{const c=document.querySelector('.cw.full .cwlog .x p code, .cw.full .cwlog .x code:not(.mdpre code)');const s=getSelection();s.removeAllRanges();const r=document.createRange();r.selectNodeContents(c);s.addRange(r)})()")
                pg.evaluate("document.querySelector('.cw.full .cwlog .x code:not(.mdpre code)').click()"); pg.wait_for_timeout(300)
                check(f"{t}: a drag-select (selection not empty) only selects: nothing is copied", pg.evaluate("window.__cp.length") == 0)
                pg.evaluate("window.__cp.length=0"); pg.evaluate("getSelection().removeAllRanges()")
                pg.evaluate("document.querySelector('.cw.full .cwlog .m .x').click()"); pg.wait_for_timeout(300)
                check(f"{t}: a tap elsewhere in the bubble still expands it (and copies nothing)", pg.evaluate(EXP) == ["x:a1"] and pg.evaluate("window.__cp.length") == 0, (pg.evaluate(EXP), pg.evaluate("window.__cp")))
                pg.evaluate("document.querySelector('.cw.full .cwlog .m .x').click()"); pg.wait_for_timeout(200)
                if eng == "chromium" and dev == "desktop":
                    pg.evaluate("getSelection().removeAllRanges()"); tap(".cw.full .cwlog .mdpre code"); pg.wait_for_timeout(400)
                    check(f"{t}: the real clipboard holds it (read back)", pg.evaluate("navigator.clipboard.readText()") == "line one\n  line two $X")
                # fallback: no async clipboard (plain http / old Safari): hidden textarea + execCommand('copy')
                pg.evaluate("getSelection().removeAllRanges();window.__ex=[];Object.defineProperty(navigator,'clipboard',{value:undefined,configurable:true});document.execCommand=c=>{if(c==='copy'){const a=document.activeElement;window.__ex.push(a&&a.value!==undefined&&a.selectionEnd-a.selectionStart===a.value.length?a.value:'?')}return true}")
                tap(".cw.full .cwlog .x code:not(.mdpre code)"); pg.wait_for_timeout(300)
                check(f"{t}: without navigator.clipboard the execCommand fallback copies the same text", pg.evaluate("window.__ex") == ["cct send x"], pg.evaluate("window.__ex"))
                ctx.close()
            br.close()
finally:
    srv.terminate()
check.finish()