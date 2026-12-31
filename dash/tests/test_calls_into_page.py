#!/usr/bin/env python3
"""The page's side of a call into a session on another computer (plugins/calls/dash.py state + dash/index.html): the Call button per listed session, the
fixed texts for a refused or lost call, the screen kept awake. Fakes only: a shell stand-in for the media helper, in the browser a stand-in microphone,
RTCPeerConnection and wake lock. Made-up names; no network, no ssh, no audio device."""
import _bootstrap  # noqa: F401  # isolate the host profile/DB before importing the app
import http.client, http.server, json, os, sys, tempfile, threading, time

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
sys.path.insert(1, os.path.dirname(HERE))
WORK = tempfile.mkdtemp(prefix="into-page-")


def put(name, text):
    with open(os.path.join(WORK, name), "w") as f:
        f.write(text)


HELPER = os.path.join(WORK, "helper.sh")
put("helper.sh", f'''#!/bin/sh
read x
cat "{WORK}/answer"
while read y; do case "$y" in *'"offer"'*) n=$(echo "$y" | sed 's/.*"n": \\([0-9]*\\).*/\\1/'); echo "{{\\"ok\\": true, \\"type\\": \\"answer\\", \\"sdp\\": \\"v=0 again\\", \\"n\\": $n}}";; *) break;; esac; done
cat "{WORK}/end"
''')
os.chmod(HELPER, 0o700)


def far_says(answer=None, end='{"end": "hung up"}'):
    """The helper's two lines: its answer to the offer, and its last one."""
    put("answer", json.dumps(answer or {"ok": True, "type": "answer", "sdp": "v=0 answer", "app": "pressed", "limit_s": 3600}) + "\n")
    put("end", end + "\n")


far_says()
PROFILE = os.path.join(WORK, "profile")
LISTED = "CCT_PLUGIN_CALLS_INTO=desk-session=deskbox:/nowhere/audio.sock,call-master=deskbox:/nowhere/two.sock\n"
put("profile", LISTED)
os.makedirs(os.environ["CCT_DIR"], exist_ok=True)
os.environ.update(CCT_PLUGINS="calls", CCT_PLUGIN_CALLS_PYTHON=HELPER, CCT_PROFILE=PROFILE)

import app
import _t

check = _t.checker("gw", width=100, cut=300)
C = app.PLUGINS.modules["calls"]
app.ts_self = lambda: {"ip4": "100.64.0.2"}
C.HOST_SOCK, C.toolsock.SOCK, C.toolsock.OFF = os.path.join(WORK, "audio.sock"), os.path.join(WORK, "tools.sock"), os.path.join(WORK, "off")
C.oldhost.HELD, C.HOST_LIVE = os.path.join(WORK, "held"), os.path.join(WORK, "no-call-live")
now = int(time.time())
app.CACHE["data"] = {"generated": now, "map_dir": "x", "counts": {}, "rows": []}
app.CACHE["t"] = time.time() + 10**9
app.tmux_sessions = lambda: {}

srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
BASE = f"http://127.0.0.1:{srv.server_address[1]}"


def state():
    c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=60)
    c.request("GET", "/api/calls/state")
    out = json.loads(c.getresponse().read())
    c.close()
    return out


# ---- what the page is told: names, never where they are; the call agent keeps its own button
got = state()
check("the state names the sessions, and nothing of where they are", (got["into"], "deskbox" in json.dumps(got), "nowhere" in json.dumps(got)), (["desk-session"], False, False))
put("profile", "CCT_PLUGIN_CALLS_INTO=desk-session\n")
check("a list that is not usable is told apart from none", ("into" in state(), state()["into_bad"]), (False, True))
put("profile", "")
check("no key: the state is as before", ("into" in state(), "into_bad" in state()), (False, False))
put("profile", LISTED)

# ---- which fixed text a reason of the far side gets
check("each reason has its word", [C._case(w) for w in (
    C.into.AWAY, C.into.SILENT, f"{C.into.LOST}; {C.into.MAYBE}", "calls into this computer are switched off (/x)", "another call is on",
    "the Claude app is not running, or more than once", "the Claude app was not started with the call's devices", "the Claude app is using the microphone",
    "the last call may still be on in the Claude app: end it there", "the press helper is not installed", "somebody is using the computer",
    "the screen is locked", "another session is open in the app", "something new")],
    ["down", "down", "lost", "off", "busy", "notready", "notready", "notready", "open", "button", "desk", "locked", "session", "failed"])

# ---- the page
FAKE = """(()=>{window.__pcs=[];window.__wakes=[];window.__played=[];window.__tones=0;
  window.Audio=class{constructor(src){this.src=src||''}play(){if(this.src){window.__played.push(this.src);window.__clip=this;if(!window.__hang)setTimeout(()=>this.onended&&this.onended(),0)}return Promise.resolve()}};
  window.AudioContext=class{createOscillator(){return{connect(){},start(){window.__tones++},stop(){}}}createGain(){return{gain:{},connect(){}}}get destination(){return{}}};
  const md={getUserMedia:async()=>{const t={enabled:true,stop(){}};window.__mic=t;return{getTracks:()=>[t],getAudioTracks:()=>[t]}}};
  Object.defineProperty(navigator,'mediaDevices',{value:md,configurable:true});
  Object.defineProperty(navigator,'wakeLock',{configurable:true,value:{request:async()=>{const w=new EventTarget();w.released=false;
    w.release=async()=>{w.released=true;w.dispatchEvent(new Event('release'))};window.__wakes.push(w);return w}}});
  window.RTCPeerConnection=class extends EventTarget{constructor(){super();this.iceGatheringState='complete';this.connectionState='new';window.__pcs.push(this)}
    addTrack(){}async createOffer(){return{type:'offer',sdp:'v=0\\r\\nm=audio 9 UDP/TLS/RTP/SAVPF 111\\r\\n'}}async setLocalDescription(d){this.localDescription=d}
    async setRemoteDescription(){this.connectionState=window.__slow?'connecting':'connected';this.onconnectionstatechange()}close(){}}
})()"""

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # no browser on this host: the checks above still count
    srv.shutdown()
    print(f"{check.bad} FAILED" if check.bad else "all passed (skip: playwright not installed, page part not run)")
    sys.exit(1 if check.bad else 0)

MAYBE = "The app's call may still be on there."
COVER = "(()=>{const c=document.querySelector('#pccover');return[c.querySelector('.pcvst').textContent,c.querySelector('.pcvn').textContent]})()"
with sync_playwright() as p:
    br = p.chromium.launch()
    pg = br.new_page(viewport={"width": 390, "height": 844}, has_touch=True, is_mobile=True)
    errs = []
    pg.on("pageerror", lambda e: errs.append(str(e)))
    pg.add_init_script(FAKE)
    put("profile", "CCT_PLUGIN_CALLS_INTO=desk-session\n")
    pg.goto(BASE + "/")
    pg.wait_for_selector("#dock .dkcalls .bad", timeout=30000)
    check("a list that is not usable is said on the page", pg.inner_text("#dock .dkcalls"), "The list of sessions in the profile is not usable.")
    put("profile", LISTED)
    pg.evaluate("pcWatch()")
    btn = pg.locator("#dock .dkcalls button")
    btn.wait_for(timeout=30000)
    check("phone: one button per listed session", (btn.count(), btn.inner_text().strip(), btn.is_visible()), (1, "Call desk-session", True))

    def said(text):
        pg.wait_for_function("t=>{const b=document.querySelector('#pcbar');return b&&!b.hidden&&b.querySelector('.pcst').textContent.includes(t)}", arg=text, timeout=20000)

    def bar():
        return pg.evaluate("(()=>{const b=document.querySelector('#pcbar');return[b.querySelector('.pcst').textContent,b.querySelector('.pcnote').textContent]})()")

    def up():
        pg.wait_for_function("()=>{const c=document.querySelector('#pccover');return c&&!c.hidden&&c.querySelector('.pcvst').textContent.startsWith('In a call')}", timeout=20000)

    def free():
        c = C.current()
        if c:
            c.closed.wait(30)
        return C.current()

    def close():
        pg.click("#pcbar .pchang")
        pg.wait_for_function("()=>document.querySelector('#pcbar').hidden", timeout=20000)

    def maybe():
        return pg.evaluate("(()=>{const m=document.querySelector('#pcmaybe');return!!m&&!m.hidden})()")

    def seen():
        pg.click("#pcmaybe button")

    pg.evaluate("PCALL.pingMs=100")
    btn.click()
    up()
    box = pg.locator("#pccover button").bounding_box()
    check("a big hang up, inside the phone's width", (box["height"] >= 60, box["width"] > 250, box["x"] >= 0, box["x"] + box["width"] <= 390), (True, True, True, True))
    check("the cover takes the whole page", pg.evaluate("[[5,5],[385,5],[5,839],[195,100]].every(([x,y])=>document.elementFromPoint(x,y).closest('#pccover'))&&document.querySelector('#dock').inert"), True)
    check("the session is called, and the honest line about a locked phone stands", (C.current().into, pg.evaluate(COVER)[1]), ("desk-session", "Keep the screen on: a locked phone may lose the microphone."))
    check("the screen is kept awake", pg.evaluate("__wakes.length"), 1)
    pg.evaluate("__wakes[0].release()")  # what the browser does when the page is hidden
    check("... lost: said", pg.evaluate(COVER)[1].startswith("This screen may switch itself off."), True)
    pg.evaluate("document.dispatchEvent(new Event('visibilitychange',{bubbles:true}))")
    pg.wait_for_function("()=>__wakes.length===2&&PCALL.wake", timeout=20000)
    pg.evaluate("""()=>{PCALL.wake.release();window.__held=[];const real=navigator.wakeLock.request;
      navigator.wakeLock.request=()=>new Promise(go=>window.__held.push(()=>go(real())))}""")
    pg.evaluate("()=>{pcWake();pcWake()}")  # the start and the page shown again, while the first answer is open
    pg.wait_for_function("()=>__held.length===2", timeout=20000)
    pg.evaluate("__held.forEach(f=>f())")
    pg.wait_for_function("()=>PCALL.wake&&__wakes.filter(w=>!w.released).length===1", timeout=20000)
    check("two requests at once: one lock is held, the other one is let go", pg.evaluate("PCALL.wake.released"), False)
    pg.click("#pccover button")  # a touch of cloth is shorter than the hold
    check("a short touch does not hang up", (pg.evaluate("PCALL.on"), C.current() is not None), (True, True))
    pg.click("#pccover button", delay=1300)
    pg.wait_for_function("()=>document.querySelector('#pccover').hidden", timeout=20000)
    check("held for a second: ended, the screen may sleep again, the page works", (free(), pg.evaluate("[__wakes.every(w=>w.released),document.querySelector('#dock').inert]"), maybe()), (None, [True, False], False))

    def end():
        pg.focus("#pccover button")
        pg.keyboard.down("Enter")
        pg.wait_for_function("()=>!PCALL.on", timeout=20000)
        pg.keyboard.up("Enter")

    for what, answer, title, more, may in (
            ("the computer is down", {"ok": False, "error": C.into.AWAY}, "The computer is not answering.", "Nothing was started.", False),
            ("refused there", {"ok": False, "error": "another call is on"}, "Another call is on.", "another call is on", False),
            ("not pressed", {"ok": True, "type": "answer", "sdp": "v=0", "app": "refused"}, "The call button was not found.", "", False),
            ("gone during the start", {"ok": False, "error": f"{C.into.LOST}; {C.into.MAYBE}"}, "The computer stopped answering. The call is over.", "", True)):
        far_says(answer, end=json.dumps({"end": C.into.LOST, "app_error": C.into.MAYBE}) if may else '{"end": "hung up"}')  # the helper's last word, as the real one says it
        btn.click()
        said(title)
        check(f"{what}: the fixed words, the far side's reason small", (bar()[0], more in bar()[1], maybe(), free()), (title, True, may, None))
        close()
    check("may still be on: stays after the bar is closed, and after a reload", (maybe(), pg.reload() and None, pg.wait_for_selector("#pcmaybe", timeout=30000).is_visible()), (True, None, True))
    check("... in its own words", MAYBE in pg.inner_text("#pcmaybe"), True)
    seen()
    check("a press takes it away", maybe(), False)
    btn = pg.locator("#dock .dkcalls button")
    btn.wait_for(timeout=30000)
    pg.evaluate("PCALL.pingMs=100")
    put("off", "")
    pg.evaluate("pcWatch()")
    pg.wait_for_function("()=>document.querySelector('#dock .dkcalls button').classList.contains('pcno')", timeout=20000)
    check("switched off: the button stays, grey", btn.inner_text().strip(), "Calls off desk-session")
    os.unlink(C.toolsock.OFF)
    pg.evaluate("pcWatch()")

    # in a call: the far side goes away, the far side holds it, the end is not confirmed, the phone loses the network
    far_says(end=json.dumps({"end": C.into.LOST, "app_error": C.into.MAYBE}))
    btn.click()
    up()
    C.current().hangup()
    said("The computer stopped answering.")
    check("lost in a call: said on the next ping, with the maybe", maybe(), True)
    seen()
    close()
    far_says()
    btn.click()
    up()
    C.current().hold("the sound system stopped or changed")
    said("The call was stopped at the computer.")
    check("held: the reason is the small line, the screen may sleep", ("sound system" in bar()[1], pg.evaluate("__wakes.every(w=>w.released)"), free()), (True, True, None))
    close()
    far_says(end=json.dumps({"end": "hung up", "app_error": "cct-call-press: not pressed"}))
    btn.click()
    up()
    end()
    pg.wait_for_selector("#pcmaybe", state="visible", timeout=20000)
    check("hang up with the end not confirmed: the notice, and no word that reads as ended", pg.locator("#pcbar").is_visible(), False)
    seen()
    free()
    far_says()
    btn.click()
    up()
    pg.evaluate("PCALL.leaseMs=300")
    pg.route("**/api/calls/ping", lambda route: route.abort())
    said("Connection lost.")
    check("no ping for the lease: said, and the maybe", maybe(), True)
    pg.unroute("**/api/calls/ping")
    free()
    seen()
    close()
    pg.evaluate("PCALL.leaseMs=20000")

    # what the page cannot know: a ping that hangs, a hang-up or an offer whose answer never comes, a dash that forgot the call, a hang-up during the start
    far_says()
    btn.click()
    up()
    held = []
    pg.route("**/api/calls/ping", lambda route: held.append(route))
    pg.evaluate("PCALL.leaseMs=600")
    said("Connection lost.")
    check("a ping that never answers ends the call too", maybe(), True)
    pg.unroute("**/api/calls/ping")
    free()
    seen()
    close()
    btn.click()
    up()
    pg.route("**/api/calls/hangup", lambda route: route.abort())
    end()
    pg.wait_for_selector("#pcmaybe", state="visible", timeout=20000)
    check("a hang-up that does not arrive", pg.evaluate("PCALL.on"), False)
    pg.unroute("**/api/calls/hangup")
    seen()
    C.current().hangup()
    free()
    pg.route("**/api/calls/offer", lambda route: route.abort())
    btn.click()
    said("call failed")
    check("an offer whose answer never comes", maybe(), True)
    pg.unroute("**/api/calls/offer")
    seen()
    close()
    btn.click()
    up()
    pg.route("**/api/calls/ping", lambda route: route.fulfill(status=404, json={"ok": False, "error": "no such call"}))
    said("The call did not start.")
    check("a dash that no longer knows the call", (maybe(), pg.evaluate("PCALL.on")), (True, False))
    pg.unroute("**/api/calls/ping")
    free()
    seen()
    close()
    far_says(end=json.dumps({"end": "hung up", "app_error": "not pressed"}))
    held = []
    pg.route("**/api/calls/offer", lambda route: held.append(route))
    btn.click()
    for _ in range(400):
        if held:
            break
        pg.wait_for_timeout(50)
    reply = held[0].fetch()
    end()
    held[0].fulfill(response=reply)
    pg.wait_for_selector("#pcmaybe", state="visible", timeout=20000)
    check("hung up during the start: what that hang-up says is kept", free(), None)
    pg.unroute("**/api/calls/offer")
    seen()
    far_says()
    desk = br.new_page(viewport={"width": 1300, "height": 900})
    desk.on("pageerror", lambda e: errs.append(str(e)))
    desk.goto(BASE + "/")
    desk.wait_for_selector("#intocalls button", timeout=30000)
    check("desktop: the button is in the header, once", (desk.locator("#intocalls button").is_visible(), desk.locator("button[data-into]").count()), (True, 1))
    desk.close()
    bare = br.new_page(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True)
    bare.on("pageerror", lambda e: errs.append(str(e)))
    bare.goto(BASE + "/")
    bare.wait_for_selector("#dock .dkcalls button", timeout=30000)
    bare.evaluate("(()=>{DASH_ROUTES.splice(0);$('homecall').textContent='';PCALL.targets=[];PCALL.bad=false;pcFill(document.querySelector('#dock .dkcalls'))})()")
    check("no sessions and no home button: nothing is drawn", (bare.locator("button[data-into]").count() <= 1, errs), (True, []))
    bare.close()

    # ---- a connection that is lost is taken up again: the same call
    pg.goto(BASE + "/")
    btn = pg.locator("#dock .dkcalls button")
    btn.wait_for(timeout=30000)
    pg.evaluate("PCALL.againMs=200;PCALL.pingMs=100;__played.length=0")
    pg.wait_for_function("()=>PCALL.clips&&PCALL.clips.net", timeout=20000)
    far_says()
    btn.click()
    up()
    first = pg.evaluate("[PCALL.id,PCALL.key,JSON.parse(sessionStorage.getItem('pcre')).rejoin]")
    check("the key of the call is kept for this tab", first[1], first[2])
    lose = "(s)=>{const p=__pcs[__pcs.length-1];p.connectionState=s;p.onconnectionstatechange()}"

    def taken(n):
        pg.wait_for_function("n=>!PCALL.re&&PCALL.n===n", arg=n, timeout=20000)

    C.REJOIN_GAP_S = 0
    pg.evaluate(lose, "failed")
    taken(2)
    check("lost: taken up again, the same call, a new key, a tone", (pg.evaluate("[PCALL.id,PCALL.key===__first,__tones>0]".replace("__first", json.dumps(first[1]))), C.current().n), ([first[0], False, True], 2))
    pg.evaluate("PCALL.againMs=2000")
    pg.evaluate(lose, "disconnected")
    pg.evaluate("__pcs[__pcs.length-1].connectionState='connected'")
    pg.wait_for_timeout(2500)
    check("a gap that closes by itself starts nothing", pg.evaluate("PCALL.n"), 2)
    pg.evaluate("PCALL.againMs=200")
    pg.evaluate(lose, "disconnected")
    taken(3)
    real = C.current().reoffer
    C.current().reoffer = lambda _offer: {"ok": False, "error": "no luck"}
    pg.evaluate("__tones=0")
    pg.evaluate(lose, "closed")
    pg.wait_for_function("()=>__tones>=2", timeout=20000)
    check("it does not work: said on the cover, tried again with a tone each time", pg.evaluate(COVER)[0], "reconnecting...")
    C.current().reoffer = real
    taken(4)
    # the answer comes, the sound does not: still reconnecting, and tried again
    pg.evaluate("window.__slow=true;PCALL.connectMs=600")
    pg.evaluate(lose, "failed")
    pg.wait_for_function("()=>PCALL.n>=5&&!PCALL.trying", timeout=20000)
    check("an answer alone is no connection: the cover says reconnecting", pg.evaluate(COVER)[0], "reconnecting...")
    pg.wait_for_function("()=>PCALL.n>=6", timeout=20000)
    pg.evaluate("window.__slow=false")
    pg.wait_for_function("()=>!PCALL.re", timeout=20000)
    # a request that hangs: given up, and the next try goes out
    hung = []
    pg.route("**/api/calls/offer", lambda r: r.continue_() if hung else hung.append(r))
    pg.evaluate("PCALL.tryMs=400;PCALL.connectMs=10000")
    pg.evaluate(lose, "failed")
    pg.wait_for_function("()=>!PCALL.re&&!PCALL.trying", timeout=20000)
    check("a hanging request does not stop the tries", len(hung), 1)
    pg.unroute("**/api/calls/offer")
    pg.evaluate("PCALL.tryMs=8000")
    # a tab that died without a word: the next press takes the same call up
    pg.evaluate("PCALL.on=false;PCALL.gen++;clearInterval(PCALL.timer);clearInterval(PCALL.ping);pcCover()")
    pg.evaluate("t=>{pcStart(t)}", "desk-session")
    up()
    check("the kept key takes the running call up: no second one", (pg.evaluate("PCALL.id"), C.current().n > 5), (first[0], True))
    C.current().n = 99  # another connection has taken it since
    said("This call moved to another connection.")
    check("moved: this page stops, the call goes on", (pg.evaluate("[PCALL.on,sessionStorage.getItem('pcre')]"), C.current() is not None), ([False, None], True))
    C.current().hangup("hung up")
    close()
    pg.evaluate("sessionStorage.setItem('pcre',JSON.stringify({target:'desk-session',call_id:'0000000000000000',rejoin:'gone'}))")
    btn.click()
    up()
    check("a key of a call that is over: a new call", (C.current().id != first[0], pg.evaluate("PCALL.n")), (True, 1))
    pg.evaluate("__played.length=0")
    C.current().hangup("the page went away")
    said("The call is over.")
    check("ended for a reason without its own word: said so, with the reason, and spoken", ("the page went away" in bar()[1], pg.evaluate("__played[0]===PCALL.clips.ended")), (True, True))
    close()
    far_says(end=json.dumps({"end": "hung up", "app_error": "cct-call-press: not pressed"}))
    pg.evaluate("__played.length=0")
    btn.click()
    up()
    end()
    pg.wait_for_function("()=>__played.includes(PCALL.clips.maybe)", timeout=20000)
    seen()
    free()
    # a text that never ends by itself leaves no microphone off
    pg.evaluate("window.__hang=true;PCALL.clipMs=600;pcClip('net')")
    pg.wait_for_function("()=>__clip.onpause&&PCALL.clip", timeout=20000)
    pg.evaluate("__clip.onpause()")
    pg.wait_for_function("()=>!PCALL.clip", timeout=20000)
    pg.evaluate("pcClip('net')")
    pg.wait_for_function("()=>PCALL.clip", timeout=20000)
    pg.wait_for_function("()=>!PCALL.clip", timeout=20000)
    far_says()
    pg.evaluate("PCALL.clipMs=4000;pcClip('maybe')")
    btn.click()
    up()
    check("a call started while a text plays: the microphone is off", pg.evaluate("__mic.enabled"), False)
    pg.wait_for_function("()=>__mic.enabled&&!PCALL.clip", timeout=20000)
    pg.evaluate("window.__hang=false")
    end()
    check("no page error", errs, [])
    br.close()

srv.shutdown()
print("all passed" if not check.bad else f"{check.bad} FAILED")
sys.exit(1 if check.bad else 0)
