#!/usr/bin/env python3
"""#390 box_stuck: a pane whose input box holds text cct cannot prove is its own (mail parked) shows as a badge: a flag pill on the table row / card, and in the dock list row.
The dash reads cct's ~/.cct/box-stuck/<name>.json itself (never imports cct) with cct's own flag rule (3 refusals or 5 min)."""
import _bootstrap  # isolate the host profile/DB before importing the app
import _t
import json, os, sys, tempfile, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app
check = _t.checker("gw", width=86, cut=210)
d = tempfile.mkdtemp(); app.BOXSTUCK_DIR = d
now = time.time()
w = lambda n, rec: open(os.path.join(d, n + ".json"), "w").write(rec if isinstance(rec, str) else json.dumps(rec))
w("a", {"first": now - 10, "count": 3}); w("b", {"first": now - 400, "count": 1}); w("c", {"first": now - 10, "count": 2}); w("d", "not json"); w("e", {"first": "x", "count": "y"})
app._BS["t"] = 0.0
m = app.box_stuck_map(now)
check("flagged = 3 refusals OR 300 s old; below both is not; bad files ignored", m, {"a": 3, "b": 1})
check("the flag text", (app.box_stuck_flag(3), app.box_stuck_flag(1)), ("input box stuck: 3 messages waiting", "input box stuck: 1 message waiting"))
os.unlink(os.path.join(d, "a.json")); check("cached 2 s, then follows the files (flag ends when cct clears the record)", (app.box_stuck_map(now + 1).get("a"), app.box_stuck_map(now + 3).get("a")), (3, None))
check("a missing dir is an empty map", (setattr(app, "BOXSTUCK_DIR", d + "/nope"), setattr(app, "_BS", {"t": 0.0, "v": {}}), app.box_stuck_map(now))[2], {})
app.BOXSTUCK_DIR = d; app._BS.update(t=0.0, v={})
w("zz-agent", {"first": now - 10, "count": 5}); app._BS["t"] = 0.0
check("the dock payload carries the map", app.dock_payload().get("stuck"), {"b": 1, "zz-agent": 5})
# page: the pill (table/card flags) and the dock badge
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip browser part: no playwright"); check.finish()
import http.server, threading
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
with sync_playwright() as p:
    b = p.chromium.launch(); pg = b.new_page()
    pg.goto(f"http://127.0.0.1:{srv.server_address[1]}/")
    pg.wait_for_function("typeof flagsCell==='function'&&typeof dkRender==='function'", timeout=30000)
    html = pg.evaluate("flagsCell({flags:['input box stuck: 3 messages waiting']})")
    check("page: the flag is a HARD (red) pill with a short label and the full text as title", ("hard" in html, ">stuck<" in html, "3 messages waiting" in html), (True, True, True))
    pg.evaluate("DK.expanded=true;DK.recent=[{name:'zz-agent',last:null}];DK.stuck={'zz-agent':5};dkRender()")
    pg.wait_for_selector("#dock .dkrow .dkstuck", timeout=5000)
    check("page: the dock list row shows the badge with the count in its tip", "5 messages waiting" in pg.get_attribute("#dock .dkrow .dkstuck", "title"), True)
    pg.evaluate("DK.stuck={};dkRender()")
    check("...and it disappears when the flag ends", pg.query_selector("#dock .dkrow .dkstuck"), None)
    # the pill in a row with a long name and a time: a small badge, never over the name or the time; a dialog changes the tip (the same signal as the chat hint)
    LONG = "org-c-manager-with-a-really-long-agent-name-x"
    for label, kw in (("desktop", {"viewport": {"width": 1440, "height": 900}}), ("phone", {"viewport": {"width": 390, "height": 800}, "is_mobile": True, "has_touch": True})):
        ctx = b.new_context(**kw); q = ctx.new_page(); q.goto(f"http://127.0.0.1:{srv.server_address[1]}/"); q.wait_for_function("typeof dkRender==='function'&&window.__dkReady", timeout=30000)
        q.evaluate("DK.expanded=true;DK.recent=[{name:%r,ts:Math.floor(Date.now()/1000)-120,last:{who:'them',text:'Their wizard will not yield its add-income form',ts:Math.floor(Date.now()/1000)-120}}];DK.stuck={%r:2};dkRender()" % (LONG, LONG))
        q.wait_for_selector("#dock .dkrow .dkstuck", timeout=5000)
        m = q.evaluate("(()=>{const r=e=>e.getBoundingClientRect(),row=document.querySelector('#dock .dkrow'),s=r(row.querySelector('.dkstuck')),n=r(row.querySelector('.dkn b')),t=r(row.querySelector('.dkrt')),mid=r(row.querySelector('.dkmid'));return {fs:getComputedStyle(row.querySelector('.dkstuck')).fontSize,h:s.height,txt:row.querySelector('.dkstuck').textContent,onName:s.left<n.right-0.5,onTime:s.right>t.left+0.5,inMid:s.right<=mid.right+0.5,sameLine:Math.abs((s.top+s.bottom)/2-(n.top+n.bottom)/2)<=6}})()")
        check(f"{label}: the badge reads 'stuck', is a small pill at the badge font size (10px, <=18px high)", (m["txt"], m["fs"], m["h"] <= 18), ("stuck", "10px", True))
        check(f"{label}: it sits on the name line and never covers the name or the time", (m["onName"], m["onTime"], m["inMid"], m["sameLine"]), (False, False, True, True))
        q.evaluate("PRM.rows=[{target:%r,name:%r,kind:'question',options:[{n:1,label:'Yes'}],hash:'h'}];DK.lhtml=null;dkRender()" % (LONG, LONG))
        check(f"{label}: a dialog is open: the tooltip says the agent is asking a question", "asking you a question" in q.get_attribute("#dock .dkrow .dkstuck", "title"), True)
        q.evaluate("DK.stuck={};DK.lhtml=null;PRM.rows[0].held_sends=3;dkRender()")
        check(f"{label}: a form open and nothing sent: the row still shows a small 'question' pill, its tip counts the held messages", (q.inner_text("#dock .dkrow .dkstuck"), "3 messages waiting" in q.get_attribute("#dock .dkrow .dkstuck", "title")), ("question", True))
        ctx.close()
    b.close()
check.finish()