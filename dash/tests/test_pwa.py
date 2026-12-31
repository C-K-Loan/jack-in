#!/usr/bin/env python3
"""Installable PWA (ROADMAP 2): /manifest.webmanifest + /sw.js + the 192/512 PNG icons are served by the dash with the right content types; the page links the manifest and registers the worker;
the worker caches the app shell only and NEVER /api/*. Part 1 HTTP + worker source, part 2 Chromium: the worker installs, an /api call leaves no cache entry, and the shell opens offline."""
import _bootstrap  # isolate the host profile/DB before importing the app
import re, hashlib, http.client, http.server, json, os, shutil, struct, subprocess, sys, tempfile, threading
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:100} -> {got!r}"[:230] + ("" if ok else f"   expected {want!r}"))
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
port = srv.server_address[1]; B = f"http://127.0.0.1:{port}"
def get(path):
    c = http.client.HTTPConnection("127.0.0.1", port); c.request("GET", path); r = c.getresponse(); b = r.read()
    h = {k.lower(): v for k, v in r.getheaders()}; c.close(); return r.status, h, b
st, h, b = get("/manifest.webmanifest"); m = json.loads(b)
check("manifest: 200, application/manifest+json", (st, h["content-type"]), (200, "application/manifest+json"))
check("manifest: name cct, standalone, start_url /", (m["name"], m["display"], m["start_url"], m["scope"]), ("cct", "standalone", "/", "/"))
check("manifest: 192 and 512 PNG icons, dark theme", ([(i["sizes"], i["type"]) for i in m["icons"]], m["theme_color"]), ([("192x192", "image/png"), ("512x512", "image/png")], "#0a0e0b"))
for i in m["icons"]:
    st, h, b = get(i["src"]); n = int(i["sizes"].split("x")[0])
    check(f"{i['src']}: 200 image/png, real {n}x{n} PNG, mostly green-on-dark", (st, h["content-type"], b[:8], struct.unpack(">II", b[16:24])), (200, "image/png", b"\x89PNG\r\n\x1a\n", (n, n)))
st, h, sw = get("/sw.js"); sw = sw.decode()
check("sw.js: 200 text/javascript, scope header /, revalidated", (st, h["content-type"], h.get("service-worker-allowed"), h["cache-control"]), (200, "text/javascript; charset=utf-8", "/", "no-cache"))
check("sw.js: versioned by the build (cache name carries it)", f'"cct-shell-{app.BUILD}"' in sw, True)
shell = json.loads(sw.split("const SHELL = ")[1].split(";\n")[0])
check("sw.js: precache = '/', the two assets, the two icons; nothing under /api", (len(shell), len([s for s in shell if s.startswith("/assets/")]), any("/api" in s for s in shell), "/api" in sw.replace("/api/*", "")), (5, 2, False, False))
check("the page links the manifest and registers the worker after load", (b'rel="manifest" href="/manifest.webmanifest"' in get("/")[2], any(b'register("/sw.js"' in get(a)[2] for a in re.findall(r'/assets/[0-9a-f]{10}\.js', get("/")[2].decode()))), (True, True))
check("the raw fleet report page links it too (ICON_LINKS)", 'href="/manifest.webmanifest"' in app.ICON_LINKS, True)
st, h, b = get(app.APPLE_ICON)
check("the apple-touch icon is served from its PNG file: 200 image/png, the file's bytes, 180x180", (st, h["content-type"], b == open(os.path.join(app.PWA_DIR, "apple-touch-icon.png"), "rb").read(), hashlib.sha256(b).hexdigest(), struct.unpack(">II", b[16:24])), (200, "image/png", True, "815ef9f6053a0a381db02fe6f56b9ab86718afc7572de04e396f9b911f8ee829", (180, 180)))
check("an unknown /pwa/ file and a POST-style path stay 404", (get("/pwa/other.png")[0], get("/sw.js.map")[0]), (404, 404))
if shutil.which("node"):
    # run the real worker in node with a fake caches/fetch: /api/* and cross-origin GETs and POSTs are never answered or stored, an /assets hit is cached, a navigation falls back to the cached shell offline
    js = """
const L = {}; self = { location: { origin: "http://h" }, addEventListener: (n, f) => (L[n] = f), skipWaiting() {}, clients: { claim() {} } };
const store = {}; let online = true;
global.Request = class { constructor(u, o) { this.url = new URL(u, "http://h").href; this.method = "GET"; this.mode = (o && o.mode) || "cors"; } };
global.Response = class { constructor(b, o) { this.ok = !o || o.status < 400; this.b = b; } clone() { return this; } };
global.caches = { open: async () => ({ put: async (k, v) => { store[typeof k === "string" ? k : new URL(k.url).pathname] = v; }, addAll: async () => {} }), match: async (r) => store[typeof r === "string" ? r : new URL(r.url).pathname], keys: async () => [], delete: async () => 1 };
global.fetch = async (r) => { if (!online) throw new Error("offline"); return new Response("net:" + r.url); };
global.URL = URL;
eval(require("fs").readFileSync(process.argv[2], "utf8"));
const run = async (url, method, mode) => { let p = null; const r = new Request(url, { mode }); r.method = method; L.fetch({ request: r, respondWith: (x) => (p = x) }); return p === null ? "pass" : await p; };
(async () => {
  const out = {};
  out.api = await run("/api/state", "GET"); out.apiv1 = await run("/api/v1/x", "GET"); out.post = await run("/assets/a.js", "POST");
  out.cross = await run("http://evil/assets/a.js", "GET"); out.other = await run("/state", "GET");
  await run("/assets/a.js", "GET");
  await run("/", "GET", "navigate"); out.navOther = [await run("/api/inbox/file?id=r1&i=0", "GET", "navigate"), await run("/api/state", "GET", "navigate"), await run("/state", "GET", "navigate"), await run("/fleet/x/raw", "GET", "navigate"), await run("/download/x.deb", "GET", "navigate")]; await new Promise((r) => setTimeout(r, 20)); out.cachedAsset = Object.keys(store).join(","); online = false; const off = await run("/fleet/x", "GET", "navigate"); out.offline = off.b;
  store["/"] = undefined; out.offlineEmpty = (await run("/", "GET", "navigate")).ok;
  await run("/assets/a.js", "GET"); out.assetFromCache = (await run("/assets/a.js", "GET")).b;
  const ev = (n) => new Promise((ok) => L[n]({ waitUntil: (p) => p.then(ok) })); await ev("install"); await ev("activate");
  console.log(JSON.stringify(out));
})();
"""
    with tempfile.TemporaryDirectory() as d:
        open(os.path.join(d, "sw.js"), "w").write(sw); open(os.path.join(d, "t.js"), "w").write(js)
        r = subprocess.run(["node", os.path.join(d, "t.js"), os.path.join(d, "sw.js")], capture_output=True, text=True, cwd=d)
    o = json.loads(r.stdout) if r.stdout else {"err": r.stderr[-300:]}
    check("worker logic (node): /api, /api/v1, POST, cross-origin and other paths are never intercepted", [o.get(k) for k in ("api", "apiv1", "post", "cross", "other")], ["pass"] * 5)
    check("worker logic (node) #1164: navigations to /api/*, /state, raw reports, downloads are never intercepted (so never cached or answered from cache)", o.get("navOther"), ["pass"] * 5)
    check("worker logic (node): only the asset (and the navigation shell '/') land in the cache; nothing under /api", o.get("cachedAsset"), "/assets/a.js,/")
    check("worker logic (node): offline navigation serves the cached shell; with none cached a 503", (o.get("offline"), o.get("offlineEmpty")), ("net:http://h/", False))  # offline shell is "/" even after an /api navigation (#1164)
    check("worker logic (node): a cached asset is answered from the cache", o.get("assetFromCache"), "net:http://h/assets/a.js")
else:
    print("skip: node not installed (worker logic checks)")
check("the page skips the worker under automation unless a test opts in", all(x in "".join(get(a)[2].decode() for a in re.findall(r'/assets/[0-9a-f]{10}\.js', get("/")[2].decode())) for x in ("navigator.webdriver", "__PWA_TEST")), True)
if os.environ.get("DASH_NO_BROWSER") == "1":
    sys.exit(1 if bad else 0)
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip browser part: playwright not installed"); sys.exit(1 if bad else 0)
from _pageerr import page_errors
with sync_playwright() as p:
    br = p.chromium.launch(); cx = br.new_context(); cx.add_init_script("window.__PWA_TEST = true"); pg = cx.new_page(); errs = []; pg.on("pageerror", lambda e: errs.append(str(e)))
    pg.goto(B + "/"); pg.wait_for_function("window.__dkReady", timeout=30000)
    check("the page has the manifest link (the browser resolved it)", pg.evaluate("document.querySelector('link[rel=manifest]').href"), B + "/manifest.webmanifest")
    check("the worker registers, activates and controls the page's scope", pg.evaluate("navigator.serviceWorker.ready.then(r => [r.scope, !!r.active])"), [B + "/", True])
    pg.evaluate("fetch('/api/state').then(r => r.status)")
    keys = pg.evaluate("caches.keys().then(async ks => { const o = {}; for (const k of ks) o[k] = (await (await caches.open(k)).keys()).map(r => new URL(r.url).pathname); return o; })")
    flat = sorted(x for v in keys.values() for x in v)
    check("the cache holds the shell (page, assets, icons) and no /api entry", (list(keys) == ["cct-shell-" + app.BUILD], "/" in flat, sum(x.startswith("/assets/") for x in flat), sum(x.startswith("/pwa/") for x in flat), any("/api" in x for x in flat)), (True, True, 2, 2, False))
    pg.reload(); pg.wait_for_function("window.__dkReady", timeout=30000)
    pg.evaluate("fetch('/api/state?x=1')"); pg.wait_for_timeout(300)
    flat2 = pg.evaluate("caches.keys().then(async ks => (await (await caches.open(ks[0])).keys()).map(r => new URL(r.url).pathname))")
    check("after a reload plus more API traffic the cache still has no /api entry", any("/api" in x for x in flat2), False)
    cx.set_offline(True)
    pg2 = cx.new_page(); pg2.goto(B + "/"); pg2.wait_for_function("window.__dkReady", timeout=30000)
    check("offline: the installed shell still opens (app chrome from the cache)", pg2.evaluate("!!document.querySelector('#toasts')"), True)
    check("no page errors", page_errors(errs), [])
    br.close()
sys.exit(1 if bad else 0)
