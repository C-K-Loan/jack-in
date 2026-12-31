#!/usr/bin/env python3
"""Browsers run on host-b only, and that is enforced, not left to care: importing playwright from a dash test is refused on host-a (exit 2, a clear message) because every browser test imports _bootstrap or _pageerr,
which install the guard BEFORE playwright is imported. No browser is launched here."""
import _bootstrap  # noqa: F401
import _nobrowser
import glob, os, re, subprocess, sys
HERE = os.path.dirname(os.path.abspath(__file__))
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:100} -> {got!r}"[:230] + ("" if ok else f"   expected {want!r}"))
def run(code, **env):
    e = {k: v for k, v in os.environ.items() if k not in ("CCT_BLOCK_BROWSER", "CCT_DASH_ALLOW_NO_BROWSER")}; e.update(env)
    return subprocess.run([sys.executable, "-c", code], cwd=HERE, env=e, capture_output=True, text=True, timeout=60)
for first in ("import _pageerr", "import _bootstrap"):
    r = run(f"{first}\nfrom playwright.sync_api import sync_playwright\nprint('LAUNCHABLE')", CCT_BLOCK_BROWSER="1")
    check(f"blocked host, `{first}` then playwright: exit 2, the 'host-b only' message, nothing importable", (r.returncode, "browsers run on host-b only" in r.stderr, "LAUNCHABLE" in r.stdout), (2, True, False))
r = run("import _pageerr\nfrom playwright.sync_api import sync_playwright\nprint('LAUNCHABLE')", CCT_BLOCK_BROWSER="1", CCT_DASH_ALLOW_NO_BROWSER="1")
check("opted in: the same block is an ImportError (the test's skip path), still nothing importable", (r.returncode, f"ModuleNotFoundError: {_nobrowser.MESSAGE}" in r.stderr, "LAUNCHABLE" in r.stdout), (1, True, False))
# every test that touches playwright imports the guard (through _bootstrap or _pageerr) BEFORE the first playwright line
unguarded = []
for f in sorted(glob.glob(os.path.join(HERE, "test_*.py"))):
    src = open(f).read().splitlines()
    pw = next((i for i, l in enumerate(src) if re.match(r"\s*(from playwright|import playwright)", l)), None)
    if pw is None: continue
    g = next((i for i, l in enumerate(src) if re.match(r"\s*(import _bootstrap|from _pageerr|import _pageerr|from _bootstrap)", l)), None)
    if g is None or g > pw: unguarded.append(os.path.basename(f))
check("every dash test that imports playwright imports the guard first (a new test cannot bypass it)", unguarded, [])
if _nobrowser.blocked():
    r = run("import _pageerr\nimport playwright")
    check("on this host (host-a) the guard is on without any env var", (r.returncode, "host-b only" in r.stderr), (2, True))
else:
    r = run("import _pageerr\ntry:\n    import playwright\nexcept ImportError:\n    pass\nprint('IMPORTED')")
    check("on host-b (or any other host) the guard stays out of the way", (r.returncode, "IMPORTED" in r.stdout), (0, True))
sys.exit(1 if bad else 0)
