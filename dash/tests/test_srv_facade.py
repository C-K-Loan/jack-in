#!/usr/bin/env python3
"""dash/srv facade (refactor slice S0): `app.X = ...` / `mock.patch("app.X")` stay valid for code that
moved into a srv module. Fake srv.* modules stand in for the real ones, which arrive in later slices."""
import _bootstrap  # noqa: F401  # isolate the host profile/DB before importing the app
import importlib, os, subprocess, sys, types
from unittest import mock
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want
    bad += not ok
    print(("ok  " if ok else "FAIL"), label, "" if ok else f"-> {got!r}  expected {want!r}")

import app
from srv import facade

def fake(name, **attrs):
    m = types.ModuleType(name)
    m.__dict__.update(attrs)
    sys.modules[name] = m
    return m

check("app is a Facade module", isinstance(app, facade.Facade))
check("import app and sys.modules['app'] are one object", sys.modules["app"] is app)
check("srv.facade is imported by app (not the test)", "srv.facade" in sys.modules)

def helper():
    return "orig"
other = object()
a = fake("srv.fake_a", helper=helper, own=other, subprocess=subprocess)
b = fake("srv.fake_b", helper=helper, unrelated=helper)  # `unrelated` holds the same object under ANOTHER name
c = fake("srv.fake_c", helper=lambda: "different object, same name")
sys.modules["srv.fake_none"] = None  # a half-imported or removed entry must be skipped
sys.modules["srvx"] = types.ModuleType("srvx")  # not a srv module: the prefix is the package, not the letters
sys.modules["srvx"].helper = helper
app.helper = helper
try:
    new = lambda: "patched"
    app.helper = new
    check("set: moved name forwarded to a srv module holding the same object", (a.helper, b.helper), (new, new))
    check("set: a srv module holding another object under that name is left alone", c.helper is not new)
    check("set: the same object under another name is left alone", b.unrelated is helper)
    check("set: a module that is not srv.* is left alone", sys.modules["srvx"].helper is helper)
    app.helper = helper
    check("set: restore is forwarded too", (a.helper, b.helper), (helper, helper))

    del app.helper
    check("del: the name goes from app and from every srv module holding that object",
          (hasattr(app, "helper"), hasattr(a, "helper"), hasattr(b, "helper")), (False, False, False))
    check("del: the different object stays", callable(c.helper))
    app.helper = helper  # a brand-new name on app (old missing): nothing is forwarded, no srv module grows it
    check("new name: set on app only", (app.helper is helper, hasattr(a, "helper"), hasattr(b, "helper")), (True, False, False))
    try:
        del app.not_there
        check("del of a missing name raises AttributeError", False)
    except AttributeError:
        check("del of a missing name raises AttributeError", True)

    # a module reference: patching app.subprocess reaches srv code that imported subprocess
    fakesub = types.SimpleNamespace()
    with mock.patch("app.subprocess", fakesub):
        check("patch(app.subprocess): forwarded in", (app.subprocess, a.subprocess), (fakesub, fakesub))
    check("patch(app.subprocess): restored out", (app.subprocess, a.subprocess), (subprocess, subprocess))
    # patch.object on a name that exists only on app and is a plain dict mutated in place
    with mock.patch.dict(app.CACHE, {"t": 5.0}):
        check("patch.dict still works (in-place, no forwarding needed)", app.CACHE["t"], 5.0)

    # srv.facade itself is skipped: patching app.sys must not rebind facade.sys
    fsys = types.SimpleNamespace()
    real_sys = app.sys
    app.sys = fsys
    try:
        check("srv.facade's own bindings are not rewritten", facade.sys is real_sys)
    finally:
        app.sys = real_sys

    # reload: app re-reads the env, every srv* module is dropped and re-imported
    check("fake srv modules present before reload", "srv.fake_a" in sys.modules)
    app = importlib.reload(app)
    check("reload: srv.fake_a dropped", "srv.fake_a" not in sys.modules)
    check("reload: srv.facade re-imported", "srv.facade" in sys.modules and sys.modules["srv.facade"] is not facade)
    check("reload: app is still one object and still a Facade", (sys.modules["app"] is app, type(app).__name__), (True, "Facade"))

    # install(): only the program run as __main__ (python3 app.py) is also `import app`
    saved = sys.modules.pop("app")
    try:
        probe = types.ModuleType("__main__")
        facade.install(probe)
        check("install: __main__ becomes sys.modules['app']", sys.modules["app"] is probe)
        check("install: and is switched to the Facade class", isinstance(probe, facade.Facade))
        other_mod = types.ModuleType("__main__")
        facade.install(other_mod)
        check("install: setdefault never replaces an existing 'app'", sys.modules["app"] is probe)
        sys.modules.pop("app")
        named = types.ModuleType("dash_app_copy")
        facade.install(named)
        check("install: a copy under another name does not take 'app'", "app" not in sys.modules)
        check("install: but is a Facade too", isinstance(named, facade.Facade))
    finally:
        sys.modules["app"] = saved

    # module_of(): the way back from globals() to a module that is in no sys.modules
    ns = {"x": 1}
    try:
        facade.module_of(ns)
        check("module_of: a plain dict has no module", False)
    except LookupError:
        check("module_of: a plain dict has no module", True)
    mine = types.ModuleType("loose")
    check("module_of: finds the module owning a namespace", facade.module_of(vars(mine)) is mine)

    # the other ways app.py is loaded: spec_from_file_location + module_from_spec + exec_module with NO sys.modules entry
    # (test/test_hbfast.py, test/test_rel22.py). The copy purges srv* like any load, so a fake srv module goes in afterwards.
    import importlib.util
    spec = importlib.util.spec_from_file_location("dash_app_loose", os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app.py"))
    loose = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(loose)
    check("unregistered load: works and is a Facade", isinstance(loose, facade.Facade) or type(loose).__name__ == "Facade")
    check("unregistered load: not registered, 'app' still the real one", ("dash_app_loose" not in sys.modules, sys.modules["app"] is app), (True, True))
    lf = sys.modules["srv.facade"]
    lm = fake("srv.fake_loose", subprocess=loose.subprocess)
    sentinel = types.SimpleNamespace()
    loose.subprocess = sentinel
    check("unregistered load: patches forward to srv modules too", lm.subprocess is sentinel)
    loose.subprocess = subprocess
    check("unregistered load: restore forwards too", lm.subprocess is subprocess)
    check("unregistered load used the fresh srv.facade", type(loose).__module__ == "srv.facade" and type(loose) is lf.Facade)
finally:
    for k in ("srv.fake_loose", "srv.fake_a", "srv.fake_b", "srv.fake_c", "srv.fake_none", "srvx"):
        sys.modules.pop(k, None)
    if hasattr(app, "helper"):
        del app.helper
sys.exit(1 if bad else 0)
