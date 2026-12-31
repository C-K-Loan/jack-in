#!/usr/bin/env python3
"""/api/state at fleet size: latency and size budgets on a prod-sized fixture (450 agents, the report and status history in the database), and the rules that keep it there: a stored report
version is parsed once, only new history rows and new status ops are read, a send's transcript is never scanned twice, `cct org runner` is not waited for.
P0 12-25: every click on the phone lagged 3-5 s, because each /api/state re-read every stored version of every fleet's report. Run: python3 tests/test_state_budget.py"""
import _bootstrap  # noqa: F401  isolate the host profile/DB before importing the app
import json, os, socket, sqlite3, sys, threading, time, types, urllib.request
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import fixture

bad = 0
def check(label, got, want):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:96} -> {got!r}" + ("" if ok else f"  expected {want!r}"))

BUDGET_MS, BUDGET_KB = 300, 700   # prod sent 956 KB; this fixture is that size before wire_trim
FLEETS, VERSIONS, OPS = 10, 200, 20000
base, app, stop = fixture.serve(extra=450)
import reportdb, statusdb
from srv import inbox, journal

HOME, ISO = app.HOME, fixture.ISO
DB = f"{HOME}/.cct/db/primary.sqlite"
WORDS = "fix merge gate review rebase test dash chat call plugin journal fleet lane proxy sync".split()
T = lambda i, n: " ".join(WORDS[(i * 7 + k * 3) % len(WORDS)] for k in range(n))

def report(f, v):
    name = f"fleet{f:02d}"
    road = [{"item": f"item {k} {T(k, 4)}", "state": "active", "note": T(k + v // 20, 25)} for k in range(12)]
    road[v % 12]["state"] = ("done", "blocked", "queued")[v % 3]
    return {"v": 1, "fleet": name, "manager": "alpha-manager", "host": "", "ts": ISO(100000 - v * 100), "cooking": T(v, 25), "roadmap": road,
            "lanes": [{"lane": f"l{k}", "agents": ["alpha-dev-1"], "doing": T(k + v // 10, 12)} for k in range(5)], "needs_human": []}

def add_status_op(db, name, reason, age):
    body = json.dumps({"session_name": name, "identifier": name, "state": "working", "reason": reason, "updated_at": ISO(age)})
    db.execute("INSERT INTO ops(op_id,store,op,outcome,writer_t,args) VALUES(?,'agent_status','set','applied',?,?)", (os.urandom(8).hex(), fixture.NOW - age, json.dumps({"ident": name, "body": body})))

def add_version(db, f, v):
    doc = report(f, v)
    seq = db.execute("INSERT INTO ops(op_id,store,op,outcome,writer_t,args) VALUES(?,'fleet_reports','set','applied',?,'{}')", (os.urandom(8).hex(), fixture.NOW)).lastrowid
    db.execute("INSERT INTO fleet_report_history VALUES(?,?,?)", (seq, doc["fleet"], json.dumps(doc)))
    db.execute("DELETE FROM fleet_reports WHERE fleet=?", (doc["fleet"],))
    db.execute("INSERT INTO fleet_reports VALUES(?,?,?)", (doc["fleet"], json.dumps(doc), seq))

def write(fn):
    db = sqlite3.connect(DB)
    fn(db); db.commit(); db.close()

os.makedirs(f"{HOME}/.cct/db/agent-status-local")
db = sqlite3.connect(DB)
db.executescript("PRAGMA journal_mode=WAL; PRAGMA user_version=8;"
                 "CREATE TABLE ops(seq INTEGER PRIMARY KEY AUTOINCREMENT, op_id TEXT UNIQUE, store TEXT, op TEXT, outcome TEXT, writer_t, args TEXT); CREATE INDEX ops_store_seq ON ops(store, seq);"
                 "CREATE TABLE fleet_reports(fleet TEXT, body TEXT, seq INTEGER); CREATE TABLE fleet_report_history(seq INTEGER PRIMARY KEY, fleet TEXT, body TEXT);"
                 "CREATE INDEX fleet_report_history_fleet_seq ON fleet_report_history(fleet, seq); CREATE TABLE agent_status(ident TEXT, writer_host TEXT, body TEXT, deleted INTEGER, seq INTEGER);")
for f in range(FLEETS):
    for v in range(VERSIONS):
        add_version(db, f, v)
rows = app.CACHE["data"]["rows"]
for i, r in enumerate(rows):
    st = {"session_name": r["name"], "identifier": r["mapping_uuid"], "state": "blocked" if i % 8 == 0 else "working", "reason": ("HARD: " if i % 8 == 0 else "") + T(i, 70), "task": T(i, 8) if i % 2 else "", "updated_at": ISO(100 + i)}
    db.execute("INSERT INTO agent_status VALUES(?,?,?,0,?)", (r["mapping_uuid"] or r["name"], socket.gethostname(), json.dumps(st), i))
for i in range(OPS):
    add_status_op(db, rows[i % len(rows)]["name"], T(i, 20), OPS - i)
db.commit(); db.close()
os.environ.update(CCT_DB="on", CCT_DB_STORES="fleet_reports,agent_status", CCT_DB_PRIMARY="local", CCT_HOST=socket.gethostname())
reportdb._PROFILE.clear()

def get():
    app._SP["t"] = 0.0   # every poll after the memo window builds again
    t = time.perf_counter()
    body = urllib.request.urlopen(base + "/api/state", timeout=60).read()
    return (time.perf_counter() - t) * 1000, body

cold_ms, body = get()
state = json.loads(body)
check("the fixture is the real shape: database reports with history, a status for many agents", (len(state["fleet_reports"]) >= FLEETS, state["fleet_reports"]["fleet00"]["hist_n"] > 0, len(state["declared"]) > 200), (True, True, True))
real_trim, app.wire_trim, app._SBODY["e"] = app.wire_trim, lambda st: st, (None, None)
untrimmed = len(get()[1])
app.wire_trim, app._SBODY["e"] = real_trim, (None, None)
check(f"size: /api/state stays under {BUDGET_KB} KB ({len(body) // 1024} KB; {untrimmed // 1024} KB untrimmed)", (len(body) < BUDGET_KB * 1024, untrimmed > 850 * 1024), (True, True))

def budget(label, act):
    best = min((act(), get()[0])[1] for _ in range(3))   # best of 3: a loaded test machine must not make this red, a slow build still does
    check(f"latency: {label} under {BUDGET_MS} ms ({best:.0f} ms; first ever {cold_ms:.0f} ms)", best < BUDGET_MS, True)

parsed = len(journal._VERSIONS)
budget("after a status write", lambda: write(lambda db: add_status_op(db, "alpha-dev-1", f"step {os.urandom(4).hex()}", 1)))
budget("a minute later", lambda: (write(lambda db: add_status_op(db, "alpha-manager", f"on item 3 {os.urandom(4).hex()}", 1)), app._RMU.clear()))
check("neither parsed a stored report version again", len(journal._VERSIONS) - parsed, 0)
before = len(journal._VERSIONS)
n = [VERSIONS]
budget("after a new report version", lambda: (n.__setitem__(0, n[0] + 1), write(lambda db: add_version(db, 3, n[0])), app._RMU.clear()))
check("three new versions = three versions parsed", len(journal._VERSIONS) - before, 3)

# --- history rows: only new ones are read, the same list while nothing is new
a = reportdb.rows("fleet00")
write(lambda db: add_status_op(db, "alpha-dev-1", "x", 1))
check("a write to another store leaves a fleet's history list as it is", reportdb.rows("fleet00") is a, True)
write(lambda db: add_version(db, 0, VERSIONS + 5))
b = reportdb.rows("fleet00")
check("a new version is appended to it", (len(b), b[:-1] == a, json.loads(b[-1][0])["ts"]), (VERSIONS + 1, True, ISO(100000 - (VERSIONS + 5) * 100)))
write(lambda db: db.execute("DELETE FROM fleet_report_history WHERE seq=(SELECT MIN(seq) FROM fleet_report_history WHERE fleet='fleet00')"))
check("a history that is no extension of the held one is read in full", [r[1] for r in reportdb.rows("fleet00")] == [r[1] for r in b[1:]], True)
c = reportdb.rows("fleet00")
os.rename(DB, DB + ".old")
src, dst = sqlite3.connect(DB + ".old"), sqlite3.connect(DB)
src.backup(dst); src.close(); dst.close()
d = reportdb.rows("fleet00")
check("a replaced database file (a replica pull) is read in full", (d == c, d is c), (True, False))
check("journal_load: unchanged rows are not derived again, and the caller gets its own list", (app.journal_load("fleet00") == app.journal_load("fleet00"), app.journal_load("fleet00") is app.journal_load("fleet00")), (True, False))
check("a body that is no report is remembered as none", (journal.clean_version("fleet00", "{}"), journal.clean_version("fleet00", "{}")), (None, None))

# --- status history: only new ops are read
h1 = statusdb.history()
check("nothing new: the same object", statusdb.history() is h1, True)
write(lambda db: (add_status_op(db, "beta-dev", "first new line", 2), add_status_op(db, "beta-dev", "second new line", 1),
                  db.execute("INSERT INTO ops(op_id,store,op,outcome,writer_t,args) VALUES('junk','agent_status','set','applied',0,'not json')")))
h2 = statusdb.history()
check("new ops are appended to that agent's lines only", ([t for _, _, t in h2["beta-dev"][-2:]], h2["alpha-dev-2"] is h1["alpha-dev-2"], len(h1["beta-dev"]) + 2 == len(h2["beta-dev"])), (["first new line", "second new line"], True, True))
write(lambda db: db.execute("DELETE FROM ops WHERE seq > (SELECT MAX(seq) - 3 FROM ops WHERE store='agent_status') AND store='agent_status'"))
check("a log that lost ops (a pull of an older copy) is read in full", statusdb.history()["beta-dev"] == h1["beta-dev"], True)

# --- the roadmap series: derived again when its inputs changed, not because a minute passed
app._RMU.clear(); s1 = app.roadmap_series("fleet01", "x", fixture.NOW)
app._RMU.clear(); s2 = app.roadmap_series("fleet01", "x", fixture.NOW + 60)
check("a minute later, nothing new: the same series object", s1 is s2, True)
write(lambda db: add_status_op(db, "alpha-manager", "note on item 3 " + T(3, 4), 0))
app._RMU.clear(); s3 = app.roadmap_series("fleet01", "x", fixture.NOW + 120)
check("the owner wrote a status line: derived again, and it is in the row", (s3 is s1, any("note on item 3" in u["text"] for r in s3.values() for u in r["updates"])), (False, True))
check("a fleet without history has no series", app.roadmap_series("no-such-fleet", None, fixture.NOW), {})
os.environ["CCT_DB"] = "off"; reportdb._PROFILE.clear(); app._RMU.clear()
check("with the database off the snapshot file is the history (none here)", app.roadmap_series("fleet02", None, fixture.NOW), {})

# --- cct org runner: the first ask waits, a later expiry does not
answers = iter(["scope", "container"])
app._cct = lambda args, timeout: types.SimpleNamespace(returncode=0, stdout=json.dumps({"orgs": [{"org": "A", "runner": next(answers)}]}))
app._RUNNERS_C.update(t=0.0, v={})
check("the first ask fetches", app.org_runners(), {"A": {"runner": "scope"}})
app._RUNNERS_C["t"] = 1.0
old = app.org_runners()
_ = [t.join(10) for t in threading.enumerate() if t.name == "org-runners"]   # one line: the thread may already be done
check("an expired answer is served at once, the next one holds the fresh value", (old, app.org_runners()), ({"A": {"runner": "scope"}}, {"A": {"runner": "container"}}))

# --- a send's transcript is read once: afterwards only what was appended
tr = f"{HOME}/verify.jsonl"
T0 = fixture.NOW
line = lambda i, text: json.dumps({"type": "user", "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(T0 + i)), "message": {"content": text}}) + "\n"
def put(text, mode="a"):
    with open(tr, mode) as fh:
        fh.write(text)
find = lambda want="[from s] hi": inbox.payload_in_transcript(tr, want, T0 - 5)
scans = []
real_scan = inbox._scan_tail
inbox._scan_tail = lambda path, size, seen, *a: (scans.append(size - seen), real_scan(path, size, seen, *a))[1]
put("".join(line(i, "y" * 1000) for i in range(400)), "w")
check("not there", find(), None)
first = os.path.getsize(tr)
put(line(500, "noise"))
check("after one more row only that row is read", (find(), scans[-1] < 300, scans[-2]), (None, True, first))
row = line(501, "[from s] hi")
put(row[:40])
check("half a row is not a hit", find(), None)
put(row[40:])
check("the finished row is found", find(), T0 + 501)
n_scans = len(scans)
put(line(502, "later"))
check("a hit is kept: nothing is read again", (find(), len(scans)), (T0 + 501, n_scans))
put(line(1, "z"), "w")
check("a transcript rewritten shorter is read again", find(), None)
put("".join(line(600 + i, "[from s] big" if i == 0 else "w" * 1000) for i in range(600)))
check("more than 256 KB appended: the wider window finds the row", find("[from s] big"), T0 + 600)
inbox._SCANNED.update({i: (None, 0) for i in range(1100)})
held = len(inbox._SCANNED)
find("[from s] other")
check("the scan memo stays bounded: a new entry drops the oldest", len(inbox._SCANNED), held)

stop()
print(f"{bad} failure(s)")
sys.exit(1 if bad else 0)
