#!/usr/bin/env python3
"""The chat's 'roll back...' item (USER 12-07, cct rollback, claude agents only). Server: /api/rollback GET = `cct rollback <name> --json [--to uuid]` (dry run), POST = `--apply --why` (human only; rc 2 (EXIT_BLOCKED) =
mid-turn -> busy, --wait-idle detached). UI (Chromium desktop + WebKit iPhone 15): the item shows for claude and not for codex, the picker lists the turns, a tap marks the cut and shows cct's note, a
reason is required, confirm posts, mid-turn offers 'wait until idle'. `cct` is a fake."""
import _bootstrap  # isolate the host profile/DB before importing the app
from _phone import seed_dock
import http.server, json, os, sys, tempfile, threading, time, types, subprocess
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import app
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:100} -> {got!r}"[:240] + ("" if ok else f"   expected {want!r}"))
now = int(time.time())
mk = lambda n, eng: {"name": n, "engine": eng, "cwd": "/tmp", "mapping_uuid": "u-" + n, "fleet": "t", "state": "live", "flags": [], "loc": "linux/user", "ram_mb": 10, "procs": 1, "junk": False, "msg_ts": now,
                     "tx_bytes": 1, "tx_mtime": now, "age_ts": now, "age_src": "message", "age_txt": "", "model": "m", "live_uuid": "unknown"}
rows = [mk("qbot", "claude"), mk("cbot", "codex")]
d = tempfile.mkdtemp(); app.SENDLOG = os.path.join(d, "sends.jsonl"); app.DOCK_FILE = os.path.join(d, "dock.json")
open(app.SENDLOG, "w").write("".join(json.dumps({"ts": now - 100 + i, "name": n, "sender": "user", "rc": 0}) + "\n" for i, n in enumerate(["qbot", "cbot"])))
app.CACHE["data"] = {"generated": now, "map_dir": "x", "counts": {}, "rows": rows}; app.CACHE["t"] = time.time() + 10**9
app.tmux_sessions = lambda: {"qbot": 1, "cbot": 1}; app._capture = lambda n: "screen"; app.live_tail = lambda n, e: None
app.known_rows = lambda: {r["name"]: {**r, "mapping_uuid": "u-" + r["name"]} for r in rows}
app.agent_queued = lambda n: 0; app.SENDQ_ON = False
iso = lambda t: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))
def payload(name, view="", since="", anchor=None, limit=150):
    eng = "codex" if name == "cbot" else "claude"
    base = {"name": name, "engine": eng, "live": True, "can_send": True, "state": {"state": "idle"}, "source": "transcript", "file": "f", "model": "m", "live_now": None, "live_reply": False}
    if since == "tok": return 200, {**base, "unchanged": True, "token": "tok"}
    return 200, {**base, "token": "tok", "rev": "r", "items": [{"id": "1", "role": "user", "text": "hi", "ts": iso(now - 50)}], "more": False, "capped": False, "limit": 150, "mtime": 1}
app.chat_payload = payload
TURNS = [{"uuid": f"u{i}-aaaaaaaa", "ts": iso(now - 600 + i * 60), "sender": "human" if i % 2 == 0 else "qbot@user", "text": f"turn {i} text", "cut": False} for i in range(5)]
CALLS = []; MODE = {"apply": 0}
def fake_cct(args, timeout):
    CALLS.append(("cct", list(args)))
    to = args[args.index("--to") + 1] if "--to" in args else ""
    idx = next((i for i, t in enumerate(TURNS) if t["uuid"] == to), len(TURNS))
    ts = [{**t, "cut": i >= idx} for i, t in enumerate(TURNS)]
    return types.SimpleNamespace(returncode=0, stdout=json.dumps({"name": args[1], "turns": ts, "cut": len(TURNS) - idx, "note": "side effects NOT undone: files written, messages sent, PRs opened"}), stderr="")
def fake_run(cmd, **k):
    CALLS.append(("run", list(cmd)))
    return types.SimpleNamespace(returncode=MODE["apply"], stdout="", stderr="refused: some text" if MODE["apply"] not in (0, 2) else "")
POPEN = []
app._cct = fake_cct
app.subprocess = types.SimpleNamespace(run=fake_run, TimeoutExpired=subprocess.TimeoutExpired, Popen=lambda cmd, **k: POPEN.append(list(cmd)), DEVNULL=subprocess.DEVNULL)
# ---- server
c, r = app.rollback_preview("qbot"); check("preview: cct rollback <name> --json, turns oldest first", (c, r["ok"], [t["uuid"] for t in r["turns"]][:2], CALLS[-1][1]), (200, True, ["u0-aaaaaaaa", "u1-aaaaaaaa"], ["rollback", "qbot", "--json"]))
c, r = app.rollback_preview("qbot", to="u2-aaaaaaaa"); check("preview with --to: the cut is cct's (3 cut)", (r["cut"], "--to" in CALLS[-1][1]), (3, True))
check("a codex agent is refused (the item is hidden for it)", app.rollback_preview("cbot")[0], 400)
check("bad message id / unknown agent", (app.rollback_preview("qbot", to="a b;c")[0], app.rollback_preview("nope")[0]), (400, 404))
check("apply: not a human -> 403", app.rollback_apply("qbot", "u2-aaaaaaaa", "why", False, False)[0], 403)
check("apply: a reason is required, a uuid is required", (app.rollback_apply("qbot", "u2-aaaaaaaa", "  ", False, True)[0], app.rollback_apply("qbot", "", "why", False, True)[0]), (400, 400))
c, r = app.rollback_apply("qbot", "u2-aaaaaaaa", "wrong turn", False, True); check("apply: cct rollback --to --apply --why, rc 0 -> ok", (c, r["ok"], CALLS[-1][1][:3], "--apply" in CALLS[-1][1], "wrong turn" in CALLS[-1][1]), (200, True, ["cct", "rollback", "qbot"], True, True))
MODE["apply"] = 2; c, r = app.rollback_apply("qbot", "u2-aaaaaaaa", "x", False, True); check("apply: rc 2 (EXIT_BLOCKED) = mid-turn -> busy, nothing changed", (c, r.get("busy")), (409, True))
MODE["apply"] = 7; c, r = app.rollback_apply("qbot", "u2-aaaaaaaa", "x", False, True); check("apply: rc 7 (EXIT_TAMPER) is NOT mid-turn: a plain refusal with cct's text", (c, r.get("busy"), "refused" in r["error"]), (409, None, True))
MODE["apply"] = 1; c, r = app.rollback_apply("qbot", "u2-aaaaaaaa", "x", False, True); check("apply: another rc shows cct's refusal text", (c, "refused: some text" in r["error"]), (409, True))
MODE["apply"] = 0; c, r = app.rollback_apply("qbot", "u2-aaaaaaaa", "x", True, True); check("apply with wait_idle: detached, queued, --wait-idle passed", (c, r.get("queued"), "--wait-idle" in POPEN[-1]), (202, True, True))
if os.environ.get("DASH_NO_BROWSER"): sys.exit(1 if bad else 0)
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip browser part: playwright not installed"); sys.exit(1 if bad else 0)
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
B = f"http://127.0.0.1:{srv.server_address[1]}"
def run(pg, label, touch):
    tap = (lambda s: pg.tap(s)) if touch else (lambda s: pg.click(s))
    seed_dock(pg, [], [], True); pg.goto(B + "/"); pg.wait_for_selector("#dock", state="attached", timeout=30000); pg.wait_for_function("window.__dkReady", timeout=30000); pg.wait_for_timeout(1000)
    pg.evaluate("openFullChat('cbot','')"); pg.wait_for_selector(".cw.full .cwlog .m", timeout=15000); pg.wait_for_timeout(700)
    check(f"{label}: the item is HIDDEN for a codex agent", pg.evaluate("document.querySelector('.cw.full [data-a=rb]').hidden"), True)
    pg.evaluate("leaveFull()"); pg.wait_for_timeout(300)
    pg.evaluate("openFullChat('qbot','')"); pg.wait_for_function("(()=>{const b=document.querySelector('.cw.full [data-a=rb]');return b&&!b.hidden})()", timeout=15000)
    check(f"{label}: ... and shown for a claude agent", True)
    pg.evaluate("document.querySelector('.cw.full [data-a=rb]').click()"); pg.wait_for_selector("#rbm:not([hidden]) .rbt", timeout=10000)
    check(f"{label}: the picker lists the turns, newest first", pg.evaluate("[...document.querySelectorAll('#rbm .rbt .rbx')].map(e=>e.textContent)") == [f"turn {i} text" for i in (4, 3, 2, 1, 0)])
    tap("#rbm .rbt:nth-child(3)"); pg.wait_for_selector("#rbm .rbc", timeout=10000)
    check(f"{label}: tapping a turn marks the cut (3 messages) and shows cct's note", ("3 messages" in pg.inner_text("#rbm .rbc"), "NOT undone" in pg.inner_text("#rbm .rbnote"), pg.locator("#rbm .rbt.cut").count()), (True, True, 3))
    posts = []; pg.on("request", lambda r: posts.append(r.url) if r.method == "POST" and "/api/rollback" in r.url else None)
    tap("#rbm [data-rbgo='1']"); pg.wait_for_timeout(500)
    check(f"{label}: no reason -> no request is sent at all, it asks for one", ("say why" in pg.inner_text("#rbm .rberr"), len(posts)), (True, 0))
    pg.fill("#rbwhy", "went down the wrong path"); n = len(CALLS); MODE["apply"] = 2
    tap("#rbm [data-rbgo='1']"); pg.wait_for_selector("#rbm [data-rbgo='idle']", timeout=10000)
    check(f"{label}: mid-turn (rc 2): it says nothing changed and offers 'wait until idle'", "mid-turn" in pg.inner_text("#rbm .rberr"))
    MODE["apply"] = 0; POPEN.clear(); tap("#rbm [data-rbgo='idle']"); pg.wait_for_function("document.getElementById('rbm').hidden", timeout=10000)
    check(f"{label}: wait-until-idle runs detached with --wait-idle and the reason, and closes", ("--wait-idle" in POPEN[-1], "went down the wrong path" in POPEN[-1]), (True, True))
    pg.evaluate("document.querySelector('.cw.full [data-a=rb]').click()"); pg.wait_for_selector("#rbm:not([hidden]) .rbt", timeout=10000)
    tap("#rbm .rbt:nth-child(2)"); pg.wait_for_selector("#rbm .rbc", timeout=10000); pg.fill("#rbwhy", "again"); tap("#rbm [data-rbgo='1']"); pg.wait_for_function("document.getElementById('rbm').hidden", timeout=10000)
    ap = [c for k, c in CALLS if k == "run"][-1]
    check(f"{label}: confirm applies: --to the tapped turn, --apply, --why", (ap[ap.index("--to") + 1], "--apply" in ap, ap[ap.index("--why") + 1]), ("u3-aaaaaaaa", True, "again"))
with sync_playwright() as p:
    br = p.chromium.launch(); pg = br.new_page(viewport={"width": 1300, "height": 900}); run(pg, "desktop", False); br.close()
    br = p.webkit.launch(); ctx = br.new_context(**p.devices["iPhone 15"]); pg = ctx.new_page(); run(pg, "iPhone", True); br.close()
sys.exit(1 if bad else 0)
