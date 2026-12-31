r"""SPAWN-TRUST: pre-trust the exact spawn cwd so a trust dialog cannot park a spawn (unit H).

WHY. User: "cct is not handling this ... agent spawned remotely and janked up, can we handle that
properly pls." Third sighting of the class in two days: a spawn into a never-before-seen cwd hits
the claude workspace-trust modal and PARKS until a human presses Enter. The spawner chose that cwd
deliberately, so trusting it is SPAWNER INTENT -- answer the question before the engine asks it.

NOT BY DRIVING THE DIALOG. The modal is version-unstable: older builds default to "No, exit",
2.1.310 defaults to "Yes, I trust this folder", so anything that TYPES at it inherits that
instability and one upgrade turns "accept" into "exit". cct already has that shape for one engine
(`Engine.trust_prompt` + `send_enter`, lifecycle's ready-poll), and it is default-POSITION
dependent by construction. Pre-trust is position-independent: it writes the answer the dialog would
have recorded, so the dialog never appears.

FOUR THINGS WERE MEASURED BEFORE A LINE OF THIS WAS WRITTEN, because each one would have been a
silent defect:

1. THE FILE IS NOT WHERE `cfg` POINTS. The live default-account config is `$HOME/.claude.json`
   (226 KB, 101 top-level keys, rewritten while sessions run). `<cfg.claude_dir>/.claude.json`
   existed too and was FOUR DAYS STALE -- a decoy. So the path is resolved from THE ENV THE ENGINE
   WILL RECEIVE, via the ACC machinery, never from `claude_dir`.
2. THE KEY IS THE PHYSICAL PATH. claude is Node and `process.cwd()` goes through `getcwd()`, which
   resolves symlinks: a logical `.../link` cwd is keyed `.../real`. Measured directly, and tmux
   agrees (`pane_current_path` is physical). Pre-trusting the logical spelling writes a key the
   engine never looks up -- trusting nothing while reporting success.
3. THE ENGINE REPLACES THE FILE, SO A FLOCK ON IT PROTECTS NOTHING. Sampled every 2 s for 6
   minutes: 6 writes across two files, and THE INODE CHANGED EVERY TIME (78145342 -> 78145552 ->
   78145500), with inode numbers recurring as tmp files churn. claude writes tmp+rename, so a lock
   on the path is a lock on an inode nobody will write to again. The guard that does work is a
   pre-swap re-stat plus a bounded retry (see `_pretrust`).
4. THE ENGINE'S BYTES ARE REPRODUCIBLE ON EVERY LIVE CONFIG MEASURED, WITH ONE KNOWN LIMIT.
   `json.dumps(obj, indent=2, ensure_ascii=False)` with NO trailing newline is BYTE-IDENTICAL to
   all three live config files (226511, 120700 and 32157 bytes).
   THE LIMIT, found by cct-rev-lastact against node itself and reproduced here: Python zero-pads
   single-digit negative exponents where JS does not -- node writes `1e-7`, Python writes `1e-07`
   -- so a config holding such a float is reserialised in that one position. It round-trips to the
   same value, the engine re-reads it, and the write is idempotent so there is no churn; what is
   wrong is only the universal CLAIM. None of the three live configs contains one. So: "byte-
   identical on every config measured, with the exponent spelling as the known boundary" rather
   than "byte-for-byte, always".

`jsonio` IS DELIBERATELY NOT USED, and the boundary is the point: its bytes are FROZEN with
`ensure_ascii` and no `indent=2` option, so it cannot reproduce this file -- and changing it would
break the contract every cct store depends on. `jsonio` owns CCT's files; this module owns a
FOREIGN file and must match the foreign shape.

NEVER FATAL. A failure here leaves the spawn exactly as it is today -- possibly parked -- which is
strictly better than failing a spawn outright, and it is surfaced on stderr rather than swallowed.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import subprocess
import sys
import time
from typing import TYPE_CHECKING, Any

from . import privdirs

if TYPE_CHECKING:
    from .config import Config
    from .engines import Engine

__all__ = [
    "NOTICE_SEEN",
    "TRUST_KEY",
    "config_file",
    "dump_lists",
    "list_file",
    "parse_lists",
    "pretrust",
    "pretrust_list",
    "seed_notices",
    "trust_key",
]

# The flag a hand-accepted claude dialog writes. Measured present on 81/81 and 20/20 project
# entries of the two live configs, and the one single-key entry in each file carries ONLY this.
TRUST_KEY = "hasTrustDialogAccepted"
# Attempts for the read-modify-swap when a concurrent writer replaces the file under us. Three is
# not a guess: writes were measured at roughly one per file per 100 s, so two collisions in a row
# would be a far rarer event than the spawn itself.
_ATTEMPTS = 3


def config_file(cfg: Config, engine: Engine, env_prefix: dict[str, str]) -> str:
    """The config file the LAUNCHED engine will read, or "" when it has no pre-trust surface.

    TWO RUNGS ONLY, AND THE MISSING THIRD ONE IS THE POINT. The account's config-home override
    (the ACC machinery: `_account_env` puts it in `env_prefix` for a non-default account), else
    `$HOME`. There is deliberately NO "ambient value cct was invoked with" rung, which the first
    version had: `_immunity_unset` STRIPS `engine.config_home_env` from the child whenever the
    account does not set it (#40 -- a planted `tmux setenv -g` must not re-identify a session,
    pinned by test_auth_12), so on a default-account spawn the engine NEVER sees an ambient value
    and reads `$HOME/.claude.json` regardless. Honouring one here would have written a file the
    engine does not read -- the same decoy as using `cfg.claude_dir`, one layer down.

    `cfg.env` RATHER THAN `os.environ`: the harness builds its env from scratch, so resolving
    through `cfg` is what lets a sandboxed HOME keep the suite out of the human's live config.
    """
    if not engine.trust_file or engine.built_in_fake(cfg):
        return ""
    home = env_prefix.get(engine.config_home_env) if engine.config_home_env else ""
    home = home or cfg.env.get("HOME") or os.path.expanduser("~")
    return os.path.join(home, engine.trust_file)


def trust_key(cwd: str) -> str:
    """The exact key the engine will look up: the PHYSICAL path of this one directory.

    `realpath` because `process.cwd()` resolves symlinks (measured); EXACTLY this directory, never
    a parent and never recursive, which is the unit's scope guard.
    """
    return os.path.realpath(cwd)


def _dump(obj: Any) -> str:
    """The engine's own serialisation, measured byte-identical on all three live configs."""
    return json.dumps(obj, indent=2, ensure_ascii=False)


def _fingerprint(path: str) -> tuple[int, int, int, int] | None:
    """(inode, size, mtime_ns, mode), or None when absent.

    The INODE is the load-bearing part: the engine swaps the file in by rename, so its identity
    changes even when the size does not -- measured, size held at 226589 across two swaps.

    THE MODE RIDES ALONG so `_swap` needs no second `os.stat`, and that removed a branch rather
    than covering one. The first version read the mode separately with its own `except OSError`
    fallback, which is only reachable if the file is DELETED between the two calls -- a window
    tmp+rename does not have, so it could be driven only by a contrived patch. One stat, no
    window, and a chmod mid-flight now aborts the swap like any other change, which is right:
    somebody is touching the file.
    """
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_ino, st.st_size, st.st_mtime_ns, st.st_mode & 0o777)


def pretrust(cfg: Config, engine: Engine, env_prefix: dict[str, str], cwd: str) -> str:
    """Mark exactly `cwd` trusted in the engine's config. Returns the disposition, never raises.

    Dispositions: `unsupported` (engine has no trust surface), `already` (no write -- the common
    case and the reason a restart storm does not rewrite a 226 KB file), `added` (no entry before),
    `flipped` (an entry existed with the flag explicitly false), `unreadable`, `raced`, `failed`.
    """
    if engine.trust_list_file:
        return pretrust_list(cfg, engine, env_prefix, cwd)
    path = config_file(cfg, engine, env_prefix)
    if not path:
        return "unsupported"
    try:
        return _pretrust(path, trust_key(cwd))
    except Exception as e:  # noqa: BLE001 — a parked spawn beats a failed spawn (never fatal)
        print(f"cct: pre-trust of '{cwd}' failed ({e}); the engine may ask", file=sys.stderr)
        return "failed"


# ── list flavour (vibe): the `trusted` / `untrusted` lists of `$VIBE_HOME/trusted_folders.toml`
# MEASURED on Mistral Vibe 3.2.3: the first start in a folder with AGENTS.md or `.vibe/` parks on
# "Trust this folder?" (test/fixtures/vibe-trust.txt); an entry in `trusted` for the physical cwd
# means no dialog (checked live), and a `1`/`2` key press answers it (2 = "Don't trust" is saved
# at once, so a dialog must never be answered blind). The key is the RESOLVED path, like claude's.
# Vibe writes the file whole under an flock on `.trusted_folders.toml.lock` beside it; taking the
# SAME lock makes read-merge-write race-free, so unlike the claude file no retry loop is needed.
# `tomllib` is 3.11+ and cct is stdlib-only on 3.10, so the file is read by a strict reader of the
# one shape vibe writes; ANYTHING else (a table, a comment-only oddity, an escape it cannot decode)
# is "unreadable" and left untouched rather than guessed at.
_STR = re.compile(r"\"(?:[^\"\\\n]|\\.)*\"|'[^'\n]*'")
_SKIP = re.compile(r"(?:\s|#[^\n]*)*")
_HEAD = re.compile(r"(?P<key>trusted|untrusted)[ \t]*=[ \t]*\[")
_LOCK_WAIT_S = 5.0


def list_file(cfg: Config, engine: Engine, env_prefix: dict[str, str]) -> str:
    """The list file the LAUNCHED engine reads: `$VIBE_HOME/<file>`, else `$HOME/.vibe/<file>`."""
    home = env_prefix.get("VIBE_HOME") or cfg.env.get("VIBE_HOME")
    home = (
        os.path.expanduser(home)
        if home
        else os.path.join(cfg.env.get("HOME") or os.path.expanduser("~"), ".vibe")
    )
    return os.path.join(home, engine.trust_list_file)


def parse_lists(text: str) -> dict[str, list[str]] | None:
    """The `trusted` / `untrusted` lists of vibe's file shape, or None when it is not that shape."""
    out: dict[str, list[str]] = {}
    pos = _skip(text, 0)
    while pos < len(text):
        head = _HEAD.match(text, pos)
        if head is None or head["key"] in out:
            return None
        items: list[str] = []
        pos = _skip(text, head.end())
        while text[pos : pos + 1] != "]":
            tok = _STR.match(text, pos)
            if tok is None:  # not a string (or end of text): not the shape vibe writes
                return None
            raw = tok.group()
            try:
                items.append(json.loads(raw) if raw[0] == '"' else raw[1:-1])
            except ValueError:  # a TOML escape JSON does not have: not ours to interpret
                return None
            pos = _skip(text, tok.end())
            if text[pos : pos + 1] == ",":
                pos = _skip(text, pos + 1)
            elif text[pos : pos + 1] != "]":  # two strings with no comma: invalid TOML
                return None
        out[head["key"]] = items
        pos = _skip(text, pos + 1)
    return {"trusted": out.get("trusted", []), "untrusted": out.get("untrusted", [])}


def _skip(text: str, pos: int) -> int:
    """`pos` moved past whitespace and `#` comments."""
    return _SKIP.match(text, pos).end()  # type: ignore[union-attr]  # always matches (maybe empty)


def dump_lists(lists: dict[str, list[str]]) -> str:
    """Vibe's own layout: one string per line, four-space indent, empty list as `key = []`."""
    parts = []
    for key in ("trusted", "untrusted"):
        items = lists[key]
        body = "".join(f"    {json.dumps(v, ensure_ascii=False)},\n" for v in items)
        parts.append(f"{key} = [\n{body}]\n" if items else f"{key} = []\n")
    return "".join(parts)


def pretrust_list(cfg: Config, engine: Engine, env_prefix: dict[str, str], cwd: str) -> str:
    """Append exactly `cwd` to the engine's `trusted` list. Returns the disposition, never raises.

    `already` (no write), `added`, `declined` (the user's own entry in `untrusted`: no dialog
    appears for it, and an explicit refusal is not ours to override), `unreadable`, `locked`
    (vibe held its lock for 5 s), `failed`. Every other entry, in both lists, is kept as it was.
    """
    try:
        return _pretrust_list(list_file(cfg, engine, env_prefix), trust_key(cwd))
    except Exception as e:  # noqa: BLE001 - a parked spawn beats a failed spawn (never fatal)
        print(f"cct: pre-trust of '{cwd}' failed ({e}); the engine may ask", file=sys.stderr)
        return "failed"


def _pretrust_list(path: str, key: str) -> str:
    path = os.path.realpath(path)  # vibe writes through a symlink
    privdirs.makedirs(os.path.dirname(path))
    lock = os.path.join(os.path.dirname(path), f".{os.path.basename(path)}.lock")
    with open(lock, "ab") as lf:
        deadline = time.monotonic() + _LOCK_WAIT_S
        while True:
            try:
                fcntl.flock(lf, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() > deadline:
                    return "locked"
                time.sleep(0.05)
        try:
            with open(path, encoding="utf-8") as fh:
                text = fh.read()
        except FileNotFoundError:
            text = ""
        lists = parse_lists(text)
        if lists is None:
            return "unreadable"
        if key in lists["trusted"]:
            return "already"
        if key in lists["untrusted"]:
            return "declined"
        lists["trusted"].append(key)
        try:
            mode = os.stat(path).st_mode & 0o777
        except FileNotFoundError:
            mode = 0o600  # a decision record: owner-only, like vibe creates it
        tmp = f"{path}.cct-trust.{os.getpid()}"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
        try:
            os.fchmod(fd, mode)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(dump_lists(lists))
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
    return "added"


def _pretrust(path: str, key: str) -> str:
    """The read-modify-swap, retried when a concurrent writer replaces the file under us."""
    path = os.path.realpath(path)  # a config linked into a dotfiles tree stays a link
    for _attempt in range(_ATTEMPTS):
        before = _fingerprint(path)
        obj: Any = {}
        if before is not None:
            try:
                with open(path, encoding="utf-8") as fh:
                    obj = json.load(fh)
            except (OSError, ValueError):
                # A torn or unparseable config is NOT ours to repair: rewriting it from {} would
                # destroy every project entry and credential pointer in it.
                return "unreadable"
        if not isinstance(obj, dict):
            return "unreadable"
        projects = obj.setdefault("projects", {})
        if not isinstance(projects, dict):
            return "unreadable"
        entry = projects.get(key)
        if not isinstance(entry, dict):
            entry = {}
        if entry.get(TRUST_KEY) is True:
            return "already"  # IDEMPOTENT: no write at all, so writes are O(new cwds)
        disposition = "flipped" if TRUST_KEY in entry else "added"
        entry[TRUST_KEY] = True
        projects[key] = entry
        if _swap(path, _dump(obj), before):
            return disposition
    return "raced"


def _swap(path: str, text: str, before: tuple[int, int, int, int] | None) -> bool:
    """Write `text` to `path` atomically, ABORTING if the file changed since `before`.

    The re-stat is as late as it can be -- immediately before `os.replace`, which is itself atomic
    -- so the window where a concurrent rename could be lost is the gap between the stat and the
    swap, microseconds rather than the whole read-modify cycle. It cannot be closed entirely
    against a writer that takes no lock of ours, and the honest statement of the residual risk is:
    if the engine's rename lands in that gap, its delta is lost. Idempotency is what makes that
    acceptable -- a write happens once per never-before-seen cwd, not once per spawn.
    """
    privdirs.makedirs(os.path.dirname(path) or ".")
    tmp = f"{path}.cct-trust.{os.getpid()}"
    # 0600, and from the ORIGINAL when it exists: this file holds account state, and inheriting a
    # 0644 umask on a fresh account would widen it. os.replace keeps the tmp's mode, not the
    # destination's, so the mode must be right BEFORE the swap. Taken from the fingerprint we
    # already have, so there is no second stat and no window between reading the mode and using it.
    mode = before[3] if before is not None else 0o600
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        # fchmod, BECAUSE os.open's MODE ARGUMENT IS MASKED BY THE UMASK and the whole point here
        # is to preserve what the owner chose. Measured (cct-rev-lastact, and I reproduced it): a
        # 0644 config comes back 0640 at umask 0027 and 0600 at umask 0077, silently narrowed,
        # with the disposition still reading `added`. TRU-14 was green only because the
        # interactive umask on this box is 0002. fchmod bypasses the mask and needs no second
        # stat, so the one-stat simplification survives.
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        if _fingerprint(path) != before:
            return False  # replaced under us: drop the tmp and re-read
        os.replace(tmp, path)
        return True
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


# ── #81: startup notices ────────────────────────────────────────────────────────────────────
# A FRESH claude config home (a new account, `cct switch`) stops at a release/announcement notice
# ("Auto mode is now Claude Code's default permission mode ...") before the prompt, so the spawn
# never reads ready and a typed message lands on the notice (the live suite caught it on 2.1.318).
# A seasoned home carries these "seen" flags. They are written the same way the trust flag is:
# answer the question before the engine asks it, never by typing at the screen.
#
# ONLY WHEN ABSENT, never overwrite: a user's own value is the user's. NOT seeded on purpose:
# `hasCompletedOnboarding` (it also gates login/theme, so setting it could skip a login a fresh
# account still needs) and `announcementImpressions` (counters, not a seen flag).
NOTICE_SEEN = ("api-credit-link", "rc-active-badge", "remote-control-auto-on")


def _version_of(argv: list[str]) -> str:
    """`<binary> --version` -> the first token (e.g. 2.1.318), or "" when it cannot be read."""
    try:
        out = subprocess.run(
            [*argv, "--version"],
            capture_output=True,
            text=True,
            timeout=5,
            stdin=subprocess.DEVNULL,
            check=False,
        ).stdout
        return out.split()[0]
    except (OSError, subprocess.SubprocessError, IndexError):
        return ""


def _seed(obj: dict[str, Any], version: Any) -> bool:
    """Add the absent notice flags to `obj`; True when something changed.

    `version` is a callable, only invoked when `lastReleaseNotesSeen` is absent, so a seasoned
    home never pays for a `claude --version` process.
    """
    changed = False
    if "hasResetAutoModeOptInForDefaultOffer" not in obj:
        obj["hasResetAutoModeOptInForDefaultOffer"] = True
        changed = True
    seen = obj.setdefault("seenNotifications", [])
    if isinstance(seen, list):  # a value of any other shape is the engine's business
        missing = [n for n in NOTICE_SEEN if n not in seen]
        if missing:
            seen.extend(missing)
            changed = True
    if "lastReleaseNotesSeen" not in obj:
        v = version()
        if v:
            obj["lastReleaseNotesSeen"] = v
            changed = True
    return changed


def _seed_file(path: str, version: Any) -> str:
    """The read-modify-swap for `seed_notices`, retried when the engine replaces the file."""
    path = os.path.realpath(path)
    for _attempt in range(_ATTEMPTS):
        before = _fingerprint(path)
        obj: Any = {}
        if before is not None:
            try:
                with open(path, encoding="utf-8") as fh:
                    obj = json.load(fh)
            except (OSError, ValueError):
                return "unreadable"
        if not isinstance(obj, dict):
            return "unreadable"
        if not _seed(obj, version):
            return "already"
        if _swap(path, _dump(obj), before):
            return "seeded"
    return "raced"


def seed_notices(cfg: Config, engine: Engine, env_prefix: dict[str, str]) -> str:
    """Pre-seed the engine's startup-notice flags. Returns the disposition, never raises.

    `unsupported` (engine has none), `already` (no write), `seeded`, `unreadable`, `raced`,
    `failed`. Same file, same read-modify-swap and race guard as `pretrust`.
    """
    path = config_file(cfg, engine, env_prefix)
    if not path or not engine.notice_seed:
        return "unsupported"
    # An overridden launch command (CCT_ENGINE_CMD_*) is not the real binary: do not run it.
    probe = engine.override(cfg)
    version = (lambda: "") if probe else (lambda: _version_of(engine.command(cfg)))
    try:
        out = _seed_file(path, version)
    except Exception as e:  # noqa: BLE001 - a parked spawn beats a failed spawn (never fatal)
        print(
            f"cct: seeding startup notices failed ({e}); the engine may show one", file=sys.stderr
        )
        return "failed"
    return out
