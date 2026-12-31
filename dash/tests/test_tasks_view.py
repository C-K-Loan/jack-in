#!/usr/bin/env python3
"""Task store view (issue #65): /api/tasks reads the cct task store read-only (DB `tasks` store, else ~/.cct/tasks/*.json), trims/escapes-safe fields,
links #NN / "PR NN" to GitHub only when the project is mapped in fleet-repos.json, and a missing/corrupt store is an empty list, never an error."""
import _bootstrap  # isolate the host profile/DB before importing the app
import json, os, sqlite3, sys, tempfile, urllib.request
D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, D)
tmp = tempfile.mkdtemp()
REAL_HOME = os.environ.get("HOME", "")
os.environ["HOME"] = tmp
os.environ["CCT_DASH_FLEET_REPOS"] = os.path.join(tmp, "fleet-repos.json")
os.environ["CCT_DASH_TASKS"] = os.path.join(tmp, "tasks")
os.environ.setdefault("CCT_DASH_PORT", "8792")
import app, reportdb
os.environ["HOME"] = REAL_HOME
bad = 0
def check(label, ok, extra=""):
    global bad
    bad += not ok
    print(("ok   " if ok else "FAIL ") + label, "" if ok else f"-> {extra}")
v = app.tasks_view()
check("no store at all = empty list, no error", v == {"tasks": [], "total": 0}, v)
os.makedirs(app.TASK_DIR)
def task(proj, n, **kw):
    return {"v": 1, "id": f"{proj}-{n}", "project": proj, "num": n, "title": f"t{n}", "status": "todo", "priority": "low", "assigned_to": "", "ref": "", "history": [], **kw}
doc = {"v": 1, "project": "alpha", "next": 4, "tasks": [
    task("alpha", 1, title="fix <b>x</b> (#12)", status="review", assigned_to="dev-1", history=[{"note": "PR 34"}, {"note": ""}]),
    task("alpha", 2, ref="issue #7 and #7", history="bad"),
    {"id": "", "project": "alpha"}, "junk"]}
json.dump(doc, open(os.path.join(app.TASK_DIR, "alpha.json"), "w"))
json.dump(task("beta", 1), open(os.path.join(app.TASK_DIR, "beta.json"), "w"))   # no "tasks" list: skipped
open(os.path.join(app.TASK_DIR, "corrupt.json"), "w").write("{nope")
v = app.tasks_view()
check("files fallback: only well-formed task rows", [t["id"] for t in v["tasks"]] == ["alpha-1", "alpha-2"], v)
t1 = v["tasks"][0]
check("fields carried (status/assignee/last note), html left raw for the client's esc()", t1["status"] == "review" and t1["assigned"] == "dev-1" and t1["note"] == "PR 34" and "<b>" in t1["title"], t1)
check("unmapped project: numbers stay plain text (no links)", t1["links"] == [] and v["tasks"][1]["links"] == [], v)
json.dump({"alpha": ["acme/widgets"]}, open(app.FLEET_REPOS_FILE, "w"))
v = app.tasks_view()
check("mapped project: #12 and 'PR 34' link to the repo, deduped", [l["n"] for l in v["tasks"][0]["links"]] == [12, 34] and v["tasks"][0]["links"][0]["url"] == "https://github.com/acme/widgets/issues/12" and [l["n"] for l in v["tasks"][1]["links"]] == [7], v)
# DB path: tasks store ON reads task bodies from the replica read-only; OFF falls back to files (rows() None)
check("store OFF: reportdb.task_rows() is None", reportdb.task_rows() is None)
db = os.path.join(tmp, "p.sqlite")
con = sqlite3.connect(db)
con.execute("CREATE TABLE tasks(project TEXT, num INTEGER, body TEXT)")
con.execute("INSERT INTO tasks VALUES('gamma',1,?)", (json.dumps(task("gamma", 1, title="from db")),))
con.execute("INSERT INTO tasks VALUES('gamma',2,'not json')")
con.commit(); con.close()
reportdb.config = lambda store="fleet_reports": (db, True) if store == "tasks" else None
v = app.tasks_view()
check("store ON: rows come from the DB (bad body skipped), not the files", [t["id"] for t in v["tasks"]] == ["gamma-1"] and v["tasks"][0]["title"] == "from db", v)
reportdb.config = lambda store="fleet_reports": (os.path.join(tmp, "missing", "x.sqlite"), True) if store == "tasks" else None
check("store ON but unreadable DB: empty list, no error", app.tasks_view() == {"tasks": [], "total": 0})
# the HTTP route
import threading
srv = app.ThreadingHTTPServer(("127.0.0.1", 0), app.H) if hasattr(app, "H") else None
if srv:
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        r = urllib.request.urlopen(f"http://127.0.0.1:{srv.server_port}/api/tasks", timeout=5)
        check("GET /api/tasks answers JSON", r.status == 200 and "tasks" in json.load(r))
    except Exception as e:
        check("GET /api/tasks answers JSON", False, e)
    srv.shutdown()
else:
    check("GET /api/tasks route present in the handler", 'startswith("/api/tasks")' in open(os.path.join(D, "app.py")).read())
sys.exit(1 if bad else 0)
