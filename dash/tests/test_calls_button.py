#!/usr/bin/env python3
"""CALLS S3: the call button in the chat header and the owner check on the call routes (plugins/calls/dash.py).
Fakes only: a shell stand-in for the media helper, and in the browser a stand-in microphone and RTCPeerConnection.
The real app is never touched."""
import _bootstrap  # noqa: F401  # isolate the host profile/DB before importing the app
import _oldnames  # noqa: F401  # a made-up former name of the call agent
import http.client, http.server, json, os, socket, sys, tempfile, threading, time

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
sys.path.insert(1, os.path.dirname(HERE))
WORK = tempfile.mkdtemp(prefix="calls-button-")


def script(name, body):
    p = os.path.join(WORK, name)
    with open(p, "w") as f:
        f.write("#!/bin/sh\n" + body)
    os.chmod(p, 0o700)
    return p


HELPER = script("helper.sh", f'read x\necho "{{\\"ok\\": true, \\"type\\": \\"answer\\", \\"sdp\\": \\"v=0 answer\\"$(cat "{WORK}/start")}}"\nread y\ncat "{WORK}/end"\n')


def app_says(start=', "app": "pressed"', end='{"end": "hung up"}'):
    """What the audio service reports through the helper: more keys of its answer, and its last line."""
    for name, text in (("start", start), ("end", end + "\n")):
        with open(os.path.join(WORK, name), "w") as f:
            f.write(text)


app_says()
# `cct calls adopt`, which the dash runs on a press from its page: a stand-in that records how it was asked
ADOPT = os.path.join(WORK, "adopt.log")
CCT = script("cct", f'echo "$* tmux=$TMUX proof=$(cat | wc -c)" >> "{ADOPT}"\ncat "{WORK}/adopt.out" 2>/dev/null\ncat "{WORK}/adopt.err" >&2 2>/dev/null\nexit $(cat "{WORK}/adopt.rc" 2>/dev/null || echo 0)\n')


def adopt_says(rc=0, err="", out=""):
    for name, text in (("adopt.rc", str(rc)), ("adopt.err", err), ("adopt.out", out)):
        with open(os.path.join(WORK, name), "w") as f:
            f.write(text)


def asked():
    if not os.path.exists(ADOPT):
        return []
    with open(ADOPT) as f:
        return f.read().splitlines()


os.makedirs(os.environ["CCT_DIR"], exist_ok=True)
os.environ.update(CCT_PLUGINS="calls", CCT_PLUGIN_CALLS_PYTHON=HELPER)

import app
import _t

check = _t.checker("gw", width=100, cut=300)
C = app.PLUGINS.modules["calls"]
app.ts_self = lambda: {"ip4": "100.64.0.2"}
T = C.toolsock
C.CCT = CCT
C.HOST_SOCK, T.SOCK, T.OFF = os.path.join(WORK, "audio.sock"), os.path.join(WORK, "tools.sock"), os.path.join(WORK, "off")  # never the real places: a call may be up there
C.oldhost.HELD = os.path.join(WORK, "held")  # nor what an old audio service of this computer holds
C.HOST_LIVE = os.path.join(WORK, "no-call-live")
app.tailnet_owner_ok = lambda ip: ip == "100.64.0.7"  # the one owner device of this test
OFFER = {"type": "offer", "sdp": "v=0\r\nm=audio 9 UDP/TLS/RTP/SAVPF 111\r\n", "target": "call-master"}

now = int(time.time())
row = {"engine": "claude", "cwd": "/tmp", "mapping_uuid": "", "fleet": "t", "state": "live", "flags": [], "loc": "linux/user", "ram_mb": 10,
       "procs": 1, "junk": False, "msg_ts": now, "tx_bytes": 1, "tx_mtime": now, "age_ts": now, "age_src": "message", "age_txt": "", "model": "m", "live_uuid": "unknown"}
NAMES = ("call-master", "benchbot")
# the call master as it is after its first press: a pane-less identity, no pane, no transcript
PANELESS = {"state": "dormant", "paneless": True, "live_uuid": "", "msg_ts": None, "tx_bytes": 0, "ram_mb": 0, "procs": 0, "flags": ["pane-less (kind=call)"]}
app.CACHE["data"] = {"generated": now, "map_dir": "x", "counts": {}, "rows": [{**row, "name": n, **(PANELESS if n == "call-master" else {})} for n in NAMES]}
app.CACHE["t"] = time.time() + 10**9
app.tmux_sessions = lambda: {"benchbot": 1}
app._capture = lambda n: "screen"
app.live_tail = lambda n, e: None
app.known_rows = lambda: {n: {"name": n, "engine": "claude", "mapping_uuid": "u-" + n} for n in NAMES}

srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
BASE = f"http://127.0.0.1:{srv.server_address[1]}"


def post(path, body, **headers):
    c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=60)
    c.request("POST", "/api/calls/" + path, body=json.dumps(body),
              headers={"Origin": BASE, "Content-Type": "application/json", "X-Dash": app.DASH_TOKEN, **headers})
    r = c.getresponse()
    out = r.status, json.loads(r.read())
    c.close()
    return out


# ---- only the owner: a proxy peer that is not the owner's is refused even though the dash's peer check only logs it by default
for path, body in (("offer", OFFER), ("ping", {}), ("hangup", {})):
    st, err = post(path, body, **{"X-Cct-Peer": "100.64.0.9"})
    check(f"not the owner: {path} refused", (st, "owner only" in err["error"]), (403, True))
check("a peer header that is no address: refused", post("offer", OFFER, **{"X-Cct-Peer": "nonsense"})[0], 403)
check("nothing started for them", C.current(), None)


def state(**headers):
    c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=60)
    c.request("GET", "/api/calls/state", headers=headers)
    r = c.getresponse()
    out = r.status, json.loads(r.read())
    c.close()
    return out


check("not the owner: the call state is not told either", state(**{"X-Cct-Peer": "100.64.0.9"})[0], 403)
check("the owner reads the state", state(**{"X-Cct-Peer": "100.64.0.7"}), (200, {"enabled": True, "active": False, "call_id": None, "age_s": None, "outside": False, "off": False}))


class Remote:
    headers = {"X-Cct-Peer": "100.64.0.9"}
    client_address = ("100.64.0.7", 1)


check("the header is read from the local proxy only (elsewhere the dash's guard judges the socket)", C._not_owner(app, Remote()), None)
st, ans = post("offer", OFFER, **{"X-Cct-Peer": "100.64.0.7"})
check("the owner's device may call", (st, ans["ok"]), (200, True))
check("and hang up", post("hangup", {"call_id": ans["call_id"]}), (200, {"ok": True, "was_active": True}))

# ---- the press registers the pane-less identity: only a press from the dashboard's own page asks
PAGE = {"User-Agent": "Mozilla/5.0 test"}
check("a script's offer (no browser headers) registers nothing", asked(), [])


def call(**headers):
    st, ans = post("offer", OFFER, **headers)
    if ans.get("call_id"):
        post("hangup", {"call_id": ans["call_id"]})
    return st, ans


st, ans = call(**PAGE)
check("the page's press asks cct, with the dash's one-time proof on stdin and no tmux", (st, len(asked()), asked()[0].startswith("calls adopt --dash-proof tmux= proof="),
      int(asked()[0].rsplit("=", 1)[1]) > 20, "tools_error" in ans and "adopt" in ans["tools_error"]), (200, 1, True, True, False))
adopt_says(out="cct register: pane-less\ncct calls: registered in fleet web\n")
st, up_ = post("offer", OFFER, **PAGE)
before = len(asked())
check("a press while a call is up is refused before anything is registered", (post("offer", OFFER, **PAGE)[0], len(asked())), (409, before))
post("hangup", {"call_id": up_["call_id"]})
check("the press that registered: the bar gets the fleet", call(**PAGE)[1]["tools_error"], "registered in fleet web")
adopt_says(10, "a warning\ncct calls: call-master is running: stop the stand-in first\n")
st, ans = call(**PAGE)
check("refused: the call starts and the bar gets cct's last line", (st, ans["ok"], ans["tools_error"]), (200, True, "cct calls: call-master is running: stop the stand-in first"))
adopt_says(3)
check("no words from cct: the exit code", call(**PAGE)[1]["tools_error"], "the fleet tools are not set up: cct calls adopt exited 3")
C.CCT = os.path.join(WORK, "no-such-cct")
check("cct cannot run: the call still starts", call(**PAGE)[1]["tools_error"], "the fleet tools are not set up: FileNotFoundError")
C.CCT = CCT
adopt_says()
proof, app._dash_proof = app._dash_proof, lambda: ""
call(**PAGE)
check("no proof to give: cct is asked without it, and its own gate decides", asked()[-1].startswith("calls adopt tmux="), True)
app._dash_proof = proof


# ---- the page
FAKE = """(()=>{window.__tracks=[];window.__pcs=[];
  const md={getUserMedia:async c=>{window.__gum=c;if(window.__gumFail)throw new Error('no microphone');if(window.__gumHold)await window.__gumHold;
    const t={enabled:true,stopped:false,stop(){this.stopped=true}};window.__tracks.push(t);return{getTracks:()=>[t],getAudioTracks:()=>[t]}}};
  Object.defineProperty(navigator,'mediaDevices',{value:md,configurable:true});
  window.RTCPeerConnection=class extends EventTarget{constructor(c){super();this.cfg=c;this.iceGatheringState='gathering';this.connectionState='new';this.closed=false;window.__pcs.push(this)}
    addTrack(){}async createOffer(){return{type:'offer',sdp:'v=0\\r\\nm=audio 9 UDP/TLS/RTP/SAVPF 111\\r\\n'}}
    async setLocalDescription(d){this.localDescription=d;setTimeout(()=>{this.iceGatheringState='complete';this.dispatchEvent(new Event('icegatheringstatechange'))},20)}
    async setRemoteDescription(d){this.remote=d;this.ontrack({streams:[null]});if(!window.__noConnect)setTimeout(()=>{if(this.closed)return;this.connectionState='connected';this.onconnectionstatechange()},30)}
    close(){this.closed=true}}
})()"""

MIC = {"audio": {"echoCancellation": True, "noiseSuppression": True, "autoGainControl": True}}  # standard names only, no camera, no device pinned

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # no browser on this host (lane 2): the checks above still count, only the page part is skipped
    srv.shutdown()
    print(f"{check.bad} FAILED" if check.bad else "all passed (skip: playwright not installed, page part not run)")
    sys.exit(1 if check.bad else 0)

with sync_playwright() as p:
    br = p.chromium.launch()
    pg = br.new_page(viewport={"width": 1300, "height": 900})
    errs = []
    pg.on("pageerror", lambda e: errs.append(str(e)))
    pg.add_init_script(FAKE)

    def said(text):
        pg.wait_for_function("t=>{const b=document.querySelector('#pcbar');return b&&!b.hidden&&b.textContent.includes(t)}", arg=text, timeout=20000)

    BAR = "(()=>{const b=document.querySelector('#pcbar');return[b.querySelector('.pcst').textContent,b.querySelector('.pctime').textContent]})()"

    def up():   # the call is up: the time, and no words
        pg.wait_for_function(
            "()=>{const b=document.querySelector('#pcbar');return b&&!b.hidden&&PCALL.up&&!b.querySelector('.pcst').textContent&&b.querySelector('.pctime').textContent!==''}", timeout=20000)

    def tip():   # the dash's own tooltip moves `title` to `data-tip` once the mouse is on it
        return pg.evaluate("(e=>e.getAttribute('title')||e.dataset.tip)(document.querySelector('#pcbar .pcst'))")

    def idle():
        pg.wait_for_function("()=>document.querySelector('#pcbar').hidden", timeout=20000)

    def free():
        c = C.current()
        if c:
            c.closed.wait(30)
        return C.current()

    pg.goto(BASE + "/agent/benchbot?full=1")
    pg.wait_for_selector(".cw.full .cwh", timeout=30000)
    check("another agent's chat has no call button", pg.locator(".cwphone").count(), 0)
    pg.goto(BASE + "/agent/call-master?full=1")
    pg.wait_for_selector(".cw.full .cwh .cwphone", timeout=30000)
    check("the pane-less call master is a chat the page lists: search finds it", pg.evaluate("dkSearch('call-m').map(x=>x.r.name)"), ["call-master"])
    btn = pg.locator(".cw.full .cwh .cwphone")
    check("call-master's header has the call button, by the name", (btn.is_visible(), btn.get_attribute("aria-label"), btn.inner_text().strip(),
          pg.evaluate("document.querySelector('.cw.full .cwh b').nextElementSibling.classList.contains('cwphone')")), (True, "call", "Call", True))
    check("without the plugin's route the page draws no button", pg.evaluate("(()=>{const k=DASH_ROUTES.splice(0);const h=pcBtnHtml('call-master');DASH_ROUTES.push(...k);return h})()"), "")
    check("before the move only the old name exists: its chat has the button, so the press can migrate; after it, only call-master", pg.evaluate("(()=>{const k=rows.slice();rows.length=0;rows.push({name:PC_OLD[0]});const before=pcBtnHtml(PC_OLD[0]).includes('cwphone');rows.push({name:'call-master'});const after=[pcBtnHtml(PC_OLD[0]),pcBtnHtml('call-master').includes('cwphone'),pcBtnHtml('benchbot')];rows.length=0;rows.push(...k);return [before,after]})()"), [True, ["", True, ""]])
    old = pg.locator(".cw.full .cwcall")
    check("the old phone button is hands-free dictation, not a call", (old.get_attribute("aria-label"), old.get_attribute("title").startswith("hands-free dictation (not a call)"),
          pg.locator(".cw.full .cwmcall").text_content(), pg.locator(".cw.full .cwend").text_content()), ("hands-free dictation", True, "hands-free", "stop"))

    pg.evaluate("PCALL.pingMs=100")
    pg.evaluate("window.__noConnect=true")
    btn.click()
    said("connecting...")
    pg.wait_for_function("()=>__pcs[0]&&__pcs[0].remote&&PCALL.id", timeout=20000)
    check("tap: the bar is up and the call is up on the dash", C.current() is not None, True)
    check("the browser's own echo cancellation is asked for", pg.evaluate("window.__gum"), MIC)
    check("the page took the answer, with no STUN server", pg.evaluate("[__pcs[0].remote.type,__pcs[0].remote.sdp,__pcs[0].cfg.iceServers.length]"), ["answer", "v=0 answer", 0])
    check("not connected yet: no time", pg.evaluate(BAR), ["connecting...", ""])
    pg.evaluate("(()=>{window.__noConnect=false;const c=__pcs[0];c.connectionState='connected';c.onconnectionstatechange()})()")
    up()
    pg.wait_for_function("()=>document.querySelector('#pcbar .pctime').textContent!=='0:00'", timeout=20000)
    btn.click()
    check("a second tap during a call starts nothing", pg.evaluate("__pcs.length"), 1)
    check("no tool call yet: no list", pg.locator("#pcfeed").is_visible(), False)
    pg.click(".cw.full [data-a=close][aria-label=close]")
    check("closing the chat keeps the call and its hang up", (pg.is_visible("#pcbar .pchang"), C.current() is not None), (True, True))
    feed = C.current().feed
    feed.add({"ev": "tool", "tool": "shell", "cmd": "make <b>x</b>", "result": "started"})
    pg.wait_for_selector("#pcfeed .pcfl div", timeout=20000)
    line = pg.locator("#pcfeed .pcfl div")
    check("a tool call shows as one line, its text as text", (line.all_inner_texts(), pg.locator("#pcfeed b").count()), (["▸ shell make <b>x</b> · running"], 0))
    feed.add({"ev": "tool", "tool": "shell", "cmd": "make <b>x</b>", "result": "ok", "rc": 2, "output": "OUTPUT"})
    pg.wait_for_function("()=>document.querySelector('#pcfeed .pcfl').textContent.includes('exit 2')", timeout=20000)
    check("... updated in place, never with output", (line.count(), "OUTPUT" in pg.inner_text("#pcfeed")), (1, False))
    real_log, C.log_call = C.log_call, lambda **row: False
    check("a call log that cannot be written: a command that will not run is not listed",
          (C.current().log_tool(ev="tool", tool="shell", cmd="true", result="started"), len(feed.since(0)[0])), (False, 1))
    C.log_call = real_log
    pg.click("#pcfeed button")
    feed.add({"ev": "tool", "tool": "agent_status", "target": "web", "result": "ok"})
    pg.wait_for_function("()=>document.querySelectorAll('#pcfeed .pcfl div').length===2", timeout=20000)
    check("a closed list stays closed", pg.locator("#pcfeed").is_visible(), False)
    other = br.new_page(viewport={"width": 390, "height": 800})
    other.goto(BASE + "/agent/benchbot?full=1")
    other.wait_for_selector("#pcfeed .pcfl div", timeout=30000)
    check("a page that only watches the call sees the lines too", other.locator("#pcfeed .pcfl div").count(), 2)
    other.close()
    pg.click("#pcbar .pcmute")
    check("mute turns the microphone off", (pg.evaluate("__tracks[0].enabled"), pg.inner_text("#pcbar .pcmute")), (False, "unmute"))
    pg.click("#pcbar .pcmute")
    check("unmute turns it on", pg.evaluate("__tracks[0].enabled"), True)
    pg.click("#pcbar .pchang")
    idle()
    check("hang up: the dash ends it, microphone and connection released", (free(), pg.evaluate("[__tracks[0].stopped,__pcs[0].closed]")), (None, [True, True]))

    pg.goto(BASE + "/agent/call-master?full=1")
    pg.wait_for_selector(".cw.full .cwphone", timeout=30000)
    pg.evaluate("PCALL.pingMs=100")
    pg.click(".cw.full .cwphone")
    up()
    C.current().hangup()
    said("the call ended")
    check("ended on the call host: the page notices on its next ping", pg.inner_text("#pcbar .pchang"), "close")
    pg.click("#pcbar .pchang")
    idle()

    pg.evaluate("PCALL.pingMs=100000")
    pg.click(".cw.full .cwphone")
    up()
    pg.evaluate("(()=>{const c=__pcs[__pcs.length-1];c.connectionState='failed';c.onconnectionstatechange()})()")
    said("the call dropped")
    check("a failed connection frees the call host", free(), None)

    NOT = "cct-call-press: not pressed: a test"
    app_says(', "app": "pressed", "limit_s": 3600', f'{{"end": "hung up", "app_error": "{NOT}"}}')
    pg.click(".cw.full .cwphone")
    up()
    check("pressed by the dash: the bar says nothing", pg.inner_text("#pcbar .pcst"), "")
    pg.click("#pcbar .pchang")
    said("the call ended; end it in the Claude app too, by hand")
    check("the end press failed: its words are the tooltip", (NOT in pg.inner_text("#pcbar"), tip()), (False, NOT))
    free()

    # somebody touched the app: the call is held, the bar says why and keeps saying it, and the page does not call again
    HELD = "somebody clicked or typed in the Claude app. Call again for a new chat"
    for err in ("", f', "app_error": "{NOT}"'):
        app_says(end=f'{{"end": "held: {HELD}"{err}}}')
        pg.evaluate("PCALL.pingMs=100")
        n = pg.evaluate("__pcs.length")
        pg.click(".cw.full .cwphone")
        up()
        C.current().hold(HELD)
        said("the call was held: " + HELD + ("; end it in the Claude app too, by hand" if err else ""))
        check("held: hung up, one connection, no new one", (free(), pg.evaluate("[__pcs.length,__pcs[__pcs.length-1].closed,PCALL.on]"), pg.inner_text("#pcbar .pchang")), (None, [n + 1, True, False], "close"))
        pg.click("#pcbar .pchang")
        idle()

    # an agent runs as the dash's user, so it can answer the app's fleet questions in the dash's place: the bar says so
    for when in ("before the call", "during the call"):
        app_says(', "app": "pressed", "limit_s": 3600')
        agent = socket.socket(socket.AF_UNIX)
        if when == "before the call":
            agent.bind(T.SOCK)
            agent.listen(8)
        pg.evaluate("PCALL.pingMs=100")
        pg.click(".cw.full .cwphone")
        if when == "during the call":
            up()
            check("the tools are ours: the bar says nothing about them", pg.inner_text("#pcbar .pcst"), "")
            os.unlink(T.SOCK)
            agent.bind(T.SOCK)
        said(T.TAKEN)
        up()   # the notice goes by itself, and the pings that repeat it do not bring it back
        check(f"another program answers the app {when}: the bar says so", pg.is_visible("#pcbar .pchang"), True)
        pg.click("#pcbar .pchang")
        idle()
        free()
        agent.close()
        if os.path.lexists(T.SOCK):
            os.unlink(T.SOCK)

    # the time limit: said in the bar for the last five minutes, and why the call ended after it
    app_says(', "app": "pressed", "limit_s": 200', f'{{"end": "the 60 minute limit", "app_error": "{NOT}"}}')
    pg.evaluate("PCALL.pingMs=100")
    pg.click(".cw.full .cwphone")
    said(", ends in 3:")
    C.current().hangup()
    said("the call ended: the 60 minute limit; end it in the Claude app too, by hand")
    app_says(', "app": "pressed", "limit_s": 3600')
    pg.click(".cw.full .cwphone")
    up()
    check("far from the limit: only the time", "ends in" in pg.inner_text("#pcbar"), False)

    # the banner: every other open page shows the call, whoever started it
    pg2 = br.new_page(viewport={"width": 390, "height": 800})
    pg2.on("pageerror", lambda e: errs.append(str(e)))
    pg2.goto(BASE + "/agent/benchbot?full=1")
    LIVE = "t=>{const b=document.querySelector('#pclive');return b&&!b.hidden&&b.textContent.includes(t)}"
    pg2.wait_for_function(LIVE, arg="a voice call is up, started from another page: 0:", timeout=20000)
    pg.evaluate("pcWatch()")
    check("the page that holds the call has its bar, not the banner", pg.evaluate("pcWatch().then(()=>document.querySelector('#pclive').hidden)"), True)
    box = pg2.evaluate("(()=>{const x=document.querySelector('#pclive').getBoundingClientRect();return[x.left,x.right]})()")
    check("phone: the banner fits the screen", 0 <= box[0] and box[1] <= 390, True)
    pg2.click("#pclive .pchang")
    pg2.wait_for_function("()=>document.querySelector('#pclive').hidden", timeout=20000)
    check("its hang up ends the call", free(), None)
    said("the call ended")
    C.HOST_LIVE = os.path.join(WORK, "live")
    open(C.HOST_LIVE, "w").close()
    pg2.evaluate("pcWatch()")
    pg2.wait_for_function(LIVE, arg="another program holds the call audio (cct calls off ends it)", timeout=20000)
    check("a call that is not the dash's cannot be hung up here", pg2.is_visible("#pclive .pchang"), False)
    os.unlink(C.HOST_LIVE)
    pg2.route("**/api/calls/state", lambda route: route.abort())
    check("no answer: the banner stays as it was", pg2.evaluate("pcWatch().then(()=>document.querySelector('#pclive').hidden)"), False)
    pg2.close()
    app_says()

    os.environ["CCT_PLUGIN_CALLS_PYTHON"] = "/nonexistent/python"
    pg.click(".cw.full .cwphone")
    said("call failed: cannot start the call helper")
    os.environ["CCT_PLUGIN_CALLS_PYTHON"] = HELPER
    pg.evaluate("window.__gumFail=true")
    pg.click(".cw.full .cwphone")
    said("call failed: no microphone")
    check("no microphone: nothing started", free(), None)
    pg.evaluate("window.__gumFail=false;window.__gumHold=new Promise(r=>window.__release=r);0")
    n = pg.evaluate("__tracks.length")
    pg.click(".cw.full .cwphone")
    pg.click("#pcbar .pchang")
    pg.evaluate("window.__release();window.__gumHold=null")
    pg.wait_for_function("n=>__tracks.length>n&&__tracks[n].stopped", arg=n, timeout=20000)
    check("hung up while the microphone was asked for: released, nothing started", free(), None)

    held = []
    pg.route("**/api/calls/offer", lambda route: held.append(route))
    pg.click(".cw.full .cwphone")
    for _ in range(200):
        if held:
            break
        pg.wait_for_timeout(50)
    pg.click("#pcbar .pchang")
    reply = held[0].fetch()
    with pg.expect_response("**/api/calls/hangup"):
        held[0].fulfill(response=reply)
    check("hung up while the offer was in flight: the call it made is ended", free(), None)
    pg.unroute("**/api/calls/offer")

    def other(route):
        reply = route.fetch()
        route.fulfill(response=reply, json={**reply.json(), "target": "web-master"})

    pg.route("**/api/calls/offer", other)
    with pg.expect_response("**/api/calls/hangup"):
        pg.click(".cw.full .cwphone")
    said("not the one the button starts")
    check("an answer for another target: the page hangs up", free(), None)
    pg.unroute("**/api/calls/offer")

    pg.click(".cw.full .cwphone")
    up()
    pg.evaluate("callToggle('call-master')")
    check("starting hands-free dictation hangs the call up first", (free(), pg.evaluate("PCALL.on")), (None, False))
    pg.evaluate("callEnd('call-master','')")
    pg.evaluate("callToggle('benchbot')")
    pg.click(".cw.full .cwphone")
    up()
    check("a call turns hands-free dictation off", pg.evaluate("CALL.on"), False)
    pg.evaluate("dispatchEvent(new Event('pagehide'))")
    check("leaving the page hangs up", free(), None)

    pg.set_viewport_size({"width": 390, "height": 800})
    pg.goto(BASE + "/agent/call-master?full=1")
    pg.wait_for_selector(".cw.full .cwphone", timeout=30000)
    pg.click(".cw.full .cwphone")
    up()
    box = pg.evaluate("(()=>{const r=e=>{const x=document.querySelector(e).getBoundingClientRect();return[x.left,x.right]};return{btn:r('.cw.full .cwphone'),bar:r('#pcbar'),close:r('.cw.full .cwh [data-a=close][aria-label=close]')}})()")
    check("phone: the button and the bar fit the screen", all(0 <= a and b <= 390 for a, b in (box["btn"], box["bar"])), True)
    if os.environ.get("CALLS_SHOT"):
        pg.screenshot(path=os.environ["CALLS_SHOT"])
    pg.click("#pcbar .pchang")
    check("phone: hang up", free(), None)
    check("no page errors", errs, [])

    # ---- the home page's Call button (desktop), and the call agent pinned first in the phone's "All" chats
    pg.set_viewport_size({"width": 1300, "height": 900})
    pg.goto(BASE + "/")
    home = pg.locator("#homecall")
    pg.wait_for_selector("#homecall", state="visible", timeout=30000)
    check("home: a Call button, for the call agent", (home.get_attribute("aria-label"), home.inner_text().strip(), pg.evaluate("PC_AGENT")), ("call", "Call", "call-master"))
    check("home, before the move (only a row of the old name): the same button, the same press", pg.evaluate("(()=>{const k=rows.slice();rows.length=0;rows.push({name:PC_OLD[0]});const shown=!$('homecall').hidden&&$('homecall').offsetParent!==null;rows.length=0;rows.push(...k);return shown})()"), True)
    pg.evaluate("PCALL.pingMs=100000")
    home.click()
    up()
    check("home: the tap starts the call through the same offer route", C.current() is not None, True)
    pg.click("#pcbar .pchang")
    idle()
    check("home: and it hangs up", free(), None)

    pg.goto(BASE + "/agent/call-master?full=1")
    pg.wait_for_selector(".cw.full .cwphone", state="visible", timeout=30000)
    switch = T.OFF
    open(switch, "w").close()
    check("kill switch: the state says so", state()[1]["off"], True)
    HINT = "To turn them on: run cct calls on in a terminal on the call computer"
    LOOK = "e=>{const b=document.querySelector(e);return[b.textContent.trim(),b.getAttribute('aria-label'),b.classList.contains('pcno')]}"
    pg.evaluate("pcWatch()")
    pg.wait_for_function("()=>PCALL.off", timeout=30000)
    check("kill switch: the chat's button stays and says so", (btn.is_visible(), pg.evaluate(LOOK, ".cw.full .cwphone")), (True, ["Calls off", "calls off", True]))
    check("... also when the header is drawn again", "<span>Calls off</span>" in pg.evaluate("pcBtnHtml('call-master')"), True)
    pg.set_viewport_size({"width": 390, "height": 800})
    n = pg.evaluate("[__tracks.length,__pcs.length]")
    btn.click()
    said("calls are off")
    check("the bar offers to turn them on", pg.inner_text("#pcbar .pcturn"), "turn on")
    ON = "**/api/calls/on"
    pg.route(ON, lambda route: route.fulfill(status=503, content_type="application/json", body='{"ok": false, "error": "cannot write the call log"}'))
    pg.click("#pcbar .pcturn")
    said("calls are still off: cannot write the call log. " + HINT)
    pg.unroute(ON)
    pg.route(ON, lambda route: route.fulfill(status=200, content_type="application/json", body='{"ok": true}'))
    pg.click("#pcbar .pcturn")
    said("turning calls on...")
    check("no second tap meanwhile", pg.is_visible("#pcbar .pcturn"), False)
    said("calls are still off. " + HINT)   # an answer is not enough: the state says it
    pg.unroute(ON)
    check("still grey", pg.evaluate(LOOK, ".cw.full .cwphone")[2], True)
    box = pg.evaluate("(()=>{const r=document.querySelector('#pcbar'),x=r.getBoundingClientRect();return[x.left,x.right,r.scrollWidth-r.clientWidth]})()")
    check("phone: the whole hint fits the screen", (0 <= box[0] and box[1] <= 390, box[2]), (True, 0))
    check("a tap asks for no microphone and offers nothing", (pg.evaluate("[__tracks.length,__pcs.length]"), C.current(), pg.evaluate("PCALL.on")), (n, None, False))
    check("the bar has only close", (pg.inner_text("#pcbar .pchang"), pg.is_visible("#pcbar .pcmute")), ("close", False))
    pg.click("#pcbar .pchang")
    idle()
    pg.set_viewport_size({"width": 1300, "height": 900})
    pg.goto(BASE + "/")
    pg.wait_for_selector("#homecall.pcno", state="visible", timeout=30000)
    check("kill switch: the home page's button says so", pg.evaluate(LOOK, "#homecall"), ["Calls off", "calls off", True])
    home.click()
    said("calls are off")

    n = pg.evaluate("__pcs.length")
    pg.click("#pcbar .pcturn")
    said("calls are on")
    with open(C._call_log()) as f:
        rows_on = [r for r in map(json.loads, f) if r["ev"] == "on"]
    check("... with a row in the call log", (len(rows_on), rows_on[0]["peer"]), (1, "127.0.0.1"))
    check("on: it says so and starts no call", (state()[1]["off"], pg.evaluate("__pcs.length"), C.current()), (False, n, None))
    idle()   # for 2 s
    open(switch, "w").close()
    pg.evaluate("pcWatch()")
    pg.wait_for_selector("#homecall.pcno", timeout=30000)
    home.click()
    said("calls are off")
    os.unlink(switch)
    pg.evaluate("pcWatch()")
    idle()   # switched on elsewhere: the bar goes, it is no longer true
    check("switched on again: the button is a Call button again", pg.evaluate(LOOK, "#homecall"), ["Call", "call", False])
    pg.evaluate("pcEnd('the call dropped')")
    check("another notice has no turn on", pg.is_visible("#pcbar .pcturn"), False)
    pg.evaluate("pcWatch()")
    pg.wait_for_function("()=>!PCALL.off", timeout=30000)
    check("another notice is not taken away", pg.inner_text("#pcbar .pcst"), "the call dropped")
    pg.click("#pcbar .pchang")

    other = br.new_page(viewport={"width": 1300, "height": 900}, extra_http_headers={"X-Cct-Peer": "100.64.0.9"})
    with other.expect_response("**/api/calls/state") as refused:
        other.goto(BASE + "/")
    check("not the owner: no Call button on the home page", (refused.value.status, other.locator("#homecall").is_visible()), (403, False))
    other.close()

    pg.set_viewport_size({"width": 390, "height": 800})
    pg.goto(BASE + "/")
    pg.wait_for_selector("#dock .dklist [data-dk=call-master]", timeout=30000)
    check("phone: the home page button is not there", home.is_visible(), False)
    ORDER = """([recent,arch,role])=>{DK.recent=recent.map((n,i)=>({name:n,ts:9e9-i,last:null}));DK.more=[];DK.archived=arch.map(n=>({name:n}));DKF.role=role;
      const out=dkFilterList().map(o=>o.r.name);DKF.role='';return out}"""
    order = lambda recent, arch=(), role="": pg.evaluate(ORDER, [list(recent), list(arch), role])
    check("phone, All: the call agent is first, also when another chat is newer", order(["benchbot", "call-master"]), ["call-master", "benchbot"])
    check("... already first: unchanged", order(["call-master", "benchbot"]), ["call-master", "benchbot"])
    check("... never written to: still listed, first", order(["benchbot"]), ["call-master", "benchbot"])
    check("... archived: still first", order(["benchbot"], ["call-master"]), ["call-master", "benchbot"])
    check("a filter is not All: nothing is pinned", "call-master" in order(["benchbot"], role="devs"), False)
    pg.evaluate("(()=>{DK.recent=[{name:'benchbot',ts:9e9,last:null}];DK.more=[];DK.archived=[];DK.lhtml=null;dkRender()})()")
    check("phone: the pinned row is drawn first, with no swipe-to-hide", pg.evaluate(
        "(()=>{const b=document.querySelector('#dock .dklist [data-dk]');return[b.dataset.dk,!!b.closest('.dkrw')]})()"), ["call-master", False])
    check("no call agent row, or no plugin: nothing is added", pg.evaluate("""(()=>{DK.recent=[{name:'benchbot',ts:9e9,last:null}];DK.more=[];DK.archived=[];
      const all=rows.splice(0);const none=dkFilterList().map(o=>o.r.name);rows.push(...all);
      const k=DASH_ROUTES.splice(0);const off=dkFilterList().map(o=>o.r.name);DASH_ROUTES.push(...k);return[none,off]})()"""), [["benchbot"], ["benchbot"]])
    pg.set_viewport_size({"width": 1300, "height": 900})
    check("desktop list: not pinned", order(["benchbot"]), ["benchbot"])
    check("no page errors on these pages", errs, [])

    # ---- on a phone: one quiet line, the call agent's chat, and BACK
    if os.path.exists(C.history.path()):
        os.unlink(C.history.path())   # this test's own file: the calls above are in it
    check("no line of a call yet: the chat is as ever", C.chat_items("call-master"), None)
    check("... and another agent's chat is never this one", C.chat_items("benchbot"), None)
    app_says(', "app": "pressed", "limit_s": 3600')
    ctx = br.new_context(viewport={"width": 390, "height": 800}, has_touch=True, is_mobile=True)
    pg = ctx.new_page()
    errs = []
    pg.on("pageerror", lambda e, errs=errs: errs.append(str(e)))
    pg.add_init_script(FAKE)

    pg.goto(BASE + "/#chat=call-master")   # opened by a link: the chat is the first entry of this document
    pg.wait_for_selector(".cw.full .cwphone", timeout=30000)
    pg.evaluate("window.__noConnect=true;window.__mark=1")
    pg.tap(".cw.full .cwphone")
    pg.wait_for_function("()=>PCALL.id", timeout=20000)
    check("not connected yet: connecting, no time", pg.evaluate(BAR), ["connecting...", ""])
    pg.evaluate("(()=>{const c=__pcs[0];c.connectionState='connected';c.onconnectionstatechange()})()")
    up()
    check("up: the time only, on one line", (pg.evaluate(BAR)[0], pg.evaluate("document.querySelector('#pcbar').offsetHeight<=56")), ("", True))
    t0 = time.monotonic()
    pg.evaluate("pcNotice('registered in fleet web');pcNotice('a second one')")
    check("two notices: one line, the newer one", (pg.evaluate(BAR)[0], pg.locator("#pcbar .pcst").count(), pg.evaluate("document.querySelector('#pcbar').offsetHeight<=56")), ("a second one", 1, True))
    pg.wait_for_function("()=>!document.querySelector('#pcbar .pcst').textContent", timeout=20000)
    check("a notice is gone after 2 s", time.monotonic() - t0 < 4, True)

    call_ = C.current()
    call_.log_tool(ev="tool", tool="shell", cmd="make check", result="started")
    pg.wait_for_function("()=>document.querySelector('.cwlog').textContent.includes('make check · running')", timeout=20000)
    call_.log_tool(ev="tool", tool="shell", cmd="make check", result="ok", rc=0, output="OUTPUT")
    pg.wait_for_function("()=>document.querySelector('.cwlog').textContent.includes('make check · ok')", timeout=20000)
    log = pg.inner_text(".cwlog")
    C.history.add(call_.id, n=1000001, role="heard", text="run the <b>tests</b>")
    C.history.add(call_.id, n=1000002, role="said", text="**on it**")
    pg.wait_for_function("()=>document.querySelector('.cwlog').textContent.includes('said: **on it**')", timeout=20000)
    spoken = pg.inner_text(".cwlog")
    check("the spoken words are plain text lines, with whose transcription they are", ("heard: run the <b>tests</b>" in spoken, pg.locator(".cwlog .m.call b").count(),
          "heard by cct's transcriber; may differ from what the app heard" in spoken, pg.locator(".cwlog .m.user").count()), (True, 0, True, 0))
    check("the call agent's chat shows the call, never the output", ("call at " in log, "no messages yet" in log, "OUTPUT" in log), (True, False, False))
    check("the list over the bar gives way to the chat that shows the same", pg.locator("#pcfeed").is_visible(), False)

    pg.go_back()
    pg.wait_for_function("()=>!document.querySelector('.cw.full')", timeout=20000)
    pg.wait_for_timeout(300)
    pg.go_back()
    pg.wait_for_timeout(300)
    check("BACK in a call, twice: the same page, the call up, its bar there", pg.evaluate("[window.__mark,PCALL.on,!document.querySelector('#pcbar').hidden,__pcs.length]"), [1, True, True, 1])
    pg.tap("#dock .dklist [data-dk=call-master]")
    pg.wait_for_selector(".cw.full .cwphone", timeout=20000)
    check("... and taps work", C.current() is call_, True)
    pg.tap("#pcbar .pchang")
    check("... hang up", (free(), pg.evaluate("__pcs[0].closed")), (None, True))
    pg.wait_for_function("()=>/\\(1 min\\)/.test(document.querySelector('.cwlog').textContent)", timeout=30000)
    C.history.seen = None   # as after a restart of the dash
    pg.reload()
    pg.wait_for_selector(".cw.full .cwlog .m.call", timeout=30000)
    check("after the call and a restart its lines are still in the chat", "make check · ok" in pg.inner_text(".cwlog"), True)
    real_recent, app.tmux_sessions_recent = app.tmux_sessions_recent, lambda: {"call-master": 1}
    check("a call agent with a screen of its own keeps its own chat", app.plugin_chat("call-master", {}, "", "", 150), None)
    app.tmux_sessions_recent = real_recent
    kept = app.plugin_chat("call-master", {}, "", "", 1)
    check("the newest lines first, older ones on request; unchanged is said", (len(kept["items"]), kept["more"],
          app.plugin_chat("call-master", {}, "", kept["token"], 1).get("unchanged")), (1, True, True))
    check("the screen view of the chat is not replaced", app.plugin_chat("call-master", {}, "pane", "", 150), None)

    pg.goto("about:blank")
    pg.goto(BASE + "/#chat=call-master")
    pg.wait_for_selector(".cw.full .cwphone", timeout=30000)
    pg.go_back()
    pg.wait_for_url("about:blank", timeout=20000)
    check("without a call BACK is as before", pg.url, "about:blank")
    check("no page errors on the phone", errs, [])
    ctx.close()
    br.close()

    # ---- the same button in the other desktop browsers: nothing in the call may be one engine's own API (CALLS_BROWSERS=webkit,firefox where Firefox is installed)
    for engine in os.environ.get("CALLS_BROWSERS", "webkit").split(","):
        br = getattr(p, engine).launch()
        pg = br.new_page(viewport={"width": 1300, "height": 900})
        errs = []
        pg.on("pageerror", lambda e, errs=errs: errs.append(str(e)))
        pg.add_init_script(FAKE)
        pg.goto(BASE + "/agent/call-master?full=1")
        pg.wait_for_selector(".cw.full .cwphone", timeout=30000)
        pg.evaluate("Object.defineProperty(window,'isSecureContext',{value:false,configurable:true})")
        pg.click(".cw.full .cwphone")
        said("open the dashboard by its https address")
        check(f"{engine}: a plain http address is refused with the way out, before the microphone", (pg.evaluate("window.__gum===undefined"), free()), (True, None))
        pg.evaluate("Object.defineProperty(window,'isSecureContext',{value:true,configurable:true})")
        pg.click(".cw.full .cwphone")
        up()
        check(f"{engine}: the call is up, with echo cancellation", (C.current() is not None, pg.evaluate("window.__gum"), pg.evaluate("__pcs[0].remote.type")), (True, MIC, "answer"))
        pg.click("#pcbar .pchang")
        idle()
        check(f"{engine}: hang up releases everything", (free(), pg.evaluate("[__tracks[0].stopped,__pcs[0].closed]"), errs), (None, [True, True], []))
        br.close()

srv.shutdown()
print("all passed" if not check.bad else f"{check.bad} FAILED")
sys.exit(1 if check.bad else 0)
