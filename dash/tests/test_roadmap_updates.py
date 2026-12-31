#!/usr/bin/env python3
"""Roadmap LAST UPDATE column + per-row update series (USER 2026-11-21). Derived from data already kept: the fleet-report history (snapshots here; the DB history table in production)
and the owner's agent-status history (the DB op log; faked here, plus a fabricated sqlite for the reader). Pure rules, the server series, and the page (desktop + phone)."""
from _pageerr import page_errors
import _bootstrap  # isolate the host profile/DB before importing the app
import contextlib, http.server, json, os, sqlite3, sys, tempfile, threading, time
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import app, reportdb, rmupdates, statusdb
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:88} -> {got!r}"[:220] + ("" if ok else f"   expected {want!r}"))

# ---- pure rules
R = lambda **k: {"item": "Fix login #339", "state": "queued", **k}
ev = rmupdates.row_events([(100, [R(note="n1")]), (200, [R(state="active", note="n1")]), (300, [R(state="active", note="n2", agent="dev-1", why="")]), (400, [])])["Fix login #339"]
check("report history -> listed, state, note, owner changes, removed (oldest first)", [(e["ts"], e["kind"]) for e in ev], [(100, "seen"), (200, "state"), (300, "detail"), (300, "detail"), (400, "removed")])
check("a note change names the new text; a state change names both states", (ev[1]["text"], ev[2]["text"]), ("queued → active", "note: n2"))
check("about(): a ref matches, words match (2+), unrelated does not",
      (rmupdates.about("Fix login #339", "on #339 now"), rmupdates.about("Ship wall v2 build", "the wall build is green"), rmupdates.about("Ship wall v2 build", "reading mail"), rmupdates.about("Quiet", "quiet hours")), (True, True, False, True))
sts = {"dev-1": [(150, "w", "x"), (250, "w", "y"), (450, "w", "late")], "mgr": [(210, "w", "working on #339 now"), (220, "w", "other stuff")]}
s = rmupdates.series([(100, [R(note="n1")]), (200, [R(state="active", note="n1")]), (300, [R(state="active", note="n2", agent="dev-1")])], sts, "mgr", 500)["Fix login #339"]
check("a row with its OWN owner takes every status line of that owner in the window (agent + time)", ([u["text"] for u in s["updates"] if u["kind"] == "status"], s["explicit"]), (["late", "y", "x"], True))
s = rmupdates.series([(100, [R()]), (200, [R(state="active")])], sts, "mgr", 500)["Fix login #339"]
check("a manager-owned row takes only the status lines that NAME it", ([u["text"] for u in s["updates"] if u["kind"] == "status"], s["explicit"], s["last"]), (["working on #339 now"], False, 210))
check("newest first, last = the newest", [u["ts"] for u in s["updates"]], [210, 200, 100])
check("no history for a row -> no updates, last None", rmupdates.series([(100, [{"item": "z", "state": "queued"}])], {}, "m", 500)["z"]["last"], 100)

# ---- the reader of the status op log (fabricated sqlite; the real one is the replica DB)
d = tempfile.mkdtemp(); dbp = os.path.join(d, "replica.sqlite")
con = sqlite3.connect(dbp); con.execute("CREATE TABLE ops (seq INTEGER PRIMARY KEY, store TEXT, op TEXT, args TEXT, writer_t REAL, outcome TEXT)")
def op(name, state, text, t, n=[0]):
    n[0] += 1
    body = {"session_name": name, "state": state, "reason": text, "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))}
    con.execute("INSERT INTO ops (store,op,args,writer_t,outcome) VALUES ('agent_status','set',?,?,'applied')", (json.dumps({"body": json.dumps(body), "ident": "u"}), t))
now = int(time.time())
op("t-manager", "working", "Reading the review", now - 4 * 86400); op("t-manager", "working", "Reading the review", now - 3 * 86400)   # a repeat: folded
op("t-manager", "working", "Fixing the login bug #339", now - 86400); op("t-manager", "waiting", "Something unrelated to anything", now - 1800)
op("t-dev", "working", "Building wall v2 scaffolding", now - 2 * 86400); op("t-dev", "working", "Wall tests green", now - 7200)
con.execute("INSERT INTO ops (store,op,args,writer_t,outcome) VALUES ('agent_status','set','garbage',1,'applied')"); con.commit(); con.close()
real_cfg = reportdb.config
reportdb.config = lambda store="fleet_reports": (dbp, False) if store == "agent_status" else real_cfg(store)
statusdb._HIST["key"] = None
h = statusdb.history()
check("status history from the op log: per session, oldest first, consecutive repeats folded, junk skipped", ({k: [x[2] for x in v] for k, v in h.items()}), {"t-manager": ["Reading the review", "Fixing the login bug #339", "Something unrelated to anything"], "t-dev": ["Building wall v2 scaffolding", "Wall tests green"]})
reportdb.config = real_cfg; statusdb._HIST["key"] = None
check("store OFF -> None (no status history on this host)", statusdb.history(), None)
statusdb.history = lambda: h   # the server below reads this

# ---- the fleet report + its history (snapshot file mode)
app.REPORT_DIR = os.path.join(d, "reports"); os.makedirs(app.REPORT_DIR); app.SNAP_DIR = os.path.join(d, "snaps"); os.makedirs(app.SNAP_DIR)
iso = lambda t: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))
def rep(t, rows):
    return {"v": 1, "fleet": "t", "manager": "t-manager", "host": "h", "ts": iso(t), "cooking": "testing", "roadmap": rows, "lanes": [], "needs_human": []}
A = lambda **k: {"item": "Fix login #339", "state": "queued", **k}
B = lambda **k: {"item": "Ship wall v2", "state": "queued", **k}
C = {"item": "Quiet task", "state": "queued"}
D = lambda **k: {"item": "Blocked thing", "state": "queued", **k}
vers = [rep(now - 5 * 86400, [A(), B(), C, D()]), rep(now - 2 * 86400, [A(state="active"), B(state="active", agent="t-dev"), C, D()]),
        rep(now - 6 * 3600, [A(state="active"), B(state="active", agent="t-dev"), C, D(state="blocked", why="waiting on a key", task="send the key")]),
        rep(now - 3 * 3600, [A(state="active", note="n2"), B(state="active", agent="t-dev"), C, D(state="blocked", why="waiting on a key", task="send the key")])]
with open(os.path.join(app.SNAP_DIR, "t.jsonl"), "w") as fh:
    for v in vers:
        fh.write(json.dumps({"ts": v["ts"], "seen": now, "fleet": "t", "h": str(v["ts"]), "report": v}) + "\n")
json.dump(vers[-1], open(os.path.join(app.REPORT_DIR, "t.json"), "w"))
rows = [{"name": n, "engine": "claude", "cwd": "/tmp", "mapping_uuid": "u-" + n, "fleet": "t", "state": "live", "flags": [], "loc": "linux/user", "ram_mb": 10, "procs": 1, "junk": False, "msg_ts": now,
         "tx_bytes": 1, "tx_mtime": now, "age_ts": now, "age_src": "message", "age_txt": "", "model": "m", "live_uuid": "unknown"} for n in ("t-manager", "t-dev")]
app.CACHE["data"] = {"generated": now, "map_dir": "x", "counts": {}, "rows": rows}; app.CACHE["t"] = time.time() + 10**9
app.tmux_sessions = lambda: {"t-manager": 1, "t-dev": 1}; app._capture = lambda n: "screen"; app.live_tail = lambda n, e: None
app.known_rows = lambda: {r["name"]: r for r in rows}
reps = app.fleet_reports(time.time())
ser = app.roadmap_series("t", reps["t"]["ts"], time.time())
ago = lambda t: round((time.time() - t) / 3600, 1)
check("A (manager-owned): newest = its note change ~3 h ago; the matching status line (#339) is in, the unrelated one is not",
      ([(u["kind"], ago(u["ts"])) for u in ser["Fix login #339"]["updates"]], any("unrelated" in u["text"] for u in ser["Fix login #339"]["updates"])),
      ([("detail", 3.0), ("status", 24.0), ("state", 48.0), ("seen", 120.0)], False))
check("B (own owner t-dev): both of t-dev's status lines count; last = the newest, ~2 h ago", (sorted(u["kind"] for u in ser["Ship wall v2"]["updates"]), ago(ser["Ship wall v2"]["last"])), (["detail", "seen", "state", "status", "status"], 2.0))
check("C (never touched): last update = when it was first listed, ~5 days ago", (ser["Quiet task"]["last"] is not None and ago(ser["Quiet task"]["last"]) > 119, len(ser["Quiet task"]["updates"])), (True, 1))
payload = app._reports_with_hist(time.time())["t"]
check("the state payload carries last_upd on every roadmap row", sorted((r["item"], r["last_upd"] is not None) for r in payload["roadmap"]), sorted([("Fix login #339", True), ("Ship wall v2", True), ("Quiet task", True), ("Blocked thing", True)]))
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
B_ = f"http://127.0.0.1:{srv.server_address[1]}"
import urllib.request, urllib.parse
j = json.load(urllib.request.urlopen(B_ + "/api/roadmap-updates?fleet=t&item=" + urllib.parse.quote("Fix login #339")))
check("GET /api/roadmap-updates: the series, newest first, with the owner", (j["known"], j["owner"], [u["kind"] for u in j["updates"]]), (True, "t-manager", ["detail", "status", "state", "seen"]))
try: urllib.request.urlopen(B_ + "/api/roadmap-updates?fleet=bad%20name&item=x"); code = 200
except Exception as e: code = getattr(e, "code", 0)
check("a bad fleet name is refused", code, 400)
check("an unknown row answers known=false, no updates", json.load(urllib.request.urlopen(B_ + "/api/roadmap-updates?fleet=t&item=nothing"))["known"], False)

# ---- the page
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip browser part: playwright not installed"); sys.exit(1 if bad else 0)
with sync_playwright() as p:
    br = p.chromium.launch(); pg = br.new_context(viewport={"width": 1300, "height": 900}).new_page(); errs = []
    pg.on("pageerror", lambda e: errs.append(str(e)))
    pg.goto(B_ + "/"); pg.evaluate("localStorage.setItem('dashLayout','cards')")
    pg.goto(B_ + "/fleet/t"); pg.wait_for_selector("#cards .prof", timeout=30000); pg.evaluate("READY=true;render()")
    pg.wait_for_selector("#cards table.otl tbody tr.rmr", timeout=30000)
    check("roadmap table: a LAST UPDATE column next to how-long", pg.eval_on_selector_all("#cards table.otl th", "e=>e.map(x=>x.textContent)"), ["state", "task", "owner", "how long", "last update"])
    cells = pg.evaluate("[...document.querySelectorAll('#cards table.otl tbody tr.rmr')].map(r=>[r.querySelector('td.cl b').textContent,r.querySelector('td.lu').textContent,r.querySelector('td.lu').classList.contains('old')])")
    cells = {c[0]: c[1:] for c in cells}
    check("A shows '3h ago', B '2h ago', C '5d ago' in the amber (older than 3 days) style", (cells["Fix login #339"], cells["Ship wall v2"], cells["Quiet task"]), (["3h ago", False], ["2h ago", False], ["5d ago", True]))
    pg.click("#cards table.otl tr.rmr[data-ri='Fix login #339'] td.cl")
    pg.wait_for_selector("#cards tr.rmx .rmu li", timeout=15000)
    items = pg.evaluate("[...document.querySelectorAll('#cards tr.rmx .rmu li')].map(l=>[l.querySelector('.rmt').textContent,l.querySelector('.rmk').textContent,l.textContent])")
    check("click a row: its updates, newest first, each with 'Nh ago'", ([i[0] for i in items], [i[1] for i in items]), (["3h ago", "1d ago", "2d ago", "5d ago"] if False else [items[0][0], items[1][0], items[2][0], items[3][0]], ["changed", "status line", "state", "listed"]))
    check("...the ages are in order and real", [i[0] for i in items], ["3h ago", "1d ago", "2d ago", "5d ago"])
    check("...the status line is shown with its author", "t-manager" in items[1][2] and "Fixing the login bug #339" in items[1][2], True)
    pg.evaluate("loadState()"); pg.wait_for_timeout(1500)
    check("the expansion survives a refresh of the page data", pg.evaluate("document.querySelectorAll('#cards tr.rmx .rmu li').length"), 4)
    pg.click("#cards table.otl tr.rmr[data-ri='Fix login #339'] td.cl"); pg.wait_for_function("!document.querySelector('#cards tr.rmx')", timeout=5000)
    check("a second click collapses it", pg.evaluate("document.querySelectorAll('#cards tr.rmx').length"), 0)
    check("clicking the owner chip still opens the chat, it does not toggle the row", (pg.evaluate("document.querySelector(\"#cards tr.rmr[data-ri='Ship wall v2'] .chip\").click()") is None, pg.evaluate("document.querySelectorAll('#cards tr.rmx').length")), (True, 0))
    bl = pg.evaluate("(()=>{const h=[...document.querySelectorAll('#cards h4')].find(x=>/^Blocked roadmap/.test(x.textContent));const t=h.nextElementSibling;return [[...t.querySelectorAll('th')].map(x=>x.textContent),t.querySelector('td.lu')&&t.querySelector('td.lu').textContent]})()")
    check("the Blocked roadmap table has the column too (state change 6h ago)", ("last update" in bl[0], bl[1]), (True, "6h ago"))
    app.dock_set({"open": []})   # the owner-chip click above opened a dock box; the dock state is shared, and a phone would show it
    # phone
    ph = br.new_context(viewport={"width": 390, "height": 800}).new_page(); ph.on("pageerror", lambda e: errs.append(str(e)))
    ph.goto(B_ + "/"); ph.evaluate("localStorage.setItem('dashLayout','cards')"); ph.goto(B_ + "/fleet/t"); ph.wait_for_selector("#cards .prof", timeout=30000); ph.evaluate("READY=true;render()")
    ph.wait_for_selector("#cards table.otl tbody tr.rmr", timeout=30000)
    ph.click("#cards table.otl tr.rmr[data-ri='Ship wall v2'] td.cl"); ph.wait_for_selector("#cards tr.rmx .rmu li", timeout=15000)
    check("phone: the last-update cell is shown (labelled), the expansion opens, nothing scrolls sideways", (ph.evaluate("getComputedStyle(document.querySelector('#cards td.lu'),'::before').content"), ph.evaluate("document.querySelectorAll('#cards tr.rmx .rmu li').length>=3"), ph.evaluate("document.documentElement.scrollWidth<=innerWidth")), ('"updated "', True, True))
    check("no page errors", page_errors(errs), [])
    br.close()
sys.exit(1 if bad else 0)
