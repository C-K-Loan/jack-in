#!/usr/bin/env python3
"""CCT_DASH_ORIGINS: the private host names a reverse proxy fronts for the dash. Unset = no private
names at all (loopback only); set, only the listed names are accepted as https/http origins."""
import _bootstrap  # isolate the host profile/DB before importing the app
import importlib, os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want
    bad += not ok
    print(("ok  " if ok else "FAIL"), label, "" if ok else f"-> {got!r}  expected {want!r}")

os.environ.pop("CCT_DASH_ORIGINS", None)
import app
check("default: no private names", app.PRIVATE_NAMES, ())
check("default: https://dash-a.example is refused for Host dash-a.example", app.origin_ok("https://dash-a.example", "dash-a.example"), False)
check("default: the plain http://<Host> origin works", app.origin_ok("http://127.0.0.1:8765", "127.0.0.1:8765"), True)
check("default: no USER host or domain anywhere in the dash defaults", [n for n in app.PRIVATE_NAMES if "user" in n], [])
check("default: an unknown name is refused", app.origin_ok("https://dash.example", "dash.example"), False)

os.environ["CCT_DASH_ORIGINS"] = " Dash.Example , other.lan ,"
app = importlib.reload(app)
check("set: only the listed names, lower-cased", app.PRIVATE_NAMES, ("dash.example", "other.lan"))
check("set: https://dash.example is an origin for its Host", app.origin_ok("https://dash.example", "dash.example"), True)
check("set: a front on its own port is an origin for the same Host and port", app.origin_ok("https://dash.example:8470", "dash.example:8470"), True)
check("set: ... not for the Host without that port, nor another one", [app.origin_ok("https://dash.example:8470", h) for h in ("dash.example", "dash.example:8471")], [False, False])
check("set: a foreign origin and `null` are refused", [app.origin_ok(o, "dash.example:8470") for o in ("https://evil.example:8470", "https://dash.example.evil.example:8470", "null")], [False] * 3)
check("set: a name outside the list gets nothing from its port", app.origin_ok("https://dash-a.example:8470", "dash-a.example:8470"), False)
check("set: a name outside the list is refused", app.origin_ok("https://dash-a.example", "dash-a.example"), False)
check("set: the plain http://<Host> origin always works", app.origin_ok("http://192.0.2.5:8765", "192.0.2.5:8765"), True)

# CCT_PUBLIC_HOST: unset = loopback only, so the installer URL and the pairing host carry no private domain
from srv import profile
os.environ.pop("CCT_PUBLIC_HOST", None)
check("public host unset: loopback", (profile.public_host(), profile.public_base()), (profile.LOOPBACK_HOST, "http://" + profile.LOOPBACK_HOST))
check("public host unset: nothing USER in it", "user" in profile.public_base(), False)
os.environ["CCT_PUBLIC_HOST"] = "HTTPS://Dash.Example:8443/"
check("public host set: scheme and slash dropped", (profile.public_host(), profile.public_base()), ("Dash.Example:8443", "https://Dash.Example:8443"))
sys.exit(1 if bad else 0)
