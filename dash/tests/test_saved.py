#!/usr/bin/env python3
"""Remembered REVIEW items (Saved tab): save/unsave copy from the Inbox store only. Run: python3 tests/test_saved.py"""
import _bootstrap  # isolate the host profile/DB before importing the app
import os, sys, tempfile
ROOT = tempfile.mkdtemp()  # #24 C2: previews are confined to review roots; this test's files live under one
os.environ["CCT_DASH_REVIEW_ROOTS"] = ROOT
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app
bad = 0
def check(label, got, want):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:60} -> {got!r}" + ("" if ok else f"   expected {want!r}"))
d = tempfile.mkdtemp(dir=ROOT)
app.ANS_FILE, app.SAVED_FILE = os.path.join(d, "a.json"), os.path.join(d, "s.json")
md = os.path.join(d, "r.md"); open(md, "w").write("# hi")
app.save_inbox_store({"r1": {"kind": "review", "name": "ag", "text": "look", "files": [md], "status": "open", "first_seen": 1}, "q1": {"kind": "q", "name": "ag", "text": "?", "status": "open"}})
check("save a review item", app.set_saved("save", "r1", 5)[0], 200)
check("a question cannot be saved", app.set_saved("save", "q1")[0], 404)
check("unknown id", app.set_saved("save", "nope")[0], 404)
check("bad mode", app.set_saved("x", "r1")[0], 400)
v = app.saved_view()["items"]
check("view has the item with fileinfo ok", [(x["id"], x["saved_at"], x["fileinfo"][0]["ok"]) for x in v], [("r1", 5, True)])
app.save_inbox_store({})   # item leaves the Inbox: it stays saved
check("survives the Inbox item", [x["id"] for x in app.saved_view()["items"]], ["r1"])
check("unsave", app.set_saved("unsave", "r1")[1]["saved"], [])
check("unsave twice", app.set_saved("unsave", "r1")[0], 404)
print("\nall passed" if not bad else f"\n{bad} FAILED"); sys.exit(1 if bad else 0)
