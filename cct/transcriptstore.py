"""Bounded, streaming backup transport: one process/SSH connection for an entire scan.

A backup only appends. `copies` and `remove` serve `cct transcripts purge`: they act on the named
file and its older generations, never on a directory tree or through a symlink. Protocol headers
are JSON lines; bodies have an exact byte count. Interrupted bodies remain on disk, fsynced, and
are re-probed before the next append.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from typing import IO, TYPE_CHECKING, Any, cast

from . import privdirs
from .errors import EXIT_BLOCKED, EXIT_FAILED, CctError, failed, usage

if TYPE_CHECKING:
    from .config import Config

CHUNK = 1 << 20
EMPTY_SHA = hashlib.sha256(b"").hexdigest()


class ShortReadError(CctError):
    """A stream ended before the bytes it was asked for; the caller knows which side it was."""


def digest(fh: IO[bytes], size: int) -> str:
    """Hash exactly a snapshot prefix, failing on truncation."""
    h = hashlib.sha256()
    left = size
    while left:
        part = fh.read(min(left, CHUNK))
        if not part:
            raise ShortReadError("cct transcripts: file shortened during hashing", EXIT_FAILED)
        h.update(part)
        left -= len(part)
    return h.hexdigest()


def copy_bytes(src: IO[bytes], dst: IO[bytes], size: int) -> None:
    """Stream a bounded body, retaining partial bytes on interruption."""
    left = size
    while left:
        part = src.read(min(left, CHUNK))
        if not part:
            raise ShortReadError(
                "cct transcripts: interrupted copy; partial backup retained for resume", EXIT_FAILED
            )
        dst.write(part)
        left -= len(part)
    dst.flush()


def low_priority(cfg: Config) -> None:
    """Yield CPU and Linux IO scheduling priority for this worker."""
    os.nice(10)
    ionice = shutil.which("ionice", path=cfg.env.get("PATH", ""))
    if ionice:
        # rc ignored on purpose: ionice is a
        # courtesy to other processes; failing leaves normal priority
        subprocess.run(
            [ionice, "-c", "3", "-p", str(os.getpid())],
            env=cfg.child_env(),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )


def split_location(location: str) -> tuple[str, str]:
    """Parse an absolute local path or SSH alias plus absolute path."""
    host, sep, root = location.partition(":")
    if not sep:
        host, root = "", location
    if not os.path.isabs(root):
        raise usage("cct transcripts: backup location must have an absolute path")
    return host, root


def _path(root: str, relative: str) -> str:
    path = os.path.realpath(os.path.join(root, relative))
    if os.path.isabs(relative) or not path.startswith(os.path.realpath(root) + os.sep):
        raise usage("cct transcripts: backup path escapes its root")
    return path


GENERATIONS = ".generations"


def source_path(relative: str) -> str:
    """`relative` without its `.generations/<id>/` part: the same for every copy of one file."""
    folder, name = os.path.split(relative)
    marker = os.path.dirname(folder)
    if os.path.basename(marker) == GENERATIONS:
        folder = os.path.dirname(marker)
    return os.path.join(folder, name)


def _entry(root: str, relative: str) -> str:
    """The directory entry itself (a symlink is not followed), its folder checked by `_path`."""
    folder, name = os.path.split(relative)
    return os.path.join(_path(root, folder), name)


def copies(root: str, relative: str) -> list[tuple[str, int]]:
    """(path under `root`, bytes) of every copy of one backed-up file, all generations.

    A missing root is a failure, not "no copies": an unmounted disk must not read as purged.
    """
    if not os.path.isdir(root):
        raise failed(f"cct transcripts: backup destination {root} is not there")
    folder, name = os.path.split(source_path(relative))
    gens = os.path.join(_path(root, folder), GENERATIONS)
    ids = sorted(os.listdir(gens)) if os.path.isdir(gens) else []
    out = []
    for rel in [os.path.join(folder, name), *(f"{folder}/{GENERATIONS}/{g}/{name}" for g in ids)]:
        entry = _entry(root, rel)
        if os.path.lexists(entry):
            out.append((rel, os.lstat(entry).st_size))
    return out


APPLY_OFF = "purge --apply is switched off: nothing is purged or deleted (rule of 12-26)"


def refuse_delete() -> None:
    """Refuse, always: nothing is purged or deleted (rule of 12-26). No setting or caller opens it.

    First line of every function that removes something for `cct transcripts purge --apply`.
    """
    raise CctError(
        f"cct transcripts purge: {APPLY_OFF}",
        EXIT_BLOCKED,
    )


def remove(root: str, relative: str) -> None:
    """Unlink one copy, and its generation folder once that is empty."""
    refuse_delete()  # the `remove` verb of the ssh worker comes here too
    entry = _entry(root, relative)
    os.unlink(entry)
    folder = os.path.dirname(entry)
    if os.path.basename(os.path.dirname(folder)) == GENERATIONS and not os.listdir(folder):
        os.rmdir(folder)


def _reply(out: IO[bytes], row: dict[str, Any]) -> None:
    out.write(json.dumps(row).encode() + b"\n")
    out.flush()


def serve(root: str, src: IO[bytes], out: IO[bytes]) -> None:
    """Serve an authenticated user's stream; root containment also checks existing symlinks."""
    for line in src:
        req = json.loads(line)
        op = req["op"]
        if op == "copies":
            _reply(out, {"copies": copies(root, req["path"])})
            continue
        if op == "remove":
            remove(root, req["path"])
            _reply(out, {"done": True})
            continue
        path = _path(root, req["path"])
        if op == "probe":
            try:
                with open(path, "rb") as fh:
                    size = os.fstat(fh.fileno()).st_size
                    sha = digest(fh, size) if req["hash"] else ""
            except FileNotFoundError:
                size, sha = 0, EMPTY_SHA
            _reply(out, {"size": size, "sha256": sha})
        elif op == "append":
            privdirs.makedirs(os.path.dirname(path), 0o700)
            # No truncation, including offset zero. A partial copy is the next run's prefix.
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "ab") as fh:
                if os.fstat(fh.fileno()).st_size != req["offset"]:
                    raise failed("cct transcripts: backup offset changed; retry backup")
                _reply(out, {"ready": True})
                try:
                    copy_bytes(src, fh, req["size"])
                finally:
                    fh.flush()
                    os.fsync(fh.fileno())
            _reply(out, {"done": True})
        elif op == "read":
            with open(path, "rb") as fh:
                if digest(fh, req["size"]) != req["sha256"]:
                    raise failed("cct transcripts: backup checksum mismatch; refusing restore")
                fh.seek(0)
                _reply(out, {"ready": True})
                copy_bytes(fh, out, req["size"])
        else:
            raise usage("cct transcripts: unknown store protocol operation")


class Store:
    """A persistent worker; neither whole transcripts nor network bodies enter memory."""

    def __init__(self, cfg: Config, location: str) -> None:
        """Open a local child or one SSH stream."""
        self.cfg = cfg
        self.location = location
        self._open()

    def _open(self) -> None:
        from . import remote
        from .lifecycle import cct_bin

        cfg = self.cfg
        host, self.root = split_location(self.location)
        args = ["_transcript-store", "--root", self.root]
        argv = (
            remote.ssh_argv(cfg, host, args)
            if host and host not in ("local", cfg.host_label)
            else [sys.executable, cct_bin(), *args]
        )
        self.proc = subprocess.Popen(
            argv, env=cfg.child_env(), stdin=subprocess.PIPE, stdout=subprocess.PIPE
        )
        self.src = cast("IO[bytes]", self.proc.stdout)
        self.out = cast("IO[bytes]", self.proc.stdin)

    def __enter__(self) -> Store:  # noqa: PYI034 -- Python 3.9 has no typing.Self
        """Keep this worker for the scan."""
        return self

    def __exit__(self, *exc: object) -> None:
        """Close the stream and reap the worker."""
        self._close()

    def _close(self) -> None:
        self.out.close()
        self.src.close()
        self.proc.wait()

    def request(self, op: str, path: str, **args: Any) -> dict[str, Any]:
        """Send a protocol header and wait for its reply."""
        _reply(self.out, {"op": op, "path": path, **args})
        return self.answer()

    def answer(self) -> dict[str, Any]:
        """Read an acknowledgement or fail when the worker exited."""
        line = self.src.readline()
        if not line:
            raise failed("cct transcripts: backup worker stopped; partial copy retained; retry")
        row: dict[str, Any] = json.loads(line)
        return row

    def probe(self, path: str, *, hashed: bool = True) -> dict[str, Any]:
        """Get the actual destination prefix, including interrupted bytes."""
        return self.request("probe", path, hash=hashed)

    def copies(self, path: str) -> list[tuple[str, int]]:
        """List every copy of one file on the destination (`copies` there)."""
        return [(str(p), int(n)) for p, n in self.request("copies", path)["copies"]]

    def remove(self, path: str) -> None:
        """Unlink one copy on the destination."""
        refuse_delete()  # here too: the worker over there may be an older cct
        self.request("remove", path)

    def append(self, path: str, fh: IO[bytes], offset: int, size: int) -> None:
        """Append a tail after acceptance of its expected offset."""
        self.request("append", path, offset=offset, size=size)
        try:
            copy_bytes(fh, self.out, size)
        except ShortReadError:
            # the worker still waits for the rest of the body: only a new one is in step again
            self._close()
            self._open()
            raise
        self.answer()

    def restore(self, path: str, fh: IO[bytes], size: int, sha: str) -> None:
        """Fetch a verified committed prefix, ignoring later appended bytes."""
        self.request("read", path, size=size, sha256=sha)
        copy_bytes(self.src, fh, size)
