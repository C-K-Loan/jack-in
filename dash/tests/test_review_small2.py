#!/usr/bin/env python3
"""Opus dash review F5 (legacy needs-archive: the 101st archived item of a fleet is refused, not written and then dropped on load) and F6 (a failed-send auto-retry
that lost the race to a manual resend does not send)."""
import _bootstrap  # isolate the host profile/DB before importing the app
import os, sys, tempfile, types
t = tempfile.mkdtemp()
os.environ["CCT_DASH_FAILED_SENDS"] = t + "/failed.jsonl"; os.environ["CCT_DASH_SENDLOG"] = t + "/sends.jsonl"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:90} -> {got!r}"[:220] + ("" if ok else f"   expected {want!r}"))
# F5
app.NEEDS_ARCHIVE_FILE = t + "/na.json"
app.smallstores.enabled = lambda s: False
app.fleet_reports = lambda now: {"dev": {"needs_human": [{"item": f"i{k}"} for k in range(150)]}}
codes = [app.set_needs_archive("archive", [{"fleet": "dev", "item": f"i{k}"}])[0] for k in range(101)]
check("F5 the first 100 archives are accepted, the 101st is a 409", (codes[:100] == [200] * 100, codes[100]), (True, 409))
check("F5 what is stored is what the reader keeps (100)", len(app.load_needs_archive()["dev"]), 100)
check("F5 re-archiving an existing item at the cap is still fine", app.set_needs_archive("archive", [{"fleet": "dev", "item": "i0"}])[0], 200)
# F6
calls = []
app._deliver = lambda *a, **k: (calls.append(1), (200, {"ok": True}))[1]
app._send_target = lambda name, now, park, text, revive=False: (None, None)
app.FS_RETRY_DELAYS = (0,)
rec = {"id": "r1", "ts": 1, "name": "agent-a", "text": "hi", "state": "retrying", "tries": 0}
reads = []
def fs_read():
    reads.append(1)
    return [dict(rec, state="retrying" if len(reads) == 1 else "superseded")]   # the first read sees it retrying; by the claim a manual resend has superseded it
app._fs_read = fs_read; app.fs_update = lambda *a, **k: None
app.fs_retry_loop("r1", "agent-a", "hi", False, None, sleep=lambda d: None)
check("F6 the superseded retry does not send", calls, [])
check("F6 ... and releases its claim on the target", "agent-a" in app._SENDING, False)
print("all passed" if not bad else f"{bad} FAILED"); sys.exit(1 if bad else 0)
