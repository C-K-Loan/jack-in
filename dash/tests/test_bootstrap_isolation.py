#!/usr/bin/env python3
"""A dash test must never write into, or read from, the live home folder. Found 2026-12-08: _bootstrap isolated 3 of the 30 state paths, so
the send tests appended their fake failures (dormd, host-a:rdorm3, a) to the LIVE dash-failed-sends.jsonl and dash-wakes.jsonl on every gate run:
147 of 148 rows in the live failed-sends file were test rows. Two checks: (1) every CCT_DASH_* path that defaults into the home folder is
sandboxed by `import _bootstrap`, so a new one forces a decision here; (2) importing the app and running its readers opens or lists nothing
under the real home except what _homeaudit.allowed() names with its reason.
The runner applies the same hook to every dash test file."""
import _bootstrap
import _homeaudit
import _t
import os, re, shutil, sys, tempfile, time
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
check = _t.checker("oe", extra='repr', n=400, coerce=True)
ROOT = str(_bootstrap.ROOT)
LIVE = os.path.join(_homeaudit.HOMES[0], ".cct")  # the real one: _bootstrap has moved HOME
check("HOME is the sandbox's", os.environ["HOME"].startswith(ROOT + os.sep), os.environ["HOME"])
# only read under __main__, and its presence switches report snapshots ON: a test instance leaves it unset and writes nothing
SWITCHES = {"CCT_DASH_SNAPSHOTS"}
import glob
# dash refactor: defaults live in app.py, the srv/ modules slices moved them to, the other dash modules and the plugins' dash.py
files = glob.glob(os.path.join(HERE, "*.py")) + glob.glob(os.path.join(HERE, "srv", "*.py")) + glob.glob(os.path.join(HERE, "..", "plugins", "*", "dash*.py"))
src = "".join(open(f, encoding="utf-8").read() for f in sorted(files))
# any spelling: `"VAR", f"{HOME}/..."`, `get("VAR") or f"{HOME}/..."`, `get("VAR") or os.path.expanduser("~/...")`
PATH_DEFAULT = r'"(CCT_DASH_[A-Z0-9_]+)"[^"]{0,60}?f?"(?:\{HOME\}|~)/([^"]*)"'
for form in ('get("CCT_DASH_X", f"{HOME}/.cct/x")', 'get("CCT_DASH_X") or f"{HOME}/.cct/x"', 'get("CCT_DASH_X") or os.path.expanduser("~/.cct/x")'):
    check(f"the pattern finds {form}", re.findall(PATH_DEFAULT, form) == [("CCT_DASH_X", ".cct/x")], re.findall(PATH_DEFAULT, form))
defaults = dict(re.findall(PATH_DEFAULT, src))
check("the dash still declares its home defaults the way this test reads them", len(defaults) >= 38, len(defaults))
for var in sorted(defaults):
    if var in SWITCHES:
        continue
    val = os.environ.get(var, "")
    check(f"{var} is sandboxed by _bootstrap (default ~/{defaults[var]})", val.startswith(ROOT + os.sep), val or "unset: the test would write the live file")
# before `import app`, which puts ~/.local/bin in front
repo_cct = os.path.join(os.path.dirname(HERE), "bin", "cct")
check("`cct` on a test's PATH is this checkout's own bin/cct", shutil.which("cct") == repo_cct, shutil.which("cct"))
sys.path.insert(0, HERE)
# the same hook the runner puts around every test file (_homeaudit.py); its controls run against a throwaway "home"
with tempfile.TemporaryDirectory() as tmp:
    fake, out = os.path.join(tmp, "home"), os.path.join(tmp, "outside")
    os.makedirs(os.path.join(fake, "ok")); os.makedirs(out)
    for name in ("marker.json", "x.db", "ok/code.py"):
        open(os.path.join(fake, name), "w").close()
    os.symlink(os.path.join(fake, "marker.json"), os.path.join(out, "link.json"))
    control = _homeaudit.Audit([fake], {os.path.join(fake, "ok"): "allowed"})
    for event, path in (("open", os.path.join(out, "link.json")), ("sqlite3.connect", os.path.join(fake, "x.db")), ("sqlite3.connect", f"file:{fake}/u.db?mode=ro"),
                        ("os.listdir", fake), ("os.scandir", fake + "/sub"), ("open", os.path.join(fake, "ok", "code.py")), ("sqlite3.connect", ":memory:"), ("open", 3), ("os.stat", fake + "/s")):
        control.hook(event, (path,))
    real = os.path.realpath(fake)
    check("the hook sees a read through a link, a database open, a listing; not allowed paths, memory dbs, descriptors or stat",
          sorted(control.seen) == sorted([f"{real}/marker.json", f"{real}/x.db", f"{real}/u.db", real, f"{real}/sub"]), sorted(control.seen))
audit = _homeaudit.Audit(_homeaudit.homes(), _homeaudit.allowed())
sys.addaudithook(audit.hook)
import app
from srv import declared, inbox, orgs, reports, repos
now = time.time()
for reader in (lambda: reports.fleet_reports(now), orgs.load_orgs, repos.load_fleet_repos, repos.tasks_view, declared.load_status_files, inbox.load_inbox_store,
               lambda: inbox.typed_items(now), lambda: inbox.inbox_history(now), app.nudge_enabled, app.digest_cfg):
    reader()
for attr in ("FAILED_SENDS", "WAKE_LOG", "NUDGE_LOG", "NOREVIVE_FILE", "SENDLOG", "DISK_FILE", "PROC_FILE", "SENDQ_FILE", "VOICE_NOTES_DIR", "VOICE_DIR"):
    val = str(getattr(app, attr))
    check(f"app.{attr} is outside the live ~/.cct", not val.startswith(LIVE + os.sep) and val.startswith(ROOT), val)
# the real thing: a failed send recorded by a test lands in the sandbox (the audit below shows the live file was never opened)
def has_probe(path):
    try:
        return "iso-probe-7f3a" in open(path, encoding="utf-8", errors="replace").read()
    except OSError:
        return False
app.fs_update(add={"id": "iso-probe-7f3a", "ts": time.time(), "name": "iso-probe-7f3a", "text": "isolation probe", "rc": 1, "state": "failed"})
check("a failed send recorded by a test lands in the sandbox file", has_probe(app.FAILED_SENDS), app.FAILED_SENDS)
check("importing the app, its readers and that write opened nothing under the real home that _homeaudit.allowed() does not name", not audit.seen, sorted(audit.seen))
print("ALL GREEN" if not check.bad else f"{check.bad} FAILED")
check.finish()