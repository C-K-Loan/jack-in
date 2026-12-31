#!/usr/bin/env python3
"""Recent chats = every chat, WhatsApp style (USER 12-07): the list is paged (30 at a time) but its FIRST page fills the visible height (a tall 4K screen: 2160x3840, also 3840x2160 and a phone), more load on scroll and again on resize/zoom; the oldest conversation is the LAST row after scrolling to the end; an agent's age is its last message / transcript write (a dormant agent has no msg_ts: it read as its first send, ~5 months). Skips without playwright."""
import _bootstrap  # isolate the host profile/DB before importing the app
import json, os, subprocess, sys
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
SEED = """()=>{const now=Math.floor(Date.now()/1000),D=86400,R=[];
 for(let i=0;i<300;i++)R.push({name:'chat-'+i,engine:'claude',state:'dormant',fleet:'',tags:[],parent:'',spawned_by:'',loc:'linux/host-a',age_ts:now-Math.floor((i+1)*0.8*D),msg_ts:null,junk:false});
 R.push({name:'oldest-master',engine:'claude',state:'dormant',fleet:'',tags:[],parent:'',spawned_by:'',loc:'linux/host-a',age_ts:now-244*D,msg_ts:null,junk:false});   // the OLDEST: must be the last row
 R.push({name:'branch-by-agent',engine:'claude',state:'dormant',fleet:'',tags:[],parent:'some-manager',spawned_by:'some-manager',loc:'linux/host-a',age_ts:now-3*D,msg_ts:null,junk:false});   // spawned by an agent, never talked to: not a chat
 R.push({name:'tt-scopes-fresh',engine:'claude',state:'dormant',fleet:'',tags:[],parent:'m',spawned_by:'',loc:'linux/host-a',age_ts:now-46*D,msg_ts:null,junk:false});
 rows=R;DKF.lim=30;DKF.org='';DKF.role='';DK.lhtml=null;dkRender()}"""
def dock_mock(rec, now):
    """The mocked /api/dock: the made-up recent list, the oldest chat in `more`, and when the human wrote to each."""
    old = now - 244 * 86400
    body = {"seen": {}, "stuck": {}, "rev": 1, "archived": [], "recent": rec, "more": [{"name": "oldest-master", "ts": old}], "human": {**{x["name"]: x["ts"] for x in rec}, "oldest-master": old}}
    return lambda r: r.fulfill(status=200, content_type="application/json", body=json.dumps(body)) if r.request.method == "GET" else r.continue_()
try:
    with sync_playwright() as p:
        br = p.chromium.launch()
        for nm, w, h in (("tall 4K", 2160, 3840), ("wide 4K", 3840, 2160), ("phone", 390, 844)):
            import time as _t
            _n = int(_t.time()); _rec = [{"name": f"chat-{i}", "ts": _n - int((i + 1) * 0.8 * 86400) - 3600, "last": None, "unread": 0, "sendq": 0, "queued": 0} for i in range(300)]
            _rec += [{"name": "tt-scopes-fresh", "ts": _n - 200 * 86400, "last": None, "unread": 0, "sendq": 0, "queued": 0}]
            _rec.sort(key=lambda x: -x["ts"])   # the server's list: newest send first
            ctx = br.new_context(viewport={"width": w, "height": h}, device_scale_factor=1, is_mobile=(nm == "phone"), has_touch=(nm == "phone")); pg = ctx.new_page()
            ctx.route("**/api/dock", dock_mock(_rec, _n))
            pg.goto(f"http://127.0.0.1:{PORT}/"); pg.wait_for_function("window.__dkReady", timeout=30000); pg.wait_for_timeout(500)
            if not pg.query_selector("#dock .dkpanel"): pg.evaluate("document.querySelector('#dock .dkpill').click()")
            pg.wait_for_selector("#dock .dklist", timeout=10000)
            if nm != "phone":   # the full-screen chat has the sidebar at the FULL height (the tall-4K case)
                pg.evaluate("openFullChat('alpha-manager','')"); pg.wait_for_timeout(1200)
            pg.evaluate(SEED); pg.wait_for_timeout(800)
            m = pg.evaluate("(()=>{const l=document.querySelector('#dock .dklist');return{ch:l.clientHeight,sh:l.scrollHeight,rows:l.querySelectorAll('.dkrow').length,names:[...l.querySelectorAll('.dkrow .dkn b')].map(e=>e.textContent)}})()")
            print("   list", nm, m["ch"], m["sh"], m["rows"]); check(f"{nm}: the first page fills the visible height (rows reach the bottom, no empty band)", m["sh"] > m["ch"] and m["ch"] > (300 if nm == "phone" else 1500), (m["ch"], m["sh"], m["rows"]))
            for _ in range(30):
                pg.evaluate("(()=>{const l=document.querySelector('#dock .dklist');l.scrollTop=l.scrollHeight})()"); pg.wait_for_timeout(120)
            last = pg.evaluate("(()=>{const r=[...document.querySelectorAll('#dock .dklist .dkrow')];const t=r[r.length-1];return[t.querySelector('.dkn b').textContent,r.length,t.textContent]})()")
            check(f"{nm}: scrolled to the end, the OLDEST conversation (oldest-master, 244 days, known only from the transcript index `more`) is the last row, all {last[1]} chats paged in", last[0] == "oldest-master" and last[1] == 302, last[:2])
            check(f"{nm}: its age reads in weeks/months from the last message, not from a first send", any(x in last[2] for x in ("8mo", "34w", "35w")), last[2][:120])
            tt = pg.evaluate("[...document.querySelectorAll('#dock .dklist .dkrow')].filter(r=>r.textContent.includes('tt-scopes-fresh')).map(r=>r.textContent)")
            check(f"{nm}: the agent whose send was 200 days ago but wrote 46 days ago reads 1mo, not ~7mo (last message wins)", tt and tt[0].endswith("1mo"), tt)
            if nm == "wide 4K":
                pg.set_viewport_size({"width": 2160, "height": 3840}); pg.wait_for_timeout(800)
                n2 = pg.evaluate("document.querySelectorAll('#dock .dklist .dkrow').length")
                check(f"{nm}->tall: a resize re-fills the list", n2 > 0 and pg.evaluate("(()=>{const l=document.querySelector('#dock .dklist');return l.scrollHeight>=l.clientHeight})()"))
            ctx.close()
        br.close()
finally:
    srv.terminate()
sys.exit(1 if bad else 0)
