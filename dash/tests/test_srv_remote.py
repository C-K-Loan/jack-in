#!/usr/bin/env python3
"""srv.remote / srv.profile (refactor slice S5): the moved code is reached through app's re-exports, and the branches no other
dash test reaches are closed here (`make dash-cov` needs 100% line+branch for these modules)."""
import _bootstrap  # noqa: F401  # isolate the host profile/DB before importing the app
import gzip, json, os, subprocess, sys, tempfile
from types import SimpleNamespace as NS
from unittest import mock
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want
    bad += not ok
    print(("ok  " if ok else "FAIL"), label, "" if ok else f"-> {got!r}  expected {want!r}")

import app
from srv import profile, remote as R

tmp = tempfile.mkdtemp()

# --- re-exports are the SAME objects, so app.X patches reach the moved code through the facade
check("app re-exports srv.remote", all(getattr(app, n) is getattr(R, n) for n in
      ["_REMOTE", "_RSTAT", "_remote_hosts", "_fan_out", "note_viewer", "IDLE_STEPS", "HOST_META", "_STAT_READY"]))
check("app re-exports srv.profile", app._profile_value is profile._profile_value)
with mock.patch.object(app, "_remote_hosts", lambda: ["zz"]):
    check("an app patch reaches the moved code", R._remote_hosts(), ["zz"])

# --- profile._profile_value: environment first, then the last KEY=VALUE line, missing file = ""
cfg = os.path.join(tmp, "config")
with open(cfg, "w") as fh:
    fh.write("# c\nexport S5KEY=one\nOTHER=x\nS5KEY='two'\n")
with mock.patch.dict(os.environ, {"CCT_PROFILE": cfg}):
    check("profile: last line wins, quotes stripped", profile._profile_value("S5KEY"), "two")
    check("profile: absent key is empty", profile._profile_value("S5NONE"), "")
    with mock.patch.dict(os.environ, {"S5KEY": " env "}):
        check("profile: environment first", profile._profile_value("S5KEY"), "env")
with mock.patch.dict(os.environ, {"CCT_PROFILE": os.path.join(tmp, "nope")}):
    check("profile: missing file is empty", profile._profile_value("S5KEY"), "")

# --- _remote_hosts
hf = os.path.join(tmp, "hosts")
with open(hf, "w") as fh:
    fh.write("# c\nhost-a\n\n  mac  \n")
with mock.patch.object(app, "HOSTS_FILE", hf):
    check("hosts: comments and blanks skipped", R._remote_hosts(), ["host-a", "mac"])
with open(hf, "w") as fh:
    fh.write("host-a label=box-a\nhost-b  # the big one\n  # note\nhost-a\n")
with mock.patch.object(app, "HOSTS_FILE", hf):
    check("hosts: only the ssh alias of a line, never its label or comment, each once", R._remote_hosts(), ["host-a", "host-b"])
with mock.patch.object(app, "HOSTS_FILE", os.path.join(tmp, "nope")):
    check("hosts: missing file is []", R._remote_hosts(), [])

# --- _pull_run: primary host, failing pull, crash
with mock.patch.object(app, "_profile_value", lambda k: "local"), mock.patch.object(subprocess, "run") as run:
    R._pull_run()
    check("pull: the primary does not pull", run.called, False)
rec = mock.Mock()
with mock.patch.object(app, "_profile_value", lambda k: ""), mock.patch.object(R.dasherr, "record", rec), \
        mock.patch.object(subprocess, "run", return_value=NS(returncode=3, stderr="boom", stdout="")):
    R._pull_run()
    check("pull: a failing pull is recorded", rec.call_count, 1)
with mock.patch.object(app, "_profile_value", lambda k: ""), mock.patch.object(R.dasherr, "record", rec), \
        mock.patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired("cct", 90)):
    R._pull_run()
    check("pull: a crash is swallowed", rec.call_count, 1)

# --- _rows_of: junk entries skipped, resolve_org failing falls back to the default org
good = {"kind": "live", "name": "a", "state": "cooking", "rss_kb": 2048}
with mock.patch.object(app, "resolve_org", mock.Mock(side_effect=RuntimeError("x"))):
    rows = R._rows_of("h", ["junk", {"kind": "gone"}, good])
check("rows_of: junk skipped, one row", [r["name"] for r in rows], ["h:a"])
check("rows_of: org falls back", (rows[0]["org"], rows[0]["org_source"]), (app.DEFAULT_ORG, ""))
check("rows_of: cooking maps to working, ram in MB", (rows[0]["remote_state"], rows[0]["ram_mb"]), ("working", 2))

# --- _parse_status_files
recs, reps = R._parse_status_files({
    "a/x.json": ("t", "{bad"), "a/y.json": ("t", "[1]"), "b/z.json": ("t", '{"n": 1}'),
    "r/fleet.json": ("t", '{"f": 1}'), "r/bad name.json": ("t", "{}"), "q/other.json": ("t", "{}")})
check("parse_status_files", (recs, reps), ([{"n": 1}], {"fleet": {"f": 1}}))

# --- _remote_status_host: ssh crash, unusable answer
with mock.patch.object(R.sshmux, "run", side_effect=OSError("down")):
    check("status_host: ssh crash is no answer", R._remote_status_host("h1"), None)
with mock.patch.object(R.sshmux, "run", return_value=NS(returncode=1, stdout=b"")):
    check("status_host: nonzero rc is no answer", R._remote_status_host("h1"), None)
with mock.patch.object(R.sshmux, "run", return_value=NS(returncode=0, stdout="=")):
    check("status_host: a str stdout is encoded, '=' means unchanged", R._remote_status_host("h1"), ([], {}))

# --- _status_of: junk answers
check("status_of: not a helper answer", R._status_of("h2", b"junk", {}, 0), None)
check("status_of: damaged gzip", R._status_of("h2", b"\x1f\x8bxx", {}, 0), None)

# --- _remote_both_host: a damaged top half, a crashing ssh
def both(top, stat=b"="):
    return NS(returncode=0, stdout=len(top).to_bytes(4, "big") + top + stat)
with mock.patch.object(R.sshmux, "run", return_value=both(b"junk")):
    rows = R._remote_both_host("h3")
check("both_host: damaged top = unreachable row", [r["name"] for r in rows], ["h3: (unreachable)"])
with mock.patch.object(R.sshmux, "run", side_effect=OSError("down")):
    check("both_host: ssh crash = unreachable row", [r["name"] for r in R._remote_both_host("h3")], ["h3: (unreachable)"])
R._STAT_READY.clear()

# --- _remote_status_once folds in the status database rows
db = {"host-a.main": [{"n": 1}], "other.x": [{"n": 2}]}
with mock.patch.object(app, "_remote_hosts", lambda: ["host-a"]), mock.patch.object(R, "_fan_out", lambda hosts, fn: {}), \
        mock.patch.object(R.statusdb, "rows", return_value=db):
    out = R._remote_status_once()
check("status_once: db rows of the host's aliases", out["hosts"], {"host-a": [{"n": 1}]})

# --- _unpack / _top_data: unchanged marker, junk, damaged gzip, a held body, a fresh body; _remote_rows_host failing; viewer cadence
check("unpack: '=' is unchanged", R._unpack(b"="), b"=")
for junk in (None, b"xx", "str"):
    try:
        R._unpack(junk)
        check(f"unpack: {junk!r} is not an answer", False)
    except ValueError:
        check(f"unpack: {junk!r} is not an answer", True)
try:
    R._unpack(b"\x1f\x8bxx")
    check("unpack: damaged gzip", False)
except ValueError:
    check("unpack: damaged gzip", True)
body = json.dumps([{"kind": "live", "name": "q"}]).encode()
check("top_data: fresh body parsed", R._top_data("h4", gzip.compress(body)), [{"kind": "live", "name": "q"}])
check("top_data: '=' returns the held data", R._top_data("h4", b"="), [{"kind": "live", "name": "q"}])
with mock.patch.object(R.sshmux, "run", side_effect=subprocess.TimeoutExpired("ssh", 25)):
    check("rows_host: a timeout is the unreachable row", [r["name"] for r in R._remote_rows_host("h5")], ["h5: (unreachable)"])
R._IDLE_SEEN[:] = []
R.note_viewer(10, now=1000.0)
R.note_viewer(500, now=1100.0)
check("note_viewer keeps the reports", R._IDLE_SEEN, [(1000.0, 10), (1100.0, 500)])
check("viewer_idle: the smallest, aged", R.viewer_idle(now=1100.0), 110.0)
check("remote_cadence: 110 s idle is the full step", R.remote_cadence(now=1100.0), (R.REMOTE_POLL_S, R.REMOTE_WATCH_S))
R._IDLE_SEEN[:] = []

# --- _fan_out with one host whose call raises (the single-host path)
def boom(h):
    raise RuntimeError("x")
with mock.patch.object(R.dasherr, "record_exception"):
    check("fan_out: a raising single host is left out", R._fan_out(["only"], boom), {})

print("FAILED" if bad else "all ok", bad)
sys.exit(1 if bad else 0)
