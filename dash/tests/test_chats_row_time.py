#!/usr/bin/env python3
"""Chats sidebar (desktop full-screen view, Masters filter): EVERY row has a last-activity time. Fallback chain: last human turn (chat_ts) -> last message (msg_ts) -> transcript mtime (tx_mtime) ->
the agent's status stamp (DECL updated_ts) -> session created/mapped time (age_ts) -> "never". Rows sort by the human's last message (USER 12-24, the server's `human`); the rest follow by name, so agent traffic
and file writes move nobody. A row with no time at all is labelled "never". Fake fixture agents. SHOTS=<dir> writes chats-row-time.png."""
from _port import free_port
import _bootstrap  # noqa: F401  (isolates the host profile/DB before importing the app)
import _t
import json, os, subprocess, sys, time, urllib.request
D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip: no playwright"); sys.exit(0)
PORT = free_port()
srv = subprocess.Popen([sys.executable, f"{D}/fixture.py", "--port", str(PORT)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
check = _t.checker("oe")
SHOTS = os.environ.get("SHOTS", "")
def dock_route(r):
    r.fulfill(status=200, content_type="application/json", body=json.dumps({"open": [], "min": [], "expanded": False, "rev": 1, "stuck": {}, "seen": {}, "ok": True, "recent": [], "archived": [],
        "human": {n: int(time.time()) - 60 * i for i, n in enumerate(("e-session-manager", "c-file-manager"), 1)}}))
def chat_route(r):
    nm = r.request.url.split("name=")[-1].split("&")[0]
    r.fulfill(status=200, content_type="application/json", body=json.dumps({"name": nm, "engine": "claude", "live": True, "can_send": True, "state": None, "source": "transcript", "file": "f", "rolled": False, "mtime": 1, "rev": "r", "token": "t", "items": [], "more": False, "capped": False, "limit": 50}))
STAMP = {}   # the status stamps the page must keep seeing: every /api/state answer (the first poll, the 10 s tick, a forced one) carries them, like a real agent-status file would
def state_route(r):
    # loadState() REPLACES DECL with the poll's `declared`: a poll landing after the test injected its stamp wiped it, and the row fell to "never" (the t308/t350 flake). Serve the real state plus the stamps; drop the
    # conditional headers so the answer is always a full 200 body, never a 304 against a base the page cached before the stamp.
    hdr = {k: v for k, v in r.request.headers.items() if k.lower() not in ("if-none-match", "x-delta-base")}
    j = r.fetch(headers=hdr).json(); j.setdefault("declared", {}).update(STAMP)
    r.fulfill(status=200, content_type="application/json", body=json.dumps(j))
try:
    for _ in range(60):
        try: urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/sessions", timeout=1); break
        except Exception: time.sleep(0.2)
    errs = []
    with sync_playwright() as p:
        b = p.chromium.launch(); pg = b.new_context(viewport={"width": 1600, "height": 1000}).new_page(); pg.on("pageerror", lambda e: errs.append(str(e)))
        pg.route("**/api/dock", dock_route); pg.route("**/api/chat*", chat_route); pg.route("**/api/state*", state_route)
        pg.goto(f"http://127.0.0.1:{PORT}/"); pg.wait_for_function("window.__dkReady && rows.length>6", timeout=30000)
        got = pg.evaluate("""()=>{
          const now=Math.floor(Date.now()/1000),blank={chat_ts:null,msg_ts:0,tx_mtime:0,age_ts:0,age_src:""};
          rows.forEach(r=>{r.junk=true});   // only the fake agents below are listed
          const mk=(n,o)=>({...rows[0],...blank,name:n,fleet:'nova',loc:'host-a',tags:[],junk:false,key:n,state:'live',...o});
          rows.push(mk('a-chat-manager',{chat_ts:now-60,msg_ts:now-30}),            // 1 human turn
                    mk('b-msg-manager',{msg_ts:now-120}),                              // 2 message / bus row
                    mk('c-file-manager',{tx_mtime:now-180}),                           // 3 transcript mtime
                    mk('d-stamp-manager',{}),                                          // 4 status stamp (DECL)
                    mk('e-session-manager',{age_ts:now-300,age_src:'created'}),        // 5 session created
                    mk('f-never-manager',{}),mk('g-never-master',{}));                 // nothing at all
          DECL['d-stamp-manager']={updated_ts:now-240};
          DK.expanded=true;DK.pdash=false;DKF.role='masters';DKF.org='';DK.chtml=null;DK.lhtml=null;dkRender();
          return rows.length}""")
        STAMP["d-stamp-manager"] = {"updated_ts": time.time() - 240}
        pg.evaluate("loadState()")   # a state poll landing AFTER the injection, every run (before: only when the machine was slow enough): the stamp must survive it
        check("a state poll after the injection keeps the status stamp", pg.evaluate("DECL['d-stamp-manager']&&DECL['d-stamp-manager'].updated_ts>0"))
        pg.evaluate("n=>openFullChat(n,'')", "a-chat-manager"); pg.wait_for_selector(".cw.full .cwh", timeout=15000); pg.wait_for_selector("#dock .dklist .dkrow", timeout=10000)
        pg.evaluate("DKF.role='masters';DK.chtml=null;DK.lhtml=null;dkRender()"); pg.wait_for_timeout(300)
        order = pg.evaluate("[...document.querySelectorAll('#dock .dklist .dkrow')].map(e=>[e.dataset.dk,e.querySelector('.dkrt span').textContent.trim()])")
        names = [o[0] for o in order]
        check("Masters filter, desktop: the two the human wrote to first, newest first, the rest by name", names == ["e-session-manager", "c-file-manager", "a-chat-manager", "b-msg-manager", "d-stamp-manager", "f-never-manager", "g-never-master"], names)
        t = dict(order)
        check("rows with any time show an age, not blank", all(t[n] and t[n] != "never" for n in names[:5]), t)
        before = names
        check("rows with no time at all say 'never'", t["f-never-manager"] == "never" and t["g-never-master"] == "never", t)
        # a live revived agent: no turn, fresh transcript write. It shows that age, and nobody moves
        pg.evaluate("""()=>{const now=Math.floor(Date.now()/1000);const r=rows.find(x=>x.name==='g-never-master');r.tx_mtime=now-5;
          rows.find(x=>x.name==='e-session-manager').age_ts=now-900;DK.lhtml=null;dkRender()}""")
        pg.wait_for_timeout(200)
        names = pg.evaluate("[...document.querySelectorAll('#dock .dklist .dkrow')].map(e=>e.dataset.dk)")
        age = pg.inner_text("#dock .dklist .dkrow[data-dk=g-never-master] .dkrt span").strip()
        check("a fresh transcript write alone gives the row an age and moves nobody", names == before and age != "never", (age, names))
        if SHOTS:
            os.makedirs(SHOTS, exist_ok=True); pg.screenshot(path=os.path.join(SHOTS, "chats-row-time.png"))
        check("no page errors", not errs, errs[:3]); b.close()
finally:
    srv.terminate()
check.finish()
