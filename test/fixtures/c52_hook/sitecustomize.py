"""Feature-52 protected-roots guard, installed at startup in EVERY CPython the runner spawns.

test_c52.runner_env() puts this directory on PYTHONPATH, so the runner, audit-ls-coverage.py
and the cct it calls all import it as `sitecustomize` before any consumer code runs. It reads
one env var, C52_PROTECTED (JSON): {"roots": {<abs root>: "rw" | "w"}, "read_ok": [<abs file>]}.
The harness's four protected roots are passed in: ~/.claude, ~/.cct and ~/.config/tracker are
"rw" (reads AND writes refused); ~/Agent is "w" (writes only refused), because the consumer
trees the runner imports from live there. Reads are os.listdir, os.scandir, glob.glob and open
for reading; writes are open for write/append/create, os.mkdir, os.rename and os.remove.
"read_ok" names exact files exempt from the read rule: the audit-ls-coverage.py script that
lives in ~/.cct (the interpreter's own open of its main script is an "open" event). A refused
event raises PermissionError and is recorded; at exit a process that recorded one prints them
to stderr and exits 3, whatever it was about to return. Inert when C52_PROTECTED is unset.
"""

import atexit
import json
import os
import sys

_CFG = json.loads(os.environ.get("C52_PROTECTED", "null"))
C52_GUARD = _CFG is not None
ROOTS = (_CFG or {}).get("roots", {})
READ_OK = set((_CFG or {}).get("read_ok", []))
READS = {"os.listdir", "os.scandir", "glob.glob"}
WRITES = {"os.mkdir", "os.rename", "os.remove"}
_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC
TOUCHED = []
_reported = []


def _is_write(event, args):
    if event in WRITES:
        return True
    if event != "open":
        return False
    mode, flags = args[1], args[2]
    if isinstance(mode, str):
        return any(c in mode for c in "wax+")
    return bool((flags or 0) & _WRITE_FLAGS)


def _audit(event, args):
    if (event not in READS | WRITES and event != "open") or not args:
        return
    if isinstance(args[0], int):
        return
    try:
        p = os.path.abspath(os.fsdecode(args[0]))
    except TypeError:
        return
    write = _is_write(event, args)
    for root, rule in ROOTS.items():
        if p != root and not p.startswith(root + os.sep):
            continue
        if write or (rule == "rw" and p not in READ_OK):
            kind = "write" if write else "read"
            TOUCHED.append(f"{event} ({kind}) {p}")
            raise PermissionError(f"c52 guard: {kind} under protected {root} refused: {p}")


def report():
    """Print the touches once; True when there were any."""
    if TOUCHED and not _reported:
        _reported.append(1)
        print("PROTECTED root touched:\n" + "\n".join(TOUCHED), file=sys.stderr)
    return bool(TOUCHED)


def _at_exit():
    if report():
        sys.stderr.flush()
        os._exit(3)


if C52_GUARD:
    sys.addaudithook(_audit)
    atexit.register(_at_exit)
