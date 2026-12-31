#!/usr/bin/env python3
"""FINDINGS-send M2: the dashboard used to kill `cct send` at exactly cct's own deadline (150 s), print a label promising 'the dashboard checks the transcript' and then check nothing and keep no text. Now: the kill is
SEND_TIMEOUT_S (200 s, above cct's 150 s and its 170 s cross-host budget); a LOCAL human send that timed out starts the reconcile (so the label is true) and is kept in the failed-sends store WITHOUT an automatic
retry (it may already be typed); a remote one is kept too and its label says to look at the chat; an automated sender keeps nothing."""
import _bootstrap  # isolate the host profile/DB before importing the app
import json, os, subprocess, sys, tempfile, time, types
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import app
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:100} -> {got!r}"[:240] + ("" if ok else f"   expected {want!r}"))
d = tempfile.mkdtemp(); app.SENDLOG = d + "/sends.jsonl"; app.FAILED_SENDS = d + "/failed.jsonl"; app.DUP_WINDOW_S = 0
app.RECONCILE_POLL_S, app.RECONCILE_S = 0.05, 0.4
SEEN = []
def run(cmd, **kw):
    if "send" in cmd[:4]:
        SEEN.append(kw.get("timeout")); raise subprocess.TimeoutExpired(cmd, kw.get("timeout"))
    return types.SimpleNamespace(returncode=0, stdout="", stderr="")
app.subprocess = types.SimpleNamespace(run=run, TimeoutExpired=subprocess.TimeoutExpired, Popen=subprocess.Popen, DEVNULL=subprocess.DEVNULL)
app.known_rows = lambda: {"a": {"mapping_uuid": "u-1"}, "gpu-host:m": {"remote": True, "state": "live"}}
app.tmux_sessions = lambda: {"a": 1}
app._REMOTE["t"] = time.time()
app.verify_attempt = lambda att, now, t_next=None: {"v": "pending", "note": "x", "at": None}
def kept(): 
    try: return [json.loads(l) for l in open(app.FAILED_SENDS)]
    except OSError: return []
code, res = app.send_message("a", "typed maybe", human=True)
check("the kill is SEND_TIMEOUT_S (200), above cct's own 150 s / 170 s deadlines", (SEEN, app.SEND_TIMEOUT_S), ([200], 200))
check("local human send: the reconcile really starts (the label's promise is kept)", (res.get("reconcile") or {}).get("state"), "pending")
k = kept()
check("... and the text is kept in the failed-sends store, NOT retried automatically", [(r["text"], r["state"], r["rc"]) for r in k], [("typed maybe", "failed", None)])
code, res = app.send_message("gpu-host:m", "remote one", human=True)
check("remote human send: kept too, no reconcile, the label says to look at the chat", ("reconcile" in res, "look at the chat" in res["label"], len(kept())), (False, True, 2))
code, res = app.send_message("a", "from a service", human=False)
check("an automated sender keeps nothing (a nudge has its own log)", len(kept()), 2)
time.sleep(0.8)
sys.exit(1 if bad else 0)
