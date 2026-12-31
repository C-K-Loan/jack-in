"""WED-06: the existing WARN flags show local and remote WEDGED observations (#146).

No tmux, network, or cct process is contacted. The engine remains the authority for
pending-mail age; these tests pin the dashboard's actual polling/collection path.
"""
import _bootstrap  # isolate the host profile/DB before importing the app

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import gzip   # the remote helper's answers travel gzipped (the plain form is gone, D15)
import app
def wedge_warning(name):   # the modal WEDGED line among the health warnings (the app-side one-line wrapper was only used here)
    return next((w for w in app._health_warnings_uncached(name) if w.startswith("WARN WEDGED:")), "")

NAME = "wedge-worker"
WARNING = "WARN WEDGED: idle modal with pending inbound for 11m; both recovery steps required"
MODAL = "Question\n❯ 1. Option\nEnter to confirm · Esc to cancel\n❯ stuck draft\n"
calls = []


def run(cmd, **kw):
    calls.append(cmd)
    return SimpleNamespace(returncode=0, stdout=json.dumps({"wedged": True, "warning": WARNING}))


app.subprocess.run = run
assert wedge_warning(NAME) == WARNING
assert calls == [["cct", "peek", NAME, "--json", "--full"]]
for stdout, rc in [("{}", 0), ("[]", 0), ("broken", 0), ("", 3)]:
    app.subprocess.run = lambda *a, **k: SimpleNamespace(returncode=rc, stdout=stdout)
    assert wedge_warning(NAME) == ""
for err in (OSError("missing"), subprocess.TimeoutExpired("cct", 5)):
    def failed(*a, **k):
        raise err
    app.subprocess.run = failed
    assert wedge_warning(NAME) == ""
app.subprocess.run = run
app.STATE.clear()
app.tmux_sessions = lambda: {NAME: {"dead": False, "wactivity": 1}}
app.transcript_index_cached = lambda: {}
app._captures = lambda *a: {NAME: MODAL}
app._capture = lambda *a, **k: MODAL
app.poll_states_once([{"name": NAME, "engine": "claude"}], {})
assert app.STATE[NAME]["warnings"] == [WARNING]
assert all(cmd[:2] == ["cct", "peek"] for cmd in calls)  # read-only, never draft/restart/send
app._captures = lambda *a: {NAME: "❯\n"}
app.poll_states_once([{"name": NAME, "engine": "claude"}], {})
assert "warnings" not in app.STATE[NAME]  # recovery clears the warning on the next observation

# collect() is the /api/sessions producer; flags already render as WARN pills.
app.STATE[NAME]["warnings"] = [WARNING]
with tempfile.TemporaryDirectory() as md:
    Path(md, NAME + ".json").write_text(json.dumps({"engine": "claude", "fleet": "f"}))
    app.MAP_DIR = md
    app.tmux_sessions = lambda: {NAME: {"dead": False, "pid": 1, "acct": "a", "size": "80x24", "attached": 1, "activity": 1}}
    app.ram_by_pid = lambda: (lambda pid: (0, 0), {})
    app.transcript_index = lambda: {}
    app.proc_info = lambda pid: {"argv_uuid": "", "cfg": "", "tok": "", "engine": "claude"}
    app.resolve_org = lambda row: ("USER", "test", "test")
    app.resolve_columns = lambda rows: rows
    app._REMOTE["rows"] = []
    row = app.collect()["rows"][0]
    assert WARNING in row["flags"]

# The remote bridge already reads cct top --json. Its new state becomes the same warning.
app._remote_hosts = lambda: ["other-host"]
fixture = Path(__file__).resolve().parents[2] / "contracts" / "fixtures" / "top-row-wedged.json"
app.subprocess.run = lambda *a, **k: SimpleNamespace(returncode=0, stdout=gzip.compress(fixture.read_text().encode()))
row = app._remote_rows_once()[0]
assert row["remote_state"] == "blocked"
assert row["flags"][0].startswith("WARN WEDGED:")
assert "cct peek other-host:" in row["flags"][0]
print("WED-06: local poll -> WARN flags, recovery clears, remote top -> WARN; read-only")
