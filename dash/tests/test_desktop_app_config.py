"""Desktop app guard rails (rule #1: one UI, one code base): the shell loads the LIVE dash, never a bundled front end. Reads the Tauri config and sources only."""
import _bootstrap  # noqa: F401  (sandbox paths and HOME)
import _t
import json, os, re, subprocess, tempfile
ROOT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "desktop", "src-tauri")
check = _t.checker("gw", width=70, sep="  expected ", want_default=False)
conf = json.load(open(os.path.join(ROOT, "tauri.conf.json")))
fd = conf.get("build", {}).get("frontendDist")
check("frontendDist is a URL, never a bundled directory", bool(re.fullmatch(r"https?://[^/\s]+", str(fd))), True)
check("the public app opens the dash on this machine", fd, "http://127.0.0.1:8765")
check("no devUrl / beforeBuildCommand that would build a front end", [k for k in ("devUrl", "beforeBuildCommand", "beforeDevCommand") if k in conf.get("build", {})], [])
check("no window is declared in the config (the app creates it for the allowlisted origin)", conf["app"]["windows"], [])
check("no remote capability files (the page gets no Tauri API)", os.path.exists(os.path.join(ROOT, "capabilities")), False)
src = "".join(open(os.path.join(ROOT, "src", f)).read() for f in os.listdir(os.path.join(ROOT, "src")))
check("main.rs loads an External url and locks navigation", ("WebviewUrl::External" in src, "on_navigation" in src, "WebviewUrl::App" in src), (True, True, False))
check("no bundled copy of the dash UI under dash/desktop", [f for _, _, fs in os.walk(os.path.dirname(ROOT)) for f in fs if f in ("index.html",)], [])
check("the shell sets a new-window handler (target=_blank links open in the OS browser)", ("on_new_window" in src, "NewWindowResponse::Deny" in src, "tauri_plugin_opener::init" in src), (True, True, True))
check("the public default in the code is the one in the Tauri config", re.findall(r'_ => "(http[^"]*)"', src), [fd])

# build-dist.sh with a fake cargo: what a build gets from this machine
SCRIPT = os.path.join(os.path.dirname(ROOT), "build-dist.sh")
OWN = {"CCT_DESKTOP_URL": "https://dash.corp.example", "CCT_DESKTOP_TRUSTED_SUFFIXES": "corp.example,lan", "CCT_DESKTOP_ID": "example.cct.dash-desktop"}
FAKE = """#!/bin/sh
{ echo "ARGS $*"; env | grep -E '^(CCT_DESKTOP_|TAURI_CONFIG|CARGO_TARGET_DIR)' | sort; } >> "$HOME/calls"
[ "${FAKE_FAIL:-}" != "$1" ]
"""
def build(*args, env=None, conf=None):
    """(exit code, what cargo was called with, stderr) of one run in a throwaway home."""
    with tempfile.TemporaryDirectory() as home:
        os.makedirs(os.path.join(home, "bin")); os.makedirs(os.path.join(home, ".config", "cct-dash-desktop"))
        for n in ("cargo", "cargo-tauri"):
            with open(os.path.join(home, "bin", n), "w") as f: f.write(FAKE)
            os.chmod(os.path.join(home, "bin", n), 0o755)
        if conf is not None:
            with open(os.path.join(home, ".config", "cct-dash-desktop", "build.env"), "w") as f: f.write(conf)
        r = subprocess.run(["sh", SCRIPT, *args], env={"HOME": home, "PATH": f"{home}/bin:/usr/bin:/bin", **(env or {})}, capture_output=True, text=True, timeout=60, check=False)
        calls = os.path.join(home, "calls")
        return r.returncode, open(calls).read().replace(home, "~") if os.path.exists(calls) else "", r.stderr
FILE = "".join(f"{k}={v}\n" for k, v in OWN.items())
rc, calls, _ = build("--public", env={**OWN, "TAURI_CONFIG": "{}"}, conf=FILE)
check("--public builds", (rc, "ARGS tauri build" in calls), (0, True))
check("--public passes on nothing of this machine's settings", [w for w in ("CCT_DESKTOP_", "TAURI_CONFIG", "--config", "corp.example", "example.cct") if w in calls], [])
for how, kw in (("the environment", {"env": OWN}), ("build.env", {"conf": FILE.replace("\n", "\r\n")})):
    rc, calls, _ = build("--lab", **kw)
    check(f"--lab builds with the values from {how}", (rc, [f"{k}={v}" in calls.splitlines() for k, v in OWN.items() if k != "CCT_DESKTOP_ID"]), (0, [True, True]))
    got = json.loads(re.search(r"--config (.*)", calls).group(1))
    check(f"--lab gives Tauri the id and the url from {how}", got, {"identifier": OWN["CCT_DESKTOP_ID"], "build": {"frontendDist": OWN["CCT_DESKTOP_URL"]}})
    check("the two kinds never share a target folder", "CARGO_TARGET_DIR=~/.cache/cct-dash-desktop-target/lab" in calls, True)
for args in ((), ("/tmp/dist",), ("--other",)):
    rc, calls, err = build(*args, env=OWN)
    check(f"no kind given {args}: usage, no build", (rc, calls, "--public|--lab" in err), (2, "", True))
BAD = [(k, "") for k in OWN] + [("CCT_DESKTOP_URL", v) for v in ("dash.corp.example", "https://", 'https://a"b', "file:///x")]
BAD += [("CCT_DESKTOP_TRUSTED_SUFFIXES", v) for v in ("*", "*.lan", ".lan", "lan.", "a..b", "a,,b", ",", "a b")] + [("CCT_DESKTOP_ID", 'a"b')]
for k, v in BAD:
    rc, calls, err = build("--lab", env={**OWN, k: v})
    check(f"--lab refuses {k}={v!r}", (rc, calls, k in err), (2, "", True))
rc, calls, _ = build("--lab", env={**OWN, "FAKE_FAIL": "test"})
check("a build whose own tests fail makes no installer", (rc != 0, "ARGS test" in calls, "ARGS tauri" in calls), (True, True, False))
check.finish()
