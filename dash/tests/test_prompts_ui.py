#!/usr/bin/env python3
"""Slice 2 of docs/PROMPTS.md: the dashboard cards for agents stuck on a prompt. `cct` is a fake (features, `prompts --json`, `answer` with a per-test rc): the server lists the rows (cached, background refresh),
passes an answer to `cct answer --hash H ... -- target` as the human (browser only), maps rc 3 (stale screen) / 4 (secret) / 2 (not human); the page shows the tab + count, marks the agent, renders big option buttons,
multi-select + Submit, a text box only when free text is allowed, Enter/Esc only for a secret, and re-reads after a stale answer."""
from _pageerr import page_errors
import _bootstrap  # isolate the host profile/DB before importing the app
import http.server, json, os, subprocess, sys, threading, time, types, urllib.error, urllib.request
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))  # the repo root: the REAL parser reads the P0 fixture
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
    {"name": "perm-bot", "host": "host-b", "engine": "claude", "kind": "permission", "since": 1, "age_s": 42, "tail": "Allow Bash(ls)?\n❯ 1. Yes\n  2. Yes, don't ask again\n  3. No", "options": [{"n": 1, "label": "Yes", "selected": True}, {"n": 2, "label": "Yes, don't ask again", "selected": False}, {"n": 3, "label": "No", "selected": False}], "multi": False, "free_text": False, "secret": False, "screen_hash": H(1), "held_since": 1797000000, "held_sends": 2},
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
v = view()
check("/api/prompts lists the waiting agents (cleaned, bounded) with warnings from cct", (v["supported"], v["ok"], [r["name"] for r in v["rows"]], v["warn"][:1]), (True, True, ["perm-bot", "multi-bot", "pw-bot", "far-bot"], ["cct prompts: host host-a: unreadable reply"]))
check("a local agent's target is its name, another machine's is host:name", [r["target"] for r in v["rows"]], ["perm-bot", "multi-bot", "pw-bot", "farhost:far-bot"])
check("options, multi/free-text/secret flags and the screen hash come through", (v["rows"][1]["multi"], v["rows"][1]["options"][1]["checked"], v["rows"][1]["hash"], v["rows"][2]["secret"], v["rows"][0]["options"][0]["selected"]), (True, True, H(2), True, True))
check("held_since / held_sends (cct holds sends while a form is open) come through, bounded", (v["rows"][0]["held_sends"], v["rows"][0]["held_since"], v["rows"][1]["held_sends"], v["rows"][1]["held_since"]), (2, 1797000000, 0, None))
def answers(): return [c for c in ST["calls"] if c[0][:2] == ["cct", "answer"]]
ST["calls"].clear()
st, j = call("/api/answer-prompt", {"name": "perm-bot", "hash": H(1), "picks": [2]})
a = answers()
check("an answer runs `cct answer --dash-proof --hash H --pick N -- target` as the human (origin label + dash via)", (st, j.get("ok"), a[0][0], (a[0][1] or {}).get("CCT_SEND_ORIGIN"), (a[0][1] or {}).get("CCT_VIA")), (200, True, ["cct", "answer", "--dash-proof", "--hash", H(1), "--pick", "2", "--", "perm-bot"], app.HUMAN_LABEL, "dash"))
ST["calls"].clear(); call("/api/answer-prompt", {"name": "farhost:far-bot", "hash": H(4), "text": "yes please"}); call("/api/answer-prompt", {"name": "multi-bot", "hash": H(2), "picks": [1, 3]}); call("/api/answer-prompt", {"name": "perm-bot", "hash": H(1), "keys": ["Down", "Enter"]})
check("text, multi picks and keys map onto the right cct flags (a remote target as host:name)", [c[0][2:] for c in answers()], [["--dash-proof", "--hash", H(4), "--text", "yes please", "--", "farhost:far-bot"], ["--dash-proof", "--hash", H(2), "--pick", "1", "--pick", "3", "--", "multi-bot"], ["--dash-proof", "--hash", H(1), "--keys", "Down,Enter", "--", "perm-bot"]])
ST["calls"].clear()
bads = [({"name": "perm-bot", "hash": "zz", "picks": [1]}, "bad hash"), ({"name": "perm-bot", "hash": H(1)}, "no mode"), ({"name": "perm-bot", "hash": H(1), "picks": [1], "text": "x"}, "two modes"), ({"name": "perm-bot", "hash": H(1), "keys": ["Delete"]}, "key outside the allowlist"),
        ({"name": "perm-bot", "hash": H(1), "keys": ["C-c"]}, "raw tmux key"), ({"name": "perm-bot", "hash": H(1), "text": "a\x1bb"}, "control char"), ({"name": "-x", "hash": H(1), "picks": [1]}, "flag-shaped name"), ({"name": "perm-bot", "hash": H(1), "picks": [0]}, "pick 0"), ({"name": "perm-bot", "hash": H(1), "text": "x" * 4001}, "too long")]
codes = [call("/api/answer-prompt", b)[0] for b, _ in bads]
check("malformed answers are refused (400) before cct is ever run", (codes, len(answers())), ([400] * len(bads), 0))
st, j = call("/api/answer-prompt", {"name": "perm-bot", "hash": H(1), "picks": [1]}, human=False)
check("a non-browser caller is refused (403) and nothing runs", (st, len(answers())), (403, 0))
ST["answer_rc"], ST["answer_err"] = 3, "cct answer: the screen changed since you read it"
st, j = call("/api/answer-prompt", {"name": "perm-bot", "hash": H(1), "picks": [1]})
check("rc 3 (the screen moved) -> 409 stale, with cct's reason", (st, j.get("stale"), "screen" in j.get("error", "")), (409, True, True))
ST["answer_rc"], ST["answer_err"] = 4, "cct answer: type it in the terminal"
st, j = call("/api/answer-prompt", {"name": "pw-bot", "hash": H(3), "text": "hunter2"})
check("rc 4 (a secret prompt) -> 400 with 'type it in the terminal'", (st, j.get("secret"), "terminal" in j.get("error", "")), (400, True, True))
ST["answer_rc"], ST["answer_err"] = 2, "cct answer: refused: not the human"
check("rc 2 (cct says the caller is not the human) -> 403", call("/api/answer-prompt", {"name": "perm-bot", "hash": H(1), "picks": [1]})[0], 403)
ST["answer_rc"], ST["answer_err"] = 0, ""
app._CCT_FEATS.update(t=0.0); ST["features"] = []; ST["calls"].clear()
st, j = call("/api/answer-prompt", {"name": "perm-bot", "hash": H(1), "picks": [1]})
app._PRM.update(t=0.0)
v2 = call("/api/prompts")[1]
check("a cct without the answer-prompts feature: not supported, never run (an unknown verb would spawn an agent)", (st, v2["supported"], [c for c in ST["calls"] if c[0][1] in ("prompts", "answer")]), (501, False, []))
ST["features"] = ["answer-prompts"]; app._CCT_FEATS.update(t=0.0); app._PRM.update(t=0.0)
view()
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip browser part: no playwright"); sys.exit(1 if bad else 0)
errs = []
with sync_playwright() as p:
    br = p.chromium.launch(); pg = br.new_page(viewport={"width": 1400, "height": 900}); pg.on("pageerror", lambda e: errs.append(str(e)))
    _wff = pg.wait_for_function
    def _named_wait(js, *a, **k):   # a gate failure used to say only "wait_for_function timed out": name WHICH wait (8 failures on 2026-12-08, never alone)
        try: return _wff(js, *a, **k)
        except Exception as e: raise RuntimeError(f"wait never came true: {js[:200]!r} (page: {pg.evaluate('document.querySelectorAll(`#prml .pc`).length')} prompt cards)") from e
    pg.wait_for_function = _named_wait
    pg.goto(B + "/"); pg.wait_for_function("window.__dkReady", timeout=30000)
    pg.wait_for_function("!document.getElementById('prmtab').hidden", timeout=30000)
    check("the 'Input needed' tab shows with the count of waiting agents", (pg.inner_text("#prmn"), pg.is_visible("#prmtab")), ("4", True))
    check("the agent's row gets an 'input needed' mark (a generated rule)", "input needed" in pg.evaluate("document.getElementById('prmstyle').textContent") and "perm-bot" in pg.evaluate("document.getElementById('prmstyle').textContent"), True)
    pg.click("#prmtab"); pg.wait_for_selector("#prml .pc", timeout=30000)
    cards = lambda: pg.evaluate("[...document.querySelectorAll('#prml .pc')].map(c=>c.dataset.t)")
    check("one card per waiting agent", cards(), ["perm-bot", "multi-bot", "pw-bot", "farhost:far-bot"])
    c = lambda t: f"#prml .pc[data-t='{t}']"
    check("the screen tail is shown as-is in a monospace block", "Allow Bash(ls)?" in pg.inner_text(c("perm-bot") + " pre.ptail"), True)
    check("options are big buttons (44 px+), the selected one marked", pg.evaluate("(s=>{const b=[...document.querySelectorAll(s+' [data-pick]')];return [b.length,b.every(x=>x.getBoundingClientRect().height>=43.9),b[0].classList.contains('sel')]})", c("perm-bot")), [3, True, True])
    check("a single-select card has no text box and a key row Enter/Esc/Up/Down/Tab", (pg.locator(c("perm-bot") + " .ptxt").count(), pg.evaluate("(s=>[...document.querySelectorAll(s+' [data-key]')].map(b=>b.dataset.key))", c("perm-bot"))), (0, ["Enter", "Esc", "Up", "Down", "Tab"]))
    check("multi-select: checkboxes (initial state from the screen) + Submit; a text box because free text is allowed", (pg.evaluate("(s=>[...document.querySelectorAll(s+' input[type=checkbox]')].map(c=>c.checked))", c("multi-bot")), pg.locator(c("multi-bot") + " .psub").count(), pg.locator(c("multi-bot") + " .ptxt").count()), ([False, True, False], 1, 1))
    check("a secret prompt: the notice, NO text box, NO option buttons, only Enter/Esc", (pg.locator(c("pw-bot") + " .ptxt").count(), "type it in the terminal" in pg.inner_text(c("pw-bot")), pg.evaluate("(s=>[...document.querySelectorAll(s+' [data-key]')].map(b=>b.dataset.key))", c("pw-bot"))), (0, True, ["Enter", "Esc"]))
    ST["calls"].clear(); pg.click(c("perm-bot") + " [data-pick='2']"); pg.wait_for_function("document.querySelector(\"#prml .pc[data-t='perm-bot'] .pres\").textContent.includes('answered')", timeout=30000)
    check("tapping an option answers with that pick and the screen hash that was read", [x[0][2:] for x in answers()], [["--dash-proof", "--hash", H(1), "--pick", "2", "--", "perm-bot"]])
    ST["calls"].clear(); pg.check(c("multi-bot") + " input[data-n='3']"); pg.click(c("multi-bot") + " .psub"); pg.wait_for_function("document.querySelector(\"#prml .pc[data-t='multi-bot'] .pres\").textContent.includes('answered')", timeout=30000)
    check("multi-select Submit sends the CHECKED set", [x[0][2:] for x in answers()], [["--dash-proof", "--hash", H(2), "--pick", "2", "--pick", "3", "--", "multi-bot"]])
    ST["calls"].clear(); pg.fill(c("farhost:far-bot") + " .ptxt", "go on"); pg.press(c("farhost:far-bot") + " .ptxt", "Enter"); pg.wait_for_function("document.querySelector(\"#prml .pc[data-t='farhost:far-bot'] .pres\").textContent.includes('answered')", timeout=30000)
    check("the text box answers with the typed text on a remote agent (host:name)", [x[0][2:] for x in answers()], [["--dash-proof", "--hash", H(4), "--text", "go on", "--", "farhost:far-bot"]])
    ST["calls"].clear(); pg.click(c("pw-bot") + " [data-key='Esc']"); pg.wait_for_function("document.querySelector(\"#prml .pc[data-t='pw-bot'] .pres\").textContent.length>0", timeout=30000)
    check("a key button presses a single allowlisted key", [x[0][2:] for x in answers()], [["--dash-proof", "--hash", H(3), "--keys", "Esc", "--", "pw-bot"]])
    # stale: the server says the screen moved; the card is re-read with the NEW screen
    ST["answer_rc"], ST["answer_err"] = 3, "cct answer: the screen changed"
    ST["rows"] = [dict(ROWS[0], tail="Allow Bash(rm)?\n❯ 1. Yes\n  2. No", screen_hash=H(9), options=[{"n": 1, "label": "Yes", "selected": True}, {"n": 2, "label": "No", "selected": False}])]
    pg.evaluate("PRM.supported=false")   # the 10 s poll stands down: only the answer's own re-read may refresh the card
    pg.click(c("perm-bot") + " [data-pick='1']")
    pg.wait_for_function("document.querySelector(\"#prml .pc[data-t='perm-bot'] pre\") && document.querySelector(\"#prml .pc[data-t='perm-bot'] pre\").textContent.includes('rm')", timeout=30000)   # well inside the 10 s poll: the answer itself re-reads the card
    check("a stale answer is refused and the card shows the NEW screen (and hash)", (cards(), pg.get_attribute(c("perm-bot"), "data-h")), (["perm-bot"], H(9)))
    ST["rows"] = []
    pg.wait_for_function("!document.querySelector('#prml .pc')", timeout=30000)
    check("with nobody waiting the tab count clears and the panel says so", (pg.is_visible("#prmn"), "No agent is waiting" in pg.inner_text("#prml")), (False, True))
    ST["rows"] = ROWS; pg.evaluate("PRM.supported=true"); pg.wait_for_selector("#prml .pc", timeout=30000)
    pg.set_viewport_size({"width": 390, "height": 844}); pg.wait_for_function("innerWidth===390 && document.querySelector('#prml .pc')", timeout=30000)
    try: pg.wait_for_function("(()=>{const b=[...document.getElementById('prml').querySelectorAll('[data-pick],.popts label')];return b.length>0&&b.every(x=>x.getBoundingClientRect().height>=44)})()", timeout=10000)   # (the 390 px layout settles a moment after the resize: poll, never one read; the check below still says it)
    except Exception: pass
    check("phone width (390): the cards fit without sideways scrolling, option buttons stay 44 px+", pg.evaluate("(()=>{const p=document.getElementById('prml');const b=[...p.querySelectorAll('[data-pick],.popts label')];return [document.documentElement.scrollWidth<=innerWidth+1,p.scrollWidth<=p.clientWidth+1,b.every(x=>x.getBoundingClientRect().height>=44)]})()"), [True, True, True])
    # flake root (prompts_ui red in 7 trains): the 900 ms reload after ANOTHER card's answer rebuilds every card; the feedback of an answer still in flight was written onto the detached old card and the new one stayed empty
    ST["answer_rc"], ST["answer_err"] = 0, ""; pg.set_viewport_size({"width": 1280, "height": 800}); pg.wait_for_function("innerWidth===1280 && document.querySelector('#prml .pc')", timeout=30000)   # the resize has landed, not a 300 ms guess
    pg.evaluate("window.__rf=window.fetch;window.__gate=new Promise(r=>window.__go=r);window.fetch=(u,o)=>String(u).includes('answer-prompt')?window.__gate.then(()=>window.__rf(u,o)):window.__rf(u,o)")   # a gate, not a timer: the answer is held until the test lets it go
    pg.click(c("pw-bot") + " [data-key='Enter']"); pg.evaluate("loadPrompts(true)")
    pg.wait_for_function("document.querySelector(\"#prml .pc[data-t='pw-bot'] .pres\").textContent==='pressing…'", timeout=10000)
    check("a forced re-render while an answer is in flight keeps its feedback line ('pressing...')", pg.inner_text(c("pw-bot") + " .pres"), "pressing…")
    pg.evaluate("window.__rl0=prmAt;window.__go()")   # prmAt = when the last /api/prompts read finished: the 900 ms reload after the answer moves it
    pg.wait_for_function("document.querySelector(\"#prml .pc[data-t='pw-bot'] .pres\").textContent.includes('answered')", timeout=10000)
    check("... and the result lands on the live card", "answered" in pg.inner_text(c("pw-bot") + " .pres"), True)
    pg.wait_for_function("prmAt>window.__rl0", timeout=30000); pg.evaluate("window.fetch=window.__rf")   # wait for that reload to really land (it used to be a 1100 ms sleep), so a page error in it is still caught below

    # P0 2026-12-21: the countdown permission fixture -> the row `cct prompts --json` emits (built by
    # the REAL detect; the cct subprocess here is a fake) -> the card renders its two option buttons
    _root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    _fpane = "".join(l for l in open(os.path.join(_root, "test", "formpanes", "claude-permission-countdown.txt")) if not l.startswith("# "))
    cdet = cprm.detect("claude", _fpane, quiet=30.0, idle=True)
    assert (cdet.kind, cdet.form, len(cdet.options)) == ("permission", "permission", 2), cdet
    ST["rows"] = [{"name": "cd-bot", "host": os.environ["CCT_HOST"], "engine": "claude", "since": 1, "age_s": 7, **cdet.as_dict()}]
    app._PRM.update(t=0.0)
    pg.wait_for_function("(h)=>{loadPrompts(true);return PRM.rows.length===1&&PRM.rows[0].hash===h}", arg=cdet.screen_hash, timeout=20000)
    cdc = "#prml .pc[data-t='cd-bot']"
    check("the countdown fixture's card shows exactly its two options as buttons", pg.evaluate("(s)=>{const b=[...document.querySelectorAll(s+' [data-pick]')];return [b.length,b.map(x=>x.textContent)]}", cdc), [2, ["1. Yes", "2. No"]])
    check("claude's highlighted Yes is marked selected, the countdown sits in the tail", (pg.evaluate("(s)=>document.querySelector(s+' [data-pick]').classList.contains('sel')", cdc), "1:41" in pg.inner_text(cdc + " pre.ptail")), (True, True))
    ST["calls"].clear(); pg.click(cdc + " [data-pick='2']"); pg.wait_for_function("document.querySelector(\"#prml .pc[data-t='cd-bot'] .pres\").textContent.includes('answered')", timeout=30000)
    check("tapping No answers the fixture with its own hash (the ticking countdown does not stale it)", [x[0][2:] for x in answers()], [["--dash-proof", "--hash", cdet.screen_hash, "--pick", "2", "--", "cd-bot"]])
    # a private fleet's agent: cct sends the stub and no hash, so the card has no button that could only fail
    ST["rows"] = [{"name": "cd-bot", "host": os.environ["CCT_HOST"], "engine": "claude", "since": 1, "age_s": 7, **cprm.Detected("permission", "private agent: content not shown").as_dict()}]
    app._PRM.update(t=0.0)
    pg.wait_for_function("()=>{loadPrompts(true);return PRM.rows.length===1&&!PRM.rows[0].hash}", timeout=20000)
    check("a private agent's card: kind and stub, no buttons", (pg.inner_text(cdc + " .ds"), pg.inner_text(cdc + " pre.ptail"), pg.locator(cdc + " button").count()), ("permission", "private agent: content not shown", 0))
    check("no page errors", page_errors(errs), [])
    br.close()
sys.exit(1 if bad else 0)
