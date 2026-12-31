#!/usr/bin/env python3
"""DONE archiving (#90 epic 3/3) is RENDER-side only: a roadmap row done for >48h is flagged archived (the live list hides it, history shows it); the report FILE is never written."""
import _bootstrap  # isolate the host profile/DB before importing the app
import _t
import os, sys, tempfile, json, time, hashlib
t = tempfile.mkdtemp()
os.environ["CCT_DASH_REPORTS"] = t + "/r"; os.environ["CCT_DASH_JOURNAL"] = t + "/j"; os.environ["CCT_DASH_ITEMACT"] = t + "/acts.json"; os.makedirs(t + "/r")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app
check = _t.checker("gw", width=78, want_default=False)
iso = lambda x: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(x))
now = time.time()
road = [{"item": "old done", "state": "done", "since": iso(now - 3 * 86400)}, {"item": "new done", "state": "done", "since": iso(now - 3600)},
        {"item": "old active", "state": "active", "since": iso(now - 5 * 86400)}, {"item": "nodate done", "state": "done"}]
path = t + "/r/zz.json"
json.dump({"v": 1, "fleet": "zz", "manager": "m", "ts": iso(now - 60), "roadmap": road, "lanes": [], "needs_human": []}, open(path, "w"))
before = hashlib.sha1(open(path, "rb").read()).hexdigest(); mt = os.stat(path).st_mtime_ns
app.known_rows = lambda: {}
rm = {x["item"]: x["archived"] for x in app._reports_with_hist(now)["zz"]["roadmap"]}
check("only a done row older than 48h is archived", rm, {"old done": True, "new done": False, "old active": False, "nodate done": False})
check("the report file is untouched (one writer per fleet)", (hashlib.sha1(open(path, "rb").read()).hexdigest(), os.stat(path).st_mtime_ns), (before, mt))
check.finish()