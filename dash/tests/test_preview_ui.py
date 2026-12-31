#!/usr/bin/env python3
"""Preview tab of the opt-in `preview` plugin, in a real browser: the tab exists with CCT_PLUGINS=preview; a bad port is refused in the tab; Open points the sandboxed iframe at
/preview/<port>/<path> and the dev server's page shows; the size buttons set the frame to desktop / tablet / phone. Fixtures only: a throwaway fake dev server on loopback."""
from _pageerr import page_errors
import _bootstrap  # noqa: F401  # isolate the host profile/DB before importing the app
import http.server, os, sys, threading, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["CCT_PLUGINS"] = "preview"
import app
import _t
check = _t.checker("gw", width=100, cut=230)


class Dev(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass

    def do_GET(self):
        body = b"<html><body><h1 id=hi>dev page " + self.path.encode() + b"</h1></body></html>"
        self.send_response(200); self.send_header("Content-Type", "text/html"); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)


dev = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Dev); threading.Thread(target=dev.serve_forever, daemon=True).start()
os.environ["CCT_PLUGIN_PREVIEW_PORTS"] = str(dev.server_address[1])
now = int(time.time())
app.CACHE["data"] = {"generated": now, "map_dir": "x", "counts": {}, "rows": []}; app.CACHE["t"] = time.time() + 10**9
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
B = f"http://127.0.0.1:{srv.server_address[1]}"
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip browser part: no playwright"); check.finish()
errs = []
box = "(()=>{const r=document.getElementById('pv-frame').getBoundingClientRect();return [Math.round(r.width),Math.round(r.height)]})()"
with sync_playwright() as p:
    br = p.chromium.launch(); pg = br.new_page(viewport={"width": 1400, "height": 900}); pg.on("pageerror", lambda e: errs.append(str(e)))
    pg.goto(B + "/"); pg.wait_for_selector('nav .tab[data-t="preview"]', timeout=30000)
    check("the Preview tab is in the nav (plugin enabled)", pg.inner_text('nav .tab[data-t="preview"]'), "Preview")
    pg.click('nav .tab[data-t="preview"]')
    check("the panel shows and the page URL follows", (pg.is_visible("#preview"), pg.url.endswith("/preview")), (True, True))
    pg.wait_for_function("document.getElementById('pv-msg').textContent.startsWith('open ports')")
    check("the opened port is offered and prefilled", pg.input_value("#pv-port"), str(dev.server_address[1]))
    pg.fill("#pv-port", "80"); pg.click("#pv-go")
    check("a port that is not opened is refused in the tab and loads nothing", (pg.inner_text("#pv-msg"), pg.get_attribute("#pv-frame", "src")), (f"open ports: {dev.server_address[1]}", None))
    pg.fill("#pv-port", str(dev.server_address[1])); pg.fill("#pv-path", "deep/x"); pg.press("#pv-port", "Enter")
    fr = pg.frame_locator("#pv-frame").locator("#hi")
    fr.wait_for(timeout=10000)
    check("Open shows the dev server's page through /preview/<port>/<path>", (fr.inner_text(), pg.get_attribute("#pv-frame", "src")), ("dev page /deep/x", f"/preview/{dev.server_address[1]}/deep/x"))
    check("the iframe is sandboxed", pg.get_attribute("#pv-frame", "sandbox"), "allow-scripts allow-forms")
    check("desktop: full width", pg.evaluate(box)[0] > 800, True)
    pg.click('#pv-sizes [data-size="phone"]')
    check("phone is 390 x 844 and its button is marked", (pg.evaluate(box), pg.evaluate("document.querySelector('#pv-sizes .on').dataset.size")), ([390, 844], "phone"))
    pg.click('#pv-sizes [data-size="tablet"]')
    check("tablet is 820 x 1180", pg.evaluate(box), [820, 1180])
    pg.click('#pv-sizes [data-size="desktop"]')
    check("desktop again fills the width", pg.evaluate(box)[0] > 800, True)
    pg.click("#pv-sizes")
    check("a click on the bar but not a button changes nothing", pg.evaluate("document.querySelector('#pv-sizes .on').dataset.size"), "desktop")
    pg.close(); br.close()
check("no page errors", page_errors(errs), [])
check.finish()
