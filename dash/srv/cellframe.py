"""srv.cellframe: the page inside the sandboxed iframe that shows a cell's picture, with noVNC in one inline script.

The iframe's origin is opaque, so it cannot load modules from this dash. noVNC's released files lie unchanged in
dash/vendor/novnc and are joined here, in memory: each module becomes one function, imports and exports become plain
assignments. The files are checked against `DIGEST` first. The page carries no secret and no cell name.
"""

import base64
import functools
import hashlib
import os
import posixpath
import re

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NOVNC = os.path.join(HERE, "vendor", "novnc")  # noVNC 1.7.0, MPL-2.0; its vendor/pako: MIT and Zlib
DIGEST = "8a65b3e2eccbfa2162f6fa38cc35ccce0c2ea6587f338d183732663ca8f18315"
# All that is changed in it: a module may wait at its top, a function may not. H.264 is never offered here, so it stays off.
CHANGES = {"core/util/browser.js": ("supportsWebCodecsH264Decode = await _checkWebCodecsH264DecodeSupport();", "")}
PAGE = os.path.join(HERE, "cellview")
HOST = re.compile(r"[A-Za-z0-9.-]+(:[0-9]{1,5})?")

UNKNOWN = "a kind of import or export this joiner does not know"
_IMPORT = re.compile(r"""^import\s+([^'"]+?)\s+from\s+['"]([^'"]+)['"];?|^import\s+['"]([^'"]+)['"];?""", re.M)
_LIST = re.compile(r"^export\s*\{([^}]*)\};?", re.M)
_NAMED = re.compile(r"^export\s+((?:async\s+)?(?:const|let|var|function|class)\s+([\w$]+))", re.M)
_DEFAULT_NAMED = re.compile(r"^export\s+default\s+((?:function|class)\s+([\w$]+))", re.M)
_DEFAULT = re.compile(r"^export\s+default\s+", re.M)
_LEFT = re.compile(r"^\s*(?:import|export)\b(?!\s*[(:.])", re.M)


def files():
    """{path: text} of the vendored scripts. Raises when a byte differs from the release that was reviewed."""
    out, digest = {}, hashlib.sha256()
    for folder, _, names in os.walk(NOVNC):
        for name in names:
            if name.endswith(".js"):
                full = os.path.join(folder, name)
                with open(full, encoding="utf-8", newline="") as fh:
                    out[os.path.relpath(full, NOVNC)] = fh.read()
    for path in sorted(out):
        digest.update(f"{path}\n{hashlib.sha256(out[path].encode()).hexdigest()}\n".encode())
    if digest.hexdigest() != DIGEST:
        raise ValueError("the vendored noVNC is not the reviewed one")
    for path, (old, new) in CHANGES.items():
        if out[path].count(old) != 1:
            raise ValueError(f"{path}: the line to change is not there once")
        out[path] = out[path].replace(old, new)
    return out


def _import(path, needs):
    def one(m):
        at = posixpath.normpath(posixpath.join(posixpath.dirname(path), m[2] or m[3]))
        needs.append(at)
        what = m[1]
        if what is None:
            return f'R("{at}");'
        if re.fullmatch(r"\{[^{}]*\}", what):
            return "const " + re.sub(r"\s+as\s+", ":", what) + f'=R("{at}");'
        if re.fullmatch(r"\* as [\w$]+", what):
            return f'const {what[5:]}=R("{at}");'
        if re.fullmatch(r"[\w$]+", what):
            return f'const {what}=R("{at}").default;'
        raise ValueError(f"{path}: {UNKNOWN}")

    return one


def module(path, text):
    """(the module as `function(E){...}`, the modules it needs). Every export is a getter, so it is live as in a real module."""
    needs, names = [], {}

    def listed(m):
        for part in filter(None, (p.strip() for p in m[1].split(","))):
            inner, _, outer = part.partition(" as ")
            names[outer.strip() or inner] = inner.strip()
        return ""

    def named(m):
        names[m[2]] = m[2]
        return m[1]

    def default_named(m):
        names["default"] = m[2]
        return m[1]

    def default(_m):
        names["default"] = "_default_"
        return "const _default_="

    text = _IMPORT.sub(_import(path, needs), text)
    for pattern, how in ((_LIST, listed), (_DEFAULT_NAMED, default_named), (_DEFAULT, default), (_NAMED, named)):
        text = pattern.sub(how, text)
    if _LEFT.search(text):
        raise ValueError(f"{path}: {UNKNOWN}")
    live = ",".join(f"{k}:{{get:()=>{v}}}" for k, v in names.items())
    return f'function(E){{"use strict";Object.defineProperties(E,{{{live}}});\n{text}\n}}', needs


def join(sources, entry):
    """One script that runs `entry` with everything it needs, and nothing it does not; its value is the entry's exports."""
    done, todo = {}, [entry]
    while todo:
        path = todo.pop()
        if path not in done:
            done[path], needs = module(path, sources[path])
            todo += needs
    table = ",\n".join(f'"{p}":{done[p]}' for p in sorted(done))
    run = 'const C={},R=p=>{if(!C[p]){C[p]={};D[p](C[p]);}return C[p];};'
    return f'(()=>{{const D={{\n{table}\n}};{run}return R("{entry}");}})()'


def _text(name):
    with open(os.path.join(PAGE, name), encoding="utf-8") as fh:
        return fh.read()


def _hash(text):
    return "'sha256-" + base64.b64encode(hashlib.sha256(text.encode()).digest()).decode() + "'"


@functools.lru_cache(maxsize=1)
def page():
    """(the page, the CSP's hash of its script, of its style). Built once per boot."""
    script = f"const RFB={join(files(), 'core/rfb.js')}.default;\n{_text('frame.js')}"
    if re.search(r"</script|<!--", script, re.I):
        raise ValueError("the script would end its own element")
    style = _text("frame.css")
    html = (
        '<!doctype html><html lang="en"><head><meta charset="utf-8"><title>cell view</title>'
        f'<style>{style}</style></head><body><div id="screen"></div><p id="say" role="status"></p>'
        f"<script>{script}</script></body></html>"
    )
    return html.encode(), _hash(script), _hash(style)


def answer(host):
    """(code, headers, body) of the frame for a request that came with this Host, which `_guard` has accepted."""
    if not HOST.fullmatch(host):
        return 400, {"Content-Type": "text/plain"}, b"this host name cannot be used for a view"
    html, script, style = page()
    csp = (
        f"default-src 'none'; script-src {script}; style-src {style}; "
        f"connect-src ws://{host}/cellview/ws wss://{host}/cellview/ws; "
        f"frame-ancestors http://{host} https://{host}; base-uri 'none'; form-action 'none'; sandbox allow-scripts"
    )
    return (
        200,
        {
            "Content-Type": "text/html; charset=utf-8",
            "Content-Security-Policy": csp,
            "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "no-store",
        },
        html,
    )
