#!/usr/bin/env python3
"""Fleet icons as default avatars (USER 12-05): static/fleet-icons/<fleet>.svg + org-<folder>.svg served at /fleet-icons/<name>.svg (+ /api/fleet-icons lists them); the page picks fleet -> parent fleet (fleet_parents, else the
name without its last -word) -> org -> initials, and uses it for Recent chats rows, chat headers and cards; an icon that fails to load falls back to the initials. House style is checked on every file."""
from _port import free_port
from _pageerr import page_errors
import _bootstrap  # isolate the host profile/DB before importing the app
import json, os, re, subprocess, sys, time, urllib.error, urllib.request
import xml.etree.ElementTree as ET
D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ICONS = os.path.join(D, "static", "fleet-icons")
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip: no playwright"); sys.exit(0)
import _check
from _check import check
files = sorted(f for f in os.listdir(ICONS) if f.endswith(".svg"))
check("there is an icon set, with the product's own fleet and org icon", {"cct.svg", "org-cct.svg"} <= set(files), files[:5])
badf = []
for f in files:
    raw = open(os.path.join(ICONS, f), "rb").read()
    try:
        root = ET.fromstring(raw)
    except ET.ParseError as e:
        badf.append((f, "xml", str(e))); continue
    txt = raw.decode()
    if not (root.tag.endswith("svg") and root.get("viewBox") == "0 0 32 32" and len(raw) < 4000 and not re.search(r"<script|<image|href=|<text|onload", txt) and "#0d1110" in txt and re.fullmatch(r"[a-z0-9][a-z0-9._-]*\.svg", f)):
        badf.append((f, "style", len(raw)))
check("every icon is valid XML, a 32x32 viewBox, < 4 KB, the dark #0d1110 tile, no script / image / link / text", not badf, badf[:5])
PORT = free_port()
srv = subprocess.Popen([sys.executable, f"{D}/fixture.py", "--port", str(PORT)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
B = f"http://127.0.0.1:{PORT}"
def get(path):
    try:
        r = urllib.request.urlopen(B + path, timeout=10); return r.status, r.headers.get("Content-Type"), r.read(), r.headers.get("Cache-Control")
    except urllib.error.HTTPError as e:
        return e.code, e.headers.get("Content-Type"), b"", None
try:
    for _ in range(60):
        try: urllib.request.urlopen(B + "/api/sessions", timeout=1); break
        except Exception: time.sleep(0.2)
    st, ct, body, cc = get("/fleet-icons/org-cct.svg")
    check("GET /fleet-icons/<name>.svg serves the file as image/svg+xml with a cache header", st == 200 and ct == "image/svg+xml" and body == open(os.path.join(ICONS, "org-cct.svg"), "rb").read() and "max-age" in (cc or ""), (st, ct, cc))
    check("an unknown icon is a 404", get("/fleet-icons/no-such-fleet.svg")[0] == 404)
    check("path tricks are refused (traversal, encoded slash, other extensions)", all(get(p)[0] != 200 for p in ("/fleet-icons/..%2fapp.py", "/fleet-icons/../app.py", "/fleet-icons/org-cct.png", "/fleet-icons/.svg", "/fleet-icons/A.svg")))
    st, ct, body, cc = get("/api/fleet-icons")
    check("/api/fleet-icons lists every file (without .svg)", st == 200 and json.loads(body)["icons"] == sorted(f[:-4] for f in files), (st, len(json.loads(body)["icons"]) if st == 200 else 0))
    names = []
    def dock_route(r):
        rec = [{"name": n, "ts": 1780000000 - i, "last": {"role": "assistant", "text": "hi", "ts": 1780000000 - i}, "unread": 0, "sendq": 0, "queued": 0} for i, n in enumerate(names)]
        if r.request.method == "POST": return r.fulfill(status=200, content_type="application/json", body=json.dumps({"ok": True, "recent": rec, "stuck": {}, "seen": {}, "rev": 1}))
        r.fulfill(status=200, content_type="application/json", body=json.dumps({"open": [], "min": [], "expanded": True, "rev": 1, "stuck": {}, "seen": {}, "recent": rec}))
    def chat_route(r):
        nm = r.request.url.split("name=")[-1].split("&")[0]
        r.fulfill(status=200, content_type="application/json", body=json.dumps({"name": nm, "engine": "claude", "live": True, "can_send": True, "state": None, "source": "transcript", "file": "f", "rolled": False, "mtime": 1, "rev": "r", "token": "t", "items": [], "more": False, "capped": False, "limit": 150, "live_now": None}))
    def run(pg, label, phone):
        pg.goto(B + "/"); pg.wait_for_function("window.__dkReady && rows.length>2 && FI.icons.size>0", timeout=30000)
        if not names:
            names.extend(pg.evaluate("rows.filter(r=>!r.junk&&r.fleet).slice(0,3).map(r=>r.name)")); pg.reload(); pg.wait_for_function("window.__dkReady && rows.length>2 && FI.icons.size>0", timeout=30000)
        check(f"{label}: the page loaded the icon list", pg.evaluate("FI.icons.size") == len(files), pg.evaluate("FI.icons.size"))
        # the fallback chain, on a controlled icon set
        pg.evaluate("FI.icons=new Set(['web-app','cct','org-cct','alpha','sub-icon']);FI.par={'child-x':'cct'};FI.folder={'CCT':'cct','NoIcon':'zzz'};ORGMAP.set('orphan-fleet','CCT');ORGMAP.set('orphan2','NoIcon')")
        chain = pg.evaluate("""[fiFleet('web-app'),fiFleet('web-app-mobile'),fiFleet('cct-bench-runs'),fiFleet('child-x'),fiFleet('orphan-fleet'),fiFleet('orphan2'),fiFleet('nothing-known'),fiFleet(''),fiFleet('~untagged:x'),fiFleet('sub-icon-extra-deep')]""")
        check(f"{label}: chain: own icon / sub-fleet -> parent by name / ... -> parent from fleet_parents / org icon / org without icon -> '' (initials) / nothing / untagged",
              chain == ["web-app", "web-app", "cct", "cct", "org-cct", "", "", "", "", "sub-icon"], chain)
        # rows and headers use the icon of the agent's fleet
        pg.evaluate("fiRefresh()")
        if phone: pg.wait_for_selector("#dock .dkrow", timeout=10000)
        else:
            pg.wait_for_selector("#dock .dkpill"); pg.click("#dock .dkpill"); pg.wait_for_selector("#dock .dkrow", timeout=10000)
        fleet0 = pg.evaluate(f"rows.find(r=>r.name==={names[0]!r}).fleet")
        pg.evaluate(f"FI.icons=new Set(['cct','org-cct']);FI.par={{{fleet0!r}:'cct'}};fiRefresh()"); pg.wait_for_timeout(300)   # (a real file: the fixture fleet is a sub-fleet of cct)
        src = pg.evaluate("n=>{const e=document.querySelector('#dock .dkrow[data-dk=\"'+n+'\"] .dkav img');return e&&e.getAttribute('src')}", names[0])
        check(f"{label}: a Recent chats row shows its fleet's icon as the avatar (state dot kept)", src == "/fleet-icons/cct.svg" and pg.evaluate("n=>!!document.querySelector('#dock .dkrow[data-dk=\"'+n+'\"] .dkav i')", names[0]), (src, fleet0, pg.evaluate("n=>{const e=document.querySelector('#dock .dkrow');return e?e.outerHTML.slice(0,300):'no row'}", names[0]), pg.evaluate("[...FI.icons]")))
        if os.environ.get("SHOTS"): os.makedirs(os.environ["SHOTS"], exist_ok=True); pg.screenshot(path=os.path.join(os.environ["SHOTS"], f"icons-{label.split()[0]}.png"))
        try: pg.wait_for_function("(()=>{const e=document.querySelector('#dock .dkrow .dkav img');return !!e&&e.complete&&e.naturalWidth>0})()", timeout=8000)   # (lazy image: under load it lands late)
        except Exception: pass
        ok = pg.evaluate("(()=>{const e=document.querySelector('#dock .dkrow .dkav img');return e&&e.complete&&e.naturalWidth>0&&e.getBoundingClientRect().width>=30})()")
        check(f"{label}: ... and it rendered (loaded, >= 30 px)", ok)
        pg.evaluate(f"openFullChat({names[0]!r},'')"); pg.wait_for_selector(".cw.full .cwav", timeout=15000); pg.wait_for_timeout(500)
        check(f"{label}: the chat header shows the same icon", pg.evaluate("(document.querySelector('.cw.full .cwav img')||{getAttribute:()=>null}).getAttribute('src')") == "/fleet-icons/cct.svg")
        pg.evaluate("leaveFull()"); pg.wait_for_timeout(300)
        # a file that fails to load falls back to the initials
        pg.evaluate("n=>{FI.icons=new Set(['missing-icon-x']);FI.par={[rows.find(r=>r.name===n).fleet]:'missing-icon-x'};FI.sig='';DK.lhtml=null;dkRender()}", names[0]); pg.wait_for_timeout(800)   # a name with no file behind it: the 404 falls back
        txt = pg.evaluate("n=>{const e=document.querySelector('#dock .dkrow[data-dk=\"'+n+'\"] .dkav');return e?[e.querySelectorAll('img').length,e.textContent.trim()]:['no row',document.querySelectorAll('#dock .dkrow').length,DK.expanded,document.querySelector('#dock').innerHTML.slice(0,150)]}", names[0])
        check(f"{label}: an icon that cannot be loaded falls back to the initials", txt[0] == 0 and len(txt[1]) == 2, txt)
    errs = []
    with sync_playwright() as p:
        def page(ctx):
            pg = ctx.new_page(); pg.on("pageerror", lambda e: errs.append(str(e))); pg.route("**/api/dock", dock_route); pg.route("**/api/chat*", chat_route); return pg
        b = p.chromium.launch(); pg = page(b.new_context(viewport={"width": 1300, "height": 900}))
        run(pg, "desktop", False); b.close()
        b = p.webkit.launch(); pg = page(b.new_context(**p.devices["iPhone 15"]))
        run(pg, "iPhone 15", True)
        check("no page errors", not page_errors(errs), page_errors(errs)[:3]); b.close()
finally:
    srv.terminate()
sys.exit(1 if _check.bad else 0)
