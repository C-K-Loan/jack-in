"""#130: policy warnings travel through the existing WARN row path, without settings writes."""

import _bootstrap  # isolate the host profile/DB before importing the app

import json
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import gzip   # the remote helper's answers travel gzipped (the plain form is gone, D15)
import app
def wedge_warning(name):   # the modal WEDGED line among the health warnings (the app-side one-line wrapper was only used here)
    return next((w for w in app._health_warnings_uncached(name) if w.startswith("WARN WEDGED:")), "")

app.HEALTH_TTL = 0  # cct-39: these assertions change the stub between calls; no caching
app.HEALTH_BYPASS_TTL = 0  # the bypass-only TTL is a cache too

NAME = "policy-worker"
WARNING = "WARN INBOUND POLICY: bypass Claude has crossSessionInbound=hold; operator review required"
BYPASS = "❯\n⏵⏵ bypass permissions on (shift+tab to cycle)\n"
HEALTH = {"warnings": [WARNING], "inbound_policy": {"value": "hold"}}
calls = []


def run(cmd, **kw):
    calls.append(cmd)
    return SimpleNamespace(returncode=0, stdout=json.dumps(HEALTH))


app.subprocess.run = run
assert app._health_warnings(NAME) == [WARNING]
assert calls == [["cct", "peek", NAME, "--json", "--full"]]
HEALTH.update(wedged=True, warning="WARN WEDGED: separate modal evidence")
assert app._health_warnings(NAME) == [HEALTH["warning"], WARNING]
assert wedge_warning(NAME) == HEALTH["warning"]
HEALTH.pop("wedged")
HEALTH.pop("warning")
app.STATE.clear()
app.tmux_sessions = lambda: {NAME: {"dead": False, "wactivity": 1}}
app.transcript_index_cached = lambda: {}
app._captures = lambda *a: {NAME: BYPASS}
app.poll_states_once([{"name": NAME, "engine": "claude"}], {})
assert app.STATE[NAME]["warnings"] == [WARNING]
# Keep the SAME pane and window_activity; a settings fix must still clear the flag.
HEALTH["warnings"] = []
app.poll_states_once([{"name": NAME, "engine": "claude"}], {})
assert "warnings" not in app.STATE[NAME]
HEALTH["warnings"] = [WARNING]
app._captures = lambda *a: {NAME: "❯\n⏵⏵ auto mode on\n"}
app.poll_states_once([{"name": NAME, "engine": "claude"}], {})
assert "warnings" not in app.STATE[NAME]
app._captures = lambda *a: {NAME: BYPASS}
app.poll_states_once([{"name": NAME, "engine": "codex"}], {})
assert "warnings" not in app.STATE[NAME]
assert all(cmd[:2] == ["cct", "peek"] for cmd in calls)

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
    assert WARNING in app.collect()["rows"][0]["flags"]

app._remote_hosts = lambda: ["peer"]
app.subprocess.run = lambda *a, **k: SimpleNamespace(returncode=0, stdout=gzip.compress(json.dumps([
    {"kind": "live", "name": NAME, "engine": "claude", "state": "idle", "warnings": [WARNING]}
]).encode()))
assert WARNING in app._remote_rows_once()[0]["flags"]
print("INBOUND: local and remote WARN flags, settings fix clears without pane changes, read-only bridge")
