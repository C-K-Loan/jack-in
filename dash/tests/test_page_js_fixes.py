#!/usr/bin/env python3
"""Page JS fixes from the dashjs sweep (FABLE-SWEEP-dashjs-2026-12-24, B3-B12), each on the fixture dash in Chromium:
 B3 Input needed is fetched at once after a load      B4 a closed chat is freed         B5 a chat hidden by the filter does not poll
 B6 a live local agent has both kill and hide         B7 a failed session poll shows    B8 zero matching rows keep the chat
 B9 closing a chat stops the recording (kept, not sent)  B10 status polls give up       B11 blob URLs are released
 B12 an older state answer never overwrites a newer one"""
from _port import free_port
from _pageerr import page_errors
import _bootstrap  # noqa: F401  isolate the host profile/DB before importing the app
import base64, json, os, subprocess, sys
D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip: no playwright"); sys.exit(0)
from _voicepage import Dash, fresh, idb, rec
PORT = free_port()
srv = subprocess.Popen([sys.executable, f"{D}/fixture.py", "--port", str(PORT)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
bad = 0
def check(label, ok, extra=""):
    global bad
    bad += not ok
    print(("ok   " if ok else "FAIL ") + label, "" if ok else extra)
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")
J = "application/json"
def answer(code, body): return lambda r: r.fulfill(status=code, content_type=J, body=json.dumps(body))
ALIVE = "async u=>{try{await fetch(u);return true}catch(e){return false}}"
READY = "document.querySelectorAll('#tb tr.row').length>0 && window.__dkReady"
try:
    with sync_playwright() as p:
        br = p.chromium.launch(); ctx = br.new_context(viewport={"width": 1280, "height": 800}); pg = ctx.new_page(); errs = []; asked = []
        pg.on("pageerror", lambda e: errs.append(str(e))); pg.on("request", lambda r: asked.append(r.url))
        pg.goto(f"http://127.0.0.1:{PORT}/"); pg.wait_for_function(READY, timeout=30000)
        pg.wait_for_timeout(4000)
        check("B3: /api/prompts is asked within seconds of a load, not after 30 s", any("/api/prompts" in u for u in asked))
        both = pg.evaluate("rows.filter(r=>r.state==='live'&&!r.remote).map(r=>{const tr=document.querySelector(`#tb tr.row[data-n=\"${CSS.escape(r.name)}\"]`);return tr?[!!tr.querySelector('button.kill'),!!tr.querySelector('button.hidex')]:null}).filter(Boolean)")
        check("B6: a live local agent has the kill button and the hide ×", both and all(k and h for k, h in both), both)
        name = pg.evaluate("rows.find(r=>r.state==='live'&&!r.remote).name")
        other = pg.evaluate("n=>rows.find(r=>r.name!==n&&!n.includes(r.name)&&!r.name.includes(n)).name", name)

        cdp = ctx.new_cdp_session(pg)
        pg.evaluate("window.__refs=[]")
        for _ in range(5):
            pg.evaluate("n=>{open.add(n);render();__refs.push(new WeakRef(CH.get(n).tr))}", name); pg.wait_for_timeout(300)
            pg.evaluate("n=>{open.delete(n);render()}", name)
        pg.wait_for_timeout(1500)
        for _ in range(3): cdp.send("HeapProfiler.collectGarbage")
        alive = pg.evaluate("__refs.filter(r=>r.deref()).length")
        check("B4: closed chats are freed", alive <= 1, alive)

        pg.evaluate("n=>{open.add(n);render();window.__c=CH.get(n)}", name); pg.wait_for_timeout(1200)
        def chats(): return sum("/api/chat?" in u for u in asked)
        pg.fill("#q", other); pg.wait_for_timeout(500); n0 = chats(); pg.wait_for_timeout(3200)
        check("B5: a chat hidden by the filter stops polling", chats() == n0 and pg.evaluate("!__c.tr.isConnected&&!document.body.classList.contains('chatopen')"), chats() - n0)
        pg.fill("#q", "no-such-agent-zzz"); pg.wait_for_timeout(300)
        pg.fill("#q", ""); pg.wait_for_timeout(1800)
        check("B8: after zero matching rows the same chat is back (not a second one)", pg.evaluate("n=>CH.get(n)===__c&&__c.tr.isConnected&&document.querySelectorAll('tr.detail.chat').length===1", name))
        check("B5: ... and it polls again", chats() > n0)
        pg.fill("#q", other); pg.evaluate("n=>{open.delete(n);render()}", name)
        check("B8: a chat closed while its row is filtered out is closed", pg.evaluate("n=>!CH.has(n)", name))
        pg.fill("#q", "")

        ctx.route("**/api/sessions*", answer(500, {"error": "boom"}))
        pg.evaluate("load()")
        check("B7: a failed session poll is shown, the rows stay", "update failed" in pg.inner_text("#gen") and "boom" in pg.inner_text("#gen") and pg.locator("#tb tr.row").count() > 0, pg.inner_text("#gen"))
        ctx.unroute("**/api/sessions*"); pg.evaluate("load()")
        check("B7: ... and cleared by the next good one", pg.inner_text("#gen").startswith("updated "), pg.inner_text("#gen"))

        held = []
        pg.evaluate("clearTimeout(stT)")
        ctx.route("**/api/state*", lambda r: held.append(r))
        pg.evaluate("ETC.delete('/api/state');window.__a=loadState();ETC.delete('/api/state');window.__b=loadState();0")
        while len(held) < 2: pg.wait_for_timeout(50)   # both polls are parked (the run's timeout bounds this)
        held[1].fulfill(status=200, content_type=J, body=json.dumps({"mark": "new", "states": {}})); pg.evaluate("__b")
        held[0].fulfill(status=200, content_type=J, body=json.dumps({"mark": "old", "states": {}})); pg.evaluate("__a")
        check("B12: the older state answer that lands last is dropped", pg.evaluate("LASTJ.mark") == "new", pg.evaluate("LASTJ.mark"))
        ctx.unroute("**/api/state*")

        pg.evaluate("n=>{window.__POLLDEAD=300;open.add(n);render()}", name); pg.wait_for_timeout(800)
        ctx.route("**/api/send", answer(202, {"pending": True, "send_id": "s1"}))
        ctx.route("**/api/send-status*", answer(200, {"state": "something-new"}))
        pg.evaluate("n=>{const c=CH.get(n);c.ta.value='hello';sendChat(n)}", name)
        pg.wait_for_function("n=>CH.get(n).pend.some(p=>p.fail.includes('no status'))", arg=name, timeout=20000)
        check("B10: a send whose status never becomes usable gives up and says so", True)
        ctx.route("**/api/model", answer(200, {"ok": True, "send_id": "m1"}))
        pg.evaluate("n=>modelPick(CH.get(n),n,'some-model')", name)
        check("B10: ... a model switch too", "no status" in pg.evaluate("n=>CH.get(n).mpend.err", name))
        ctx.route("**/api/answer", answer(202, {"pending": True, "answer_id": "a1"}))
        ctx.route("**/api/answer-status*", lambda r: r.abort())
        got = pg.evaluate("inbPost({mode:'mark',ids:['x']})")
        check("B10: ... and an inbox answer", not got["ok"] and "no status" in got["error"], got)
        pg.evaluate("Object.defineProperty(document,'visibilityState',{configurable:true,get:()=>window.__vs||'visible'});window.__vs='hidden';window.__n=0;pollNap(10).then(()=>__n++);0")
        pg.wait_for_timeout(400); waited = pg.evaluate("__n")
        pg.evaluate("window.__vs='visible';document.dispatchEvent(new Event('visibilitychange'))"); pg.wait_for_timeout(100)
        check("B10: a hidden tab waits, and asks at once when it is shown", waited == 0 and pg.evaluate("__n") == 1, waited)

        ctx.route("**/api/img*", lambda r: r.fulfill(status=200, content_type="image/png", body=PNG))
        pg.evaluate("window.__BLOBMAX=1")
        u1 = pg.evaluate("mimgFetch('/x/1.png','')"); pg.evaluate("u=>{const i=new Image();i.id='keepimg';i.src=u;document.body.appendChild(i)}", u1)
        u2 = pg.evaluate("mimgFetch('/x/2.png','')"); u3 = pg.evaluate("mimgFetch('/x/3.png','')"); u1b = pg.evaluate("mimgFetch('/x/1.png','')")
        check("B11: image URLs over the cap are released, one on screen is kept", pg.evaluate(ALIVE, u1) and u1b == u1 and not pg.evaluate(ALIVE, u2) and pg.evaluate(ALIVE, u3))
        ctx.route("**/api/voice-note*", lambda r: r.fulfill(status=200, content_type="audio/wav", body=PNG))
        for clip in ("c1", "c2", "c3"):   # the one before is still the player source, so c1 goes at c3
            pg.evaluate("c=>{Object.assign(VN,{clip:c,part:0,n:1});return vnLoad()}", clip)
            if clip == "c1": v1 = pg.evaluate("VN.a.src")
        check("B11: ... voice note URLs too", not pg.evaluate(ALIVE, v1))
        urls = pg.evaluate("n=>{const c=CH.get(n),mk=()=>URL.createObjectURL(new Blob(['x']));const a=mk(),b=mk(),t=mk();c.atts=[{path:'/a',url:a}];c.pend=[{id:1,done:false,text:'',atts:[{path:'/b',url:b}]}];const i=document.createElement('img');i.src=t;c.thumbs.appendChild(i);open.delete(n);render();return[a,b,t]}", name)
        check("B11: closing a chat releases its attachment previews", not any(pg.evaluate(ALIVE, u) for u in urls))
        check("no page errors", not page_errors(errs), errs)
        ctx.close()

        DS = Dash(); ctx = br.new_context(viewport={"width": 1280, "height": 800}); errs = []
        pg = DS.page(ctx, errs)
        fresh(pg, PORT); rec(pg, 2)
        pg.evaluate("window.__L=MIC.live"); pg.click(".cw.full .cwh button[aria-label=close]")
        pg.wait_for_function("__L.fin", timeout=30000)
        pg.wait_for_timeout(800)
        check("B9: closing the chat ends the recording, nothing is sent", pg.evaluate("!MIC.live&&!MIC.rec&&!MIC.busy&&!window.onbeforeunload") and not DS.VS and not DS.SENT, (DS.VS, DS.SENT))
        check("B9: ... the recording is kept", idb(pg)["clips"] == 1, idb(pg))
        pg.evaluate("openFullChat('alpha-dev-1')")
        pg.wait_for_selector(".cw.full .cwretry", state="attached", timeout=20000)
        check("B9: ... and offered when the chat is opened again", "was not sent" in pg.inner_text(".cw.full .cwres"))
        check("B9: no page errors", not page_errors(errs), errs)

        # voice CALL: nothing is sent without a press, whatever happens to the chat or the call while the words are transcribed
        heard = lambda r: r.fulfill(status=200, content_type=J, body=json.dumps({"ok": True, "text": "SPOKEN WORDS"}))
        X = ".cw.full .cwh button[aria-label=close]"; TA = ".cw.full .cwin textarea"; N = "alpha-dev-1"
        def call_turn():
            del held[:]; DS.SENT.clear(); fresh(pg, PORT)
            pg.evaluate("callToggle('alpha-dev-1')"); pg.evaluate("callTalkDown('alpha-dev-1')"); pg.wait_for_function("MIC.rec&&MIC.rec.state==='recording'")
            pg.evaluate("micStop()")
            while not held: pg.wait_for_timeout(50)
        def draft(): return pg.evaluate("(drGet('alpha-dev-1')||{}).t||''")
        def box(): return pg.input_value(TA)
        pg.unroute("**/api/transcribe"); pg.route("**/api/transcribe", lambda r: held.append(r))
        call_turn(); pg.click(X); pg.evaluate("openFullChat('alpha-dev-1')"); pg.fill(TA, "half written, do not send")
        heard(held[0]); pg.wait_for_function("document.querySelector('.cw.full .cwin textarea').value.includes('SPOKEN')"); pg.wait_for_timeout(4000)
        check("B9 call: closed while transcribing, reopened, a new draft typed: nothing is sent, both texts stay in the box", not DS.SENT and "half written, do not send" in box() and "SPOKEN WORDS" in box(), (DS.SENT, box()))
        call_turn(); pg.click(X); heard(held[0]); pg.wait_for_function("(drGet('alpha-dev-1')||{}).t"); pg.wait_for_timeout(4000)
        check("B9 call: closed while transcribing and left closed: the words are saved as the draft", not DS.SENT and "SPOKEN WORDS" in draft(), (DS.SENT, draft()))
        call_turn(); pg.evaluate("callEnd('alpha-dev-1','call ended')"); heard(held[0]); pg.wait_for_function("document.querySelector('.cw.full .cwin textarea').value.includes('SPOKEN')"); pg.wait_for_timeout(1000)
        check("B9 call: ended while transcribing, chat open: the words go to the box, not out", not DS.SENT and "press send" in pg.inner_text(".cw.full .cwres"), DS.SENT)
        pg.unroute("**/api/transcribe"); pg.route("**/api/transcribe", lambda r: (held.append(r), heard(r)))
        call_turn(); pg.wait_for_function("CALL.state==='confirm'"); pg.click(X); pg.wait_for_timeout(4000)
        check("B9 call: closed in the 3 s window: not sent, saved as the draft", not DS.SENT and "SPOKEN WORDS" in draft(), (DS.SENT, draft()))
        for how, act in (("end call pressed", lambda: pg.click(".cw.full .cwend")), ("call moved to another agent", lambda: pg.evaluate("callToggle('someone-else')"))):
            call_turn(); pg.wait_for_function("CALL.state==='confirm'"); act(); pg.wait_for_timeout(4000)
            check(f"B9 call: {how} in the 3 s window: not sent, the words stay in the box", not DS.SENT and "SPOKEN WORDS" in box() and "SPOKEN WORDS" in draft() and "press send" in pg.inner_text(".cw.full .cwres"), (DS.SENT, box()))
        check("B9 call: no page errors", not page_errors(errs), errs)
        br.close()
finally:
    srv.terminate()
print("\nall passed" if not bad else f"\n{bad} FAILED"); sys.exit(1 if bad else 0)
