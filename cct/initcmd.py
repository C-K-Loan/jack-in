"""`cct init` (first-run setup for one host) and `cct doctor` (the same checks, read-only).

`doctor` only looks. `init` runs the same checks, then writes `~/.cct/config` (or the file
`CCT_PROFILE` names), mode 600, ONLY when none exists, so running it again changes nothing. It
never touches an existing profile, starts no service and enables no permission bypass. Neither
starts an engine or uses the network. Only Python, tmux and the state folder can fail them: with
no engine installed, `init` still finishes and points at the `dummy` demo.
"""

from __future__ import annotations

import glob
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
from typing import TYPE_CHECKING

from . import enginecheck, engines, privdirs, tmuxscope
from .config import DEFAULT_ENGINE
from .errors import usage

if TYPE_CHECKING:
    from typing import TextIO

    from .config import Config

__all__ = ["checks", "doctor", "init", "profile_path"]

MIN_TMUX = (3, 2)
MIN_PYTHON = (3, 10)
_NAME = re.compile(r"[a-z0-9-]{1,32}")
_DEMO = "cct demo --new --detach --engine dummy"

Check = tuple[str, bool, str, bool]  # (label, ok, detail, required)


def profile_path(cfg: Config) -> str:
    """The profile file this host reads: `CCT_PROFILE`, else `<cct_dir>/config`."""
    return cfg.env.get("CCT_PROFILE") or os.path.join(cfg.cct_dir, "config")


def _tmux_version(cfg: Config) -> tuple[int, int] | None:
    exe = shutil.which(cfg.tmux_bin)
    if not exe:
        return None
    try:
        out = subprocess.run(
            [exe, "-V"], capture_output=True, text=True, timeout=5, check=False
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    m = re.search(r"(\d+)\.(\d+)", out)
    return (int(m[1]), int(m[2])) if m else None


def _dash_map_dir(cfg: Config) -> str | None:
    """The session dir the dash would resolve from this environment, or None with no dash.

    The dash imports nothing from cct, so its resolver (`dash/srv/config.py`) is loaded by
    path, never imported as a package.
    """
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    path = os.path.join(here, "dash", "srv", "config.py")
    if not os.path.isfile(path):
        return None
    import importlib.util

    spec = importlib.util.spec_from_file_location("_cct_dash_srv_config", path)
    mod = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return str(mod.resolve_map_dir(dict(cfg.env), cfg.home))


def _engine_checks(cfg: Config) -> list[Check]:
    """One row naming the installed engines, then one login row for each. Never required."""
    have = enginecheck.installed(cfg)
    if not have:
        names = ", ".join(enginecheck.listed())
        demo = f"; try the demo: `{_DEMO}` (no API key)" if _has_dummy(cfg) else ""
        return [("engine", False, f"none installed (looked for {names}){demo}", False)]
    out: list[Check] = [("engine", True, ", ".join(n for n, _, _ in have), False)]
    for name, auth, via in have:
        sign_in = f"start `{engines.ENGINES[name].binary_default}` once and sign in"
        if auth == "found":
            detail = f"found ({via}), not tested"
        elif auth == "none":
            detail = f"not found: {sign_in}"
        elif via:
            detail = f"unknown ({via} alone does not show a login): if it asks, {sign_in}"
        else:
            detail = "unknown (cct does not know where it keeps its login)"
        out.append(("login", auth == "found", f"{name}: {detail}", False))
    return out


def _has_dummy(cfg: Config) -> bool:
    """True where `--engine dummy` works (checkout, single file, or `CCT_ENGINE_CMD_DUMMY`)."""
    return bool(engines.ENGINES["dummy"].binary(cfg))


def _next_step(cfg: Config) -> str:
    """The last line of `init`: a command that can work on this machine."""
    have = enginecheck.installed(cfg)
    if not have:
        if _has_dummy(cfg):
            return f"next: cd <your project> && {_DEMO}   then: cct ls"
        return "next: install an engine and sign in, then run `cct doctor`"
    # a found login first, then an unknown one; registry order (claude first) breaks a tie
    name = min(have, key=lambda row: ("found", "unknown", "none").index(row[1]))[0]
    flag = "" if name == DEFAULT_ENGINE else f" --engine {name}"
    return f'next: cd <your project> && cct dev1{flag} --brief "say hello"   then: cct ls'


def checks(cfg: Config) -> list[Check]:
    """The read-only environment checks, in the order they print."""
    out: list[Check] = []
    py = sys.version_info[:2]
    out.append(("python", py >= MIN_PYTHON, f"{py[0]}.{py[1]} (need >= 3.10)", True))
    tv = _tmux_version(cfg)
    out.append(
        (
            "tmux",
            tv is not None and tv >= MIN_TMUX,
            "not found on PATH" if tv is None else f"{tv[0]}.{tv[1]} (need >= 3.2)",
            True,
        )
    )
    out.extend(_engine_checks(cfg))
    out.append(
        (
            "kill guard",
            False,
            "only claude agents have the Bash kill guard; codex, opencode and every other engine"
            " run without it",
            False,
        )
    )
    writable = os.path.isdir(cfg.cct_dir) and os.access(cfg.cct_dir, os.W_OK | os.X_OK)
    can_make = not os.path.exists(cfg.cct_dir) and os.access(os.path.dirname(cfg.cct_dir), os.W_OK)
    out.append(("state dir", writable or can_make, f"{cfg.cct_dir}", True))
    open_to = _loose_mode(cfg.cct_dir)
    if open_to:
        out.append(
            (
                "state perms",
                False,
                f"{cfg.cct_dir} is mode {open_to}: writable by group or others, so another local"
                " account can change cct's state (`chmod go-w` it unless a service user or"
                " sandbox cell relies on that; cct never changes it)",
                False,
            )
        )
    out.extend(("state file", False, line, True) for line in state_problems(cfg))
    prof = profile_path(cfg)
    out.append(
        (
            "profile",
            os.path.exists(prof),
            prof + ("" if os.path.exists(prof) else " (none yet: `cct init`)"),
            False,
        )
    )
    root = cfg.agent_root
    out.append(
        (
            "agent root",
            True,
            f"{root}: new agents start in the current directory (CCT_START_IN=here)"
            if cfg.env.get("CCT_START_IN") == "here"
            else f"{root}"
            if os.path.isdir(root)
            else f"{root} does not exist: new agents start in the current directory",
            False,
        )
    )
    dash_dir = _dash_map_dir(cfg)
    if dash_dir is not None:
        same = os.path.realpath(dash_dir) == os.path.realpath(cfg.map_dir)
        out.append(
            (
                "session dir",
                same,
                cfg.map_dir
                if same
                else f"cct writes {cfg.map_dir}, the dash would read {dash_dir}: set CCT_MAP_DIR",
                False,
            )
        )
    from . import humanproof, lifecycle

    strict = humanproof.strict()
    out.append(
        (
            "human proof",
            strict,
            "strict (root-issued)"
            if strict
            else "strict proof NOT installed: human-only approvals are unproven"
            " (audit: legacy-unverified; docs/ISOLATION.md)",
            False,
        )
    )
    yolo = lifecycle.yolo_forever(cfg)
    out.append(
        (
            "permissions",
            not yolo,
            "bypass is ON for every spawn (`cct yolo off` to undo)"
            if yolo
            else "agents ask before acting; `--yolo` or `cct yolo forever` turns prompts OFF",
            False,
        )
    )
    out += _history(cfg)
    from . import machines

    lost = machines.unregistered(cfg)
    if lost:
        out.append(
            (
                "machines",
                False,
                f"no `key=name` line in {os.path.join(cfg.cct_dir, 'machines')}"
                f" for: {', '.join(lost)}"
                " (shown under their raw key)",
                False,
            )
        )
    from . import plugins  # lazy, like doctor's own use

    out += plugins.doctor_rows(cfg)
    return out + _backup_check(cfg) + _killguard_check(cfg)


def _backup_check(cfg: Config) -> list[Check]:
    """A row for what the transcript backup leaves out on this host, if anything."""
    if not cfg.transcripts_dest:  # only a host that backs transcripts up can leave a folder out
        return []
    from . import privacy, transcriptbackup

    if privacy.undecided(cfg):  # the backup refuses; doctor says so and goes on
        skipped = (
            "nothing is backed up until the settings store, which is missing or cannot be read, is"
            " restored: nobody can say which fleets are private"
        )
    else:
        skipped = transcriptbackup.shared_skip(cfg)
    return [("backup", False, skipped, False)] if skipped else []


def _killguard_check(cfg: Config) -> list[Check]:
    """One row per Claude account whose settings wire the kill guard: does that hook still work?

    The wired command is run as Claude Code would run it, on a command every version refuses.
    That command is only TEXT to the hook. A hook that cannot start, or that fails open, says
    nothing by itself: every Bash call of the account would run unguarded.
    """
    rows: list[Check] = []
    probe = json.dumps({"tool_name": "Bash", "tool_input": {"command": "kill -9 -1"}})
    env = {k: v for k, v in os.environ.items() if k != "CCT_DIR"}  # doctor leaves no log line
    for path in sorted(glob.glob(os.path.join(glob.escape(cfg.home), ".claude*", "settings.json"))):
        try:
            with open(path, encoding="utf-8") as fh:
                found = re.findall(r'"command"\s*:\s*("(?:[^"\\]|\\.)*")', fh.read())
            hook = next((c for c in map(json.loads, found) if "killguard" in c), None)
            if hook is None:
                continue
            done = subprocess.run(
                shlex.split(hook),
                input=probe,
                env=env,
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
            works = '"deny"' in done.stdout
        except (OSError, ValueError, subprocess.SubprocessError):
            works = False
        detail = "works" if works else "does NOT work: its next `cct` launch wires it again"
        rows.append(("kill guard", works, f"the hook in {path} {detail}", False))
    return rows


def state_problems(cfg: Config) -> list[str]:
    """One line per state file that is there but cannot be read, each naming its repair."""
    from . import ids, journal, settings

    out = [p for p in (journal.checkpoint_problem(cfg), settings.problem(cfg)) if p]
    out += [
        f"identity record {ids.record_path(cfg, d['cct_uuid'])} cannot be read ({d['why']});"
        f" `cct journal reconcile --apply` moves it aside and restores it"
        for d in journal.unreadable_drifts(cfg)
    ]
    return out


def _history(cfg: Config) -> list[Check]:
    """One note per Claude config home whose engine may delete old transcripts, else one ok row."""
    from . import accounts, engines, historykeep, transcriptbackup

    fixes = dict.fromkeys(
        accounts.homes(cfg, engines.ENGINES["claude"]), f"run `{accounts.KEEP_CMD}`"
    )
    cells = [
        os.path.join(state, d)
        for state in transcriptbackup.org_states(cfg)
        for d in sorted(os.listdir(state))
        if d == ".claude" or d.startswith(".claude-")
    ]
    fixes.update(
        dict.fromkeys(cells, "`cct restart <a claude agent of that cell>` (the launch sets it)")
    )
    bad: list[Check] = []
    for home, fix in fixes.items():
        # a cell's files are the contained agent's: no link of its own is followed on the host
        why = historykeep.problem(home, follow=home not in cells)
        if why:
            detail = f"{why}: the engine may delete old transcripts. Fix: {fix}"
            bad.append(("history", False, detail, False))
    if bad or not fixes:
        return bad
    detail = f"{len(fixes)} Claude config home(s) keep transcripts {historykeep.DAYS} days or more"
    return [("history", True, detail, False)]


def _loose_mode(path: str) -> str:
    """`path`'s octal mode when group or others can write to it, else "" (also when missing)."""
    try:
        mode = stat.S_IMODE(os.stat(path).st_mode)
    except OSError:
        return ""
    return f"{mode:o}" if mode & 0o022 else ""


def _print(results: list[Check], out: TextIO) -> bool:
    ok_all = True
    for label, ok, detail, required in results:
        mark = "ok  " if ok else ("FAIL" if required else "note")
        ok_all = ok_all and (ok or not required)
        print(f"  {mark} {label:<11} {detail}", file=out)
    return ok_all


def doctor(cfg: Config, argv: list[str], out: TextIO | None = None) -> int:
    """`cct doctor`: print the checks, write nothing. rc 1 when a required one fails."""
    out = sys.stdout if out is None else out
    if argv == ["--json"]:
        rows = checks(cfg)
        good = all(ok or not required for _label, ok, _detail, required in rows)
        keys = ("check", "ok", "detail", "required")
        print(json.dumps({"ok": good, "checks": [dict(zip(keys, r)) for r in rows]}), file=out)
        return 0 if good else 1
    if argv == ["tmux-cgroup"]:
        from .tmuxctl import Tmux

        return tmuxscope.check(Tmux(cfg), out)
    if argv:
        # PLG-01: a plugin may register a sub-check by name (the devices plugin's
        # hid-lockdown); it has the same read-only contract as the core one.
        from . import plugins

        fn = plugins.DOCTOR_CHECKS.get(argv[0])
        if fn is not None and len(argv) == 1:
            return fn(cfg, out)
        extra = f"|{','.join(sorted(plugins.DOCTOR_CHECKS))}" if plugins.DOCTOR_CHECKS else ""
        raise usage(f"cct: usage: cct doctor [tmux-cgroup{extra}] | --json")
    print("cct doctor (read-only):", file=out)
    return 0 if _print(checks(cfg), out) else 1


def _default_human() -> str:
    user = re.sub(r"[^a-z0-9-]", "-", (os.environ.get("USER") or "").lower()).strip("-")[:32]
    return user or "human"


def _template(human: str, root: str) -> str:
    lines = [
        "# cct profile. KEY=VALUE, one per line; the environment overrides this file.",
        "# Every key is listed in docs/CONFIG.md. Written once by `cct init`; edit freely.",
        "",
        "# the label your own sends carry on the bus and in agent panes",
        f"CCT_HUMAN={human}",
        "",
    ]
    if root:
        lines += [
            "# your projects folder: `--project x` finds it in here",
            f'CCT_ROOT="{root}"',
            "# a project directly in that folder is fine although it is no org folder",
            "CCT_ALLOW_TOPDIR=1",
            "# new agents start in the folder you run cct from, not in the projects folder",
            "CCT_START_IN=here",
            "",
        ]
    return "\n".join(lines)


def _parse_init(argv: list[str]) -> tuple[str, str, bool]:
    human, root, yes = "", "", False
    it = iter(argv)
    for a in it:
        if a == "--human":
            human = next(it, "")
        elif a == "--root":
            root = next(it, "")
        elif a in ("--yes", "-y"):
            yes = True
        else:
            raise usage("cct: usage: cct init [--human NAME] [--root DIR] [--yes]")
    if human and not _NAME.fullmatch(human):
        raise usage("cct: --human must be 1-32 characters of a-z, 0-9 and '-'")
    if root and not os.path.isabs(root):
        raise usage("cct: --root must be an absolute path")
    return human, root, yes


def _check_root(cfg: Config, root: str) -> None:
    """Refuse a --root that the profile cannot hold, or that cannot be a projects folder."""
    if any(c in root for c in '"$`\\\n\r'):
        raise usage("cct: --root must not contain a quote, $, backtick, backslash or line break")
    if not os.path.isdir(root):
        raise usage(f"cct: --root {root} is not a folder: create it first")
    real = os.path.realpath(root)
    state = os.path.realpath(cfg.cct_dir)
    if real in ("/", os.path.realpath(cfg.home), state) or real.startswith(state + os.sep):
        raise usage(f"cct: --root {root} cannot hold projects: pick a folder of their own")
    if not os.access(root, os.W_OK):
        raise usage(f"cct: --root {root} is not writable")


def _ask_human(default: str) -> str:
    ans = input(f"your label on the bus [{default}]: ").strip()
    if ans and not _NAME.fullmatch(ans):
        raise usage("cct: label must be 1-32 characters of a-z, 0-9 and '-'")
    return ans or default


def init(cfg: Config, argv: list[str], out: TextIO | None = None) -> int:
    """`cct init [--human NAME] [--root DIR] [--yes]`: check, then write a profile if none."""
    out = sys.stdout if out is None else out
    human, root, yes = _parse_init(argv)
    if root:
        _check_root(cfg, root)
    print("cct init:", file=out)
    ok = _print(checks(cfg), out)
    prof = profile_path(cfg)
    if os.path.exists(prof):
        print(f"profile {prof} exists: left untouched.", file=out)
    elif not ok:
        print("fix the FAIL lines above, then run `cct init` again (nothing written).", file=out)
    else:
        human = human or _default_human()
        if not argv and sys.stdin.isatty() and not yes:
            human = _ask_human(human)
        privdirs.makedirs(os.path.dirname(prof))
        fd = os.open(prof, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            os.fchmod(fh.fileno(), 0o600)  # the umask must not narrow it either
            fh.write(_template(human, root))
        print(f"wrote {prof} (CCT_HUMAN={human}).", file=out)
    if ok:
        print(_next_step(cfg), file=out)
    return 0 if ok else 1
