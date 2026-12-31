#!/usr/bin/env python3
"""The visual baseline harness (tests/visual_baseline.py) end to end on a THROWAWAY baseline folder: write a baseline, compare it (identical), change one pixel of one
baseline picture and see the run fail with the expected/actual/diff images in the report folder, then a missing baseline, a one-sided update and the worker fan-out.
Proves the gate-facing behaviour (exit codes, the FAIL lines, the folder named in the last line) without touching dash/tests/visual/baseline. Skips without playwright."""
import _bootstrap  # noqa: F401  (isolate the host profile/DB; browsers run on host-b only)
import os, subprocess, sys, tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
try:
    import playwright  # noqa: F401
except ImportError:
    print("skip: playwright not installed")
    sys.exit(0)
import _visual as V

bad = 0


def check(label, ok, extra=""):
    global bad
    bad += not ok
    print(("ok   " if ok else "FAIL ") + label, "" if ok else repr(extra)[-600:])


def harness(base, out, *args):
    env = dict(os.environ, CCT_VISUAL_BASE=base, CCT_VISUAL_OUT=out)
    p = subprocess.run([sys.executable, os.path.join(HERE, "visual_baseline.py"), *args], capture_output=True, text=True, env=env, timeout=600, check=False)
    return p.returncode, p.stdout + p.stderr


with tempfile.TemporaryDirectory() as tmp:
    base, out = os.path.join(tmp, "baseline"), os.path.join(tmp, "out")
    shot = os.path.join(base, "desktop-dark", "toasts.png")

    # a fan-out update (4 worker processes, each with its own fixture dash): every variant of one scenario
    rc, log = harness(base, out, "--update", "--jobs", "4", "--only", "toasts")
    shots = V.load_manifest(os.path.join(base, "MANIFEST.json")).get("shots", {})
    check("update with --jobs 4 writes one shot per variant and a manifest", rc == 0 and sorted(shots) == ["desktop-dark/toasts", "desktop-light/toasts", "phone-dark/toasts", "phone-light/toasts"], (rc, log))
    check("the dash is dark-only: the light copy of an identical shot is stored once", os.path.exists(shot) and not os.path.exists(os.path.join(base, "desktop-light", "toasts.png")) and "visual: baseline written" in log, log)
    env = V.load_manifest(os.path.join(base, "MANIFEST.json")).get("env", {})
    check("the manifest names the Chromium version and the emoji font", bool(env.get("chromium")) and "emoji_font" in env.get("host", {}), env)

    # compare, one variant in this process (no fan-out): identical
    rc, log = harness(base, out, "--only", "toasts", "--variants", "desktop-dark")
    check("a second run of the same scenario is identical (exit 0)", rc == 0 and "visual: ok, 1 shots identical" in log, (rc, log))

    # one pixel of the baseline picture changes: the run fails and says where
    with open(shot, "rb") as f:
        png = f.read()
    w, h, rows = V.decode(png)
    rows[40][30 * 3] = (rows[40][30 * 3] + 40) % 256
    with open(shot, "wb") as f:
        f.write(V.encode(w, h, rows))
    rc, log = harness(base, out, "--only", "toasts", "--variants", "desktop-dark")
    made = sorted(os.listdir(os.path.join(out, "desktop-dark"))) if os.path.isdir(os.path.join(out, "desktop-dark")) else []
    check("one changed pixel fails the run (exit 1) and names the shot and the pixel count", rc == 1 and "FAIL DIFF desktop-dark/toasts: 1 px differ, inside x 30-30 y 40-40" in log, (rc, log))
    check("the last line points at the folder with expected, actual and diff images", f"images in {out}" in log and made == ["toasts.actual.png", "toasts.diff.png", "toasts.expected.png"], (made, log))

    # a missing baseline file (a new scenario) is a failure, not a silent pass
    os.unlink(shot)
    rc, log = harness(base, out, "--only", "toasts", "--variants", "desktop-dark")
    check("a missing baseline fails and says --update is for an intended new view", rc == 1 and "MISSING desktop-dark/toasts" in log and "--update" in log, (rc, log))

    # a partial update keeps the other scenarios in the manifest
    rc, log = harness(base, out, "--update", "--only", "tab-saved", "--variants", "desktop-dark")
    shots = V.load_manifest(os.path.join(base, "MANIFEST.json")).get("shots", {})
    check("a partial update merges into the manifest instead of replacing it", rc == 0 and "desktop-dark/tab-saved" in shots and "phone-light/toasts" in shots, (rc, sorted(shots)))

sys.exit(1 if bad else 0)
