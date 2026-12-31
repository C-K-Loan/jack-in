#!/usr/bin/env python3
"""Desktop + phone chat bubbles (one rule set): your messages right-aligned (dark green), the agent's left (grey), other agents' left (warm tint, name on top); content-sized rounded boxes, max 65 % of the column on a desktop
(88 % phone), time inside bottom-right, same-side stack tight and a gap when the side changes, tool rows stay plain, a code block scrolls INSIDE its bubble, other agents' messages are one collapsed row, as wide as a full bubble
(sender + text cut with an ellipsis, or 'N agent messages') that expands in place on click. Chromium 1920x1080 + 2160x3840, WebKit iPhone. /api/chat mocked."""
import _bootstrap  # isolate the host profile/DB before importing the app
import _t
from _port import free_port
import json, os, subprocess, sys, time, urllib.request
D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip: no playwright"); sys.exit(0)
PORT = free_port()
srv = subprocess.Popen([sys.executable, f"{D}/fixture.py", "--port", str(PORT)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
check = _t.checker("oe", extra='repr')
LONG = "a long answer " * 60
CODE = "```\n" + "def f(a, b, c): return a + b + c  # " + "x" * 400 + "\n```"
def items():
    I = []
    def add(role, text, **k): I.append({"id": f"i{len(I)}", "role": role, "text": text, "ts": 1796660000 + len(I) * 60, **k})
    add("user", "one"); add("user", "two")                                   # 0 1
    add("assistant", "hello"); add("assistant", LONG); add("assistant", CODE)  # 2 3 4
    add("tool", "Bash(ls)")                                                  # 5 (hidden behind the assistant row)
    add("peer", "first agent line that is far too long for one row, " * 8, who="agent-x")  # 6
    add("tool", 'Bash(cct send agent-z "' + "an outgoing note, far too long for one row " * 8 + '")')
    add("user", "back")                                                      # 7
    add("peer", "a", who="agent-x"); add("peer", "b", who="agent-y")         # 8 9
    return I
def chat_route(r):
    name = r.request.url.split("name=")[-1].split("&")[0]
    r.fulfill(status=200, content_type="application/json", body=json.dumps({"name": name, "engine": "claude", "live": True, "can_send": True, "state": None, "source": "transcript", "file": "f",
              "rolled": False, "mtime": 1, "rev": "r", "token": "t", "items": items(), "more": False, "capped": False, "limit": 150, "live_now": None}))
def run(pg, label, maxfrac):
    pg.goto(f"http://127.0.0.1:{PORT}/"); pg.wait_for_function("document.querySelectorAll('#tb tr.row').length>0 && window.__dkReady", timeout=60000)
    pg.evaluate("openFullChat('alpha-dev-1')"); pg.wait_for_selector(".cw.full .cwlog .m.user", timeout=30000); pg.wait_for_timeout(500)
    R = lambda sel, n=0: pg.evaluate("(a=>{const e=[...document.querySelectorAll('.cw.full .cwlog '+a[0])][a[1]];if(!e)return null;const r=e.getBoundingClientRect();return [r.left,r.top,r.right,r.bottom,r.width]})", [sel, n])
    log = pg.evaluate("(()=>{const r=document.querySelector('.cw.full .cwlog').getBoundingClientRect();const cs=getComputedStyle(document.querySelector('.cw.full .cwlog'));return [r.left,r.right,parseFloat(cs.paddingLeft),parseFloat(cs.paddingRight)]})()")
    cl, cr = log[0] + log[2], log[1] - log[3]
    u0, u1, a0, a3, a4 = R(".m.user", 0), R(".m.user", 1), R(".m.assistant", 0), R(".m.assistant", 1), R(".m.assistant", 2)
    check(f"{label}: your messages sit at the right edge, the agent's at the left", abs(u0[2] - cr) < 3 and abs(a0[0] - cl) < 3, (u0, a0, cl, cr))
    check(f"{label}: a short message is sized to its content (not full width)", u0[4] < 160 and a0[4] < 160, (u0[4], a0[4]))
    check(f"{label}: a long message stops at {int(maxfrac*100)} % of the column", a3[4] <= (cr - cl) * maxfrac + 2, (a3[4], cr - cl))
    check(f"{label}: same-side messages stack close but do not touch (6-10 px)", 6 <= u1[1] - u0[3] <= 10, (u0, u1))
    nxt = R(".m.assistant", 0)[1] - u1[3]
    check(f"{label}: a wider gap when the side changes (> 14 px)", nxt > 14, nxt)
    check(f"{label}: the time sits inside the bubble, bottom-right", *(lambda v: (v[0], v[1]))(pg.evaluate("(()=>{const m=document.querySelector('.cw.full .cwlog .m.assistant');const t=m.querySelector('.t').getBoundingClientRect(),b=m.getBoundingClientRect();return [t.right<=b.right&&t.bottom<=b.bottom&&b.right-t.right<20&&b.bottom-t.bottom<16,[t.right,t.bottom,b.right,b.bottom]]})()")))
    check(f"{label}: colours: yours green-ish, agent's grey, distinct", pg.evaluate("(()=>{const c=s=>getComputedStyle(document.querySelector('.cw.full .cwlog '+s)).backgroundColor;const u=c('.m.user'),a=c('.m.assistant');return u!==a&&u!=='rgba(0, 0, 0, 0)'&&a!=='rgba(0, 0, 0, 0)'})()"))
    check(f"{label}: a code block scrolls inside its bubble (bubble stays within the column)", pg.evaluate("(()=>{const p=document.querySelector('.cw.full .cwlog .m.assistant .mdpre');const b=p.closest('.m').getBoundingClientRect();return p.scrollWidth>p.clientWidth&&p.getBoundingClientRect().right<=b.right+1&&getComputedStyle(p).overflowX==='auto'})()"))
    g = R(".m.peer.agrp", 0)
    gaps = pg.evaluate("(()=>{const r=[...document.querySelectorAll('.cw.full .cwlog .m')].filter(e=>e.getBoundingClientRect().height>0).map(e=>e.getBoundingClientRect());return r.slice(1).map((b,i)=>Math.round(b.top-r[i].bottom))})()")
    check(f"{label}: no row touches its neighbour (>= 6 px between any two)", min(gaps) >= 6, gaps)
    snd = pg.evaluate("(()=>{const m=document.querySelector('.cw.full .cwlog .m.tool.k-send'),b=m.getBoundingClientRect(),x=m.querySelector('.x'),xr=x.getBoundingClientRect(),t=m.querySelector('.t').getBoundingClientRect();return {l:b.left,w:b.width,h:b.height,line:parseFloat(getComputedStyle(x).lineHeight),cut:x.scrollWidth>x.clientWidth,right:t.left>=xr.right&&b.right-t.right<16,same:t.top<xr.bottom&&t.bottom>xr.top}})()")
    check(f"{label}: the outgoing send is one row with the bubbles' left edge and width", abs(snd["l"] - cl) < 3 and abs(snd["w"] - a3[4]) < 3 and snd["cut"] and snd["h"] < snd["line"] * 1.8, (snd, cl, a3))
    check(f"{label}: ... its time on the same line at the right", snd["right"] and snd["same"], snd)
    tg = pg.evaluate("""(()=>{const out=[];for(const m of document.querySelectorAll('.cw.full .cwlog .m.user,.cw.full .cwlog .m.assistant,.cw.full .cwlog .m.peer:not(.agrp)')){const t=m.querySelector('.t').getBoundingClientRect(),x=m.querySelector('.x');
      const w=document.createTreeWalker(x,NodeFilter.SHOW_TEXT);let n;while(n=w.nextNode()){if(!n.nodeValue.trim()||n.parentElement.closest('.mdpre'))continue;const r=document.createRange();r.selectNodeContents(n);for(const q of r.getClientRects())if(q.bottom>t.top&&q.top<t.bottom&&t.left-q.right<10)out.push([m.dataset.i,Math.round(t.left-q.right)])}
      if(x.getBoundingClientRect().right>t.left-10)out.push([m.dataset.i,'column'])}return out})()""")
    check(f"{label}: inside a bubble the time keeps >= 10 px from the text and 'N steps'", not tg, tg)
    txt = pg.evaluate("[...document.querySelectorAll('.cw.full .cwlog .m.peer.agrp')].map(e=>e.querySelector('.x').textContent)")
    check(f"{label}: a lone agent message shows the sender + its text", txt[0].lstrip("📨 ").startswith("agent-x") and "first agent line" in txt[0], txt)
    row = pg.evaluate("(()=>{const m=document.querySelector('.cw.full .cwlog .m.peer.agrp'),x=m.querySelector('.x'),t=m.querySelector('.t').getBoundingClientRect(),r=x.getBoundingClientRect(),b=m.getBoundingClientRect();return {h:b.height,line:parseFloat(getComputedStyle(x).lineHeight),cut:x.scrollWidth>x.clientWidth,right:t.left>=r.right&&t.right<=b.right,same:t.top<r.bottom&&t.bottom>r.top}})()")
    check(f"{label}: ... on ONE row, cut with an ellipsis", row["cut"] and row["h"] < row["line"] * 1.8, row)
    check(f"{label}: ... with the time on the same line at the right", row["right"] and row["same"], row)
    check(f"{label}: ... as wide as a full-length bubble", abs(g[4] - a3[4]) < 3, (g[4], a3[4]))
    check(f"{label}: consecutive agent messages group into one 'N agent messages' bubble", txt[1].lstrip("📨 ").startswith("2 agent messages"), txt)
    check(f"{label}: the collapsed agent bubble is left-aligned, never wider than a bubble", abs(g[0] - cl) < 3 and g[4] < (cr - cl) * maxfrac + 2, g)
    n0 = pg.locator(".cw.full .cwlog .m.peer").count()
    pg.click(".cw.full .cwlog .m.peer.agrp >> nth=1") if not label.startswith("iPhone") else pg.tap(".cw.full .cwlog .m.peer.agrp >> nth=1"); pg.wait_for_timeout(400)
    check(f"{label}: a click expands it in place (the two messages appear, left, with the sender on top)", pg.locator(".cw.full .cwlog .m.peer").count() == n0 + 2 and pg.evaluate("(()=>{const e=[...document.querySelectorAll('.cw.full .cwlog .m.peer:not(.agrp) .x b')];return e.length>=2&&getComputedStyle(e[0]).display==='block'})()"))
    pg.click(".cw.full .cwlog .m.peer.agrp >> nth=1") if not label.startswith("iPhone") else pg.tap(".cw.full .cwlog .m.peer.agrp >> nth=1"); pg.wait_for_timeout(300)
    check(f"{label}: ... and collapses again", pg.locator(".cw.full .cwlog .m.peer").count() == n0)
    if label.startswith("iPhone"):   # a touch screen shows every copy button: each must sit INSIDE its own bubble (it floated 10px above, over the bubble above), and cover no text
        bad_cp = pg.evaluate("""(()=>{const out=[];const L=document.querySelector('.cw.full .cwlog');for(const c of L.querySelectorAll('.mcpy')){const m=c.closest('.m'),a=c.getBoundingClientRect(),b=m.getBoundingClientRect();
          if(getComputedStyle(c).display==='none')continue;if(a.top<b.top-1||a.bottom>b.bottom+1||a.right>b.right+1||a.left<b.left-1)out.push('outside:'+m.dataset.i);
          const t=m.querySelector('.t').getBoundingClientRect();if(Math.min(a.right,t.right)-Math.max(a.left,t.left)>1&&Math.min(a.bottom,t.bottom)-Math.max(a.top,t.top)>1)out.push('time:'+m.dataset.i);
          const x=m.querySelector('.x');if(x){const w=document.createTreeWalker(x,NodeFilter.SHOW_TEXT);let n;while(n=w.nextNode()){if(!n.nodeValue.trim())continue;const r=document.createRange();r.selectNodeContents(n);for(const q of r.getClientRects())if(Math.min(a.right,q.right,x.getBoundingClientRect().right)-Math.max(a.left,q.left)>1&&Math.min(a.bottom,q.bottom)-Math.max(a.top,q.top)>1)out.push('text:'+m.dataset.i)}}}return [...new Set(out)]})()""")
        check(f"{label}: every copy button sits inside its own bubble and covers neither text nor the time", not bad_cp, bad_cp)
    check(f"{label}: no horizontal scroll in the log", pg.evaluate("(()=>{const l=document.querySelector('.cw.full .cwlog');return l.scrollWidth<=l.clientWidth+1})()"))
try:
    for _ in range(60):
        try: urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/sessions", timeout=1); break
        except Exception: time.sleep(0.2)
    errs = []
    with sync_playwright() as p:
        b = p.chromium.launch()
        for w, h in ((1920, 1080), (2160, 3840)):
            ctx = b.new_context(viewport={"width": w, "height": h}); pg = ctx.new_page(); pg.on("pageerror", lambda e: errs.append(str(e))); pg.route("**/api/chat*", chat_route)
            run(pg, f"chromium {w}x{h}", 0.65); ctx.close()
        b.close()
        b = p.webkit.launch(); ctx = b.new_context(**p.devices["iPhone 15"]); pg = ctx.new_page(); pg.on("pageerror", lambda e: errs.append(str(e))); pg.route("**/api/chat*", chat_route)
        run(pg, "iPhone WebKit", 0.88); ctx.close(); b.close()
    check("no page errors", not errs, errs[:3])
finally:
    srv.terminate()
check.finish()