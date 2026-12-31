#!/usr/bin/env python3
"""Dash plugin loader (srv/plugins.py): CCT_PLUGINS -> the same allowlisted dirs as cct/plugins.py; routes behind the dash's own auth, SPA paths, one nav
panel; a broken or greedy plugin is skipped as a whole and the dash comes up. Also the config that replaced the built-in host and org lists."""
import _bootstrap  # noqa: F401  # isolate the host profile/DB before importing the app
import contextlib, http.client, io, json, os, re, shutil, sys, tempfile, threading, http.server
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
sys.path.insert(1, os.path.dirname(HERE))
HOME_SHIPPED = os.path.isdir(os.path.join(os.path.dirname(HERE), "plugins", "home"))  # a public export leaves it out
HOME_MODS = ["home"] if HOME_SHIPPED else []
HOME_ROUTES = ["/api/human-last"] if HOME_SHIPPED else []
HOME_ROUTES += ["/api/human-last"] if HOME_SHIPPED else []
HOME_ROUTES = sorted(set(HOME_ROUTES))  # one route where a tree knows only one of the two names
os.umask(0o022)  # an installed plugin that others can write is refused
CDIR = os.environ["CCT_DIR"]
os.makedirs(CDIR, exist_ok=True)
os.chmod(CDIR, 0o700)
OUTSIDE = tempfile.mkdtemp()


def plugin(name, dash=None, base=None, manifest=True, binaries=(), declares=None):
    d = os.path.join(base or os.path.join(CDIR, "plugins"), name)
    os.makedirs(d, exist_ok=True)
    open(os.path.join(d, "__init__.py"), "w").write('PLUGIN = {"name": "%s", "version": "1"}\n\n\ndef register(api):\n    pass\n' % name)
    if manifest:
        requires = {"python": {"stdlib": True}, "host": {"os": ["linux", "macos"]}, "binaries": [{"name": b, "hard": True} for b in binaries]}
        if declares is None:  # everything the source names, so a refusal below is never for want of a declaration
            paths, panel = re.findall(r'"([/.][^"]*)"', dash or ""), re.findall(r'"path": "([^"]+)"', dash or "")
            declares = {**dict.fromkeys(("get_routes", "post_routes", "raw_routes", "spa_paths"), paths), **({"panel": panel[0]} if panel else {})}
        json.dump({"name": name, "version": "1", "description": name, "requires": requires, "dash": declares}, open(os.path.join(d, "plugin.json"), "w"))
    if dash is not None:
        open(os.path.join(d, "dash.py"), "w").write(dash)
    return d


plugin("demo", '''
def _get(app, h):
    return 200, {"hello": "get", "has_app": callable(app._cct), "path": h.path}

def _post(app, h, body):
    return 201, {"echo": body}

def _boom(app, h):
    raise RuntimeError("boom")

def _nojson(app, h):
    return 200, {"x": object()}

get_routes = {"/api/demo": _get, "/api/demo/boom": _boom, "/api/demo/nojson": _nojson, "/api/state": _boom}
post_routes = {"/api/demo/post": _post, "/api/kill": _post}
spa_paths = ["/demo-deep/link"]
panel = {"path": "demo", "tab": "Demo <tab>", "html": "<p>demo panel</p>"}
''')
plugin("cli_only")
plugin("broken", "raise SystemExit(3)\n")
plugin("syntax", "def (:\n")
plugin("dup", 'get_routes = {"/api/demo": print}\nspa_paths = ["/dup-page"]\n')
plugin("badroute", 'get_routes = {"/api/v1/x": print}\n')
plugin("notcallable", 'post_routes = {"/api/nc": 1}\n')
plugin("badspa", 'spa_paths = [".*"]\n')
plugin("badpanel", 'panel = {"path": "inbox", "tab": "x", "html": "y"}\n')
plugin("scriptpanel", 'panel = {"path": "sp", "tab": "x", "html": "<script>1</script>"}\n')
plugin("typedpanel", 'panel = {"path": "tp", "tab": 1, "html": "y"}\n')
plugin("scripted", 'panel = {"path": "scr", "tab": "S", "html": "<i>s</i>", "script": "window.__scr=1;"}\n')
plugin("badscript", 'panel = {"path": "bs", "tab": "x", "html": "y", "script": "a</SCRIPT><b>"}\n')
plugin("typedscript", 'panel = {"path": "ts", "tab": "x", "html": "y", "script": 5}\n')
plugin("rawok", 'def _r(app, h, rest):\n    return 203, "text/plain", rest.encode(), {"X-R": "1"}\n\ndef _bad(app, h, rest):\n    raise RuntimeError("boom")\n\nraw_routes = {"/rawok/": _r, "/rawbad/": _bad}\n')
plugin("rawapi", 'raw_routes = {"/api/x/": print}\n')
plugin("rawdup", 'raw_routes = {"/rawok/": print}\n')
plugin("demo2", 'panel = {"path": "demo", "tab": "x", "html": "y"}\n')
plugin("real", "get_routes = {}\n", base=OUTSIDE)
os.symlink(os.path.join(OUTSIDE, "real"), os.path.join(CDIR, "plugins", "linked"))
d = plugin("linkdash")
os.symlink(os.path.join(OUTSIDE, "real", "dash.py"), os.path.join(d, "dash.py"))
d = plugin("linkpyc", "get_routes = {}\n")  # real dash.py, but its bytecode dir leaves the plugin folder
os.makedirs(os.path.join(OUTSIDE, "cache"))
os.symlink(os.path.join(OUTSIDE, "cache"), os.path.join(d, "__pycache__"))
plugin("nomanifest", "get_routes = {}\n", manifest=False)
plugin("nobinary", "get_routes = {}\n", binaries=["cct-no-such-binary"])
os.environ.update(
    CCT_PLUGINS="home, demo,cli_only,broken,syntax,dup,badroute,notcallable,badspa,badpanel,scriptpanel,typedpanel,scripted,badscript,typedscript,rawok,rawapi,rawdup,demo2,linked,linkdash,linkpyc,missing,../evil,demo,nomanifest,nobinary",
    CCT_DASH_HOST_META="local=linux/lab,aa=linux/boxa,bb=macos/boxb,junk=nope,=x/y",
    CCT_DASH_HOST_ALIASES="aa=aa2",
    CCT_DASH_ORG_OPTIONS=" Alpha, B&B ,,",
)
import app
import _t
from srv import plugins as P, remote as R
check = _t.checker("gw", width=100, cut=300)

# ---- the same trust line as the CLI loader
from cct import plugins as C
check("the repo plugin dir is the CLI's", P.REPO_PLUGINS, os.path.realpath(str(C._REPO_PLUGINS)))
check("the plain-name rule is the CLI's", P._NAME_RE.pattern, C._NAME_RE.pattern.strip("^$"))
check("the installed dir comes first, under CCT_DIR", P.allowlist()[0], os.path.join(CDIR, "plugins"))

# ---- what loaded
check("home, demo and scripted loaded; cli-only, broken, greedy, escaping and missing ones did not", sorted(app.PLUGINS.modules), ["demo", *HOME_MODS, "rawok", "scripted"])
check("routes of the loaded ones only", (sorted(app.PLUGINS.get), sorted(app.PLUGINS.post)),
      (sorted([*HOME_ROUTES, "/api/demo", "/api/demo/boom", "/api/demo/nojson", "/api/state"]), ["/api/demo/post", "/api/kill"]))
check("a refused plugin leaves nothing behind (dup's SPA page)", app.PLUGINS.spa, ["/demo-deep/link", "/demo", "/scr"])
check("a linked __pycache__ is refused, nothing of it imported", "cct_dash_plugin_linkpyc" in sys.modules, False)
check("... and nothing was written outside the plugin folder", os.listdir(os.path.join(OUTSIDE, "cache")), [])
# a checkout plugin skips the owner check, so the import's own bytecode check is what refuses it
refused = ""
try:
    P._import("linkpyc", os.path.join(CDIR, "plugins", "linkpyc", "dash.py"))
except ValueError as e:
    refused = str(e)
check("the import itself refuses bytecode outside the plugin folder", "resolves outside" in refused, True)
for bad, why in (("nomanifest", "plugin.json: missing"), ("nobinary", "binary cct-no-such-binary is missing")):
    try:
        P._admit(os.path.join(CDIR, "plugins", bad), [bad])
        got = "admitted"
    except Exception as e:
        got = str(e)
    check(f"{bad}: refused with the reason", why in got, True)

# ---- every shipped plugin with a dash side loads it, and declares exactly what it serves
FIELDS = ("get_routes", "post_routes", "raw_routes", "spa_paths")
shipped = sorted(n for n in os.listdir(P.REPO_PLUGINS) if os.path.isfile(os.path.join(P.REPO_PLUGINS, n, "dash.py")))
check("the shipped dash plugins are found", {"calls", "home", "kanban"} <= set(shipped), True)
for name in shipped:
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        mod = P.load(names=[name], bases=(os.path.join(CDIR, "none"), P.REPO_PLUGINS)).modules.get(name)
    serves = {f: sorted(getattr(mod, f, ())) for f in FIELDS} | {"panel": (getattr(mod, "panel", None) or {}).get("path")}
    decl = json.load(open(os.path.join(P.REPO_PLUGINS, name, "plugin.json"))).get("dash", {})
    declared = {f: sorted(set(decl.get(f, ()))) for f in FIELDS} | {"panel": decl.get("panel")}
    check(f"shipped {name}: its dash side loads and matches plugin.json", (mod is not None, err.getvalue(), serves), (True, "", declared))

# ---- what plugin.json does not declare is not served
DECL = {"get_routes": ["/api/und"], "post_routes": ["/api/und/p"], "raw_routes": ["/und/"], "spa_paths": ["/und-page"], "panel": "und"}
UND = """get_routes = {"/api/und": print}
post_routes = {"/api/und/p": print}
raw_routes = {"/und/": print}
spa_paths = ["/und-page"]
panel = {"path": "und", "tab": "U", "html": "u"}
"""


def load_und(source, declares):
    plugin("und", source, declares=declares)
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        out = P.load(names=["und"])
    return out, err.getvalue()


out, err = load_und(UND, DECL)
check("a fully declared plugin loads", (sorted(out.modules), sorted(out.get), sorted(out.post), out.spa, err), (["und"], ["/api/und"], ["/api/und/p"], ["/und-page", "/und"], ""))
for field in DECL:
    out, err = load_und(UND, {k: v for k, v in DECL.items() if k != field})
    check(f"undeclared {field}: the plugin is skipped as a whole, with one line", (out.modules, out.get, out.post, out.spa, out.panels, err.count("\n"), f"'und' skipped: ValueError: {field}: " in err), ({}, {}, {}, [], [], 1, True))
out, err = load_und(UND, {**DECL, "panel": "undx"})
check("the panel's declared path must match exactly", (out.modules, "panel: 'und' is not declared" in err), ({}, True))
out, err = load_und(UND, {**DECL, "extra": []})
check("an unknown dash field is a bad manifest", (out.modules, "field dash.extra: unknown field" in err), ({}, True))
own = plugin("ownkey")
man = json.load(open(os.path.join(own, "plugin.json")))
man["requires"]["config"] = [{"key": "CCT_P1_OWN", "default": None, "required": True, "hard": True}]
json.dump(man, open(os.path.join(own, "plugin.json"), "w"))
profile = os.path.join(OUTSIDE, "profile")
open(profile, "w").write("CCT_P1_OWN=yes\n")
was = os.environ.get("CCT_PROFILE")
os.environ["CCT_PROFILE"] = profile
P._admit(own, ["ownkey"])  # raises when the profile's value is not seen
os.environ.pop("CCT_PROFILE") if was is None else os.environ.update(CCT_PROFILE=was)
check("a failed import is not left in sys.modules", [m for m in ("cct_dash_plugin_broken", "cct_dash_plugin_syntax") if m in sys.modules], [])

srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
port = srv.server_address[1]


def req(method, path, body=None, token=True, **headers):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
    if method == "POST":
        headers.update({"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{port}"})
        if token:
            headers["X-Dash"] = app.DASH_TOKEN
    c.request(method, path, body=body, headers=headers)
    r = c.getresponse(); b = r.read(); c.close()
    return r.status, b


st, b = req("GET", "/api/demo?x=1")
check("GET plugin route gets the dash module and the request", (st, json.loads(b)), (200, {"hello": "get", "has_app": True, "path": "/api/demo?x=1"}))
check("... behind the dash's own host check", req("GET", "/api/demo", Host="evil.example")[0], 403)
check("a raising handler is a 500, not a dead connection", req("GET", "/api/demo/boom"), (500, b'{"ok": false, "error": "plugin error"}'))
check("an unserialisable answer is a 500 too", req("GET", "/api/demo/nojson")[0], 500)
app.state_payload = lambda: {"generated": 1, "states": {}}
app.note_viewer = lambda *a, **k: None
check("a core GET route wins over a plugin's", req("GET", "/api/state")[0], 200)
st, b = req("POST", "/api/demo/post", json.dumps({"a": 1}))
check("POST plugin route gets the parsed body", (st, json.loads(b)), (201, {"echo": {"a": 1}}))
check("... only with the per-boot token", req("POST", "/api/demo/post", "{}", token=False)[0], 403)
check("... an unknown POST stays 404", req("POST", "/api/demo/nope", "{}")[0], 404)
app.kill_session = lambda name: (200, {"ok": True, "core": name})
check("a core POST route wins over a plugin's", json.loads(req("POST", "/api/kill", json.dumps({"name": "n"}))[1]), {"ok": True, "core": "n"})
check("the home plugin's route answers", req("GET", "/api/human-last")[0], 200 if HOME_SHIPPED else 404)

# ---- page: panel, SPA paths, host and org slots
st, page = req("GET", "/demo")
page = page.decode()
check("the panel's path and the plugin's SPA path serve the app", (st, req("GET", "/demo-deep/link/")[0], req("GET", "/dup-page")[0]), (200, 200, 404))
sp = P.script_path("window.__scr=1;")
check("a panel's optional script is a hashed immutable asset loaded by <script src> right after its <main>; a panel without one has none; the page still splits", ('<main id="scr" hidden><i>s</i></main><script src="%s"></script>' % sp in page, '<main id="demo" hidden><p>demo panel</p></main><script' not in page, app.ASSETS[sp][1], app._SPLIT is not None), (True, True, b"window.__scr=1;", True))
check("one nav tab (escaped) and its <main>", ('data-t="demo">Demo &lt;tab&gt;</span>' in page, '<main id="demo" hidden><p>demo panel</p></main>' in page), (True, True))
js = app.ASSETS and next(b.decode() for p, (ct, b, _) in app.ASSETS.items() if p.endswith(".js") and "/plugin-" not in p)
check("the script knows the panel and the plugin routes", ('"profiles","demo","scr"]' in js, '"/api/human-last",' in js), (True, True))
check("org options come from the config, escaped", "<option value=\"\">all orgs</option><option>Alpha</option><option>B&amp;B</option></select>" in page, True)
check("host aliases for the page: every configured host and alias, not `local`", 'new Set(["aa","aa2","bb"])' in js, True)
check("the service worker knows the plugin pages", b"/demo-deep/link/?" in app.sw_body(), True)
check("no slot is left unfilled", [s for s in ("/*HOST", "/*PLUGIN", "/*PANEL", "<!--ORG", "<!--PLUGIN") if s in page + js], [])

# ---- host config
check("host table: configured, junk dropped", R.HOST_META, {"local": ("linux", "lab"), "aa": ("linux", "boxa"), "bb": ("macos", "boxb")})
check("local rows carry the configured location", app.LOCAL_LOC, "linux/lab")
empty = R._host_meta("")
check("unset: only this machine, under its own hostname", (list(empty), empty["local"][1]), (["local"], R.socket.gethostname()))
check("configured host alias rewrites, others do not", (app.canon_host_name("aa:x"), app.canon_host_name("bb:x")), ("aa2:x", "bb:x"))

# ---- nothing enabled: the neutral page
none = P.load(names=[])
raw = open(os.path.join(HERE, "index.html")).read()
plain = P.fill_page(raw, none, [], [])
check("nothing configured: no plugin routes, hosts, orgs or panels", ('const DASH_ROUTES=[];' in plain, "new Set([])" in plain, '<option value="">all orgs</option></select>' in plain, '"profiles"];' in plain), (True, True, True, True))
try:
    P.call(lambda: (_ for _ in ()).throw(KeyboardInterrupt))
    got = "swallowed"
except KeyboardInterrupt:
    got = "raised"
check("Ctrl-C in a route is not swallowed", got, "raised")
kb = os.path.join(tempfile.mkdtemp(), "plugins")
plugin("ctrlc", "raise KeyboardInterrupt\n", base=kb)
try:
    P.load(names=["ctrlc"], bases=(kb,))
    got = "swallowed"
except KeyboardInterrupt:
    got = "raised"
check("... nor on import", got, "raised")
pv = P.load(names=["preview"], bases=(os.path.join(CDIR, "none"), P.REPO_PLUGINS))  # the shipped plugin, not a fixture: a half load (module in, GET route in, raw prefix out) is silent
check("the shipped preview plugin loads whole: module, raw prefix, GET route, panel", ("preview" in pv.modules, sorted(pv.raw), sorted(pv.get), [p[0] for p in pv.panels]), (True, ["/preview/"], ["/api/preview/ports"], ["preview"]))
# ---- raw routes (a prefix answered with its own bytes and headers)
check("a raw prefix loads; a /api/ prefix and a taken prefix are refused as a whole plugin", (sorted(app.PLUGINS.raw), "rawapi" in app.PLUGINS.modules, "rawdup" in app.PLUGINS.modules), (["/rawbad/", "/rawok/"], False, False))
check("call_raw -> (code, type, bytes, headers)", P.call_raw(app.PLUGINS.raw["/rawok/"], app, None, "a?b"), (203, "text/plain", b"a?b", {"X-R": "1"}))
check("call_raw: a plugin that dies is a 500, not a dead connection", P.call_raw(app.PLUGINS.raw["/rawbad/"], app, None, "")[0], 500)
try:
    P.call_raw(lambda: (_ for _ in ()).throw(KeyboardInterrupt))
    got = "swallowed"
except KeyboardInterrupt:
    got = "raised"
check("call_raw lets KeyboardInterrupt through", got, "raised")
srv2 = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv2.serve_forever, daemon=True).start()
c2 = http.client.HTTPConnection("127.0.0.1", srv2.server_address[1], timeout=20); c2.request("GET", "/rawok/hello?x=1"); r2 = c2.getresponse(); b2 = r2.read(); c2.close()
check("the dash serves a raw route's bytes, type and headers (query kept)", (r2.status, b2, r2.getheader("Content-Type"), r2.getheader("X-R"), r2.getheader("Cache-Control")), (203, b"hello?x=1", "text/plain", "1", "no-store"))
# ---- security plugins: the repo's copy only (cct/plugins.py's rule)
check("the security list is the CLI's", P.SECURITY_PLUGINS, C.SECURITY_PLUGINS)
host, repo = (os.path.join(tempfile.mkdtemp(), "plugins") for _ in range(2))
in_repo = plugin("sbie", base=repo)
check("a security plugin is found in the repo dir", P._find("sbie", (host, repo)), in_repo)
plugin("sbie", "get_routes = {}\n", base=host)
try:
    got = P._find("sbie", (host, repo))
except ValueError as e:
    got = "security plugin" in str(e) and os.path.join(host, "sbie") in str(e)
check("a second copy under CCT_DIR is refused, not picked", got, True)
check("... and the dash skips it and stays up", P.load(names=["sbie"], bases=(host, repo)).modules, {})
# ---- an installed plugin must be private to this user (cct/plugins.py's rule)
def refusal(bases):
    try:
        P._find("mine", bases)
    except ValueError as e:
        return str(e)
    return ""


top = tempfile.mkdtemp()
base = os.path.join(top, "plugins")
d = plugin("mine", "get_routes = {}\n", base=base)
os.mkdir(os.path.join(d, "etc"))
os.symlink("..", os.path.join(d, "etc", "loop"))
check("a private installed plugin is found, a link loop ends", refusal((base, repo)), "")
for what, path, mode in (("folder", d, 0o775), ("file", os.path.join(d, "dash.py"), 0o664), ("plugins/", base, 0o777), ("CCT_DIR", top, 0o770)):
    old = os.stat(path).st_mode
    os.chmod(path, mode)
    check(f"a group- or world-writable {what} is refused", "group or world writable" in refusal((base, repo)), True)
    os.chmod(path, old)
real = os.geteuid()
os.geteuid = lambda: real + 1
check("a foreign owner is refused", f"belongs to uid {real}" in refusal((base, repo)), True)
os.geteuid = lambda: real
os.symlink("gone", os.path.join(d, "dangling"))
check("what cannot be checked is refused", "cannot be checked" in refusal((base, repo)), True)
os.unlink(os.path.join(d, "dangling"))
# the three ways to swap what was checked
shared = os.path.join(top, "shared")
os.mkdir(shared)
open(os.path.join(shared, "h.py"), "w").write("")
os.symlink(shared, os.path.join(shared, "cur"))
os.chmod(shared, 0o777)
link = os.path.join(d, "helper.py")
for what, target in (("a link to a 0644 file in a 0777 folder", os.path.join(shared, "h.py")),
                     ("a link through a second link", os.path.relpath(os.path.join(shared, "cur", "h.py"), d))):
    os.symlink(target, link)
    check(f"{what} is refused", "leaves the plugin folder" in refusal((base, repo)), True)
    os.unlink(link)
up = os.path.join(top, "up")
inner = os.path.join(up, "cct", "plugins")
os.makedirs(inner)
plugin("mine", "get_routes = {}\n", base=inner)
os.chmod(up, 0o777)
check("a 0777 folder above CCT_DIR is refused", "group or world writable" in refusal((inner, repo)), True)
os.chmod(up, 0o1777)
check("... a sticky one is not", refusal((inner, repo)), "")
os.rename(base, base + ".real")
os.symlink(base + ".real", base)
check("a linked plugins/ is refused", "is a link" in refusal((base, repo)), True)
shutil.rmtree(OUTSIDE); shutil.rmtree(os.path.dirname(kb)); shutil.rmtree(os.path.dirname(host)); shutil.rmtree(os.path.dirname(repo)); shutil.rmtree(top)
print("all passed" if not check.bad else f"{check.bad} FAILED"); sys.exit(1 if check.bad else 0)
