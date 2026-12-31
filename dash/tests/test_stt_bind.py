#!/usr/bin/env python3
"""cct-stt listens on loopback, a private network or the tailnet only: the token travels over plain http.
 1  every interface and a public address are refused, whatever way they are written
 2  main() refuses before it loads anything, and serves on an allowed address"""
import _bootstrap  # noqa: F401  (isolate the host profile/DB before importing the app)
import os, sys, tempfile
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE); sys.path.insert(0, os.path.join(HERE, "voice"))
import stt_service as S
bad = 0
def check(label, ok, extra=""):
    global bad
    ok = bool(ok); bad += not ok
    print(("ok   " if ok else "FAIL ") + label, "" if ok else repr(extra)[:500])
def said(fn, *a):
    try:
        return fn(*a)
    except SystemExit as e:
        return f"refused: {e}"

for v, want in (("127.0.0.1", "127.0.0.1"), ("localhost", "127.0.0.1"), ("100.64.0.1", "100.64.0.1"), ("192.0.2.50", "192.0.2.50")):
    got = said(S.bind_address, v)
    check(f"1 {v!r} is allowed", got == want, got)
for v in ("0.0.0.0", "", "0", "8.8.8.8", "100.128.0.1"):
    got = said(S.bind_address, v)
    check(f"1 {v!r} is refused", got.startswith("refused: cct-stt: CCT_STT_BIND="), got)
real = S.socket.gethostbyname
def nowhere(v):
    raise OSError("no such name")
S.socket.gethostbyname = nowhere
got = said(S.bind_address, "no-such-box.invalid")
check("1 a name that resolves to nothing is refused with its reason", "is not an address: no such name" in got, got)
S.socket.gethostbyname = real

with tempfile.TemporaryDirectory() as tmp:
    with open(f"{tmp}/token", "w") as f:
        f.write("0123456789abcdef0123\n")
    loaded, served = [], []
    class Engine:
        model_name = "fake"
        def __init__(self, *a):
            loaded.append(a)
    S.Whisper = Engine
    S.QuietServer.serve_forever = lambda srv: served.append(srv.server_address[0]) or srv.server_close()
    os.environ.update(CCT_STT_TOKEN_FILE=f"{tmp}/token", CCT_STT_PORT="0", CCT_STT_BIND="0.0.0.0")
    got = said(S.main)
    check("2 main refuses every interface before it loads or listens", str(got).startswith("refused:") and not loaded and not served, (got, loaded, served))
    os.environ["CCT_STT_BIND"] = "localhost"
    said(S.main)
    check("2 main serves on the checked address", served == ["127.0.0.1"], served)
print("FAILED" if bad else "all ok"); sys.exit(1 if bad else 0)
