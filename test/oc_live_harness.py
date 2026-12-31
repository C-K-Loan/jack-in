# ruff: noqa: E501, S110
"""LIVE rig: the INSTALLED opencode in a throwaway tmux against the fake provider (no network, no model).

Opt-in only (see test/test_oc_live.py); omitted from coverage. Loopback only, nice 19, a private tmux
socket and a private XDG tree, so no live pane, key or session is touched. NEVER point it at a real pane.

    python3 test/oc_live_harness.py capture OUTDIR     # re-capture every fixture (needs load < 25)

`Rig.start()` waits for the input box (60 s) and kills everything on timeout; `Rig.close()` always runs.
"""

import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
MAX_LOAD = 25.0
# P1 (2026-12-20): the rig's throwaway server must not log per-pane utmp/wtmp "logins"
# either — the conftest's tmux_cmd carries the setpriv --no-new-privs prefix and honours
# CCT_TMUX_BIN (see the conftest note for the mechanism and the measurement).
from conftest import tmux_cmd as _tmux  # noqa: E402  # test/ is on sys.path under pytest

FAKE_CONFIG = {
    "$schema": "https://opencode.ai/config.json",
    "autoupdate": False,
    "share": "disabled",
    "model": "fake/m",
    "enabled_providers": [
        "fake"
    ],  # the bundled free provider must stay OFF: no network, no model but ours
    "provider": {
        "fake": {
            "npm": "@ai-sdk/openai-compatible",
            "name": "Fake",
            "options": {"baseURL": "", "apiKey": "fake"},
            "models": {
                "m": {
                    "name": "fake-m",
                    "tool_call": True,
                    "limit": {"context": 100000, "output": 4000},
                }
            },
        }
    },
    "permission": {
        "bash": "ask",
        "edit": "ask",
        "webfetch": "ask",
        "read": "allow",
        "external_directory": "ask",
    },
}
NOBOX = {
    **{k: v for k, v in FAKE_CONFIG.items() if k not in ("model", "provider")},
    "enabled_providers": ["none"],
}  # no provider: Connect modal


def load1():
    return float(Path("/proc/loadavg").read_text().split()[0])


def quiet_box():
    """True when the box is quiet enough for a live run (load under MAX_LOAD)."""
    return load1() < MAX_LOAD


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Fake:
    """The fake provider and the opencode config/env that points at it (no tmux): shared by `Rig`
    (its own tmux) and the end-to-end tests, which let the REAL `cct` spawn opencode instead."""

    def __init__(self, config=None):
        self.root = Path(tempfile.mkdtemp(prefix="ocrig-"))
        self.proj = self.root / "fake-proj"
        self.proj.mkdir()
        self.port = free_port()
        self.log = self.root / "requests.jsonl"
        self.log.touch()
        cfg = json.loads(json.dumps(FAKE_CONFIG if config is None else config))
        if "provider" in cfg:
            cfg["provider"]["fake"]["options"]["baseURL"] = f"http://127.0.0.1:{self.port}/v1"
        self.cfg_path = self.root / "opencode.json"
        self.cfg_path.write_text(json.dumps(cfg))
        self.srv = None
        self.env = {
            **os.environ,
            "OPENCODE_CONFIG": str(self.cfg_path),
            "XDG_CONFIG_HOME": str(self.root / "cfg"),
            "XDG_DATA_HOME": str(self.root / "data"),
            "XDG_CACHE_HOME": str(self.root / "cache"),
            "XDG_STATE_HOME": str(self.root / "state"),
            "OPENCODE_DISABLE_AUTOUPDATE": "1",
            "OPENCODE_DISABLE_MODELS_FETCH": "1",
            "OPENCODE_DISABLE_LSP_DOWNLOAD": "1",
            "OPENCODE_EXPERIMENTAL_PLAN_MODE": "1",  # the plan agent gets plan_exit (the plan-approval question)
            # belt: anything that tries the real network dies on a dead loopback proxy; ours is exempt
            "HTTP_PROXY": "http://127.0.0.1:9",
            "HTTPS_PROXY": "http://127.0.0.1:9",
            "NO_PROXY": "127.0.0.1,localhost",
        }

    def serve(self):
        self.srv = subprocess.Popen(
            [sys.executable, str(HERE / "oc_fake_provider.py"), str(self.port), str(self.log)]
        )

    def requests(self):
        return [json.loads(x) for x in self.log.read_text().splitlines() if x.strip()]

    def stop(self):
        if self.srv:
            self.srv.kill()
            self.srv.wait()
        shutil.rmtree(self.root, ignore_errors=True)


class Rig(Fake):
    """One throwaway opencode + fake provider. `Rig(config=NOBOX)` boots with no provider."""

    def __init__(self, config=None, size=(120, 40)):
        super().__init__(config)
        self.sock = f"ocrig{os.getpid()}-{self.port}"
        self.size = size

    # -- lifecycle
    def tmux(self, *a, check=True):
        return subprocess.run(
            _tmux("-L", self.sock, "-f", "/dev/null", *a),
            capture_output=True,
            text=True,
            check=check,
        )

    def start(self, args=(), ready="Ask anything", timeout=60, keep=False):
        """Boot the fake server and opencode; return when `ready` is on screen, else kill and raise."""
        self.serve()
        cmd = ["nice", "-n", "19", "opencode", *args]
        if keep:  # keep the pane after opencode exits, to capture what it prints
            cmd = ["bash", "-c", " ".join(cmd) + "; echo; echo __OC_EXITED__; sleep 600"]
        subprocess.run(
            _tmux(
                "-L",
                self.sock,
                "-f",
                "/dev/null",
                "new-session",
                "-d",
                "-s",
                "oc",
                "-x",
                str(self.size[0]),
                "-y",
                str(self.size[1]),
                "-c",
                str(self.proj),
                *cmd,
            ),
            env=self.env,
            check=True,
        )
        if not self.wait(ready, timeout):
            shot = self.screen()
            self.close()
            raise TimeoutError(f"opencode never showed {ready!r} in {timeout}s; screen:\n{shot}")

    def close(self):
        self.tmux("kill-server", check=False)
        self.stop()

    def alive(self):
        return self.tmux("has-session", "-t", "oc", check=False).returncode == 0

    # -- screen and keys
    def screen(self, ansi=False):
        r = self.tmux("capture-pane", "-p", *(["-e"] if ansi else []), "-t", "oc", check=False)
        return self._fake_paths(r.stdout)

    def _fake_paths(self, text):
        return re.sub(r"ocrig-\w+", "fake-root", text.replace(str(self.root), "/tmp"))

    def wait(self, needle, timeout=30, gone=False):
        """Poll the pane (0.5 s sleeps) for `needle` (str or compiled regex); True when it shows (or is gone)."""
        end = time.time() + timeout
        while time.time() < end:
            s = self.screen()
            hit = bool(needle.search(s)) if hasattr(needle, "search") else needle in s
            if hit != gone:
                return True
            time.sleep(0.5)
        return False

    def type(self, text, enter=True):
        self.tmux("send-keys", "-t", "oc", "-l", text)
        if enter:
            time.sleep(0.3)
            self.tmux("send-keys", "-t", "oc", "Enter")

    def keys(self, *k):
        self.tmux("send-keys", "-t", "oc", *k)

    def prompt_and_wait(self, word, needle, timeout=40):
        """Type a keyword prompt (the fake turns it into a tool call) and wait for the surface."""
        self.type(word)
        if not self.wait(needle, timeout):
            raise TimeoutError(f"{word}: {needle!r} never showed; screen:\n{self.screen()}")

    def save(self, outdir, name):
        out = Path(outdir)
        out.mkdir(parents=True, exist_ok=True)
        (out / f"{name}.txt").write_text(self.screen())
        (out / f"{name}.ansi").write_text(self.screen(ansi=True))


def wait_quiet(max_wait=3600):
    """Block (300 s cheap sleeps, no busy polling) until the box is under MAX_LOAD; False on timeout."""
    end = time.time() + max_wait
    while not quiet_box():
        if time.time() > end:
            return False
        time.sleep(300)
    return True


def _gone(rig, needle, timeout=15):
    return rig.wait(needle, timeout, gone=True)


def scenario_idle(rig, out):
    rig.start()
    rig.save(out, "opencode-home")
    rig.type("hello")
    rig.wait("fake reply", 40)
    rig.wait("esc interrupt", 20, gone=True)
    rig.save(out, "opencode-idle")


def scenario_perm(word, name):
    def run(rig, out):
        rig.start()
        rig.prompt_and_wait(word, "Allow once")
        rig.save(out, name)
        rig.keys("Escape")
        _gone(rig, "Allow once")

    return run


def scenario_always(rig, out):
    rig.start()
    rig.prompt_and_wait("BASH", "Allow once")
    for i, name in enumerate(("sel0", "sel1", "sel2")):
        if i:
            rig.keys("Right")
            time.sleep(0.7)
        rig.save(out, f"opencode-perm-{name}")
    rig.keys("Left")  # back to Allow always (index 1)
    time.sleep(0.7)
    rig.keys("Enter")
    rig.wait("Always allow", 15)
    rig.save(out, "opencode-perm-always")
    rig.keys("Right", "Enter")  # Cancel
    rig.wait("Always allow", 15, gone=True)
    rig.save(out, "opencode-perm-always-cancel")


def scenario_reject_sub(rig, out):
    rig.start()
    rig.prompt_and_wait("SUB", "Allow once", timeout=60)
    rig.save(out, "opencode-perm-sub")
    rig.keys("Right", "Right", "Enter")
    rig.wait("what to do differently", 15)
    rig.save(out, "opencode-perm-reject-sub")
    rig.keys("Escape")


def scenario_question(rig, out):
    rig.start()
    rig.prompt_and_wait("Q1", "Which colour")
    rig.save(out, "opencode-question-single")
    rig.keys("Down")
    time.sleep(0.7)
    rig.save(out, "opencode-question-single-down")
    rig.keys("3")
    rig.wait("Type your own answer", 10)
    time.sleep(0.7)
    rig.save(out, "opencode-question-custom-edit")
    rig.keys("Escape")
    time.sleep(0.5)
    rig.keys("2")
    _gone(rig, "Which colour", 20)
    rig.save(out, "opencode-question-single-after")


def scenario_multi(rig, out):
    rig.start()
    rig.prompt_and_wait("QM", "fake toppings")
    rig.save(out, "opencode-question-multi")
    rig.keys("1")
    time.sleep(0.7)
    rig.save(out, "opencode-question-multi-picked")
    rig.keys("Escape")


def scenario_tabs(rig, out):
    rig.start()
    rig.prompt_and_wait("Q3", "Fake size")
    rig.save(out, "opencode-question-tabs")
    rig.keys("1")
    rig.wait("Fake speed", 10)
    time.sleep(0.7)
    rig.save(out, "opencode-question-tabs-2")
    rig.keys("1")
    rig.wait("Review", 10)
    time.sleep(0.7)
    rig.save(out, "opencode-question-tabs-review")
    rig.keys("Escape")


def scenario_plan(rig, out):
    rig.start()
    rig.keys("Tab")  # build -> plan agent
    time.sleep(1)
    rig.prompt_and_wait("PLAN", "switch to the build agent", timeout=60)
    rig.save(out, "opencode-plan-exit")
    rig.keys("Escape")


def scenario_modals(rig, out):
    rig.start()
    for cmd, needle, name in (
        ("/models", "Select model", "opencode-modal-models"),
        ("/sessions", "Sessions", "opencode-modal-sessions"),
        ("/agents", "Select agent", "opencode-modal-agents"),
    ):
        rig.type(cmd, enter=False)
        time.sleep(1)
        rig.keys("Enter")
        rig.wait(needle, 15)
        time.sleep(0.5)
        rig.save(out, name)
        rig.keys("Escape")
        _gone(rig, needle, 10)


def scenario_connect(rig, out):
    rig.start(ready="Ask anything")
    rig.type("hi")
    rig.wait("Connect a provider", 20)
    time.sleep(0.5)
    rig.save(out, "opencode-modal-connect")


def scenario_busy(rig, out):
    rig.start()
    rig.type("SLOW")
    rig.wait("esc interrupt", 30)
    time.sleep(2)
    rig.save(out, "opencode-busy")
    rig.keys("Escape")
    time.sleep(0.5)
    rig.save(out, "opencode-busy-esc-armed")  # the row now reads `esc again to interrupt`


def scenario_exit(rig, out):
    rig.start(keep=True)
    rig.type("hello")
    rig.wait("fake reply", 40)
    rig.type("/exit", enter=False)
    time.sleep(1)
    rig.keys("Enter")
    rig.wait("__OC_EXITED__", 20)
    rig.save(out, "opencode-exited")


def scenario_always_star(rig, out):
    rig.start()
    rig.prompt_and_wait("FETCH", "Allow once")
    rig.keys("Right")
    time.sleep(0.7)
    rig.keys("Enter")
    rig.wait("Always allow", 15)
    rig.save(out, "opencode-perm-always-star")
    rig.keys("Right", "Enter")


def scenario_palettes(rig, out):
    rig.start()
    rig.keys("C-p")
    rig.wait("Commands", 15)
    time.sleep(0.5)
    rig.save(out, "opencode-modal-commands")
    rig.keys("Escape")
    _gone(rig, "Commands", 10)
    rig.type("/help", enter=False)
    time.sleep(1)
    rig.keys("Enter")
    rig.wait("Help", 15)
    time.sleep(0.5)
    rig.save(out, "opencode-modal-help")
    rig.keys("Escape")


SCENARIOS = {
    "always-star": scenario_always_star,
    "palettes": scenario_palettes,
    "idle": scenario_idle,
    "perm-bash": scenario_perm("BASH", "opencode-perm-bash"),
    "perm-extdir": scenario_perm("EXT", "opencode-perm-extdir"),
    "perm-edit": scenario_perm("EDIT", "opencode-perm-edit"),
    "perm-webfetch": scenario_perm("FETCH", "opencode-perm-webfetch"),
    "always": scenario_always,
    "reject-sub": scenario_reject_sub,
    "question": scenario_question,
    "multi": scenario_multi,
    "tabs": scenario_tabs,
    "plan": scenario_plan,
    "modals": scenario_modals,
    "connect": scenario_connect,
    "busy": scenario_busy,
    "exit": scenario_exit,
}


def capture_all(outdir, only=()):
    """Run every scenario in its own fresh Rig; a failing one is reported and the rest still run."""
    failed = []
    for name, fn in SCENARIOS.items():
        if only and name not in only:
            continue
        rig = Rig(config=NOBOX if name == "connect" else None)
        try:
            fn(rig, outdir)
            print("ok  ", name)
        except Exception as e:
            print("FAIL", name, str(e)[:400])
            try:
                rig.save(outdir, f"_fail-{name}")
            except Exception:
                pass
            failed.append(name)
        finally:
            rig.close()
    return failed


if __name__ == "__main__":
    if sys.argv[1:2] == ["capture"]:
        if not wait_quiet():
            sys.exit("box stayed busy")
        sys.exit(1 if capture_all(sys.argv[2], tuple(sys.argv[3:])) else 0)
