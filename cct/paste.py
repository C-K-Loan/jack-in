"""`cct paste` (#83): hand a clipboard image (or a file) to a session, local or remote.

The explicit twin of the native Ctrl+V path in clip.py, for when there is no attached pane to
press Ctrl+V in (an agent, a script, a phone). It runs where the image is:

  1. the image comes from this host's clipboard (wl-paste / xclip), or from `--file <path>`;
  2. it is saved under CCT_DIR/img (pruned by age, so the dir cannot grow without bound);
  3. a remote target gets the file copied over (scp) to the same dir on that host;
  4. the session is told the PATH through the ordinary send path, so the relay, the sender
     attribution and the rc ladder are exactly `cct send`'s. Claude reads image paths natively.

The relay is never bypassed: delivery is `cct send`, only the file copy is out of band.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from . import clip, names, privdirs, remote
from .errors import failed, usage

if TYPE_CHECKING:
    from .config import Config

__all__ = ["IMG_DIR", "PRUNE_DAYS", "cmd_paste", "prune"]

IMG_DIR = "img"
PRUNE_DAYS = 30
IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp")
COPY_TIMEOUT = 60.0
USAGE = (
    'cct: usage: cct paste <name|host:name> ["caption"]  |  '
    'cct paste --file <path> <name|host:name> ["caption"]  |  cct paste --install'
)

Send = Callable[[list[str]], int]
Runner = Callable[..., Any]


def prune(directory: str, *, now: float, days: int = PRUNE_DAYS) -> int:
    """Delete regular files in `directory` older than `days`; returns how many went."""
    gone = 0
    for entry in os.listdir(directory):
        path = os.path.join(directory, entry)
        if os.path.isfile(path) and now - os.path.getmtime(path) > days * 86400:
            os.unlink(path)
            gone += 1
    return gone


def _clipboard_png(cfg: Config, run: Runner, which: Callable[[str], str | None]) -> bytes:
    gui = clip.gui_env(cfg.env)
    argv = clip._reader_argv(gui, clip.Request("image", "image/png"), which)  # noqa: SLF001
    if argv is None:
        raise failed(
            "cct paste: no clipboard tool here (needs wl-paste or xclip and a graphical "
            "session) — run it on the workstation, or use --file <path>"
        )
    try:
        r = run(argv, capture_output=True, timeout=clip.LOCAL_TIMEOUT, check=False,
                env={**cfg.child_env(), **gui})  # fmt: skip
    except subprocess.TimeoutExpired:
        raise failed("cct paste: the clipboard tool timed out") from None
    if r.returncode != 0 or not r.stdout:
        raise failed("cct paste: no image in the clipboard (copy a screenshot first)")
    return bytes(r.stdout)


def _save(cfg: Config, target: str, data: bytes, ext: str, now: float) -> str:
    directory = os.path.join(cfg.cct_dir, IMG_DIR)
    privdirs.makedirs(directory, 0o700)
    prune(directory, now=now)
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(now))
    tag = re.sub(r"[^A-Za-z0-9._-]+", "-", names.slug(target)).strip("-") or "paste"
    path = os.path.join(directory, f"{stamp}-{tag}{ext}")
    with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as fh:
        fh.write(data)
    return path


def _push(cfg: Config, host: str, path: str, run: Runner) -> str:
    """Copy `path` to `host`'s CCT_DIR/img (scp); returns the absolute REMOTE path."""
    base = remote._ssh_base(cfg)  # noqa: SLF001 -- same BatchMode/timeout rules as every hop
    prep = f"mkdir -p ~/.cct/{IMG_DIR} && cd ~/.cct/{IMG_DIR} && pwd"
    prep += f" && find . -maxdepth 1 -type f -mtime +{PRUNE_DAYS} -delete"
    try:
        r = run([*base, host, prep], capture_output=True, text=True, stdin=subprocess.DEVNULL,
                timeout=COPY_TIMEOUT, check=False)  # fmt: skip
        rdir = r.stdout.splitlines()[0] if r.returncode == 0 and r.stdout.strip() else ""
        if not rdir:
            raise failed(
                f"cct paste: cannot prepare ~/.cct/{IMG_DIR} on {host}: {r.stderr.strip()}"
            )
        dest = f"{rdir}/{os.path.basename(path)}"
        scp = [
            "scp", "-q", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5",
            path, f"{host}:{dest}",
        ]  # fmt: skip
        c = run(scp, capture_output=True, text=True, stdin=subprocess.DEVNULL,
                timeout=COPY_TIMEOUT, check=False)  # fmt: skip
    except subprocess.TimeoutExpired:
        raise failed(f"cct paste: {host} did not take the file within {COPY_TIMEOUT:g}s") from None
    if c.returncode != 0:
        raise failed(f"cct paste: scp to {host} failed: {c.stderr.strip()}")
    return dest


def _resolve_target(cfg: Config, target: str) -> tuple[str, tuple[str, str] | None]:
    """The address the file must go to, as ``(target, (host, name) | None)``.

    `host:name` and its `@` alias are canonicalised, and a bare name that lives on a peer
    (where.reroute) is rewritten to `host:name`, so the file is pushed THERE.

    Before this, only a literal `host:name` pushed the file, and the other two forms sent the
    peer agent a path that exists only on this host (O5).
    """
    from . import where
    from .resolve import World

    addr = remote.parse_addr(cfg, target)
    if addr is None:
        routed = where.reroute(cfg, World(cfg), names.slug(target))
        if routed is not None:
            target = routed
            addr = remote.parse_target(routed)
    else:
        target = f"{addr[0]}:{addr[1]}"
    return target, addr


def cmd_paste(
    cfg: Config,
    argv: list[str],
    *,
    run: Runner = subprocess.run,
    send: Send | None = None,
    which: Callable[[str], str | None] = shutil.which,
    now: Callable[[], float] = time.time,
    out: Callable[[str], object] = print,
) -> int:
    """`cct paste <target> [caption]` | `--file <path> <target> [caption]` | `--install`."""
    args = list(argv)
    if args == ["--install"]:
        made = clip.install_user_shims(cfg)
        out("cct paste: " + (f"installed {', '.join(made)}" if made else "nothing to install"))
        return 0
    src = ""
    if args and args[0] == "--file":
        if len(args) < 3:
            raise usage(USAGE)
        src, args = args[1], args[2:]
    if not args or args[0].startswith("-"):
        raise usage(USAGE)
    target, caption = args[0], " ".join(args[1:])
    target, addr = _resolve_target(cfg, target)
    if src:
        ext = os.path.splitext(src)[1].lower()
        if ext not in IMAGE_EXTS or not os.path.isfile(src):
            raise usage(
                f"cct paste: --file wants an existing image ({'/'.join(IMAGE_EXTS)}): {src}"
            )
        with open(src, "rb") as fh:
            data = fh.read()
    else:
        ext, data = ".png", _clipboard_png(cfg, run, which)
    path = _save(cfg, target, data, ext, now())
    where = path
    if addr:
        where = _push(cfg, addr[0], path, run)
    msg = f"[image] {where}" + (f" — {caption}" if caption else "")
    if send is None:
        from . import cli

        def send(a: list[str]) -> int:
            return cli.cmd_send(cfg, a)

    return send([target, msg])
