"""`cct refresh-env`: restart the IDLE, UNATTACHED claude agents that still carry a stale SSH env.

A pane started before the SSH_* strip (#789) has SSH_CONNECTION / SSH_CLIENT / SSH_TTY in its
claude process, and claude then refuses a pasted screenshot ("no image over SSH"). The env of a
running process cannot be changed, so the only cure is a restart that resumes the SAME
conversation (`lifecycle.restart`, the --continue path). That must never cost anyone work, so a
session is a candidate only when ALL of these hold:

  * claude engine, with a recorded uuid (a restart must find its conversation);
  * its engine process really carries one of the three variables (read from /proc);
  * state `idle` (not cooking, not idle_bg with background work, not a dialog, not dormant);
  * nobody attached (no client of ANY kind) and an input box READ as empty: a draft, a dialog or
    a box that cannot be read all skip the session;
  * its transcript has been quiet for QUIET_S seconds (no message just arrived);
  * it is not the session running this command.

Default is a dry run: the list, with the reason each skipped session was skipped. `--apply`
restarts the candidates, at most `--max` (default 3) per run, re-checking each one right before
it is touched. Run it again for the rest. A session whose engine env cannot be read is listed as
`unreadable`, never counted as clean.
"""

from __future__ import annotations

import json
import os
import sys
import time
from typing import TYPE_CHECKING, Any, TextIO

from . import clip, dbenv, engines, lifecycle, monitor, transcripts
from .errors import CctError, usage

if TYPE_CHECKING:
    from .config import Config
    from .resolve import World

__all__ = ["parse", "plan", "run"]

SSH_VARS = ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY")
QUIET_S = 300  # the transcript must have been silent this long
DEFAULT_MAX = 3
USAGE = "usage: cct refresh-env [--apply] [--max N] [--json]"


def stale_vars(cfg: Config, world: World, name: str, rec: dict[str, Any]) -> list[str] | None:
    """The SSH_* variables the session's engine processes still carry (sorted, empty = clean).

    None = cannot tell: no engine process was found, or one's env cannot be read.
    """
    found: set[str] = set()
    pids = dbenv._engine_pids(cfg, world, name, rec)  # noqa: SLF001 -- the one engine-pid reader
    unread = not pids
    for pid in pids:
        env = clip._read_environ(pid)  # noqa: SLF001 -- /proc reader
        unread = unread or not env
        found.update(v for v in SSH_VARS if v in env)
    return None if unread and not found else sorted(found)


def _quiet(cfg: Config, rec: dict[str, Any], now: float) -> bool:
    jf = transcripts.locate(cfg, rec)
    try:
        return bool(jf) and now - os.path.getmtime(str(jf)) >= QUIET_S
    except OSError:
        return False


def judge(cfg: Config, world: World, name: str, me: str, now: float) -> tuple[str, list[str]]:
    """('restart', vars), ('skip', reasons), ('unreadable', [reason]) or ('clean', [])."""
    rec = world.mapping(name) or {}
    if (rec.get("engine") or "claude") != "claude" or not rec.get("uuid"):
        return "clean", []
    have = stale_vars(cfg, world, name, rec)
    if have is None:
        return "unreadable", ["cannot read the engine's env (no engine process found, or denied)"]
    if not have:
        return "clean", []
    why: list[str] = []
    if name == me:
        why.append("this is the session running the command")
    state, pane = monitor.classify_with_pane(cfg, world, name)  # ONE frame: state and box
    if state != "idle":
        why.append(f"state is {state}, not idle")
    attached = world.tmux.display(name, "#{session_attached}")
    if not attached.isdigit():
        why.append("cannot tell whether a client is attached")
    elif int(attached):
        why.append("a client is attached")
    box = engines.input_line_text("claude", pane)  # None = unreadable, which is NOT empty
    if box is None:
        why.append("the input box cannot be read (dialog, busy or empty capture)")
    elif box:
        why.append("the input box holds a draft")
    if not _quiet(cfg, rec, now):
        why.append(f"the transcript was written in the last {QUIET_S}s (or is unreadable)")
    return ("skip", why) if why else ("restart", have)


def plan(cfg: Config, world: World, now: float | None = None) -> list[dict[str, Any]]:
    """One row per session that has a stale env: {name, vars, action, why}."""
    now = time.time() if now is None else now
    me, _verdict = lifecycle.self_session_id(cfg, world)
    rows = []
    for name in sorted(world.live_names()):
        if monitor.is_grid(name):
            continue
        action, detail = judge(cfg, world, name, me, now)
        if action == "clean":
            continue
        rows.append(
            {
                "name": name,
                "action": action,
                "vars": detail if action == "restart" else [],
                "why": [] if action == "restart" else detail,
            }
        )
    return rows


def parse(argv: list[str]) -> dict[str, Any]:
    """Options for run(): apply, limit (--max), as_json."""
    opts: dict[str, Any] = {"apply": False, "limit": DEFAULT_MAX, "as_json": False}
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--apply":
            opts["apply"] = True
        elif a == "--json":
            opts["as_json"] = True
        elif a == "--max" and i + 1 < len(argv) and argv[i + 1].isdigit():
            opts["limit"] = int(argv[i + 1])
            i += 1
        else:
            raise usage(f"cct refresh-env: unknown arg '{a}'\n{USAGE}")
        i += 1
    return opts


def run(
    cfg: Config,
    world: World,
    *,
    apply: bool = False,
    limit: int = DEFAULT_MAX,
    as_json: bool = False,
    out: TextIO | None = None,
) -> int:
    """List (default) or restart (`--apply`) sessions with a stale SSH env; rc 1 on a failure."""
    out = sys.stdout if out is None else out
    rows = plan(cfg, world)
    todo = [r for r in rows if r["action"] == "restart"]
    done: dict[str, str] = {}
    if apply:
        restarts = 0
        for r in todo:
            if restarts >= limit:
                break
            name = r["name"]
            # re-judge right before touching it: the world moved while the list was printed
            me, _v = lifecycle.self_session_id(cfg, world)
            action, _d = judge(cfg, world, name, me, time.time())
            if action != "restart":
                done[name] = "skipped: no longer a candidate"
                continue
            restarts += 1  # only a session really restarted uses up --max
            try:
                rc = lifecycle.restart(cfg, world, name)
                done[name] = "restarted" if rc == 0 else f"restart failed rc={rc}"
            except CctError as e:  # one member down: record it, go on with the others
                done[name] = f"restart failed: {str(e).splitlines()[0]}"
    if as_json:
        print(json.dumps({"apply": apply, "rows": rows, "done": done}), file=out)
    else:
        for r in rows:
            would = "WOULD restart" if r["action"] == "restart" else r["action"]
            mark = done.get(r["name"]) or would
            detail = ",".join(r["vars"]) if r["vars"] else "; ".join(r["why"])
            print(f"{r['name']:<28} {mark:<14} {detail}", file=out)
        if not rows:
            print("cct refresh-env: no session carries a stale SSH env", file=out)
        elif not apply:
            print(f"({len(todo)} would restart; --apply restarts up to {limit} per run)", file=out)
    return 1 if any(v.startswith("restart failed") for v in done.values()) else 0
