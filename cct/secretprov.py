"""The pluggable secret provider: how cct reads a stored secret by NAME (host side, never printed).

Order:
  1. `CCT_SECRET_CMD` set (env or profile): run `<cmd> <NAME>` (no shell), the value is its stdout.
     It is then the ONLY source: when it fails, the two below are not asked.
  2. env var `CCT_SECRET_<NAME>` (NAME upper-cased, every non-alphanumeric char becomes `_`).
  3. the file `~/.cct/secrets/<NAME>` (`<CCT_DIR>/secrets/<NAME>`), which must be mode 0600 and
     owned by us; anything looser is REFUSED with a clear error (a world-readable secret file is a
     leak, not a convenience).

A secret that cannot be found is a `SecretError` whose message says
`secret <NAME> not configured: set CCT_SECRET_CMD or CCT_SECRET_<NAME>`. No message, log line or
exception from this module ever carries a value: only the NAME and a path.

`read_own` is the same store for a secret that PROVES something about the caller (the voice token):
its value must not be the caller's to choose, so nothing in the caller's environment is consulted.
"""

from __future__ import annotations

import os
import re
import shlex
import stat
import subprocess
import sys
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping

__all__ = [
    "SecretError",
    "env_name",
    "environment",
    "missing",
    "own_env",
    "own_home",
    "read",
    "read_or_empty",
    "read_own",
    "shell_get",
]

_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,127}$")


class SecretError(Exception):
    """A secret could not be read; the message is safe to print (a name and a path, no value)."""


def env_name(name: str) -> str:
    """`CCT_SECRET_<NAME>`: `box/rpc-key` -> `CCT_SECRET_BOX_RPC_KEY`."""
    return "CCT_SECRET_" + re.sub(r"[^A-Za-z0-9]", "_", name).upper()


def missing(name: str) -> str:
    """The one standard message for a secret nobody configured."""
    return f"secret {name} not configured: set CCT_SECRET_CMD or {env_name(name)}"


def _check_name(name: str) -> None:
    if not _NAME.fullmatch(name) or ".." in name.split("/") or name.endswith("/"):
        raise SecretError(f"secret name {name[:40]!r} is not a plain name")


def environment() -> Mapping[str, str]:
    """The process env plus the known profile keys (a daemon without a Config sees the profile)."""
    from cct.config import Config  # lazy: config imports half of cct

    return Config.from_env().env


def _env(env: Mapping[str, str] | None) -> Mapping[str, str]:
    return environment() if env is None else env


def configured_cmd(env: Mapping[str, str] | None = None) -> str:
    """`CCT_SECRET_CMD` as set (env or profile), '' when unset."""
    return (_env(env).get("CCT_SECRET_CMD") or "").strip()


def own_home() -> str:
    """This account's home from the password database (`HOME` is the caller's to set).

    The one reader of it. KeyError without an entry, and for a home that is no absolute path: that
    one would be the CALLER's folder.
    """
    import pwd

    home = pwd.getpwuid(os.getuid()).pw_dir
    if not os.path.isabs(home):
        raise KeyError("the home of this account is not an absolute path")
    return home


# what `own_env` takes from the account's `~/.cct/config`, next to CCT_DIR
_OWN_KEYS = (
    "CCT_SECRET_CMD",
    "CCT_VOICE_TOKEN_NAME",
    "CCT_HUMAN",
    "CCT_HUMAN_NAME",
    "CCT_LEGACY_NAMES",
    "CCT_CALL_NAME",
    "CCT_CGROUP",
    "CCT_CELL_REPORT_TO",
    "CCT_SECRET_LIST_CMD",
    "CCT_PAYLOAD_REAL_SECRETS",
)


def own_env() -> dict[str, str]:
    """The account's OWN settings (secrets, who the human is, limits) and a fixed environment.

    Not one value comes from the caller: not HOME, CCT_DIR, CCT_PROFILE, CCT_SECRET_*, and not
    PATH, which decides what a bare command name in CCT_SECRET_CMD runs. The session bus address is
    the account's own, so a keyring-backed command still works.
    """
    from cct.config import _load_profile  # lazy: config imports half of cct

    try:
        home = own_home()
    except KeyError:
        raise SecretError("this account has no password entry: no secret can be read") from None
    run = f"/run/user/{os.getuid()}"
    bins = (f"{home}/.local/bin", f"{home}/bin", "/usr/local/bin", "/opt/homebrew/bin")
    own = {
        "HOME": home,
        "PATH": os.pathsep.join((*bins, "/usr/bin", "/bin")),
        "XDG_RUNTIME_DIR": run,
        "DBUS_SESSION_BUS_ADDRESS": f"unix:path={run}/bus",
    }
    profile = _load_profile(f"{home}/.cct/config")
    own.update({k: v for k in _OWN_KEYS if (v := profile.get(k))})
    if cct_dir := profile.get("CCT_DIR"):
        cct_dir = cct_dir.replace("${HOME}", home).replace("$HOME", home)
        own["CCT_DIR"] = home + cct_dir[1:] if cct_dir.startswith("~/") else cct_dir
    return own


def _from_cmd(cmd: str, name: str, timeout: float, env: Mapping[str, str] | None = None) -> str:
    try:
        argv = [*shlex.split(cmd), name]
        got = subprocess.run(
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=timeout,
            check=False,
            env=env,
            cwd=env["HOME"] if env else None,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        raise SecretError(f"secret {name}: CCT_SECRET_CMD could not be run") from None
    value = got.stdout.strip() if got.returncode == 0 else ""
    if not value:
        raise SecretError(f"secret {name}: CCT_SECRET_CMD gave no value for it")
    return value


def _from_file(path: str, name: str) -> str:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)  # a FIFO never blocks
    except FileNotFoundError:
        return ""
    except OSError:
        raise SecretError(f"secret {name}: cannot open {path}") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
            raise SecretError(
                f"secret {name}: {path} must be a regular file of yours with mode 0600"
                f" (is {stat.S_IMODE(st.st_mode):04o}); run: chmod 600 {path}"
            )
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            fd = -1
            return fh.read().strip()
    except UnicodeDecodeError:
        raise SecretError(f"secret {name}: {path} is not UTF-8 text") from None
    finally:
        if fd >= 0:
            os.close(fd)


def read(name: str, env: Mapping[str, str] | None = None, *, timeout: float = 20) -> str:
    """The secret's value; raises `SecretError` (safe to print) when it cannot be had."""
    _check_name(name)
    e = _env(env)
    if cmd := configured_cmd(e):
        return _from_cmd(cmd, name, timeout)
    value = (e.get(env_name(name)) or "").strip()
    if not value:
        home = e.get("HOME") or os.path.expanduser("~")
        root = os.path.expandvars(e.get("CCT_DIR") or os.path.join(home, ".cct"))
        root = os.path.expanduser(root) if root.startswith("~") else root  # as Config reads it
        value = _from_file(os.path.join(root, "secrets", name), name)
    if not value:
        raise SecretError(missing(name))
    return value


def read_own(name: str, own: Mapping[str, str], *, timeout: float = 20) -> str:
    """The secret as this account configured it; `own` is `own_env()`, never a caller's env."""
    _check_name(name)
    if cmd := (own.get("CCT_SECRET_CMD") or "").strip():
        return _from_cmd(cmd, name, timeout, own)
    return read(name, own, timeout=timeout)


def read_or_empty(name: str, env: Mapping[str, str] | None = None, *, timeout: float = 20) -> str:
    """Like `read` but `''` when it cannot be had (for a caller that has its own refusal)."""
    try:
        return read(name, env, timeout=timeout)
    except SecretError:
        return ""


def shell_get(name: str, env: Mapping[str, str] | None = None) -> str:
    """A shell fragment that prints the secret on stdout, for a generated (reviewed) script."""
    _check_name(name)
    if cmd := configured_cmd(env):
        return f"{cmd} {shlex.quote(name)}"
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return (
        f"PYTHONPATH={shlex.quote(root)} {shlex.quote(sys.executable)}"
        f" -m cct.secretprov {shlex.quote(name)}"
    )


def main(argv: list[str]) -> int:
    """`python -m cct.secretprov NAME`: print the value (the plan scripts' fallback)."""
    if len(argv) != 1:
        sys.stderr.write("usage: python -m cct.secretprov NAME\n")
        return 2
    try:
        sys.stdout.write(read(argv[0]) + "\n")
    except SecretError as exc:
        sys.stderr.write(f"cct: {exc}\n")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
