#!/usr/bin/env python3
"""Phone Recent chats, WhatsApp-style (USER 12-05): a scrollable row of filter chips (All / Masters / Devs / Research, then one per ORG with its icon); an org or role chip lists ALL its agents (not only recent) by latest
activity, 30 more as the list scrolls; roles are mutually exclusive, a role and an org combine, a tap on the active chip clears it, the choice is per device (localStorage, never POSTed). Rows: no visible x; a swipe-left drags the row, past ~40% it
LOCKS open and shows a Hide action (a short swipe snaps back, a vertical move never locks, another swipe / a tap elsewhere closes the open row, the lift is not a tap); an 'Archived N' row at the top opens the hidden chats where a swipe offers
Unhide. Desktop keeps its header, no chips, the x on hover. Chromium with the iPhone 15 profile (synthetic touch events: WebKit has no Touch constructor); Chromium desktop as the control. /api/dock and /api/chat are mocked."""
from _port import free_port
from _pageerr import page_errors
import _bootstrap  # isolate the host profile/DB before importing the app
import json, os, subprocess, sys, time, urllib.request
D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip: no playwright"); sys.exit(0)
PORT = free_port()
srv = subprocess.Popen([sys.executable, f"{D}/fixture.py", "--port", str(PORT)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
import _check
from _check import check
SHOTS = os.environ.get("SHOTS", "")
def shot(pg, name):
    if SHOTS: os.makedirs(SHOTS, exist_ok=True); pg.screenshot(path=os.path.join(SHOTS, name + ".png"))
POSTS, REC, ARCH = [], [], []
# when the human last wrote to whom (what the list sorts by): the made-up Zeta agents below, then the recent ones in their order
HUMAN = {**{f"zeta-dev-{i}": 1779000000 - i * 10 for i in range(70)}, "zeta-research-bot": 1779500000, "zeta-lead": 1779400000, "zeta-analyst": 1779300000}
def dock_route(r):
    if r.request.method == "POST":
        q = json.loads(r.request.post_data or "{}"); POSTS.append(q)
        if q.get("hide") in REC: REC.remove(q["hide"]); ARCH.insert(0, q["hide"])   # the mock server keeps the state like the real one
        if q.get("unhide") in ARCH: ARCH.remove(q["unhide"]); REC.insert(0, q["unhide"])
    r.fulfill(status=200, content_type="application/json", body=json.dumps({"open": [], "min": [], "expanded": False, "rev": 1, "stuck": {}, "seen": {}, "ok": True, "human": {**HUMAN, **{n: 1780000000 - i for i, n in enumerate(REC)}},
              "recent": [{"name": n, "ts": 1780000000 - i, "last": {"role": "assistant", "who": "them", "text": "hello " + n, "ts": 1780000000 - i}, "unread": 0, "sendq": 0, "queued": 0} for i, n in enumerate(REC)],
              "archived": [{"name": n, "ts": 1770000000 - i, "last": {"who": "them", "text": "old " + n, "ts": 1770000000 - i}} for i, n in enumerate(ARCH)]}))
def chat_route(r):
    nm = r.request.url.split("name=")[-1].split("&")[0]
    r.fulfill(status=200, content_type="application/json", body=json.dumps({"name": nm, "engine": "claude", "live": True, "can_send": True, "state": None, "source": "transcript", "file": "f", "rolled": False, "mtime": 1, "rev": "r", "token": "t", "items": [], "more": False, "capped": False, "limit": 150, "live_now": None}))
SW = """async([sel,dx,dy,steps,fx])=>{const el=document.querySelector(sel);const r=el.getBoundingClientRect();const x0=r.x+r.width*(fx||0.8),y0=r.y+r.height/2;
  const mk=(t,x,y)=>{const tc=new Touch({identifier:1,target:el,clientX:x,clientY:y});return new TouchEvent(t,{touches:t==='touchend'?[]:[tc],changedTouches:[tc],bubbles:true,cancelable:true})};
  el.dispatchEvent(mk('touchstart',x0,y0));for(let i=1;i<=steps;i++){el.dispatchEvent(mk('touchmove',x0+dx*i/steps,y0+dy*i/steps));await new Promise(r=>setTimeout(r,16))}
  el.dispatchEvent(mk('touchend',x0+dx,y0+dy));await new Promise(r=>setTimeout(r,350));return true}"""
def vis(pg, sel):
    return pg.evaluate("s=>{const e=document.querySelector(s);if(!e)return false;const r=e.getBoundingClientRect(),c=getComputedStyle(e);return r.width>0&&r.height>0&&c.visibility!=='hidden'&&c.display!=='none'}", sel)
def listnames(pg):
    return pg.evaluate("[...document.querySelectorAll('#dock .dklist .dkrow')].map(e=>e.dataset.dk)")
def setup(pg):
    pg.route("**/api/dock", dock_route); pg.route("**/api/chat*", chat_route)
    pg.goto(f"http://127.0.0.1:{PORT}/"); pg.wait_for_function("window.__dkReady && rows.length>6 && ORGS", timeout=30000)
    if not REC:
        nm = pg.evaluate("rows.filter(r=>!r.junk).map(r=>r.name)")
        REC.extend(nm[:3]); ARCH.extend(nm[3:5])
        pg.reload(); pg.wait_for_function("window.__dkReady && rows.length>6", timeout=30000)
try:
    for _ in range(60):
        try: urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/sessions", timeout=1); break
        except Exception: time.sleep(0.2)
    errs = []
    with sync_playwright() as p:
        b = p.chromium.launch(); ctx = b.new_context(**p.devices["iPhone 15"]); pg = ctx.new_page(); pg.on("pageerror", lambda e: errs.append(str(e)))
        setup(pg)
        # make a controlled world: tags, orgs, 70 extra agents of one fleet for the infinite scroll
        pg.evaluate("""()=>{const mk=(n,f,ts,tags)=>({...rows[0],name:n,fleet:f,tags:tags||[],msg_ts:ts,activity:ts,junk:false,key:n});
          for(let i=0;i<70;i++)rows.push(mk('zeta-dev-'+i,'zeta',1779000000-i*10,[]));
          rows.push(mk('zeta-research-bot','zeta',1779500000,[]),mk('zeta-lead','zeta',1779400000,['role-master']),mk('zeta-analyst','zeta',1779300000,[]));
          ORGS.splice(0,ORGS.length,{org:'Alpha',folder:'cct',fleets:['alpha'],prefixes:[]},{org:'Zeta',folder:'ghost',fleets:['zeta'],prefixes:[]});
          ORGMAP.clear();ORGMAP.set('alpha','Alpha');ORGMAP.set('zeta','Zeta');FI.icons=new Set(['org-cct','org-ghost']);FI.folder={Alpha:'cct',Zeta:'ghost'};
          DK.pdash=false;DK.chtml=null;DK.lhtml=null;dkRender()}""")
        pg.wait_for_selector("#dock .dkchips .dkchip", timeout=10000)
        chips = pg.evaluate("[...document.querySelectorAll('#dock .dkchips .dkchip')].map(e=>[e.textContent.trim(),e.classList.contains('on'),!!e.querySelector('img')])")
        check("chips: All (selected) / Masters / Devs / Research, then one per org with its icon", [c[0] for c in chips] == ["All", "Masters", "Devs", "Research", "Alpha", "Zeta"] and chips[0][1] and not any(c[1] for c in chips[1:]) and chips[4][2] and chips[5][2] and not any(c[2] for c in chips[:4]), chips)
        check("chips: one horizontal row (scrollable), pill shaped", pg.evaluate("(()=>{const c=document.querySelector('#dock .dkchips'),a=c.querySelector('.dkchip'),b=c.querySelector('.dkchip:last-child');return getComputedStyle(c).overflowX==='auto'&&Math.abs(a.getBoundingClientRect().y-b.getBoundingClientRect().y)<2&&parseFloat(getComputedStyle(a).borderRadius)>=16})()"))
        check("All: the list is the Recent list (3) + an 'Archived 2' row on top", listnames(pg) == REC and vis(pg, "#dock .dkarch") and "2" in pg.inner_text("#dock .dkarch"), (listnames(pg), pg.inner_text("#dock .dklist")[:60]))
        shot(pg, "recents-all")
        # org chip: ALL agents of the org, by activity, lazily
        pg.tap("#dock .dkchip[data-fc='o:Zeta']"); pg.wait_for_timeout(300)
        got = listnames(pg)
        check("org chip: lists the org's agents (not only recent ones), 30 at first", len(got) == 30 and all(n.startswith("zeta") for n in got), (len(got), got[:3]))
        ts = pg.evaluate("n=>n.map(x=>{const r=rows.find(r=>r.name===x);return r.msg_ts})", got)
        check("... sorted by the human's last message, newest first (wherever the agent sits in the data)", ts == sorted(ts, reverse=True) and got[0] == "zeta-research-bot", (got[:2], ts[:3]))
        pg.evaluate("document.querySelector('#dock .dklist').scrollTop=1e6"); pg.wait_for_timeout(500)
        n1 = len(listnames(pg))
        pg.evaluate("document.querySelector('#dock .dklist').scrollTop=1e6"); pg.wait_for_timeout(500)
        n2 = len(listnames(pg))
        check("... and loads 30 more each time the list is scrolled to the end (infinite scroll)", n1 == 60 and n2 == 73, (n1, n2))
        shot(pg, "recents-org")
        check("the selection is per device: stored in localStorage, never POSTed to /api/dock", json.loads(pg.evaluate("localStorage.getItem('cctdockf')") or "{}").get("org") == "Zeta" and not any("org" in x or "role" in x or "chip" in json.dumps(x) for x in POSTS), POSTS[-2:])
        # role chips
        pg.tap("#dock .dkchip[data-fc='r:masters']"); pg.wait_for_timeout(300)
        got = listnames(pg)
        check("org + Masters combine: only Zeta's masters (role tag or -master/-manager/manager name)", got == ["zeta-lead"], got)
        pg.tap("#dock .dkchip[data-fc='r:research']"); pg.wait_for_timeout(300)
        got = listnames(pg); on = pg.evaluate("[...document.querySelectorAll('#dock .dkchip.on')].map(e=>e.textContent.trim())")
        check("roles are mutually exclusive (Research replaces Masters), the org chip stays on: Zeta + Research", on == ["Research", "Zeta"] and set(got) == {"zeta-research-bot", "zeta-analyst"}, (on, got))
        pg.tap("#dock .dkchip[data-fc='r:devs']"); pg.wait_for_timeout(300)
        got = listnames(pg)
        check("Devs: -dev-N names", len(got) == 30 and all("-dev-" in n for n in got), got[:3])
        isrole = lambda **r: pg.evaluate("r=>Object.keys(DKROLES).filter(k=>dkRoleOf(r,k))", r)
        check("a role set with `cct role` beats the name and the tag", isrole(name="zeta-dev-1", role="manager") == ["masters"] and isrole(name="zeta-manager", tags=["role-master"], role="dev") == ["devs"] and isrole(name="zeta-manager", role="ops") == [])
        check("no recorded role: the name and the tag decide as before", isrole(name="zeta-manager", role="") == ["masters"] and isrole(name="zeta-lead", tags=["role-master"]) == ["masters"])
        check("a master's voice clone (<master>-voice) is not a master; the master beside it is", isrole(name="zeta-master-voice") == [] and isrole(name="box:zeta-manager-voice") == [] and isrole(name="zeta-master") == ["masters"] and isrole(name="zeta-voice-master") == ["masters"])
        pg.tap("#dock .dkchip[data-fc='r:devs']"); pg.wait_for_timeout(300)
        check("a tap on the active chip clears it (Zeta alone again)", pg.evaluate("[...document.querySelectorAll('#dock .dkchip.on')].map(e=>e.textContent.trim())") == ["Zeta"])
        pg.tap("#dock .dkchip[data-fc='o:Alpha']"); pg.tap("#dock .dkchip[data-fc='r:masters']"); pg.wait_for_timeout(300)
        got = listnames(pg)
        check("Alpha + Masters: only Alpha's manager agents", len(got) >= 1 and all("manager" in n or n.endswith("-master") for n in got) and all(pg.evaluate("n=>rows.find(r=>r.name===n).fleet", n) == "alpha" for n in got), got)
        pg.reload(); pg.wait_for_function("window.__dkReady && rows.length>6", timeout=30000); pg.evaluate("DK.pdash=false;dkRender()"); pg.wait_for_selector("#dock .dkchips .dkchip", timeout=10000)
        check("the selection survives a reload (this device only)", pg.evaluate("JSON.parse(localStorage.getItem('cctdockf')).role") == "masters" and pg.evaluate("[...document.querySelectorAll('#dock .dkchip.on')].map(e=>e.textContent.trim()).includes('Masters')"))
        pg.tap("#dock .dkchip[data-fc='all']"); pg.wait_for_timeout(300)
        check("All clears both filters and shows the Recent list again", listnames(pg) == REC and json.loads(pg.evaluate("localStorage.getItem('cctdockf')")) == {"org": "", "role": ""})
        # rows: no visible x; swipe
        check("rows: no visible x on a phone", pg.locator("#dock .dkxr").count() == 0)
        r0, r1 = f"#dock .dkrw[data-sw='{REC[0]}']", f"#dock .dkrw[data-sw='{REC[1]}']"
        pg.evaluate(SW, [r0 + " .dkrow", -60, 2, 6])
        check("short swipe (< 40% of the row): follows the finger, snaps back, nothing revealed", not pg.evaluate("!!document.querySelector('#dock .dkrw.open')") and pg.evaluate("s=>document.querySelector(s).style.transform", r0 + " .dkrow") in ("", "none"))
        pg.evaluate(SW, [r0 + " .dkrow", -200, 500, 8])
        check("a mostly vertical move never locks a swipe (the list scrolls)", not pg.evaluate("!!document.querySelector('#dock .dkrw.open')") and pg.locator(".cw.full").count() == 0)
        pg.evaluate(SW, [r0 + " .dkrow", -240, 3, 8])
        check("long swipe (> 40%): the row LOCKS open and shows the Hide action; the lift did not open the chat", pg.evaluate("document.querySelector('#dock .dkrw.open')!==null") and vis(pg, r0 + " .dkab") and pg.locator(".cw.full").count() == 0)
        shot(pg, "recents-swipe")
        pg.evaluate(SW, [r1 + " .dkrow", -240, 3, 8])
        check("swiping another row closes the open one (only one open)", pg.evaluate("document.querySelectorAll('#dock .dkrw.open').length") == 1 and pg.evaluate("s=>document.querySelector(s).classList.contains('open')", r1))
        pg.tap("#dock .dkchip[data-fc='all']"); pg.wait_for_timeout(300)
        check("a tap elsewhere closes the open row", pg.evaluate("document.querySelectorAll('#dock .dkrw.open').length") == 0)
        pg.evaluate(SW, [r0 + " .dkrow", -240, 3, 8]); POSTS.clear(); HID = REC[0]
        pg.tap(r0 + " .dkab"); pg.wait_for_timeout(500)
        check("tap Hide: the row goes (same action as the old x: POST hide), Archived count grows", HID not in listnames(pg) and {"hide": HID} in POSTS and "3" in pg.inner_text("#dock .dkarch"), (POSTS, listnames(pg)))
        # archived view
        pg.tap("#dock .dkarch"); pg.wait_for_timeout(300)
        got = listnames(pg)
        check("Archived row opens the hidden chats (with a back row); chips are hidden there", set(got) == set(ARCH) and vis(pg, "#dock .dkarch.back") and not vis(pg, "#dock .dkchips"), got)
        UNH = ARCH[0]; a0 = f"#dock .dkrw[data-sw='{UNH}']"
        pg.evaluate(SW, [a0 + " .dkrow", -240, 3, 8]); POSTS.clear()
        check("swipe in Archived offers Unhide", "Unhide" in pg.inner_text(a0 + " .dkab"))
        pg.tap(a0 + " .dkab"); pg.wait_for_timeout(500)
        check("Unhide: POST unhide, the row leaves the archive list", {"unhide": UNH} in POSTS and UNH not in listnames(pg), (POSTS, listnames(pg)))
        pg.tap("#dock .dkarch.back"); pg.wait_for_timeout(300)
        check("back row returns to the Recent list with chips", vis(pg, "#dock .dkchips") and not vis(pg, "#dock .dkarch.back"))
        # a tap on a row still opens the full chat
        pg.tap("#dock .dkrow >> nth=0"); pg.wait_for_selector(".cw.full", timeout=10000)
        check("a plain tap on a row still opens the full-screen chat", pg.locator(".cw.full").count() == 1)
        check("no page errors (phone)", not page_errors(errs), page_errors(errs)[:3])
        ctx.close(); b.close()
        b = p.chromium.launch(); ctx = b.new_context(viewport={"width": 1300, "height": 900}); pg = ctx.new_page(); pg.on("pageerror", lambda e: errs.append(str(e)))
        pg.route("**/api/dock", dock_route); pg.route("**/api/chat*", chat_route); pg.goto(f"http://127.0.0.1:{PORT}/"); pg.wait_for_function("window.__dkReady && rows.length>6", timeout=30000)
        pg.wait_for_selector("#dock .dkpill"); pg.click("#dock .dkpill"); pg.wait_for_selector("#dock .dkrow", timeout=10000)
        check("desktop: the filter chips are the phone's too (one component), no swipe wrappers, the hover x is on the row", pg.locator("#dock .dkchip").count() >= 1 and pg.locator("#dock .dkrw").count() == 0 and pg.locator("#dock .dkxr").count() >= 1)
        check("no page errors", not page_errors(errs), page_errors(errs)[:3]); b.close()
finally:
    srv.terminate()
sys.exit(1 if _check.bad else 0)
