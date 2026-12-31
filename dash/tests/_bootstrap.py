"""Per-process DB/profile isolation for standalone dash tests and run_all.sh children."""

import _homeaudit  # noqa: F401  (first: it records the real home before HOME moves below)
import _nobrowser  # noqa: F401  (browsers run on host-b only: refuses playwright on this host)
import atexit
import importlib.util
import os
import pwd
import runpy
import site
import sys
import tempfile
from pathlib import Path

# A test file's bare mkdtemp dirs are removed when its process ends, passed or failed (test/tmpown.py, shared with pytest).
_TESTS = os.path.dirname(os.path.abspath(__file__))
_spec = importlib.util.spec_from_file_location("tmpown", os.path.join(_TESTS, "..", "..", "test", "tmpown.py"))
tmpown = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(tmpown)
_MADE: list = []
tempfile.mkdtemp = tmpown.tracking(os.path.join(_TESTS, ""), _MADE, tempfile.mkdtemp)
atexit.register(tmpown.remove, _MADE)

_SANDBOX = tempfile.TemporaryDirectory(prefix="cctdash-test-")
ROOT = Path(_SANDBOX.name)
PROFILE = ROOT / "config"
PROFILE.write_text("CCT_DB=off\nCCT_DB_STORES=\n")
# chat.py reads who the human is from the ACCOUNT's own home (no variable steers it): a test must not read the real one.
ACCOUNT = ROOT / "account"
_getpwuid = pwd.getpwuid
pwd.getpwuid = lambda uid: pwd.struct_passwd((*_getpwuid(uid)[:5], str(ACCOUNT), _getpwuid(uid)[6]))
os.environ.update(
    CCT_PROFILE=str(PROFILE),
    CCT_DIR=str(ROOT / "cct"),
    CCT_DB_DIR=str(ROOT / "db"),
    CCT_DB="off",
    CCT_DB_STORES="",
    CCT_DB_PRIMARY="local",
    CCT_DASH_SENDLOG=str(ROOT / "dash-sends.jsonl"),
    CCT_DASH_DOCK=str(ROOT / "dash-dock.json"),   # the mini dock state: a test dash must never read the live server's open/recent boxes (gate RED 2026-11-21: 404s on live bench names)
    CCT_DASH_FAVS=str(ROOT / "dash-favs.json"),
    CCT_DASH_HOSTS=str(ROOT / "dash-hosts"),   # the fleet host list: a test dash must never read ~/.cct/hosts (test_send_hostdown reached the real host-c through it); a test that wants hosts writes this file or stubs _remote_hosts
    CCT_DASH_ROSTERS_DIR=str(ROOT / "rosters"),   # empty: no test, and no dash a test starts, may read this machine's agent rosters
    CCT_SSH_MUX="off",   # M20: the dash reuses one ssh connection per host; the tests fake ssh and must never start a real connection master (test_sshmux.py turns it on with fakes)
)

# HOME moves too: the dash derives its transcript folders, ~/Agent, ~/.claude* and more from it, and the servers a test starts inherit it.
# What a test still needs from the real home is handed over by name.
os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", os.path.expanduser("~/.cache/ms-playwright"))
os.environ.setdefault("PYTHONUSERBASE", site.getuserbase())
for _who in ("AUTHOR", "COMMITTER"):  # a test that commits has no ~/.gitconfig any more
    os.environ.setdefault(f"GIT_{_who}_NAME", "dash test")
    os.environ.setdefault(f"GIT_{_who}_EMAIL", "dash-test@example.com")
(ROOT / "home").mkdir()
os.environ["HOME"] = str(ROOT / "home")

# systemd's per-unit markers leak in from the tmux server's unit (cct-tmux-home.service) into every pane and test run.
# sshmux.ensure wraps the ssh master in `systemd-run --user --scope` when INVOCATION_ID is set, so a leaked value turns
# test_sshmux red on a bare checkout. Pinned off here; a test of the systemd branch sets INVOCATION_ID itself.
for _v in ("INVOCATION_ID", "JOURNAL_STREAM"):
    os.environ.pop(_v, None)

# `cct` means this checkout's own bin/cct: a clean PATH finds the unrelated /usr/bin/cct. A fake that a test puts in front
# after this import still wins.
os.environ["PATH"] = str(Path(__file__).resolve().parents[2] / "bin") + os.pathsep + os.environ.get("PATH", "")

# A calls key exported in the caller's shell must not reach a test.
for _v in [k for k in os.environ if k.startswith("CCT_PLUGIN_CALLS_")]:
    del os.environ[_v]

# Every file or folder the dash writes OR reads under the home folder defaults to the live one. A test that does not name its own path used to write
# there: 147 of the 148 rows in host-b's live dash-failed-sends.jsonl on 2026-12-08 were test fakes (dormd, host-b:rdorm3, a),
# and dash-wakes.jsonl had the same names. Give each one a sandbox default; a test that sets its own path still wins.
# CCT_DASH_SENDQ and CCT_DASH_VOICE_NOTES_DIR are in the list too: `import app` with no CCT_DASH_PORT counts as PRODUCTION (port
# 8765), so the queue and voice notes were ON in-process and pointed at the live files (a stray dash-sendq.json.<pid>.tmp from
# 2026-12-06 sat in the live folder). NOT listed: CCT_DASH_SNAPSHOTS (only read under __main__; its presence switches snapshots ON).
WRITE_PATHS = {
    "CCT_DASH_FAILED_SENDS": "dash-failed-sends.jsonl",
    "CCT_DASH_WAKE_LOG": "dash-wakes.jsonl",
    "CCT_DASH_NUDGE_LOG": "dash-nudges.jsonl",
    "CCT_DASH_NOREVIVE": "dash-norevive.json",
    "CCT_DASH_DISK": "dash-disk.json",
    "CCT_DASH_PROC": "dash-proc.json",
    "CCT_DASH_ANSWERS": "dash-answers.json",
    "CCT_DASH_SAVED": "dash-saved.json",
    "CCT_DASH_HIDDEN": "dash-hidden.json",
    "CCT_DASH_ITEMACT": "dash-item-actions.json",
    "CCT_DASH_NEEDS_ARCHIVE": "dash-needs-archive.json",
    "CCT_DASH_BOXSTUCK": "box-stuck",
    "CCT_DASH_UPLOADS": "dash-uploads",
    "CCT_DASH_AFK": "dash-afk.json",
    "CCT_DASH_DIGEST_STATE": "dash-digest-state.json",
    "CCT_DASH_VOICE_DIR": "dash-voice",
    "CCT_DASH_JOURNAL": "fleet-reports-journal",
    "CCT_DASH_SENDQ": "dash-sendq.json",
    "CCT_DASH_VOICE_NOTES_DIR": "dash-voice-notes",
    # `get(VAR) or default` paths. convindex is loaded at import and saved by the server's index thread.
    "CCT_DASH_CONVINDEX": "dash-convindex.json",
    "CCT_DASH_PEERS_FILE": "dash-peers.json",
    "CCT_DASH_CHAT_PREFS": "dash-chat-prefs.json",
    "CCT_DASH_DEVICES": "dash-devices.json",
    "CCT_DASH_V1_SENDS": "dash-v1-sends.json",
    "CCT_DASH_V1_INBOX_SENDS": "dash-v1-inbox-sends.json",
    # personal data of this host: a test must not read it either
    "CCT_DASH_PRIVATE": "private-fleets.json",
    "CCT_DASH_VOICE": "voice.json",
    "CCT_DASH_STATUS_DIR": "agent-status",
    "CCT_DASH_SUMMARIES_DIR": "agent-summaries",
    "CCT_DASH_SUMMARIZER_CONFIG": "summarizer-config.json",
    # read-only inputs, the same rule: live reports, orgs, tasks, inbox, repo map, nudge/digest config and the prod checkout
    "CCT_DASH_REPORTS": "fleet-reports",
    "CCT_DASH_ORGS": "orgs.json",
    "CCT_DASH_FLEET_REPOS": "fleet-repos.json",
    "CCT_DASH_TASKS": "tasks",
    "CCT_DASH_INBOX_ITEMS": "inbox-items",
    "CCT_DASH_NUDGE_CFG": "dash-nudge.json",
    "CCT_DASH_DIGEST_CFG": "dash-digest.json",
    "CCT_DASH_PROD": "cct-prod",
}
for _k, _v in WRITE_PATHS.items():
    os.environ.setdefault(_k, str(ROOT / _v))

if __name__ == "__main__":
    # Reuse this sandbox when the standalone test imports its normal bootstrap.
    sys.modules["_bootstrap"] = sys.modules[__name__]
    sys.argv = sys.argv[1:]
    runpy.run_path(sys.argv[0], run_name="__main__")
