"""set_favs/get_favs: the pin list and the All/Active/Inactive filter share one file; each write keeps the other as stored."""
import _bootstrap  # isolate the host profile/DB before importing the app
import os, sys, tempfile
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import app

fails = 0
def check(label, got, want):
    global fails
    ok = got == want
    fails += not ok
    print(("ok   " if ok else "FAIL ") + label, "" if ok else f"-> {got!r} expected {want!r}")

app.FAVS_FILE = os.path.join(tempfile.mkdtemp(), "favs.json")
check("empty store: mode all, nothing stored", (app.get_favs()[1]["active"], app.get_favs()[1]["stored"]), ("all", False))
check("set active only on an empty store", app.set_favs(None, "active")[0], 200)
check("  ... favs still not stored", app.get_favs()[1]["stored"], False)
app.set_favs(["a", "b"])
g = app.get_favs()[1]
check("saving favs keeps the mode", (g["favs"], g["active"]), (["a", "b"], "active"))
app.set_favs(None, "inactive")
g = app.get_favs()[1]
check("saving the mode keeps the favs", (g["favs"], g["active"]), (["a", "b"], "inactive"))
check("bad mode is refused", app.set_favs(None, "bogus")[0], 400)
check("nothing to save is refused", app.set_favs(None, None)[0], 400)
check("bad favs still refused", app.set_favs(["a b"])[0], 400)
check("a refused write changes nothing", app.get_favs()[1]["active"], "inactive")
print("all passed" if not fails else f"FAILED: {fails}")
sys.exit(1 if fails else 0)
