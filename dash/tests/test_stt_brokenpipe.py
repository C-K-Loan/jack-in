#!/usr/bin/env python3
"""cct-stt: a client that hangs up mid-reply (BrokenPipe / ConnectionReset) must not print a traceback
(host-b journal 2026-12-05 07:36, socketserver.py:840 in write); any other handler error still does.
 1  BrokenPipeError and ConnectionResetError are swallowed
 2  any other exception still reaches the stock handle_error"""
import _bootstrap  # isolate the host profile/DB before importing the app
import io, os, sys, contextlib
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE); sys.path.insert(0, os.path.join(HERE, "voice"))
import stt_service as S
bad = 0
def check(label, ok, extra=""):
    global bad
    ok = bool(ok); bad += not ok
    print(("ok   " if ok else "FAIL ") + label, "" if ok else repr(extra)[:500])
def run(exc):
    srv = S.QuietServer.__new__(S.QuietServer)   # no socket: handle_error needs none
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        try:
            raise exc
        except Exception:
            srv.handle_error(None, ("127.0.0.1", 1))
    return err.getvalue()
check("1 BrokenPipeError is silent", run(BrokenPipeError()) == "")
check("1 ConnectionResetError is silent", run(ConnectionResetError()) == "")
out = run(ValueError("boom"))
check("2 another error still prints a traceback", "ValueError" in out and "Traceback" in out, out)
print("FAILED" if bad else "all ok"); sys.exit(1 if bad else 0)
