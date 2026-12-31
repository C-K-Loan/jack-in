"""`cct _batch-recv <nonce> <json>`: deliver a batch of relayed sends inside ONE process (M24f).

The sender's batch used to be a POSIX-sh script that started one `cct send` process per row; the
remaining ~0.21 s per row was that process start (interpreter + imports), not the typing. This
verb runs the same `cmd_send` per row, in order, in the one process the ssh hop already started.

Per row it is exactly what the script did: the row's env prefix (`CCT_SEND_ID`, `CCT_ROUTED`, ...)
is applied for that row, so the receiver's claim / seen-id dedupe (cct/netoutbox.py) applies
unchanged; the output is framed `@@<nonce> <id> <rc>` + the row's merged stdout/stderr; and the
per-target latch is kept: once a row to a target ends with an rc that is neither delivered
(0/5/8) nor a permanent usage refusal (1), that target's later rows are reported `skip` and not
run. The sender parses the stream with the same `_batch_parse` as for the script.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import traceback
from typing import TYPE_CHECKING, Any

from .errors import EXIT_FAILED, EXIT_OK, CctError, usage

if TYPE_CHECKING:
    from .config import Config

__all__ = ["run"]

_KEEP_GOING = (0, 1, 5, 8)  # rc values after which a target's later rows still run


def _send_one(args: list[str], env: dict[str, str]) -> tuple[int, str]:
    """One row's `cct send`: (rc, merged output), with the row's env prefix in force."""
    from .cli import cmd_send
    from .config import Config

    saved = dict(os.environ)
    os.environ.update(env)
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            try:
                # the env a fresh `cct send` process would have started with; an unreadable
                # profile refuses THIS row (it stays queued on the sender), not the batch
                rc = cmd_send(Config.from_env(), args)
            except CctError as e:
                print(e)
                rc = e.exit_code
            except OSError as e:
                print(f"cct: filesystem error ({e.strerror or e}) — check CCT_DIR permissions")
                rc = EXIT_FAILED
            except Exception:  # noqa: BLE001 - one bad row must not end the batch
                traceback.print_exc()
                rc = EXIT_FAILED
    finally:
        os.environ.clear()
        os.environ.update(saved)
    return rc, buf.getvalue().rstrip("\n")


def run(_cfg: Config, argv: list[str]) -> int:
    """`_batch-recv <nonce> <json rows>`: write one frame per row to stdout, in row order."""
    if len(argv) != 2:
        raise usage("cct _batch-recv <nonce> <json>")
    nonce = argv[0]
    try:
        rows: list[dict[str, Any]] = json.loads(argv[1])
    except ValueError:
        raise usage("cct _batch-recv: the rows are not JSON") from None
    latched: set[str] = set()
    for row in rows:
        mark = f"@@{nonce} {row['id']}"
        if row["name"] in latched:
            sys.stdout.write(f"{mark} skip\n")
        else:
            rc, out = _send_one(list(row["args"]), dict(row["env"]))
            sys.stdout.write(f"{mark} {rc}\n{out}\n")
            if rc not in _KEEP_GOING:
                latched.add(row["name"])
        sys.stdout.flush()  # a frame the sender can read even if a later row wedges
    return EXIT_OK
