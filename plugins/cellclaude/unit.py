"""The two user units of a cell's claude proxy, and how the key gets from the store to the proxy.

  cct-claude-key-<cell>.service   oneshot: reads the cell's OWN secret from the secret provider and
                                  writes it, 0600, into the operator's in-memory runtime folder
  cct-claude-<cell>.service       the proxy: systemd copies that file (`LoadCredential`), then the
                                  file is removed again, after a start, a stop and a failed start

The key is never in an environment, an argument or a log, and no copy stays on a disk. That only
the proxy's unit reads it is a RULE among the operator's own processes, not a wall: any of them can
ask the secret provider itself. The wall is the one between the cell (another Linux user, in a
container) and the host.

The proxy reads hostile bytes, so its unit hides the operator's logins from it. systemd leaves such
settings out without an error where it cannot make the file system namespace, so the proxy checks
for itself (`check_hidden`) and does not start when it can still read one of them.
"""

from __future__ import annotations

import contextlib
import glob
import os
import re
import stat
from typing import TYPE_CHECKING

from cct import isolation, privdirs, secretprov
from cct.errors import EXIT_FAILED, CctError

from . import proxy

if TYPE_CHECKING:
    from cct.config import Config

__all__ = ["check_hidden", "loaded_key", "secret_name", "store_key", "unit_texts"]

HIDE_KEY = "CCT_PLUGIN_CELLCLAUDE_HIDE"
RUN = f"/run/user/{os.getuid()}"  # what %t is in a user unit; memory, never a disk
_SLUG = re.compile(r"[a-z0-9](?:[a-z0-9_-]{0,62}[a-z0-9])?")
_KEY = re.compile(r"[!-~]{16,512}")  # one printable word: it cannot break out of its header
_PATH = re.compile(r"/[A-Za-z0-9._@+/-]+")
_LOGINS = (
    *(".claude*", ".codex", ".ssh", ".gnupg", ".netrc", ".aws", ".docker", ".kube", ".mozilla"),
    *(".git-credentials", ".password-store", ".local/share/opencode", ".local/share/keyrings"),
    *(".config/anthropic", ".config/gh", ".config/rclone", ".config/opencode"),
    *(".config/google-chrome", ".config/chromium"),
)
# ways to run or ask something outside the unit
_SOCKETS = ("bus", "systemd/private", "podman", "keyring", "gnupg", "cc-socks")
# a group like docker makes these a way to root; a socket can be used on a read-only mount too
_ROOT_SOCKETS = ("/run/docker.sock", "/run/podman", "/run/libvirt")


def slug_of(cfg: Config, org: str, fleet: str) -> str:
    """The cell's name for unit names, paths and the secret's name: a plain word, or refused."""
    slug = isolation.cell_name(cfg, org, fleet)
    if not fleet or not _SLUG.fullmatch(slug):
        raise CctError(
            f"cct sandbox-model: {slug!r} is not a plain fleet cell name (a-z, 0-9, - and _)",
            EXIT_FAILED,
        )
    return slug


def secret_name(slug: str) -> str:
    """Every cell has its own secret, so one key can be disabled without stopping the others."""
    return f"cellclaude_key_{slug}"


def _key_file(slug: str) -> str:
    return os.path.join(RUN, "cct-cellclaude", slug, "key")


def hidden(cfg: Config) -> list[str]:
    """What the proxy must not be able to read; the human adds the secret provider's own store."""
    paths = [p for name in _LOGINS for p in sorted(glob.glob(os.path.join(cfg.home, name)))]
    paths += [os.path.join(cfg.cct_dir, "secrets"), cfg.token_dir]
    paths += [os.path.join(RUN, name) for name in _SOCKETS]
    paths += _ROOT_SOCKETS
    if tmux := cfg.env.get("TMUX_TMPDIR"):  # else its socket is in /tmp: PrivateTmp covers that
        paths.append(os.path.join(tmux, f"tmux-{os.getuid()}"))
    paths += [p for p in (cfg.env.get(HIDE_KEY) or "").split(":") if p]
    for p in paths:
        if not _PATH.fullmatch(p):
            raise CctError(
                f"cct sandbox-model claude-unit: {p!r} is not a plain absolute path", EXIT_FAILED
            )
    return list(dict.fromkeys(paths))


def check_hidden(cfg: Config) -> None:
    """REFUSE to run where the operator's logins are in reach: the unit's hardening is not on."""
    paths = hidden(cfg)
    if not any(os.path.lexists(p) for p in paths):
        raise CctError(
            "cct sandbox-model claude-proxy: none of the hidden paths exists, so nothing shows"
            f" that the unit's hardening is on: name one in {HIDE_KEY}. Not starting",
            EXIT_FAILED,
        )
    for p in paths:
        if os.access(p, os.R_OK):
            raise CctError(
                f"cct sandbox-model claude-proxy: {p} is readable from here, so this is not the"
                " hardened unit, or it is older than that file: print it again with"
                " `cct sandbox-model claude-unit`. Not starting",
                EXIT_FAILED,
            )


def store_key(cfg: Config, org: str, fleet: str) -> int:
    """`cct sandbox-model claude-key`: secret provider -> the in-memory file, for the unit."""
    slug = slug_of(cfg, org, fleet)
    name, path = secret_name(slug), _key_file(slug)
    key = secretprov.read_or_empty(name, cfg.env)
    if not _KEY.fullmatch(key):
        raise CctError(f"cct sandbox-model claude-key: no usable secret {name}", EXIT_FAILED)
    try:
        for d in (os.path.dirname(os.path.dirname(path)), os.path.dirname(path)):
            privdirs.makedirs(d, 0o700)
            st = os.lstat(d)
            if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
                raise PermissionError
        tmp = f"{path}.new"
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)  # left by a run that was killed
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="ascii") as fh:
                fh.write(key)
            os.replace(tmp, path)
        except OSError:
            os.unlink(tmp)  # our own half-made copy of the key
            raise
    except OSError:
        raise CctError(
            f"cct sandbox-model claude-key: cannot write a private file at {path}", EXIT_FAILED
        ) from None
    return 0


def loaded_key() -> str:
    """The key as systemd handed it to this unit. There is no other source."""
    key, folder = "", os.environ.get("CREDENTIALS_DIRECTORY") or ""
    if folder:
        path = os.path.join(folder, "key")
        with contextlib.suppress(OSError, ValueError), open(path, encoding="ascii") as fh:
            key = fh.read(1024).strip()
    if not _KEY.fullmatch(key):
        raise CctError(
            "cct sandbox-model claude-proxy: no key from systemd: this runs only as its unit"
            " (`cct sandbox-model claude-unit <org> <fleet>` prints it)",
            EXIT_FAILED,
        )
    return key


def unit_texts(cfg: Config, org: str, fleet: str) -> dict[str, str]:
    """`{unit name: text}` for one cell. Printed only: a deploy installs them, never this code."""
    from cct.outboxtimer import _exe, _unit_arg

    slug = slug_of(cfg, org, fleet)
    sock = os.path.dirname(proxy.sock_path(cfg, org, fleet))
    base = f"%t/cct-cellclaude/{slug}"

    def verb(name: str) -> str:
        return " ".join(_unit_arg(a) for a in (_exe(cfg), "sandbox-model", name, org, fleet))

    # the same for both, so that the key unit is refused first and leaves no file behind
    limit = "StartLimitIntervalSec=60\nStartLimitBurst=5\n\n"
    env = f"Environment={_unit_arg('CCT_DIR=' + cfg.cct_dir)}\n"
    drop = f"/usr/bin/rm -f {base}/key {base}/key.new\n"
    rw = " ".join(_unit_arg(p) for p in (os.path.join(cfg.cct_dir, "egress"), sock))
    hide = "".join(f"InaccessiblePaths={_unit_arg('-' + p)}\n" for p in hidden(cfg))
    return {
        f"cct-claude-key-{slug}.service": (
            f"[Unit]\nDescription=cct: the model key of cell {slug}, into memory\n{limit}"
            f"[Service]\nType=oneshot\n{env}UMask=0077\nNoNewPrivileges=yes\n"
            f"TimeoutStartSec=60\nExecStart={verb('claude-key')}\n"
        ),
        f"cct-claude-{slug}.service": (
            f"[Unit]\nDescription=cct: the claude proxy of cell {slug} (unix socket, no TCP)\n"
            f"Requires=cct-claude-key-{slug}.service\nAfter=cct-claude-key-{slug}.service\n"
            f"{limit}"
            # exec, not simple: only then is the key copied before ExecStartPost removes the file
            f"[Service]\nType=exec\n{env}LoadCredential=key:{base}/key\n"
            f"ExecStart={verb('claude-proxy')}\nExecStartPost={drop}ExecStopPost={drop}"
            "Restart=on-failure\nRestartSec=5\nNice=5\nMemoryMax=2G\nTasksMax=128\n"
            "UMask=0077\nNoNewPrivileges=yes\nPrivateTmp=yes\nProtectSystem=strict\n"
            "RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6\n"
            f"ReadWritePaths={rw} -{base}\n{hide}\n"
            "[Install]\nWantedBy=default.target\n"
        ),
    }


def show(cfg: Config, org: str, fleet: str) -> int:
    """`cct sandbox-model claude-unit`: both units, to review and for a deploy to install."""
    slug = slug_of(cfg, org, fleet)
    print(f"# nothing is written or started. The key: secret {secret_name(slug)}")
    for name, text in unit_texts(cfg, org, fleet).items():
        print(f"# {name}\n{text}")
    return 0
