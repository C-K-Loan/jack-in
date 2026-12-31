#!/usr/bin/env python3
"""Compact chat bottom area (desktop 1440 px and phone 390 px): the live terminal tail is small and capped (4 lines, the rest behind a "+N more" toggle), noise
lines (tmux focus-events hint, the bare agent name) never reach the page, an empty composer is ONE line high, "N sending" and the "send now" checkbox are never
clipped at any width, and the yellow "already queued" warning is a one-line chip (ellipsis, full text in the tooltip). The phone composer is a slim 38 px box.
SHOT_DIR=<dir> saves a screenshot per width (before/after pictures for the PR). Skips without playwright."""
from _pageerr import page_errors
import _bootstrap  # isolate the host profile/DB before importing the app
import _t
import http.server, os, sys, threading, time
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip: playwright not installed"); sys.exit(0)
import app
check = _t.checker("gw", width=92, cut=230)

# ---- server side: live_tail drops the noise rows ----
SCREEN = "\n".join(["● Read(x)", "  (cct inbox 2>&1 | tail -30) || echo failed", "  └ Queued · ctrl+x ctrl+s to send now",
                    "tmux focus-events off · add 'set -g focus-events on' to ~/.tmux.conf and reattach", "cbot", "✻ Gesticulating… (19s · ↓ 895 tokens)"])
app._capture = lambda n, ansi=False: SCREEN
lt = app.live_tail("cbot", "claude")
check("live_tail drops the tmux focus-events hint", any("focus-events" in x for x in lt["tail"]), False)
check("live_tail drops the bare agent-name row", "cbot" in lt["tail"], False)
check("live_tail keeps real lines and the spinner", (any("cct inbox" in x for x in lt["tail"]), bool(lt["spinner"])), (True, True))
app._capture = lambda n, ansi=False: "cbot\n  text with cbot in it\n"
check("a row that merely contains the agent name stays", app.live_tail("cbot", "claude")["tail"], ["text with cbot in it"])

now = int(time.time())
row = {"name": "cbot", "engine": "claude", "cwd": "/tmp", "mapping_uuid": "", "fleet": "t", "state": "live", "flags": [], "loc": "linux/host-c", "ram_mb": 10,
       "procs": 1, "junk": False, "msg_ts": now, "tx_bytes": 1, "tx_mtime": now, "age_ts": now, "age_src": "message", "age_txt": "", "model": "m", "live_uuid": "unknown"}
app.CACHE["data"] = {"generated": now, "map_dir": "x", "counts": {}, "rows": [row]}; app.CACHE["t"] = time.time() + 10**9
app.tmux_sessions = lambda: {"cbot": 1}
app.known_rows = lambda: {"cbot": {"name": "cbot", "engine": "claude", "mapping_uuid": "u-c"}}
TAIL = ["(cct inbox 2>&1 | tail -30) || echo \" (cct inbox failed)\"", 'echo "--- unread/pending ---"', "(cct inbox --unread 2>&1 | tail -20) || true", "└ Queued · ctrl+x ctrl+s to send now",
        "line five", "line six"]
app.chat_payload = lambda *a, **k: (200, {"name": "cbot", "engine": "claude", "live": True, "can_send": True, "state": {"state": "idle", "sub": "queued"}, "source": "transcript",
        "file": "f", "token": "t", "rev": "r", "items": [], "more": False, "live_now": {"spinner": "✻ Gesticulating… (19s · ↓ 895 tokens · thinking with high effort)", "tail": TAIL},
        "sendq": 1, "queued": 2})
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
B = f"http://127.0.0.1:{srv.server_address[1]}"
SHOT = os.environ.get("SHOT_DIR")
# The page's own state poll can reset ST.cbot between the waits and the measure (the hint went '' and
# the tooltip check failed 1 run in 12 under pinned load, 2026-12-08): re-apply the state in the SAME
# synchronous evaluate that measures, so nothing can run in between.
JS = """()=>{ST.cbot={state:'idle',sub:'queued'};chatBanner('cbot');const r=e=>e?e.getBoundingClientRect():null,cw=document.querySelector('.cw'),W=cw.getBoundingClientRect(),
  inside=s=>{const e=document.querySelector(s);if(!e||e.hidden||!e.offsetParent)return null;const b=r(e);return b.left>=W.left-.5&&b.right<=W.right+.5};
  const lv=document.querySelector('.cwlive'),lt=lv.querySelector('.lt'),ta=document.querySelector('.cwin textarea'),h=document.querySelector('.cwhint');
  return {over:cw.scrollWidth-cw.clientWidth,page:document.documentElement.scrollWidth-document.documentElement.clientWidth,
   q:inside('.cwq'),now:inside('.cwnowl'),send:inside('.cwsend'),ta:inside('.cwin textarea'),hint:inside('.cwhint'),
   taH:Math.round(r(ta).height),liveFs:parseFloat(getComputedStyle(lv).fontSize),liveLh:parseFloat(getComputedStyle(lt).lineHeight)||0,
   lines:lt?lt.querySelectorAll('.ln:not([hidden])').length:-1,liveText:lv.innerText,hintH:Math.round(r(h).height),hintOv:getComputedStyle(h).textOverflow,hintTitle:h.title,hintScroll:h.scrollWidth>h.clientWidth,
   liveH:Math.round(r(lv).height),more:!!lv.querySelector('.cwmorel')}}"""
errs = []
with sync_playwright() as p:
    br = p.chromium.launch()
    for width, height in ((1440, 900), (800, 900), (390, 844)):
        pg = br.new_page(viewport={"width": width, "height": height}); pg.on("pageerror", lambda e: errs.append(str(e)))
        pg.goto(B + "/agent/cbot?full=1"); pg.wait_for_selector(".cwin textarea", timeout=30000)
        pg.wait_for_function("(()=>{const l=document.querySelector('.cwlive');return l&&!l.hidden&&l.innerText.includes('Gesticulating')})()", timeout=20000)
        pg.wait_for_function("(()=>{const q=document.querySelector('.cwq');return q&&!q.hidden})()", timeout=20000)
        pg.evaluate("ST.cbot={state:'idle',sub:'queued'};chatBanner('cbot')")   # the agent shows 'Press up to edit queued messages' (ST is the page's state table)
        pg.wait_for_function("document.querySelector('.cwhint').textContent.includes('queued')", timeout=20000)
        pg.evaluate("(()=>{const t=document.querySelector('.cwin textarea');t.value='x'})()")   # a phone shows the mic while the box is empty and the send button once there is text
        m = pg.evaluate(JS); tag = f"[{width}px] "
        if SHOT:
            pg.screenshot(path=os.path.join(SHOT, f"chat-{width}.png"), clip={"x": 0, "y": height - 330, "width": width, "height": 330})
        if os.environ.get("SHOT_ONLY"):
            pg.close(); continue
        check(tag + "nothing overflows the chat sideways (box and page)", (m["over"] <= 0, m["page"] <= 0), (True, True))
        check(tag + "'N sending' is fully inside the chat, not clipped", m["q"], True)
        check(tag + "the textarea and send button are inside the chat", (m["ta"], m["send"]), (True, True))
        if m["now"] is not None:
            check(tag + "the 'send now' checkbox label is fully inside the chat", m["now"], True)
        check(tag + "the live tail shows at most 4 lines by default", m["lines"], 4)
        check(tag + "the live tail has a '+N more' toggle for the other lines", m["more"], True)
        check(tag + "the noise line (tmux focus-events) is not shown", "focus-events" in m["liveText"], False)
        check(tag + "the live tail is small (font <= 11.5px, line height <= 15px)", (m["liveFs"] <= 11.5, 0 < m["liveLh"] <= 15), (True, True))
        check(tag + "the warning is one line, a chip with ellipsis, and the tooltip has the full text",
              (m["hintH"] <= 22, m["hintOv"], "Messages are already queued" in m["hintTitle"] or "already queued" in m["hintTitle"]), (True, "ellipsis", True))
        if width >= 761:
            check(tag + "an empty composer is one line high (<= 40px: the WhatsApp-style desktop composer is a slim 38px pill)", m["taH"] <= 40, True)
        else:
            check(tag + "the phone composer is a slim 38px box", m["taH"], 38)
        # the toggle expands everything, collapses again
        pg.evaluate("document.querySelector('.cwlive').classList.add('open')")   # the live strip is one line, at every width, until clicked (test_phone_composer, test_live_phone_status)
        pg.click(".cwmorel")
        check(tag + "'+N more' shows the rest", pg.evaluate("document.querySelectorAll('.cwlive .ln:not([hidden])').length"), 6)
        pg.click(".cwmorel")
        check(tag + "and collapses back to 4", pg.evaluate("document.querySelectorAll('.cwlive .ln:not([hidden])').length"), 4)
        # grows with content
        pg.fill(".cwin textarea", "a\nb\nc")
        pg.dispatch_event(".cwin textarea", "input")
        check(tag + "the box grows with its content", pg.evaluate("document.querySelector('.cwin textarea').getBoundingClientRect().height") > m["taH"] + 15, True)
        pg.close()
    check("no page errors", page_errors(errs), [])
    br.close()
check.finish()