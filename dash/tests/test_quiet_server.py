"""Client-abort errors (BrokenPipe / ConnectionReset) are benign: QuietServer.handle_error prints nothing; any other error still gets the default traceback."""
import _bootstrap  # isolate the host profile/DB before importing the app
import contextlib, io, os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import app

srv = app.QuietServer(("127.0.0.1", 0), app.H)
def noise(exc):
    buf = io.StringIO()
    with contextlib.redirect_stderr(buf):
        try:
            raise exc
        except Exception:
            srv.handle_error(None, ("127.0.0.1", 1))
    return buf.getvalue()
fails = 0
for label, exc, quiet in (("BrokenPipeError", BrokenPipeError(), True), ("ConnectionResetError", ConnectionResetError(), True), ("other errors still traceback", ValueError("boom"), False)):
    ok = (noise(exc) == "") == quiet
    fails += not ok
    print(("ok   " if ok else "FAIL ") + label)
srv.server_close()
sys.exit(1 if fails else 0)
