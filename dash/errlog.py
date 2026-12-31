"""The dashboard's door to the one structured error log per host (<CCT_DIR>/errors.jsonl, `cct errors`).

The dash imports nothing from the cct package, so the recorder (cct/errlog.py: stdlib only, written for this) is loaded by file path.
If it cannot be loaded the dash still runs and `record` answers False. A test instance writes to its own CCT_DIR (tests/_bootstrap.py)."""
import importlib.util
import os
import threading
import time

HOME = os.path.expanduser("~")
_SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "cct", "errlog.py")
try:
    _spec = importlib.util.spec_from_file_location("cct_errlog_for_dash", _SRC)
    _mod = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(_mod)
except Exception:  # an older checkout without cct/errlog.py: no error log, never a dead dashboard
    _mod = None

CLIENT_MAX_PER_MIN = 30  # browser reports accepted per minute, all clients together: a render loop must not fill the disk
_LOCK = threading.Lock()
_WINDOW = [0.0, 0]


def cct_dir():
    return os.environ.get("CCT_DIR") or f"{HOME}/.cct"


def record(component, signature, detail="", **kw):
    """Append one row; False when throttled, unavailable or failed. Never raises."""
    if _mod is None:
        return False
    return _mod.record(cct_dir(), component, signature, detail, **kw)


def record_exception(component, exc, **kw):
    if _mod is None:
        return False
    return _mod.record_exception(cct_dir(), component, exc, **kw)


def client_error(req, device="", now=None):
    """POST /api/client-error: a JS error or unhandled promise rejection from a browser tab. -> (code, body)."""
    now = time.time() if now is None else now
    with _LOCK:
        if now - _WINDOW[0] >= 60:
            _WINDOW[0], _WINDOW[1] = now, 0
        _WINDOW[1] += 1
        if _WINDOW[1] > CLIENT_MAX_PER_MIN:
            return 429, {"ok": False, "error": "too many error reports this minute"}
    msg = str(req.get("message") or "")[:500]
    if not msg:
        return 400, {"ok": False, "error": "message is required"}
    src = str(req.get("source") or "")[:200].rsplit("/", 1)[-1]
    where = f"{src}:{req.get('line')}" if src else ""
    ok = record(
        "dash-js",
        f"{str(req.get('kind') or 'error')[:40]}: {msg[:160]}",
        str(req.get("stack") or "")[:1500] or msg,
        throttle_s=300.0,
        key=f"{msg[:160]}|{where}",
        where=where,
        device=str(device or "")[:40],
        build=str(req.get("build") or "")[:40],
    )
    return 200, {"ok": True, "recorded": bool(ok)}
