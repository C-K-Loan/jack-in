"""`cct send --async` / `--status <id>`: a send that returns its message id at once (#99).

    cct send --async [flags] <target> <msg>   print the message id, return 0 immediately; the
                                              real send runs detached and records into the
                                              turn ledger (sendledger) under that id
    cct send --status <id> [--json] [--wait S]  read the ledger record; --wait blocks (on the
                                              file's own change event, not a poll) until the
                                              send has finished or S seconds pass

`--status` exits with the rc the send itself returned (0 confirmed, 5 delivered-unconfirmed, ...);
9 (QUEUED) while it is still in flight (accepted, not finished: do not re-send); 3 also when the
send died before its message could leave (nothing was typed: re-send it); 1 for an id that is not a
ledger id here. The async child is `cct send --_async-run <id> ...`: internal.
"""

from __future__ import annotations

import json
import sys
import time
from typing import TYPE_CHECKING, Any

from . import fswatch, sendledger
from .errors import EXIT_FAILED, EXIT_OK, EXIT_QUEUED, EXIT_UNCONFIRMED, CctError, usage

if TYPE_CHECKING:
    from collections.abc import Callable

    from .config import Config

__all__ = ["handed_tree", "launch", "run_child", "run_recorded", "status", "take"]


def take(argv: list[str]) -> tuple[str, str, list[str]]:
    """Split the async verbs out of a send argv -> (mode, id, remaining argv).

    mode is "" (an ordinary send), "async", "status" or "child". Only flags BEFORE the `--`
    terminator are read, so a message body that says "--async" is still a message.
    """
    head, sep, tail = [], "", []
    for i, a in enumerate(argv):
        if a == "--":
            head, sep, tail = argv[:i], "--", argv[i + 1 :]
            break
    else:
        head = list(argv)
    mode, mid, out = "", "", []
    i = 0
    while i < len(head):
        a = head[i]
        if a == "--async":
            mode = "async"
        elif a in ("--status", "--_async-run"):
            if i + 1 >= len(head):
                raise usage(f"cct send: {a} needs a message id")
            mode, mid = ("status" if a == "--status" else "child"), head[i + 1]
            i += 1
        else:
            out.append(a)
        i += 1
    return mode, mid, [*out, *([sep] if sep else []), *tail]


def _own_name(cfg: Config, args: list[str], env: dict[str, str]) -> list[str]:
    """`args` for the detached child, with an agent's claim to be the human replaced by its name.

    The child has no agent above it, so the rule of `messaging.resolved_sender_prov` has to be
    applied HERE, where the process tree still names the caller (`unknown-agent` when it only
    says "not the human"). `env` is changed in place.
    """
    from . import provenance
    from .cli import SEND_VALUE_FLAGS
    from .display import claims_human
    from .resolve import World

    # the same walk as `cli._parse_send_flags`, value flags included: in `--file -- --from X` the
    # `--` is a file name and `--from` is still a flag
    at, i = set(), 0
    while i < len(args) - 1 and args[i] != "--":
        if args[i] == "--from" and claims_human(cfg, args[i + 1]):
            at.add(i + 1)
        i += 2 if args[i] in SEND_VALUE_FLAGS else 1
    inherited = claims_human(cfg, env.get("CCT_SEND_ORIGIN", ""))
    if not at and not inherited:
        return args
    me = provenance.gather(cfg, World(cfg)).ancestry_name or provenance.kernel_agent(cfg)
    if not me:
        return args
    if inherited:
        env["CCT_SEND_ORIGIN"] = me
    return [me if i in at else a for i, a in enumerate(args)]


def handed_tree(argv: list[str]) -> tuple[str, list[str]]:
    """``(session, argv)`` of the detached child: `launch` puts the pair first, and only there."""
    if argv[:1] == ["--_tree"]:
        return argv[1], argv[2:]
    return "", argv


def launch(cfg: Config, argv: list[str]) -> int:
    """Mint the id, record it queued, start the detached send, print the id."""
    from . import lifecycle, provenance
    from .resolve import World

    as_json = "--json" in argv
    args = [a for a in argv if a != "--json"]
    if not args:
        raise usage("cct send --async: usage: cct send --async [flags] <target> <msg...>")
    if "--_tree" in args[: args.index("--") if "--" in args else len(args)]:
        raise usage("cct send --async: --_tree is internal; cct names the sending session itself")
    env = cfg.child_env()
    args = _own_name(cfg, args, env)
    mid = sendledger.plan()
    sendledger.unplan()  # the CHILD claims it; this process must not
    sendledger.queued(cfg, mid)
    # the child is detached, so its own process tree names nobody: hand it this one's answer
    tree = provenance.tree_name(cfg, World(cfg))
    argv_child = [*lifecycle.helper_argv(), "send", "--_async-run", mid, "--_tree", tree, *args]
    lifecycle._spawn_detached(argv_child, env)  # noqa: SLF001 — the one detach helper
    print(json.dumps({"id": mid}) if as_json else mid)
    return EXIT_OK


def run_recorded(cfg: Config, mid: str, fn: Callable[[], int], *, create: bool = False) -> int:
    """Run the send with `mid` as its ledger id and record the rc the caller will see."""
    sendledger.plan(mid)
    # W3: the record starts as a FAILURE and becomes the caller's rc only on return; a send that
    # died of anything but a CctError used to be recorded rc 0, "delivered".
    rc, note = None, "died before an rc"
    try:
        with sendledger.wrapped():
            rc, note = fn(), ""
    except CctError as e:
        # others read the record: never the suggestions, which were for this caller
        rc, note = e.exit_code, str(getattr(e, "brief", e))
        raise
    finally:
        if rc is None:  # rc 3 says "send it again": only while the message cannot have left
            rc = EXIT_UNCONFIRMED if sendledger.past_queued(cfg, mid) else EXIT_FAILED
        sendledger.unplan()
        sendledger.finish(cfg, mid, rc, note, create=create)
    return rc


def run_child(cfg: Config, mid: str, fn: Callable[[], int]) -> int:
    """The detached half of --async: a refusal is an rc in the ledger, not a crash."""
    if not sendledger.valid_id(mid):
        raise usage(f"cct send: bad message id {mid!r}")
    # written by the child itself, before it opens the row: the record keeps one writer
    if not sendledger.started(cfg, mid):
        note = f"the record of message {mid} has already ended or cannot be written: nothing sent"
        print(f"cct send: {note}", file=sys.stderr)
        sendledger.finish(cfg, mid, EXIT_FAILED, note)  # a record that has ended keeps its rc
        return EXIT_FAILED
    try:
        with sendledger.child(mid):
            return run_recorded(cfg, mid, fn, create=True)
    except CctError as e:
        print(f"cct send: {e}", file=sys.stderr)
        return e.exit_code


def _render(rec: dict[str, Any]) -> str:
    keys = ("to", "outcome", "rc", "verify", "latency_ms", "receipt_ms")
    bits = [f"{rec['id']}  {rec.get('state', '?')}", *(f"{k}={rec[k]}" for k in keys if k in rec)]
    if "replay" in rec:  # what happened to the message after the sender had its answer
        bits.append(f"replay={rec['replay'].get('outcome', 'entered')}")
    return "  ".join(bits)


def status(cfg: Config, mid: str, rest: list[str]) -> int:
    """Print the ledger record for `mid`; the exit code is the send's own (see module doc)."""
    wait = 0.0
    if "--wait" in rest:
        i = rest.index("--wait")
        try:
            wait = float(rest[i + 1])
        except (IndexError, ValueError):
            raise usage("cct send --status: --wait needs a number of seconds") from None
    rec = sendledger.settle(cfg, mid)
    if rec is None:
        raise usage(f"cct send --status: no send '{mid}' in {cfg.cct_dir}/sends")
    deadline = time.monotonic() + wait
    watch = fswatch.Watch(sendledger.path(cfg, mid))
    try:
        while rec.get("state") != "done" and time.monotonic() < deadline:
            watch.wait(min(0.5, max(0.0, deadline - time.monotonic())))
            rec = sendledger.settle(cfg, mid) or rec
    finally:
        watch.close()
    print(json.dumps(rec, sort_keys=True) if "--json" in rest else _render(rec))
    if rec.get("state") == "done" and "rc" in rec:
        return int(rec["rc"])
    return EXIT_QUEUED
