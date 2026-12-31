#!/usr/bin/env python3
"""The shared part of the user path scripts (reviews/USER-PATH-design-2026-12-29.md).

The PASS line, the stamp, the owner message, and `verify`, which a manager runs to check
a "try it now".

    python3 scripts/userpath_core.py verify --kind calls|fleet --tree <deployed checkout>
        [--sha <sha>] [--need-level send] [--max-age 21600] [--dir <folder>]

`verify` reads, it is not told: the deployed sha is the one `<tree>/bin/cct --version` prints, a
`--sha` that differs is refused, and the run file of the stamp's id must exist and say the same. A
stamp is a discipline check, not a wall: whoever can write the folder can write both files.
The module never reaches the human: its only message goes to cct-lanes or cct-gate.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from typing import Any

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from cct import names

KINDS = ("calls", "fleet")
LEVELS = ("smoke", "send")
OWNERS = ("cct-lanes", "cct-gate")  # a send to a dev wakes it: owners go through the managers
MAX_AGE_S = 6 * 3600
SHA = re.compile(r"[0-9a-f]{7,40}")
FULL_SHA = re.compile(r"[0-9a-f]{40}")
RUN_ID = re.compile(r"[a-z]+-\d{8}T\d{6}Z-[0-9a-f]{7,8}")
VERSION = re.compile(r"\(([0-9a-f]{7,40})\)")
DEPLOY_FAIL = (
    '|| { echo "USERPATH FAILED: do not announce"; exit 1; }'  # never `|| echo`: that ends with 0
)
Runner = Callable[[Sequence[str]], "subprocess.CompletedProcess[str]"]


def default_dir() -> str:
    """Where stamps and run files live (0700)."""
    return os.environ.get("CCT_USERPATH_DIR") or os.path.join(
        os.path.expanduser("~"), ".cct", "userpath"
    )


SEND_S = 200  # a `cct send` may take 150 s while it types: it is not cut off at 30


def run_cmd(argv: Sequence[str], timeout: int = 30) -> subprocess.CompletedProcess[str]:
    """The real command runner; tests hand in a fake."""
    return subprocess.run(list(argv), capture_output=True, text=True, timeout=timeout, check=False)


_run = run_cmd


def pass_line(kind: str, sha: str, level: str, run_id: str, **fields: object) -> str:
    """`USERPATH calls PASS cde797bc level=send ... run=<id>`; page=skipped stays on the line."""
    extra = "".join(f" {k}={v}" for k, v in fields.items())
    lvl = f" level={level}" if kind == "calls" else ""
    return f"USERPATH {kind} PASS {sha[:8]}{lvl}{extra} run={run_id}"


def fail_line(kind: str, sha: str, step: str, why: str, run_id: str) -> str:
    """One FAIL line: the step and a fixed reason."""
    return f"USERPATH {kind} FAIL {sha[:8]} at {step}: {why} run={run_id}"


def owner_names(owners: Sequence[str]) -> list[str]:
    """--owner: cct-lanes or cct-gate only (a send to a dev revives it); default cct-lanes."""
    out = list(dict.fromkeys(owners)) or ["cct-lanes"]
    for o in out:
        if o not in OWNERS:
            raise ValueError(f"--owner takes {' or '.join(OWNERS)}, not {o!r}")
    return out


def notify_owners(
    owners: Sequence[str], line: str, run_file: str, dev: str = "", runner: Runner | None = None
) -> list[int]:
    """One `cct send --file` per owner (FAIL line, run file, checked dev name) -> the rcs.

    Never retried (rc 5 means delivered); a send that times out is noted as rc 124, not retried.
    There is no other receiver: not the human, not an inbox.
    """
    send = runner or (lambda argv: run_cmd(argv, SEND_S))
    text = f"{line}\nrun file: {run_file}\n"
    if dev:
        text += f"dev: {names.validate_name(dev)}\n"
    rcs = []
    for o in owner_names(owners):
        fd = os.open(run_file + ".msg", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        try:
            rcs.append(send(["cct", "send", "--file", run_file + ".msg", o]).returncode)
        except subprocess.TimeoutExpired:
            rcs.append(124)
    return rcs


def redeploy_line(prev: str) -> str:
    """The proposal for cct-master, only for a full sha: otherwise "" (never printed)."""
    return f"DEPLOY_SHA={prev} bash deploy.sh" if FULL_SHA.fullmatch(prev) else ""


def _private_dir(path: str) -> None:
    os.makedirs(path, mode=0o700, exist_ok=True)
    os.chmod(path, 0o700)


def _write_private(path: str, data: dict[str, Any]) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, sort_keys=True)
    os.chmod(path, 0o600)


def write_run(
    folder: str, kind: str, level: str, sha: str, result: str, line: str, now: float | None = None
) -> str:
    """Write the run file and the stamp (0600, 0700 folder) -> the run id (runs stay)."""
    t = time.time() if now is None else now
    run_id = f"{kind}-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime(t))}-{sha[:8]}"
    line = line.replace("run=@", f"run={run_id}")  # the line is made before its id is
    row = {
        "kind": kind,
        "level": level,
        "sha": sha[:8],
        "result": result,
        "line": line,
        "id": run_id,
        "ts": int(t),
    }
    _private_dir(folder)
    _private_dir(os.path.join(folder, "runs"))
    _write_private(os.path.join(folder, "runs", run_id + ".json"), row)
    _write_private(os.path.join(folder, f"last-{kind}.json"), row)
    return run_id


def deployed_sha(tree: str, runner: Runner = _run) -> str:
    """The sha `<tree>/bin/cct --version` prints, "" when it does not say one."""
    m = VERSION.search(runner([os.path.join(tree, "bin", "cct"), "--version"]).stdout)
    return m.group(1) if m else ""


def _load(path: str) -> dict[str, Any] | None:
    try:
        st = os.stat(path)
        if st.st_mode & 0o077 or st.st_uid != os.getuid():
            return None
        with open(path, encoding="utf-8") as fh:
            row = json.load(fh)
    except (OSError, ValueError):
        return None
    return row if isinstance(row, dict) else None


def verify(  # noqa: PLR0911
    folder: str,
    kind: str,
    tree: str,
    sha: str = "",
    need_level: str = "",
    max_age: int = MAX_AGE_S,
    now: float | None = None,
    runner: Runner = _run,
) -> tuple[bool, str]:
    """-> (ok, the PASS line when ok, else the reason). Reads the stamp and the run file."""
    if kind not in KINDS:
        return False, f"unknown kind {kind!r}"
    deployed = deployed_sha(tree, runner)
    if not SHA.fullmatch(deployed):
        return False, "the deployed tree does not say its sha"
    if sha and not (deployed.startswith(sha) or sha.startswith(deployed)):
        return False, f"--sha {sha} is not the deployed sha {deployed[:8]}"
    stamp = _load(os.path.join(folder, f"last-{kind}.json"))
    if not stamp:
        return False, f"no stamp for {kind} (or it is not private to this user)"
    run_id = str(stamp.get("id", ""))
    if not RUN_ID.fullmatch(run_id):
        return False, "the stamp has no run id"
    run = _load(os.path.join(folder, "runs", run_id + ".json"))
    if run != stamp:
        return False, f"the run file of {run_id} is missing or says something else"
    if stamp.get("result") != "PASS":
        return False, f"the last {kind} run did not pass: {stamp.get('line', '')}"
    if not deployed.startswith(str(stamp.get("sha"))) and not str(stamp.get("sha")).startswith(
        deployed[:8]
    ):
        return False, f"the stamp is for {stamp.get('sha')}, the deployed tree is {deployed[:8]}"
    if need_level and LEVELS.index(str(stamp.get("level", "smoke"))) < LEVELS.index(need_level):
        return False, f"the stamp is level {stamp.get('level')}, level {need_level} is needed"
    t = time.time() if now is None else now
    if not 0 <= t - float(stamp.get("ts", 0)) <= max_age:
        return False, f"the stamp is older than {max_age} s"
    return True, str(stamp["line"])


def main(argv: Sequence[str] | None = None) -> int:
    """`verify`: prints the PASS line and returns 0, or says why and returns 1."""
    import argparse

    ap = argparse.ArgumentParser(prog="userpath_core.py")
    sub = ap.add_subparsers(dest="cmd", required=True)
    v = sub.add_parser("verify")
    v.add_argument("--kind", required=True, choices=KINDS)
    v.add_argument("--tree", required=True)
    v.add_argument("--sha", default="")
    v.add_argument("--need-level", default="", choices=("", *LEVELS))
    v.add_argument("--max-age", type=int, default=MAX_AGE_S)
    v.add_argument("--dir", default="")
    a = ap.parse_args(argv)
    ok, text = verify(a.dir or default_dir(), a.kind, a.tree, a.sha, a.need_level, a.max_age)
    print(
        text if ok else f"USERPATH {a.kind} NOT VERIFIED: {text}",
        file=sys.stdout if ok else sys.stderr,
    )
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
