#!/usr/bin/env python3
"""srv/cellframe.py: the joined noVNC, the frame's headers and, in a real Chromium, a picture from a stand-in for the cell.
Run: python3 tests/test_cellframe.py   (the browser part is skipped when playwright is missing)"""
import http.client
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
from http.server import ThreadingHTTPServer

import _bootstrap  # noqa: F401  isolate the host profile/DB before importing the app

here = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(here))
import app
from srv import cellframe as cf, cellroutes as cr

bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:100} -> {got!r}"[:260] + ("" if ok else f"   expected {want!r}"))
def why(call, *a):
    """The text of the ValueError `call` raises, or None."""
    try: call(*a)
    except ValueError as e: return str(e)

def wait(what, seconds=10):
    end = time.monotonic() + seconds
    while not what() and time.monotonic() < end: time.sleep(0.02)
    return bool(what())

# ---- the joiner
SRC = {
    "a/main.js": "import * as L from './log.js';\nimport Two from '../two.js';\nimport { one, big as BIG } from \"./log.js\";\nimport '../side.js';\nexport default class Main { go() { L.set(5); return [L.level, one(), BIG, new Two().n, globalThis.side]; } }\n",
    "a/log.js": "export let level = 1;\nexport function set(n) { level = n; }\nexport async function later() {}\nfunction one() { return 'one'; }\nconst big = 9;\nexport { one,\n big };\n",
    "two.js": "export default function Two() { this.n = 2; }\nexport const x = 1, y = 2;\n",
    "side.js": "globalThis.side = 'side';\nexport default { k: 1 };\n",
    "unused.js": "throw new Error('never');\n",
}
script = cf.join(SRC, "a/main.js")
check("only what is needed is joined", "never" in script, False)
node = shutil.which("node")
if node:
    r = subprocess.run([node, "-e", f"console.log(JSON.stringify(new ({script}.default)().go()))"], capture_output=True, text=True, timeout=20, check=False)
    check("the joined modules behave as modules: also a changed `let` is seen", (r.stdout.strip(), r.stderr), ('[5,"one",9,2,"side"]', ""))
for text in ("export * from './a.js';", "import a, { b } from './a.js';", "export = 1;", "  import x from './a.js';"):
    check(f"an unknown form is an error: {text}", why(cf.module, "p.js", text), "p.js: a kind of import or export this joiner does not know")

got = cf.files()
check("52 files of noVNC, as they were published", (len(got), "core/rfb.js" in got), (52, True))
check("... with their licences", all(os.path.getsize(os.path.join(cf.NOVNC, n)) for n in ("LICENSE.txt", "docs/LICENSE.MPL-2.0", "AUTHORS", "vendor/pako/LICENSE")))
tmp = tempfile.TemporaryDirectory(prefix="cellframe-"); copy = os.path.join(tmp.name, "novnc"); shutil.copytree(cf.NOVNC, copy)
real, cf.NOVNC = cf.NOVNC, copy
with open(os.path.join(copy, "core", "rfb.js"), "a") as fh: fh.write(" ")
check("one more byte and there is no page", why(cf.files), "the vendored noVNC is not the reviewed one"); cf.NOVNC = real
was, cf.CHANGES = cf.CHANGES, {"core/rfb.js": ("no such line", "")}
check("a change that does not fit is an error", why(cf.files), "core/rfb.js: the line to change is not there once"); cf.CHANGES = was
text, cf._text = cf._text, lambda n: "x</SCRIPT>"; cf.page.cache_clear()
check("a script that would end its element is an error", why(cf.page), "the script would end its own element"); cf._text = text; cf.page.cache_clear()

# ---- the answer
for host in ("a b", "", "x;y", "[::1]:80", "a:b", "a:123456", "a'b", "a/b", "a\n"):
    check(f"refused as a host: {host!r}", cf.answer(host)[0], 400)
code, head, body = cf.answer("dash.example:8787"); csp = head["Content-Security-Policy"]
check("the policy", re.sub(r"'sha256-[A-Za-z0-9+/=]{44}'", "HASH", csp), "default-src 'none'; script-src HASH; style-src HASH; connect-src ws://dash.example:8787/cellview/ws wss://dash.example:8787/cellview/ws; frame-ancestors http://dash.example:8787 https://dash.example:8787; base-uri 'none'; form-action 'none'; sandbox allow-scripts")
check("the other headers", (head["Referrer-Policy"], head["X-Content-Type-Options"], head["Cache-Control"]), ("no-referrer", "nosniff", "no-store"))
check("one script, one style, nothing from outside", (len(re.findall(rb"<script", body)), len(re.findall(rb"<style", body)), re.findall(rb"<(?:link|img|iframe)[ >]|\ssrc=", body)), (1, 1, []))

srv = ThreadingHTTPServer(("127.0.0.1", 0), app.H); srv.daemon_threads = True
threading.Thread(target=srv.serve_forever, daemon=True).start(); PORT = srv.server_address[1]
def get(path, **headers):
    c = http.client.HTTPConnection("127.0.0.1", PORT, timeout=15); c.request("GET", path, headers=headers); r = c.getresponse(); out = (r.status, dict(r.getheaders()), r.read()); c.close(); return out
r = get("/cellview/frame")
check("the dash serves it, and no second frame rule contradicts", (r[0], r[2] == body, "X-Frame-Options" in r[1]), (200, True, False))
check("... not to a strange host", get("/cellview/frame", Host="evil.example")[0], 403)

# ---- in a real browser: a parent page that hands over the ticket, and a cell that is one colour
try: from playwright.sync_api import sync_playwright
except ImportError: print("skip: no playwright"); srv.shutdown(); print("\nall passed" if not bad else f"\n{bad} FAILED"); sys.exit(1 if bad else 0)
KID, HEARD = os.path.join(tmp.name, "kid.py"), os.path.join(tmp.name, "heard")
def heard(): return open(HEARD, "rb").read() if os.path.exists(HEARD) else b""
def key(sym, down): return struct.pack(">BBxxI", 4, down, sym)
with open(KID, "w") as fh:
    fh.write('''import os, struct, sys
def rd(n):
    b = b""
    while len(b) < n:
        p = os.read(0, n - len(b))
        if not p: raise SystemExit
        b += p
    return b
def wr(b):
    while b: b = b[os.write(1, b):]
wr(b"RFB 003.008\\n"); rd(12); wr(b"\\1\\1"); rd(1); wr(bytes(4)); rd(1); wr(struct.pack(">HH16sI", 320, 240, bytes(16), 0)); rd(28)
n = 0
while True:
    kind = rd(1)[0]
    if kind != 3:
        with open(sys.argv[1], "ab") as f: f.write(bytes([kind]) + rd(7 if kind == 4 else 5))
        continue
    rd(9); n += 1
    wr(struct.pack(">BxHHHHHi", 0, 1, 0, 0, 320, 240, 0) + (bytes([200, 30, 60, 0]) if n < 3 else bytes([20, 160, 90, 0])) * (320 * 240))
''')
cr.cellbrowser.view_refusal = lambda *a: ""
cr.cellbrowser.view_argv = lambda *a: [sys.executable, "-I", KID, HEARD]
PARENT = """<!doctype html><body><script>
window.said=[]; window.ready=0;
window.show=ticket=>{const f=document.createElement('iframe');f.setAttribute('sandbox','allow-scripts');f.style='width:640px;height:480px;border:0';
 addEventListener('message',e=>{if(e.source!==f.contentWindow||e.data!=='cellview-ready')return;ready++;const p=e.ports[0];p.onmessage=m=>said.push(m.data);p.postMessage(ticket);});
 f.src='/cellview/frame';document.body.append(f);};
</script>"""
class Page(app.H):
    def do_GET(self):
        if self.path != "/parent": return super().do_GET()
        self.send_response(200); self.send_header("Content-Type", "text/html"); self.send_header("Content-Length", str(len(PARENT))); self.end_headers(); self.wfile.write(PARENT.encode())
srv.RequestHandlerClass = Page
SEEN = "(()=>{const c=document.querySelector('canvas');return c&&c.width===320?[...c.getContext('2d').getImageData(160,120,1,1).data].join():''})()"
with sync_playwright() as p:
    b = p.chromium.launch(); pg = b.new_page(); errors = []
    pg.on("console", lambda m: errors.append(m.text) if m.type == "error" else None); pg.on("pageerror", lambda e: errors.append(str(e)))
    def view(ticket):
        pg.goto(f"http://127.0.0.1:{PORT}/parent"); pg.evaluate("t=>show(t)", ticket); pg.wait_for_function("ready===1", timeout=15000)
        return next(f for f in pg.frames if f.url.endswith("/cellview/frame"))
    fr = view(cr.TICKETS.make(("acme", "f1"), "127.0.0.1"))
    check("the cell's picture is on the canvas", wait(lambda: fr.evaluate(SEEN) == "200,30,60,255"))   # the page forbids eval: no wait_for_function in it
    check("... and follows the cell", wait(lambda: fr.evaluate(SEEN) == "20,160,90,255"))
    check("the frame's origin is opaque", fr.evaluate("self.origin"), "null")
    check("it cannot reach its parent", fr.evaluate("(()=>{try{return parent.document.title}catch(e){return e.name}})()"), "SecurityError")
    check("... nor the dash", fr.evaluate("fetch('/api/state').then(()=>'yes',()=>'no')"), "no")
    pg.mouse.click(200, 200); pg.keyboard.type("abc")
    pg.wait_for_timeout(400); check("watch: noVNC and the bridge let no key and no click through", (fr.evaluate("getComputedStyle(document.querySelector('canvas')).cursor"), heard()), ("none", b""))
    check("nothing was said to the parent so far", pg.evaluate("said"), [])
    check("only its own rules were broken, by the test itself", [e for e in errors if "Content Security Policy" not in e and "Refused to connect" not in e and "violates" not in e], [])
    pg.evaluate("document.querySelector('iframe').remove()")
    check("a frame that is removed ends its view", wait(lambda: not cr.SLOTS._cells))
    fr = view(cr.TICKETS.make(("acme", "f1"), "127.0.0.1", "control"))
    check("control: the picture is there", wait(lambda: fr.evaluate(SEEN) != ""))
    pg.mouse.move(328, 248); pg.mouse.down(); pg.mouse.up(); pg.keyboard.press("a"); pg.keyboard.down("Control")
    free, press, let = struct.pack(">BBHH", 5, 0, 319, 239), b"\5\1", key(0x61, 1) + key(0x61, 0) + key(0xFFE3, 1)
    check("... first the buttons are freed, then the click and the keys arrive", (wait(lambda: let in heard()), heard().startswith(free), press in heard()), (True, True, True))
    check("... the human sees where the pointer is", fr.evaluate("getComputedStyle(document.querySelector('canvas')).cursor"), "crosshair")
    pg.evaluate("document.querySelector('iframe').remove()")
    check("... a key that is down when the frame goes away is let go", (wait(lambda: not cr.SLOTS._cells), key(0xFFE3, 0) in heard()), (True, True)); pg.keyboard.up("Control")
    fr = view("wrong"); pg.wait_for_function("said.length===1", timeout=15000)
    check("a wrong ticket: the reason in the frame, one word to the parent", (fr.locator("#say").inner_text(), pg.evaluate("said")), ("this view is not open: ask for a new one", ["end"]))
    b.close()
srv.shutdown(); tmp.cleanup()
print("\nall passed" if not bad else f"\n{bad} FAILED"); sys.exit(1 if bad else 0)
