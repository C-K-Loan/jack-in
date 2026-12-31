"""Proof that a human, not an agent, approved a loosening verb (the gate's one shared check).

THREAT MODEL. Agents run as the SAME uid as the human. Anything that uid can read, write or run, an
agent can too, so none of these is proof of a human: the environment, process parentage (`setsid -f
env -i ...` and `systemd-run --user --pipe ...` both shed it), a controlling TTY (an agent can open
a window in an attached tmux session, or `tmux send-keys` into the human's pane), files in `~`, the
dash's server-side secrets (the per-boot dash token is served to any loopback GET), a TOTP seed in
`~`. The old check (env markers + ancestry) was a heuristic against an agent that did not try; one
`setsid -f env -i cct org set-isolation ... root=on` defeated it and the audit row said "human".

THE PROOF. Only something a DIFFERENT uid holds can bind a same-uid process. `cct-human-proof` (this
repo: scripts/cct_human_proof.py, installed root-owned by cct-master, run as
`sudo -k cct-human-proof cct org set-isolation ...`) asks sudo for the human's password (an agent
does not have it; the sudoers line must NOT be NOPASSWD, and must come with
`Defaults!/usr/local/sbin/cct-human-proof
timestamp_timeout=0`: sudo otherwise asks nothing for minutes after any sudo in that terminal, and
an agent can type into it), writes a root-owned file under PROOF_DIR holding the uid, the
SHA-256 of the exact argv, its OWN pid and start time, and an expiry, then becomes that command (an
exec keeps both) as the human, with no `CCT_*` setting and the account's own HOME. This module
accepts the caller as the human only if such a file exists that is: a regular file owned by root,
not group/world writable, in a root-owned directory, for THIS uid, for THIS exact argv, for THIS
process, and fresh. An agent cannot create a root-owned file, and the proof is good for that one
process only: the same words run again are another process, whatever `CCT_DIR` or `HOME` it sets to
make them mean another org. A proof without a process (an older installed helper) is refused.

STRICT MODE. Once root installs MARKER (a root-owned file) the proof is the ONLY way in and an agent
cannot turn that off (it cannot remove a root-owned file). Until then the legacy heuristic stays
(honestly labelled in the audit row as `proof: "legacy"`), so the old flow does not break before the
install. The paths are constants, never env or settings, because an agent could point those at files
it owns.

RESIDUAL. A same-uid agent that learns the human's sudo password, or that the human tells to run
`sudo -k cct-human-proof` for it, is the human's own delegate: the audit row names the argv hash.
Always `sudo -k`: without it sudo remembers the password for the terminal, and an agent typing into
that pane in the window gets a proof. The helper takes cct from sudo's PATH first, then
~/.local/bin, which the account (and so its agents) can write: where only that one has cct, the
proof's process runs a file an agent could have replaced.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import sys
import time
from typing import TYPE_CHECKING

from .procutil import proc_start

if TYPE_CHECKING:
    from .config import Config

__all__ = ["MARKER", "PROOF_DIR", "argv_hash", "check", "strict"]

PROOF_DIR = "/run/cct-human"
MARKER = "/etc/cct/human-proof.enabled"


def argv_hash(argv: list[str]) -> str:
    """SHA-256 of the argv (NUL-joined, so ["a b"] and ["a", "b"] differ)."""
    return hashlib.sha256("\0".join(argv).encode("utf-8", "surrogateescape")).hexdigest()


def _root_owned(st: os.stat_result) -> bool:
    return st.st_uid == 0 and not st.st_mode & (stat.S_IWGRP | stat.S_IWOTH)


def strict() -> bool:
    """True once root has installed the marker: the proof is then the only way in."""
    try:
        st = os.lstat(MARKER)
        return stat.S_ISREG(st.st_mode) and _root_owned(st)
    except OSError:
        return False


def _argv() -> list[str]:  # the seam tests replace
    return sys.argv[1:]


def _fresh_proof(argv_sha: str, uid: int, now: float) -> bool:
    pid = os.getpid()
    start = proc_start(pid)
    if not start:  # no /proc: nothing says which process this is
        return False
    try:
        if not _root_owned(os.lstat(PROOF_DIR)):
            return False
        names = os.listdir(PROOF_DIR)
    except OSError:
        return False
    for name in names:
        path = os.path.join(PROOF_DIR, name)
        try:
            st = os.lstat(path)
            if not (stat.S_ISREG(st.st_mode) and _root_owned(st)):
                continue
            with open(path, encoding="utf-8") as f:
                row = json.load(f)
            said = (row["uid"], row["argv_sha256"], row["pid"], row["start"])
            if said == (uid, argv_sha, pid, start) and now < float(row["expires"]):
                return True
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return False


def check(cfg: Config) -> str:
    """Why the caller is NOT proven human ('' when a fresh root-issued proof covers this argv)."""
    del cfg
    if _fresh_proof(argv_hash(_argv()), os.getuid(), time.time()):
        return ""
    return (
        "no human proof for this exact command: run it as `sudo -k cct-human-proof cct <the same"
        " arguments>` from your own terminal (an agent cannot mint that proof). If you did, root's"
        " copy of scripts/cct_human_proof.py is older than this cct: install it again"
    )
