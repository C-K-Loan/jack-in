import _bootstrap  # isolate the host profile/DB before importing the app
import os, sys, tempfile
t = tempfile.mkdtemp(); os.environ["CCT_DASH_SENDLOG"] = t + "/s.jsonl"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app
app.SENDLOG_MAX = 300
for i in range(20): app._sendlog({"ts": i, "name": "a", "rc": 3, "reason": "busy", "chars": 5})
sz = lambda p: os.path.getsize(p) if os.path.exists(p) else -1
ok = os.path.exists(t + "/s.jsonl.1") and sz(t + "/s.jsonl") <= 300 + 120 and oct(os.stat(t + "/s.jsonl").st_mode & 0o777) == "0o600"
print(("ok   " if ok else "FAIL ") + "send log is capped, rotated to .1, mode 0600", sz(t + "/s.jsonl"))
sys.exit(0 if ok else 1)
