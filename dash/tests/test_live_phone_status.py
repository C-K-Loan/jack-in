#!/usr/bin/env python3
"""USER 2026-12-10 (phone): the live strip of a chat shows ONLY the bright green line ("* Onioning... 11s · 525 tokens"), still live. Nothing below it: no command text, "(ctrl+b twice ...)", "4% until
auto-compact", "+2 more", streamed text. A tap on it opens everything, another tap closes it; updates keep the chosen state. Both ways the strip is fed (the live-reply stream, the pane tail of a poll), on a
phone held upright AND sideways (wider than 760 px, touch). USER 12-11: the DESKTOP behaves the same at every width, and the opened state is kept per chat (switching chats) until a reload.
"""
from _pageerr import page_errors
import _bootstrap  # isolate the host profile/DB before importing the app
import http.server, os, sys, threading, time
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip: playwright not installed"); sys.exit(0)
import app
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:100} -> {got!r}"[:250] + ("" if ok else f"   expected {want!r}"))
now = int(time.time())
def mk(n): return {"name": n, "engine": "claude", "cwd": "/tmp", "mapping_uuid": "", "fleet": "t", "state": "live", "flags": [], "loc": "linux/user", "ram_mb": 10, "procs": 1, "junk": False, "msg_ts": now, "tx_bytes": 1, "tx_mtime": now, "age_ts": now, "age_src": "message", "age_txt": "", "model": "m", "live_uuid": "unknown"}
app.CACHE["data"] = {"generated": now, "map_dir": "x", "counts": {}, "rows": [mk("abot"), mk("bbot")]}; app.CACHE["t"] = time.time() + 10**9
app.tmux_sessions = lambda: {"abot": 1, "bbot": 1}
app.chat_payload = lambda *a, **k: (200, {"name": a[0], "engine": "claude", "live": True, "can_send": True, "state": {"state": "idle"}, "source": "transcript", "file": "f", "token": "1", "rev": "1", "items": [{"id": "a0", "role": "assistant", "text": "hi", "ts": now}], "more": False, "live_now": None})
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
B = f"http://127.0.0.1:{srv.server_address[1]}"
PANE = ("\u25cf Checking the tracker records \u00b7 21s\n  \u23bf  $ ping -c2 -W2 100.64.0.78 | tail -1; grep -o boot\n     (ctrl+b twice to run in background)")
TAIL = ["-n 1,30p; echo ---; hostgctl status 2>&1 | tail -1", "-o '\"[from user@[a-z]*\\]' /home/user/.claude/projects/x (4s \u00b7 16 lines)", "(ctrl+b twice to run in background)", "4% until auto-compact", "extra five", "extra six"]
SPIN = "\u273b Onioning\u2026 (11s \u00b7 \u2193 525 tokens)"
SEEN = "(()=>{const el=CH.get('abot').liveEl;const vis=e=>!!e&&getComputedStyle(e).display!=='none';return {hidden:el.hidden,lines:el.innerText.split('\\n').map(x=>x.trim()).filter(Boolean),tail:vis(el.querySelector('.lt')),reply:vis(el.querySelector('.lr')),h:el.getBoundingClientRect().height}})()"
PAINT = "([t,s])=>{lrPaint(CH.get('abot'),{reply:t,spinner:s})}"
POLL = "([t,s])=>{const c=CH.get('abot');c.liveEl.classList.remove('lrx');c.lrAt=0;updateLive(c,{state:{state:'working'},live_now:{spinner:s,tail:t}})}"
HIDDEN = ("ping -c2", "hostgctl", "ctrl+b", "auto-compact", "more", "Checking the tracker")
# The mocked chat feed carries no live_now, so every ~1 s poll of loadChat() would run updateLive(c,{}) and hide the strip the test just painted (a flake under load). The test feeds the strip itself:
# stop the poll, then wait for the load already in flight to land, instead of a fixed sleep.
QUIET = "()=>{loadChat=async()=>{};return true}"
LOADED = "()=>{const c=CH.get('abot');return !!c&&!!c.liveEl&&c.liveEl.isConnected&&!c.loading}"
SHOT = os.environ.get("PHONE_SHOT_DIR")
with sync_playwright() as p:
    br = p.chromium.launch(); errs = []
    for label, kw in (("phone upright", {"viewport": {"width": 390, "height": 800}, "is_mobile": True, "has_touch": True}),
                      ("phone sideways", {"viewport": {"width": 932, "height": 430}, "is_mobile": True, "has_touch": True}),
                      ("desktop", {"viewport": {"width": 1440, "height": 900}})):
        ctx = br.new_context(**kw); pg = ctx.new_page(); pg.on("pageerror", lambda e: errs.append(str(e)))
        pg.goto(B + "/"); pg.wait_for_function("window.__dkReady&&rows.length>=1", timeout=30000)
        pg.evaluate("openFullChat('abot')"); pg.wait_for_function("CH.get('abot')&&CH.get('abot').liveEl", timeout=20000); pg.evaluate(QUIET); pg.wait_for_function(LOADED, timeout=20000)
        for feed, js, body in (("stream", PAINT, PANE), ("poll tail", POLL, TAIL)):
            pg.evaluate(js, [body, SPIN]); s = pg.evaluate(SEEN)
            check(f"{label}, {feed}: ONLY the green line is on screen", (len(s["lines"]), "Onioning" in s["lines"][0], "525 tokens" in s["lines"][0], s["tail"], s["reply"]), (1, True, True, False, False))
            check(f"{label}, {feed}: none of the command / hint / auto-compact / '+N more' text, and the strip is one line high", ([w for w in HIDDEN if w in " ".join(s["lines"])], s["h"] < 30), ([], True))
            if SHOT and feed == "poll tail": pg.screenshot(path=f"{SHOT}/after-{label.replace(' ', '-')}.png")
            pg.evaluate("CH.get('abot').liveEl.click()"); o = pg.evaluate(SEEN)
            check(f"{label}, {feed}: a tap on it opens the detail", (o["tail"] or o["reply"], len(o["lines"]) > 1), (True, True))
            pg.evaluate(js, [body, SPIN.replace("11s", "14s")]); check(f"{label}, {feed}: an update keeps it open", len(pg.evaluate(SEEN)["lines"]) > 1, True)
            pg.evaluate("CH.get('abot').liveEl.click()"); pg.evaluate(js, [body, SPIN.replace("11s", "19s")]); c = pg.evaluate(SEEN)
            check(f"{label}, {feed}: tap again closes it; the green line keeps updating", (len(c["lines"]), "19s" in c["lines"][0]), (1, True))
        if label == "desktop":   # the opened state belongs to the chat: it survives switching to another chat and back, a reload resets it
            pg.evaluate(POLL, [TAIL, SPIN]); pg.evaluate("CH.get('abot').liveEl.click()")
            check("desktop: opened by a click", pg.evaluate("CH.get('abot').liveEl.classList.contains('open')"), True)
            pg.evaluate("dkOpen('bbot')"); pg.wait_for_function("CH.get('bbot')&&CH.get('bbot').liveEl", timeout=20000)
            pg.evaluate("dkOpen('abot')"); pg.wait_for_function(LOADED, timeout=20000)
            check("desktop: still open after switching to another chat and back", pg.evaluate("CH.get('abot').liveEl.classList.contains('open')"), True)
            pg.reload(); pg.wait_for_function("window.__dkReady&&rows.length>=1", timeout=30000)
            pg.evaluate("openFullChat('abot')"); pg.wait_for_function("CH.get('abot')&&CH.get('abot').liveEl", timeout=20000); pg.evaluate(QUIET); pg.wait_for_function(LOADED, timeout=20000); pg.evaluate(POLL, [TAIL, SPIN])
            s = pg.evaluate(SEEN); check("desktop: a reload resets it: only the green line again", (len(s["lines"]), s["tail"], s["reply"]), (1, False, False))
        ctx.close()
    check("no page errors", page_errors(errs), [])
    br.close()
sys.exit(1 if bad else 0)
