"""/download/, /install.sh, /install.ps1: the desktop app's installers, served by the dash itself (tailnet only, same listener, same guard, same look).

Rule #1 (one UI, one code base): this page uses the dash's own colour variables; the desktop app itself loads the live dash and ships no UI.
Installers are built locally (the Linux box builds .deb + AppImage; the Mac and Windows hosts build their own, see dash/desktop/README.md) and dropped into DIST. Nothing is
uploaded anywhere; a file that is not in DIST is not offered. Checksums are computed from the files on disk, so the page, SHA256SUMS and the files cannot disagree.
`h` is the dash request handler (its _guard and _emit are used); every route sits behind the same network guard as the rest of the dash."""

import hashlib
import html
import os
import re
import threading

from srv.profile import public_base

DIST = os.path.expanduser("~/.cct/desktop-dist")
APP = "cct-dash-desktop"
# file name -> (OS label, what it is, install hint); the build script (dash/desktop/build-dist.sh) names its outputs exactly like this
NAME_RE = re.compile(rf"{APP}-(linux|macos|windows)-(x86_64|aarch64)\.(AppImage|deb|dmg|msi|exe)")
KINDS = {
    "AppImage": ("Linux", "AppImage (runs anywhere, no root)"),
    "deb": ("Linux", ".deb (Debian, Ubuntu, Pop!_OS; needs sudo)"),
    "dmg": ("macOS", "disk image"),
    "msi": ("Windows", "MSI installer"),
    "exe": ("Windows", "setup .exe"),
}
_CACHE = {}
_L = threading.Lock()


def sha256(path):
    """Hex digest, remembered per (path, size, mtime) so a page view never re-reads a 100 MB file."""
    st = os.stat(path)
    key = (path, st.st_size, st.st_mtime_ns)
    with _L:
        if key in _CACHE:
            return _CACHE[key]
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    with _L:
        _CACHE[key] = h.hexdigest()
    return _CACHE[key]


def files():
    """[{name, os, os_key, arch, ext, what, size, sha256}] for every installer in DIST, sorted by name. Anything else in the directory is ignored."""
    out = []
    try:
        names = sorted(os.listdir(DIST))
    except OSError:
        return out
    for n in names:
        m = NAME_RE.fullmatch(n)
        p = os.path.join(DIST, n)
        if not m or not os.path.isfile(p) or os.path.islink(p):
            continue
        label, what = KINDS[m.group(3)]
        out.append({"name": n, "os": label, "os_key": m.group(1), "arch": m.group(2), "ext": m.group(3), "what": what, "size": os.path.getsize(p), "sha256": sha256(p)})
    return out


def sums_text():
    return "".join(f"{f['sha256']}  {f['name']}\n" for f in files())


def _mb(n):
    return f"{n / 1048576:.1f} MB"


def page_html():
    fs = files()
    rows = ""
    for os_name in ("Linux", "macOS", "Windows"):
        mine = [f for f in fs if f["os"] == os_name]
        if not mine:
            rows += f'<div class="card"><h2>{os_name}</h2><p class="mut">No build yet. Build recipe: dash/desktop/README.md.</p></div>'
            continue
        items = "".join(
            f'<li><a class="btn" href="/download/{html.escape(f["name"])}">Download {html.escape(f["arch"])} {html.escape(f["what"])}</a> <span class="mut">{_mb(f["size"])}</span>'
            f'<br><code class="sum">sha256 {f["sha256"]}</code></li>'
            for f in mine
        )
        rows += f'<div class="card"><h2>{os_name}</h2><ul>{items}</ul></div>'
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>cct dash desktop app</title>
<style>:root{{color-scheme:dark;--bg:#0a0e0b;--fg:#b5ffc6;--mut:#91b69b;--line:#245138;--card:#0c1911;--bad:#ff8585;--warn:#ffd84d;--warnbg:#302b13;--acc:#00d4ff;--ink:#06110b;--strong:#deffe6}}
body{{margin:0;background:var(--bg);color:var(--fg);font:14px/1.5 ui-monospace,Menlo,Consolas,monospace}}main{{max-width:760px;margin:0 auto;padding:20px 16px 60px}}
h1{{font-size:18px;color:var(--strong)}}h2{{font-size:15px;margin:0 0 8px;color:var(--strong)}}.card{{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:10px 14px;margin:0 0 12px}}
.mut{{color:var(--mut)}}ul{{margin:0;padding-left:18px}}li{{margin:0 0 10px}}.btn{{display:inline-block;background:var(--acc);color:var(--ink);font-weight:700;border-radius:6px;padding:3px 10px;text-decoration:none}}
.sum{{font-size:11px;color:var(--mut);word-break:break-all}}pre{{background:var(--bg);border:1px solid var(--line);border-radius:6px;padding:8px;overflow:auto;margin:6px 0}}
.warn{{background:var(--warnbg);border:1px solid var(--warn);border-radius:8px;padding:8px 12px;margin:0 0 12px}}a{{color:var(--acc)}}</style></head><body><main>
<h1>cct dash desktop app</h1>
<p class="mut">A thin native window around the live dash (tray icon, OS notifications for Inbox items, auto-reconnect). It shows this very dash, so a dash deploy updates it. Tailnet only.</p>
<div class="card"><h2>One-line install</h2><p class="mut">Linux / macOS (checks the SHA-256, installs into your home, no sudo):</p><pre>curl -fsSL {public_base()}/install.sh | sh</pre>
<p class="mut">Linux .deb instead (uses sudo): <code>curl -fsSL {public_base()}/install.sh | sh -s -- --deb</code></p>
<p class="mut">Windows (PowerShell):</p><pre>irm {public_base()}/install.ps1 | iex</pre></div>
{rows}
<div class="warn"><b>Unsigned builds.</b> macOS Gatekeeper: right-click the app, choose Open, then Open again. Windows SmartScreen: More info, then Run anyway. Signing needs the human's own developer accounts; we do not create any.</div>
<p class="mut">All checksums: <a href="/download/SHA256SUMS">SHA256SUMS</a>. They come from the same server as the downloads: they catch a damaged file, not a server that hands out something else. Pairing for notifications: open Devices in this dash, make a code, run <code>cct-dash-desktop --pair CODE</code>.</p>
</main></body></html>"""


INSTALL_SH = r"""#!/bin/sh
# cct dash desktop app installer (tailnet only). Usage: curl -fsSL __BASE__/install.sh | sh [-s -- --deb] [--base URL]
# Downloads the build for this OS/arch from the dash host, REFUSES to install it unless its SHA-256 matches SHA256SUMS, installs into your home (no sudo, except --deb).
set -eu
BASE="__BASE__"
DEB=0
while [ $# -gt 0 ]; do
  case "$1" in
    --deb) DEB=1 ;;
    --base) shift; BASE="$1" ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
  shift
done
# plain http only to an EXACT host: loopback, a *.ts.net name or a tailnet address (100.64.0.0/10). A prefix test let
# http://100.evil.example through. No user@ part, and the port is digits only.
refuse() { echo "refusing base $BASE (tailnet or loopback only)" >&2; exit 2; }
case "$BASE" in
  https://*) ;;
  http://*)
    HOSTPORT="${BASE#http://}"; HOSTPORT="${HOSTPORT%%/*}"; HOST="${HOSTPORT%%:*}"; PORT="${HOSTPORT#"$HOST"}"
    case "${PORT#:}" in *[!0-9]*) refuse ;; esac
    case "$HOST" in
      *[!A-Za-z0-9.-]*) refuse ;;
      localhost|127.0.0.1|*.ts.net) ;;
      *) printf '%s\n' "$HOST" | grep -Eqx '100\.(6[4-9]|[7-9][0-9]|1[01][0-9]|12[0-7])(\.[0-9]{1,3}){2}' || refuse ;;
    esac ;;
  *) refuse ;;
esac
case "$(uname -s)" in Linux) OS=linux ;; Darwin) OS=macos ;; *) echo "unsupported OS (Windows: use install.ps1)" >&2; exit 1 ;; esac
case "$(uname -m)" in x86_64|amd64) ARCH=x86_64 ;; aarch64|arm64) ARCH=aarch64 ;; *) echo "unsupported CPU $(uname -m)" >&2; exit 1 ;; esac
if [ "$OS" = linux ]; then
  if [ "$DEB" = 1 ]; then EXT=deb; else EXT=AppImage; fi
else EXT=dmg; fi
NAME="__APP__-$OS-$ARCH.$EXT"
TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
echo "downloading $NAME from $BASE"
curl -fsSL "$BASE/download/SHA256SUMS" -o "$TMP/SHA256SUMS"
curl -fSL "$BASE/download/$NAME" -o "$TMP/$NAME"
WANT="$(awk -v n="$NAME" '$2 == n { print $1 }' "$TMP/SHA256SUMS")"
[ -n "$WANT" ] || { echo "no checksum for $NAME in SHA256SUMS: refusing" >&2; exit 1; }
if command -v sha256sum >/dev/null 2>&1; then GOT="$(sha256sum "$TMP/$NAME" | awk '{print $1}')"; else GOT="$(shasum -a 256 "$TMP/$NAME" | awk '{print $1}')"; fi
if [ "$GOT" != "$WANT" ]; then echo "CHECKSUM MISMATCH for $NAME (want $WANT, got $GOT): refusing to install" >&2; exit 1; fi
echo "sha256 ok: $GOT"
case "$EXT" in
  AppImage)
    DEST="${HOME}/.local/bin"; mkdir -p "$DEST" "${HOME}/.local/share/applications"
    install -m 755 "$TMP/$NAME" "$DEST/__APP__"
    printf '[Desktop Entry]\nType=Application\nName=cct dash\nExec=%s/__APP__\nCategories=Development;\nTerminal=false\n' "$DEST" > "${HOME}/.local/share/applications/__APP__.desktop"
    echo "installed $DEST/__APP__ (add $DEST to PATH if it is not there)" ;;
  deb)
    sudo dpkg -i "$TMP/$NAME" || sudo apt-get -f install -y
    echo "installed the .deb" ;;
  dmg)
    MNT="$TMP/mnt"; mkdir -p "$MNT"; hdiutil attach -nobrowse -readonly -mountpoint "$MNT" "$TMP/$NAME" >/dev/null
    mkdir -p "${HOME}/Applications"; rm -rf "${HOME}/Applications/cct dash.app"; cp -R "$MNT"/*.app "${HOME}/Applications/"
    hdiutil detach "$MNT" >/dev/null
    echo "installed into ~/Applications. Unsigned: first launch via right-click > Open." ;;
esac
echo "pair for notifications: open Devices in the dash, make a code, run: __APP__ --pair CODE"
"""

INSTALL_PS1 = r"""# cct dash desktop app installer for Windows (tailnet only). Usage: irm __BASE__/install.ps1 | iex
$ErrorActionPreference = 'Stop'
$base = '__BASE__'
$arch = if ($env:PROCESSOR_ARCHITECTURE -eq 'ARM64') { 'aarch64' } else { 'x86_64' }
$name = "__APP__-windows-$arch.msi"
$tmp = Join-Path $env:TEMP "cct-dash-desktop-$([guid]::NewGuid())"; New-Item -ItemType Directory $tmp | Out-Null
Invoke-WebRequest "$base/download/SHA256SUMS" -OutFile "$tmp\SHA256SUMS"
Invoke-WebRequest "$base/download/$name" -OutFile "$tmp\$name"
$want = (Get-Content "$tmp\SHA256SUMS" | Where-Object { $_ -match "  $([regex]::Escape($name))$" } | ForEach-Object { ($_ -split '\s+')[0] } | Select-Object -First 1)
if (-not $want) { throw "no checksum for $name: refusing" }
$got = (Get-FileHash "$tmp\$name" -Algorithm SHA256).Hash.ToLower()
if ($got -ne $want) { throw "CHECKSUM MISMATCH for $name (want $want, got $got): refusing to install" }
Write-Host "sha256 ok: $got"
Start-Process msiexec.exe -ArgumentList "/i `"$tmp\$name`"" -Wait
Write-Host 'Unsigned build: if SmartScreen warns, choose More info, then Run anyway.'
"""


def script(tpl):
    return tpl.replace("__BASE__", public_base()).replace("__APP__", APP)


def serve(h, path):
    """Answer GET /download[/...], /install.sh, /install.ps1 (the caller already ran the network guard). Always handled: unknown names are a 404."""
    if path in ("/download", "/download/"):
        return h._emit(200, "text/html; charset=utf-8", page_html().encode())
    if path == "/install.sh":
        return h._emit(200, "text/x-shellscript; charset=utf-8", script(INSTALL_SH).encode())
    if path == "/install.ps1":
        return h._emit(200, "text/plain; charset=utf-8", script(INSTALL_PS1).encode())
    name = path[len("/download/"):]
    if name == "SHA256SUMS":
        return h._emit(200, "text/plain; charset=utf-8", sums_text().encode())
    hit = next((f for f in files() if f["name"] == name), None)
    if hit is None:
        return h._emit(404, "text/plain", b"nf")
    p = os.path.join(DIST, hit["name"])
    h.send_response(200)
    h.send_header("Content-Type", "application/octet-stream")
    h.send_header("Content-Length", str(hit["size"]))
    h.send_header("Content-Disposition", f'attachment; filename="{hit["name"]}"')
    h.send_header("Cache-Control", "no-store")
    h.end_headers()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.wfile.write(chunk)
