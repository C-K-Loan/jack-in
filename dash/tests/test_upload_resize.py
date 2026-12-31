#!/usr/bin/env python3
"""Chat image upload: a phone-size photo is shrunk in the browser before /api/upload (no more HTTP 413), small PNGs go up untouched,
a server refusal shows a readable error and the typed message stays. Chromium desktop + WebKit iPhone/iPad."""
import _bootstrap  # noqa: F401  (sandbox paths and HOME)
from _port import free_port
from _pageerr import page_errors
import base64, json, os, subprocess, sys, time, urllib.request
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip browser part: no playwright"); sys.exit(0)
D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
bad = 0
def check(label, ok, extra=""):
    global bad
    bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label}" + ("" if ok else f"   {extra}"))
PORT = free_port()
MK = """async(w,h,type,q)=>{const cv=document.createElement('canvas');cv.width=w;cv.height=h;const cx=cv.getContext('2d');
  const id=cx.createImageData(w,h),buf=new Uint8Array(65536);
  for(let o=0;o<id.data.length;o+=65536){crypto.getRandomValues(buf);id.data.set(buf.subarray(0,Math.min(65536,id.data.length-o)),o)}
  for(let i=3;i<id.data.length;i+=4)id.data[i]=255;cx.putImageData(id,0,0);
  const b=await new Promise(ok=>cv.toBlob(ok,type,q));window.__f=new File([b],type==='image/png'?'a.png':'a.jpg',{type});return b.size}"""
RUN = """async()=>{const t=document.querySelector('#tt');const c=CH.get('x');c.ta.value='my typed message';await attachImage('x',window.__f);
  return {res:c.res.textContent,cls:c.res.className,ta:c.ta.value,atts:(c.atts||[]).map(a=>a.path),phone:matchMedia('(max-width:760px)').matches}}"""
srv = subprocess.Popen([sys.executable, f"{D}/fixture.py", "--port", str(PORT)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
def probe(name, pw_launch, ctx_kw):
    b = pw_launch(); pg = b.new_context(**ctx_kw).new_page(); errs = []; ups = []
    pg.on("pageerror", lambda e: errs.append(str(e)))
    mode = {"status": 200}
    def up(r):
        ups.append(len(json.loads(r.request.post_data)["data"]) * 3 // 4)
        if mode["status"] == 200:
            r.fulfill(status=200, content_type="application/json", body=json.dumps({"ok": True, "path": "/tmp/x.jpg", "bytes": ups[-1]}))
        else:
            r.fulfill(status=413, content_type="text/plain", body="Request Entity Too Large")
    pg.route("**/api/upload", up)
    pg.goto(f"http://127.0.0.1:{PORT}/"); pg.wait_for_function("typeof openChat==='function'")
    pg.evaluate("""()=>{const t=document.createElement('table');t.id='tt';document.body.prepend(t);t.appendChild(openChat('x'))}""")
    pg.wait_for_selector("#tt .cwlog", timeout=15000)
    big = pg.evaluate(f"({MK})(4000,3000,'image/jpeg',0.97)")
    check(f"{name}: synthetic 12 MP photo is over the old 8 MB cap ({big // 1048576} MB)", big > 8 * 1048576, big)
    r = pg.evaluate(RUN)
    check(f"{name}: photo uploads ok", r["cls"].endswith("ok"), r)
    check(f"{name}: uploaded bytes are far below 8 MB ({ups[-1] // 1024} KB)", 0 < ups[-1] < 4 * 1048576, ups)
    check(f"{name}: typed text kept and the path added (phone: the path is a hidden attachment chip, not text)", r["ta"].startswith("my typed message") and (("[screenshot: /tmp/x.jpg]" not in r["ta"] and r["atts"] == ["/tmp/x.jpg"]) if r["phone"] else "[screenshot: /tmp/x.jpg]" in r["ta"]), r)
    dims = pg.evaluate("""async()=>{const f=await shrinkImage(window.__f);const b=await createImageBitmap(f);return [b.width,b.height,f.type]}""")
    check(f"{name}: longest side capped at 2560 and JPEG", max(dims[:2]) == 2560 and dims[2] == "image/jpeg", dims)
    # a small PNG screenshot goes up byte for byte
    pg.evaluate(f"({MK})(200,150,'image/png')")
    same = pg.evaluate("async()=>{const f=window.__f;return (await shrinkImage(f))===f}")
    check(f"{name}: a small PNG is left untouched", same)
    # an unreadable file that is small is passed through; a HEIC that cannot be decoded gets a clear message
    pg.evaluate("window.__f=new File([new Uint8Array([1,2,3,4])],'x.heic',{type:'image/heic'})")
    r = pg.evaluate(RUN)
    check(f"{name}: undecodable HEIC: clear message, text kept", "HEIC" in r["res"] and r["ta"] == "my typed message" and r["cls"].endswith("bad"), r)
    # server refusal (bare 413) -> readable text, message kept
    mode["status"] = 413; pg.evaluate(f"({MK})(300,200,'image/png')")
    r = pg.evaluate(RUN)
    check(f"{name}: a server 413 says why and keeps the message", "too large" in r["res"] and r["ta"] == "my typed message", r)
    check(f"{name}: no page errors", not page_errors(errs), page_errors(errs)[:3])
    b.close()
try:
    for _ in range(60):
        try: urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/sessions", timeout=1); break
        except Exception: time.sleep(0.2)
    with sync_playwright() as p:
        probe("chromium desktop", p.chromium.launch, {"viewport": {"width": 1300, "height": 900}})
        for dev in ("iPhone 15", "iPad (gen 7)"):
            probe("webkit " + dev, p.webkit.launch, dict(p.devices[dev]))
finally:
    srv.terminate()
sys.exit(1 if bad else 0)
