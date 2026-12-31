#!/usr/bin/env python3
"""USER replies to a NEEDS USER row and the owner does not touch the item for 10 min: the harness nudges the owner ONCE (a second reply re-arms it); an update (text change, --needs-check
stamp, row gone) means no nudge; a dormant/dead owner is never nudged (the row says 'owner did not pick up your reply'); a refused send retries later, not at once. Fake clock."""
import _bootstrap  # isolate the host profile/DB before importing the app
import os, sys, tempfile, json, time
t = tempfile.mkdtemp()
os.environ["CCT_DASH_REPORTS"] = t + "/r"; os.environ["CCT_DASH_JOURNAL"] = t + "/j"; os.environ["CCT_DASH_ITEMACT"] = t + "/acts.json"; os.environ["CCT_DASH_NUDGE_LOG"] = t + "/nudges.jsonl"; os.makedirs(t + "/r")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:96} -> {got!r}"[:240] + ("" if ok else f"   expected {want!r}"))
iso = lambda x: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(x))
ITEM = "Should technologist initials on X-ray lead markers count as PHI"
def put(needs):
    json.dump({"v": 1, "fleet": "zz", "manager": "farhost:zz-master", "host": "farhost", "ts": iso(time.time()), "cooking": "x", "roadmap": [], "lanes": [], "needs_human": needs}, open(t + "/r/zz.json", "w"))
ROW = {"name": "farhost:zz-master", "fleet": "zz", "state": "live", "remote": True}
ROWS = [ROW]
app.known_rows = lambda: {r["name"]: r for r in ROWS}
app._remote_hosts = lambda: ["farhost"]; app._local_host_labels = lambda: {"here"}
sent = []; ok = {"v": True}
app.send_message = lambda name, text, now=False, human=False, park=False, asyncmode=False, device=None: (200, {"ok": True, "rc": 0})
def send(name, text, *a):
    sent.append((name, text)); return 200, {"ok": ok["v"], "rc": 0 if ok["v"] else 3}
put([{"item": ITEM, "why": "w"}])
reply = lambda txt: app.report_item_action({"fleet": "zz", "kind": "needs", "item": ITEM, "action": "reply", "answer": txt}, True)
c0, r0 = reply("yes: initials count as PHI, blur them"); check("the reply went out (marker recorded)", (c0, r0.get("error")), (200, None))
T = app.load_acts()["zz"][f"needs|{ITEM}"]["ts"]
step = lambda dt: app._reply_nudges(ROWS, app.fleet_reports(T + dt), T + dt, send)
check("5 min after the reply, untouched: no nudge yet", (step(300), len(sent)), ([], 0))
check("view at 5 min: waiting", app._reports_with_hist(T + 300)["zz"]["needs_human"][0]["rstate"]["state"], "waiting")
check("11 min: exactly one nudge, to the owner", (step(660), len(sent), sent[-1][0]), (["farhost:zz-master"], 1, "farhost:zz-master"))
x = sent[-1][1]
check("text: item, reply, minutes, check/done commands", all(s in x for s in ("The human replied to your blocker 'Should technologist initials", "yes: initials count as PHI", "11 min ago", "You have not updated that item", "--needs-check", "--needs-done")))
check("20 min and a day later: still just the one", (step(1200), step(4000), len(sent)), ([], [], 1))
check("it is logged as kind=reply", json.loads(open(t + "/nudges.jsonl").read().splitlines()[-1])["kind"], "reply")
check("view: still 'waiting', marked nudged", {k: v for k, v in app._reports_with_hist(T + 700)["zz"]["needs_human"][0]["rstate"].items() if k in ("state", "nudged")}, {"state": "waiting", "nudged": True})
# the real pass (nudge_step) runs it: a fresh reply, untouched 11 min later
time.sleep(0.01); reply("via the pass"); T = app.load_acts()["zz"][f"needs|{ITEM}"]["ts"]; n0 = len(sent)
app.nudge_step(ROWS, {}, set(), T + 660, send, app.fleet_reports(T + 660))
app.nudge_step(ROWS, {}, set(), T + 660 + 240, send, app.fleet_reports(T + 660 + 240))   # (the owner may have got another message in the first pass: one per manager per pass)
check("nudge_step itself sends the reply nudge (wired into the sampling pass)", [x for _, x in sent[n0:] if "The human replied" in x and "via the pass" in x] != [])
# second reply re-arms
time.sleep(0.01); reply("and keep the date")
T = app.load_acts()["zz"][f"needs|{ITEM}"]["ts"]
n1 = len(sent)
check("a second reply: nothing before 10 min, then one more nudge", (step(300), len(sent) - n1, step(650), len(sent) - n1), ([], 0, ["farhost:zz-master"], 1))
check("the second text carries the second reply", "and keep the date" in sent[-1][1])
# updated: --needs-check stamps `checked` after the reply
time.sleep(0.01); reply("third")
T = app.load_acts()["zz"][f"needs|{ITEM}"]["ts"]; n = len(sent)
put([{"item": ITEM, "why": "w", "checked": iso(T + 300)}])
check("owner re-confirmed (checked after the reply) at +5 min: no nudge at +11", (step(660), len(sent)), ([], n))
check("view: 'updated'", app._reports_with_hist(T + 700)["zz"]["needs_human"][0]["rstate"]["state"], "updated")
# updated: text change
time.sleep(0.01); reply("fourth")
T = app.load_acts()["zz"][f"needs|{ITEM}"]["ts"]
put([{"item": ITEM, "why": "NEW reason"}])
check("owner edited the row: no nudge, view 'updated'", (step(660), len(sent), app._reports_with_hist(T + 700)["zz"]["needs_human"][0]["rstate"]["state"]), ([], n, "updated"))
# updated: item done (gone)
time.sleep(0.01); put([{"item": ITEM, "why": "w"}]); reply("fifth")
T = app.load_acts()["zz"][f"needs|{ITEM}"]["ts"]
put([])
check("owner dropped the item: no nudge", (step(660), len(sent)), ([], n))
# dormant owner: no nudge, flagged
put([{"item": ITEM, "why": "w"}]); time.sleep(0.01); reply("sixth")
T = app.load_acts()["zz"][f"needs|{ITEM}"]["ts"]
ROW["state"] = "dormant"
check("dormant owner: never nudged", (step(660), len(sent)), ([], n))
check("view: 'nopickup' (owner did not pick up your reply)", app._reports_with_hist(T + 700)["zz"]["needs_human"][0]["rstate"]["state"], "nopickup")
check("not flagged before the 10 min are up", app._reports_with_hist(T + 100)["zz"]["needs_human"][0]["rstate"]["state"], "waiting")
ROW["state"] = "live"
# refused send retries after ASK_RETRY_S, not at once
ok["v"] = False
check("refused send: no marker spent", (step(660), len(sent)), (["farhost:zz-master"], n + 1))
check("...not retried inside the retry window", (step(700), len(sent)), ([], n + 1))
ok["v"] = True
check("...retried after it, once", (step(660 + app.ASK_RETRY_S + 5), len(sent)), (["farhost:zz-master"], n + 2))
check("...and then never again", (step(5000), len(sent)), ([], n + 2))
# a reply older than a day is never nudged (restart / first deploy)
time.sleep(0.01); reply("seventh")
T = app.load_acts()["zz"][f"needs|{ITEM}"]["ts"]
check("a reply older than 24 h is not nudged", (step(app.REPLY_NUDGE_MAX_S + 100), len(sent)), ([], n + 2))
# the needs row text (browser): waiting / updated / owner did not pick up
import subprocess, urllib.request
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip browser part: no playwright"); sys.exit(1 if bad else 0)
D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
from _port import free_port
PORT = free_port()
srv = subprocess.Popen([sys.executable, f"{D}/fixture.py", "--port", str(PORT)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
try:
    for _ in range(60):
        try: urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/sessions", timeout=1); break
        except Exception: time.sleep(0.2)
    with sync_playwright() as p:
        br = p.chromium.launch(); pg = br.new_page(); errs = []
        pg.on("pageerror", lambda e: errs.append(str(e)))
        pg.goto(f"http://127.0.0.1:{PORT}/"); pg.wait_for_function("typeof actTd==='function'", timeout=15000)
        cell = lambda st, a=None: pg.evaluate("([st,a])=>actTd({f:'alpha',kind:'needs',key:'k',owner:'alpha-manager',act:a,rs:{ts:Date.now()/1000-720,answer:'go ahead',state:st,nudged:false}})", [st, a])
        w = cell("waiting", {"action": "reply", "answer": "go ahead", "ts": time.time() - 720})
        check("row: 'replied 12m ago, agent not updated yet'", "agent not updated yet" in w and "replied 12" in w)
        u = cell("updated")
        check("row: updated -> 'agent updated after your reply' (reply text kept)", "agent updated after your reply" in u and "go ahead" in u)
        n = cell("nopickup", {"action": "reply", "answer": "go ahead", "ts": time.time() - 720})
        check("row: dormant owner -> 'owner did not pick up your reply'", "owner did not pick up your reply" in n)
        check("no page errors", errs == [])
        br.close()
finally:
    srv.terminate()
sys.exit(1 if bad else 0)
