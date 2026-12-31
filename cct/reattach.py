"""`cct <name>` keeps the user's terminal when the pane or the tmux server dies, then reattaches.

The interactive attach used to `exec tmux attach`: when the pane died (tmux crash, deploy restart)
the terminal fell back to the shell and the user retyped `cct <name>`. Now tmux runs as a child.
When it returns and the session still exists the user simply detached: done. When the session is
GONE we wait for it to come back (auto revive, a deploy, `cct restart`) behind a
"reconnecting <name>…" spinner and attach again, so one `cct <name>` survives the outage.

  * a deliberate end (`cct kill`/stop/move/ttl leave an expected-gone marker) waits only GRACE_S,
    enough for a `cct restart` to bring the name back, then says so and exits;
  * any other end waits up to CCT_RECONNECT_WAIT seconds (default 600) and then gives up with a
    message that names the retry command;
  * Ctrl-C while waiting exits cleanly, rc 130;
  * CCT_RECONNECT_WAIT=0, or stdin not a tty, keeps the old exec.

An attach that came over ssh (`cct host:name`) also has the LINK to lose. `remember` records which
identity it attached, `gone_reason` lets the reconnect back in only to that same live session.
"""

from __future__ import annotations

import contextlib
import os
import re
import subprocess
import sys
import time
from typing import TYPE_CHECKING

from . import mapping, panegone, privdirs, tmuxscope
from .errors import EXIT_FAILED, EXIT_OK, CctError
from .jsonio import read_json, write_json_atomic
from .tmuxctl import sess_target

if TYPE_CHECKING:
    from collections.abc import Callable
    from typing import TextIO

    from .config import Config
    from .tmuxctl import Tmux

__all__ = ["attach", "gone_reason", "remember"]

GRACE_S = 10.0
POLL_S = 1.0
_FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
EXIT_INTERRUPTED = 130
REMEMBER_S = 30 * 86400.0  # an attach record older than this belongs to no link still retrying
_ATTACH_ID = re.compile(r"[0-9a-f]{32}")


def _record_path(cfg: Config) -> str:
    """The record of the remote attach this process serves, '' when it serves none."""
    attach_id = cfg.env.get("CCT_ATTACH_ID") or ""
    if not _ATTACH_ID.fullmatch(attach_id):
        return ""
    return os.path.join(cfg.cct_dir, "attached", attach_id + ".json")


def remember(cfg: Config, name: str) -> None:
    """Record the identity a remote attach is about to show (best effort: attaching goes on).

    Kept after the attach ends, because a dropped link gives this process no moment to act in;
    records past REMEMBER_S go when the next one is written.
    """
    path = _record_path(cfg)
    if not path:
        return
    folder = os.path.dirname(path)
    with contextlib.suppress(OSError, CctError):
        privdirs.makedirs(folder)
        write_json_atomic(path, {"ident": mapping.session_ident(mapping.load(cfg, name))})
        for old in os.scandir(folder):
            if time.time() - old.stat().st_mtime > REMEMBER_S:
                os.unlink(old.path)


def gone_reason(
    tmux: Tmux,
    name: str,
    *,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> str:
    """Why a reconnect must NOT attach to `name`, '' when it is still the session it showed.

    A session that is down gets GRACE_S to return: a `cct restart` may be under way.
    """
    cfg = tmux.cfg
    path = _record_path(cfg)
    ident = str((read_json(path, default={}) or {}).get("ident") or "") if path else ""
    if not ident:
        return f"this host has no record of which '{name}' was attached before the link dropped"

    def held() -> bool:
        return mapping.session_ident(mapping.load_listing(cfg, name)) == ident

    if held() and _wait(tmux, name, GRACE_S, sys.stderr, sleep, clock) and held():
        return ""
    holders = [
        n for n, m in mapping.load_all_listing(cfg).items() if mapping.session_ident(m) == ident
    ]
    if name in holders:
        return f"'{name}' ended while the link was down"
    if holders:
        return f"'{name}' was renamed to '{holders[0]}' while the link was down"
    return f"'{name}' ended while the link was down, and its name was given up"


def _attach_once(tmux: Tmux, name: str) -> int:
    """Run `tmux attach` as a child on our terminal; its exit code.

    attach auto-starts a server on a dead socket, so the key on means the same
    setpriv --no-new-privs prefix as a spawn (review #1354 r1): a stray attach must
    not strand a non-NNP server that later spawns reuse.
    """
    return subprocess.call(
        [*tmuxscope.no_new_privs_prefix(tmux.cfg), *tmux.base, "attach", "-t", sess_target(name)]
    )


def _live(tmux: Tmux, name: str) -> bool:
    with contextlib.suppress(CctError):
        return tmux.has_session(name)
    return False  # a wedged tmux counts as not there yet; the wait goes on


def _still_there(tmux: Tmux, name: str, before: str) -> bool:
    """Is the session we were attached to alive (a rename gives it another name)?

    `before` is its `Tmux.incarnation`; unknown ('') falls back to the name.
    """
    with contextlib.suppress(CctError):
        return tmux.same_session(before) if before else tmux.has_session(name)
    return False


def _incarnation(tmux: Tmux, name: str) -> str:
    with contextlib.suppress(CctError):
        return tmux.incarnation(name)
    return ""


def _wait(
    tmux: Tmux,
    name: str,
    budget: float,
    err: TextIO,
    sleep: Callable[[float], None],
    clock: Callable[[], float],
) -> bool:
    """Spin until `name` is live again (True) or `budget` seconds pass (False)."""
    t0 = clock()
    tty = err.isatty()
    frame = 0
    while not _live(tmux, name):
        spent = clock() - t0
        if spent >= budget:
            return False
        if tty:
            spin = _FRAMES[frame % len(_FRAMES)]
            err.write(f"\r{spin} reconnecting {name}… ({spent:.0f}s, Ctrl-C quits)\x1b[K")
            err.flush()
            frame += 1
        sleep(POLL_S)
    if tty:
        err.write("\r\x1b[K")
    return True


def attach(
    tmux: Tmux,
    name: str,
    *,
    attach_once: Callable[[Tmux, str], int] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    err: TextIO | None = None,
) -> int:
    """Attach to `name` and reattach through an outage. Returns the exit code."""
    cfg = tmux.cfg
    err = err or sys.stderr
    try:
        wait = float(cfg.env.get("CCT_RECONNECT_WAIT") or 600)
    except ValueError:
        wait = 600.0
    run = attach_once or _attach_once
    if wait <= 0 or not sys.stdin.isatty():
        tmux.exec_attach(name)  # the legacy path, does not return
        return EXIT_OK
    try:
        return _loop(tmux, name, wait, run, sleep, clock, err)
    except KeyboardInterrupt:
        print("\ncct: stopped waiting (Ctrl-C)", file=err)
        return EXIT_INTERRUPTED


def _loop(
    tmux: Tmux,
    name: str,
    wait: float,
    run: Callable[[Tmux, str], int],
    sleep: Callable[[float], None],
    clock: Callable[[], float],
    err: TextIO,
) -> int:
    cfg = tmux.cfg
    while True:
        before = _incarnation(tmux, name)
        rc = run(tmux, name)
        if _still_there(tmux, name, before):  # the user detached
            return rc
        deliberate = panegone.is_expected(cfg, name) or panegone.recorded(cfg, name, "holder")
        print(f"cct: '{name}' went away; waiting for it to come back…", file=err)
        if not _wait(tmux, name, GRACE_S if deliberate else wait, err, sleep, clock):
            if deliberate:
                print(
                    f"cct: '{name}' was stopped on purpose; `cct {name}` brings it back", file=err
                )
                return EXIT_OK
            print(
                f"cct: gave up waiting for '{name}' after {wait:.0f}s; `cct {name}` retries "
                f"(`cct recover` lists what was live)",
                file=err,
            )
            return EXIT_FAILED
