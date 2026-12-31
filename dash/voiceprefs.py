"""The user's two voice choices: the read-aloud speed, and how long a call's answers are.

One small file, `voice-prefs.json`, next to the call log (`CCT_DIR`, else `~/.cct`). Both values
come from fixed lists: nothing a browser sends is kept as text. The page applies the speed to its
own audio; plugins/calls/style.py reads the style.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading

NAME = "voice-prefs.json"
SPEEDS = ("0.8", "1", "1.15", "1.3", "1.5", "1.75")
STYLES = ("usual", "brief", "detailed")
CHOICES = {"speed": SPEEDS, "style": STYLES}
DEFAULTS = {"speed": "1", "style": "usual"}
MAX_BYTES = 1024
_LOCK = threading.Lock()


def path() -> str:
    """The same folder as the calls plugin's _state (a test holds the two together)."""
    return os.path.join(os.environ.get("CCT_DIR") or os.path.expanduser("~/.cct"), NAME)


def load() -> dict[str, str]:
    """{"speed", "style"}; a missing, odd or unknown value is the default."""
    got: object = {}
    try:
        fd = os.open(path(), os.O_RDONLY | os.O_NONBLOCK)  # a pipe in its place must not hold us up
        with open(fd, "rb") as f:
            got = json.loads(f.read(MAX_BYTES))
    except (OSError, ValueError, RecursionError):
        pass
    if not isinstance(got, dict):
        got = {}
    return {k: got[k] if got.get(k) in allowed else DEFAULTS[k] for k, allowed in CHOICES.items()}


def save(req: object) -> tuple[int, dict[str, object]]:
    """Change the values `req` names -> (http code, body).

    Anything but the two keys with listed values changes nothing.
    """
    if not isinstance(req, dict) or not req or any(k not in CHOICES or v not in CHOICES[k] for k, v in req.items()):
        return 400, {"ok": False, "error": "send speed and/or style, each one of the listed values"}
    with _LOCK:
        new = {**load(), **req}
        target = path()
        try:
            os.makedirs(os.path.dirname(target), mode=0o700, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=os.path.dirname(target), prefix=".voice-prefs-")  # 0600
            try:
                with os.fdopen(fd, "w") as f:
                    json.dump(new, f)
                os.replace(tmp, target)
            finally:
                if os.path.exists(tmp):
                    os.unlink(tmp)
        except OSError as e:
            return 500, {"ok": False, "error": f"cannot save: {e.strerror}"}
    return 200, {"ok": True, **new}
