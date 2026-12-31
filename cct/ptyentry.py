"""cct-17 — lean entry for the two long-lived PTY processes (`pty-host`, `_pty-holder`).

Every PTY session keeps a face (`pty-host`) and a holder (`_pty-holder`) alive for its whole life,
so what they import is paid ~2x per session x every session, idle or not. Entering through
`cct.cli` pulls in 100+ modules (lifecycle, transcripts, remote, db, sqlite3, ...) the two never
use while idle: measured 23.3 MiB RSS for `import cct.cli` vs 18.8 for `import cct.ptyhost`
(python itself is 10.7). bin/cct hands these two verbs here FIRST.

`main()` only takes the well-formed shapes and returns None for everything else (--help, a
missing/dangling --cct-dir, a wrong arg count), so the full CLI still produces every refusal
message exactly as before. Behaviour on the taken path matches `cli.main` for these verbs:
the pinned --cct-dir, Config.from_env, CctError/OSError -> message + exit code. The one thing
skipped is `_revive_outbox`, a stat-and-maybe-restart that every other cct invocation runs.
"""

from __future__ import annotations

import os
import sys


def _holder_args(rest: list[str]) -> tuple[dict[str, str], str] | None:
    """(env with the pinned CCT_DIR, ident) for a well-formed `_pty-holder`, else None."""
    if "--cct-dir" not in rest:
        return None
    ci = rest.index("--cct-dir")
    if ci + 1 >= len(rest):
        return None
    env = {**os.environ, "CCT_DIR": rest[ci + 1]}
    rest = rest[:ci] + rest[ci + 2 :]
    return (env, rest[0]) if len(rest) == 1 else None


def main(argv: list[str]) -> int | None:  # noqa: PLR0911 one early return per outcome
    """Run `argv` (without argv[0]) as pty-host / _pty-holder, or return None = use cct.cli."""
    from .config import Config
    from .errors import EXIT_FAILED, CctError

    verb, rest = argv[0], argv[1:]
    env: dict[str, str] | None = None
    ident = ""
    if verb == "_pty-holder":
        held = _holder_args(rest)
        if held is None:
            return None
        env, ident = held
    elif verb != "pty-host" or rest[:1] in (["--help"], ["-h"]):
        return None
    from . import ptyhost

    try:
        cfg = Config.from_env(env)
        if verb == "_pty-holder":
            return ptyhost.run_holder(cfg, ident)
        return ptyhost.run_face(cfg, rest)
    except CctError as e:
        print(e, file=sys.stderr)
        return e.exit_code
    except OSError as e:
        print(
            f"cct: filesystem error ({e.strerror or e}) — check CCT_DIR permissions / mount",
            file=sys.stderr,
        )
        return EXIT_FAILED
    except KeyboardInterrupt:
        return 130
