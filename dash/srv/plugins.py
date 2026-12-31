"""srv.plugins: the dash side of the plugin loader (the CLI side is cct/plugins.py; docs/PLUGINS.md is the contract).

Same knob and same trust line as the CLI: ``CCT_PLUGINS`` (env or cct profile; empty = nothing loads), each name looked up in
``<CCT_DIR>/plugins/<name>/`` then ``<repo>/plugins/<name>/`` and nowhere else, symlinks leaving those dirs refused. The dash
imports nothing from cct, so the rules are restated here (tests/test_plugins_dash.py holds the two to each other).

Unlike the CLI, NOTHING here may take the dash down: a plugin that is missing, broken or asks for something illegal is skipped
as a whole with one stderr line. A plugin with no ``dash.py`` is a CLI-only plugin and is skipped silently.

``dash.py`` may define any of:
  get_routes  = {"/api/x": fn(app, h) -> (code, json_obj)}        h is the request handler; the dash's auth check already ran
  post_routes = {"/api/x": fn(app, h, body) -> (code, json_obj)}  ditto, incl. the per-boot token; body is the parsed JSON
  raw_routes  = {"/x/": fn(app, h, rest) -> (code, ctype, bytes, headers)}  GET of anything under the prefix /x/ (rest = what follows it,
                                                                  with the query); the guard ran; the dash sends the bytes as they are
  spa_paths   = ["/x"]                                            page URLs that serve the app shell
  panel       = {"path": "x", "tab": "My tab", "html": "..."}     one nav tab with its <main>; optional "script": JS text, served as an
                                                                  immutable /assets/plugin-<hash>.js and loaded by a <script src> right after the
                                                                  <main> (the html itself still takes no <script>/<style>)
Core routes always win over a plugin's. Every route, raw prefix, page path and the panel must be listed under `dash` in the
plugin's plugin.json; one that is not skips the plugin.
"""

import hashlib
import html
import importlib.util
import json
import os
import pathlib
import re
import stat
import sys
import traceback

from srv.config import HOME
from srv.profile import _profile_value

REPO_PLUGINS = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__)))), "plugins")
_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")
_ROUTE_RE = re.compile(r"/api/(?!v1/)[a-z0-9_/-]+")
_RAW_RE = re.compile(r"/(?!api/)[a-z0-9_-]+/")
_SPA_RE = re.compile(r"/(?!api/)[a-z0-9_-]+(?:/[a-z0-9_-]+)*")
_PANEL_RE = re.compile(r"[a-z][a-z0-9-]*")
SECURITY_PLUGINS = frozenset({"calls", "cellclaude", "cells", "fetch", "devices", "sbie"})  # cct/plugins.py's list


def allowlist():
    """The only two dirs a plugin may load from."""
    return (os.path.join(_profile_value("CCT_DIR") or f"{HOME}/.cct", "plugins"), REPO_PLUGINS)


def enabled_names():
    return [p.strip() for p in _profile_value("CCT_PLUGINS").split(",") if p.strip()]


class Plugins:
    def __init__(self):
        self.get, self.post, self.spa, self.panels, self.modules, self.raw = {}, {}, [], [], {}, {}

    def assets(self):
        """{path: (content type, bytes)} of the panels' scripts, named by content hash like the page's own assets."""
        return {script_path(s): ("text/javascript; charset=utf-8", s.encode()) for *_, s in self.panels if s}


def script_path(script):
    return f"/assets/plugin-{hashlib.sha1(script.encode()).hexdigest()[:10]}.js"


def _link_stays(link, root):
    """A relative link that reaches its target without ever leaving `root`, step by step (cct/plugins.py)."""
    target = os.readlink(link)
    cur = os.path.realpath(os.path.dirname(link))
    for part in target.split(os.sep):
        cur = os.path.realpath(os.path.join(cur, part))
        if cur != root and not cur.startswith(root + os.sep):
            return False
    return not os.path.isabs(target)


def _require_private(base, plugin_dir):
    """cct/plugins.py's rule for an installed plugin, `plugin_dir` being the real path that gets imported: it, all in it,
    <CCT_DIR> and plugins/ (never a link) are this user's or root's and not group- or world-writable, no link inside
    leaves the folder, and the folders above the real <CCT_DIR> follow ssh's rule (sticky may be writable); else
    ValueError, before any import."""

    def refuse(path, why):
        chmod = "chmod -R go-w" if path == plugin_dir or path.startswith(plugin_dir + os.sep) else "chmod go-w"
        return ValueError(f"{path} {why}; make it yours and `{chmod} {path}`")

    if os.path.islink(base):
        raise refuse(base, "is a link (make it a real folder)")
    cct_dir = os.path.realpath(os.path.dirname(base))
    above = [str(p) for p in pathlib.Path(cct_dir).parents]
    todo, seen = [plugin_dir, cct_dir, base, *above], set()
    while todo:
        path = todo.pop()
        try:
            inside = path.startswith(plugin_dir + os.sep)
            if inside and os.path.islink(path) and not _link_stays(path, plugin_dir):
                raise refuse(path, "is a link that leaves the plugin folder (or is absolute)")
            st = os.stat(path)
            if st.st_uid not in (os.geteuid(), 0):
                raise refuse(path, f"belongs to uid {st.st_uid}")
            if st.st_mode & 0o022 and not (path in above and st.st_mode & stat.S_ISVTX):
                raise refuse(path, f"is group or world writable ({stat.S_IMODE(st.st_mode):o})")
            key = (st.st_dev, st.st_ino)
            if (inside or path == plugin_dir) and stat.S_ISDIR(st.st_mode) and key not in seen:
                seen.add(key)
                todo.extend(e.path for e in os.scandir(path))
        except OSError as e:
            raise refuse(path, f"cannot be checked ({e.strerror})") from e


def _find(name, bases):
    """The plugin's dir, from the first base holding <name>/__init__.py; ValueError when refused or absent."""
    if not _NAME_RE.fullmatch(name):
        raise ValueError("not a plain plugin name")
    if name.casefold() in SECURITY_PLUGINS:  # the repo only; a second copy is refused, not picked
        host, repo = bases
        if os.path.lexists(os.path.join(host, name)):
            raise ValueError(f"security plugin: loads only from {repo}; remove {os.path.join(host, name)}")
        bases = (repo,)
    for base in bases:
        d = os.path.join(base, name)
        if os.path.isfile(os.path.join(d, "__init__.py")):
            _contained(d, base)
            _contained(os.path.join(d, "__init__.py"), d)
            if base != REPO_PLUGINS:
                d = os.path.realpath(d)  # import by the checked path: no link above it can redirect it later
                _require_private(base, d)
                sys.dont_write_bytecode = True  # a group-writable __pycache__ would be refused next time
            return d
    raise ValueError("not found in the allowlisted plugin dirs (%s)" % ", ".join(bases))


def _contained(path, base):
    if not os.path.realpath(path).startswith(os.path.realpath(base) + os.sep):
        raise ValueError(f"{path} resolves outside {base}")


def _manifest_rules():
    """cct/pluginmanifest.py, loaded by path: one validator for both loaders, and no `import cct`."""
    path = os.path.join(os.path.dirname(REPO_PLUGINS), "cct", "pluginmanifest.py")
    spec = importlib.util.spec_from_file_location("cct_dash_pluginmanifest", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _admit(d, enabled):
    """The manifest's `dash` declaration; ValueError for a bad or missing plugin.json, or a missing HARD requirement."""
    rules = _manifest_rules()
    man = rules.load(d)
    env = dict(os.environ)
    env.update({k: v for k in rules.keys(man) if (v := _profile_value(k))})  # the profile too
    cct_dir = os.path.dirname(allowlist()[0])
    rows = rules.check(man, env, cct_dir, enabled)
    for r in rules.blockers(rows):
        raise ValueError(f"{r.kind} {r.name} is missing. Fix: {r.fix}")
    return man.get("dash", {})


def _check_declared(declared, **asks):
    """ValueError for anything dash.py registers that plugin.json's `dash` (read before the import) does not list."""
    for field, values in asks.items():
        extra = [v for v in values if v not in declared.get(field, ())]
        if extra:
            raise ValueError(f"{field}: {extra[0]!r} is not declared; add it to dash.{field} in plugin.json")


def _import(name, path):
    modname = f"cct_dash_plugin_{name}"
    spec = importlib.util.spec_from_file_location(modname, path)
    if spec.cached:  # the .pyc Python runs instead of the source (and the dir it writes to)
        _contained(spec.cached, os.path.dirname(path))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[modname] = mod
    try:
        spec.loader.exec_module(mod)
    except BaseException:
        del sys.modules[modname]
        raise
    return mod


def _routes(mod, attr, taken):
    routes = dict(getattr(mod, attr, {}))
    for path, fn in routes.items():
        if not _ROUTE_RE.fullmatch(path) or not callable(fn) or path in taken:
            raise ValueError(f"{attr}: bad or already taken route {path!r}")
    return routes


def _panel(mod, taken_ids):
    p = getattr(mod, "panel", None)
    if p is None:
        return None
    path, tab, body, script = p["path"], p["tab"], p["html"], p.get("script", "")
    if not _PANEL_RE.fullmatch(path) or path in taken_ids:
        raise ValueError(f"panel: bad or already taken path {path!r}")
    if not isinstance(tab, str) or not isinstance(body, str) or re.search(r"<(script|style)\b", body, re.I):
        raise ValueError("panel: tab and html are strings, with no <script> or <style> in the html")
    if not isinstance(script, str) or re.search(r"</script", script, re.I):
        raise ValueError("panel: script is a string that does not contain </script")
    return path, tab, body, script


def _add(out, name, bases, taken_ids, enabled):
    """Validate everything the plugin asks for, then commit: a refused plugin leaves no half behind."""
    d = _find(name, bases)
    declared = _admit(d, enabled)
    path = os.path.join(d, "dash.py")
    if not os.path.isfile(path):
        return  # a CLI-only plugin
    _contained(path, d)
    mod = _import(name, path)
    get, post = _routes(mod, "get_routes", out.get), _routes(mod, "post_routes", out.post)
    raw = dict(getattr(mod, "raw_routes", {}))
    if not all(_RAW_RE.fullmatch(k) and callable(f) and k not in out.raw for k, f in raw.items()):
        raise ValueError(f"raw_routes: bad or already taken prefix in {sorted(raw)!r}")
    spa = list(getattr(mod, "spa_paths", []))
    if not all(_SPA_RE.fullmatch(s) for s in spa):
        raise ValueError(f"spa_paths: not plain page paths: {spa!r}")
    panel = _panel(mod, taken_ids | {p[0] for p in out.panels})
    allowed = {**declared, "panel": [declared.get("panel")]}
    _check_declared(allowed, get_routes=get, post_routes=post, raw_routes=raw, spa_paths=spa, panel=[panel[0]] if panel else [])
    out.get.update(get)
    out.post.update(post)
    out.raw.update(raw)
    out.spa.extend(spa)
    if panel:
        out.panels.append(panel)
        out.spa.append("/" + panel[0])
    out.modules[name] = mod


def load(taken_ids=frozenset(), names=None, bases=None):
    """Every enabled plugin that has a dash side. `taken_ids`: element ids the page already uses."""
    out = Plugins()
    bases = allowlist() if bases is None else bases
    names = enabled_names() if names is None else names
    for name in names:
        if name in out.modules:
            continue
        try:
            _add(out, name, bases, set(taken_ids), names)
        except KeyboardInterrupt:
            raise
        except BaseException as e:  # SystemExit too: a plugin must never stop the dash
            print(f"dash: plugin {name!r} skipped: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
    return out


def call(fn, *args):
    """Run one plugin route -> (status, JSON bytes); its failure is a 500, never a dead connection."""
    try:
        code, obj = fn(*args)
        return int(code), json.dumps(obj).encode()
    except KeyboardInterrupt:
        raise
    except BaseException:
        traceback.print_exc()
        return 500, b'{"ok": false, "error": "plugin error"}'


def call_raw(fn, *args):
    """Run one plugin raw route -> (status, content type, bytes, headers); its failure is a 500, never a dead connection."""
    try:
        code, ctype, body, headers = fn(*args)
        return int(code), str(ctype), bytes(body), dict(headers)
    except KeyboardInterrupt:
        raise
    except BaseException:
        traceback.print_exc()
        return 500, "application/json", b'{"ok": false, "error": "plugin error"}', {}


def fill_page(raw, plugins, hosts, orgs):
    """The page's config slots: host aliases, org filter options, and what the loaded plugins add."""
    js = lambda xs: ",".join(json.dumps(x).replace("<", "\\u003c") for x in xs)
    ids = js(p[0] for p in plugins.panels)
    tabs = "".join(
        f'<span class="tab" role="tab" aria-selected="false" tabindex="-1" data-t="{path}">{html.escape(tab)}</span>'
        for path, tab, _, _s in plugins.panels
    )
    mains = "".join(
        f'<main id="{path}" hidden>{body}</main>' + (f'<script src="{script_path(script)}"></script>' if script else "")
        for path, _, body, script in plugins.panels
    )
    return (
        raw.replace("/*HOST_ALIASES*/", js(hosts))
        .replace("<!--ORG_OPTIONS-->", "".join(f"<option>{html.escape(o)}</option>" for o in orgs))
        .replace("/*PLUGIN_ROUTES*/", js(sorted(plugins.get)))
        .replace("/*PANEL_IDS*/", "," + ids if ids else "")
        .replace("<!--PLUGIN_TABS-->", tabs)
        .replace("<!--PLUGIN_PANELS-->", mains)
    )
