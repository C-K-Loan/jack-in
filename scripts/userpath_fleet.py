#!/usr/bin/env python3
"""The fleet user path: spawn a dummy agent, send, peek, refuse a missing name, kill.

    python3 scripts/userpath_fleet.py --tree <deployed checkout> [--owner cct-lanes|cct-gate]...
        [--prev <40-hex sha>] [--dir <stamp folder>] [--try]

Design: reviews/USER-PATH-design-2026-12-29.md (rev-sec-1226c verdicts, PR 2).
The whole run is inside bwrap (`--unshare-all`, tmpfs over /home and /tmp, the tree read-only, an
own /proc): a throwaway HOME is not a sandbox, since cct asks the password database for the home
and sees every process. No bwrap = NOT-RUN. The inside part prints ONE JSON line of a known shape;
this outer part checks that shape and writes the run file and the stamp.
`--inside` is for the box only: it asks the fence first and writes nothing when the fence fails.
`--try` (needs --dir) sends nothing and writes TRY instead of PASS, so `verify` refuses it.
The dash steps follow in a later PR; the line says `page=skipped`.
Exit 0 PASS, 1 FAIL, 2 NOT-RUN. It never starts a real engine and never reaches the human.
"""

# ruff: noqa: TRY301  (the steps raise _Stop on purpose: one place turns it into the row)
from __future__ import annotations

import argparse
import contextlib
import glob
import json
import os
import pwd
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import userpath_core as core

KIND = "fleet"
BOXTMP = "/tmp"  # noqa: S108  the box's own tmpfs, not the host's
BOX_S = 300
STEP_LIMIT_S = {"version": 5, "spawn": 30, "send": 15, "peek": 10, "refuse": 10, "kill": 15}
CCT_S = 60
DUMMY_REL = os.path.join("test", "dummy-engine", "dummy-engine")
ENGINES = ("claude", "codex", "opencode")
NAME = "userpath-dummy-a"
MAX_PIDS = 6
WHY = re.compile(r"[ -~]{1,200}")  # printable ASCII only: the line and the owner message carry it
PEEK = ["peek", NAME, "--full"]  # the pane: a dummy agent writes no transcript, so no prose
STEPS = ("fence", "version", "spawn", "send", "peek", "refuse", "kill")
BRIEF = "Simulation of use."  # the spawn types it; a send before it has arrived is parked
Cct = Callable[[Sequence[str]], "subprocess.CompletedProcess[str]"]


def account_home() -> str:
    """The home the password database gives, whatever HOME says."""
    return pwd.getpwuid(os.getuid()).pw_dir


def bind_paths(tree: str, python: str) -> list[str]:
    """What is bound read-only into the box besides /usr."""
    paths = {os.path.realpath(p) for p in (tree, sys.prefix, sys.base_prefix, python)}
    return sorted(p for p in paths if p != "/usr" and not p.startswith("/usr/"))  # /usr is bound


def brings_back(binds: Sequence[str], home: str) -> str:
    """The first of the home, /home, /etc, /run, /tmp that a bind would put back, else ''."""
    for p in binds:
        for dangerous in (home, "/home", "/etc", "/run", BOXTMP):
            if dangerous == p or dangerous.startswith(p.rstrip("/") + "/"):
                return dangerous
    return ""


def engine_masks(
    names: Sequence[str] = ENGINES, bin_dir: str = "/usr/bin", usr: str = "/usr"
) -> list[str]:
    """The real files of the engines in /usr/bin: a /dev/null bound over each hides it in the box.

    A link into /usr is followed (the mask covers the real file); one that leaves /usr leads nowhere
    in the box and needs nothing.
    """
    masks = []
    for name in names:
        path = os.path.join(bin_dir, name)
        real = os.path.realpath(path) if os.path.lexists(path) else ""
        if real.startswith(usr.rstrip("/") + "/") and real not in masks:
            masks.append(real)
    return masks


def box_argv(bwrap: str, tree: str, python: str, work: str, sha: str) -> list[str]:
    """The bwrap command line: nothing of the real home or /tmp, the tree and python read-only."""
    home = account_home()
    argv = [bwrap, "--unshare-all", "--die-with-parent", "--new-session", "--clearenv"]
    argv += ["--ro-bind", "/usr", "/usr"]
    argv += ["--symlink", "usr/bin", "/bin"]
    argv += ["--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64"]
    argv += ["--proc", "/proc", "--dev", "/dev"]
    argv += ["--tmpfs", BOXTMP, "--tmpfs", "/home", "--tmpfs", "/etc"]
    for f in ("passwd", "group", "nsswitch.conf", "ld.so.cache", "localtime"):
        argv += ["--ro-bind-try", f"/etc/{f}", f"/etc/{f}"]
    for b in bind_paths(tree, python):
        argv += ["--ro-bind", b, b]
    for real in engine_masks():  # AFTER every other bind: no later bind can uncover them
        argv += ["--ro-bind", "/dev/null", real]
    argv += ["--bind", work, "/out", "--chdir", BOXTMP]
    env = {"HOME": home, "PATH": f"{os.path.join(tree, 'bin')}:/usr/bin:/bin", "LANG": "C.UTF-8"}
    env |= {"TERM": "xterm-256color", "PYTHONDONTWRITEBYTECODE": "1"}
    for k, v in env.items():
        argv += ["--setenv", k, v]
    script = os.path.join(tree, "scripts", "userpath_fleet.py")
    return [*argv, python, script, "--inside", "--tree", tree, "--expect", sha]


def parse_result(text: str) -> dict[str, Any] | None:
    """The last line of the box's output, if it has exactly the known shape and nothing else."""
    lines = text.strip().splitlines()
    try:
        row = json.loads(lines[-1]) if lines else None
    except ValueError:
        return None
    if not isinstance(row, dict) or set(row) != {"result", "failed", "why", "sent", "ms"}:
        return None
    if type(row["sent"]) is not int or type(row["ms"]) is not int:
        return None
    ok = row["result"] in ("PASS", "FAIL") and 0 <= row["ms"] <= BOX_S * 1000
    ok = ok and (row["failed"] in (*STEPS, "")) and isinstance(row["why"], str)
    ok = ok and (row["why"] == "" or WHY.fullmatch(row["why"]) is not None)
    if row["result"] == "PASS":
        ok = ok and row["sent"] == 1 and row["why"] == ""
    return row if ok and (row["result"] == "FAIL") == bool(row["failed"]) else None


def _row(failed: str, why: str, ms: int = 0) -> dict[str, Any]:
    return {"result": "FAIL", "failed": failed, "why": why, "sent": 0, "ms": ms}


def outer(
    tree: str,
    owners: Sequence[str],
    folder: str,
    prev: str = "",
    which: Callable[[str], str | None] = shutil.which,
    run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    runner: core.Runner = core.run_cmd,
    python: str = sys.executable,
    trial: bool = False,
    send: core.Runner | None = None,
) -> int:
    """Run the box -> 0 PASS, 1 FAIL, 2 NOT-RUN. Prints one line."""
    tree = os.path.realpath(tree)
    sha = core.deployed_sha(tree, runner)
    bwrap = which("bwrap")
    hole = brings_back(bind_paths(tree, python), account_home())
    why = ""
    if not bwrap:
        why = "no bwrap here: the fleet path never runs outside it"
    elif not sha:
        why = "the tree has no sha"
    elif hole:
        why = f"a bind would bring {hole} back into the box"
    if why:
        print(f"USERPATH {KIND} NOT-RUN {sha[:8] or '-'}: {why}")
        return 2
    work = tempfile.mkdtemp(prefix="userpath-")
    err = ""
    try:
        done = run(
            box_argv(str(bwrap), tree, python, work, sha),
            capture_output=True,
            text=True,
            errors="replace",
            timeout=BOX_S,
            check=False,
            stdin=subprocess.DEVNULL,
        )
        out, err = parse_result(done.stdout), done.stderr
    except subprocess.TimeoutExpired as e:
        err = e.stderr.decode("utf-8", "replace") if isinstance(e.stderr, bytes) else e.stderr or ""
        out = _row("spawn", f"the box took over {BOX_S} s", BOX_S * 1000)
    out = out or _row("fence", "the box gave no result of the known shape")
    result = "PASS" if out["result"] == "PASS" else "FAIL"
    if result == "PASS":
        line = core.pass_line(
            KIND,
            sha,
            "",
            "@",
            steps=f"{len(STEPS)}/{len(STEPS)}",
            total=f"{out['ms'] // 1000}s",
            sent=out["sent"],
            page="skipped",
        )
        if trial:
            result, line = "TRY", line.replace(" PASS ", " TRY ", 1)
    else:
        line = core.fail_line(KIND, sha, out["failed"], out["why"], "@")
    run_id = core.write_run(folder, KIND, "smoke", sha, result, line)
    line = line.replace("run=@", f"run={run_id}")
    print(line)
    if result != "FAIL":
        shutil.rmtree(work)  # exactly the folder this run made
        return 0
    fd = os.open(os.path.join(work, "stderr.txt"), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(err[-4000:])
    print(f"the box folder is kept: {work}")
    if trial:
        return 1
    core.notify_owners(owners, line, os.path.join(folder, "runs", run_id + ".json"), runner=send)
    if redeploy := core.redeploy_line(prev):
        print(f"proposed for cct-master (not run): {redeploy}")
    return 1


def fence(  # noqa: PLR0911
    home: str,
    pids: Sequence[str],
    path: str,
    out: str = "/out",
    homes: str = "/home",
    run_user: str = "/run/user",
) -> str:
    """Whether this is the box: '' or why not. Asked FIRST, before anything is made or written."""
    if os.path.exists(os.path.join(home, ".cct")):
        return "the real home is visible"
    if len(pids) > MAX_PIDS:
        return "the box shows other processes"
    if any(shutil.which(e, path=path) for e in ENGINES):
        return "a real engine is on the box's PATH"
    if not os.path.isdir(out):
        return "there is no /out"
    if os.path.exists(homes) and set(os.listdir(homes)) - {os.path.basename(home)}:
        return "another home is visible"  # our own may be there: the binds make its parents
    if os.path.exists(run_user):
        return "a user runtime folder is visible"
    return ""


class _Stop(Exception):  # noqa: N818
    """A step that did not pass."""

    def __init__(self, step: str, why: str) -> None:
        super().__init__(why)
        self.step, self.why = step, why


def inside(  # noqa: C901
    cct: Cct,
    expect: str,
    nonce: str,
    received: Callable[[], list[str]],
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """The steps, in the box (the fence was asked before). Each step has its own limit."""
    t0 = clock()
    sent = 0

    def call(step: str, args: Sequence[str], start: float) -> subprocess.CompletedProcess[str]:
        try:
            done = cct(args)
        except (subprocess.TimeoutExpired, OSError):
            raise _Stop(step, "cct did not answer in time") from None
        if clock() - start > STEP_LIMIT_S[step]:
            raise _Stop(step, f"the step took over {STEP_LIMIT_S[step]} s")
        return done

    def wait(step: str, start: float, ready: Callable[[], bool], why: str) -> None:
        while not ready():
            if clock() - start > STEP_LIMIT_S[step]:
                raise _Stop(step, why)
            sleep(1)

    def count() -> int:
        return sum(nonce in t for t in received())

    try:
        s = clock()
        out = call("version", ["--version"], s)
        if out.returncode != 0 or not expect or expect[:7] not in out.stdout:
            raise _Stop("version", "cct --version does not say the deployed sha")
        s = clock()
        brief = ["--detach", "--brief", BRIEF]
        if call("spawn", [NAME, "--engine", "dummy", "--cwd", BOXTMP, *brief], s).returncode:
            raise _Stop("spawn", "the spawn was refused")
        wait("spawn", s, lambda: NAME in _live(cct), "the agent is not in cct ls")
        # as a human does: the agent is up AND has its brief before anything is typed to it
        wait("spawn", s, lambda: BRIEF in received(), "the brief did not reach the agent")
        s = clock()
        if call("send", ["send", NAME, f"userpath hello {nonce}"], s).returncode:
            raise _Stop("send", "the send was not verified")
        wait("send", s, lambda: count() >= 1, "the text did not reach the agent")
        sent = count()
        if sent != 1:
            raise _Stop("send", f"the text arrived {sent} times")
        s = clock()
        out = call("peek", PEEK, s)
        if out.returncode != 0 or nonce not in out.stdout:
            raise _Stop("peek", "peek does not show the text")
        s = clock()
        out = call("refuse", ["send", "no-such-agent-xyz", "x"], s)
        if out.returncode == 0 or "no-such-agent-xyz" not in out.stdout + out.stderr:
            raise _Stop("refuse", "a send to a missing agent was not refused with its name")
        if _live(cct) != [NAME]:
            raise _Stop("refuse", "the refused send changed the agents")
        s = clock()
        out = call("kill", ["kill", NAME], s)
        if out.returncode != 0 or NAME in _live(cct):
            raise _Stop("kill", "the agent is still live after cct kill")
    except _Stop as e:
        return {
            "result": "FAIL",
            "failed": e.step,
            "why": e.why,
            "sent": sent,
            "ms": _ms(clock, t0),
        }
    return {"result": "PASS", "failed": "", "why": "", "sent": sent, "ms": _ms(clock, t0)}


def _ms(clock: Callable[[], float], t0: float) -> int:
    return max(0, min(round((clock() - t0) * 1000), BOX_S * 1000))


def _live(cct: Cct) -> list[str]:
    try:
        rows = json.loads(cct(["ls", "--json"]).stdout)["live"]
        return [str(r["name"]) for r in rows]
    except (ValueError, KeyError, TypeError, subprocess.TimeoutExpired, OSError):
        return []


def box_main(
    tree: str,
    expect: str,
    home: str,
    out: str = "/out",
    homes: str = "/home",
    run_user: str = "/run/user",
    pids: Sequence[str] | None = None,
    run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> int:
    """In the box: the fence FIRST, then the state under /out, then `inside`; one JSON line."""
    path = os.environ.get("PATH", "")
    seen = [p for p in os.listdir("/proc") if p.isdigit()] if pids is None else pids
    if why := fence(home, seen, path, out, homes, run_user):
        print(json.dumps(_row("fence", why)))  # nothing was made, nothing is killed
        return 0
    root = tempfile.mkdtemp(prefix="up-", dir=out)
    os.makedirs(os.path.join(home, ".cct"), exist_ok=True)
    fd = os.open(os.path.join(home, ".cct", "config"), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write('CCT_HUMAN="sam"\n')
    dummy = os.path.join(tree, DUMMY_REL)
    env = {k: os.environ[k] for k in ("HOME", "PATH", "LANG", "TERM") if k in os.environ}
    env |= {f"CCT_ENGINE_CMD_{e.upper()}": dummy for e in (*ENGINES, "dummy")}
    env |= {
        "CCT_DIR": f"{root}/cct",
        "CCT_ROOT": f"{root}/agent",
        "CCT_CLAUDE_DIR": f"{root}/claude",
    }
    env |= {
        "CCT_PROFILE": f"{root}/none",
        "TMUX_TMPDIR": f"{root}/tmux",
        "CCT_TMUX_SOCKET": "userpath",
    }
    env |= {"CCT_ALLOW_TOPDIR": "1", "CCT_TEST_MODE": "1", "DUMMY_STATE_DIR": f"{root}/dummy"}
    env |= {
        "DUMMY_CLAUDE_DIR": f"{root}/claude",
        "CCT_PTY_DEFAULT": "off",
        "CCT_MCP_DEFAULT": "off",
    }
    for d in ("agent", "tmux", "dummy", "claude"):
        os.makedirs(f"{root}/{d}", exist_ok=True)

    def cct(args: Sequence[str]) -> subprocess.CompletedProcess[str]:
        argv = [os.path.join(tree, "bin", "cct"), *args]
        return run(
            argv,
            capture_output=True,
            text=True,
            errors="replace",
            env=env,
            timeout=CCT_S,
            check=False,
            cwd=BOXTMP,
        )

    def received() -> list[str]:
        rows: list[str] = []
        for f in glob.glob(f"{root}/dummy/received-*.jsonl"):
            with open(f, encoding="utf-8") as fh:
                rows += [json.loads(line).get("text", "") for line in fh if line.strip()]
        return rows

    row = inside(cct, expect, os.urandom(4).hex(), received)
    with contextlib.suppress(subprocess.TimeoutExpired, OSError):
        cct(["kill", NAME])  # a failed run must not leave the dummy up (the box ends anyway)
    print(json.dumps(row))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """Outer (default) or, with --inside, the box's part."""
    ap = argparse.ArgumentParser(prog="userpath_fleet.py")
    ap.add_argument("--tree", required=True)
    ap.add_argument("--owner", action="append", default=[])
    ap.add_argument("--prev", default="")
    ap.add_argument("--dir", default="")
    ap.add_argument("--try", dest="trial", action="store_true")
    ap.add_argument("--inside", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--expect", default="", help=argparse.SUPPRESS)
    a = ap.parse_args(argv)
    if a.inside:
        return box_main(a.tree, a.expect, account_home())
    if a.trial and not a.dir:
        ap.error("--try needs --dir (a scratch folder, not the real stamp folder)")
    owners = core.owner_names(a.owner)
    return outer(a.tree, owners, a.dir or core.default_dir(), a.prev, trial=a.trial)


if __name__ == "__main__":
    sys.exit(main())
