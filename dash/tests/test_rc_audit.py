#!/usr/bin/env python3
"""Error hunt, unread subprocess exit codes in the dash: a FAILED `tmux list-sessions` is not "no agents" (the last good roster stays,
/api/state says so, a row is logged); `cct db pull` and `ps` failures are on record. "no server running" is still a genuine empty roster."""
import _bootstrap
import json, os, sys, types
os.environ["CCT_DASH_FAILED_SENDS"] = str(_bootstrap.ROOT / "failed-sends.jsonl")
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import app
bad = 0
def check(label, ok, extra=""):
    global bad
    ok = bool(ok); bad += not ok
    print(("ok   " if ok else "FAIL ") + label, "" if ok else repr(extra)[:400])
LOG = os.path.join(os.environ["CCT_DIR"], "errors.jsonl")
def sigs():
    try:
        return [x["signature"] for x in map(json.loads, open(LOG, encoding="utf-8"))]
    except OSError:
        return []
check("the log lives in the test sandbox", LOG.startswith(str(_bootstrap.ROOT)), LOG)
LINE = "agent-a\t123\t80x24\ta\t1000\t0\t0\t1000\n"
answers = []
def fake_run(argv, **kw):
    a = answers.pop(0)
    if isinstance(a, Exception):
        raise a
    if argv[0] == "tmux":
        return types.SimpleNamespace(returncode=a[0], stdout=a[1], stderr=a[2])
    return types.SimpleNamespace(returncode=a[0], stdout="", stderr="boom")
real = app.subprocess.run
app.subprocess.run = fake_run
try:
    answers[:] = [(0, LINE, "")]
    good = app.tmux_sessions()
    check("a good listing is the roster, no error flagged", list(good) == ["agent-a"] and app._TMUX_ERR["msg"] == "", (good, app._TMUX_ERR))
    answers[:] = [(1, "", "error connecting to /tmp/tmux-1000/default (Connection refused)")]
    out = app.tmux_sessions()
    check("a FAILED listing keeps the last good roster, not an empty one", list(out) == ["agent-a"], out)
    real_ts, memo = app.tmux_sessions, dict(app._TMUX_MEMO)
    app.subprocess.run, app.tmux_sessions = real, lambda: {}   # the payload collects the real roster itself; only the flag is under test
    try:
        payload_err = app._state_payload()["tmux_error"]
    finally:
        app.subprocess.run, app.tmux_sessions = fake_run, real_ts
        app._TMUX_MEMO.update(memo)
    check("and flags the error for /api/state", "Connection refused" in app._TMUX_ERR["msg"] and payload_err == app._TMUX_ERR["msg"], (payload_err, app._TMUX_ERR))
    check("and leaves a row", "tmux list-sessions failed" in sigs(), sigs())
    answers[:] = [OSError("tmux not installed")]
    check("tmux that cannot run is the same stale roster, not a crash", list(app.tmux_sessions()) == ["agent-a"])
    answers[:] = [(1, "", "no server running on /tmp/tmux-1000/default")]
    check("'no server running' is a genuine empty roster and clears the error", app.tmux_sessions() == {} and app._TMUX_ERR["msg"] == "")
    answers[:] = [(1,)]
    app.ram_by_pid()
    check("a failed ps is on record", "ps failed (ram by pid)" in sigs(), sigs())
    os.environ["CCT_DB_PRIMARY"] = "local"
    before, n0 = sigs(), app._PULL["n"]
    answers[:] = [(1,)]
    app._pull_run()
    check("on the primary host there is no pull and no error row (the turn still counts)", (len(answers), "cct db pull failed" in sigs(), sigs() == before, app._PULL["n"] - n0) == (1, False, True, 1), (answers, sigs()))
    os.environ["CCT_DB_PRIMARY"] = "otherhost"
    answers[:] = [(2,)]
    app._pull_run()
    check("a failed `cct db pull` is on record (on a replica)", "cct db pull failed" in sigs(), sigs())
    os.environ.pop("CCT_DB_PRIMARY")
finally:
    app.subprocess.run = real
print("ALL GREEN" if not bad else f"{bad} FAILED")
sys.exit(1 if bad else 0)
