"""P1 (USER 2026-12-15): an OPENCODE agent's permission dialog ('Permission required ... Allow once / Allow always / Reject  ctrl+f fullscreen ...') was dumped raw into the red blocked panel and the full-screen chat body was cut off.
Now: the server cleans the scrape (no TUI chrome), the banner is the same button component as Claude's form (tool + path/command summary, the 3 choices as buttons, keyboard-reachable), a click is a direct human /api/answer-prompt (never from automation), and the chat log keeps its room.
`cct` is a fake. Screenshot: $OC_SHOT (default the scratchpad-less cwd's oc-dialog.png)."""
from _pageerr import page_errors
import _bootstrap  # noqa: F401  isolate the host profile/DB before importing the app
import http.server, json, os, subprocess, sys, threading, time, types, urllib.error, urllib.request
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:100} -> {got!r}"[:230] + ("" if ok else f"   expected {want!r}"))
os.environ["CCT_HOST"] = "host-b"
H = lambda i: ("%016x" % i)
FIX = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")
RAW = "".join(l for l in open(os.path.join(FIX, "opencode-approval.txt")) if not l.startswith("# "))
ROWS = [
    {"name": "perm-bot", "host": "host-b", "engine": "opencode", "kind": "permission", "since": 1, "age_s": 42, "tail": "Shell command:\n$ touch cct-dialog-probe.txt\nAllow once  Allow always  Reject", "form": "permission", "question": "Shell command:\n$ touch cct-dialog-probe.txt",
     "options": [{"n": 1, "label": "Allow once", "selected": True}, {"n": 2, "label": "Allow always", "selected": False}, {"n": 3, "label": "Reject", "selected": False}], "multi": False, "free_text": False, "secret": False, "screen_hash": H(7)},
]
ST = {"features": ["answer-prompts"], "rows": ROWS, "answer_rc": 0, "answer_err": "", "calls": []}
def run(cmd, **kw):
    ST["calls"].append((list(cmd), kw.get("env")))
    if cmd[:3] == ["cct", "--version", "--json"]:
        return types.SimpleNamespace(returncode=0, stdout=json.dumps({"features": ST["features"]}), stderr="")
    if cmd[:3] == ["cct", "prompts", "--json"]:
        return types.SimpleNamespace(returncode=0, stdout=json.dumps(ST["rows"]), stderr="cct prompts: host host-a: unreadable reply\n")
    if cmd[:2] == ["cct", "answer"]:
        return types.SimpleNamespace(returncode=ST["answer_rc"], stdout="", stderr=ST["answer_err"])
    return types.SimpleNamespace(returncode=0, stdout="", stderr="")
app.subprocess = types.SimpleNamespace(run=run, TimeoutExpired=subprocess.TimeoutExpired, Popen=subprocess.Popen, DEVNULL=subprocess.DEVNULL, SubprocessError=subprocess.SubprocessError)
app.PRM_TTL_S = 0.5
app._dash_proof = lambda: "proof"  # PINNED: the narrow dash exception's mint — the spawned argv always carries --dash-proof, and the real mint (a store write) never runs here
now = int(time.time())
row0 = {"name": "perm-bot", "engine": "opencode", "cwd": "/tmp", "mapping_uuid": "", "fleet": "t", "state": "live", "flags": [], "loc": "linux/host-b", "ram_mb": 10, "procs": 1, "junk": False, "msg_ts": now, "tx_bytes": 1, "tx_mtime": now, "age_ts": now, "age_src": "message", "age_txt": "", "model": "m", "live_uuid": "unknown"}
app.CACHE["data"] = {"generated": now, "map_dir": "x", "counts": {}, "rows": [row0]}; app.CACHE["t"] = time.time() + 10**9
app.tmux_sessions = lambda: {"perm-bot": 1}; app._capture = lambda n: RAW; app.live_tail = lambda n, e: None
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
PORT = srv.server_address[1]; B = f"http://127.0.0.1:{PORT}"
HUMAN = {"Origin": B, "User-Agent": "Mozilla/5.0 (test)"}
def call(path, body=None, human=True):
    h = {"Content-Type": "application/json", "X-Dash": app.DASH_TOKEN, **(HUMAN if human else {})}
    req = urllib.request.Request(B + path, data=None if body is None else json.dumps(body).encode(), headers=h)
    try:
        r = urllib.request.urlopen(req, timeout=60); return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")
def view():
    for _ in range(60):
        st, j = call("/api/prompts")
        if j.get("ok") and j.get("rows") is not None and not j.get("loading"): return j
        time.sleep(0.2)
    return j
def answers(): return [c for c in ST["calls"] if c[0][:2] == ["cct", "answer"]]

view()   # warm the server-side prompts cache (the fake cct answers once)

# the server side: the red panel text of an opencode dialog is a clean summary, never the TUI scrape
cl = app.classify_pane("opencode", RAW)
CLEAN = cl["text"]
check("server: an opencode permission dialog is blocked", cl["state"], "blocked")
check("server: its text is the summary (header, tool, command, the 3 choices)", CLEAN.splitlines(), ["△ Permission required", "# Shell command", "$ touch cct-dialog-probe.txt", "Allow once   Allow always   Reject"])
check("server: no TUI chrome (bar, footer keys, fullscreen hint) survives", [t for t in ("┃", "ctrl+f", "⇆", "fullscreen", "enter confirm") if t in CLEAN + cl["detail"]], [])
cl2 = app.classify_pane("opencode", "  ┃  △ Permission required\n  ┃  Something Odd: x\n  ┃   Maybe   Later                    ctrl+f fullscreen\n")
check("server: an unknown dialog shape is a clean summary too", (cl2["state"], "┃" in cl2["text"], "ctrl+f" in cl2["text"]), ("blocked", False, False))
cl3 = app.classify_pane("opencode", "no header here\n  ┃  Permission REQUIRED\n")
check("server: header-only dialog still blocked and clean", (cl3["state"], cl3["text"]), ("blocked", "Permission REQUIRED"))
sq = app._pane_view("\n\n\n\n" + RAW + "\n\n\n")
check("server: _pane_view drops the blank top and squeezes blank runs (the dialog stays whole)", (sq.startswith("\n"), "\n\n\n" in sq, "Allow once" in sq, len(sq.splitlines()) < len(RAW.splitlines())), (False, False, True, True))
cl4 = app.classify_pane("crush", "x\n  Permission required\n")
check("server: other engines keep their own text path", cl4["state"], app.classify_pane("crush", "x\n  Permission required\n")["state"])

view()
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip browser part: no playwright"); sys.exit(1 if bad else 0)
errs = []
BLOCK = "ST['perm-bot']={state:'blocked',text:%s};chatBanner('perm-bot')" % json.dumps(CLEAN)
SHOT = os.environ.get("OC_SHOT", "")
with sync_playwright() as p:
    br = p.chromium.launch()
    for label, kw in (("desktop", {"viewport": {"width": 1400, "height": 900}}), ("phone", p.devices["iPhone 15"])):
        ST["calls"].clear(); ST["answer_rc"], ST["answer_err"] = 0, ""
        ctx = br.new_context(**kw); pg = ctx.new_page(); pg.on("pageerror", lambda e: errs.append(str(e)))
        pg.goto(B + "/"); pg.wait_for_function("window.__dkReady&&rows.length>=1", timeout=30000)
        pg.evaluate("openFullChat('perm-bot')"); pg.wait_for_function("CH.get('perm-bot')&&CH.get('perm-bot').banb", timeout=20000)
        pg.wait_for_function("loadPrompts(true)&&PRM.rows.length>0", timeout=20000)
        pg.evaluate(BLOCK); pg.wait_for_selector(".cwbanb:not([hidden]) button[data-pick]", timeout=20000)
        def txt(sel, pg=pg):
            return pg.evaluate("(s)=>[...document.querySelectorAll(s)].map(e=>e.textContent.trim())", sel)
        check(f"{label}: the 3 choices are real buttons", txt(".cwbanb button[data-pick]"), ["1. Allow once", "2. Allow always", "3. Reject"])
        check(f"{label}: the summary is tool + command, no raw TUI", (txt(".cwbanb .bnq"), pg.evaluate("document.querySelector('.cwban').hidden"), pg.evaluate("/ctrl\\+f|┃|⇆/.test(document.querySelector('.cwban').textContent+document.querySelector('.cwbanb').textContent)")), (["Shell command:\n$ touch cct-dialog-probe.txt"], True, False))
        pg.wait_for_function("(()=>{const p=CH.get('perm-bot').pane;return !p.hidden&&p.textContent.includes('Permission required')})()", timeout=20000)
        lay = pg.evaluate("(()=>{const c=document.querySelector('.cw.full'),p=c.querySelector('.cwpane'),r=e=>c.querySelector(e).getBoundingClientRect();return {pane:p.getBoundingClientRect().height,atBottom:p.scrollTop+p.clientHeight>=p.scrollHeight-8,blank:/\\n\\s*\\n\\s*\\n/.test(p.textContent),top:p.textContent.charAt(0)==='\\n',inView:r('.cwin').bottom<=innerHeight+1}})()")
        check(f"{label}: the chat body is the pane squeezed (no blank run, no blank top), scrolled to the dialog, input on screen", (lay["pane"] >= 120, lay["atBottom"], lay["blank"], lay["top"], lay["inView"]), (True, True, False, False, True))
        if SHOT:
            pg.screenshot(path=SHOT.replace(".png", f"-{label}.png"))
        pg.keyboard.press("Escape") if False else None
        # keyboard: Tab reaches the buttons, Enter presses the focused one (a native button)
        pg.evaluate("document.querySelector('.cwbanb button[data-pick]').focus()"); pg.keyboard.press("Tab"); pg.keyboard.press("Enter")
        pg.wait_for_function("document.querySelector('.cwbanb').hidden", timeout=20000)
        a = [c[0] for c in answers()]
        check(f"{label}: Tab+Enter on the 2nd button answers it, as the human, with the screen hash", (len(a), a[0][:6], a[0][6:], answers()[0][1]["CCT_SEND_ORIGIN"] == app.HUMAN_LABEL, answers()[0][1]["CCT_VIA"]), (1, ["cct", "answer", "--dash-proof", "--hash", H(7), "--pick"], ["2", "--", "perm-bot"], True, "dash"))
        ctx.close()
    # the same click from a non-human caller (automation) is refused before any key is pressed
    ST["calls"].clear()
    st, j = call("/api/answer-prompt", {"name": "perm-bot", "hash": H(7), "picks": [1]}, human=False)
    check("a non-human caller never answers the dialog (403, cct answer not run)", (st, len(answers())), (403, 0))
    check("no page errors", page_errors(errs), [])
    br.close()
sys.exit(1 if bad else 0)
