"""`--dedup-key`: a retried `cct send` / `cct broadcast` is typed once.

One small file per (sender, key) under `<cct_dir>/send-keys/`. The sender is the session the
process tree proves, never a `--from` claim, so nobody can use up another agent's key. The file
is written BEFORE the send starts. A verdict that must not be retried (rc 0, 5, 8, 9) is kept
for `TTL_S`; any other one releases the key. While the first attempt runs, the same key answers
rc 12: ask again.

A send marks its claim (`handed`) just before the first step that hands the message on: the
outbox row, the on-wake park, the pane-less store, the hop to another host. A sender that died
without a verdict is taken over by the retry if it never got that far, else answered rc 5.

The CLI is the only writer; the MCP tools pass the key through.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import sys
import threading
import time
from typing import TYPE_CHECKING, Any

from . import privdirs
from .errors import (
    EXIT_HELD,
    EXIT_IN_PROGRESS,
    EXIT_OK,
    EXIT_QUEUED,
    EXIT_UNCONFIRMED,
    CctError,
    usage,
)
from .jsonio import read_json, write_json_atomic
from .procutil import pid_alive, proc_start

if TYPE_CHECKING:
    from collections.abc import Callable

    from .config import Config
    from .resolve import World

__all__ = [
    "DUPLICATE",
    "OUTCOMES",
    "PARKED",
    "QUEUED",
    "STORED",
    "TTL_S",
    "UNVERIFIED",
    "check",
    "handed",
    "once",
    "owner",
    "retryable",
    "saw",
]

DUPLICATE = "DUPLICATE-NOT-TYPED"  # on the stderr line of every send answered from a record
TTL_S = 24 * 3600.0
UNVERIFIED = "ended without a verdict"
# What an rc 0 really was, in the words `send` prints: (words, status, delivered). A replay
# prints the first send's words again, so it can never read as a fresh delivery.
QUEUED = "DELIVERED-QUEUED"
PARKED = "PARKED on-wake (not delivered"
STORED = "message STORED in its inbox"
OUTCOMES = ((QUEUED, "queued", True), (PARKED, "parked", False), (STORED, "stored", False))
_seen = threading.local()  # per thread: a broadcast runs one send per thread
_KEY_MAX = 200
_KEEP = (EXIT_OK, EXIT_UNCONFIRMED, EXIT_HELD, EXIT_QUEUED)  # verdicts nobody may retry
_UNKNOWN_SENDER = "unknown-agent"


def retryable(rc: int) -> bool:
    """May the same message be sent again after `rc`? Never when it landed or is queued."""
    return rc not in _KEEP


def saw(printed: str) -> None:
    """The send path reports the outcome words it prints; the first of a send wins."""
    if not getattr(_seen, "mark", ""):
        _seen.mark = next((mark for mark, _, _ in OUTCOMES if mark in printed), "")


def check(key: str) -> None:
    """Refuse a key that cannot protect anything: empty, flag-shaped, unprintable."""
    if not key or len(key) > _KEY_MAX or key.startswith("-") or not key.isprintable():
        raise usage(
            f"cct: --dedup-key needs 1 to {_KEY_MAX} printable characters, not starting with '-' "
            f"(got {key[:40]!r}); nothing was sent"
        )


def owner(cfg: Config, world: World, claim: str = "", tree: str = "") -> str:
    """Whose keys this process uses: the session its process tree proves, whatever it claims.

    A name that is only seen (the kernel's word, or `tree`: the session `cct send --async` handed
    to its detached child) keeps two callers with one claimed name apart, but proves nothing, so
    it has a name space of its own. Only a caller nothing places (a human shell, a shared-daemon
    agent) is known by its claim, in a third one.

    The handed name goes first: the child still has its parent's pane above it until the parent
    has exited, so asking the tree first would file one key in two places, depending on timing.
    """
    from . import messaging, provenance

    if tree and tree != _UNKNOWN_SENDER:
        return f"seen:{tree}"
    if proven := provenance.proven_name(cfg, world):
        return f"tree:{proven}"
    seen = provenance.kernel_agent(cfg)
    if seen and seen != _UNKNOWN_SENDER:
        return f"seen:{seen}"
    name = messaging.resolved_sender(cfg, world, claim)
    if name == _UNKNOWN_SENDER:
        raise usage(
            "cct: --dedup-key needs a known sender, because keys are kept per sender; pass "
            "--from <your name> (or set CCT_SEND_ORIGIN); nothing was sent"
        )
    return f"claim:{name}"


def handed() -> None:
    """The keyed send of this thread is about to hand its message on: a retry must not."""
    path = getattr(_seen, "claim", "")
    rec = read_json(path) if path else None
    if isinstance(rec, dict):
        with contextlib.suppress(OSError):
            write_json_atomic(path, {**rec, "handed": True})


def _root(cfg: Config) -> str:
    return os.path.join(cfg.cct_dir, "send-keys")


def _digest(parts: list[str]) -> str:
    return hashlib.sha256(json.dumps(parts).encode("utf-8", "surrogatepass")).hexdigest()


def _alive(rec: dict[str, Any]) -> bool:
    """Is the sender of this claim still running (not merely another process with its pid)?"""
    return pid_alive(rec["pid"]) and rec["start"] == proc_start(rec["pid"])


def _read(path: str, now: float) -> dict[str, Any] | None:
    """The unexpired record at `path`; None when absent, expired or not one of ours."""
    rec = read_json(path)
    if not isinstance(rec, dict) or not isinstance(rec.get("t"), float):
        return None
    return rec if now - rec["t"] < TTL_S else None


def _abandoned(rec: dict[str, Any]) -> bool:
    """True when a dead claim never handed anything on: the retry takes the key over."""
    return "rc" not in rec and not rec["handed"] and not _alive(rec)


def _prune(root: str, now: float) -> None:
    """Drop expired records, at most once an hour."""
    stamp = os.path.join(root, ".pruned")
    with contextlib.suppress(FileNotFoundError):
        if now - os.stat(stamp).st_mtime < 3600:
            return
    for ent in os.scandir(root):
        if ent.name.endswith(".json") and now - ent.stat().st_mtime >= TTL_S:
            os.unlink(ent.path)
    with open(stamp, "w"):
        pass


def _claim(cfg: Config, path: str, mine: dict[str, Any]) -> dict[str, Any] | None:
    """Take the key (None), or return the record of the send that already holds it."""
    root = _root(cfg)
    privdirs.makedirs(root)
    with open(os.path.join(root, ".lock"), "a") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        _prune(root, mine["t"])
        prior = _read(path, mine["t"])
        if prior is not None and not _abandoned(prior):
            return prior
        write_json_atomic(path, mine)
    return None


def _settle(path: str, mine: dict[str, Any], rc: int) -> None:
    """Keep a verdict that must not be retried; release the key for every other one."""
    with contextlib.suppress(OSError):
        if retryable(rc):
            os.unlink(path)
            return
        write_json_atomic(path, {**mine, "rc": rc, "mark": _seen.mark, "t": time.time()})


def _answer(prior: dict[str, Any], fp: str, key: str, target: str) -> int:
    """The rc of a send that is not typed because `prior` holds its key."""
    if prior.get("fp") != fp:
        raise usage(
            f"cct send: --dedup-key {key!r} was already used for a different message; nothing "
            f"was sent"
        )
    if "rc" in prior:
        rc = int(prior["rc"])
        why = "an earlier send with this key already reached it"
        if prior.get("mark"):
            why += f": {prior['mark']}"
    elif _alive(prior):
        rc, why = (
            EXIT_IN_PROGRESS,
            "an earlier send with this key is still in progress; retry later with the SAME key",
        )
    else:
        rc, why = (
            EXIT_UNCONFIRMED,
            f"an earlier send with this key {UNVERIFIED} and may have been delivered "
            f"(cct peek {target}); send again only with a new key if it did not arrive",
        )
    print(
        f"cct send: {DUPLICATE} to '{target}' (--dedup-key {key!r}, rc {rc}): {why}",
        file=sys.stderr,
    )
    return rc


def once(
    cfg: Config,
    run: Callable[[], int],
    *,
    sender: str,
    key: str,
    target: str,
    msg: str,
    scope: str = "",
) -> tuple[int, bool]:
    """Run the send unless its key already covers it -> (rc, True when nothing was typed).

    `sender` comes from `owner`. `scope` separates the members of one broadcast, which share
    a key.
    """
    check(key)
    path = os.path.join(_root(cfg), _digest([sender, key, scope]) + ".json")
    fp = _digest([target, msg])
    pid = os.getpid()
    mine = {"fp": fp, "pid": pid, "start": proc_start(pid), "handed": False, "t": time.time()}
    try:
        prior = _claim(cfg, path, mine)
    except OSError as e:
        print(
            f"cct send: --dedup-key {key!r} could not be recorded ({type(e).__name__}: {e}); "
            f"sending anyway, a retry is NOT protected",
            file=sys.stderr,
        )
        return run(), False
    if prior is not None:
        return _answer(prior, fp, key, target), True
    _seen.mark, _seen.claim = "", path
    try:
        rc = run()
    except CctError as e:
        _settle(path, mine, e.exit_code)
        raise
    finally:
        _seen.claim = ""
    _settle(path, mine, rc)
    return rc, False
