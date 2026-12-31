#!/usr/bin/env python3
"""USER 2026-12-11: the red "blocked" banner of a chat that waits on a Claude permission dialog showed the question but gave no way to answer it (USER had to leave the chat). It now carries the dialog's own options as
buttons (the stuck-prompt card data), the countdown, and answers through /api/answer-prompt with the screen hash it saw: a stale screen is refused and shown, success clears the banner. Desktop and phone. `cct` is a fake.
USER 2026-12-21 (P0): a Claude permission dialog whose option rows cannot be parsed showed the "answer it first" hint with ZERO buttons — the banner now ALWAYS has buttons for a claude permission: the parsed options
(the countdown fixture: 2 buttons) or the Yes / No / Esc fallback that presses Enter / Down+Enter / Esc. `cct` is still a fake; the fixture row is built by the REAL parser (cct/prompts.py detect).
Slice-2 fixture of docs/PROMPTS.md: the dashboard cards for agents stuck on a prompt. `cct` is a fake (features, `prompts --json`, `answer` with a per-test rc): the server lists the rows (cached, background refresh),
passes an answer to `cct answer --hash H ... -- target` as the human (browser only), maps rc 3 (stale screen) / 4 (secret) / 2 (not human); the page shows the tab + count, marks the agent, renders big option buttons,
multi-select + Submit, a text box only when free text is allowed, Enter/Esc only for a secret, and re-reads after a stale answer."""
from _pageerr import page_errors
import _bootstrap  # isolate the host profile/DB before importing the app
import http.server, json, os, subprocess, sys, threading, time, types, urllib.error, urllib.request
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))  # the repo root: the REAL parser
import app
from cct import prompts as cprm
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:100} -> {got!r}"[:230] + ("" if ok else f"   expected {want!r}"))
os.environ["CCT_HOST"] = "host-b"
H = lambda i: ("%016x" % i)
ROWS = [
    {"name": "perm-bot", "host": "host-b", "engine": "claude", "kind": "permission", "since": 1, "age_s": 42, "tail": "Allow Bash(ls)?\n❯ 1. Yes\n  2. Yes, don't ask again\n  3. No", "options": [{"n": 1, "label": "Yes", "selected": True}, {"n": 2, "label": "Yes, don't ask again", "selected": False}, {"n": 3, "label": "No", "selected": False}], "multi": False, "free_text": False, "secret": False, "screen_hash": H(1)},
    {"name": "multi-bot", "host": "host-b", "engine": "claude", "kind": "question", "since": 1, "age_s": 5, "tail": "Pick toppings\n[ ] 1. Cheese\n[x] 2. Ham\n[ ] 3. Olives", "options": [{"n": 1, "label": "Cheese", "selected": True, "checked": False}, {"n": 2, "label": "Ham", "selected": False, "checked": True}, {"n": 3, "label": "Olives", "selected": False, "checked": False}], "multi": True, "free_text": True, "secret": False, "screen_hash": H(2)},
    {"name": "pw-bot", "host": "host-b", "engine": "codex", "kind": "secret", "since": 1, "age_s": 9, "tail": "[sudo] password for user:", "options": [], "multi": False, "free_text": True, "secret": True, "screen_hash": H(3)},
    {"name": "far-bot", "host": "farhost", "engine": "claude", "kind": "yes-no", "since": 1, "age_s": 3, "tail": "Continue? [y/n]", "options": [], "multi": False, "free_text": True, "secret": False, "screen_hash": H(4)},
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
row0 = {"name": "perm-bot", "engine": "claude", "cwd": "/tmp", "mapping_uuid": "", "fleet": "t", "state": "live", "flags": [], "loc": "linux/host-b", "ram_mb": 10, "procs": 1, "junk": False, "msg_ts": now, "tx_bytes": 1, "tx_mtime": now, "age_ts": now, "age_src": "message", "age_txt": "", "model": "m", "live_uuid": "unknown"}
app.CACHE["data"] = {"generated": now, "map_dir": "x", "counts": {}, "rows": [row0]}; app.CACHE["t"] = time.time() + 10**9
app.tmux_sessions = lambda: {"perm-bot": 1}; app._capture = lambda n: "screen"; app.live_tail = lambda n, e: None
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

# the `cct prompts --json` row for the P0 countdown fixture, built by the SAME detect() the real
# verb calls (test/test_prm.py covers the pane layer; here the cct subprocess is a fake)
_PANE = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "test", "formpanes", "claude-permission-countdown.txt")
def fixture_row(name):
    pane = "".join(l for l in open(_PANE) if not l.startswith("# "))
    det = cprm.detect("claude", pane, quiet=30.0, idle=True)
    assert det.kind == "permission" and len(det.options) == 2, det
    return {"name": name, "host": os.environ["CCT_HOST"], "engine": "claude", "since": 1, "age_s": 7, "held_since": None, "held_sends": 0, **det.as_dict()}

# the dialog fixture is set BEFORE the first read: the server caches the rows it reads (PRM_TTL_S), so a fixture changed after the warm-up could still be served stale to the page
DLG = "Dangerous rm operation on possibly-empty variable path\nClaude Code will automatically block this request in 1:52, to avoid holding up an unattended session\nDo you want to proceed?\n1. Yes\n2. Yes, and don't ask again\n3. No"
ST["rows"][0]["tail"] = DLG; ST["rows"][0]["options"] = [{"n": 1, "label": "Yes", "selected": True}, {"n": 2, "label": "Yes, and don't ask again", "selected": False}, {"n": 3, "label": "No", "selected": False}]
view()   # warm the server-side prompts cache (the fake cct answers once)
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip browser part: no playwright"); sys.exit(1 if bad else 0)
errs = []
BLOCK = "ST['perm-bot']={state:'blocked',text:%s};chatBanner('perm-bot')" % json.dumps(DLG)
with sync_playwright() as p:
    br = p.chromium.launch()
    for label, kw in (("desktop", {"viewport": {"width": 1400, "height": 900}}), ("phone", p.devices["iPhone 15"])):
        ST["calls"].clear(); ST["answer_rc"], ST["answer_err"] = 0, ""
        ctx = br.new_context(**kw); pg = ctx.new_page(); pg.on("pageerror", lambda e: errs.append(str(e)))
        pg.goto(B + "/"); pg.wait_for_function("window.__dkReady&&rows.length>=1", timeout=30000)
        pg.evaluate("openFullChat('perm-bot')"); pg.wait_for_function("CH.get('perm-bot')&&CH.get('perm-bot').banb", timeout=20000)
        pg.wait_for_function("loadPrompts(true)&&PRM.rows.length>0", timeout=20000)
        pg.evaluate(BLOCK); pg.wait_for_selector(".cwbanb:not([hidden]) button[data-pick]", timeout=20000)
        got = pg.evaluate("[...document.querySelectorAll('.cwbanb button[data-pick]')].map(b=>b.textContent)")
        check(f"{label}: the banner shows the dialog's own options as buttons", got, ["1. Yes", "2. Yes, and don't ask again", "3. No"])
        sec = lambda: (lambda x: int(x[0]) * 60 + int(x[1]))(pg.evaluate("document.querySelector('.cwbanb .bncd').textContent").split()[-1].split(":"))
        s1 = sec(); pg.wait_for_timeout(2200); s2 = sec()
        check(f"{label}: and the countdown (from the dialog's 1:52, ticking down)", (s1 <= 112, 0 < s1 - s2 <= 5), (True, True))
        h = pg.evaluate("Math.min(...[...document.querySelectorAll('.cwbanb button')].map(b=>b.getBoundingClientRect().height))")
        check(f"{label}: finger-sized buttons on the phone", h >= 44 if label == "phone" else h >= 30, True)
        # stale screen: refused, shown, buttons usable again
        ST["answer_rc"], ST["answer_err"] = 3, "cct answer: the screen changed since you read it"
        pg.evaluate("document.querySelector('.cwbanb button[data-pick=\"2\"]').click()"); pg.wait_for_function("document.querySelector('.cwbanb .bnres').textContent.includes('moved')", timeout=20000)
        a = [c[0] for c in answers()]
        check(f"{label}: a stale hash is refused and the banner says so (still there, buttons enabled)", (len(a), pg.evaluate("!document.querySelector('.cwbanb').hidden && !document.querySelector('.cwbanb button').disabled")), (1, True))
        # a good answer: runs cct answer with the hash and the pick, the banner clears
        ST["answer_rc"], ST["answer_err"] = 0, ""; ST["calls"].clear()
        pg.evaluate("document.querySelector('.cwbanb button[data-pick=\"1\"]').click()"); pg.wait_for_function("document.querySelector('.cwbanb').hidden", timeout=20000)
        a = [c[0] for c in answers()]
        check(f"{label}: a click answers with the screen hash and the option, and the banner clears", (a[0][:2], a[0][2:6], pg.evaluate("document.querySelector('.cwban').hidden")), (["cct", "answer"], ["--dash-proof", "--hash", H(1), "--pick"], True))
        ctx.close()

    # ---- PR 3: every form of the catalog on the banner (the detector's kind/form/question/tabs/options; cct is still a fake) ----
    O = lambda n, label, **kw: {"n": n, "label": label, "selected": n == 1, "checked": False, "free": False, "submit": False, **kw}
    ABC = [O(1, "Alpha"), O(2, "Beta"), O(3, "Gamma")]
    FORMS = {
        "multi-tab": {"kind": "question", "form": "multi-tab", "question": "How far should I go?", "tabs": ["Ask", "Account scope", "Logged-in use", "Submit"], "tab": "Account scope", "multi": False, "free_text": True, "options": ABC + [O(4, "Type something else", free=True)], "tail": "tabs", "screen_hash": H(11)},
        "multi-select": {"kind": "question", "form": "multi-select", "question": "Pick letters?", "tabs": [], "multi": True, "free_text": True, "options": [O(1, "A", checked=False), O(2, "B"), O(3, "C"), O(4, "Type something else", free=True), O(5, "Submit", submit=True)], "tail": "multi", "screen_hash": H(12)},
        "free-text": {"kind": "question", "form": "free-text", "question": "Name the branch", "tabs": [], "multi": False, "free_text": True, "options": [O(1, "Type something.", free=True)], "tail": "free", "screen_hash": H(13)},
        "plan-approval": {"kind": "plan-approval", "form": "plan-approval", "question": "Would you like to proceed?", "tabs": [], "multi": False, "free_text": False, "options": [O(1, "Yes, and bypass permissions"), O(2, "Yes, manually approve edits"), O(3, "No, keep planning")], "tail": "plan", "screen_hash": H(14)},
    }
    ctx = br.new_context(viewport={"width": 1400, "height": 900}); pg = ctx.new_page(); pg.on("pageerror", lambda e: errs.append(str(e)))
    pg.goto(B + "/"); pg.wait_for_function("window.__dkReady&&rows.length>=1", timeout=30000)
    pg.evaluate("openFullChat('perm-bot')"); pg.wait_for_function("CH.get('perm-bot')&&CH.get('perm-bot').banb", timeout=20000)
    def show(name):
        ST["calls"].clear(); ST["answer_rc"], ST["answer_err"] = 0, ""
        ST["rows"][0].update({"secret": False, **FORMS[name]})
        want = FORMS[name]["screen_hash"]
        pg.wait_for_function("(h)=>{loadPrompts(true);return PRM.rows.some(r=>r.target==='perm-bot'&&r.hash===h)}", arg=want, timeout=20000)
        pg.evaluate("ST['perm-bot']={state:'idle',text:''};chatBanner('perm-bot')")   # NOT blocked: an open dialog alone shows the buttons
        pg.wait_for_selector(".cwbanb:not([hidden])", timeout=20000)
    txt = lambda sel: pg.evaluate("(s)=>[...document.querySelectorAll(s)].map(e=>e.textContent.trim())", sel)
    lastcmd = lambda: [c[0] for c in answers()][-1]
    show("multi-tab")
    check("multi-tab: the tab strip, the active tab and the question are shown", (txt(".cwbanb .bntabs span"), txt(".cwbanb .bntabs .on"), txt(".cwbanb .bnq")), (["Ask", "Account scope", "Logged-in use", "Submit"], ["Account scope"], ["How far should I go?"]))
    check("multi-tab: one button per option of THIS tab, the free row is a text box", (txt(".cwbanb button[data-pick]"), pg.evaluate("document.querySelector('.cwbanb .bntxt').placeholder")), (["1. Alpha", "2. Beta", "3. Gamma"], "Type something else"))
    pg.evaluate("document.querySelector('.cwbanb button[data-pick=\"2\"]').click()"); pg.wait_for_function("document.querySelector('.cwbanb').hidden", timeout=20000)
    check("multi-tab: a pick answers with the hash of the screen it saw", lastcmd()[2:7], ["--dash-proof", "--hash", H(11), "--pick", "2"])
    FORMS["multi-tab"]["screen_hash"] = H(15); show("multi-tab")   # the next tab: a new screen (new hash), the buttons come back
    pg.fill(".cwbanb .bntxt", "mid level"); pg.keyboard.press("Enter"); pg.wait_for_function("document.querySelector('.cwbanb').hidden", timeout=20000)
    check("multi-tab: typed text goes as --text on the free row (Enter sends)", lastcmd()[2:7], ["--dash-proof", "--hash", H(15), "--text", "mid level"])
    show("multi-select")
    check("multi-select: boxes + Submit (the Submit option and the free row are not boxes), no text box", (txt(".cwbanb label"), txt(".cwbanb .bnsub"), pg.evaluate("!document.querySelector('.cwbanb .bntxt')")), (["1. A", "2. B", "3. C"], ["Submit"], True))
    pg.evaluate("document.querySelector('.cwbanb .bnsub').click()")
    check("multi-select: Submit with nothing ticked is refused on the page (nothing sent)", (txt(".cwbanb .bnres"), len(answers())), (["tick at least one option"], 0))
    pg.evaluate("for(const n of [1,3])document.querySelector('.cwbanb input[data-n=\"'+n+'\"]').click();document.querySelector('.cwbanb .bnsub').click()"); pg.wait_for_function("document.querySelector('.cwbanb').hidden", timeout=20000)
    check("multi-select: the ticked boxes go as picks", [x for x in lastcmd()[2:] if x not in ("--pick", "--dash-proof")][:3], ["--hash", H(12), "1"])
    show("free-text")
    check("free-text: only a text box (no option buttons); an empty send is refused on the page", (pg.evaluate("document.querySelectorAll('.cwbanb button[data-pick]').length"), pg.evaluate("document.querySelector('.cwbanb .bntsend').click(),document.querySelector('.cwbanb .bnres').textContent"), len(answers())), (0, "type your answer", 0))
    pg.fill(".cwbanb .bntxt", "purple"); pg.evaluate("document.querySelector('.cwbanb .bntsend').click()"); pg.wait_for_function("document.querySelector('.cwbanb').hidden", timeout=20000)
    check("free-text: the text is answered with --text", lastcmd()[2:7], ["--dash-proof", "--hash", H(13), "--text", "purple"])
    show("plan-approval")
    check("plan approval: its own three options", txt(".cwbanb button[data-pick]"), ["1. Yes, and bypass permissions", "2. Yes, manually approve edits", "3. No, keep planning"])

    # ---- P0 2026-12-21: the countdown permission fixture, read by the REAL parser -> its own 2 option buttons ----
    CD = fixture_row("perm-bot")
    ST["calls"].clear(); ST["answer_rc"], ST["answer_err"] = 0, ""
    ST["rows"][0] = CD
    pg.wait_for_function("(h)=>{loadPrompts(true);return PRM.rows.some(r=>r.hash===h)}", arg=CD["screen_hash"], timeout=20000)
    pg.evaluate("ST['perm-bot']={state:'blocked',text:%s};chatBanner('perm-bot')" % json.dumps(CD["question"]))
    pg.wait_for_selector(".cwbanb:not([hidden]) button[data-pick]", timeout=20000)
    check("the countdown fixture's Yes / No parse into two option buttons", pg.evaluate("[...document.querySelectorAll('.cwbanb button[data-pick]')].map(b=>b.textContent)"), ["1. Yes", "2. No"])
    check("the countdown is read off the tail (from the fixture's 1:41)", pg.evaluate("document.querySelector('.cwbanb .bncd').textContent.split(' ').pop()"), "1:41")
    pg.evaluate("document.querySelector('.cwbanb button[data-pick=\"2\"]').click()"); pg.wait_for_function("document.querySelector('.cwbanb').hidden", timeout=20000)
    check("a tap on No answers with the fixture's hash and pick 2", answers()[-1][0][2:8], ["--dash-proof", "--hash", CD["screen_hash"], "--pick", "2", "--"])

    # ---- P0 2026-12-21: a claude permission whose options CANNOT be read -> the Yes / No / Esc fallback ----
    def show_fb(h):
        ST["calls"].clear(); ST["answer_rc"], ST["answer_err"] = 0, ""
        ST["rows"][0] = {**CD, "options": [], "screen_hash": h}   # kind=permission, engine=claude, no options
        pg.wait_for_function("(h)=>{loadPrompts(true);return PRM.rows.some(r=>r.hash===h)}", arg=h, timeout=20000)
        pg.evaluate("ST['perm-bot']={state:'blocked',text:%s};chatBanner('perm-bot')" % json.dumps(CD["question"]))
        pg.wait_for_selector(".cwbanb:not([hidden]) [data-keys]", timeout=20000)
        return pg.evaluate("[...document.querySelectorAll('.cwbanb [data-keys]')].map(b=>[b.textContent.trim(),b.dataset.keys])")
    check("an unparseable permission NEVER leaves the banner without buttons: Yes / No / Esc", show_fb(H(21)), [["Yes", "Enter"], ["No", "Down,Enter"], ["Esc", "Esc"]])
    for i, (btn, keys) in enumerate((("Yes", "Enter"), ("No", "Down,Enter"), ("Esc", "Esc"))):
        show_fb(H(22 + i))   # a fresh hash: the answered screen's banner stays cleared
        pg.evaluate(f"document.querySelector('.cwbanb [data-keys=\"{keys}\"]').click()"); pg.wait_for_function("document.querySelector('.cwbanb').hidden", timeout=20000)
        check(f"the fallback {btn} presses {keys}, hash-guarded like every answer", answers()[-1][0][2:], ["--dash-proof", "--hash", H(22 + i), "--keys", keys, "--", "perm-bot"])
    ctx.close()
    # the server keeps what the page needs from a `cct prompts` row, and drops what is not well formed
    r = app._prm_row({"name": "perm-bot", "host": "host-b", "kind": "question", "form": "multi-tab", "question": "q", "tabs": ["a", 5, "Submit"], "tab": "a", "options": [{"n": 1, "label": "x", "free": True, "submit": True}], "screen_hash": H(1)})
    check("_prm_row passes form/question/tabs/tab and the free/submit option flags (and drops a non-text tab)", (r["form"], r["question"], r["tabs"], r["tab"], r["options"][0]["free"], r["options"][0]["submit"]), ("multi-tab", "q", ["a", "Submit"], "a", True, True))
    r = app._prm_row({"name": "perm-bot", "host": "host-b", "tab": 7, "options": []})
    check("_prm_row: a plain row has an empty form and no tab", (r["form"], r["tabs"], r["tab"]), ("", [], None))
    check("no page errors", page_errors(errs), [])
    br.close()
sys.exit(1 if bad else 0)
