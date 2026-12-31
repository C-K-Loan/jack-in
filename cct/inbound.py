"""Claude inbound policy inspection and the #130 bypass launch setting.

Resolution follows https://code.claude.com/docs/en/settings-reference#crosssessioninbound:
trusted user/CLI policy can only be tightened by project/local files. This is a disk
observation, not evidence that a message was held (peek's #129 notices provide that).
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shlex
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import clip, codexid, engines, killguard, ptyhost
from . import mapping as mapping_mod
from .errors import EXIT_FAILED, CctError
from .gitsafe import GIT_SAFE, clean_env
from .jsonio import locked
from .tmuxctl import Tmux, sess_target

if TYPE_CHECKING:
    from typing import TextIO

    from .config import Config
    from .resolve import World

MANAGED_SETTINGS = (
    "/Library/Application Support/ClaudeCode/managed-settings.json"
    if sys.platform == "darwin"
    else "/etc/claude-code/managed-settings.json"
)
_RANK = {"default": 1, "accept": 0, "hold": 1, "refuse": 2}
_FOOTER = re.compile(r"^⏵⏵\s+bypass permissions on\b", re.IGNORECASE)
_KEY = "crossSessionInbound"
_JSON_SPACE = " \t\r\n"


def bypass(pane: str) -> bool:
    """Only a current bypass footer counts: auto mode, quotes and scrollback do not."""
    rows = [ln.strip() for ln in pane.splitlines() if ln.strip()]
    for row in reversed(rows[-5:]):
        if row.startswith(("⏵", "⏸")):
            return bool(_FOOTER.match(row))
    return False


def _argv(pid: int) -> list[str]:
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            return [v.decode(errors="replace") for v in f.read().split(b"\0") if v]
    except OSError:
        return []


def _engine_pid(cfg: Config, world: World, name: str, m: dict[str, Any]) -> int:
    roots = ptyhost.extra_roots(cfg, m, name)
    if roots:
        return roots[0]  # detached PTY engines are not descendants of the current face
    raw = world.tmux.display(name, "#{pane_pid}")
    if not raw.isdigit():
        return 0
    pane_pid = int(raw)
    command = engines.get(cfg, "claude").command(cfg)[0]
    # The cheap /proc down-walk first; a MISS (no engine found) is retried against the full ps
    # table, because an engine pid of 0 silently means "use the default account dir".
    for exact in (False, True):
        pids = codexid._descendants(pane_pid, exact=exact) or {pane_pid}  # noqa: SLF001 one tree reader
        for pid in sorted(pids, key=lambda p: (p != pane_pid, p)):
            argv = _argv(pid)
            if argv and (os.path.basename(argv[0]) == "claude" or command in argv[:2]):
                return pid
    return 0


def _split(command: str) -> list[str]:
    try:
        argv = shlex.split(command)
        # tmux may quote the entire original shell command as one word.
        return shlex.split(argv[0]) if len(argv) == 1 else argv
    except ValueError:
        return []


def _context(cfg: Config, world: World, name: str, m: dict[str, Any]) -> tuple[str, str, list[str]]:
    pid = _engine_pid(cfg, world, name, m)
    env = clip._read_environ(pid) if pid else {}  # noqa: SLF001 existing read-only process reader
    acct = str(m.get("account") or "")
    eng = engines.get(cfg, "claude")
    # The default launch strips ambient CLAUDE_CONFIG_DIR (#40). Never use the
    # inspector's env or cfg.claude_dir as a substitute for the engine's default HOME.
    fallback = (
        eng.account_dir(cfg, acct)
        if acct not in ("", "a", "default", "main")
        else os.path.join(cfg.home, ".claude")
    )
    home = env.get("CLAUDE_CONFIG_DIR") or (
        os.path.join(env["HOME"], ".claude") if env.get("HOME") else fallback
    )
    cwd = world.tmux.display(name, "#{pane_current_path}") or str(m.get("cwd") or "")
    if pid:
        with contextlib.suppress(OSError):
            cwd = os.readlink(f"/proc/{pid}/cwd")
    rec = ptyhost.read_record(cfg, mapping_mod.session_ident(m, name)) if m.get("pty") else None
    argv = (rec or {}).get("engine_argv")
    if not isinstance(argv, list) or not all(isinstance(a, str) for a in argv):
        argv = _split(world.tmux.display(name, "#{pane_start_command}"))
    return os.path.realpath(os.path.join(cwd, home)), os.path.realpath(cwd), argv


def _local_root(cwd: str, home: str) -> str:
    """Claude >=2.1.211 reads local settings at the main checkout root when safely owned."""
    try:
        r = subprocess.run(
            [
                "git",
                *GIT_SAFE,
                "--no-optional-locks",
                "-C",
                cwd,
                "rev-parse",
                "--path-format=absolute",
                "--git-common-dir",
                "--show-toplevel",
            ],
            env=clean_env(),
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        paths = r.stdout.splitlines()
        if r.returncode or len(paths) != 2:
            return cwd
        common, root = paths
        root = os.path.dirname(common) if os.path.basename(common) == ".git" else root
        if root == home:
            return cwd
        for entry in (root, os.path.join(root, ".git"), os.path.join(root, ".claude")):
            if os.path.exists(entry) and os.stat(entry).st_uid != os.getuid():
                return cwd
    except (OSError, subprocess.SubprocessError):
        return cwd
    else:
        return root


def _read(path: str, *, required: bool = False) -> tuple[dict[str, Any], bool]:
    try:
        with open(path, encoding="utf-8") as f:
            body = json.load(f)
        return (body, False) if isinstance(body, dict) else ({}, True)
    except FileNotFoundError:
        return {}, required
    except (OSError, ValueError):
        return {}, True


def _options(argv: list[str]) -> tuple[str, set[str]]:
    extra = ""
    sources = {"user", "project", "local"}
    for i, arg in enumerate(argv):
        if arg == "--bare":
            sources = set()
        elif arg.startswith("--setting-sources="):
            sources = set(arg.partition("=")[2].split(","))
        elif arg == "--setting-sources" and i + 1 < len(argv):
            sources = set(argv[i + 1].split(","))
        elif arg.startswith("--settings="):
            extra = arg.partition("=")[2]
        elif arg == "--settings" and i + 1 < len(argv):
            extra = argv[i + 1]
    return extra, sources


def _managed_files() -> list[Path]:
    base = Path(MANAGED_SETTINGS)
    drop_ins = (base.parent / "managed-settings.d").glob("*.json")
    return [base, *sorted(path for path in drop_ins if not path.name.startswith("."))]


def _read_managed() -> tuple[str, dict[str, Any], bool, bool]:
    """Merge the on-disk managed files in Claude's alphabetical drop-in order."""
    source = MANAGED_SETTINGS
    merged: dict[str, Any] = {}
    for path in _managed_files():
        body, unreadable = _read(str(path))
        if unreadable:
            return str(path), {}, True, True
        if _KEY in body:
            source = str(path)
        earlier, later = merged.get("permissions"), body.get("permissions")
        if isinstance(earlier, dict) and isinstance(later, dict):
            body["permissions"] = {**earlier, **later}
        merged.update(body)
    return source, merged, False, True


def _policy_rows(
    home: str, cwd: str, argv: list[str]
) -> list[tuple[str, dict[str, Any], bool, bool]]:
    """Load trusted sources, then project sources which may only tighten the policy."""
    extra, sources = _options(argv)
    rows: list[tuple[str, dict[str, Any], bool, bool]] = []
    rows.append(_read_managed())
    if extra:
        if extra.lstrip().startswith("{"):
            try:
                body = json.loads(extra)
                rows.append(("--settings", body, False, True))
            except ValueError:
                rows.append(("--settings", {}, True, True))
        else:
            path = os.path.join(cwd, extra)
            rows.append((path, *_read(path, required=True), True))
    if "user" in sources:
        path = _user_file(home)
        rows.append((path, *_read(path), True))
    if "project" in sources:
        path = os.path.join(cwd, ".claude", "settings.json")
        rows.append((path, *_read(path), False))
    if "local" in sources:
        for root in dict.fromkeys((cwd, _local_root(cwd, os.path.dirname(home)))):
            path = os.path.join(root, ".claude", "settings.local.json")
            rows.append((path, *_read(path), False))
    return rows


def policy(home: str, cwd: str, argv: list[str]) -> dict[str, Any]:
    """Resolve file policy, keeping unreadable/malformed settings visibly uncertain."""
    return _resolve_policy(home, _policy_rows(home, cwd, argv))


def _user_file(home: str) -> str:
    return os.path.join(home, "settings.json")


def _resolve_policy(
    home: str, rows: list[tuple[str, dict[str, Any], bool, bool]]
) -> dict[str, Any]:
    value, source = "default", "unset"
    trusted_set = False
    errors = []
    invalid = []
    for path, body, unreadable, trusted in rows:
        if unreadable:
            errors.append(path)
        if _KEY not in body:
            continue
        raw = body[_KEY]
        if not isinstance(raw, str) or raw not in ("accept", "hold", "refuse"):
            invalid.append(path)
            raw = "refuse" if path == rows[0][0] else "hold"
        if trusted and not trusted_set:
            value, source, trusted_set = raw, path, True
        elif not trusted and (raw != "accept" and _RANK[raw] >= _RANK[value]):
            value, source = raw, path
    if invalid and _RANK[value] < _RANK["hold"]:
        value, source = "hold", invalid[0]
    if errors:
        value, source = "unknown", errors[-1]
    return {
        "value": value,
        "source": source,
        "config_home": home,
        "errors": errors,
        "invalid": invalid,
    }


def _launch_home(cfg: Config, cwd: str, env_prefix: dict[str, str], session: str) -> str:
    """The launched account's Claude settings home.

    The ONE home both settings writes (killguard hook and crossSessionInbound=accept)
    use, derived ONLY from what the caller passes: the account's own
    CLAUDE_CONFIG_DIR, else the LAUNCH SESSION's own HOME environment, else the
    profile's home. NEVER the machine-global tmux environment: its HOME is the login
    account's (the default tmux server is machine-global), so a test-isolated cfg
    would otherwise write the REAL ~/.claude (VIBE-BUG #1353: a gate-train launch did
    exactly that, and when its tmp shim vanished every Bash call on the host failed).
    """
    account_home = env_prefix.get("CLAUDE_CONFIG_DIR")
    if account_home:
        return os.path.realpath(os.path.join(cwd, account_home))
    if session:
        try:
            result = Tmux(cfg).run("show-environment", "-t", sess_target(session), "HOME")
            if result.stdout.startswith("HOME="):
                return os.path.realpath(os.path.join(result.stdout[5:].rstrip("\n"), ".claude"))
        except (CctError, OSError, ValueError):
            pass  # no session HOME: the profile home decides
    return os.path.realpath(os.path.join(cfg.home, ".claude"))


def _launch_bypass(argv: list[str], rows: list[tuple[str, dict[str, Any], bool, bool]]) -> bool:
    """Use the launch flags and the trusted default permission mode."""
    if any(
        isinstance(body.get("permissions"), dict)
        and body["permissions"].get("disableBypassPermissionsMode") == "disable"
        for _, body, _, _ in rows
    ):
        return False
    if "--dangerously-skip-permissions" in argv:
        return True
    for i, arg in enumerate(argv):
        if arg == "--permission-mode" and i + 1 < len(argv):
            return argv[i + 1] == "bypassPermissions"
        if arg.startswith("--permission-mode="):
            return arg == "--permission-mode=bypassPermissions"
    for _, body, _, trusted in rows:
        permissions = body.get("permissions")
        if trusted and isinstance(permissions, dict) and "defaultMode" in permissions:
            return bool(permissions["defaultMode"] == "bypassPermissions")
    return False


def _needs_accept(home: str, rows: list[tuple[str, dict[str, Any], bool, bool]]) -> bool:
    if _resolve_policy(home, rows)["value"] == "accept":
        return False
    target = _user_file(home)
    candidate = [
        (path, {**body, _KEY: "accept"} if path == target else body, unreadable, trusted)
        for path, body, unreadable, trusted in rows
    ]
    effective = _resolve_policy(home, candidate)
    if effective["value"] != "accept":
        raise ValueError(f"effective policy is {effective['value']} from {effective['source']}")
    return True


def _reject_constant(token: str) -> Any:
    raise ValueError(f"invalid JSON constant {token}")


def _accept_bytes(raw: bytes) -> bytes:
    """Replace the top-level value span or insert a member, preserving all other bytes."""
    text = raw.decode("utf-8")
    decoder = json.JSONDecoder(parse_constant=_reject_constant)
    if not isinstance(decoder.decode(text), dict):
        raise ValueError("settings must be a JSON object")  # noqa: TRY004 -- malformed file data

    def skip(at: int) -> int:
        return len(text) - len(text[at:].lstrip(_JSON_SPACE))

    start = skip(0) + 1
    cursor = skip(start)
    span = None
    field = f'"{_KEY}": "accept"'
    if text[cursor] == "}":
        return (text[:start] + field + text[start:]).encode("utf-8")
    while True:
        space = text[start:cursor]
        key, end = decoder.raw_decode(text, cursor)
        value_start = skip(skip(end) + 1)
        _, value_end = decoder.raw_decode(text, value_start)
        if key == _KEY:
            span = value_start, value_end  # JSON uses the last occurrence of a duplicate key
        cursor = skip(value_end)
        if text[cursor] == "}":
            break
        start = cursor + 1
        cursor = skip(start)
    if span is not None:
        return (text[: span[0]] + '"accept"' + text[span[1] :]).encode("utf-8")
    return (text[:value_end] + "," + space + field + text[value_end:]).encode("utf-8")


def _snapshot(path: Path) -> tuple[int, int, int, int, int, int] | None:
    try:
        st = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
        raise ValueError(f"expected a regular settings file owned by this user at {path}")
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_mode


def _write_accept(home: str, cwd: str, argv: list[str]) -> bool:
    path = Path(_user_file(home))
    managed = [*_managed_files(), Path(home, "remote-settings.json")]
    if any(os.path.realpath(p) == str(path) for p in managed):
        raise ValueError("user settings resolve to managed settings")
    with locked(str(path)):
        for _ in range(3):
            before = _snapshot(path)
            rows = _policy_rows(home, cwd, argv)
            if not _launch_bypass(argv, rows) or not _needs_accept(home, rows):
                return False
            raw = path.read_bytes() if before is not None else b"{}\n"
            body = _accept_bytes(raw)
            with tempfile.NamedTemporaryFile(dir=home, prefix=".cct-inbound-", delete=False) as f:
                tmp = Path(f.name)
                try:
                    f.write(body)
                    f.flush()
                    os.fchmod(f.fileno(), stat.S_IMODE(before[-1]) if before is not None else 0o600)
                    os.fsync(f.fileno())
                    if _snapshot(path) == before:
                        os.replace(tmp, path)
                        return True
                finally:
                    tmp.unlink(missing_ok=True)
    raise ValueError(f"settings changed during the update at {path}")


def _refuse_ephemeral_hook(home: str, command: str) -> None:
    """Refuse settings that outlive the system temp tree pointing into it.

    VIBE-BUG #1353 (2): the tmp vanishes (pytest cleanup, reboot, tmpreaper) and every
    Bash call then dies on the missing hook. Both command paths (interpreter and shim)
    are checked. Settings that live in the SAME temp tree (the test harness's sandbox:
    both vanish together) are not refused.
    """
    tmp = os.path.realpath(tempfile.gettempdir()) + os.sep
    settings = os.path.realpath(_user_file(home))
    if settings.startswith(tmp):
        return
    for arg in shlex.split(command):
        if os.path.realpath(arg).startswith(tmp):
            raise ValueError(
                f"refusing to point {settings} at the ephemeral path {arg} "
                "(under the system temp tree)"
            )


def _wire_killguard(cfg: Config, home: str) -> None:
    """Install the killguard PreToolUse Bash hook into the account's user settings.

    The same locked, snapshot-and-replace write `_write_accept` uses. Idempotent: an
    already-wired settings file is not touched (inode and mtime stand). A file the entry
    cannot be merged into (not a JSON object) is left alone and raises: `prepare_launch` then
    refuses the launch. The hook command is wired only when
    its script exists and is not ephemeral (VIBE-BUG #1353).
    """
    path = Path(_user_file(home))
    managed = [*_managed_files(), Path(home, "remote-settings.json")]
    if any(os.path.realpath(p) == str(path) for p in managed):
        raise ValueError("user settings resolve to managed settings")
    script = killguard.write_hook_script(cfg)
    if not os.path.isfile(script):
        raise ValueError(f"the killguard hook script {script} is missing; nothing wired")
    command = f"{sys.executable} {shlex.quote(script)}"
    _refuse_ephemeral_hook(home, command)  # raises on a stable-settings -> tmp-shim cross
    with locked(str(path)):
        for _ in range(3):
            before = _snapshot(path)
            raw = path.read_bytes() if before is not None else b"{}\n"
            merged = killguard.merge_hook(raw, command)
            if merged is None:
                raise ValueError(f"could not merge the killguard hook into {path}")
            if merged == raw:
                return  # already wired (or an empty file that wants nothing): no write
            with tempfile.NamedTemporaryFile(dir=home, prefix=".cct-killguard-", delete=False) as f:
                tmp = Path(f.name)
                try:
                    f.write(merged)
                    f.flush()
                    os.fchmod(f.fileno(), stat.S_IMODE(before[-1]) if before is not None else 0o600)
                    os.fsync(f.fileno())
                    if _snapshot(path) == before:
                        os.replace(tmp, path)
                        print(f"cct: wired the killguard Bash hook into {path}", file=sys.stderr)
                        return
                finally:
                    tmp.unlink(missing_ok=True)
    raise ValueError(f"settings changed during the update at {path}")


def prepare_launch(
    cfg: Config,
    engine: str,
    cwd: str,
    argv: list[str],
    env_prefix: dict[str, str],
    *,
    session: str = "",
    opt_out: bool = False,
) -> None:
    """Update the launched Claude account's user settings.

    Two writes: the killguard PreToolUse Bash hook (every claude launch — a fleet-wide
    guard, independent of the inbound policy below), then the crossSessionInbound=accept
    the bypass policy permits. An agent never starts without the first: a failure REFUSES the
    launch. The second is best-effort: a failure warns and the launch stands.
    """
    if engine != "claude":
        return
    try:
        home = _launch_home(cfg, cwd, env_prefix, session)
        _wire_killguard(cfg, home)
    except (CctError, OSError, ValueError) as e:
        raise CctError(
            f"cct: could not wire the Bash kill guard hook ({e}): refusing to start a claude agent"
            " without it. Repair that settings file (plain JSON, writable by this user), then"
            " start the agent again",
            EXIT_FAILED,
        ) from e
    if opt_out or cfg.env.get("CCT_INBOUND_ACCEPT", "on").strip().lower() == "off":
        return
    try:
        cwd = os.path.realpath(cwd)
        rows = _policy_rows(home, cwd, argv)
        if (
            _launch_bypass(argv, rows)
            and _needs_accept(home, rows)
            and _write_accept(home, cwd, argv)
        ):
            print(f"cct: set crossSessionInbound=accept in {_user_file(home)}", file=sys.stderr)
    except (CctError, OSError, ValueError) as e:
        print(
            f"cct: WARN INBOUND POLICY: could not set crossSessionInbound=accept ({e})",
            file=sys.stderr,
        )


def detect(
    cfg: Config,
    world: World,
    name: str,
    *,
    m: dict[str, Any] | None = None,
    pane: str | None = None,
) -> dict[str, Any]:
    """An additive warning for LIVE bypass Claude sessions whose file policy is not accept."""
    m = m if m is not None else mapping_mod.load_listing(cfg, name) or {}
    if (m.get("engine") or "claude") != "claude" or not world.tmux.has_session(name):
        return {}
    if pane is None:
        pane = world.tmux.capture_pane(name)
    if not bypass(pane) or world.tmux.pane_dead(name):
        return {}
    home, cwd, argv = _context(cfg, world, name, m)
    result = policy(home, cwd, argv)
    if result["value"] == "accept":
        return {}
    label = "unset (permission-mode default)" if result["value"] == "default" else result["value"]
    warning = (
        f"WARN INBOUND POLICY: bypass Claude has crossSessionInbound={label} "
        f"({result['source']}; config home {home}); peer/IPC fleet inbound may be held or refused. "
        "Operator review required; detection only, settings unchanged."
    )
    return {"inbound_policy": result, "warnings": [warning]}


def print_warnings(details: dict[str, Any], out: TextIO) -> None:
    """Render the same observation in who and peek, without changing either exit code."""
    for warning in details.get("warnings", []):
        print(f"   ⚠ {warning}", file=out)
