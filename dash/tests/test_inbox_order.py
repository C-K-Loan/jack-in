#!/usr/bin/env python3
"""Inbox order: the default is NEWEST activity first; a small 'Newest | Priority' toggle (remembered in localStorage) switches to today's priority order (server order: HARD on human first, then
questions, reviews, notes, nudges; oldest first within a kind). One ordering function serves every place the items are listed (the Inbox list and the fleet panel's open questions)."""
from _pageerr import page_errors
import _bootstrap  # isolate the host profile/DB before importing the app
import http.server, os, sys, tempfile, threading, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_H = tempfile.mkdtemp()   # hermetic: never read or write the machine's real typed-item store, answers or nudge log
os.environ["CCT_DASH_ANSWERS"] = os.path.join(_H, "ans.json")
os.environ["CCT_DASH_INBOX_ITEMS"] = os.path.join(_H, "items")
os.environ["CCT_DASH_NUDGE_LOG"] = os.path.join(_H, "nudges.jsonl")
os.environ["CCT_DASH_INBOX"] = os.path.join(_H, "inbox.json")
import app
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:100} -> {got!r}"[:230] + ("" if ok else f"   expected {want!r}"))
NOW = time.time()
def it(i, kind, ago, name, on="", **kw):
    return {"id": i, "name": name, "host": "", "fleet": kw.pop("fleet", ""), "uuid": "u-" + name, "task": "", "state": "", "on": on, "continuing": "", "age_s": ago, "cwd": "", "kind": kind,
            "text": "text " + i, "files": [], "status": "open", "first_seen": NOW - ago, "activity": NOW - ago, "answered_at": None, "present": True, "hist": [], **kw}
# server order = priority; each item now also carries its latest activity
ITEMS = [it("hard-h", "hard", 5000, "a-hard", on="human"), it("q-old", "q", 4000, "b-qold"), it("q-new", "q", 100, "c-qnew"), it("rev", "review", 2000, "d-rev"), it("fyi", "fyi", 50, "e-fyi")]
check("the server's priority order is unchanged (HARD on human, questions oldest first, review, note)", [k for k, _ in sorted(((x["id"], app.inbox_order(x)) for x in ITEMS), key=lambda p: p[1])], ["hard-h", "q-old", "q-new", "rev", "fyi"])
# the server stamps every item with its latest activity (asked / answered / resolved, whichever is newest)
import json
app.ITEMS_DIR = os.environ["CCT_DASH_INBOX_ITEMS"]; os.makedirs(app.ITEMS_DIR, exist_ok=True)
check("the test sandbox is NOT the real ~/.cct store", (app.ITEMS_DIR.startswith(_H), app.ANS_FILE.startswith(_H)), (True, True))
json.dump({"v": 1, "id": "q-000001", "kind": "q", "from": "a", "identifier": "u", "fleet": "f", "host": "", "text": "t", "artifacts": [], "on": "human", "status": "open", "answer": "",
           "ts": "2026-11-04T10:00:00Z", "closed_ts": ""}, open(os.path.join(app.ITEMS_DIR, "q-000001.json"), "w"))
DECL = {"a": {"uuid": "u", "host": "", "fleet": "f", "task": "", "badge": "", "waiting_on": "", "age_s": 1, "parsed": {}}}
v = app.inbox_view(DECL, time.time(), [])
x = next(i for i in v["items"] if i["id"] == "item:q-000001")
check("an open item's activity is when it was asked", x["activity"], x["first_seen"])
st = app.load_inbox_store(); st["item:q-000001"]["answered_at"] = x["first_seen"] + 500; app.save_inbox_store(st)
x = next(i for i in app.inbox_view(DECL, time.time(), [])["items"] if i["id"] == "item:q-000001")
check("... and an answered_at newer than that is its latest activity", x["activity"], x["first_seen"] + 500)
os.remove(os.path.join(app.ITEMS_DIR, "q-000001.json")); app.save_inbox_store({})   # the page's own polls must return NO items: only the fixtures below are on screen
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip browser part: no playwright"); sys.exit(1 if bad else 0)
errs = []
with sync_playwright() as p:
    br = p.chromium.launch(); pg = br.new_page(viewport={"width": 1400, "height": 900}); pg.on("pageerror", lambda e: errs.append(str(e)))
    pg.goto(f"http://127.0.0.1:{srv.server_address[1]}/"); pg.wait_for_function("window.__dkReady", timeout=30000)
    def freeze():   # no poll may replace the fixture items: /api/state hangs from here on, and the one possibly in flight lands first
        pg.evaluate("()=>{const f=efetch;efetch=(u,...a)=>String(u).startsWith('/api/state')?new Promise(()=>{}):f(u,...a)}"); pg.wait_for_timeout(2500)
    def show(items):
        pg.evaluate("""(items)=>{INB={items,open:items.length,parked:0,snoozed:0,hard_open:1,saved_ids:[]};$("inbox").hidden=false;renderInbox(true)}""", items)
    freeze(); show(ITEMS)
    order = lambda: pg.evaluate("[...document.querySelectorAll('#inbl .qc')].map(e=>e.dataset.id)")
    check("default = NEWEST first (by latest activity), whatever the kind", order(), ["fyi", "q-new", "rev", "q-old", "hard-h"])
    check("the toggle shows Newest as the active choice", pg.evaluate("document.querySelector('#inbsort button.on').dataset.s"), "new")
    pg.click("#inbsort button[data-s=prio]")
    check("Priority = today's order (HARD on human, questions oldest first, review, note)", order(), ["hard-h", "q-old", "q-new", "rev", "fyi"])
    check("the choice is remembered in localStorage", pg.evaluate("localStorage.getItem('dashInbSort')"), "prio")
    pg.reload(); pg.wait_for_function("window.__dkReady", timeout=30000)
    freeze(); show(ITEMS)
    check("... and survives a reload", (pg.evaluate("document.querySelector('#inbsort button.on').dataset.s"), order()), ("prio", ["hard-h", "q-old", "q-new", "rev", "fyi"]))
    # an answered/parked item's latest activity (answered_at) counts, not just when it was first asked
    pg.click("#inbsort button[data-s=new]")
    bumped = [dict(x) for x in ITEMS]; bumped[0]["activity"] = NOW + 10
    show(bumped)
    check("an item with a newer activity (answered/reopened) moves to the top", order()[0], "hard-h")
    # the fleet panel's open questions use the same ordering
    qs = [it("q1", "q", 900, "m-one"), it("q2", "q", 10, "m-two")]
    got = pg.evaluate("""(items)=>inbSorted(items.filter(q=>q.kind==="q")).map(x=>x.id)""", qs)
    check("inbSorted (used by the fleet panel too) gives newest first", got, ["q2", "q1"])
    pg.evaluate("localStorage.setItem('dashInbSort','prio')")
    got = pg.evaluate("""(items)=>inbSorted(items).map(x=>x.id)""", qs)
    check("... and the server order in Priority mode", got, ["q1", "q2"])
    check("no page errors", page_errors(errs), [])
    br.close()
sys.exit(1 if bad else 0)
