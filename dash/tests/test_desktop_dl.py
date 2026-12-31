"""Desktop app installers served by the dash (/download/, SHA256SUMS, /install.sh, /install.ps1): the page and the files, checksums that match the bytes,
install.sh verifies and REFUSES a mismatch, nothing is served outside DIST, same network guard as the rest of the dash. Throwaway server on loopback."""
import _bootstrap  # noqa: F401
import _t
import hashlib, http.client, http.server, os, platform, subprocess, sys, tempfile, threading
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["CCT_PUBLIC_HOST"] = "dash-a.example"
import app, desktop_dl

check = _t.checker("gw", width=70, sep="  expected ", want_default=False)
TMP = tempfile.mkdtemp()
DIST = os.path.join(TMP, "dist"); os.makedirs(DIST)
desktop_dl.DIST = DIST
ARCH = "aarch64" if platform.machine() in ("aarch64", "arm64") else "x86_64"
GOOD = os.urandom(300000)
def put(name, data=GOOD):
    with open(os.path.join(DIST, name), "wb") as f: f.write(data)
put(f"cct-dash-desktop-linux-{ARCH}.AppImage"); put(f"cct-dash-desktop-linux-{ARCH}.deb", b"deb"); put("cct-dash-desktop-macos-aarch64.dmg", b"dmg")
put("notes.txt", b"not an installer"); put("cct-dash-desktop-linux-x86_64.zip", b"bad ext")
os.symlink("/etc/passwd", os.path.join(DIST, "cct-dash-desktop-windows-x86_64.msi"))
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
PORT = srv.server_address[1]; HOST = f"127.0.0.1:{PORT}"
def get(path, host=None):
    c = http.client.HTTPConnection("127.0.0.1", PORT, timeout=20)
    c.request("GET", path, headers={"Host": host or HOST}); r = c.getresponse(); b = r.read(); c.close()
    return r.status, b, r
AI = f"cct-dash-desktop-linux-{ARCH}.AppImage"
want = hashlib.sha256(GOOD).hexdigest()

s, b, _ = get("/download/"); page = b.decode()
check("page served", s, 200)
check("page has the AppImage button and its sha256", (f"/download/{AI}" in page, want in page), (True, True))
check("page lists the Mac dmg, no Windows build yet (symlink ignored)", ("macos-aarch64.dmg" in page, "windows-x86_64.msi" in page, "No build yet" in page), (True, False, True))
check("page says what a checksum does not prove", "not a server that hands out something else" in page, True)
check("page states the unsigned warnings", ("Gatekeeper" in page and "SmartScreen" in page and "Run anyway" in page), True)
check("page shows both one-liners", ("curl -fsSL https://dash-a.example/install.sh | sh" in page, "irm https://dash-a.example/install.ps1 | iex" in page), (True, True))
check("/download (no slash) is the page too", get("/download")[0], 200)
s, b, _ = get("/download/SHA256SUMS"); sums = dict(l.split("  ")[::-1] for l in b.decode().splitlines())
check("SHA256SUMS matches the bytes on disk", all(hashlib.sha256(open(os.path.join(DIST, n), "rb").read()).hexdigest() == h for n, h in sums.items()), True)
check("SHA256SUMS lists installers only", sorted(sums), sorted([AI, f"cct-dash-desktop-linux-{ARCH}.deb", "cct-dash-desktop-macos-aarch64.dmg"]))
s, b, r = get(f"/download/{AI}")
check("installer served byte for byte, as a download", (s, b == GOOD, r.getheader("Content-Disposition")), (200, True, f'attachment; filename="{AI}"'))
check("a stray file in DIST is 404", get("/download/notes.txt")[0], 404)
check("a symlink in DIST is 404", get("/download/cct-dash-desktop-windows-x86_64.msi")[0], 404)
check("path traversal is 404", (get("/download/../app.py")[0], get("/download/%2e%2e/app.py")[0], get("/download/..%2fapp.py")[0]), (404, 404, 404))
check("install.sh and install.ps1 are served", (get("/install.sh")[0], get("/install.ps1")[0]), (200, 200))
check("same guard as the dash: a foreign Host is refused on every route", [get(p, host="evil.example")[0] for p in ("/download/", "/download/SHA256SUMS", f"/download/{AI}", "/install.sh", "/install.ps1")], [403] * 5)
desktop_dl.DIST = os.path.join(TMP, "nodir")
check("no DIST at all: page still served, sums empty", (get("/download/")[0], get("/download/SHA256SUMS")[1]), (200, b""))
desktop_dl.DIST = DIST

# ---- install.sh end to end against this server -------------------------------------------------------------------------------
def run_sh(*args, home):
    sh = get("/install.sh")[1].decode()
    return subprocess.run(["sh", "-s", "--", *args], input=sh, text=True, capture_output=True, timeout=60, env={**os.environ, "HOME": home})
BASE = f"http://127.0.0.1:{PORT}"
if platform.system() == "Linux":
    h1 = tempfile.mkdtemp(); p = run_sh("--base", BASE, home=h1); exe = os.path.join(h1, ".local/bin/cct-dash-desktop")
    check("install.sh installs a verified AppImage into ~/.local/bin", (p.returncode, os.path.isfile(exe) and os.access(exe, os.X_OK), open(exe, "rb").read() == GOOD, "sha256 ok" in p.stdout), (0, True, True, True))
    check("install.sh wrote a user .desktop entry", os.path.isfile(os.path.join(h1, ".local/share/applications/cct-dash-desktop.desktop")), True)
    real = desktop_dl.sums_text
    desktop_dl.sums_text = lambda: real().replace(want, "0" * 64)
    h2 = tempfile.mkdtemp(); p = run_sh("--base", BASE, home=h2)
    check("install.sh REFUSES a checksum mismatch and installs nothing", (p.returncode, "MISMATCH" in p.stderr, os.path.exists(os.path.join(h2, ".local/bin/cct-dash-desktop"))), (1, True, False))
    desktop_dl.sums_text = lambda: ""
    p = run_sh("--base", BASE, home=h2)
    check("install.sh refuses when SHA256SUMS has no row for the file", (p.returncode, "no checksum" in p.stderr), (1, True))
    desktop_dl.sums_text = real
    p = run_sh("--base", "http://evil.example", home=h2)
    check("install.sh refuses a base outside the tailnet", (p.returncode, "refusing base" in p.stderr), (2, True))
    # plain http is for an exact host only; a curl that reaches nothing stands in, so no test goes on the network
    bin_dir = tempfile.mkdtemp(); called = os.path.join(bin_dir, "called")
    with open(os.path.join(bin_dir, "curl"), "w") as f: f.write(f'#!/bin/sh\necho x >> "{called}"\nexit 7\n')
    os.chmod(os.path.join(bin_dir, "curl"), 0o755)
    old_path = os.environ["PATH"]; os.environ["PATH"] = bin_dir + os.pathsep + old_path
    bad = ["http://100.evil.example", "http://x.ts.net.evil.example", "http://127.0.0.1.evil.example", "http://localhost.evil.example",
           "http://127.0.0.1:80@evil.example", "http://evil.example?a.ts.net", "http://100.64.0.1.evil.example", "http://100.1.2.3", "ftp://x.ts.net"]
    got = [(b, run_sh("--base", b, home=h2).returncode) for b in bad]
    check("install.sh refuses hosts that only look like the tailnet", (got, os.path.exists(called)), ([(b, 2) for b in bad], False))
    good = ["http://a.ts.net", "http://box.tail1234.ts.net:8765/", "http://100.64.0.1:8765", "http://100.127.9.9", "http://localhost:1", "https://dash-a.example"]
    check("install.sh still takes the tailnet and loopback", [(b, "refusing base" in run_sh("--base", b, home=h2).stderr) for b in good], [(b, False) for b in good])
    os.environ["PATH"] = old_path
    p = run_sh("--nope", home=h2)
    check("install.sh refuses an unknown option", p.returncode, 2)
# ---- the app's crates: zbus before these versions lets any D-Bus peer cut it off the bus (RUSTSEC-2026-0724) -------------------
import re
LOCK = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "desktop/src-tauri/Cargo.lock")).read()
zbus = [tuple(map(int, v.split("."))) for v in re.findall(r'name = "zbus"\nversion = "([0-9.]+)"', LOCK)]
check("every locked zbus carries the fix (5.19.1 up to 6, or 6.9.0 and later)", (bool(zbus), [v for v in zbus if not ((5, 19, 1) <= v < (6, 0, 0) or v >= (6, 9, 0))]), (True, []))
srv.shutdown()
check.finish()
