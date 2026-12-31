#!/usr/bin/env python3
"""Dash review D1: the DB readers re-read ~/.cct/config on every call and one state build fetched EVERY stored version of EVERY fleet's report three times (journal_update, _hist_n,
_done_recent), only to compare seq numbers. Now:
 * reportdb.environment() parses the profile file only when it changed (stat); an environment variable still wins at once
 * reportdb.rows() / rows(fleet) / history_key(fleet) are memoised on reportdb.stamp() = stat of the sqlite file, its WAL and replica.meta.json: no connection, no query while nothing was written
 * a write is seen by the very next call: a new version in a primary (plain and WAL journal), a replica replaced by a pull
 * READ_STATE describes the store: rows(fleet) no longer overwrites its seq with that fleet's history seq (side bug); the replica age still grows while the rows are memoised
 * errors are never memoised; OFF answers None and drops the memo
 * the dash callers: repeated state builds open no connection; load_status_files asks for the local host names once, not once per host.
Real sqlite files in a temp dir, connections and profile reads counted."""
import _bootstrap  # isolate the host profile/DB before importing the app
import builtins, json, os, sqlite3, sys, tempfile, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
TMP = tempfile.mkdtemp(prefix="rdb-")
PROFILE = os.path.join(TMP, "config"); DB = os.path.join(TMP, "db"); os.makedirs(DB)
os.environ["CCT_PROFILE"] = PROFILE
for k in ("CCT_DB", "CCT_DB_STORES", "CCT_DB_DIR", "CCT_DB_PRIMARY", "CCT_HOST"): os.environ.pop(k, None)
def profile(**kv):
    with open(PROFILE, "w") as fh: fh.write("# test profile\n" + "".join(f"{k}={v}\n" for k, v in kv.items()))
    st = os.stat(PROFILE); os.utime(PROFILE, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))   # a rewrite within the clock tick still counts as a change
profile(CCT_DB="on", CCT_DB_STORES="fleet_reports,agent_status", CCT_DB_DIR=DB, CCT_DB_PRIMARY="local", CCT_HOST="boxa")
import reportdb, statusdb, app
bad = 0
def check(label, ok, extra=""):
    global bad
    ok = bool(ok); bad += not ok
    print(("ok   " if ok else "FAIL ") + label, "" if ok else repr(extra)[:400])
N = {"connect": 0, "profile": 0}
real_connect, real_open = sqlite3.connect, builtins.open
def connect(*a, **k): N["connect"] += 1; return real_connect(*a, **k)
def open_(f, *a, **k):
    if f == PROFILE and not (a and "w" in a[0]): N["profile"] += 1
    return real_open(f, *a, **k)
reportdb.sqlite3.connect = connect; builtins.open = open_
def zero(): N.update(connect=0, profile=0)
iso = lambda t: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))
T = 1_800_000_000
def body(fleet, n, state="queued"): return json.dumps({"v": 1, "fleet": fleet, "manager": fleet + "-m", "host": "boxa", "ts": iso(T + 60 * n), "cooking": "c", "roadmap": [{"item": f"item {n}", "state": state}], "lanes": [], "needs_human": []})
def make(path, wal=False):
    con = real_connect(path)
    if wal: con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA user_version=3"); con.execute("CREATE TABLE fleet_reports (fleet TEXT PRIMARY KEY, body TEXT, seq INTEGER)"); con.execute("CREATE TABLE fleet_report_history (fleet TEXT, seq INTEGER, body TEXT)")
    con.commit(); return con
SEQ = [0]
def put(con, fleet, n, state="queued"):
    SEQ[0] += 1; b = body(fleet, n, state)
    con.execute("INSERT OR REPLACE INTO fleet_reports VALUES (?,?,?)", (fleet, b, SEQ[0])); con.execute("INSERT INTO fleet_report_history VALUES (?,?,?)", (fleet, SEQ[0], b)); con.commit()

# ---- 1 the profile
zero(); e = [reportdb.environment() for _ in range(50)]
check("1 the profile file is parsed ONCE for 50 calls", N["profile"] <= 1 and e[0]["CCT_DB"] == "on" and e[49]["CCT_HOST"] == "boxa", N)
os.environ["CCT_HOST"] = "fromenv"
check("1 an environment variable still wins, at once", reportdb.environment()["CCT_HOST"] == "fromenv", "")
del os.environ["CCT_HOST"]; zero(); profile(CCT_DB="on", CCT_DB_STORES="fleet_reports,agent_status", CCT_DB_DIR=DB, CCT_DB_PRIMARY="local", CCT_HOST="boxb")
check("1 an edited profile is read again by the next call (once)", reportdb.environment()["CCT_HOST"] == "boxb" and reportdb.environment()["CCT_HOST"] == "boxb" and N["profile"] == 1, N)
check("1 the dict handed out is the caller's own (changing it does not poison the next call)", reportdb.environment().pop("CCT_DB") == "on" and reportdb.environment()["CCT_DB"] == "on", "")

# ---- 2 a primary, plain and WAL
for wal in (False, True):
    kind = "WAL" if wal else "plain"; P = os.path.join(DB, "primary.sqlite")
    for x in (P, P + "-wal", P + "-shm"):
        if os.path.exists(x): os.rename(x, x + f".old{int(wal)}")
    reportdb._ROWS.clear(); SEQ[0] = 0; con = make(P, wal)
    for n in range(3): put(con, "alpha", n)
    put(con, "beta", 0)
    zero(); first = reportdb.rows(); hist = reportdb.rows("alpha"); c1 = N["connect"]
    check(f"2 {kind}: the first read queries (current reports + one fleet's history)", c1 == 2 and len(first) == 2 and [s for _b, s in hist] == [1, 2, 3], (c1, hist))
    zero(); again = [reportdb.rows() for _ in range(20)] + [reportdb.rows("alpha") for _ in range(20)] + [reportdb.history_key("alpha") for _ in range(20)]
    check(f"2 {kind}: 60 more reads while nothing was written: NO connection, the same rows", N["connect"] == 0 and again[0] == first and again[20] == hist and again[40] == ("db", (1, 2, 3)), N)
    put(con, "alpha", 3, "done")
    zero(); h2 = reportdb.rows("alpha"); k2 = reportdb.history_key("alpha"); r2 = reportdb.rows()
    check(f"2 {kind}: a new version is seen by the very next call (the writer still has the file open)", [s for _b, s in h2] == [1, 2, 3, 5] and k2 == ("db", (1, 2, 3, 5)) and json.loads(dict((json.loads(b)["fleet"], b) for b, _s in r2)["alpha"])["roadmap"][0]["state"] == "done"
          and N["connect"] == 2, (h2 and [s for _b, s in h2], k2, N))
    check(f"2 {kind}: READ_STATE is the STORE's newest seq (5), not the history of the fleet read last (side bug: rows('beta') set it to 4)", reportdb.rows("beta") and reportdb.READ_STATE == {"role": "primary", "seq": 5, "replica_age_s": 0}, reportdb.READ_STATE)
    check(f"2 {kind}: a fleet without history: an empty list, an empty key", reportdb.rows("nobody") == [] and reportdb.history_key("nobody") == ("db", ()), "")
    con.close()
    zero(); check(f"2 {kind}: the writer closed (a WAL is folded into the file): still the right rows", [s for _b, s in reportdb.rows("alpha")] == [1, 2, 3, 5] and N["connect"] <= 1, N)

# ---- 3 the dash callers
app._JD.clear(); app._JDKEY.clear(); app._HN.clear(); app._DR.clear()
reps = {f: {"ts": T} for f in ("alpha", "beta")}
def build():
    app.journal_update(reps); return [(app._hist_n(f), app._done_recent(f, T + 3600)) for f in reps]
first = build(); zero(); t0 = time.perf_counter(); later = [build() for _ in range(25)]; ms = (time.perf_counter() - t0) * 1000 / 25
check(f"3 25 more state builds (journal_update + _hist_n + _done_recent for 2 fleets): no connection, the profile not read, the same answers ({ms:.2f} ms each)", N == {"connect": 0, "profile": 0} and all(x == first for x in later) and first[0][0] == 4, (N, first))
con = real_connect(os.path.join(DB, "primary.sqlite")); put(con, "beta", 1, "done"); con.close()
after = build()
check("3 a new version of one fleet: its numbers move (beta: 2 items ever, 1 done), the other fleet's stay", after[1][0] == 2 and [d["item"] for d in after[1][1]] == ["item 1"] and after[0] == first[0], after)
calls = [0]; real_lh = statusdb.local_hosts
def lh(): calls[0] += 1; return real_lh()
statusdb.local_hosts = lh; real_rows = statusdb.rows
statusdb.rows = lambda: {"boxb": [{"session_name": "a"}, {"session_name": "b"}], "other": [{"session_name": "x"}], "third": [], "fourth": []}
app._DC["st"] = (0, None); got = app.load_status_files()
check("3 load_status_files: the local host names are asked for ONCE (not once per host), only this box's rows are kept", calls[0] == 1 and [r["session_name"] for r in got] == ["a", "b"], (calls[0], got))
statusdb.local_hosts = real_lh; statusdb.rows = real_rows

# ---- 4 a replica
profile(CCT_DB="on", CCT_DB_STORES="fleet_reports", CCT_DB_DIR=DB)
R = os.path.join(DB, "replica.sqlite"); META = os.path.join(DB, "replica.meta.json")
def pull(versions, pulled_at):
    tmp = R + ".new"; con = make(tmp)
    for n in range(versions): put(con, "alpha", n)
    con.close(); os.replace(tmp, R)
    with real_open(META, "w") as fh: json.dump({"pulled_at": pulled_at}, fh)
SEQ[0] = 0; pull(2, time.time() - 100)
zero(); a = reportdb.rows(); age1 = reportdb.READ_STATE.get("replica_age_s"); time.sleep(0.25); b = reportdb.rows(); age2 = reportdb.READ_STATE.get("replica_age_s")
check("4 replica: read once, then memoised; the replica AGE still grows on a memoised read", N["connect"] == 1 and a == b and reportdb.READ_STATE["role"] == "replica" and 99 < age1 < 110 and age2 >= age1 + 0.2, (N, age1, age2))
SEQ[0] = 0; pull(5, time.time())
zero(); h = reportdb.rows("alpha")
check("4 a pull replaced the replica: the very next call reads the new one, the age starts again", len(h) == 5 and N["connect"] == 1 and reportdb.rows() and reportdb.READ_STATE["replica_age_s"] < 5 and reportdb.READ_STATE["seq"] == 5, (len(h), reportdb.READ_STATE))
with real_open(META, "w") as fh: fh.write("{broken")
check("4 a broken meta file: the rows are still served, the age is unknown (None)", len(reportdb.rows()) == 1 and reportdb.READ_STATE["replica_age_s"] is None, reportdb.READ_STATE)

# ---- 5 errors and OFF
os.rename(R, R + ".away")
zero(); e1 = reportdb.rows(); e2 = reportdb.rows(); st = dict(reportdb.READ_STATE)
check("5 the database is missing: [] and the reason in READ_STATE; every call tries again (an error is never memoised)", e1 == [] and e2 == [] and "error" in st and st.get("path") == R and N["connect"] == 2, (st, N))
os.rename(R + ".away", R)
check("5 ... and it works again the moment the file is back", len(reportdb.rows("alpha")) == 5 and reportdb.rows() and "error" not in reportdb.READ_STATE, reportdb.READ_STATE)
con = real_connect(R + ".v99"); con.execute("PRAGMA user_version=99"); con.commit(); con.close(); os.replace(R + ".v99", R)
check("5 a schema this dash does not know: [] with a readable reason", reportdb.rows() == [] and "schema 99" in reportdb.READ_STATE.get("error", ""), reportdb.READ_STATE)
profile(CCT_DB="on", CCT_DB_STORES='"orgs fleet_reports"', CCT_DB_DIR=DB)
check("5 CCT_DB_STORES separated by spaces names two stores, as in cct", reportdb.config("orgs") and reportdb.config("fleet_reports") and reportdb.config("settings") is None)
profile(CCT_DB="off")
check("5 OFF: None (the caller keeps its file path), READ_STATE empty, no key, the memo dropped", reportdb.rows() is None and reportdb.rows("alpha") is None and reportdb.history_key("alpha") is None and reportdb.READ_STATE == {} and reportdb.stamp() is None and not reportdb._ROWS, reportdb.READ_STATE)
builtins.open = real_open
print("FAILED" if bad else "all ok"); sys.exit(1 if bad else 0)
