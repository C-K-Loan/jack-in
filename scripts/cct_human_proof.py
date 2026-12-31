#!/usr/bin/python3 -I
"""cct_human_proof.py, installed as /usr/local/sbin/cct-human-proof by cct-master (root-owned).

Runs ONE cct command as the invoking human, with a root-issued proof.

  sudo -k cct-human-proof cct org set-isolation <org> --fleet F root=on

Runs as root via sudo (which asks for the human's password: the sudoers line must not be NOPASSWD).
That line needs `Defaults!/usr/local/sbin/cct-human-proof timestamp_timeout=0` next to it, or sudo's
ticket lets the next command in the same terminal through without a password.
Writes /run/cct-human/<uid>-<nonce>.json (root:root 0644: uid, sha256 of the argv cct will see,
expiry 60 s) and drops to SUDO_UID, with that account's own groups and HOME, to exec the command
(cct from sudo's PATH, else ~/.local/bin), which keeps the pid and the start time. The proof names
this process's pid and start time; cct/humanproof.py accepts it only for that uid, that exact argv
and that one process (threat model there).

The command gets the account's own HOME and no `CCT_*` variable, so it reads the settings the
account's profile names, not ones an agent left in the terminal. Stdlib only, no imports of cct.
`-I` and the fixed interpreter: nothing the caller set (PATH, PYTHON*, their site-packages)
picks the code that runs as root, whatever the sudoers file keeps.
"""

import hashlib
import json
import os
import pwd
import shutil
import sys
import time

PROOF_DIR = "/run/cct-human"
TTL = 60


def own_start() -> str:
    """Start ticks of this process (field 22 of its stat): with the pid, unique per boot."""
    with open("/proc/self/stat", encoding="utf-8") as f:
        return f.read().rpartition(")")[2].split()[19]


def clean_env(home: str) -> dict[str, str]:
    """The environment of the command: `home` as HOME, and no `CCT_*` setting."""
    return {**{k: v for k, v in os.environ.items() if not k.startswith("CCT_")}, "HOME": home}


def main(argv: list[str]) -> int:
    """Issue the proof for `argv` (cct + its arguments), then exec it as the sudo caller."""
    if os.geteuid() != 0 or not os.environ.get("SUDO_UID", "").isdigit():
        sys.stderr.write("cct-human-proof: run it as `sudo -k cct-human-proof cct <args>`\n")
        return 2
    if len(argv) < 2 or os.path.basename(argv[0]) != "cct":
        sys.stderr.write("cct-human-proof: usage: sudo -k cct-human-proof cct <cct arguments>\n")
        return 2
    uid = int(os.environ["SUDO_UID"])
    if uid == 0:
        sys.stderr.write("cct-human-proof: run it from the human's own account, not root\n")
        return 2
    try:
        pw = pwd.getpwuid(uid)
    except KeyError:
        sys.stderr.write(f"cct-human-proof: no account has uid {uid}\n")
        return 2
    # sudo's PATH (secure_path) first: the account cannot write there. ~/.local/bin, where
    # docs/INSTALL.md puts cct, comes last (cct/humanproof.py, RESIDUAL)
    path_env = f"{os.environ.get('PATH', os.defpath)}:{pw.pw_dir}/.local/bin"
    exe = shutil.which(argv[0], path=path_env)
    if not exe:  # checked before the proof is written
        sys.stderr.write(f"cct-human-proof: no {argv[0]} to run (looked in {path_env})\n")
        return 2
    os.makedirs(PROOF_DIR, mode=0o755, exist_ok=True)
    os.chmod(PROOF_DIR, 0o755)  # noqa: S103 -- readable by the human; only root may write
    now = time.time()
    for name in os.listdir(PROOF_DIR):  # expired proofs are dropped here, not by the verifier
        path = os.path.join(PROOF_DIR, name)
        try:
            with open(path, encoding="utf-8") as f:
                if json.load(f)["expires"] < now:
                    os.unlink(path)
        except (OSError, ValueError, KeyError):
            pass
    sha = hashlib.sha256("\0".join(argv[1:]).encode("utf-8", "surrogateescape")).hexdigest()
    path = os.path.join(PROOF_DIR, f"{uid}-{os.urandom(8).hex()}.json")
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    row = {"uid": uid, "argv_sha256": sha, "expires": now + TTL}
    with os.fdopen(fd, "w") as f:
        json.dump({**row, "pid": os.getpid(), "start": own_start()}, f)
    os.initgroups(pw.pw_name, pw.pw_gid)
    os.setgid(pw.pw_gid)
    os.setuid(uid)
    who = {"USER": pw.pw_name, "LOGNAME": pw.pw_name, "PATH": path_env}
    os.execve(exe, argv, {**clean_env(pw.pw_dir), **who})  # noqa: S606 -- as the human, never returns
    return 0  # only reached when a test fakes execve


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
