#!/usr/bin/env python3
"""A status written by `cct agent-status` shows up in the dash on a clean install (the dash used to read only
~/.claude/agent-status while cct writes <CCT_DIR>/status). Everything runs under a throwaway HOME.
Run: python3 tests/test_status_dirs.py"""
import _bootstrap  # noqa: F401  # isolate the host profile/DB before importing the app
import json, os, subprocess, sys, tempfile
DASH = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, DASH)
import app  # noqa: F401  (loads the facade the srv module imports through)
from srv import config, declared

bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label}" + ("" if ok else f": {got!r}, expected {want!r}"))

tmp = tempfile.mkdtemp()
home = os.path.join(tmp, "home")
os.makedirs(home)
env = {"PATH": os.environ["PATH"], "HOME": home, "TMUX_TMPDIR": tmp, "CCT_DB": "off"}
old = os.path.join(home, ".claude", "agent-status")

check("clean install: cct's <HOME>/.cct/status, then the old place", config.resolve_status_dirs(env), [os.path.join(home, ".cct", "status"), old])
check("CCT_DIR moves it", config.resolve_status_dirs({**env, "CCT_DIR": f"{tmp}/c"})[0], f"{tmp}/c/status")
check("CCT_STATUS_DIR wins over CCT_DIR", config.resolve_status_dirs({**env, "CCT_DIR": f"{tmp}/c", "CCT_STATUS_DIR": f"{tmp}/s"})[0], f"{tmp}/s")
check("CCT_STATUS_DIR = the old place: listed once", config.resolve_status_dirs({**env, "CCT_STATUS_DIR": old}), [old])
check("the dash override is the only directory", config.resolve_status_dirs({**env, "CCT_DASH_STATUS_DIR": f"{tmp}/o"}), [f"{tmp}/o"])

# the real writer, then a fresh interpreter for the dash side: its directories are resolved at import
cct = os.path.join(os.path.dirname(DASH), "bin", "cct")
w = subprocess.run([sys.executable, cct, "agent-status", "working", "clean-install", "--name", "demo-a"], env=env, capture_output=True, text=True, timeout=60, check=False)
check("cct agent-status exits 0", (w.returncode, w.stderr if w.returncode else ""), (0, ""))
os.makedirs(old)
with open(os.path.join(old, "older.json"), "w") as fh:
    json.dump({"session_name": "older", "identifier": "older", "state": "done", "reason": "old-writer"}, fh)
read = ("import sys; sys.path.insert(0, sys.argv[1]); import json, app; from srv import declared; "
        "print(json.dumps(sorted((r['session_name'], r['reason']) for r in declared.load_status_files())))")
r = subprocess.run([sys.executable, "-c", read, DASH], env={**env, "CCT_DASH_HOSTS": f"{tmp}/hosts"}, capture_output=True, text=True, timeout=60, check=False)
check("the dash reads what cct wrote, and the old place", json.loads(r.stdout or "null") if r.returncode == 0 else r.stderr[-600:], [["demo-a", "clean-install"], ["older", "old-writer"]])

# one agent in both directories: the newer record wins, in BOTH orders
declared.statusdb.rows = lambda: None
new_dir, old_dir = os.path.join(tmp, "new"), os.path.join(tmp, "older")
declared.STATUS_DIRS = [new_dir, old_dir]

def load(new, old, mtimes=(None, None)):
    for base, rec, mt in zip((new_dir, old_dir), (new, old), mtimes, strict=True):
        os.makedirs(base, exist_ok=True)
        path = os.path.join(base, "x.json")
        with open(path, "w") as fh:
            json.dump(rec, fh)
        if mt:
            os.utime(path, (mt, mt))
    declared._DC["st"] = (0.0, [])
    return [r["reason"] for r in declared.load_status_files()]

def rec(reason, **more):
    return {"session_name": "x", "identifier": "u1", "reason": reason, **more}

early, late = "2026-01-01T10:00:00Z", "2026-01-01T11:00:00"
check("newer in cct's directory wins", load(rec("cct", updated_at=late), rec("old", updated_at=early)), ["cct"])
check("newer in the old directory wins", load(rec("cct", updated_at=early), rec("old", updated_at=late)), ["old"])
check("no timestamp: the newer file wins (cct's)", load(rec("cct"), rec("old"), (2e9, 1e9)), ["cct"])
check("no timestamp: the newer file wins (old)", load(rec("cct"), rec("old"), (1e9, 2e9)), ["old"])
ms = {"session_name": "x", "reason": "ms", "set_at": 1893456000000}
check("older writer (set_at, no identifier) newer: it wins", load(rec("cct", updated_at=early), ms), ["ms"])
check("older writer older: cct's wins", load(rec("cct", updated_at="2031-01-01T00:00:00Z"), ms), ["cct"])
check("older writer in cct's directory, identified record newer", load(ms, rec("old", updated_at="2031-01-01T00:00:00Z")), ["old"])
other = {"session_name": "x", "identifier": "u2", "reason": "other", "updated_at": late}
check("two identifiers are two agents", load(rec("cct", updated_at=early), other), ["cct", "other"])
anon = load({"reason": "a"}, {"reason": "b"})
check("records naming no agent are never merged", anon, ["a", "b"])
check("a file gone before its mtime is read counts as oldest", declared._record_time(os.path.join(tmp, "gone"), {}), 0.0)

print("FAILED" if bad else "ALL GREEN")
sys.exit(1 if bad else 0)
