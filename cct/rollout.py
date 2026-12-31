"""cct rollout: bring live pty-host faces onto the code that is on disk (cct-28).

THE GAP. A deploy is a `git checkout` in the prod tree. Every `cct` command started after it
runs the new code, but a pty-host FACE is a process that started before it and keeps the
modules it imported: on 2026-11-14 a keyboard-freeze fix was deployed at 05:00Z and the same
freeze hit a pane at 05:18Z, because that pane's face had started at 04:49Z. Nothing showed
which panes were stale, and the only remedy was restarting agents by hand.

THE MECHANISM is the crash story, used on purpose: a face is replaceable. It exits, the
holder (which owns the engine) respawns the pane with the same argv, and the new process
attaches to the same engine. No conversation restarts and no transcript is touched.

    cct rollout                  what each live face runs vs what is on disk (read-only)
    cct rollout --apply [name…]  reload the stale, idle ones, one at a time

SAFETY. A face refuses to reload while anything could fall into the gap (an injection, a
draft transaction, unsent human text, a keystroke in the last 10 s) and when it has no
holder. `--apply` proves each reload (the new face answers with the on-disk commit) before
touching the next pane and STOPS at the first one that does not come back: a bad build
costs one pane a `cct restart`, not the fleet. The HOLDER is not reloaded (it is the
engine's parent); it is deliberately small, and only `cct restart` renews it.
"""

from __future__ import annotations

import os
import sys
import time
from typing import TYPE_CHECKING, Any

from . import mapping, ptyhost, version
from .errors import EXIT_FAILED, EXIT_OK, CctError, usage

if TYPE_CHECKING:
    from .config import Config
    from .resolve import World

CURRENT, STALE, UNSTAMPED, NO_FACE = "current", "STALE", "STALE (unstamped)", "no face"
# The face has a socket and did not answer `hello`. That is NOT "old code": an old face answers
# (without a stamp). A reload cannot fix a face that does not answer, so it never gets one.
NO_ANSWER = "NO ANSWER"
# git did not say which commit is on disk (a 2 s timeout on a loaded host, no checkout there) or
# the face could not when it started: neither current nor stale, and a reload could not be proven.
CANNOT_TELL = "cannot tell"
_UNKNOWN = "unknown"  # what version._commit answers then
RELOAD_WAIT = 15.0  # a respawn is ~30 ms plus interpreter start; this is the give-up bound


def _same_commit(a: str, b: str) -> bool:
    """The same commit whatever the abbreviation (git short shas are 7 or 8+ chars)."""
    if _UNKNOWN in (a, b):
        return False
    return bool(a and b) and (a.startswith(b) or b.startswith(a))


def _hangs(cfg: Config, ident: str) -> bool:
    """A face socket is there and does not answer. `socket_for` says None for that as well."""
    path = ptyhost.sock_path(cfg, ident)
    if not os.path.exists(path):
        return False
    try:
        ptyhost.hello(path)
    except CctError:
        return True
    return False


def survey(cfg: Config, world: World, names: list[str] | None = None) -> list[dict[str, Any]]:
    """One row per live PTY-supervised session: the face's commit, the disk's, and a state.

    A name in `names` that is not live yields no row: it has no face to be stale.
    """
    rows = []
    on_disk: dict[str, str] = {}  # one `git rev-parse` per checkout, not per face
    live = world.live_names()
    for name in sorted(live if names is None else set(names) & set(live)):
        m = world.mapping(name)
        if not (m or {}).get("pty"):
            continue
        ident = mapping.session_ident(m, name)
        sock = ptyhost.socket_for(cfg, world, name, ident)
        row: dict[str, Any] = {"name": name, "ident": ident, "sock": sock, "face": "", "disk": ""}
        if sock is None:
            row["state"] = NO_ANSWER if _hangs(cfg, ident) else NO_FACE
        else:
            try:
                hello = ptyhost.hello(sock)
            except CctError:
                row["state"] = NO_ANSWER
                rows.append(row)
                continue
            row["face"] = str(hello.get("code") or "")
            # the commit on disk WHERE THAT FACE RUNS FROM: a face of another checkout (a dev
            # worktree) is compared with its own tree, never with the tree this command is in
            root = str(hello.get("code_root") or "")
            if root not in on_disk:
                on_disk[root] = version._commit(root)  # noqa: SLF001
            row["disk"] = on_disk[root]
            if _UNKNOWN in (row["face"], row["disk"]):
                row["state"] = CANNOT_TELL
            elif not row["face"]:
                row["state"] = UNSTAMPED  # it predates the stamp, so it predates this code
            else:
                row["state"] = CURRENT if _same_commit(row["face"], row["disk"]) else STALE
        rows.append(row)
    return rows


def _reload_one(cfg: Config, world: World, row: dict[str, Any]) -> tuple[bool, str]:
    """(done, word). Done means the NEW face answered on the on-disk commit."""
    try:
        rep = ptyhost.reload(row["sock"])
    except CctError as e:
        return False, f"no answer ({e})"
    if rep.get("reason") == "unknown-op":
        return False, "this face predates reload: `cct restart` it once"
    if not rep.get("ok"):
        return False, f"busy ({rep.get('reason')}): retry later"
    deadline = time.monotonic() + RELOAD_WAIT
    while time.monotonic() < deadline:
        time.sleep(0.1)
        sock = ptyhost.socket_for(cfg, world, row["name"], row["ident"])
        if sock is None:
            continue
        try:
            code = str(ptyhost.hello(sock).get("code") or "")
        except CctError:
            continue
        if _same_commit(code, row["disk"]):
            return True, f"reloaded {row['face'] or '?'} -> {code}"
    return False, "DID NOT COME BACK on the new code"


def cmd_rollout(cfg: Config, argv: list[str]) -> int:
    """`cct rollout [--apply] [name…]`: rc 0 when every live face is PROVEN current, else rc 3."""
    from .resolve import World

    apply = "--apply" in argv
    names = [a for a in argv if a not in ("--", "--apply")]
    if any(a.startswith("-") for a in names):
        raise usage("cct: usage: cct rollout [--apply] [<name>...]")
    world = World(cfg)
    rows = survey(cfg, world, names or None)
    unknown = sorted(set(names) - {r["name"] for r in rows})
    if unknown:
        # A named pane that yields no row used to be skipped in silence, and the run then said
        # "all 0 live pty face(s) run the code on disk", rc 0, for a mistyped name.
        raise usage(
            f"cct rollout: no live pty-supervised session named {', '.join(unknown)} "
            f"(`cct rollout` with no name lists every face)"
        )
    mute = [r["name"] for r in rows if r["state"] == NO_ANSWER]
    left = 0
    for i, row in enumerate(rows):
        word = row["state"]
        if row["state"] in (STALE, UNSTAMPED):
            done = False
            if apply:
                done, word = _reload_one(cfg, world, row)
            left += not done
            if apply and "DID NOT COME BACK" in word:
                print(f"{row['name']:<28} {word}")
                print(
                    f"cct rollout: STOPPED at '{row['name']}': its face did not return on "
                    f"{row['disk']}. Nothing else was touched ({len(rows) - i - 1} pane(s) not "
                    f"visited). Check it (cct peek {row['name']} --full; cct restart {row['name']} "
                    f"recovers the same conversation) before running this again.",
                    file=sys.stderr,
                )
                return EXIT_FAILED
        print(f"{row['name']:<28} {word:<18} face={row['face'] or '-'} disk={row['disk'] or '-'}")
    if mute:
        print(
            f"cct rollout: {len(mute)} face(s) of {len(rows)} did not answer ({', '.join(mute)}) "
            f"and were not reloaded: check each (cct peek <name> --full); "
            f"`cct restart <name>` renews "
            f"a hung face",
            file=sys.stderr,
        )
    if left:
        hint = "retry later" if apply else "cct rollout --apply reloads the idle ones"
        print(f"cct rollout: {left} stale face(s) of {len(rows)}: {hint}", file=sys.stderr)
    for state, why in (
        (NO_FACE, "have no face at all (`cct restart <name>` starts one)"),
        (CANNOT_TELL, "or their checkout gave no commit; nothing was reloaded there: run it again"),
    ):
        hit = [r["name"] for r in rows if r["state"] == state]
        if hit:
            print(
                f"cct rollout: {len(hit)} pane(s) of {len(rows)} ({', '.join(hit)}) {why}",
                file=sys.stderr,
            )
            left += len(hit)
    if left or mute:
        return EXIT_FAILED
    print(f"cct rollout: all {len(rows)} live pty face(s) run the code on disk", file=sys.stderr)
    return EXIT_OK
