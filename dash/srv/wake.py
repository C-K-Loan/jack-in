"""srv.wake: waking a dormant session (wake agent, the wake log and grace, pre-wake), dash refactor slice S6b.

Moved verbatim out of app.py, which re-exports every name. NAME_RE, REMOTE_NAME_RE, _asleep, _cct, _human_stopped, host_down, known_rows, norevive still live in app.py:
app hands them over through bind() once they exist (same objects, so `app.X = ...` patches reach this module through the facade).
"""

import json
import os
import subprocess
import threading
import time

import errlog as dasherr
from srv.config import HOME
from srv.transcripts import tmux_sessions

NAME_RE = REMOTE_NAME_RE = _asleep = _cct = _human_stopped = host_down = known_rows = norevive = None  # bound by app through bind()


def bind(**names):
    """Receive the app-resident names this module reads (the names listed in the module docstring)."""
    globals().update(names)


def wake_agent(name):
    """Resume a dormant LOCAL session (this loads its whole context again: only ever on the human's click). cct delivers the parked message on wake."""
    if not NAME_RE.fullmatch(name or "") or name not in known_rows() or name in tmux_sessions():
        return {"ok": False, "error": "not a dormant local session"}
    try:
        r = _cct([name, "--detach"], 90)
    except subprocess.TimeoutExpired:
        return {
            "ok": False,
            "error": "timed out starting it; check whether it is running before trying again",
        }
    if r.returncode == 0:
        norevive(name, False)
    return {"ok": r.returncode == 0, "rc": r.returncode, "out": (r.stdout + r.stderr).strip()[:300]}


WAKE_LOG = os.environ.get("CCT_DASH_WAKE_LOG", f"{HOME}/.cct/dash-wakes.jsonl")
WAKE_GRACE_S = 1800  # a just-woken agent gets no dash nudge for this long, and not before it did real work of its own
_WOKE: dict = {}  # agent name (as the nudge passes key it) -> {"t": epoch of the wake, "why": ...}
_WSEEN: dict = {}  # name -> was it live at the previous nudge pass


def wake_log(rec):
    """Append one line to WAKE_LOG: WHO/what started (or tried to start) a revive, so 'what woke it' is provable next time. Never raises."""
    try:
        os.makedirs(os.path.dirname(WAKE_LOG) or ".", mode=0o700, exist_ok=True)
        with open(WAKE_LOG, "a") as fh:
            fh.write(json.dumps({"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "epoch": int(time.time()), **rec}) + "\n")
    except OSError as e:
        dasherr.record_exception("dash", e, where="wake log write failed", throttle_s=3600)


def note_wake(name, why, now=None, **who):
    """An agent was just revived by `why` (prewake / send / seen-live): the nudge passes leave it alone for WAKE_GRACE_S + its first own work."""
    now = now or time.time()
    _WOKE[name] = {"t": now, "why": why}
    wake_log({"name": name, "kind": why, **who})


def track_wakes(rows, now):
    """Every nudge pass: a row that was NOT live at the previous pass and is live now was woken by someone (a keystroke prewake, a send, a terminal attach) -> note it unless a more specific note is fresh."""
    for r in rows:
        nm = r.get("name")
        if not nm:
            continue
        live = r.get("state") == "live"
        if live and _WSEEN.get(nm) is False and nm not in _WOKE:
            note_wake(nm, "seen-live", now)
        _WSEEN[nm] = live


def wake_grace(key, r, now):
    """True while a dash nudge must wait for this agent: it was woken < WAKE_GRACE_S ago, or it has not finished a turn of its own since (msg_ts past the wake; the reaper's turns do not count, see last_msg_ts). A satisfied grace is forgotten."""
    w = _WOKE.get(key)
    if not w:
        return False
    ts = r.get("msg_ts")
    done = isinstance(ts, (int, float)) and not isinstance(ts, bool) and ts > w["t"]
    if now - w["t"] < WAKE_GRACE_S or not done:
        return True
    _WOKE.pop(key, None)
    return False


PREWAKE_COOLDOWN_S = 120
_PREWAKE: dict = {}  # name -> when a pre-wake was last started
_PREWAKE_LOCK = threading.Lock()


def _prewake_run(name):
    try:
        _cct([name, "--detach"], 90)
    except (OSError, subprocess.TimeoutExpired) as e:
        dasherr.record_exception("dash", e, where="prewake spawn failed", throttle_s=3600)


def _wake_who(handler, req, device):
    """Which client sent the trigger (device, address, browser, what the page said it was: the first keystroke)."""
    return {
        "trigger": str(req.get("trigger") or "first-keystroke")[:40],
        "device": (device or {}).get("device"),
        "ip": handler.client_address[0],
        "origin": handler.headers.get("Origin", "")[:80],
        "ua": handler.headers.get("User-Agent", "")[:90],
    }


def prewake(name, who=None):
    """The human started TYPING to a dormant agent (the page asks on the first keystroke, never on open): start resuming it now, detached and with NO message, so the ~2 s of revive overlap the typing.
    Skips an agent they stopped (here or in a terminal), one that is already running, and one pre-woken in the last PREWAKE_COOLDOWN_S. -> (code, body)."""
    if not (NAME_RE.fullmatch(name or "") or REMOTE_NAME_RE.fullmatch(name or "")):
        return 400, {"ok": False, "error": "bad name"}
    who = who or {}
    if name not in known_rows():
        return 404, {"ok": False, "error": f"unknown session {name!r}"}
    if _human_stopped(name):
        return 200, {"ok": True, "started": False, "why": "stopped here: a message is parked, nothing is revived"}
    if not _asleep(name):
        return 200, {"ok": True, "started": False, "why": "already running"}
    if REMOTE_NAME_RE.fullmatch(name) and host_down(name):
        return 200, {"ok": True, "started": False, "why": "host not answering"}
    now = time.time()
    with _PREWAKE_LOCK:
        if now - _PREWAKE.get(name, 0) < PREWAKE_COOLDOWN_S:
            return 200, {"ok": True, "started": False, "why": "already pre-woken just now"}
        _PREWAKE[name] = now
    note_wake(name, "prewake", now, **who)
    threading.Thread(target=_prewake_run, args=(name,), daemon=True).start()
    return 202, {"ok": True, "started": True}
