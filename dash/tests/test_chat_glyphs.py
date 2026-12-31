#!/usr/bin/env python3
"""At-a-glance glyphs in the chat log: every kind is classified from the row itself (sender / text / tool call) and gets its glyph + tint stripe from the ONE table (GL); an unknown row gets none; harness kinds
(💀 reaper, 📋 nudge, ⏰ heartbeat) collapse to one line (click expands), 📨 agent messages collapse too, 📤 a `cct send` tool call is a visible '→ target first-60' row; the ⋯ menu carries a legend built from the table.
Chromium desktop + WebKit iPhone. /api/chat mocked."""
import _bootstrap  # isolate the host profile/DB before importing the app
import _t
from _port import free_port
from _pageerr import page_errors
import json, os, subprocess, sys, time, urllib.request
D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip: no playwright"); sys.exit(0)
PORT = free_port()
srv = subprocess.Popen([sys.executable, f"{D}/fixture.py", "--port", str(PORT)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
check = _t.checker("oe", extra='repr')
def items():
    I = []
    def add(role, text, **k): I.append({"id": f"i{len(I)}", "role": role, "text": text, "ts": 1796660000 + len(I) * 60, **k})
    add("assistant", "plain reply, no glyph")                                             # none
    add("peer", "can you check the build?", who="cct-dev-lastact")                         # 📨
    add("peer", "idle for 2h: KEEP or kill? reply KEEP", who="cct-reaper")                 # 💀
    add("peer", "please update your status and fleet report", who="cct-harness-system")    # 📋
    add("peer", "heartbeat: wake up and check the board", who="cct-harness-system")        # ⏰
    add("note", "[cct] restarted after rollback")                                          # 🔁 (note role)
    add("user", "[cct] revived by the dash")                                               # 🔁
    add("assistant", "API Error: Connection lost")                                         # ⚠️
    add("tool", "⚙ Bash  cct send ops-master --dedup-key x \"deploy window is tomorrow at ten and I need a yes from you before then please\"")   # 📤
    add("tool", "↳ API Error: refused")                                                    # ⚠️
    add("tool", "✎ apply_patch  Add fake_note.txt\n*** Begin Patch\n*** Add File: fake_note.txt\n+a fake note\n*** End Patch")   # ✎ visible diff row, never folded
    add("tool", "⚙ Bash  ls -la")                                                          # none, hidden under the next assistant row
    add("user", "voice thing", voice={"clip": "abcdefgh1234", "n": 1, "dur": 3, "size": 100})   # 🎤
    add("user", "see [screenshot: /home/x/.cct/dash-uploads/shot-1.png]")                  # 🖼
    add("assistant", "last plain one")
    return I
def chat_route(r):
    name = r.request.url.split("name=")[-1].split("&")[0]
    r.fulfill(status=200, content_type="application/json", body=json.dumps({"name": name, "engine": "claude", "live": True, "can_send": True, "state": None, "source": "transcript", "file": "f",
              "rolled": False, "mtime": 1, "rev": "r", "token": "t", "items": items(), "more": False, "capped": False, "limit": 150, "live_now": None}))
def run(pg, label):
    pg.goto(f"http://127.0.0.1:{PORT}/"); pg.wait_for_function("document.querySelectorAll('#tb tr.row').length>0 && window.__dkReady", timeout=60000)
    pg.evaluate("openFullChat('alpha-dev-1')"); pg.wait_for_selector(".cw.full .cwlog .m.kd", timeout=30000); pg.wait_for_timeout(600)
    rows = pg.evaluate("[...document.querySelectorAll('.cw.full .cwlog .m')].map(e=>({k:(e.className.match(/k-(\\w+)/)||[])[1]||'',g:(e.querySelector('.gl')||{}).textContent||'',t:e.querySelector('.x')?e.querySelector('.x').textContent:'',stripe:getComputedStyle(e).boxShadow!=='none'}))")
    kinds = [r["k"] for r in rows if r["k"]]
    want = ["recv", "reaper", "nudge", "cron", "restart", "restart", "err", "send", "err", "edit", "voice", "img"]
    check(f"{label}: every kind is classified (reaper/nudge/cron stay collapsed rows; one glyph each)", kinds == want, kinds)
    glyph = {r["k"]: r["g"].strip() for r in rows if r["k"]}
    check(f"{label}: the glyphs are the table's", glyph == {"recv": "📨", "reaper": "💀", "nudge": "📋", "cron": "⏰", "restart": "🔁", "err": "⚠️", "send": "📤", "edit": "✎", "voice": "🎤", "img": "🖼"}, glyph)
    check(f"{label}: a file edit row stays VISIBLE (never folded) with the diff body on it",
          ("fake_note.txt" in (next((r for r in rows if r["k"] == "edit"), {}).get("t") or ""),
           "*** Begin Patch" in (next((r for r in rows if r["k"] == "edit"), {}).get("t") or "")), (True, True))
    check(f"{label}: plain rows have no glyph", [r for r in rows if not r["k"] and r["g"]] == [], rows)
    check(f"{label}: a tint stripe on every classified row", all(r["stripe"] for r in rows if r["k"]))
    send = next(r for r in rows if r["k"] == "send")["t"]
    check(f"{label}: 📤 shows '→ target' and the message (CSS cuts it to one row)", "→ ops-master" in send and "deploy window is tomorrow" in send, send)
    reaper = next(r for r in rows if r["k"] == "reaper")["t"]
    check(f"{label}: a harness row is ONE collapsed line (sender + first chars)", "cct-reaper" in reaper and "idle for 2h" in reaper, reaper)
    n = pg.locator(".cw.full .cwlog .m.agrp.k-reaper").count()
    pg.click(".cw.full .cwlog .m.agrp.k-reaper") if not label.startswith("iPhone") else pg.tap(".cw.full .cwlog .m.agrp.k-reaper"); pg.wait_for_timeout(300)
    check(f"{label}: a click expands it in place (the full message, still glyphed)", pg.locator(".cw.full .cwlog .m.peer.k-reaper:not(.agrp)").count() == 1)
    check(f"{label}: ⋯ legend lists every kind", pg.evaluate("document.querySelectorAll('.cw.full .cwlegend span').length") == 10 and "💀" in pg.inner_text(".cw.full .cwlegend", timeout=2000) if False else pg.evaluate("document.querySelectorAll('.cw.full .cwlegend span').length") == 10)
    pg.evaluate("document.querySelector('.cw.full').classList.add('menu')"); pg.wait_for_timeout(200)
    check(f"{label}: ... and it shows when the ⋯ menu is open", pg.evaluate("getComputedStyle(document.querySelector('.cw.full .cwlegend')).display") != "none")
try:
    for _ in range(60):
        try: urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/sessions", timeout=1); break
        except Exception: time.sleep(0.2)
    errs = []
    with sync_playwright() as p:
        b = p.chromium.launch(); ctx = b.new_context(viewport={"width": 1400, "height": 900}); pg = ctx.new_page(); pg.on("pageerror", lambda e: errs.append(str(e))); pg.route("**/api/chat*", chat_route)
        run(pg, "chromium desktop"); ctx.close(); b.close()
        b = p.webkit.launch(); ctx = b.new_context(**p.devices["iPhone 15"]); pg = ctx.new_page(); pg.on("pageerror", lambda e: errs.append(str(e))); pg.route("**/api/chat*", chat_route)
        run(pg, "iPhone WebKit"); ctx.close(); b.close()
    check("no page errors", not page_errors(errs), page_errors(errs)[:3])
finally:
    srv.terminate()
check.finish()