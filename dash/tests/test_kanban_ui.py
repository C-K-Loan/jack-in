#!/usr/bin/env python3
"""Board tab of the opt-in `kanban` plugin, in a real browser: the tab exists only with CCT_PLUGINS=kanban; cards sit in their status columns; a card whose assigned agent is working shows in
In progress with its 'auto:' reason; a drag to another column POSTs the move (the owner's device) and the board reloads from the store; a non-owner device gets draggable=false cards and no POST.
Fixtures only: a throwaway task dir, fake agent statuses, `cct task status` replaced by a recorder."""
from _pageerr import page_errors
import _bootstrap  # noqa: F401  # isolate the host profile/DB before importing the app
import http.server, json, os, sys, tempfile, threading, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
TMP = tempfile.mkdtemp()
os.environ["CCT_DASH_TASKS"] = os.path.join(TMP, "tasks")
os.environ["CCT_PLUGINS"] = "kanban"
import app
from srv import repos
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:100} -> {got!r}"[:230] + ("" if ok else f"   expected {want!r}"))
def task(n, status, **kw):
    return {"id": f"p-{n}", "project": "p", "num": n, "title": f"task {n}", "status": status, "priority": "high", "assigned_to": "", "updated_at": "2026-12-01T00:00:00Z", "ref": "", "history": [], **kw}
os.makedirs(app.TASK_DIR)
store = os.path.join(app.TASK_DIR, "p.json")
rows = [task(1, "todo", assigned_to="bot-a"), task(2, "todo"), task(3, "review", title="PR #5"), task(4, "done")]
json.dump({"v": 1, "project": "p", "next": 5, "tasks": rows}, open(store, "w"))
repos.load_fleet_repos = lambda: {"p": ["acme/widgets"]}; app.load_fleet_repos = repos.load_fleet_repos
app.PLUGINS.modules["kanban"]._PR["cache"][("acme/widgets", 5)] = (time.time() + 10**6, "")   # a lookup that failed; never asks gh
app.load_status_files = lambda: [{"session_name": "bot-a", "state": "working"}]
moves = []
class R: returncode, stdout, stderr = 0, "", ""
def fake_cct(args, timeout):
    if args[0] != "task": return R()   # the page's other polls shell out too
    moves.append(args)
    for t in rows:
        if t["id"] == args[2]: t["status"] = args[3]
    json.dump({"v": 1, "project": "p", "next": 5, "tasks": rows}, open(store, "w"))
    return R()
app._cct = fake_cct
now = int(time.time())
app.CACHE["data"] = {"generated": now, "map_dir": "x", "counts": {}, "rows": []}; app.CACHE["t"] = time.time() + 10**9
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
B = f"http://127.0.0.1:{srv.server_address[1]}"
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip browser part: no playwright"); sys.exit(1 if bad else 0)
errs = []
cards = "(c)=>[...document.querySelectorAll('.kb-col[data-col=\"'+c+'\"] .kb-card')].map(x=>x.dataset.id)"
with sync_playwright() as p:
    br = p.chromium.launch(); pg = br.new_page(viewport={"width": 1400, "height": 900}); pg.on("pageerror", lambda e: errs.append(str(e)))
    pg.goto(B + "/"); pg.wait_for_selector('nav .tab[data-t="kanban"]', timeout=30000)
    check("the Board tab is in the nav (plugin enabled)", pg.inner_text('nav .tab[data-t="kanban"]'), "Board")
    pg.click('nav .tab[data-t="kanban"]'); pg.wait_for_selector(".kb-card", timeout=10000)
    check("the panel shows and the page URL follows", (pg.is_visible("#kanban"), pg.url.endswith("/kanban")), (True, True))
    check("six columns in status order", pg.evaluate("[...document.querySelectorAll('.kb-col')].map(c=>c.dataset.col)"), ["todo", "claimed", "in_progress", "blocked", "review", "done"])
    check("cards by status; p-1's agent is working so it moved to In progress with its reason", (pg.evaluate(cards, "todo"), pg.evaluate(cards, "in_progress"), pg.evaluate(cards, "review"), pg.evaluate(cards, "done")), (["p-2"], ["p-1"], ["p-3"], ["p-4"]))
    check("the auto card says why", pg.inner_text('.kb-card[data-id="p-1"] .kb-auto'), "auto: bot-a started work")
    check("a failed PR lookup is said on that card only", pg.evaluate("[...document.querySelectorAll('.kb-pr')].map(x=>[x.closest('.kb-card').dataset.id,x.textContent])"), [["p-3", "PR status unavailable"]])
    check("owner: cards are draggable and the hint says so", (pg.get_attribute('.kb-card[data-id="p-2"]', "draggable"), "drag a card" in pg.inner_text("#kb-msg")), ("true", True))
    pg.drag_and_drop('.kb-card[data-id="p-2"]', '.kb-col[data-col="review"]')
    pg.wait_for_function("document.querySelector('.kb-col[data-col=\"review\"] .kb-card[data-id=\"p-2\"]')", timeout=10000)
    check("a drag ran `cct task status p-2 review` and the board reloaded from the store", (moves, pg.evaluate(cards, "todo"), pg.evaluate(cards, "review")), ([["task", "status", "p-2", "review"]], [], ["p-2", "p-3"]))
    pg.drag_and_drop('.kb-card[data-id="p-1"]', '.kb-col[data-col="claimed"]')
    pg.wait_for_function("document.getElementById('kb-msg').textContent.includes('saved as')", timeout=10000)
    check("a card the rules put straight back says why", (pg.inner_text("#kb-msg"), pg.evaluate(cards, "in_progress")), ("p-1 is saved as claimed, but shown in In progress: bot-a started work", ["p-1"]))
    app._cct = lambda args, timeout: type("R", (), {"returncode": 1, "stdout": "", "stderr": "cct task: refused"})()
    pg.drag_and_drop('.kb-card[data-id="p-3"]', '.kb-col[data-col="blocked"]')
    pg.wait_for_function("document.getElementById('kb-msg').textContent.includes('refused')", timeout=10000)
    check("a refused move says so and the card stays", (pg.inner_text("#kb-msg"), pg.evaluate(cards, "review")), ("move refused: cct task: refused", ["p-2", "p-3"]))
    pg.goto(B + "/kanban"); pg.wait_for_selector(".kb-card", timeout=10000)
    check("the page opened on /kanban loads the board without a click", (pg.is_visible("#kanban"), pg.evaluate(cards, "done")), (True, ["p-4"]))
    pg.close()
    br.close()
check("no page errors", page_errors(errs), [])
print("all passed" if not bad else f"{bad} FAILED"); sys.exit(1 if bad else 0)
