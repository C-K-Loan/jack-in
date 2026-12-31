#!/usr/bin/env python3
"""History: roadmap items the fleet REPORT marked done feed 'Done today' (not just set-task), and the history rows / Done today list show relative ages ('3 hours ago') with the exact time on hover."""
from _port import free_port
from _pageerr import page_errors
import _bootstrap  # isolate the host profile/DB before importing the app
import json, os, sys, subprocess, tempfile, time, urllib.request
D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, D)
tmp = tempfile.mkdtemp(); REAL_HOME = os.environ.get("HOME", ""); os.environ["HOME"] = tmp
os.environ["CCT_DASH_JOURNAL"] = os.path.join(tmp, "j"); os.environ.setdefault("CCT_DASH_PORT", "8791")
import app
os.environ["HOME"] = REAL_HOME
bad = 0
def check(label, ok, extra=""):
    global bad
    bad += not ok
    print(("ok   " if ok else "FAIL ") + label, "" if ok else f"-> {extra}")
now = 1_800_000_000
os.makedirs(app.JOURNAL_DIR)
ev = [{"ts": now - 90 * 86400, "k": "appeared", "item": "old shipped", "state": "done"},
      {"ts": now - 3 * 86400, "k": "appeared", "item": "seeded done", "state": "done", "seed": True},
      {"ts": now - 7200, "k": "appeared", "item": "pr 1", "state": "active"}, {"ts": now - 3600, "k": "state", "item": "pr 1", "from": "active", "to": "done"},
      {"ts": now - 600, "k": "appeared", "item": "born done", "state": "done"},
      {"ts": now - 500, "k": "appeared", "item": "later", "state": "queued"}, {"ts": now - 100, "k": "state", "item": "later", "from": "queued", "to": "blocked"}]
with open(os.path.join(app.JOURNAL_DIR, "alpha.jsonl"), "w") as fh:
    fh.write("\n".join(json.dumps(e) for e in ev) + "\n")
dr = app._done_recent("alpha", now)
check("done transitions and first-seen-done (non-seed) count, newest first", [x["item"] for x in dr] == ["born done", "pr 1"], dr)
check("seed snapshots, blocked items and items older than 7 days do not count", all(x["item"] not in ("seeded done", "later", "old shipped") for x in dr))
check("a fleet without a journal has none", app._done_recent("nofleet", now) == [])
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip browser arm: no playwright"); sys.exit(1 if bad else 0)
PORT = free_port(); B = f"http://127.0.0.1:{PORT}"
srv = subprocess.Popen([sys.executable, f"{D}/fixture.py", "--port", str(PORT)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
try:
    for _ in range(60):
        try: urllib.request.urlopen(B + "/api/sessions", timeout=1); break
        except Exception: time.sleep(0.2)
    j = json.load(urllib.request.urlopen(B + "/api/state"))
    with sync_playwright() as p:
        b = p.chromium.launch(); pg = b.new_page(viewport={"width": 1400, "height": 900}); errs = []
        pg.on("pageerror", lambda e: errs.append(str(e)))
        pg.goto(B + "/"); pg.wait_for_function("typeof fleetInfo==='function'&&typeof rel==='function'"); pg.wait_for_timeout(1500)
        t = pg.evaluate("""()=>{const n=Date.now()/1000;FREP.alpha={...(FREP.alpha||{}),done_recent:[{item:'shipped the thing',ts:n-3*3600+0},{item:'last week',ts:n-5*86400}]};
          const t0=new Date();t0.setHours(0,0,0,0);return fleetInfo('alpha').today.filter(x=>x.rep).map(x=>x.t)}""")
        midnight_ok = t == ["shipped the thing"] or t == []   # 3 h ago is 'today' except in the first 3 hours after midnight
        check("report-done items from today join Done today (older ones do not)", "last week" not in t and midnight_ok, t)
        pg.evaluate("FREP.alpha.done_recent=[{item:'shipped the thing',ts:Date.now()/1000-30}]")
        t = pg.evaluate("fleetInfo('alpha').today.filter(x=>x.rep).map(x=>x.t)")
        check("a report-done item 30 s old is in today", t == ["shipped the thing"], t)
        h = pg.evaluate("""()=>{const n=Date.now()/1000;return histBody({entries:[{kind:'item',item:'x',end:'done',path:[['active',n-86400*2],['done',n-3600*5]],ts:n-3600*5},{kind:'cooking',ts:n-45,text:'c'}],changes:[{ts:n-120,lines:['l']}]})}""")
        check("history rows say how long ago (days, hours, sec, min)", all(w in h for w in ("2 days ago", "5 hours ago", "sec ago", "2 min ago")), h[:300])
        check("the exact time stays on hover (title)", h.count('class="rel" title="') >= 4)
        check("no page errors", not page_errors(errs), page_errors(errs)[:3])
        b.close()
finally:
    srv.terminate()
sys.exit(1 if bad else 0)
