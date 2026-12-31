"""The rig's opencode harness: a REAL opencode TUI in a private tmux server, API on loopback.

`opencode --port N --hostname 127.0.0.1` with a random per-run password in a 0600 file, a config
that points its model at the loopback fake and asks permission for bash. The TUI's first submit
is slow (27 to 90 s measured under load: opencode's own start-up), so `start` warms it with one
throwaway message before any case runs. Needs `tmux` and the pinned opencode (or one on PATH).
"""

from __future__ import annotations

import glob
import json
import os
import secrets
import shutil
import socket
import subprocess
import time

from cct.channels import ChannelError, Endpoint
from cct.channels.opencode import OpencodeChannel


def binary() -> str:
    pattern = "~/.local/lib/cct-engines/opencode-*/node_modules/.bin/opencode"
    pinned = sorted(glob.glob(os.path.expanduser(pattern)))
    return pinned[-1] if pinned else (shutil.which("opencode") or "")


def available() -> bool:
    return bool(binary()) and bool(shutil.which("tmux"))


class OpencodeHarness:
    engine = "opencode"
    channel = "opencode-tui"
    factory = OpencodeChannel
    patience = 4.0  # a real TUI under host load answers in seconds, not milliseconds

    def __init__(self) -> None:
        self.tmux = f"rig-oc-{os.getpid()}"

    def start(self, fake_url: str, workdir: str) -> OpencodeChannel:
        home = os.path.join(workdir, "home")
        ws = os.path.join(workdir, "ws")
        os.makedirs(os.path.join(home, ".config", "opencode"))
        os.makedirs(ws)
        cfg = {
            "autoupdate": False,
            "share": "disabled",
            "model": "fake/fake-model",
            "permission": {"bash": "ask", "edit": "ask"},
            "provider": {
                "fake": {
                    "npm": "@ai-sdk/openai-compatible",
                    "name": "Fake",
                    "options": {"baseURL": f"{fake_url}/v1", "apiKey": "x"},
                    "models": {
                        "fake-model": {
                            "name": "Fake Model",
                            "limit": {"context": 128000, "output": 4096},
                        }
                    },
                }
            },
        }
        with open(os.path.join(home, ".config", "opencode", "opencode.json"), "w") as fh:
            json.dump(cfg, fh)
        for cmd in (
            ["git", "init", "-q"],
            [
                "git",
                "-c",
                "user.email=a@b",
                "-c",
                "user.name=x",
                "commit",
                "-q",
                "--allow-empty",
                "-m",
                "i",
            ],
        ):
            subprocess.run(cmd, cwd=ws, check=True, capture_output=True)
        self.secret = os.path.join(workdir, "secret")
        fd = os.open(self.secret, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        password = secrets.token_urlsafe(24)
        with os.fdopen(fd, "w") as fh:
            fh.write(password)
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        self.ep = Endpoint("http", f"http://127.0.0.1:{port}", self.secret)
        # The password goes in the ENVIRONMENT of the process that starts the private tmux server
        # (which the pane inherits), never into argv or the pane's start command (ps, tmux
        # pane_start_command).
        env = {
            **os.environ,
            "HOME": home,
            "XDG_CONFIG_HOME": f"{home}/.config",
            "XDG_DATA_HOME": f"{home}/.local/share",
            "OPENCODE_SERVER_PASSWORD": password,
        }
        subprocess.run(
            [
                "tmux", "-L", self.tmux, "new-session", "-d", "-s", "s", "-x", "120", "-y", "40",
                "-c", ws, f"{binary()} --port {port} --hostname 127.0.0.1",
            ],
            check=True,
            capture_output=True,
            env=env,
        )  # fmt: skip
        self.ch = OpencodeChannel()
        deadline = time.monotonic() + 180
        while True:  # the API answers only after opencode's own start-up
            try:
                self.ch.open(self.ep)
                break
            except Exception:  # not up yet
                if time.monotonic() > deadline:
                    raise
                time.sleep(2)
        self.ch.timeout = (
            8.0  # the API hiccups for 1 to 2 s under load; sends keep their own cap in cct
        )
        self.ch.deliver("warm-up")  # the first submit is the slow one
        while time.monotonic() < deadline:
            try:
                if self.ch.state().kind == "idle":
                    break
            except ChannelError:
                pass  # still booting: the 200 ms cap is for live sends, not for warm-up
            time.sleep(0.5)
        time.sleep(1.0)
        return self.ch

    def dead_endpoint(self) -> Endpoint:
        return Endpoint("http", "http://127.0.0.1:9", self.secret)

    def stop(self) -> None:
        self.ch.close()
        subprocess.run(["tmux", "-L", self.tmux, "kill-server"], check=False, capture_output=True)
