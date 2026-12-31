"""`cct calls summary add|show`: what a master writes for the voice clone that answers its calls.

One folder per clone, `<CCT_DIR>/calls-clones/<master>-voice/`, with `summary.jsonl` (mode 0600).
The file only grows: an update, or a new full summary, is one more row, and nothing is ever
rewritten or removed. A correction is a new row. The caps hold for one write, not for the file.

Only the master itself (the session the process tree proves, not a claimed name) and the human
write and read. A private fleet has no summary: nothing is written while the master is private,
and a row is served only if neither the fleet it was written in nor the present one is private.
A row carries the master's session id, so whoever takes the name later does not get it.

The text goes to the app's account on a call, so token-shaped words are masked before it is kept.
"""

from __future__ import annotations

import errno
import json
import os
import stat
import time
from typing import TYPE_CHECKING, Any

from cct import headless, isolation, modelswitch, names, privacy, privdirs
from cct import mapping as mapping_mod
from cct.errors import EXIT_BLOCKED, CctError, usage

from . import clonefile
from .feed import mask

if TYPE_CHECKING:
    from cct.config import Config

SUFFIX = "-voice"
CAPS = {"full": 12_000, "update": 2_000, "starter": 500}  # characters of one write
USAGE = (
    "usage: cct calls summary add --full|--update|--starter --file <f> [--of <master>]\n"
    "       cct calls summary show [--all] [--of <master>]"
)
# one answer for unknown, private and unfit names: it says nothing about which of them it is
NOBODY = "cct calls summary: no agent of that name here can have a summary"


def path(cfg: Config, master: str) -> str:
    """The summary file of `master`'s clone."""
    return os.path.join(cfg.cct_dir, "calls-clones", master + SUFFIX, "summary.jsonl")


def _take(argv: list[str], flag: str) -> str:
    """The value of `flag`, removed from argv; "" when the flag is not there."""
    if flag not in argv:
        return ""
    i = argv.index(flag)
    if i + 1 >= len(argv) or not argv[i + 1]:
        raise usage(USAGE)
    value = argv[i + 1]
    del argv[i : i + 2]
    return value


def _who(cfg: Config, of: str, proof: str | None) -> tuple[str, dict[str, str]]:
    """(the master, what a row says about its writer), or a refusal.

    An agent is who the process tree proves, and only for itself. Everyone else has to pass the
    human check and name the master.
    """
    me = privacy.proven_caller(cfg)
    if me:
        if of and of != me:
            raise CctError(
                "cct calls summary: an agent writes and reads only its own", EXIT_BLOCKED
            )
        return me, {"by": me}
    who = isolation.not_human_typed(cfg, proof)
    if who:
        raise CctError(
            "cct calls summary: only the master's own session or the human may do this",
            EXIT_BLOCKED,
        )
    if not of:
        raise usage(USAGE)
    return of, isolation.who_fields(who)


def _master(cfg: Config, name: str) -> tuple[str, str]:
    """(fleet, session id) of an agent that can have a clone; else the one refusal."""
    names.validate_name(name, what="master name")
    names.validate_name(name + SUFFIX, what="clone name")
    m = mapping_mod.load_listing(cfg, name)
    ident = mapping_mod.session_ident(m)
    if not ident or headless.is_headless(m) or privacy.is_private(cfg, name):
        raise CctError(NOBODY, EXIT_BLOCKED)
    return str((m or {}).get("fleet") or ""), ident


def _clean(text: str) -> str:
    """`text` without control characters (a terminal shows it, and the app reads it)."""
    return "".join(c if c.isprintable() or c in "\n\t" else " " for c in text)


def _text(source: str, kind: str) -> str:
    """The text of the file, one write's worth, masked and free of control characters."""
    cap = CAPS[kind]
    try:
        with open(source, "rb") as f:
            data = f.read(cap * 4 + 1)  # a character is at most 4 bytes
        text = data.decode("utf-8") if len(data) <= cap * 4 else ""
    except (OSError, UnicodeDecodeError) as e:
        raise CctError(f"cct calls summary: cannot read {source} as text: {e}", EXIT_BLOCKED) from e
    if len(data) > cap * 4 or len(text) > cap:
        raise CctError(
            f"cct calls summary: a {kind} text holds at most {cap} characters; nothing written",
            EXIT_BLOCKED,
        )
    text = _clean(text).strip()
    if not text:
        raise CctError("cct calls summary: the file is empty; nothing written", EXIT_BLOCKED)
    return mask(text)


def lines(file: str) -> list[str]:
    """The lines of a clone's file; none when it is not there or is no plain file.

    Every agent of this user can put something else in its place: a fifo would hang the call.
    """
    try:
        fd = os.open(file, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    except OSError as e:
        if e.errno in (errno.ENOENT, errno.ELOOP):  # not there, or a link
            return []
        raise
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        return []
    with open(fd, "rb") as f:
        data = f.read()
    # not splitlines: a text may hold U+2028
    return data.decode("utf-8", errors="replace").split("\n")


def rows(cfg: Config, master: str, ident: str) -> list[dict[str, Any]]:
    """The rows that may be served, oldest first: of this session id, from no private fleet."""
    out = []
    for line in lines(path(cfg, master)):
        try:
            row = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if (
            isinstance(row, dict)
            and row.get("master") == ident
            and row.get("kind") in CAPS
            and isinstance(row.get("text"), str)
            and type(row.get("ts")) is int
            and 0 <= row["ts"] < 1 << 33  # a time that can be shown
            and isinstance(row.get("fleet"), str)  # no fleet recorded: nobody knows if it may
            and not privacy.is_private_fleet(cfg, row["fleet"])
        ):
            out.append({**row, "text": _clean(row["text"]), "by": _clean(str(row.get("by")))})
    return out


def current(found: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """What holds now: the newest full summary, the updates after it (newest first), starters."""
    fulls = [i for i, row in enumerate(found) if row["kind"] == "full"]
    start = fulls[-1] if fulls else -1
    out = found[start : start + 1] if fulls else []
    out += [row for row in reversed(found[start + 1 :]) if row["kind"] == "update"]
    return out + [row for row in found if row["kind"] == "starter"]


def _append(file: str, row: dict[str, Any]) -> None:
    """One more line (clonefile.append), with the folder made first."""
    privdirs.makedirs(os.path.dirname(file), 0o700)
    try:
        clonefile.append(file, row)
    except clonefile.ShortError as e:
        raise CctError("cct calls summary: the disk is full; the text was not kept") from e
    except clonefile.GoneError as e:
        why = "the file keeps being removed; the text was not kept"
        raise CctError(f"cct calls summary: {why}") from e
    except FileNotFoundError as e:  # the folder went right after it was made
        why = "its folder was removed; the text was not kept"
        raise CctError(f"cct calls summary: {why}") from e


def _add(cfg: Config, argv: list[str], of: str, proof: str | None) -> int:
    source = _take(argv, "--file")
    kinds = [kind for kind in CAPS if f"--{kind}" in argv]
    if not source or len(kinds) != 1 or len(argv) != 1:
        raise usage(USAGE)
    master, writer = _who(cfg, of, proof)
    fleet, ident = _master(cfg, master)
    row = {
        "ts": int(time.time()),
        **writer,
        "kind": kinds[0],
        "text": _text(source, kinds[0]),
        "fleet": fleet,
        "master": ident,
    }
    file = path(cfg, master)
    _append(file, row)
    print(f"cct calls summary: {kinds[0]} kept for {master}{SUFFIX}")
    return 0


def _show(cfg: Config, argv: list[str], of: str, proof: str | None) -> int:
    if argv not in ([], ["--all"]):
        raise usage(USAGE)
    master, _writer = _who(cfg, of, proof)
    _fleet, ident = _master(cfg, master)
    found = rows(cfg, master, ident)
    if not argv:
        found = current(found)
    if not found:
        print(f"cct calls summary: none yet for {master}{SUFFIX}")
    for row in found:
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(row["ts"]))
        print(f"── {row['kind']}, {when}, by {row.get('by', 'unknown')}\n{row['text']}")
    return 0


def command(cfg: Config, argv: list[str]) -> int:
    """`cct calls summary add|show`."""
    proof, argv = modelswitch.take_dash_proof(argv)
    argv = list(argv)
    verbs = {"add": _add, "show": _show}
    if not argv or argv[0] not in verbs:
        raise usage(USAGE)
    verb = argv.pop(0)
    of = _take(argv, "--of")
    return verbs[verb](cfg, argv, of, proof)
