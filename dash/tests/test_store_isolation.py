"""A dash test must never write into the live server's send stores. Found 2026-12-08 on host-b: _bootstrap isolated the send log but not the failed-sends file (kept WITH the message
text), the wake log, the send-queue file, the stopped-sessions file or the voice stores. A test that imports app.py without CCT_DASH_PORT runs as port 8765, which app.py reads as
"the live instance", so: test_send_revive.py appended its fake names ('dormd', 'host-b:rdorm3') to ~/.cct/dash-failed-sends.jsonl (96 of 146 rows) and ~/.cct/dash-wakes.jsonl (364 of
438 rows), and every async-send test wrote, then REMOVED, ~/.cct/dash-sendq.json: the file the live dashboard keeps its not-yet-delivered messages in across a restart.
Every store a send can write is checked here to be inside the sandbox. Nothing is written unless every path passed."""
import _bootstrap  # isolate the host profile/DB before importing the app
import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import app

bad = 0
root = os.path.realpath(str(_bootstrap.ROOT)) + os.sep
STORES = ("SENDLOG", "FAILED_SENDS", "WAKE_LOG", "SENDQ_FILE", "NOREVIVE_FILE", "VOICE_DIR", "VOICE_NOTES_DIR")
for label in STORES:
    path = os.path.realpath(getattr(app, label) or "/")
    ok = path.startswith(root)
    bad += not ok
    print(("ok   " if ok else "FAIL ") + f"app.{label} is inside the test sandbox", "" if ok else path)
if not bad:   # only now: a failed check above means a write would land in a live file
    app.fs_update(add={"id": "iso1", "ts": 1, "name": "iso-test", "text": "x", "state": "failed"})
    app.wake_log({"name": "iso-test", "why": "test"})
    with app._SEND_LOCK:
        app._SENDJOBS["iso1"] = {"id": "iso1", "name": "iso-test", "text": "x", "state": "queued", "t": 0}
        app._sendq_save()
        app._SENDJOBS.clear()
    app.norevive("iso-test", True)
    for label in ("FAILED_SENDS", "WAKE_LOG", "SENDQ_FILE", "NOREVIVE_FILE"):
        ok = os.path.isfile(getattr(app, label))
        bad += not ok
        print(("ok   " if ok else "FAIL ") + f"a write to {label} lands in the sandbox")
sys.exit(1 if bad else 0)
