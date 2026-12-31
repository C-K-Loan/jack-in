#!/usr/bin/env python3
# optimize: timeout=2400
"""Hermeticity audit (tests): which dash test files touch the REAL machine while they run.

A dash test gets a sandbox for five stores from tests/_bootstrap.py, but HOME stays the real one and
dash/app.py derives about forty paths from it (`~/.cct/hosts`, `~/.claude/tmux-sessions`,
`~/.claude/agent-status`, `~/Agent/*/cct-agents.json`, ...). A test that forgets to point one of
them somewhere else reads this machine's live state, so it is green on one host and red on another
(test_send_hostdown read the real `~/.cct/hosts`, found `gpu-host`, and ran a real ssh probe: PR #814).
Nothing measures this today; each case is found when a gate goes red on a new host.

How: every selected test file runs once, alone, as `python3 tests/<file>` exactly like the gate, with
a Python audit hook (PEP 578, injected through a throwaway `sitecustomize.py` on PYTHONPATH) that
records, in the test process and in every Python child that keeps PYTHONPATH:

  write    files under the real HOME opened for WRITING, renamed over, removed or created. This is
           the serious one: a test changing live state (the first run found 162 test rows in the live
           `~/.cct/dash-failed-sends.jsonl`, rewritten by every gate next to the running dashboard)
  home     files and directories read or listed under the real HOME, outside this checkout and
           outside the interpreter's own libraries and caches. Every file that imports dash/app.py
           shows two (`~` and `~/.claude-*`: the account glob at import); more than that is a real read
  net      connects to anything that is not loopback, and unix sockets under the real HOME (the live
           cct daemon socket)
  exec     real machine tools started: ssh, scp, rsync, cct, tmux, tailscale, systemctl, gh, git,
           claude, codex (a fake first on PATH that lives in a temp dir is not reported)

The hook only observes: it never blocks, so a test behaves exactly as in the gate. What it cannot
see: a missing file (no open happens), children started with a scrubbed environment, and anything the
browser itself does. It starts no agent and calls no model. Read-only for the live state it detects.

Default set: the dash test files that never mention Playwright (about 100 files, 5 to 8 min, serial).
`--browser` adds the browser files (needs Playwright, about 20 min more). `--files a,b` picks files.

Exit 0 when the audit ran; `--strict` exits 1 when any file went beyond the import-time read. A file whose
own exit code is not 0 is listed (it may be red only because of the load): it never fails the audit.

    nice python3 bench/optimize/tests/audit_hermetic.py [--browser] [--files test_a.py,test_b.py] [--strict] [--json out.json]
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(os.path.dirname(HERE)))
DASH = os.path.join(REPO, "dash")
FILE_TIMEOUT = 300.0
TOOLS = ("ssh", "scp", "rsync", "cct", "tmux", "tailscale", "systemctl", "gh", "git", "claude", "codex")

HOOK = r'''
import os, sys
_log = os.environ.get("CCT_HERMETIC_LOG")
_home = os.environ.get("CCT_HERMETIC_HOME", "")
if _log and _home:
    _fd = os.open(_log, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    _tools = set(os.environ.get("CCT_HERMETIC_TOOLS", "").split(","))

    def _put(kind, text):
        os.write(_fd, (kind + "\t" + text.replace("\n", " ")[:400] + "\n").encode("utf-8", "replace"))

    def _path(p):
        if isinstance(p, bytes):
            p = os.fsdecode(p)
        if not isinstance(p, str):
            return ""
        p = os.path.abspath(p)
        return p if p == _home or p.startswith(_home + "/") else ""

    def _hook(event, args):
        try:
            if event == "open":
                p = _path(args[0]) if args else ""
                if p:
                    mode, flags = (args[1] if len(args) > 1 else None), (args[2] if len(args) > 2 else 0)
                    wr = any(c in mode for c in "wax+") if isinstance(mode, str) else bool(isinstance(flags, int) and flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC))
                    _put("write" if wr else "home", p)
            elif event in ("os.listdir", "os.scandir", "glob.glob"):
                p = _path(args[0]) if args else ""
                if p:
                    _put("home", p)
            elif event in ("os.rename", "os.remove", "os.mkdir", "os.rmdir", "os.truncate", "os.chmod", "shutil.rmtree"):
                for a in args[:2]:
                    p = _path(a)
                    if p:
                        _put("write", p)
            elif event == "socket.connect":
                addr = args[1]
                if isinstance(addr, (str, bytes)):
                    p = _path(addr)
                    if p:
                        _put("net", "unix:" + p)
                elif isinstance(addr, tuple) and addr:
                    host = str(addr[0])
                    if not (host.startswith("127.") or host in ("::1", "localhost", "")):
                        _put("net", host + ":" + str(addr[1] if len(addr) > 1 else ""))
            elif event == "subprocess.Popen":
                exe, argv = args[0], args[1]
                first = str(exe or (argv[0] if argv else ""))
                if os.path.basename(first) in _tools:
                    import shutil
                    real = shutil.which(first) or first
                    _put("exec", real + "\t" + " ".join(str(a) for a in (argv or []))[:200])
        except Exception:
            pass

    sys.addaudithook(_hook)
'''


def pick(files: list[str], browser: bool) -> list[str]:
    """Test file names (relative to dash/tests): the given ones, or all, without the browser files unless asked."""
    tests = os.path.join(DASH, "tests")
    names = files or sorted(f for f in os.listdir(tests) if f.startswith("test_") and f.endswith(".py"))
    out = []
    for n in names:
        n = os.path.basename(n)
        with open(os.path.join(tests, n), encoding="utf-8", errors="replace") as fh:
            uses_browser = "playwright" in fh.read()
        if files or browser or not uses_browser:
            out.append(n)
    return out


def ignorable(path: str, home: str, extra: tuple[str, ...]) -> bool:
    """Opens that say nothing about the test: this checkout, the interpreter and its caches."""
    if path == home:
        return False
    rel = path[len(home) + 1 :]
    if any(path == e or path.startswith(e + "/") for e in extra):
        return True
    if "/site-packages/" in path or "/__pycache__/" in path or "/dist-packages/" in path:
        return True
    return rel.split("/", 1)[0] in (".cache", ".pyenv", ".venvs", ".local", ".fonts", ".fontconfig", ".mozilla", ".pki", ".npm", ".nvm")


def classify(lines: list[str], home: str, extra: tuple[str, ...], tmp: str) -> dict[str, list[str]]:
    got: dict[str, set[str]] = {"write": set(), "home": set(), "net": set(), "exec": set()}
    for line in lines:
        kind, _, rest = line.rstrip("\n").partition("\t")
        if kind in ("home", "write") and not ignorable(rest, home, extra):
            got[kind].add("~" + rest[len(home) :])
        elif kind == "net":
            got["net"].add(rest.replace(home, "~"))
        elif kind == "exec":
            real = rest.split("\t", 1)[0]
            if not real.startswith((tmp, tempfile.gettempdir() + "/")):  # a fake tool in a temp dir is the test doing it right
                got["exec"].add(rest.replace("\t", "  <-  ")[:160])
    return {k: sorted(v) for k, v in got.items()}


def run_file(name: str, hookdir: str, tmp: str, home: str) -> tuple[int | None, float, list[str]]:
    log = os.path.join(tmp, name + ".audit")
    env = dict(os.environ)
    env.update(
        PYTHONPATH=hookdir + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""),
        CCT_HERMETIC_LOG=log,
        CCT_HERMETIC_HOME=home,
        CCT_HERMETIC_TOOLS=",".join(TOOLS),
        TMPDIR=tmp,
        PYTHONDONTWRITEBYTECODE="1",
    )
    t0 = time.monotonic()
    p = subprocess.Popen([sys.executable, f"tests/{name}"], cwd=DASH, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        rc: int | None = p.wait(timeout=FILE_TIMEOUT)
    except subprocess.TimeoutExpired:
        rc = None
    finally:
        try:
            os.killpg(p.pid, signal.SIGKILL)  # servers the file left behind: its own group only
        except (ProcessLookupError, PermissionError):
            pass
        p.wait()
    try:
        with open(log, encoding="utf-8", errors="replace") as fh:
            lines = fh.readlines()
    except OSError:
        lines = []
    return rc, time.monotonic() - t0, lines


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--browser", action="store_true", help="also audit the files that use Playwright")
    ap.add_argument("--files", default="", help="comma list of test files instead of the default set")
    ap.add_argument("--strict", action="store_true", help="exit 1 when any file touched the real machine")
    ap.add_argument("--json", help="write the full result to this file")
    a = ap.parse_args(argv)
    home = os.path.realpath(os.path.expanduser("~"))
    names = pick([f for f in a.files.split(",") if f], a.browser)
    extra = tuple(dict.fromkeys(os.path.realpath(p) for p in (REPO, sys.prefix, sys.base_prefix, os.path.dirname(os.path.realpath(sys.executable)))))
    tmp = tempfile.mkdtemp(prefix="cct-hermetic-")
    hookdir = os.path.join(tmp, "hook")
    os.makedirs(hookdir)
    with open(os.path.join(hookdir, "sitecustomize.py"), "w", encoding="utf-8") as fh:
        fh.write(HOOK)
    results, dirty, red = {}, 0, []
    t0 = time.monotonic()
    try:
        for n in names:
            rc, secs, lines = run_file(n, hookdir, tmp, home)
            got = classify(lines, home, extra, tmp)
            touched = any(got.values())
            dirty += touched
            if rc != 0:
                red.append(n)
            results[n] = {"rc": rc, "seconds": round(secs, 1), **got}
            if touched or rc != 0:
                print(f"{'TOUCH' if touched else 'clean'} {n}  rc={rc}  write={len(got['write'])} home={len(got['home'])} net={len(got['net'])} exec={len(got['exec'])}", flush=True)
                for kind in ("write", "home", "net", "exec"):
                    for item in got[kind][:6]:
                        print(f"      {kind:4} {item}")
                    if len(got[kind]) > 6:
                        print(f"      {kind:4} ... and {len(got[kind]) - 6} more")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    by_path: dict[str, set[str]] = {}
    for n, r in results.items():
        for p in r["home"] + r["write"]:
            by_path.setdefault("/".join(p.split("/")[:3]), set()).add(n)
    print("real-home paths, by how many test files touch them:")
    for k, v in sorted(by_path.items(), key=lambda kv: -len(kv[1]))[:15]:
        print(f"  {len(v):4}  {k}")
    writers = sorted(n for n, r in results.items() if r["write"])
    beyond = sum(1 for r in results.values() if r["write"] or len(r["home"]) > 2 or r["net"] or r["exec"])
    tools = sum(1 for r in results.values() if r["exec"])
    if red:
        print(f"note: {len(red)} file(s) did not exit 0 under the audit (check them alone before blaming the audit): {' '.join(red)}")
    out = a.json or (os.path.join(os.environ["CCT_OPTIMIZE_OUT"], "audit_hermetic.json") if os.environ.get("CCT_OPTIMIZE_OUT") else "")
    if out:
        with open(out, "w", encoding="utf-8") as fh:
            json.dump({"ts": int(time.time()), "load1": os.getloadavg()[0], "files": results}, fh, indent=1)
            fh.write("\n")
    if writers:
        print(f"WRITES to the real HOME from {len(writers)} file(s): {' '.join(writers)}")
    print(f"hermetic audit: {len(names)} dash test files: {len(writers)} WRITE real-home state, {tools} start real tools, {beyond} go beyond the import-time read, {dirty} touch the real HOME at all ({time.monotonic() - t0:.0f} s)")
    return 1 if (writers or beyond) and a.strict else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
