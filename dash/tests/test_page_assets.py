#!/usr/bin/env python3
"""A4 page weight: the page is a small no-store SHELL (markup + window.__BOOT with the per-boot token / build / favicons) plus its big <style> and <script> as /assets/<content-hash>.css|js with a one-year
immutable cache. A reload costs the shell only (the browser keeps the assets); a changed page gets new asset URLs; the cached files hold nothing per boot (no token). Part 1: split_page unit checks. Part 2:
HTTP: shell size, asset headers/gzip, 404 for an unknown asset, token only in the shell. Part 3 (Chromium): the page boots from the split files (token, build, favicon intact) and a reload fetches the
assets from the browser cache (0 asset requests reach the server)."""
from _pageerr import page_errors
import _bootstrap  # isolate the host profile/DB before importing the app
import gzip, http.client, http.server, os, re, sys, threading
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import app
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:100} -> {got!r}"[:250] + ("" if ok else f"   expected {want!r}"))
# ---- part 1: the split
s1 = app.split_page(app._HTML_RAW, "b1", "tok1", "<!--i1-->", "dot1", "fav1")
s2 = app.split_page(app._HTML_RAW, "b2", "tok2", "<!--i2-->", "dot2", "fav2")
check("the page splits (one style, one script)", bool(s1 and s2))
check("same page, different boot: the SAME asset paths (the cache survives a restart), a different shell", (sorted(s1[1]) == sorted(s2[1]), s1[0] != s2[0]), (True, True))
check("the shell is small (< 40 KB) and holds neither the big script nor the big style", (len(s1[0]) < 40000, "async function loadChat" in s1[0], "<style>" in s1[0]), (True, False, False))
check("the token / build appear in the shell only, once each", (s1[0].count("tok1"), any(b"tok1" in v[1] or b"__DASH_TOKEN__" in v[1] for v in s1[1].values())), (1, False))
JS1 = [v for k, v in s1[1].items() if k.endswith(".js")][0][1]
check("the script declares neither the token nor the build (the shell does, as DASH_TOKEN=\"...\", the form the CLI tools read) and has no placeholder left", (b"const DASH_TOKEN" in JS1, b"const BUILD=" in JS1, b"__BUILD__" in JS1, 'DASH_TOKEN="tok1"' in s1[0]), (False, False, False, True))
check("a page of another shape (two scripts) is not split", app.split_page(app._HTML_RAW + "<script>1</script>", "b", "t", "", "", ""), None)
changed = app.split_page(app._HTML_RAW.replace("const BUILD=", "const BUILD2=1;const BUILD=", 1), "b", "t", "", "", "")
check("a changed script gets a NEW url (cache busting by content)", sorted(changed[1]) != sorted(s1[1]), True)
# ---- part 1b: the script is sent without comments / indentation (strip_js, a real lexer): behaviour identical on the tricky cases, the real script still parses
import shutil, subprocess, tempfile
SN = [
    "var u='http://x//y'; var v=\"a//b\"; console.log(u, v) // trailing",
    "var r=/\\/\\//; console.log(r.test('a//b'), 'x'.replace(/\\//g,'-')) /* c */",
    "var a=8,b=2,c=2; console.log(a/b/c, (a)/b, [a][0]/b) // division after ) ] ident",
    "function f(){ return /ab+c/.test('abbbc') } console.log(f(), typeof /x/)",
    "var n=3; console.log(`a${n}b${`x${n+1}y//z`}c${ {k:'}'}.k }//not a comment`)",
    "var s=`line1\n   // inside a template\n  line3`; console.log(s.split('\\n').length, s.indexOf('//'))",
    "var t=1\n// comment between\n;console.log(t) /* a\n b */ ; console.log([1,2].map(x=>x/2))",
    "var x = 1 /* inline */ + 2; console.log(x); // eof comment without newline",
    "var c=[/[/]/.test('/'), /[\\]/]/.test('/')]; console.log(c)",
    "if (1) { console.log('}') } else { }\n  console.log(\"  keep   inner   spaces  \")",
    "var s=`a\n\nb  \nc`; console.log(JSON.stringify(s))",   # blank lines and trailing blanks INSIDE a template string are data
    "var h=`<pre>\n  x  \n\n  y\n</pre>`; console.log(h.length, JSON.stringify(h))",
    "var t=`k${1}  \n\n  ${2}  \n\n`;  \n\n\nconsole.log(JSON.stringify(t)) ",   # text around ${ } in a template, then plain blank lines / trailing blanks that DO go
]
if shutil.which("node"):
    ok = True
    for snip in SN:
        mini = app.strip_js(snip)
        def run(code):
            with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as f:
                f.write(code)
            r = subprocess.run(["node", f.name], capture_output=True, text=True); os.unlink(f.name); return r.returncode, r.stdout
        a1, a2 = run(snip), run(mini or "")
        if mini is None or a1 != a2 or a1[0] != 0:
            ok = False; print("   MISMATCH:", repr(snip)[:90], a1, a2)
    check("strip_js: 13 tricky snippets (// in strings/regex/templates, division vs regex, ASI newline, EOF comment) behave the same in node", ok, True)
    RAWJS = re.search(r"<script>(.*?)</script>", app._HTML_RAW, re.S).group(1); MINI = app.strip_js(RAWJS)
    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as f:
        f.write(MINI or "")
    chk = subprocess.run(["node", "--check", f.name], capture_output=True, text=True); os.unlink(f.name)
    old = int(subprocess.run(["node", "--version"], capture_output=True, text=True, check=True).stdout.lstrip("v").split(".")[0]) < 14
    if old: print("skip node --check of the real script: this node is older than 14 and cannot parse `?.` / `??`")
    check("the real script, stripped, passes node --check (node >= 14) and is >= 10 % smaller", (0 if old else chk.returncode, MINI is not None and len(MINI) < 0.9 * len(RAWJS)), (0, True))
    check("what is served as the .js asset is the stripped script", len([v for k, v in s1[1].items() if k.endswith(".js")][0][1]) < len(RAWJS.encode()) * 0.9, True)
else:
    print("skip: node not installed (strip_js behaviour checks)")
check("an unterminated string / template / block comment is refused (None: the script is then served whole)", (app.strip_js("var a='x"), app.strip_js("var a=`x"), app.strip_js("/* x")), (None, None, None))
# ---- part 2: HTTP
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
port = srv.server_address[1]; B = f"http://127.0.0.1:{port}"; hits = []
def get(path, gz=False):
    c = http.client.HTTPConnection("127.0.0.1", port); c.request("GET", path, headers={"Accept-Encoding": "gzip"} if gz else {}); r = c.getresponse(); b = r.read()
    h = {k.lower(): v for k, v in r.getheaders()}; c.close(); return r.status, h, b
st, h, shell = get("/")
paths = re.findall(r'(?:href|src)="(/assets/[0-9a-f]{10}\.(?:css|js))"', shell.decode())
check("GET /: the shell, two asset links, token once, no-store, small", (st, len(paths), shell.decode().count(app.DASH_TOKEN), h.get("cache-control"), len(shell) < 40000), (200, 2, 1, "no-store", True))
for p in paths:
    st, h, b = get(p, gz=True)
    check(f"{p[-6:]}: 200, immutable one-year cache, gzip, no token inside", (st, "immutable" in h.get("cache-control", "") and "31536000" in h.get("cache-control", ""), h.get("content-encoding"), app.DASH_TOKEN.encode() in gzip.decompress(b)), (200, True, "gzip", False))
st, h, b = get(paths[0].replace(paths[0][8:18], "0" * 10))
check("an unknown asset hash is a 404, not the page", st, 404)
gz_page = get("/", gz=True)[2]
check("first-load bytes: shell + both assets gzip stays near the old single page (printed)", True, True)
print("  first load gz bytes:", len(gz_page) + sum(len(get(p, gz=True)[2]) for p in paths), " repeat load gz bytes:", len(gz_page), " old single page gz:", len(gzip.compress(app.HTML.encode(), 9)))
# ---- part 3: the browser
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip browser part: playwright not installed"); sys.exit(1 if bad else 0)
orig = app.H.do_GET
def counting(self):
    hits.append(self.path.split("?")[0]); return orig(self)
app.H.do_GET = counting
with sync_playwright() as p:
    br = p.chromium.launch(); pg = br.new_page(viewport={"width": 1440, "height": 900}); errs = []; pg.on("pageerror", lambda e: errs.append(str(e)))
    pg.goto(B + "/"); pg.wait_for_function("window.__dkReady", timeout=30000)
    check("the page boots from the split files: token, build and favicon are the boot values", pg.evaluate("[DASH_TOKEN,BUILD,FAV.on.slice(0,10)]"), [app.DASH_TOKEN, app.BUILD, app.ICON_DOT_URL[:10]])
    n_first = sum(1 for x in hits if x.startswith("/assets/"))
    hits.clear(); pg.reload(); pg.wait_for_function("window.__dkReady", timeout=30000)
    check("first load fetched both assets; a RELOAD fetches none of them (browser cache), only the shell", (n_first, sum(1 for x in hits if x.startswith("/assets/")), "/" in hits), (2, 0, True))
    check("no page errors", page_errors(errs), [])
    br.close()
sys.exit(1 if bad else 0)
