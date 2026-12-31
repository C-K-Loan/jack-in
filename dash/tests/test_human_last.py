#!/usr/bin/env python3
"""'Last messages from USER' at the bottom of the fleet report: one row per HUMAN prompt (human-log says which: no bench/harness agent, no agent-to-agent traffic; a dash
`[from user@host via ...]` send counts), newest first, with the agent's FIRST prose reply (tool-only turns skipped; 'no reply yet' when there is none). Built in the background
and cached (a poll never builds it, a hidden tab never fetches it); a remote agent comes through the same chat path. Page: ago text, expand on click, agent chip opens it, more."""
from _page import page_source
from _pageerr import page_errors
import _bootstrap  # isolate the host profile/DB before importing the app
import _t
import http.server, json, os, re, shutil, subprocess, sys, tempfile, threading, time
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
os.environ["CCT_PLUGINS"] = "home"   # the list is the `home` plugin's
import app
plug = app.PLUGINS.modules["home"]
check = _t.checker("gw", width=100, cut=250)
check("the list answers under its new path too", plug.get_routes["/api/human-last"] is plug._get)
now = time.time()
iso = lambda t: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))
# ---- first-reply pick / human-only (pure)
items = [
    {"id": "a", "ts": iso(now - 900), "role": "user", "text": "fix the thing"},
    {"id": "b", "ts": iso(now - 899), "role": "tool", "text": "⚙ Bash ls"},
    {"id": "c", "ts": iso(now - 898), "role": "assistant", "text": "On it: reading the code first."},
    {"id": "d", "ts": iso(now - 897), "role": "assistant", "text": "Done."},
    {"id": "e", "ts": iso(now - 600), "role": "peer", "who": "other-agent", "human_cli": False, "text": "status?"},
    {"id": "f", "ts": iso(now - 500), "role": "peer", "who": "user@user via dash", "human_cli": True, "text": "and the tests?"},
    {"id": "g", "ts": iso(now - 499), "role": "tool", "text": "⚙ Read x"},
    {"id": "h", "ts": iso(now - 300), "role": "note", "text": "harness note"},
    {"id": "i", "ts": iso(now - 100), "role": "user", "text": "last one, no answer yet"},
    {"id": "j", "ts": iso(now - 99), "role": "tool", "text": "⚙ Bash pwd"},
]
ev = plug.human_events("bot", items)
check("prompts: typed turns and `[from user@...]` sends; NOT agent-to-agent peers, notes or tools", [e["id"] for e in ev], ["a", "f", "i"])
check("first reply = the first assistant PROSE text after the prompt (tool-only turns skipped)", ev[0]["reply"], "On it: reading the code first.")
check("a prompt answered only by tools so far -> reply None (the page says 'no reply yet')", (ev[1]["reply"], ev[2]["reply"]), (None, None))
check("two prompts before any reply share the first reply after them", [e["reply"] for e in plug.human_events("b", [{"id": "1", "role": "user", "text": "x"}, {"id": "2", "role": "user", "text": "y"}, {"id": "3", "role": "assistant", "text": "ok"}])], ["ok", "ok"])
# an Esc-interrupt replay: the same text twice 18 s apart is ONE send; the same text later, or other text, is not
rp = plug.human_events("b", [{"id": "1", "ts": iso(now - 300), "role": "user", "text": "same words"}, {"id": "x", "role": "note", "text": "[Request interrupted by user]"},
                          {"id": "2", "ts": iso(now - 282), "role": "user", "text": "same words"}, {"id": "3", "ts": iso(now - 270), "role": "assistant", "text": "the answer"},
                          {"id": "4", "ts": iso(now - 100), "role": "user", "text": "same words"}, {"id": "5", "ts": iso(now - 90), "role": "user", "text": "other"}])
check("an identical prompt replayed within 120 s is ONE row (earliest turn, the reply carried); a later repeat and other text stay", [(e["id"], e["reply"]) for e in rp], [("1", "the answer"), ("4", None), ("5", None)])
# ---- human-log decides what is USER's (and the window)
for e in ev: e["ts"] = e["ts"]
hl_ts = [now - 899.5, now - 99.5]   # the typed ones; the dash send ("f") has no human-log row here
kept = plug.human_pick(ev, hl_ts, now)
check("only prompts human-log confirms (a row within 90 s) survive, newest first", [e["id"] for e in kept], ["i", "a"])
old = [{"id": "o", "ts": iso(now - 9 * 86400), "agent": "bot", "text": "old", "reply": None}]
check("a prompt older than the 7-day window is dropped", plug.human_pick(old, [now - 9 * 86400], now), [])
# ---- build: local + remote host, bench/harness origin left out, remote name host:name
CH = {
    "bot": (200, {"items": items}),
    "benchbot": (200, {"items": [{"id": "z", "ts": iso(now - 50), "role": "user", "text": "bench prompt"}]}),
    "host-b:rbot": (200, {"items": [{"id": "r1", "ts": iso(now - 200), "role": "user", "text": "remote prompt"}, {"id": "r2", "ts": iso(now - 190), "role": "assistant", "text": "remote reply"}]}),
}
def fake_hl(host, since):
    if host is None:
        return [{"ts": iso(now - 899), "agent": "bot", "origin": "human", "fleet": "fb"}, {"ts": iso(now - 99), "agent": "bot", "origin": "human"}, {"ts": iso(now - 50), "agent": "benchbot", "origin": "bench"}, {"ts": iso(now - 40), "agent": "oldbot"}]
    return [{"ts": iso(now - 200), "agent": "rbot", "origin": "human", "fleet": "fr"}]
calls = []
def fake_chat(name):
    calls.append(name); return CH.get(name, (404, {}))
d = plug.last_build(app, now, hl=fake_hl, chat=fake_chat, hosts=["host-b"])
check("a row that does not say whose it is (an older cct) is not taken for the human's", "oldbot" in calls, False)
check("build: agents newest first, bench-origin agent never read, remote agent named host:name, newest prompt first", ([r["agent"] for r in d["rows"]], "benchbot" in calls), (["bot", "host-b:rbot", "bot"], False))
check("rows carry text + first reply + epoch", (d["rows"][1]["text"], d["rows"][1]["reply"], d["rows"][0]["reply"]), ("remote prompt", "remote reply", None))
check("rows carry the fleet human-log reported for the agent (the cct view filters on it)", [r["fleet"] for r in d["rows"]], ["fb", "fr", "fb"])
# ---- cache: ONE background build per TTL, stale rows answer meanwhile
n = []
def slow_build():
    n.append(1); time.sleep(0.3); return {"generated": time.time(), "rows": [{"ts": iso(now), "t": now, "agent": "bot", "text": "x", "reply": None}]}
plug._LAST.update(t=0.0, data=None, busy=False)
v1 = plug.last_view(app, build=slow_build); v1b = plug.last_view(app, build=slow_build)
check("first call: empty + building; a second call during the build starts no second one", (v1["rows"], v1["building"], v1b["building"], len(n)), ([], True, True, 1))
time.sleep(0.6)
v2 = plug.last_view(app, build=slow_build)
check("then the rows, cached (no new build inside the TTL)", (len(v2["rows"]), v2["building"], len(n)), (1, False, 1))
plug._LAST["t"] = time.time() - plug.LAST_TTL_S - 1
v3 = plug.last_view(app, build=slow_build)
check("a stale cache rebuilds in the background and still answers with the old rows", (len(v3["rows"]), v3["building"]), (1, True))
time.sleep(0.6)
def boom(): raise RuntimeError("x")
plug._LAST["t"] = time.time() - plug.LAST_TTL_S - 1; plug.last_view(app, build=boom); time.sleep(0.2)
check("a failing build keeps the old rows and unlocks", (len(plug.last_view(app, build=lambda: {"rows": []})["rows"]), plug._LAST["busy"] in (False, True)), (1, True))
time.sleep(0.2)
plug._LAST.update(t=0.0, data=None, busy=False)
tried = []
def boom_first(): tried.append(1); raise RuntimeError("x")
def settle():
    for th in threading.enumerate():
        if th.name == "home-last-build": th.join(20)
plug.last_view(app, build=boom_first); settle()
v = plug.last_view(app, build=boom_first); settle()
check("a failing FIRST build is not started again by the next poll, only after its retry time", (len(tried), v["building"], v["rows"]), (1, False, []))
plug._LAST["t"] -= 16; plug.last_view(app, build=boom_first); settle()
check("... and is after it", len(tried), 2)
# ---- page
if not shutil.which("node"):
    print("skip page: node not installed"); sys.exit(1 if check.bad else 0)
html = page_source()
m = re.search(r"const ckAgo=.*?\n", html)
r = subprocess.run(["node", "-e", (m.group(0) if m else "") + 'console.log(JSON.stringify([0,30,59,60,720,3599,3600,7200,86400,3*86400,-5,null].map(ckAgo)))'], capture_output=True, text=True, timeout=20)
check("ago text: just now / N min ago / N h ago / N d ago", json.loads(r.stdout.strip().splitlines()[-1]) if r.stdout.strip() else r.stderr[-200:], ["just now", "just now", "just now", "1 min ago", "12 min ago", "60 min ago", "1 h ago", "2 h ago", "1 d ago", "3 d ago", "", ""])
check("no interval of its own (fetched on open): the section adds no setInterval", len(re.findall(r"setInterval", html[html.index("// ---- LAST MESSAGES FROM THE HUMAN"):html.index("function profBody")])), 0)
check("the fetch is guarded by vis()", "if(HUMANLAST.busy||!vis()" in html)

def mkrow(n):
    return {"name": n, "engine": "claude", "cwd": "/tmp", "mapping_uuid": "u-" + n, "fleet": "t", "state": "live", "flags": [], "loc": "linux/user", "ram_mb": 10, "procs": 1, "junk": False,
            "msg_ts": int(now), "tx_bytes": 1, "tx_mtime": int(now), "age_ts": int(now), "age_src": "message", "age_txt": "", "model": "m", "live_uuid": "unknown"}
rows = [mkrow("bot"), mkrow("t-manager")]
dd = tempfile.mkdtemp(); app.SENDLOG = os.path.join(dd, "s.jsonl"); app.DOCK_FILE = os.path.join(dd, "dock.json"); app.REPORT_DIR = os.path.join(dd, "reports"); os.makedirs(app.REPORT_DIR)
json.dump({"v": 1, "fleet": "t", "manager": "t-manager", "ts": iso(now), "cooking": "testing", "roadmap": [], "lanes": [{"lane": "core", "agents": ["t-manager"], "doing": "x"}], "needs_human": []}, open(os.path.join(app.REPORT_DIR, "t.json"), "w"))
app.CACHE["data"] = {"generated": int(now), "map_dir": "x", "counts": {}, "rows": rows}; app.CACHE["t"] = time.time() + 10**9
app.tmux_sessions = lambda: {"bot": 1, "t-manager": 1}; app._capture = lambda n: "screen"; app.live_tail = lambda n, e: None
app.known_rows = lambda: {r["name"]: {**r, "mapping_uuid": "u-" + r["name"]} for r in rows}
app.agent_queued = lambda n: 0
app.chat_payload = lambda name, *a, **k: (200, {"name": name, "engine": "claude", "live": True, "can_send": True, "state": {"state": "idle"}, "source": "transcript", "file": "f", "token": "t", "rev": "r", "items": [], "more": False, "live_now": None, "sendq": 0, "queued": 0})
long_text = "line one of USER's message\nline two\nline three hidden until expanded\nline four"
many = [{"ts": iso(now - 60 * (k + 1)), "t": now - 60 * (k + 1), "agent": "bot", "text": f"message {k}" if k else long_text, "reply": ("reply %d" % k) if k % 2 == 0 else None} for k in range(25)]
plug._LAST.update(t=time.time() + 10**6, data={"generated": now, "rows": many}, busy=False)
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
B = f"http://127.0.0.1:{srv.server_address[1]}"
import urllib.request
j = json.loads(urllib.request.urlopen(B + "/api/human-last", timeout=5).read())
check("/api/human-last serves the cached rows (no build while fresh)", (len(j["rows"]), j["building"]), (25, False))
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip page: playwright not installed"); sys.exit(1 if check.bad else 0)
with sync_playwright() as p:
    br = p.chromium.launch(); pg = br.new_page(viewport={"width": 1400, "height": 900}); errs = []
    pg.on("pageerror", lambda e: errs.append(str(e)))
    fetched = []; pg.on("request", lambda rq: fetched.append(rq.url) if "/api/human-last" in rq.url else None)
    pg.goto(B + "/"); pg.evaluate("localStorage.setItem('dashLayout','cards')")
    pg.goto(B + "/#p=f:t"); pg.reload(); pg.wait_for_selector("#cards .humanlast .ckr", timeout=15000)
    check("the list sits at the bottom of the report, just above the collapsed raw-report block (which stays the very last element)", pg.evaluate("(()=>{const p=document.querySelector('#cards .prof');const c=p.querySelector('.humanlast').parentElement===p?p.querySelector('.humanlast'):p.querySelector('.humanlast'),r=p.querySelector('details.praw2');return !!c&&!!r&&!!(c.compareDocumentPosition(r)&Node.DOCUMENT_POSITION_FOLLOWING)&&r.parentElement.lastElementChild===r&&!p.querySelector('details.pmore').contains(c)})()"))
    check("20 rows by default, a 'more (5)' button for the rest", (pg.eval_on_selector_all("#cards .humanlast .ckr", "e=>e.length"), pg.inner_text("#cards .ckmore").strip()), (20, "more (5)"))
    check("newest first; each row: ago (full time on hover), the agent chip, the message, the reply", pg.evaluate("(()=>{const r=document.querySelector('#cards .ckr');return [r.querySelector('.ckago').textContent,!!r.querySelector('.ckago').title,r.querySelector('.chip').dataset.go,r.querySelector('.ckm').textContent.includes('line one'),r.querySelector('.ckp').textContent]})()"), ["1 min ago", True, "bot", True, "reply 0"])
    check("a prompt with no assistant text yet says 'no reply yet'", pg.evaluate("document.querySelectorAll('#cards .ckr')[1].querySelector('.ckp').textContent"), "no reply yet")
    h = lambda sel: pg.evaluate("s=>document.querySelector(s).getBoundingClientRect().height", sel)
    h0 = h("#cards .ckr .ckm"); pg.click("#cards .ckr .ckm"); h1 = h("#cards .ckr .ckm")
    check("the message shows ~2 lines, a click expands it, a second click folds it back", (h1 > h0 * 1.4, pg.evaluate("document.querySelector('#cards .ckr .ckm').classList.contains('open')")), (True, True))
    pg.click("#cards .ckr .ckm"); check("...folds back", abs(h("#cards .ckr .ckm") - h0) < 2, True)
    pg.evaluate("render()"); pg.click("#cards .ckr .ckp"); pg.evaluate("render()")
    check("an expanded reply stays expanded across a re-render", pg.evaluate("document.querySelector('#cards .ckr .ckp').classList.contains('open')"), True)
    nf = len(fetched); pg.evaluate("render();render();render()"); pg.wait_for_timeout(300)
    check("re-renders (the 2 s poll) do not refetch the list inside the throttle", len(fetched), nf)
    pg.click("#cards .ckmore"); pg.wait_for_selector("#cards .humanlast .ckr:nth-child(25)", timeout=5000)
    check("'more' expands to all 25 and the button goes", (pg.eval_on_selector_all("#cards .humanlast .ckr", "e=>e.length"), pg.evaluate("!document.querySelector('#cards .ckmore')")), (25, True))
    pg.click("#cards .ckr .chip"); pg.wait_for_selector(".cw.full", timeout=10000)
    check("the agent chip opens that agent", pg.evaluate("[...document.querySelectorAll('.cw.full .cwh b')].map(x=>x.title)"), ["bot"])
    check("no page errors", page_errors(errs), [])
    br.close()
print("all passed" if not check.bad else f"{check.bad} FAILED"); sys.exit(1 if check.bad else 0)
