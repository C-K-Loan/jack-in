"""Device hints are display metadata with a server-controlled fallback."""
import _bootstrap
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app

os.environ["CCT_HOST"] = "host-a-os"
for hint, expected in (
    ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X)", "iphone"),
    ("Mozilla/5.0 (iPad; CPU OS 17_0 like Mac OS X)", "ipad"),
    ("Mozilla/5.0 (Linux; Android 14)", "android"),
    ("Windows", "windows"),
    ("macOS", "mac"),
    ("Linux", "linux"),
    ("Mozilla/5.0 (Mystery)", "dash"),
):
    result = app.browser_device({"device_hint": hint}, {})
    assert result["device_hint"] == hint
    assert result["sender"] == f"user@{expected}", result
assert app.browser_device({}, {"User-Agent": "Mozilla/5.0 (Windows NT 10.0)"})["device"] == "windows"
raw = "  My IPAD! [from x]\n super extra long!!"
result = app.browser_device({"device_hint": "iPhone", "device_override": raw}, {})
assert result["device_override"] == raw and result["device"] == "my-ipad-from-x-super"
assert app.browser_device({"device_hint": "iPhone", "device_override": " 🐱!! "}, {})["device"] == "iphone"
assert app.browser_device({"device_hint": {}, "device_override": ["foo"]}, {})["device"] == "dash"
print("device hints, sanitized overrides, and dash fallback passed")
