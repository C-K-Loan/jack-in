#!/usr/bin/env python3
"""Report snapshots (#90 epic 2/3): one append-only row per CONTENT change (not per republish), local, outliving the fleet; diffs name what changed."""
import _bootstrap  # isolate the host profile/DB before importing the app
import os, sys, tempfile, json, time
t = tempfile.mkdtemp()
os.environ["CCT_DASH_SNAPSHOTS"] = t + "/snap"; os.environ["CCT_DASH_JOURNAL"] = t + "/j"; os.environ["CCT_DASH_REPORTS"] = t + "/r"; os.makedirs(t + "/r")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app
app.SNAP_ON = True
bad = 0
def check(label, got, want):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:78} -> {got!r}" + ("" if ok else f"   expected {want!r}"))
def rep(ts, cooking="c", road=(("a", "active"),), needs=()):
    return {"fleet": "zz", "manager": "zz-mgr", "host": "", "ts": ts, "cooking": cooking, "roadmap": [{"item": i, "state": s} for i, s in road],
            "lanes": [], "needs_human": [{"item": n} for n in needs]}
U = lambda r: app.journal_update({"zz": r})
app.SNAP_ON = False; U(rep(999)); app.SNAP_ON = True
check("off by default: a module import never writes the real store", app.snapshot_load("zz"), [])
U(rep(1000)); U(rep(1001)); U(rep(1002))
check("republishing identical content appends nothing (one row)", len(app.snapshot_load("zz")), 1)
U(rep(1003, road=(("a", "done"), ("b", "queued")), needs=("ask",), cooking="new"))
snaps = app.snapshot_load("zz")
check("a content change appends one more", len(snaps), 2)
ch = app.snapshot_changes("zz")
check("the diff names item moved, item added, needs added, cooking", (len(ch), ch[0]["lines"]), (1, ["+ b (queued)", "a: active → done", "NEEDS HUMAN + ask", "cooking: new"]))
U(rep(1004, road=(("b", "queued"),), needs=()))
ch = app.snapshot_changes("zz")
check("removal and a dropped need are named; newest first", (ch[0]["lines"], ch[1]["ts"]), (["- a", "NEEDS HUMAN - ask", "cooking: c"], 1003))
check("the history view carries the changes", len(app.history_view("zz")["changes"]), 2)
app._SNAPH.clear()
U(rep(1005, road=(("b", "queued"),)))
check("after a restart the last hash is re-read: still no duplicate", len(app.snapshot_load("zz")), 3)
mode = oct(os.stat(t + "/snap/zz.jsonl").st_mode & 0o777)
check("store is private (0600) and lives outside the report/journal dirs", (mode, t + "/snap" != app.JOURNAL_DIR), ("0o600", True))
os.remove(t + "/r/zz.json") if os.path.exists(t + "/r/zz.json") else None
check("deleting the fleet's own files leaves the snapshots (outlives the fleet)", len(app.snapshot_load("zz")), 3)
app.SNAP_MAX_BYTES = 10
U(rep(1006, cooking="again"))
check("past the cap the file rotates to .1 (nothing lost)", (os.path.exists(t + "/snap/zz.jsonl.1"), len(app.snapshot_load("zz"))), (True, 1))
sys.exit(1 if bad else 0)
