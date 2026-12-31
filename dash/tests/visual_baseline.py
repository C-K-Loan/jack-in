#!/usr/bin/env python3
"""VISUAL BASELINE (P1 harness, "no visible change"): a screenshot of every dash view, tab, modal and the chat, at desktop and phone
width, light and dark, diffed against dash/tests/visual/baseline/. ANY differing pixel fails (see _visual.py), the expected / actual / diff images of
every failure are written to the OUT folder and the last lines of the log name it.

    make dash-visual                       compare (the gate target; host-b only, Playwright)
    python3 tests/visual_baseline.py --only sessions-agents,inbox      a few scenarios (names are prefixes)
    python3 tests/visual_baseline.py --update                          REGENERATE the baseline: only for an INTENDED look change, never to turn a run green

Deterministic by construction: the fixture dash (fixture.py: a throwaway HOME, fake data, the server clock frozen) on a free loopback port; the browser Date
frozen to the same instant, Math.random seeded, animations / transitions / carets off, reduced motion, device scale 1, UTC, en-US; every generic font stack the
dash serves is rewritten to the bundled JetBrains Mono (_visual.pin_fonts); the only host font left is the emoji font, whose hash goes in the manifest. Nothing
touches the prod dash, the real home or a real pane. Not named test_*: the dash leg (run_all.sh) does not run it, `make dash-visual` does.
Env: CCT_VISUAL_BASE (baseline folder), CCT_VISUAL_OUT (failure images), CCT_VISUAL_DEBUG=1 (print each scenario)."""
import _bootstrap  # noqa: F401  (isolate the host profile/DB; browsers run on host-b only)
import argparse
import hashlib
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request

D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, D)
sys.path.insert(0, os.path.join(D, "tests"))
os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", os.path.expanduser("~/.cache/ms-playwright"))
import _visual as V  # noqa: E402
from _port import free_port  # noqa: E402

BASE = os.environ.get("CCT_VISUAL_BASE", os.path.join(D, "tests", "visual", "baseline"))
OUT = os.environ.get("CCT_VISUAL_OUT", os.path.join(D, "tests", "visual", "out"))
NOW = 1793500000   # fixture.NOW: 2026-11-01 02:26:40 UTC

# the four variants: (tag, viewport, phone, colour scheme). "Phone" = a 390x844 viewport with touch (a COARSE pointer, which is what the dash's phone layout keys on); NOT Chromium's
# is_mobile mode, whose visual-viewport scale and overlay scrollbars moved edge pixels by one colour level from run to run
VARIANTS = [(f"{dev}-{scheme}", vp, dev == "phone", scheme)
            for dev, vp in (("desktop", {"width": 1280, "height": 800}), ("phone", {"width": 390, "height": 844}))
            for scheme in ("dark", "light")]

INIT_JS = """(()=>{let s=%d;Math.random=()=>{s=(s+0x6D2B79F5)|0;let t=Math.imul(s^(s>>>15),1|s);t=(t+Math.imul(t^(t>>>7),61|t))^t;return((t^(t>>>14))>>>0)/4294967296};
const css='*,*::before,*::after{animation:none!important;transition:none!important;caret-color:transparent!important;scroll-behavior:auto!important;scrollbar-width:none!important}*::-webkit-scrollbar{display:none!important}';
const add=()=>{const e=document.createElement('style');e.textContent=css;(document.head||document.documentElement).appendChild(e)};
if(document.head)add();else document.addEventListener('DOMContentLoaded',add);
window.__inflight=0;window.__lastMut=performance.now();   // SETTLE: how many requests are out (long polls excluded) and when the DOM last changed
const of=window.fetch;window.fetch=function(u,...a){const s=String(u&&u.url||u);if(/wait=/.test(s))return of.call(this,u,...a);window.__inflight++;
 return of.call(this,u,...a).finally(()=>{window.__inflight--;window.__lastMut=performance.now()})};
new MutationObserver(()=>{window.__lastMut=performance.now()}).observe(document,{subtree:true,childList:true,attributes:true,characterData:true})})()""" % 20261223

PNG1 = ("iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAIAAAD91JpzAAAAFklEQVR4nGP4z8Dwn4GBgYGBgYGBAQAh7wP+ZbvQNAAAAABJRU5ErkJggg==")


CHEAT_SHEET = "\n".join(["# CCT cheat sheet (fixed text for the screenshot)", ""] + [f"- `cct send <name> \"message {i}\"`: verified delivery, line {i} of the fixed sample." for i in range(1, 25)])
TEMPLATE = "\n".join(["REPORT TEMPLATE (fixed text)", ""] + [f"field {i}: what, why and the outcome in one line" for i in range(1, 15)])


def chat_items():
    iso = lambda dt: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW - dt))
    rows = []
    for i, (u, a) in enumerate((("status of the parser rewrite?", "Tokens are done, the lexer tests pass. Next: error recovery.\n\n- fixed the off-by-one\n- added 12 cases\n\n```py\nprint('ok')\n```"),
                                ("ship it when green", "Will do. Waiting on the gate (3 PRs ahead)."))):
        rows.append({"id": f"u{i}", "role": "user", "text": u, "ts": iso(900 - i * 300)})
        rows.append({"id": f"a{i}", "role": "assistant", "text": a, "ts": iso(880 - i * 300)})
    return rows


def route_chat(r):
    name = r.request.url.split("name=")[-1].split("&")[0]
    r.fulfill(status=200, content_type="application/json", body=json.dumps({
        "name": name, "engine": "claude", "live": True, "can_send": True, "state": None, "source": "transcript", "file": "f", "rolled": False, "mtime": 1, "rev": "r1", "token": "t1",
        "items": chat_items(), "more": False, "capped": False, "limit": 150, "live_now": None, "model": "claude-sonnet-5-5"}))


def j(ctx, pattern, body, status=200):
    ctx.route(pattern, lambda r: r.fulfill(status=status, content_type="application/json", body=json.dumps(body)))


# ---- scenarios: (name, setup(pg, ctx, phone)); `ctx` is for routes that must exist before the page loads (see PRE)
def ev(pg, js):
    pg.evaluate(js)


def sessions(mode, layout="table"):
    def go(pg, phone):
        ev(pg, f"document.querySelector('#vmode button[data-v={mode}]').click()")
        ev(pg, f"document.querySelector('#vlay button[data-l={layout}]').click()")
    return go


def tab(t):
    return lambda pg, phone: ev(pg, f"document.querySelector('.tab[data-t={t}]').click()")


def tab_logs(pg, phone):
    tab("logs")(pg, phone)   # the server builds its log index in the background on first use ("building the log index..."): wait for the answer
    pg.wait_for_function("/matching/.test(document.body.innerText)", timeout=60000)


def expand(kind):
    def go(pg, phone):
        ev(pg, f"document.querySelector('#vmode button[data-v={kind}]').click()")
        pg.wait_for_selector("#fb tr.fr", timeout=15000)
        ev(pg, "document.querySelector('#fb tr.fr').click()")
        pg.wait_for_selector("#fb tr.rep, #fb details.ofd", state="attached", timeout=15000)
    return go


def modal_afk(pg, phone):
    ev(pg, "document.getElementById('afk').click()")
    pg.wait_for_function("!document.getElementById('afkw').hidden", timeout=15000)


def modal_pair(pg, phone):
    ev(pg, "document.getElementById('pairbtn').click()")
    pg.wait_for_function("/code:/.test(document.getElementById('pairout').textContent)", timeout=15000)


def modal_file(pg, phone):
    ev(pg, "pfOpen('/home/user/alpha/plan.md')")
    pg.wait_for_function("/step one/.test(document.getElementById('pfvb').textContent)", timeout=15000)


def modal_rollback(pg, phone):
    ev(pg, "rbOpen('alpha-dev-1')")
    pg.wait_for_function("document.querySelectorAll('#rbb .rbt').length>0", timeout=15000)


def modal_lightbox(pg, phone):
    ev(pg, f"mimgOpen('data:image/png;base64,{PNG1}')")
    pg.wait_for_selector("#mimgbox img", timeout=15000)


def toast(pg, phone):
    ev(pg, "(()=>{toast('sent to alpha-manager');toast('could not reach host-a',true);const t=document.getElementById('toasts');t.innerHTML=t.innerHTML})()")   # the copy has no removal timer: a slow host cannot make the toasts vanish before the shot


def chat_full(pg, phone):
    ev(pg, "openFullChat('alpha-manager','')")
    pg.wait_for_selector(".cw.full .cwlog .m", timeout=15000)


def chat_dock(pg, phone):
    ev(pg, "dockOpen('alpha-dev-1')")
    pg.wait_for_selector(".cw .cwlog .m", timeout=15000)


def dock_list(pg, phone):
    if phone:   # the Recent chats list IS the phone's home screen: nothing to do
        return
    ev(pg, "document.querySelector('#dock .dkpill').click()")


def phone_dashboard(pg, phone):
    ev(pg, "DK.pdash=true;dkRender()")


def prompts(pg, phone):
    ev(pg, "document.querySelector('.tab[data-t=prompts]').hidden=false;document.querySelector('.tab[data-t=prompts]').click()")


SCENARIOS = [
    ("sessions-agents-table", sessions("agents")), ("sessions-agents-cards", sessions("agents", "cards")), ("sessions-agents-tree", sessions("agents", "tree")),
    ("sessions-fleets-table", sessions("fleets")), ("sessions-fleets-cards", sessions("fleets", "cards")),
    ("sessions-orgs-table", sessions("orgs")), ("sessions-orgs-cards", sessions("orgs", "cards")), ("sessions-tasks-table", sessions("tasks")),
    ("fleet-expanded", expand("fleets")), ("org-expanded", expand("orgs")),
    ("tab-inbox", tab("inbox")), ("tab-prompts", prompts), ("tab-saved", tab("saved")), ("tab-timeline", tab("timeline")), ("tab-logs", tab_logs),
    ("tab-prompt", tab("prompt")), ("tab-templates", tab("templates")), ("tab-profiles", tab("profiles")),
    ("modal-afk", modal_afk), ("modal-pair", modal_pair), ("modal-file", modal_file), ("modal-rollback", modal_rollback), ("modal-lightbox", modal_lightbox), ("toasts", toast),
    ("chat-full", chat_full), ("chat-dock", chat_dock), ("chat-recent-list", dock_list),
]
# pages that are not the SPA: (name, path)
PAGES = [("page-state", "/state")]


def pre_routes(ctx):
    """Routes every page gets BEFORE it loads: fixed chat history, the fonts pinned in served CSS/HTML, and the replies of the few endpoints the fixture has no data for."""
    ctx.route("**/api/chat?*", route_chat)
    # the Recent chats list lives on the SERVER and every scenario's POSTs would feed the next scenario's first paint (and when they land is timing): one fixed, empty list
    j(ctx, "**/api/dock", {"recent": [], "archived": [], "more": [], "stuck": {}, "seen": {}, "ok": True})
    j(ctx, "**/api/v1/pair-codes", {"code": "ABCD-1234", "expires_at": NOW + 120})
    j(ctx, "**/api/profile-file?*", {"text": "# Plan\n\n- step one\n- step two\n", "size": 31, "truncated": False})
    j(ctx, "**/api/rollback?*", {"ok": True, "turns": [{"uuid": f"t{i}", "sender": s, "ts": f"2026-11-01T02:{10 + i}:00Z", "text": f"turn {i}"} for i, s in enumerate(("USER", "alpha-dev-1", "USER"))], "cut": 0, "note": ""})
    j(ctx, "**/api/prompts", {"rows": [{"target": "alpha-dev-2", "name": "alpha-dev-2", "host": "", "engine": "claude", "kind": "permission", "hash": "h1", "tail": "Allow Bash(ls)?", "options": [{"n": 1, "label": "Yes"}, {"n": 3, "label": "No"}], "since": NOW - 90, "secret": False}], "ok": True})
    j(ctx, "**/api/prompt", {"path": "/repo/dash/CCT-AGENT-PROMPT.md", "text": CHEAT_SHEET})
    j(ctx, "**/api/templates", {"managers": [{"id": f"m{i}", "title": f"Manager template {i}", "src": "/repo/dash/templates.md", "text": TEMPLATE} for i in (1, 2)],
                                "kicks": [{"id": f"k{i}", "title": f"Kick {i}", "when": "when an agent has been idle for an hour", "text": "Please report status."} for i in (1, 2)]})
    ctx.route("**/api/profiles", scrub_payload)
    ctx.route("**/api/logs*", scrub_payload)
    ctx.route("**/*", pin)


def scrub_payload(route):
    """The profiles come from the repo's own role files and the logs tab names the fixture's folders: keep the content, but without this checkout's path or the fixture's random temp folder."""
    resp = route.fetch()
    route.fulfill(response=resp, body=V.scrub_paths(resp.text(), os.path.dirname(D), socket.gethostname()))


def pin(route):
    """Serve the dash's HTML / CSS / JS with the host-dependent generic font stacks replaced by the bundled font."""
    req = route.request
    if "/api/" in req.url or "/fonts/" in req.url or req.resource_type not in ("document", "stylesheet", "script"):
        return route.fallback()
    resp = route.fetch()
    return route.fulfill(response=resp, body=V.pin_fonts(resp.text()))


def settle(pg):
    """Wait until the page has finished what the scenario started: a beat for the click's handler to issue its request, then no request out and no DOM change for 500 ms."""
    pg.wait_for_timeout(int(os.environ.get("CCT_VISUAL_SETTLE_MS", "300")))
    pg.wait_for_function("window.__inflight===0&&performance.now()-window.__lastMut>500", timeout=60000, polling=100)


def stable_shot(pg):
    """A screenshot taken once the page has stopped changing: settled, fonts loaded, then three consecutive identical frames."""
    settle(pg)
    pg.evaluate("Promise.all([...document.fonts].map(f=>f.load().catch(()=>0))).then(()=>document.fonts.ready)")
    prev, same, cur = None, 0, None
    for _ in range(30):
        cur = pg.screenshot(full_page=False, animations="disabled", caret="hide")
        same = same + 1 if cur == prev else 0
        if same >= 2:
            return cur
        prev = cur
        time.sleep(0.15)
    return cur


class Run:
    def __init__(self, only, update, tags=None):
        self.only, self.update, self.tags = only, update, tags
        self.fixture = self.pw = self.browser = None
        self.shots, self.bad = {}, []
        self.manifest_shots = V.load_manifest(os.path.join(BASE, "MANIFEST.json")).get("shots", {})

    def start(self):
        from playwright.sync_api import sync_playwright
        port = free_port()
        env = dict(os.environ, PYTHONHASHSEED="0", TZ="UTC", LANG="C.UTF-8", PYTHONDONTWRITEBYTECODE="1")
        self.fixture = subprocess.Popen([sys.executable, os.path.join(D, "fixture.py"), "--port", str(port)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env)
        self.url = f"http://127.0.0.1:{port}"
        for _ in range(1200):   # up to two minutes: a loaded host takes a while to import the app
            try:
                urllib.request.urlopen(self.url + "/", timeout=1)
                break
            except OSError:
                time.sleep(0.1)
        else:
            raise RuntimeError("the fixture dash did not answer on " + self.url)
        self.pw = sync_playwright().start()
        self.browser = self.pw.chromium.launch(args=["--font-render-hinting=none", "--disable-lcd-text", "--force-color-profile=srgb", "--disable-gpu", "--hide-scrollbars"])

    def stop(self):
        if self.browser:
            self.browser.close()
        if self.pw:
            self.pw.stop()
        if self.fixture:
            self.fixture.terminate()
            self.fixture.wait(timeout=20)

    def env(self):
        return {"chromium": self.browser.version, "playwright_viewports": [v[1] for v in VARIANTS], "host": V.host_fingerprint()}

    def context(self, vp, phone, scheme):
        kw = dict(viewport=vp, device_scale_factor=1, color_scheme=scheme, reduced_motion="reduce", locale="en-US", timezone_id="UTC", is_mobile=False, has_touch=phone, accept_downloads=False)
        ctx = self.browser.new_context(**kw)
        ctx.add_init_script(INIT_JS)
        pre_routes(ctx)
        return ctx

    def shot(self, name, png):
        """Compare (or, with --update, write) one screenshot."""
        path = os.path.join(BASE, name + ".png")
        self.shots[name] = hashlib.sha256(png).hexdigest()
        if self.update:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "wb") as f:
                f.write(png)
            return
        exp = V.read_baseline(BASE, name, self.manifest_shots)
        if exp is None:
            self.bad.append(f"MISSING {name}: no baseline file (run --update for an intended new view)")
            return
        res = V.compare(exp, png)
        if not res["same"]:
            self.bad.append(f"DIFF {name}: {V.describe(res)} -> {V.write_failure(OUT, name, exp, png, res)}")

    def one(self, tag, vp, phone, scheme, name, setup, page_path=None):
        ctx = self.context(vp, phone, scheme)
        try:
            pg = ctx.new_page()
            errs = []
            pg.on("pageerror", lambda e: errs.append(str(e)))
            pg.clock.set_fixed_time(NOW)
            pg.goto(self.url + (page_path or "/"))
            if page_path is None:
                pg.wait_for_function("window.__dkReady && rows.length>2", timeout=30000)
                pg.wait_for_function("(()=>{const h=document.body.innerText.slice(0,600);return /needs you/.test(h)&&/dormant/.test(h)&&/working/.test(h)})()", timeout=30000)
                # the other async inputs of the first paint: the org list (the phone's chip row is built from it) and the declared agent states
                pg.wait_for_function("typeof ORGS!=='undefined'&&ORGS.some(o=>o.org)&&typeof DECL!=='undefined'&&Object.keys(DECL).length>3", timeout=30000)
                # the first prompts load (1.5 s after the page) puts "input needed" on a row: shot before or after it, the same view differed
                pg.wait_for_function("PRM.supported!==null", timeout=30000)
                # the dock caches its chip row and list from its FIRST paint: if that came before the org list arrived the chips stay without the orgs until something else
                # re-renders (a latent page race; out of scope here). Render once more now that the inputs are in, so every run starts from the same dock.
                ev(pg, "if(typeof DK!=='undefined'){DK.chtml=null;DK.lhtml=null;dkRender()}")
                if phone and not name.startswith(("chat", "modal", "toasts")):
                    ev(pg, "if(typeof DK!=='undefined'){DK.pdash=true;dkRender()}")
                setup(pg, phone)
            self.shot(f"{tag}/{name}", stable_shot(pg))
            if errs:
                self.bad.append(f"PAGEERROR {tag}/{name}: {errs[0][:200]}")
        finally:
            ctx.close()

    def run(self):
        todo = [(n, s, None) for n, s in SCENARIOS] + [(n, None, p) for n, p in PAGES]
        todo = [t for t in todo if not self.only or any(t[0].startswith(o) for o in self.only)]
        for tag, vp, phone, scheme in [v for v in VARIANTS if not self.tags or v[0] in self.tags]:
            for name, setup, page_path in todo:
                if os.environ.get("CCT_VISUAL_DEBUG"):
                    print(f"  {tag}/{name}", flush=True)
                self.one(tag, vp, phone, scheme, name, setup, page_path)
        return len(todo) * len([v for v in VARIANTS if not self.tags or v[0] in self.tags])


def run_variants(only, update, tags):
    """One process's share: start a fixture dash + browser, run the scenarios of these variants. Returns the report dict."""
    r = Run(only, update, tags)
    try:
        r.start()
        total = r.run()
        env = r.env()
    finally:
        r.stop()
    return {"total": total, "shots": r.shots, "bad": r.bad, "env": env}


def fan_out(only, update, jobs):
    """--jobs N: one worker process per group of variants, each with its OWN fixture dash on its own port; the reports are merged. Every shot is still taken by exactly one process."""
    tags = [v[0] for v in VARIANTS]
    groups = [tags[i::jobs] for i in range(min(jobs, len(tags)))]
    procs = []
    for g in groups:
        fd, path = tempfile.mkstemp(prefix="visual-report-", suffix=".json")
        os.close(fd)
        cmd = [sys.executable, os.path.abspath(__file__), "--variants", ",".join(g), "--report", path, "--only", ",".join(only)] + (["--update"] if update else [])
        procs.append((subprocess.Popen(cmd), path))
    merged = {"total": 0, "shots": {}, "bad": [], "env": {}}
    for proc, path in procs:
        code = proc.wait()
        try:
            with open(path, encoding="utf-8") as f:
                rep = json.load(f)
        except ValueError:   # the worker died before it wrote its report
            rep = {"total": 0, "shots": {}, "bad": [f"WORKER died (exit {code}) before reporting"], "env": {}}
        finally:
            os.unlink(path)
        merged["total"] += rep["total"]
        merged["shots"].update(rep["shots"])
        merged["bad"] += rep["bad"]
        merged["env"] = merged["env"] or rep["env"]
    merged["bad"].sort()
    return merged


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--update", action="store_true", help="rewrite the baseline (an INTENDED look change only)")
    ap.add_argument("--only", default="", help="comma list of scenario name prefixes")
    ap.add_argument("--jobs", type=int, default=1, help="worker processes (1-4): variants are split across them")
    ap.add_argument("--variants", default="", help="comma list of variant tags to run (default all): desktop-dark, desktop-light, phone-dark, phone-light")
    ap.add_argument("--report", default="", help="(internal) write this process's report as JSON here")
    a = ap.parse_args(argv)
    only = [x for x in a.only.split(",") if x]
    t0 = time.time()
    tags = a.variants.split(",") if a.variants else None
    if a.report:   # a worker of --jobs
        rep = run_variants(only, a.update, tags)
        with open(a.report, "w", encoding="utf-8") as f:
            json.dump(rep, f)
        return 0
    rep = run_variants(only, a.update, tags) if a.jobs <= 1 else fan_out(only, a.update, a.jobs)
    mpath = os.path.join(BASE, "MANIFEST.json")
    if a.update and rep["bad"]:   # a page error while writing a baseline: fix the page, do not bake the error into the pictures
        print("\n".join("FAIL " + line for line in rep["bad"]))
        return 1
    if a.update:
        shots = rep["shots"]
        if only:   # a partial update keeps the other shots' hashes
            old = V.load_manifest(mpath).get("shots", {})
            old.update(shots)
            shots = old
        V.dedupe(BASE, shots)
        V.save_manifest(mpath, rep["env"], shots)
        print(f"visual: baseline written, {len(rep['shots'])} shots in {BASE} ({time.time() - t0:.0f} s)")
        return 0
    for line in rep["bad"]:
        print("FAIL " + line)
    if rep["bad"]:
        for line in V.drift(V.load_manifest(mpath).get("env", {}), rep["env"]):
            print("note: environment drift: " + line)
        print(f"visual: FAILED {len(rep['bad'])} of {rep['total']} shots, expected/actual/diff images in {OUT} ({time.time() - t0:.0f} s)")
        return 1
    print(f"visual: ok, {rep['total']} shots identical to {BASE} ({time.time() - t0:.0f} s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
