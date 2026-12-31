"""Shared by the voice browser tests (test_voice_keep / test_voice_live / test_voice_fire_forget): a stand-in recorder for the page and a stand-in dashboard behind the page's voice routes.
 * the recorder (FAKE, an init script): MediaRecorder / getUserMedia without a microphone. Every recorder makes one tiny REAL WAV whose length carries its number (800 + n samples), so the browser can
   really decode and play it and the stand-in dashboard can tell which files it was given, in which order. window.__SEGMS = 300: a new file every 0.3 s.
 * the dashboard (Dash): /api/transcribe answers PREVIEW pieces ("pv<n>"; a set of numbers can be skipped = busy, or held); /api/voice-send takes the whole-recording job; /api/voice-send-status
   answers by Dash.mode: ok (sent, or done for a review job; the text is "w<n>" per file in the order given), transcribing, failed, partial, unknown (404), undelivered."""
import _nobrowser  # noqa: F401  (browsers run on host-c only)
import base64, json, time
J = "application/json"
FAKE = """(()=>{window.__SEGMS=window.__SEGMS||300;window.__VSMS=40;
  class FMR{constructor(s,o){this.state='inactive';this.mimeType='audio/wav';this.n=FMR.n++}
    static isTypeSupported(){return true}
    start(){this.state='recording'}
    stop(){if(this.state!=='recording')return;this.state='inactive';const a=new Float32Array(800+this.n);for(let i=0;i<a.length;i++)a[i]=Math.sin(i/9)*.2;const b=wavOf(a,16000);setTimeout(()=>{this.ondataavailable&&this.ondataavailable({data:b});this.onstop&&this.onstop()},0)}}
  FMR.n=0;window.MediaRecorder=FMR;
  const md={getUserMedia:async()=>({getTracks:()=>[{stop(){}}]})};
  try{Object.defineProperty(navigator,'mediaDevices',{value:md,configurable:true})}catch(e){}
  const f0=window.fetch;window.__TRNOW=0;window.__TRMAX=0;   // how many /api/transcribe requests are in flight at once
  window.fetch=function(u,o){if(String(u).includes('/api/transcribe')){window.__TRMAX=Math.max(window.__TRMAX,++window.__TRNOW);return f0.apply(this,arguments).finally(()=>{window.__TRNOW--})}return f0.apply(this,arguments)};
})()"""
TA = ".cw.full .cwin textarea"
RES = ".cw.full .cwres"


def part_no(b64):
    raw = base64.b64decode(b64)
    return (len(raw) - 44) // 2 - 800 if raw[:4] == b"RIFF" else -1


class Dash:
    def __init__(self, segms=None):
        self.segms = segms
        self.SENT, self.VS, self.AUD, self.PV, self.FINAL, self.HELD, self.EV, self.jobs = [], [], [], [], [], [], [], {}
        self.reset()

    def reset(self, **k):
        self.release()
        for x in (self.SENT, self.VS, self.AUD, self.PV, self.FINAL, self.EV):
            x.clear()
        self.vs, self.mode, self.aud, self.pv_skip, self.pv_hold, self.vs_drop, self.error, self.vs_lost = 202, "ok", 200, set(), False, 0, "the transcriber stayed busy", False
        for key, v in k.items():
            setattr(self, key, v)

    def release(self):
        for r in self.HELD:
            try:
                r.fulfill(status=200, content_type=J, body=json.dumps({"ok": True, "text": "late"}))
            except Exception:
                pass
        self.HELD.clear()

    def said(self, job):
        return " ".join(p.get("text") or f"w{part_no(p['data'])}" for p in sorted(job["parts"], key=lambda p: p["seq"]))   # like the real job: a part with text is not heard again

    def send(self, r):
        self.EV.append("send"); self.SENT.append(json.loads(r.request.post_data or "{}")); r.fulfill(status=200, content_type=J, body=json.dumps({"ok": True, "label": "sent"}))

    def transcribe(self, r):
        body = json.loads(r.request.post_data)
        if not body.get("preview"):   # the page never asks for a final text here any more (only a call turn does)
            self.FINAL.append(body); return r.fulfill(status=200, content_type=J, body=json.dumps({"ok": True, "text": "final"}))
        n = part_no(body["data"]); self.PV.append(n)
        if n in self.pv_skip:
            return r.fulfill(status=503, content_type=J, body=json.dumps({"ok": False, "error": "the transcriber is busy (preview skipped)", "busy": True, "skipped": True, "retry_s": 3}))
        if self.pv_hold:
            self.HELD.append(r); return
        r.fulfill(status=200, content_type=J, body=json.dumps({"ok": True, "text": f"pv{n}", "ms": 300}))

    def voice_send(self, r):
        body = json.loads(r.request.post_data); self.VS.append(body); self.EV.append("voice-send")
        if self.vs_drop > 0:
            self.vs_drop -= 1; return r.abort()
        if self.vs != 202:
            return r.fulfill(status=self.vs, content_type=J, body=json.dumps({"ok": False, "error": "dash is restarting"}))
        if body.get("parts") or body["clip"] not in self.jobs:
            self.jobs[body["clip"]] = body
        if self.vs_lost:   # the job is taken, its answer never reaches the page
            return r.abort()
        r.fulfill(status=202, content_type=J, body=json.dumps({"ok": True, "state": "transcribing", "clip": body["clip"], "send_id": None if body.get("review") else "s1"}))

    def status(self, r):
        clip = r.request.url.split("id=")[-1].split("&")[0]; job = self.jobs.get(clip); m = self.mode
        def out(code, o): r.fulfill(status=code, content_type=J, body=json.dumps(o))
        if m == "unknown" or not job: return out(404, {"ok": False, "error": "unknown voice clip"})
        if m == "transcribing": return out(200, {"ok": True, "state": "transcribing"})
        if m == "failed": return out(200, {"ok": False, "state": "failed", "error": self.error, "retry": True})
        if m == "partial": return out(200, {"ok": False, "state": "failed", "error": "only the first 14 s of 90 s were transcribed (the transcriber was too slow for the rest)", "retry": True, "partial_text": "w0 w1"})
        text = " ".join(x for x in [job.get("text") or "", self.said(job)] if x)
        if job.get("review"): return out(200, {"ok": True, "state": "done", "review": True, "text": text})
        if m == "undelivered": return out(200, {"ok": False, "state": "failed", "error": "the agent is gone", "retry": True, "text": text, "delivery": {"state": "done", "code": 502, "result": {"ok": False, "kind": "bad", "label": "the agent is gone"}}})
        out(200, {"ok": True, "state": "sent", "text": text, "delivery": {"state": "done", "code": 200, "result": {"ok": True, "label": "delivered"}}})

    def audio(self, r):
        body = json.loads(r.request.post_data); self.AUD.append(body)
        if self.aud != 200:
            return r.fulfill(status=self.aud, content_type=J, body=json.dumps({"ok": False, "error": "disk full"}))
        r.fulfill(status=200, content_type=J, body=json.dumps({"ok": True, "path": "/home/x/.cct/dash-uploads/voice-test.wav", "bytes": 1, "type": "wav"} if body.get("last") else {"ok": True, "next": body["seq"] + 1}))

    def chat(self, r):
        name = r.request.url.split("name=")[-1].split("&")[0]
        r.fulfill(status=200, content_type=J, body=json.dumps({"name": name, "engine": "claude", "live": True, "can_send": True, "state": None, "source": "transcript", "file": "f",
                  "rolled": False, "mtime": 1, "rev": "r", "token": "t", "items": [], "more": False, "capped": False, "limit": 150, "live_now": None}))

    def voice(self, r):
        r.fulfill(status=200, content_type=J, body=json.dumps({"ok": True, "enabled": True}))

    def page(self, ctx, errs):
        if self.segms: ctx.add_init_script(f"window.__SEGMS={self.segms}")   # before FAKE: a test that does not care about the file cadence can ask for a shorter one
        ctx.add_init_script(FAKE); pg = ctx.new_page(); pg.on("pageerror", lambda e: errs.append(str(e)))
        pg.route("**/api/send", self.send); pg.route("**/api/transcribe", self.transcribe); pg.route("**/api/chat*", self.chat); pg.route("**/api/voice", self.voice)
        pg.route("**/api/voice-send", self.voice_send); pg.route("**/api/voice-send-status*", self.status); pg.route("**/api/voice-audio", self.audio); return pg

    def wait(self, pg, f, t=60):
        """Wait for something the stand-in dashboard records. The page's requests are only handled while playwright runs, so the wait goes through the page, never time.sleep."""
        end = time.time() + t
        while time.time() < end:
            if f(): return True
            pg.wait_for_timeout(50)
        return False


def mic(pg):   # keyboard open = send only: close it (blur) before reaching for the mic
    # count what the tap reaches (a failing rec() prints it): the pointerdown on the page, then micDown() itself
    pg.evaluate("(()=>{window.__pd=0;window.__md=0;if(!window.__pdL){window.__pdL=1;document.addEventListener('pointerdown',()=>{window.__pd++},true);const o=micDown;micDown=function(){window.__md++;return o.apply(this,arguments)}}})()")
    pg.evaluate("document.activeElement&&document.activeElement.blur()"); pg.click(".cw.full .cwmic", trial=True)   # trial: every click check (visible, stable, not covered), no click
    # A short tap, press and release in one page task. The page is hold-to-talk: a press over 700 ms STOPS the recording on release, and on a loaded host the two halves of pg.click() were that far apart
    # (WebKit: the recording started and ended at once, then `.cwmic.rec` was waited for in vain).
    pg.evaluate("""(()=>{const m=document.querySelector('.cw.full .cwmic');for(const t of ['pointerdown','pointerup'])m.dispatchEvent(new PointerEvent(t,{bubbles:true,cancelable:true,pointerType:'mouse',isPrimary:true}))})()""")
def opened(pg):
    pg.wait_for_function("window.__dkReady", timeout=30000); pg.evaluate("openFullChat('alpha-dev-1')"); pg.wait_for_selector(TA, timeout=15000); pg.evaluate("document.activeElement&&document.activeElement.blur()"); pg.wait_for_selector(".cw.full .cwmic:not([hidden]):not(.off)", timeout=15000); pg.evaluate("new Promise(r=>setTimeout(()=>requestAnimationFrame(()=>requestAnimationFrame(r)),0))"); pg.evaluate("document.activeElement&&document.activeElement.blur()")   # not .off: the page has its /api/voice answer (a tap before it is refused); the open's deferred focus (setTimeout 0) has run and two frames are painted: an event-loop flush, not a 300 ms guess
def fresh(pg, port, review=False):
    pg.goto(f"http://127.0.0.1:{port}/"); pg.wait_for_function("document.querySelectorAll('#tb tr.row').length>0 && window.__dkReady", timeout=30000)
    pg.evaluate("""(async rv=>{Object.keys(localStorage).filter(k=>k.startsWith('dashDraft:')).forEach(k=>localStorage.removeItem(k));localStorage.removeItem('dashTipSeen');localStorage.setItem('dashVoiceReview',rv);
      const all=await vall()||[];for(const m of all)await vdrop(m.id)})""", "1" if review else "0")
    pg.reload(); opened(pg)
def idb(pg): return pg.evaluate("(async()=>{const m=await vall()||[];return {clips:m.length,rows:await vtx('readonly',st=>st.count()),handed:m.map(x=>!!x.handed),parts:m.map(x=>x.parts.length)}})()")
def idb_empty(pg):
    end = time.time() + 20
    while time.time() < end:
        if idb(pg)["rows"] == 0: return True
        pg.wait_for_timeout(100)
    return False
def done(pg): return pg.evaluate("+document.querySelector('.cw.full .cwres').dataset.done||0")
def settle(pg, before): pg.wait_for_function(f"(+document.querySelector('.cw.full .cwres').dataset.done||0)>{before}", timeout=120000)
def rec(pg, files):
    """Start recording and wait until `files` files of it exist."""
    # a tap is dropped silently while the PREVIOUS recording is still finishing (settle() returns when the result is stamped, MIC.busy clears a moment later) or while the button has no box yet
    pg.wait_for_function("!MIC.busy&&!MIC.live&&!MIC.rec&&(m=>!!m&&m.getBoundingClientRect().width>0)(document.querySelector('.cw.full .cwmic'))", timeout=30000)
    mic(pg)
    try: pg.wait_for_selector(".cwmic.rec", timeout=30000)
    except Exception:   # say WHY the tap did not start a recording (a tap that micDown drops returns silently)
        raise AssertionError("mic tap did not start a recording: " + str(pg.evaluate("({VOICE,pointerdowns:window.__pd,micDowns:window.__md,hasChat:!!CH.get('alpha-dev-1'),busy:MIC.busy,live:!!MIC.live,rec:!!MIC.rec,mic:[...document.querySelectorAll('.cw.full .cwmic')].map(b=>[b.className,b.hidden,b.disabled,b.getBoundingClientRect().width]),res:document.querySelector('.cw.full .cwres').textContent,toast:(document.querySelector('.toast')||{}).textContent})"))) from None
    pg.wait_for_function("n=>MIC.live&&MIC.live.parts.length>=n", arg=files, timeout=120000)
def stop(pg): b0 = done(pg); mic(pg); settle(pg, b0)
def btns(pg): return [pg.locator(f".cw.full .cwres .{c}").count() for c in ("cwretry", "cwvplay", "cwvaud", "cwvdel")]
def nums(job): return [part_no(p["data"]) for p in job["parts"]]
def whole(job):
    """True when the job carries every file of the recording once, in recorded order."""
    n = nums(job); return len(n) >= 1 and n == sorted(n) and len(set(n)) == len(n) and n == list(range(n[0], n[0] + len(n))) and [p["seq"] for p in job["parts"]] == list(range(len(n)))
