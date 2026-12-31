#!/usr/bin/env python3
"""PANE-DISPLAY e2e: a REAL claude spawned by cct pastes a screenshot with the paste key.

usage: _scripts/real_engine_paste.py [--keep]    (needs Xvfb, a real xclip, a logged-in claude)
       CCT_PASTE_XCLIP_DIR=<dir holding the real xclip>   when it is not on PATH next to the shim

WHY A SCRIPT AND NOT A TEST: it needs the real claude binary, Xvfb and a real xclip, none of which
the gate host promises, and `_scripts/` is linted but outside the coverage source list (the same
reason `real_engine_revive.py` lives here). A dummy engine cannot settle it: claude only reads the
clipboard when it has a display in ITS environment, and only the real binary says so.

WHAT IT DOES: starts Xvfb (a stand-in desktop) with a PNG on its clipboard, spawns a real claude
through `cct` in a sandbox store with CCT_PANE_DISPLAY=<that display>, checks the pane's session
environment has DISPLAY and NO XAUTHORITY, presses the paste key and expects `[Image #N]` in the
prompt. It sends no message itself (a spawn's own kickoff prompt may spend one turn).
Exit 0 = pasted, 77 = a tool is missing (skipped). It never touches the real cct store or
the desktop clipboard.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import zlib

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from cct import clip  # noqa: E402

SKIP = 77
IMAGE = re.compile(r"\[Image #\d+\]")


def _png(path: str) -> None:
    """A 32x32 red PNG."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
        )

    raw = b"".join(b"\x00" + b"\xff\x00\x00" * 32 for _ in range(32))
    with open(path, "wb") as fh:
        fh.write(
            b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", 32, 32, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw))
            + chunk(b"IEND", b"")
        )


def _real_xclip() -> str | None:
    """The real xclip: CCT_PASTE_XCLIP_DIR, else the first one on PATH that is not cct's shim."""
    shim = clip.shim_dir()
    on_path = os.environ.get("PATH", "").split(os.pathsep)
    dirs = [os.environ.get("CCT_PASTE_XCLIP_DIR", ""), *on_path]
    for d in dirs:
        p = os.path.join(d, "xclip")
        if d and d != shim and os.access(p, os.X_OK):
            return p
    return None


def _tmux(sock: str, *argv: str) -> str:
    r = subprocess.run(["tmux", "-L", sock, *argv], capture_output=True, text=True, check=False)
    return r.stdout


def _paste(sock: str, name: str) -> str:
    """Press the paste key until `[Image #N]` shows (20 s); return the last screen.

    A real home can open on a notice ("... esc to cancel"), sometimes seconds after boot: it is
    closed the way a human would, and the key is pressed only on a screen without one.
    """
    pane = ""
    for tick in range(40):
        time.sleep(0.5)
        pane = _tmux(sock, "capture-pane", "-p", "-t", f"={name}:")
        if IMAGE.search(pane):
            break
        if "esc to cancel" in pane.lower():
            _tmux(sock, "send-keys", "-t", f"={name}:", "Escape")
        elif tick % 8 == 4:
            _tmux(sock, "send-keys", "-t", f"={name}:", "C-v")
    return pane


def main() -> int:
    """Run the probe; print the verdict."""
    ap = argparse.ArgumentParser()
    ap.add_argument("--keep", action="store_true", help="leave the sandbox in place")
    args = ap.parse_args()
    xvfb, xclip, claude = shutil.which("Xvfb"), _real_xclip(), shutil.which("claude")
    if not (xvfb and xclip and claude):
        print(f"SKIP: need Xvfb ({xvfb}), a real xclip ({xclip}) and claude ({claude})")
        return SKIP
    base = tempfile.mkdtemp(prefix="paste-probe-")
    root = os.path.join(base, "agent")
    cwd = os.path.join(root, "cct", "paste-probe")
    os.makedirs(cwd)
    png = os.path.join(base, "shot.png")
    _png(png)
    num = 90 + os.getpid() % 100
    disp = f":{num}"
    sock = f"paste-probe-{os.getpid()}"
    name = f"paste-probe-{os.getpid()}"
    env = {
        **os.environ,
        "CCT_ROOT": root,
        "CCT_DIR": os.path.join(base, "cct"),
        "CCT_TMUX_SOCKET": sock,
        "CCT_PANE_DISPLAY": disp,  # a host's own desktop (host-b has one) must not win here
        "PATH": os.pathsep.join([os.path.dirname(xclip), os.environ.get("PATH", os.defpath)]),
    }
    x = subprocess.Popen(
        [xvfb, disp, "-screen", "0", "640x480x24", "-ac"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    ok = False
    try:
        for _ in range(30):
            if os.path.exists(f"/tmp/.X11-unix/X{num}"):  # noqa: S108 -- X's own socket dir
                break
            time.sleep(0.5)
        subprocess.run(
            [xclip, "-display", disp, "-selection", "clipboard", "-t", "image/png", "-i", png],
            check=True,
            timeout=15,
        )
        subprocess.run([os.path.join(ROOT, "bin", "cct"), "db", "migrate"], env=env, check=True)
        r = subprocess.run(
            [os.path.join(ROOT, "bin", "cct"), name, "--new", "--cwd", cwd, "--detach"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        print(f"spawn rc={r.returncode} {r.stderr.strip()[-200:]}")
        session = {
            k: v
            for ln in _tmux(sock, "show-environment", "-t", f"={name}").splitlines()
            if "=" in ln
            for k, v in [ln.split("=", 1)]
        }
        print(f"pane DISPLAY={session.get('DISPLAY')} XAUTHORITY={session.get('XAUTHORITY')}")
        pane = _paste(sock, name)
        ok = (
            session.get("DISPLAY") == disp
            and "XAUTHORITY" not in session
            and bool(IMAGE.search(pane))
        )
        print(
            "\n  " + ("PASS" if ok else "FAIL") + "  DISPLAY, no cookie, [Image #N] in the prompt"
        )
        if not ok:
            print(pane)
    finally:
        subprocess.run(["tmux", "-L", sock, "kill-server"], check=False)
        x.terminate()
        subprocess.run(["pkill", "-f", f"xclip -display {disp}"], check=False)
        if args.keep:
            print(f"sandbox kept at {base}")
        else:
            shutil.rmtree(base, ignore_errors=True)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
