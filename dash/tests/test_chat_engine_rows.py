#!/usr/bin/env python3
"""Engine chat rows in the real page: tool calls with no reply yet stay visible behind a "N steps" line (a first turn still running used to show
nothing at all), and join the reply once there is one. Skips without playwright."""
from _pageerr import page_errors
import _bootstrap  # noqa: F401  isolate the host profile/DB before importing the app
import _t
import http.server, os, sys, threading, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip: playwright not installed"); sys.exit(0)
import app
check = _t.checker("gw", width=92, cut=230)

now = int(time.time())
row = {"name": "obot", "engine": "opencode", "cwd": "/tmp", "mapping_uuid": "", "fleet": "t", "state": "live", "flags": [], "loc": "linux/host-c", "ram_mb": 10,
       "procs": 1, "junk": False, "msg_ts": now, "tx_bytes": 1, "tx_mtime": now, "age_ts": now, "age_src": "message", "age_txt": "", "model": "m", "live_uuid": "unknown"}
app.CACHE["data"] = {"generated": now, "map_dir": "x", "counts": {}, "rows": [row]}; app.CACHE["t"] = time.time() + 10**9
app.tmux_sessions = lambda: {"obot": 1}
app.known_rows = lambda: {"obot": {"name": "obot", "engine": "opencode", "mapping_uuid": "u-o"}}
TS = "2026-12-23T09:00:00.000Z"
ITEMS = [{"id": "u1", "ts": TS, "role": "user", "text": "fix it"}, {"id": "t1", "ts": TS, "role": "tool", "text": "⚙ bash  sleep 20"},
         {"id": "t2", "ts": TS, "role": "tool", "text": "⚙ bash  ls"}]
app.chat_payload = lambda *a, **k: (200, {"name": "obot", "engine": "opencode", "live": True, "can_send": True, "state": {"state": "working"}, "source": "transcript",
        "file": "f", "token": "t", "rev": "r", "items": ITEMS, "more": False})
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
B = f"http://127.0.0.1:{srv.server_address[1]}"
errs = []
with sync_playwright() as p:
    br = p.chromium.launch()
    pg = br.new_page(); pg.on("pageerror", lambda e: errs.append(str(e)))
    pg.goto(B + "/agent/obot?full=1"); pg.wait_for_selector(".cw .m.tool.grp", timeout=30000)
    grp = ".cw .m.tool.grp .x"
    check("calls with no reply yet: one line says how many", pg.inner_text(grp), "2 steps")
    check("...and they are folded", pg.locator(".cw .m.tool:not(.grp)").count(), 0)
    pg.click(grp)
    check("a click shows them", pg.locator(".cw .m.tool:not(.grp)").count(), 2)
    pg.click(grp)
    check("another hides them", pg.locator(".cw .m.tool:not(.grp)").count(), 0)
    pg.evaluate("""(()=>{const c=CH.get('obot');c.items=c.items.concat([{id:'a1',ts:c.items[0].ts,role:'assistant',text:'done'}]);renderLog(c)})()""")
    check("with a reply the calls hang off it, no line of their own", (pg.locator(".cw .m.tool.grp").count(), "2 steps" in pg.inner_text(".cw .m.assistant")), (0, True))
    check("an edit/write diff row is marked like an apply_patch one, so it is never folded away",
          pg.evaluate("['✎ edit  a.py','✎ write  a.py','✎ apply_patch  Update a.py','⚙ bash  ls'].map(t=>msgKind({role:'tool',text:t}))"), ["edit", "edit", "edit", None])
    check("an edit row draws its pencil once", pg.evaluate("(()=>{const d=document.createElement('div');d.innerHTML=msgHtml({id:'e',ts:'',role:'tool',text:'✎ edit  a.py'});return d.textContent.split('✎').length-1})()"), 1)
    hint = "(e)=>{const c=CH.get('obot');c.engine=e;c.live=true;ST.obot={state:'working'};chatBanner('obot');return c.tr.querySelector('.cwhint').textContent}"
    check("a working opencode is not told claude will queue the message", pg.evaluate(hint, "opencode"), "The agent is working: a plain send is delivered when it is idle.")
    check("codex and claude name themselves", [pg.evaluate(hint, e).split("let ")[-1] for e in ("codex", "claude")], ["codex queue it.", "claude queue it."])
    check("no page errors", page_errors(errs), [])
    br.close()
check.finish()
