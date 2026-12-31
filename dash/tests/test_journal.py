"""Roadmap history journal: report refreshes are diffed and the transitions appended (derived only). Covers appeared / state / dropped-vs-pruned /
cooking, idempotent refresh, restart without duplicates, seed on first sight, history series, cap/rotate, bad names, many-item atomic appends."""
import _bootstrap  # isolate the host profile/DB before importing the app
import json, os, sys, tempfile
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import app

fails = 0
def check(label, got, want):
    global fails
    ok = got == want
    fails += not ok
    print(("ok   " if ok else "FAIL ") + label, "" if ok else f"-> {got!r} expected {want!r}")

app.JOURNAL_DIR = tempfile.mkdtemp()
R = lambda ts, cooking, **items: {"fleet": "f1", "ts": ts, "cooking": cooking, "roadmap": [{"item": k, "state": v} for k, v in items.items()]}
J = lambda: [(e["k"], e.get("item"), e.get("from") or e.get("last") or e.get("state"), e.get("to")) for e in app.journal_load("f1")]

app.journal_update({"f1": R(1000, "c1", A="queued", B="active", C="done")})
check("first sight seeds the journal (marked seed), nothing else", [(e["k"], e.get("seed")) for e in app.journal_load("f1")], [("appeared", True)] * 3 + [("cooking", True)])
app.journal_update({"f1": R(1000, "c1", A="queued", B="active", C="done")})
check("same report ts again appends nothing", len(app.journal_load("f1")), 4)
app.journal_update({"f1": R(2000, "c2", A="active", B="active", C="done", D="queued")})
check("state change + new item + cooking change are journaled", J()[4:], [("state", "A", "queued", "active"), ("appeared", "D", "queued", None), ("cooking", None, "c1", "c2")])
app._JSEEN.clear()
app.journal_update({"f1": R(2000, "c2", A="active", B="active", C="done", D="queued")})
check("a restart (memory cleared) re-reads the journal and adds no duplicates", len(app.journal_load("f1")), 7)
app.journal_update({"f1": R(3000, "c2", A="done", D="queued")})
ev = J()[7:]
check("vanished-without-done = dropped; vanished-while-done = pruned; A->done is a state change",
      sorted(ev), sorted([("state", "A", "active", "done"), ("dropped", "B", "active", None), ("pruned", "C", "done", None)]))
h = app.history_view("f1")
S = {x["item"]: x for x in h["entries"] if x["kind"] == "item"}
check("series: A queued->active->done, end done", ([p[0] for p in S["A"]["path"]], S["A"]["end"]), (["queued", "active", "done"], "done"))
check("series: B was DROPPED (never done)", (S["B"]["end"], S["B"]["path"][-1][0]), ("dropped", "gone"))
check("series: C pruned after done still reads as DONE", (S["C"]["end"], [p[0] for p in S["C"]["path"]]), ("done", ["done"]))
check("series: D still queued", S["D"]["end"], "queued")
check("history n counts distinct items, newest first", (h["n"], h["entries"][0]["ts"] >= h["entries"][-1]["ts"]), (4, True))
check("a dropped item that comes back starts a NEW series", (app.journal_update({"f1": R(4000, "c2", A="done", D="queued", B="queued")}), len([x for x in app.history_view("f1")["entries"] if x.get("item") == "B"]))[1], 2)
app.journal_update({"nope/../x": R(5000, "z", A="queued"), "f2": {"fleet": "f2", "ts": None, "cooking": "", "roadmap": []}})
check("bad fleet names and ts-less reports are ignored", sorted(os.listdir(app.JOURNAL_DIR)), ["f1.jsonl"])
many = {f"item-{i:02d}": "queued" for i in range(20)}
app.journal_update({"f3": {"fleet": "f3", "ts": 1, "cooking": "x" * 160, "roadmap": [{"item": k + "y" * 100, "state": v} for k, v in many.items()]}})
check("20 long items append as whole valid lines", (len(app.journal_load("f3")), all(l.endswith("\n") for l in open(f"{app.JOURNAL_DIR}/f3.jsonl"))), (21, True))
app.JOURNAL_MAX_LINES, app.JOURNAL_KEEP_LINES = 30, 10
app.journal_update({"f3": {"fleet": "f3", "ts": 2, "cooking": "y", "roadmap": []}})
check("a journal past its cap is rewritten to the newest lines (tmp+rename)", (len(app.journal_load("f3")) <= 31, not os.path.exists(f"{app.JOURNAL_DIR}/f3.jsonl.tmp")), (True, True))
check("hist_n for a fleet without a journal is 0", app._hist_n("nothere"), 0)
sys.exit(1 if fails else 0)
