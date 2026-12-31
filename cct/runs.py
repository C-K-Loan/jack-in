"""cct run — a headless engine run registered under a fleet (#55), contract `run`.

A `claude -p` batch, a CLI task or a bench lane has no tmux session and no mapping, so usage tools
show it as an unnamed uuid row and the dash cannot attribute it (291 such sessions, 84M tokens
on 2026-11-03). `cct run --fleet <f> --name <lane> -- <engine cmd...>` mints the run's uuid,
writes `<cct_dir>/runs/<uuid>.json` BEFORE the command starts (so a crash still leaves the
record), hands the uuid to the engine where it takes one (claude: `--session-id`, so the
transcript carries it), runs the command with the caller's stdio, and closes the record with the
exit code. `cct ls --all --json` lists the records under the additive `runs` key, which is where
usage tools and the dash join a transcript uuid to a lane and a fleet.

The child runs with `CCT_SEND_ORIGIN=<lane>`: its sends attribute to the lane, and the
validated-origin rung (#54) corroborates that name against this record's cwd.
"""

from __future__ import annotations

import os
import platform
import subprocess
import sys
import time
import uuid as uuid_mod
from typing import TYPE_CHECKING, Any

from . import mapping as mapping_mod
from . import names, orgs, privdirs, registry, remotels
from .display import human_name
from .errors import usage
from .jsonio import locked, read_json, write_json_atomic
from .lifecycle import (
    SELF_BARE,
    _ancestor_parents,
    agent_runtime_env,
    has_controlling_tty,
    self_session_id,
)
from .procutil import proc_start as _proc_start

if TYPE_CHECKING:
    from .config import Config
    from .resolve import World

__all__ = ["finish", "inside_lane", "ls_rows", "render", "rows", "run", "start"]

ENGINES_WITH_SESSION_ID = ("claude",)


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _path(cfg: Config, run_uuid: str) -> str:
    return os.path.join(cfg.run_dir, f"{run_uuid}.json")


def _engine_of(engine: str, argv: list[str]) -> str:
    if engine:
        return engine
    return (
        os.path.basename(argv[0])
        if argv and os.path.basename(argv[0]) in ("claude", "codex")
        else ""
    )


def inside_lane(cfg: Config, name: str) -> bool:
    """True when an open run of lane `name` is a real ancestor of this process."""
    pids = {r.get("pid") for r in rows(cfg, open_only=True) if r.get("name") == name}
    if not pids:
        return False
    parents = _ancestor_parents(os.getpid())
    pid = os.getpid()
    seen: set[int] = set()
    while pid > 1 and pid not in seen:
        if pid in pids:
            return True
        seen.add(pid)
        pid = parents.get(pid, (0, ""))[0]
    return False


def _refuse_taken_name(cfg: Config, name: str, caller: str) -> None:
    """A lane sends under its name: the caller's own, or one nobody else sends under."""
    reserved = name in (human_name(cfg), *names.identity_names()) or names.is_uuid(name)
    if name == caller and not reserved:
        return
    taken = (
        reserved
        # raw names: a mapping this cct is too old to read still holds its name
        or name in mapping_mod.all_names(cfg, include_archived=True)
        or name in mapping_mod.archived_names(cfg)
        or name in registry.all_agent_names(cfg)
        or bool(remotels.remote_agents(cfg, name=name))
        or any(r["name"] == name and r["owner"] != caller for r in rows(cfg, open_only=True))
    )
    if taken:
        raise usage(
            f"cct run: --name {name!r} belongs to another session (here or on another host), "
            "a roster row, an open lane or a reserved sender — a lane sends under its name; "
            "pick one of its own"
        )


def _fleet_of(cfg: Config, name: str) -> str | None:
    """The fleet of a known agent or open lane ('' = none set); None for an unknown name."""
    m = mapping_mod.load_listing(cfg, name)
    fleet = str((m or {}).get("fleet") or "") or registry.fleet_by_agent(cfg).get(name, "")
    if fleet or m is not None or name in registry.all_agent_names(cfg):
        return fleet
    lanes = (r for r in rows(cfg, open_only=True) if r.get("name") == name)
    return next((str(r.get("fleet") or "") for r in lanes), None)


def _refuse_foreign_fleet(cfg: Config, caller: str, verdict: str, fleet: str) -> None:
    """An agent files runs under its own fleet only; a human or a plain cron job under any.

    The known agent is judged FIRST: an MCP server can hold the engine's terminal and none of
    its environment markers, and must not pass for the human.
    """
    own = _fleet_of(cfg, caller) if caller else None
    if own == fleet:
        return
    a_person_or_cron = has_controlling_tty() or (not caller and verdict == SELF_BARE)
    if own is None and a_person_or_cron and not agent_runtime_env(cfg.env):
        return
    who = f"'{caller}' is in fleet {own or '(none)'!s}" if caller else "the caller is unproven"
    raise usage(
        f"cct run: refusing --fleet {fleet!r}: {who}, and only the human may name another fleet"
    )


def start(
    cfg: Config,
    world: World,
    *,
    name: str,
    fleet: str,
    argv: list[str],
    project: str = "",
    engine: str = "",
) -> dict[str, Any]:
    """Mint the run and write its record; returns it (the argv may now carry the uuid)."""
    names.validate_name(name, what="--name")
    names.validate_name(fleet, what="--fleet")
    if not argv:
        raise usage("cct run: nothing to run — give the command after `--`")
    owner, verdict = self_session_id(cfg, world)
    _refuse_taken_name(cfg, name, owner)
    _refuse_foreign_fleet(cfg, owner, verdict, fleet)
    run_uuid = str(uuid_mod.uuid4())
    eng = _engine_of(engine, argv)
    if eng in ENGINES_WITH_SESSION_ID and "--session-id" not in argv:
        argv = [*argv, "--session-id", run_uuid]  # the transcript carries OUR uuid
    rec: dict[str, Any] = {
        "v": 1,
        "uuid": run_uuid,
        "name": name,
        "fleet": fleet,
        "project": project or orgs.project_of_cwd(cfg, os.getcwd()),
        "engine": eng,
        "owner": owner,
        "host": platform.node(),
        "argv": argv,
        "cwd": os.getcwd(),
        "pid": os.getpid(),
        "pid_start": _ps_lstart(os.getpid()),  # pid-reuse guard (portable), see _pid_alive
        "pid_ticks": _proc_start(os.getpid()),  # same guard, finer, where /proc exists
        "started_at": _now(),
        "ended_at": "",
        "rc": None,
    }
    privdirs.makedirs(cfg.run_dir)
    write_json_atomic(_path(cfg, run_uuid), rec, indent=2)
    return rec


def finish(cfg: Config, run_uuid: str, rc: int) -> dict[str, Any] | None:
    """Close the record with the exit code; None when the record is gone (never an error)."""
    path = _path(cfg, run_uuid)
    with locked(
        _lock_path(cfg)
    ):  # the same lock the lazy backfill takes: a real exit code always wins
        rec = read_json(path)
        if not isinstance(rec, dict):
            return None
        rec["ended_at"], rec["rc"] = _now(), rc
        write_json_atomic(path, rec, indent=2)
    return rec


def run(
    cfg: Config,
    world: World,
    *,
    name: str,
    fleet: str,
    argv: list[str],
    project: str = "",
    engine: str = "",
    out: Any | None = None,
) -> int:
    """Register, run with the caller's stdio, close; the command's exit code is ours."""
    out = sys.stderr if out is None else out
    rec = start(cfg, world, name=name, fleet=fleet, argv=argv, project=project, engine=engine)
    print(f"cct run: {rec['uuid']} {fleet}/{name} ({rec['engine'] or 'cmd'})", file=out)
    env = {**cfg.child_env(), "CCT_SEND_ORIGIN": name, "CCT_RUN_UUID": rec["uuid"]}
    try:
        rc = subprocess.run(rec["argv"], env=env, check=False).returncode
    except OSError as e:
        print(f"cct run: cannot start {rec['argv'][0]!r}: {e}", file=out)
        rc = 127
    except KeyboardInterrupt:
        rc = 130
    finish(cfg, rec["uuid"], rc)
    return rc


def _lock_path(cfg: Config) -> str:
    """ONE lock for the whole run dir (`.runs.lock`), so records never grow a lock file each."""
    return os.path.join(cfg.run_dir, ".runs")


_PS_ENV = {"TZ": "UTC", "LC_ALL": "C", "LANG": "C"}  # lstart is locale/TZ-formatted: pin BOTH sides


def _ps_lstart(pid: int) -> str:
    """`ps -o lstart= -p <pid>`: the process start time (Linux and macOS); '' if UNKNOWN.

    The environment is pinned in the invocation itself (the recorder and a later reader can run
    under different TZ/locale: launcher shell vs systemd/cron). A failed, timed-out or empty
    probe returns '' and callers must read that as "cannot tell", never as "dead".
    """
    try:
        out = subprocess.run(
            ["ps", "-o", "lstart=", "-p", str(pid)],
            capture_output=True,
            text=True,
            check=False,
            timeout=2,
            env={**os.environ, **_PS_ENV},
        ).stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return " ".join(out.split())


def _cmdline_has_run(pid: int) -> bool:
    """Weak fallback identity: the process is some `... run ...` invocation (a `cct run`)."""
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as fh:
            return b"run" in fh.read()
    except OSError:
        pass
    try:  # no /proc (macOS): ask ps
        out = subprocess.run(
            ["ps", "-o", "args=", "-p", str(pid)], capture_output=True, text=True, check=False
        ).stdout
    except OSError:
        return False
    return "run" in out


def _pid_alive(pid: object, start: object = "", ticks: object = "") -> bool:
    """Is THIS run's process still the one running?

    A bare kill(pid, 0) is not enough: a recycled pid (or an EPERM from someone else's process)
    would keep a dead run 'live' and let it vouch for an origin. Identity, cheapest first:
    the recorded /proc start ticks where /proc exists (no subprocess), else the recorded
    `ps -o lstart=` string (exact compare). A probe that cannot answer (ps failed, timed out or
    came back empty) is UNKNOWN and leaves the run OPEN: a probe failure must never be the
    thing that permanently backfills `ended_at`. Only a LEGACY row with no recorded start of
    either kind falls back to the weak check that the process looks like a `... run` command.
    """
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        pass  # EPERM: the pid exists but may not be ours -- identity decides below
    if not start and not ticks:
        return _cmdline_has_run(pid)
    now = _proc_start(pid)
    if ticks and now:
        return now == ticks
    seen = _ps_lstart(pid) if start else ""
    return not seen or seen == start


def _reconcile_open(cfg: Config, path: str, rec: dict[str, Any]) -> dict[str, Any]:
    """A crashed `cct run` never wrote its end: mark it ended.

    Under the lock, re-reading, so a finish() that raced in (and its real rc) wins. Never fails
    the caller: on any OSError (read-only or foreign run dir) the row is merely ENDED IN MEMORY
    and nothing is written.
    """
    try:
        with locked(_lock_path(cfg)):
            cur = read_json(path)
            if isinstance(cur, dict) and cur.get("ended_at"):
                return cur
            ended = {**(cur if isinstance(cur, dict) else rec), "ended_at": _now()}
            write_json_atomic(path, ended, indent=2)
            return ended
    except OSError:
        return {**rec, "ended_at": _now()}


def rows(cfg: Config, *, fleet: str = "", open_only: bool = False) -> list[dict[str, Any]]:
    """Every run record, newest first; `fleet` keeps one fleet's, `open_only` the unfinished."""
    try:
        files = os.listdir(cfg.run_dir)
    except OSError:
        return []
    out: list[dict[str, Any]] = []
    for f in files:
        if not f.endswith(".json"):
            continue
        rec = read_json(os.path.join(cfg.run_dir, f))
        if not isinstance(rec, dict) or not rec.get("uuid"):
            continue
        if fleet and rec.get("fleet") != fleet:
            continue
        if not rec.get("ended_at") and not _pid_alive(
            rec.get("pid"), rec.get("pid_start"), rec.get("pid_ticks")
        ):
            rec = _reconcile_open(cfg, os.path.join(cfg.run_dir, f), rec)
        if open_only and rec.get("ended_at"):
            continue
        out.append(rec)
    out.sort(key=lambda r: str(r.get("started_at") or ""), reverse=True)
    return out


def ls_rows(cfg: Config) -> list[dict[str, Any]]:
    """The `runs` list of `cct ls --json`: the join keys only (contract ls-json, additive)."""
    return [
        {k: r.get(k, "") for k in ("name", "fleet", "uuid", "engine", "started_at", "ended_at")}
        | {"rc": r.get("rc")}
        for r in rows(cfg)
    ]


def render(runs: list[dict[str, Any]]) -> str:
    """Scan-able lines: uuid prefix, fleet/name, engine, state."""
    lines = []
    for r in runs:
        state = "running" if not r.get("ended_at") else f"rc={r.get('rc')}"
        lines.append(
            f"  {str(r.get('uuid'))[:8]}  {r.get('fleet')}/{r.get('name'):<24} "
            f"{r.get('engine') or 'cmd':<8} {state:<8} {r.get('started_at')}"
        )
    return "\n".join(lines)
