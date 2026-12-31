"""All paths + env defaults in ONE place.

Public defaults put cct-owned state under ~/.cct/; a site profile (CCT_PROFILE,
default ~/.cct/config, simple KEY=VALUE lines) can pin legacy paths.
Precedence (CFG-05): CLI flag > env > profile > default.
"""

from __future__ import annotations

import errno
import functools
import os
import re
import socket
import sys
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from . import privdirs
from .errors import EXIT_PROFILE, EXIT_USAGE, CctError

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

_STATE_DIR_KEYS = (
    "CCT_JOURNAL_DIR",
    "CCT_HB_DIR",
    "CCT_MON_DIR",
    "CCT_STATUS_DIR",
    "CCT_INBOX_DIR",
    "CCT_INBOX_ITEMS_DIR",
    "CCT_OUTBOX_DIR",
    "CCT_PTY_DIR",
    "CCT_DB_DIR",
    "CCT_DB_QUEUE_DIR",
    "CCT_FLEET_REPORT_DIR",
    "CCT_TASK_DIR",
    "CCT_RUN_DIR",
    "CCT_KEY_DIR",
    "CCT_TOKEN_DIR",
    "CCT_BACKUP_DIR",
    "CCT_SEND_STAMP_DIR",
)

# Keys whose value is one path that means the same file from every folder: anything else is refused.
# CCT_SETTINGS_FILE holds isolation and privacy; a file that is not found reads as "nothing set".
_PATH_KEYS = ("CCT_SETTINGS_FILE",)

# The stores CCT_DB_STORES may name (`db.STORES` is this list). Here, not in db.py: Config checks
# the setting and must not import sqlite3 for it.
DB_STORES = (
    "orgs",
    "fleet_reports",
    "transcripts",
    "agent_status",
    "tasks",
    "projects",
    "settings",
    "fleet_repos",
    "account_ownership",
    "dash_org_assign",
    "dash_favorites",
    "dash_archive",
    "bus",
    "mappings",
)

__all__ = ["DB_STORES", "DEFAULT_ENGINE", "VALID_ROLES", "Config", "words"]

# Keys a profile may pin (CFG-02); anything else in a profile is unknown and
# warned about (CFG-03 forward-compat).
_KNOWN_PROFILE_KEYS = frozenset(
    [
        "CCT_DIR",
        "CCT_MAP_DIR",
        "CCT_BUS",
        "CCT_BUS_MAX_BYTES",  # bus segment size before it rotates (every generation kept); per host
        "CCT_HEADLESS_RETENTION_HOURS",  # hours before pane-less rows move to headless/archive/
        "CCT_HB_DIR",
        "CCT_INBOX_DIR",
        "CCT_OUTBOX_DIR",
        "CCT_PTY_HOLD_MAX",  # hard cap (s) on holding the human keyboard for a draft stash
        "CCT_PTY_ORPHAN_TTL",  # seconds a pty engine outlives a dead tmux server (3600; 0 = off)
        "CCT_PTY_DIR",  # #112: pty-host sockets + records (default CCT_DIR/pty, 0700)
        "CCT_SPAWN_HOST",  # where a NEW agent spawns by default (a hosts alias); unset = here
        "CCT_PTY_DEFAULT",  # fresh launches and legacy revives without a recorded PTY mode
        "CCT_MCP_DEFAULT",
        "CCT_MCP_PROFILE",  # core (default) or full: which tools a spawned session gets
        "CCT_INBOUND_ACCEPT",
        "CCT_MON_DIR",
        "CCT_STATUS_DIR",
        "CCT_KEY_DIR",
        "CCT_ACCT_MAP",
        "CCT_SETTINGS_FILE",
        "CCT_DASH_FLEET_REPOS",
        "CCT_DASH_ORG_ASSIGN",
        "CCT_DASH_FAVS",
        "CCT_DASH_NEEDS_ARCHIVE",
        "CCT_BACKUP_DIR",
        "CCT_ROOT",
        "CCT_CLAUDE_DIR",
        "CCT_CODEX_DIR",
        "CCT_OPENCODE_DIR",
        "CCT_REGISTRY_FILE",
        "CCT_CHANNELS",
        "CCT_PLUGINS",  # comma list of plugins loaded at startup (default empty: none)
        "CCT_PLUGIN_CALLS_PYTHON",  # calls plugin: python that runs the call helper
        "CCT_PLUGIN_CALLS_PROJECT",  # calls plugin: project of the identity a Call press registers
        "CCT_PLUGIN_CALLS_FLEET",  # calls plugin: fleet of that identity
        "CCT_PLUGIN_CALLS_INTO",  # calls plugin: sessions on other computers to call
        "CCT_PLUGIN_CELLCLAUDE_HIDE",  # cellclaude plugin: more folders its proxy must not read
        "CCT_PLUGIN_KANBAN_GH_TOKEN_FILE",  # kanban plugin: token file for its gh lookups
        "CCT_PLUGIN_KANBAN_GH_TOKEN_CMD",  # kanban plugin: command printing that token
        "CCT_HOOK_PRIVATE_FLEETS",  # private fleets the hooks may also run for (default none)
        "CCT_HOOK_STATE",  # command run (args + JSON) when an agent's state changes; unset = off
        "CCT_HOOK_STATES",  # which new states fire it: idle,blocked,waiting,done,crashed,working
        "CCT_HOOK_READY",  # quality gate run before a task goes ready; exit 2 vetoes; unset = off
        "CCT_HOOK_TIMEOUT",  # seconds before a hook command is killed (default 5, 1..60)
        "CCT_PLUGIN_PREVIEW_PORTS",  # preview plugin: the only loopback ports the dash relays
        "CCT_SEND_THROTTLE",
        "CCT_SEND_LOCK_TIMEOUT",
        "CCT_LEDGER_LOCK_RETRY_S",  # how long a send-ledger update retries for its lock
        "CCT_SEND_SETTLE_TIMEOUT",
        "CCT_SEND_TOTAL_TIMEOUT",
        "CCT_SEND_VERIFY_TIMEOUT",
        "CCT_SEND_QUEUED_GRACE",  # BUSY-FAST: how long a PROVEN-queued send still waits for rc 0
        "CCT_REMOTE_DEADLINE",  # BUSY-FAST: sender-side cap on one remote send hop
        "CCT_REMOTE_PROBE_DEADLINE",  # cap on every NON-send hop (handshake, simple, hosts, top)
        "CCT_BROADCAST_WORKERS",  # BUSY-FAST: bounded-parallel broadcast fan-out (1 = sequential)
        "CCT_SEND_MAX_ATTEMPTS",
        "CCT_SEND_FAST",
        "CCT_SEND_WAIT_IDLE",
        "CCT_OUTBOX_RETRY",  # cct-19: 0 = no background retrier for queued cross-host sends
        "CCT_OUTBOX_AUTOREPLAY",  # 0 = a parked (rc 5 QUEUED) send starts no background replayer
        "CCT_PTY_STALE_QUIET",  # s of human silence after which an empty box beats a stuck tracker
        "CCT_OUTBOX_RETRY_BASE",  # cct-19: first backoff wait of the retrier, seconds
        "CCT_OUTBOX_BATCH",  # M24: 0 = one ssh hop per queued row (kill switch for batching)
        "CCT_OUTBOX_WARN_MIN",  # cct-19: `cct outbox` warns when a queued message is this old
        "CCT_SEND_LOCK",
        "CCT_SEND_STAMP",
        "CCT_SEND_STAMP_DIR",
        "CCT_SEND_TRANSPORT",
        "CCT_SEND_CONTROL",  # on: sends open a tmux -C control client (default off, tmux #4980)
        "CCT_THEME",  # read from the profile by bin/cct-tmux-theme
        "CCT_REAP",
        "CCT_REAP_AFTER",
        "CCT_REAP_PROTECT",
        "CCT_REAP_SELF",  # on: idle agents are ASKED to deallocate themselves (12h); no kills
        "CCT_REAP_ASK",  # polite reaper: off = reap without asking
        "CCT_REAP_ASK_WINDOW",  # seconds a session has to answer KEEP
        "CCT_REAP_ASK_MAX",  # most sessions asked per monitor sweep (default 5)
        "CCT_REAP_KEEP_DEFER",  # seconds a KEEP defers the reap
        "CCT_READY_TIMEOUT",
        "CCT_RENAME_VERIFY_TIMEOUT",  # RNI-01: bound on the in-TUI title verification
        "CCT_HB_ARM_WAIT",  # HBI: bound on start() waiting for the beater to arm (0 = legacy)
        "CCT_AUTO_RESUME",  # AUTO-RESUME: full | summary | off
        "CCT_TMUX_SOCKET",
        "CCT_TMUX_BIN",  # path of the tmux binary cct runs (default: tmux on PATH)
        "CCT_TMUX_TITLE",  # window-title string for cct's tmux ("" = leave tmux alone)
        "CCT_TMUX_TIMEOUT",  # ceiling on ONE tmux subcommand (0 = unbounded); wedged server -> rc 3
        "CCT_TMUX_SPAWN_LOCK_WAIT",  # seconds a spawn waits for the host spawn lock (live holder)
        # P1 (2026-12-20): 1 runs the server-starting tmux call with PR_SET_NO_NEW_PRIVS, so
        # a server cct starts cannot write per-pane utmp/wtmp "login" records (see tmuxscope)
        "CCT_TMUX_NO_NEW_PRIVS",  # 1: servers cct starts write no utmp/wtmp login records
        "CCT_SSH",
        "CCT_SSH_CONNECT_TIMEOUT",
        "CCT_PANE_DISPLAY",  # 1 | 0 | :N, the DISPLAY a new pane gets (cct/clip.py)
        "CCT_HOST_AUTO_EXCLUDE",  # comma list of host aliases `--host auto` never probes or picks
        "CCT_HOST_FALLBACK",  # `host:alias[=label]` ordered fallback ssh aliases (dual-boot hosts)
        "CCT_ALLOW_TOPDIR",  # 1: allow a --cwd at a non-org ~/Agent/<name> (host/test override)
        "CCT_START_IN",  # here: a new agent with no --cwd/--project starts where cct was run
        "CCT_SANDBOX_ORGS",  # sandbox model (cct/sandboxmodel.py)
        "CCT_SANDBOX_MODEL",  # sandbox model (cct/sandboxmodel.py)
        "CCT_SANDBOX_KEY",  # sandbox model (cct/sandboxmodel.py)
        "CCT_SANDBOX_PROXY",  # loopback model proxy
        "CCT_BOXPROXY_ADDR",  # cct-boxproxy (plugins/sbie/boxproxy.py)
        "CCT_BOXPROXY_SSH",  # cct-boxproxy (plugins/sbie/boxproxy.py)
        "CCT_BOXPROXY_KNOWN_HOSTS",  # cct-boxproxy (plugins/sbie/boxproxy.py)
        "CCT_BOXPROXY_KEY",  # cct-boxproxy (plugins/sbie/boxproxy.py)
        "CCT_BOXPROXY_GPU_URL",  # cct-boxproxy (plugins/sbie/boxproxy.py)
        "CCT_BOXPROXY_KEY_ALIAS",  # cct-boxproxy: known_hosts alias of the pinned box host
        # (default: the ssh target's own host)
        "CCT_TELEPORT_HOSTS",  # `cct teleport`: the only hosts it sends to (comma list, read
        # from the account's own profile; unset = none)
        "CCT_MOVE_BULK_HOSTS",  # `cct move`: ssh aliases with a bulk disk (comma list;
        # unset = no bulk hosts)
        "CCT_MOVE_BULK_ROOT",  # `cct move`: root on the destination host's bulk disk
        # (unset = a move to a bulk host needs --to-cwd; empty = off)
        "CCT_SANDBOX_OR_MODEL",  # sandbox model (cct/sandboxmodel.py)
        "CCT_SANDBOX_LOCAL",  # sandbox model (cct/sandboxmodel.py)
        "CCT_SANDBOX_LOCAL_MODEL",  # sandbox model (cct/sandboxmodel.py)
        "CCT_SANDBOX_FETCH",  # sandbox model (cct/sandboxmodel.py)
        "CCT_SANDBOX_FETCH_KEY",  # sandbox model (cct/sandboxmodel.py)
        "CCT_SANDBOX_FETCH_ADDR",  # sandbox model (cct/sandboxmodel.py)
        "CCT_SECRET_CMD",  # the secret provider command (cct/secretprov.py)
        "CCT_LEGACY_NAMES",  # `required`: no start without legacy-names.json (cct/legacy.py)
        "CCT_CALL_NAME",  # the call agent's name (cct/display.py call_name)
        "CCT_CELL_REPORT_TO",  # who gets the cell reports (cct/cellreport.py receiver)
        "CCT_SECRET_LIST_CMD",  # lists the stored names (cct/payloadgate.py)
        "CCT_PAYLOAD_REAL_SECRETS",  # 1: the check against every stored value (cct/payloadgate.py)
        "CCT_VOICE_TOKEN_NAME",  # P1 voice: secret NAME of the voice MCP token (cct/secretprov.py)
        "CCT_RUNNER_KEY",  # secret NAME of the runner's provider key (cct/runnerplan.py)
        "CCT_RUNNER_DENY_PATHS",  # extra roots cell users are denied (cct/runnerplan.py)
        "CCT_EGRESS_GUARD_KEY",  # secret NAME of the exit guard's control key (cct/exitguard.py)
        "CCT_EGRESS_VPN_SECRET",  # secret NAME of the web-vpn proxy password (cct/vpnupstream.py)
        "CCT_REQUIRE_FLEET",  # 1: a fresh spawn needs a fleet that belongs to an org (fleetreq)
        "CCT_INBOX_ITEMS_DIR",
        "CCT_FLEET_REPORT_DIR",
        "CCT_TASK_DIR",
        "CCT_PROJECTS_FILE",
        "CCT_RUN_DIR",
        "CCT_HOST",
        "CCT_HOST_ALIASES",  # other names THIS machine goes by (its own hostname): comma list
        "CCT_SHADOW_MARK",
        "CCT_HUMAN_NAME",  # the human's name in the dashboard and operator strings
        "CCT_HUMAN",  # #28: label for bare human-CLI send attribution (CFG-08 allowlist)
        "CCT_IDV2",  # #50-A kill-switch: off = legacy-only identity paths (mirror IS the store)
        "CCT_JOURNAL",  # FED-E kill-switch: off = no identity-journal append/journal_seq
        "CCT_JOURNAL_DIR",  # FED-E: identity-journal dir (default CCT_DIR/journal)
        "CCT_TOKEN_DIR",  # #40: dir of <account>.token files (default CCT_DIR/tokens)
        "CCT_ACCOUNT_DEFAULT",  # CFG-08: the profile DEFAULT ACCOUNT (config-home + token) —
        # the last rung of the account ladder for a fleetless/-a-less spawn or branch
        "CCT_STALL_MINUTES",  # STALL-SURFACE: bus-quiet threshold before who/doctor prompts
        "CCT_WEDGE_MINUTES",  # #146: age of pending inbound before idle + modal is WEDGED
        "CCT_COMM_LEDGER",  # VIS-LEDGER kill-switch: off = no blocked-inbound records
        "CCT_DASH_URL",  # dash base URL the fleet-report view reads the last messages from
        "CCT_ROLE_PROFILES",  # off: no role kickoff line, no role tag on a new spawn
        "CCT_RESEARCH_GUIDE_CMD",  # command a `research` agent is told to run first (empty: none)
        "CCT_PROMPT_EXTRA_FILE",  # path of a text file (<=1 KB) appended to every fresh spawn's
        # kickoff: a site-specific pointer for the agent prompt; unset/missing = nothing
        "CCT_DASH_HOST",  # ssh alias of the dash host (port 8765) when CCT_DASH_URL is unset
        "CCT_DASH_WAKE_URL",  # dash: power API wake URL (read at import; unset = wake 503)
        "CCT_DASH_WAKE_HOSTS",  # dash: comma list of hosts the power API can wake (read at import)
        "CCT_DASH_HOST_LABELS",  # dash: host=label,... display labels (read at import)
        "CCT_DASH_HOST_META",  # dash: alias=os/machine,... host table (read at import)
        "CCT_DASH_HOST_ALIASES",  # typed=name,... host spellings (cct + dash)
        "CCT_DASH_ORG_OPTIONS",  # dash: org filter options (read at import)
        "CCT_RENAME_CARRY",  # off: rename-fleet retags only (no @fleet / card / org carry)
        "CCT_MISTRAL",  # off: `mistral/` models take the OpenRouter key path
        "CCT_BRIEF_UUID",  # BRIEF-UUID switch: off = NEW briefs go back to name-keying
        "CCT_FORK_FULL_HISTORY",  # FULL-HISTORY FORK switch: off = branch goes back to
        # --fork-session (a context-window copy), which is the pre-2026-10-11 behaviour
        "CCT_ALERT_TARGET",  # SND-SENTINEL: who gets the unknown-sender DM (default: none)
        "CCT_CLUSTER",  # CLU U1 kill-switch: off = pure-local name resolution, no fan-out
        "CCT_CLUSTER_TTL",  # CLU U1: seconds a cached host slice may route a name unasked
        # #122 central DB (DESIGN-DB.md §8). CCT_DB unset/off = every verb behaves as before the
        # DB existed (the file IS the org store); on = verbs write ops to the primary, read the
        # local replica. CCT_DB_PRIMARY = the ssh alias of the primary host, or `local` ON it.
        "CCT_TRANSCRIPTS_DEST",
        "CCT_HANDOFF_HOST",  # `cct handoff`: ssh alias of the human's main host, the target
        "CCT_HANDOFF_ROOT",  # `cct handoff`: tree root on the target (def. ~/Agent-human-handoff)
        "CCT_BURN_URL",  # budget exporter stats.json URL(s); unset = no request
        "CCT_DIGEST_REPOS",  # owner/repo[,owner/repo] the digest reads merged PRs from
        "CCT_GH_TOKEN_FILE",  # `cct pr`: 0600 file with gh's token (unset = gh's login)
        "CCT_GH_TOKEN_CMD",  # `cct pr`: command printing that token, when no file is set
        "CCT_DASH_REPO",  # owner/repo the dash "In flight" panel reads (the dash reads env only)
        "CCT_PUBLIC_HOST",  # name clients reach the dash by; unset = loopback
        "CCT_DASH_ORIGINS",  # comma list of private host names a proxy fronts for the dash
        "CCT_DASH_LOCAL_CHECK",  # dash: refuse other local users: enforce / report / off
        "CCT_DASH_ALLOW_UIDS",  # dash: more uids/users let in, e.g. a proxy
        "CCT_DASH_TAILNET",  # dash: 1 = also listen on the Tailscale address (default loopback)
        "CCT_PUSH",  # dash: 1 = phone push on (cct/pushstore.py reads the profile file only)
        "CCT_DASH_FRAME_LOCK",  # dash: who may frame its pages: on, or one https origin
        "CCT_STATE_SHADOW",  # #77: 1 = pane state graph beside the glyph classifier, log only
        "CCT_CGROUP",
        "CCT_DEFAULT_MODEL",  # claude spawns without -m get this --model (default sonnet)
        "CCT_DEFAULT_MANAGER_MODEL",  # the same for *-manager / *-master names (default opus)
        "CCT_AUTOCOMPACT_TOKENS",  # idle agent over this many context tokens: cct compact (off)
        "CCT_HB_SELFCHECK",  # off = no heartbeat self-check nudge / tick counter
        "CCT_HB_NUDGE_TICKS",  # consecutive ticks before the nudge (default 20)
        "CCT_HB_NUDGE_TICKS_FABLE",  # same for agents on Fable (default 10)
        "CCT_ORG_STATE_GLOB",  # transcript backup: the contained agents' state dirs (tests)
        "CCT_CELL_BROWSER",  # on = this host may run cell browsers (cct/cellbrowser.py)
        "CCT_RUNNER_CONTAINER",  # container runner (cct org set-runner): on|off, default off
        "CCT_DB",
        "CCT_DB_PRIMARY",
        "CCT_DB_STORES",  # comma- or space-separated opt-in stores; default orgs (the live pilot)
        "CCT_DB_DIR",  # primary.sqlite / replica.sqlite + replica.meta.json (default CCT_DIR/db)
        "CCT_DB_QUEUE_DIR",  # the per-store write-queue journals (default CCT_DIR/dbq)
        "CCT_DB_TTL",  # seconds before a read says its replica's age out loud (300)
        "CCT_DB_PULL_MIN_S",  # min seconds between background replica refreshes after a write (60)
        "CCT_DB_DEADLINE",  # cap on one write-through / pull hop to the primary (10)
        "CCT_DB_LITESTREAM_DIR",  # the primary's Litestream file-replica dir; status ages it
    ]
)

# CFG-08: every key from_env honors is recorded here on use; a test asserts
# _HONORED_KEYS <= _KNOWN_PROFILE_KEYS, so config can never apply a key that the CFG-03
# warning calls "ignored".
_HONORED_KEYS: set[str] = set()

VALID_ROLES = ("dev", "manager", "grind", "marketing", "ops", "research", "test")
DEFAULT_ENGINE = "claude"

# bin/cct's fast path carries a copy of this pattern (it may not import cct); test_profile_closed
# pins the two equal
_PROFILE_LINE = re.compile(
    r"""^\s*(?:export\s+)?(?P<key>[A-Z][A-Z0-9_]*)=(?P<val>"[^"]*"|'[^']*'|[^#\s]*)\s*(?:#.*)?$"""
)
# #32: a line that LOOKS like KEY=... but doesn't fully parse (typically an
# UNQUOTED SPACE in the value) — used to WARN instead of silently dropping it.
_PROFILE_KEY_PREFIX = re.compile(r"^\s*(?:export\s+)?([A-Z][A-Z0-9_]*)=")


# out of descriptors (this process, the host) or interrupted: may be over a moment later
_PROFILE_TRANSIENT = (errno.EMFILE, errno.ENFILE, errno.EINTR)
_PROFILE_TRIES = 5
_PROFILE_NAP = 0.05  # seconds between two tries


def _read_profile(path: str) -> str:
    """The profile's text, '' when there is no such file.

    Only an ABSENT file means "no profile". One that exists and cannot be read may pin the state
    dirs or switch a protection on, so cct refuses (EXIT_PROFILE) instead of running on defaults.
    So does a damaged one: NUL bytes (a crash can leave them) hide every key, a byte-order mark
    hides the first.
    The refusal names the file and the errno, never its content.
    """
    for left in reversed(range(_PROFILE_TRIES)):
        try:
            with open(path, encoding="utf-8") as fh:
                text = fh.read()
            if "\0" not in text and not text.startswith("\ufeff"):
                return text
            why = "damaged: it holds NUL bytes or starts with a byte-order mark"
            break
        except FileNotFoundError:
            return ""
        except UnicodeDecodeError:
            why = "EILSEQ: not valid UTF-8"
            break
        except OSError as e:
            why = f"{errno.errorcode.get(e.errno or 0, e.errno)}: {e.strerror}"
            if e.errno not in _PROFILE_TRANSIENT:
                break
            if left:
                time.sleep(_PROFILE_NAP)
    raise CctError(
        f"cct: profile {path} exists but cannot be read ({why}): refusing to run on built-in "
        "defaults, which would drop every setting and protection it holds",
        EXIT_PROFILE,
    )


def _load_profile(path: str) -> dict[str, str]:
    """Parse a bash-sourceable KEY=VALUE profile without executing it; see `_read_profile`."""
    vals = {}
    for line in _read_profile(path).split("\n"):
        m = _PROFILE_LINE.match(line)
        if not m:
            km = _PROFILE_KEY_PREFIX.match(line)
            if km:
                sys.stderr.write(
                    f"cct: profile key {km.group(1)} has an unquoted space or "
                    f"malformed value — quote it; this line is ignored\n"
                )
            continue
        v = m.group("val")
        if len(v) >= 2 and v[0] in "\"'" and v[-1] == v[0]:
            v = v[1:-1]
        vals[m.group("key")] = v
    return vals


def _warn_leaked_test_env(env: Mapping[str, str], test_mode: bool) -> None:
    """CFG-06: CCT_TEST_* hooks count only under CCT_TEST_MODE=1; name leaked ones loudly."""
    leaked = sorted(k for k in env if k.startswith("CCT_TEST_") and k != "CCT_TEST_MODE")
    if leaked and not test_mode:
        sys.stderr.write(
            "cct: WARNING — ignoring test-only env var(s) "
            f"{', '.join(leaked)} (set CCT_TEST_MODE=1 to honor them; these "
            "are harness hooks and should never be set in production)\n"
        )


def _bad_number(key: str, default: str) -> str:
    """Say which knob is unreadable (never its value) and answer the default."""
    sys.stderr.write(f"cct: {key} is not a number — using {default}\n")
    return default


def _number(get: Callable[[str, str], str], key: str, default: str, empty: str = "") -> float:
    """A float knob; `empty` is what a knob set to nothing means."""
    try:
        return float(get(key, default) or empty or default)
    except ValueError:
        return float(_bad_number(key, default))


def _whole(get: Callable[[str, str], str], key: str, default: str) -> int:
    """An int knob."""
    try:
        return int(get(key, default) or default)
    except ValueError:
        return int(_bad_number(key, default))


def _nonneg_float(raw: str, default: float) -> float:
    """A non-negative float knob; garbage or a negative value falls back to the default."""
    try:
        v = float(raw or default)
    except ValueError:
        return default
    return v if v >= 0 else default


def words(raw: str) -> list[str]:
    """A list setting: names separated by commas, spaces or both."""
    return raw.replace(",", " ").split()


def _db_stores(raw: str, *, db_on: bool) -> frozenset[str]:
    """The stores `CCT_DB_STORES` names; with the DB on, a name that is no store is REFUSED.

    A misspelt `settings` left that store off, and its absent file read as "nothing set": no
    isolation, nobody private. With `CCT_DB` off no store is read, so a kill switch still works.
    """
    stores = frozenset(words(raw))
    unknown = sorted(stores.difference(DB_STORES))
    if db_on and unknown:
        raise CctError(
            f"cct: CCT_DB_STORES names no such store: {', '.join(unknown)}. Refusing to run with"
            f" a store silently off. The stores are: {', '.join(DB_STORES)}",
            EXIT_USAGE,
        )
    return stores


def _refuse_loose_paths(env: Mapping[str, str]) -> None:
    """REFUSE a `_PATH_KEYS` that is relative or keeps an unset `$VARIABLE` (empty = unset)."""
    for key in _PATH_KEYS:
        value = os.path.expanduser(os.path.expandvars(env.get(key) or "/"))
        if not os.path.isabs(value) or "$" in value:
            raise CctError(
                f"cct: {key} must be an absolute path, got {env[key]!r} (an unset $VARIABLE stays"
                " as text): it would name another file, or none, from every folder",
                EXIT_USAGE,
            )


def _checked_profile(path: str) -> dict[str, str]:
    """Load the profile; warn on unknown keys (CFG-03), refuse an emptied critical var."""
    profile = _load_profile(path)
    unknown = sorted(k for k in profile if k not in _KNOWN_PROFILE_KEYS)
    if unknown:
        sys.stderr.write(
            f"cct: profile has unknown key(s) {', '.join(unknown)} — ignored (forward-compat)\n"
        )
    for critical in ("CCT_DIR", "CCT_ROOT", "CCT_CLAUDE_DIR"):
        if critical in profile and not profile[critical].strip():
            raise CctError(
                f"cct: profile unsets critical var {critical} (empty value) — "
                f"refusing to start with a broken config",
                EXIT_USAGE,
            )
    return profile


def profile_setting(cfg: Config, key: str) -> str:
    """One setting as the profile file says it now; the environment does not count.

    For a plugin's key that only the person's own profile may set.
    """
    path = cfg.env.get("CCT_PROFILE") or os.path.join(cfg.home, ".cct", "config")
    return _load_profile(path).get(key, "").strip()


_QUEUED_GRACE_DEFAULT = 0.0  # seconds; see Config.send_queued_grace


@dataclass(frozen=True)
class Config:
    """Resolved cct paths, env, and tuning knobs (CFG-05 precedence)."""

    home: str
    cct_dir: str
    map_dir: str
    journal_dir: str  # FED-E: identity journal dir (sibling of ids/ under map_dir)
    bus: str
    hb_dir: str
    stall_minutes: int  # STALL-SURFACE: minutes of fleet-wide bus silence before a prompt
    wedge_minutes: float  # #146: pending inbound age; detection only, never automatic recovery
    mon_dir: str
    status_dir: str
    inbox_dir: str  # INB: on-wake parked messages, one <name>.jsonl per target
    inbox_items_dir: str  # #61: typed human-facing items (q/review/hard/fyi), one json per item
    outbox_dir: str  # #99: in-flight send journal, one <name>.jsonl per target (cct/outbox.py)
    pty_hold_max: float  # cct-26: hard cap (s) on any human-keyboard hold; always released after
    pty_dir: str  # #112: pty-host control/attach sockets + holder records, 0700 (cct/ptyhost.py)
    db_dir: str  # #122: primary.sqlite (primary host, 0700) or replica.sqlite + meta (cct/db.py)
    db_queue_dir: str  # #122: <store>.jsonl write-queue journals + refused.jsonl (cct/dbq.py)
    fleet_report_dir: str  # #60: <fleet>.json board cards (FLEET-REPORT-SPEC v1)
    task_dir: str  # #65: <project>.json task files (contract `task`)
    projects_file: str  # #65: projects.json (contract `project`)
    run_dir: str  # #55: <uuid>.json headless run records (contract `run`)
    key_dir: str
    acct_map: str
    token_dir: str  # #40: <token_dir>/<account>.token, read FRESH at every launch
    backup_dir: str
    agent_root: str
    claude_dir: str
    codex_dir: str
    opencode_dir: str
    projects_dir: str
    registry_file: str
    tmux_socket: str
    ready_timeout: float
    # Ceiling on ONE tmux subcommand through Tmux.run (every tmux call cct makes). tmux answers
    # in milliseconds; this only ever fires on a wedged server, and turns a forever-hang into a
    # loud rc 3. 0 disables the bound.
    tmux_timeout: float = 30.0
    tmux_bin: str = "tmux"  # CCT_TMUX_BIN: the tmux binary every tmux call uses
    # CCT_TMUX_NO_NEW_PRIVS: the spawn's server-start call runs under setpriv --no-new-privs
    tmux_no_new_privs: bool = False
    spawn_lock_wait: float = 600.0  # CCT_TMUX_SPAWN_LOCK_WAIT: past it a live holder = refusal
    pty_default: bool = True
    spawn_host: str = ""  # CCT_SPAWN_HOST: default host for a NEW agent; "" = this host
    mcp_default: bool = True
    mcp_profile: str = "core"
    # SND transport seam (review kit §1.2): control-mode first, scrape
    # fallback; tests force either. Test hooks (CCT_TEST_*, gated by
    # CCT_TEST_MODE=1): CCT_TEST_CONTROL_DIE (control channel dies mid-send,
    # SND-21), CCT_TEST_SEND_KILL_AFTER=type (deterministic SIGKILL, SND-20).
    send_transport: str = "auto"  # auto | pty | ipc | control | scrape (auto: pty > ipc > keys)
    # send tuning — env names frozen (COMPAT_MAP). Lock/stamp paths are
    # config-derived so a legacy profile pins the LIVE lock during shadow
    # (CMP-09: both builds queue on the SAME lock).
    send_throttle: float = 0.0
    send_lock_timeout: float = (
        300.0  # COR: a hung holder of the injection lock is reported, not waited on forever
    )
    # the send ledger never writes without its lock: a starved update retries this long, then spools
    ledger_lock_retry_s: float = 30.0
    send_settle_timeout: float = 120.0
    send_total_timeout: float = 150.0
    send_verify_timeout: float = 8.0
    # HBI: seconds start() waits for the child beater to flock its .tok before writing the
    # state row. 0 restores the legacy immediate write (rollback lever).
    hb_arm_wait: float = 3.0
    send_max_attempts: int = 3
    # RNI-01: how long `cct rename` waits for the in-TUI /rename to show up as a
    # customTitle record before retrying once and then failing loudly.
    rename_verify_timeout: float = 10.0
    # AUTO-RESUME: how cct answers Claude Code's resume picker when a dormant session
    # revives into it. DEFAULTS ON with "full" by the owner's directive ("resume means use FULL
    # Context not summarize"), so this is opt-OUT. "summary" picks the lossy-but-cheap
    # option, "off" leaves the dialog for a human. The dialog itself warns that full
    # "will consume a substantial portion of your usage limits" — that cost is the reason
    # the knob exists rather than the behaviour simply being hardcoded.
    auto_resume: str = "full"
    send_fast: bool = False
    send_control: bool = False  # on: a send opens a `tmux -C` client (off: tmux 3.4 #4980)
    # M18: a claude/codex target MID-TURN is sent to at once (its own queue takes the line);
    # CCT_SEND_WAIT_IDLE=1 restores the old wait-for-the-turn-to-end behaviour.
    send_wait_idle: bool = False
    # BUSY-FAST: seconds a send keeps polling after the target's record PROVES it is queued,
    # so a turn that starts immediately still earns CONFIRMED. 0 returns the queued verdict at once.
    # M19c: 0 (was 2.0, which was 2.07 s of a 2.85 s busy send; bench: 96/96 exact, busy send
    # 2.5 s -> 0.65 s): the queue record is the proof, and a drop after it is reported by
    # queuewatch (a popAll/remove) instead of being waited for.
    send_queued_grace: float = _QUEUED_GRACE_DEFAULT
    # BUSY-FAST: sender-side cap on a remote send hop, in seconds. Default 170 = the remote's own
    # 150 s settle budget plus margin, so a slow remote still answers while a WEDGED one returns a
    # loud cct rc instead of hanging the caller into its wrapper's timeout (exit 124).
    remote_deadline: float = 170.0
    # Cap on every remote hop that is NOT a send: the version handshake, `simple` verbs, `hosts
    # check`, `top --json`. Those passed no deadline and hung on a host that accepted the
    # connection and stalled. 20 s is generous for a `cct --version`; 0 restores unbounded.
    remote_probe_deadline: float = 20.0
    # SND-SENTINEL: who gets the unknown-sender DM. "none" silences the DM leg ONLY -- alerts.jsonl
    # keeps writing, so a prod storm is muted without a deploy and the forensic record survives it.
    # The alert TARGET is configuration; the alert SENDER's identity is not, and stays
    # per-invocation per the SND-ORIGIN ruling: a pinned sender would mislabel every alert from
    # this host, the same reason CCT_SEND_ORIGIN is deliberately NOT a profile key.
    alert_target: str = ""
    # BUSY-FAST: how many broadcast targets are in flight at once. Exactly-once is a PER-TARGET
    # property (one pane, one payload, one Enter), so overlapping different targets cannot weaken
    # it; 1 reproduces the old sequential fan-out exactly.
    broadcast_workers: int = 5
    # #77 slice 1: the pane state graph runs in SHADOW beside monitor.classify (log only, default
    # off: it walks /proc per pane each sweep). See docs/STATE-GRAPH.md.
    state_shadow: bool = False
    # #122 central DB (DESIGN-DB.md §8). `db_enabled` is the kill-switch: False (CCT_DB unset or
    # anything but `on`) keeps every verb byte-identical to the pre-DB build. `db_primary` is the
    # ssh alias of the primary host, or the literal `local` on that host; "" with the switch on
    # is a refusal naming the profile line. `db_ttl`: a read whose replica is older says so on
    # stderr (never waits). `db_deadline`: the cap on ONE hop to the primary (write-through, pull).
    transcripts_dest: str = ""
    db_stores: frozenset[str] = frozenset({"orgs"})
    db_enabled: bool = False
    # RESOURCE ISOLATION (cct/runner.py): `on` runs every agent this host launches in its own
    # transient systemd scope under its org's slice. Default OFF = byte-identical launches.
    cgroup_enabled: bool = False
    db_primary: str = ""
    db_ttl: float = 300.0
    db_deadline: float = 10.0
    db_pull_min_s: float = 60.0  # background refresh after a queue drain: at most this often
    db_litestream_dir: str = ""  # "" = the primary's Litestream replica age is not reported
    send_lock: str = ""
    send_stamp: str = ""
    send_stamp_dir: str = ""  # #99 PR-2: per-pane min-gap stamps, <dir>/<name>.last (throttle.py)
    channels: tuple[str, ...] = ("human", "updates")
    # shadow-week instrumentation (profile-only, additive): when set, every bus
    # record gains a `via` field for exact cct2-footprint countability. C1-safe
    # (consumers ignore unknown fields); unset = byte-identical current records.
    shadow_mark: str = ""
    # #40: the DEFAULT account family ("", "a", "default", "main") reads this
    # account's token file (falls back to "a"). Explicit -a always wins.
    account_default: str = ""
    # TMX/RMT-11: readable host display name for cross-host attribution ('[from <session>@<host>]').
    # A cct config knob (CCT_HOST) so a send reads '@mac', not '@users-macbook.local'.
    host_label: str = ""
    # env vars forwarded into each spawned tmux session via `new-session -e`
    # (test-only: CCT_TEST_FORWARD_ENV, honored only in test mode)
    forward_env: tuple[str, ...] = ()
    # CFG-06: test-only hooks are namespaced CCT_TEST_* and gated behind
    # CCT_TEST_MODE=1; ignored (and warned about) otherwise so a leaked test env
    # in prod is visible, never silent.
    test_mode: bool = False
    env: dict[str, str] = field(default_factory=dict, repr=False)

    # Only the caller's explicit process environment may be inherited. Resolved profile
    # values stay in env for config consumers, and are re-read by the next cct process.
    process_env: dict[str, str] = field(default_factory=dict, repr=False)

    def child_env(self) -> dict[str, str]:
        """A fresh child environment, without freezing profile values into overrides."""
        return dict(self.process_env)

    def test_hook(self, name: str) -> str | None:
        """Value of a CCT_TEST_* hook, or None unless CCT_TEST_MODE=1 is set."""
        return self.env.get(name) if self.test_mode else None

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Config:
        """Build a Config from env + profile (CFG-05 precedence)."""
        env = dict(os.environ if env is None else env)
        process_env = dict(env)
        process_env.pop("CCT_ROUTED", None)  # a hop marker, never inherited by a spawned agent
        # the per-send dedupe id of a relayed send: if it reached the tmux server's global env
        # (the receiver side started it) every agent would inherit it and drop ALL its sends
        process_env.pop("CCT_SEND_ID", None)
        # the voice front end's credential is for the ONE verb it was given to (cfg.env keeps it):
        # a tmux server, agent or helper that verb starts must never hold it
        process_env.pop("CCT_VOICE_TOKEN", None)
        process_env.pop("CCT_VOICE_VIA", None)
        # likewise an outside session's proof: nothing this verb starts may speak as it
        process_env.pop("CCT_HEADLESS_AS", None)
        process_env.pop("CCT_HEADLESS_TOKEN", None)
        process_env.pop("CCT_ATTACH_ID", None)  # one remote attach's id, and its reconnect marker
        process_env.pop("CCT_ATTACH_ONLY", None)
        home = env.get("HOME") or os.path.expanduser("~")

        test_mode = env.get("CCT_TEST_MODE") == "1"
        _warn_leaked_test_env(env, test_mode)
        profile = _checked_profile(env.get("CCT_PROFILE") or os.path.join(home, ".cct", "config"))
        # #32: KNOWN profile keys are merged into env so cfg.env-based knobs (the reaper,
        # CCT_HUMAN, ...) honor the profile too. env wins (CFG-05); unknown keys never leak in.
        for k, v in profile.items():
            if k in _KNOWN_PROFILE_KEYS:
                env.setdefault(k, v)
        _refuse_loose_paths(env)

        def get(key: str, default: str) -> str:
            _HONORED_KEYS.add(key)
            v = env.get(key)
            if v is None:
                return default
            v = os.path.expandvars(v)
            return os.path.expanduser(v) if v.startswith("~") else v

        number = functools.partial(_number, get)
        whole = functools.partial(_whole, get)

        cct_dir = get("CCT_DIR", os.path.join(home, ".cct"))
        claude_dir = get("CCT_CLAUDE_DIR", os.path.join(home, ".claude"))
        map_dir = get("CCT_MAP_DIR", os.path.join(cct_dir, "sessions"))
        pty_default = get("CCT_PTY_DEFAULT", "on").strip().lower()
        if pty_default not in ("on", "off"):
            raise CctError("cct: CCT_PTY_DEFAULT must be on or off", EXIT_USAGE)
        mcp_default = get("CCT_MCP_DEFAULT", "on").strip().lower()
        if mcp_default not in ("on", "off"):
            raise CctError("cct: CCT_MCP_DEFAULT must be on or off", EXIT_USAGE)
        mcp_profile = get("CCT_MCP_PROFILE", "core").strip().lower()
        if mcp_profile not in ("core", "full"):
            raise CctError("cct: CCT_MCP_PROFILE must be core or full", EXIT_USAGE)
        db_enabled = (get("CCT_DB", "") or "").strip().lower() == "on"
        db_stores = _db_stores(get("CCT_DB_STORES", "orgs"), db_on=db_enabled)
        privdirs.add_root(cct_dir)
        privdirs.add_root(map_dir)
        for key in _STATE_DIR_KEYS:  # a state dir moved outside CCT_DIR is just as private
            privdirs.add_root(env.get(key, ""))
        return cls(
            home=home,
            cct_dir=cct_dir,
            map_dir=map_dir,
            # FED-E: journal is a SIBLING of ids/ under map_dir (the deliberate ids/-style
            # placement per spec, not <cct_dir>/journal) — the identity journal lives with
            # the identity store.
            journal_dir=get("CCT_JOURNAL_DIR", os.path.join(map_dir, "journal")),
            bus=get("CCT_BUS", os.path.join(cct_dir, "messages.jsonl")),
            hb_dir=get("CCT_HB_DIR", os.path.join(cct_dir, "heartbeats")),
            mon_dir=get("CCT_MON_DIR", os.path.join(cct_dir, "monitor")),
            status_dir=get("CCT_STATUS_DIR", os.path.join(cct_dir, "status")),
            inbox_dir=get("CCT_INBOX_DIR", os.path.join(cct_dir, "inbox")),
            inbox_items_dir=get("CCT_INBOX_ITEMS_DIR", os.path.join(cct_dir, "inbox-items")),
            outbox_dir=get("CCT_OUTBOX_DIR", os.path.join(cct_dir, "outbox")),
            pty_hold_max=max(1.0, number("CCT_PTY_HOLD_MAX", "10")),
            pty_dir=get("CCT_PTY_DIR", os.path.join(cct_dir, "pty")),
            pty_default=pty_default == "on",
            spawn_host=get("CCT_SPAWN_HOST", "").strip(),
            mcp_default=mcp_default == "on",
            mcp_profile=mcp_profile,
            db_dir=get("CCT_DB_DIR", os.path.join(cct_dir, "db")),
            db_queue_dir=get("CCT_DB_QUEUE_DIR", os.path.join(cct_dir, "dbq")),
            fleet_report_dir=get("CCT_FLEET_REPORT_DIR", os.path.join(cct_dir, "fleet-reports")),
            task_dir=get("CCT_TASK_DIR", os.path.join(cct_dir, "tasks")),
            projects_file=get("CCT_PROJECTS_FILE", os.path.join(cct_dir, "projects.json")),
            run_dir=get("CCT_RUN_DIR", os.path.join(cct_dir, "runs")),
            key_dir=get("CCT_KEY_DIR", os.path.join(cct_dir, "keys")),
            acct_map=get("CCT_ACCT_MAP", os.path.join(cct_dir, "fleet-accounts.json")),
            token_dir=get("CCT_TOKEN_DIR", os.path.join(cct_dir, "tokens")),
            backup_dir=get("CCT_BACKUP_DIR", os.path.join(cct_dir, "backups")),
            agent_root=get("CCT_ROOT", os.path.join(home, "Agent")),
            claude_dir=claude_dir,
            codex_dir=get("CCT_CODEX_DIR", os.path.join(home, ".codex")),
            opencode_dir=get("CCT_OPENCODE_DIR", os.path.join(home, ".local", "share", "opencode")),
            projects_dir=os.path.join(claude_dir, "projects"),
            registry_file=get("CCT_REGISTRY_FILE", "cct-agents.json"),
            tmux_socket=get("CCT_TMUX_SOCKET", ""),
            tmux_timeout=number("CCT_TMUX_TIMEOUT", "30"),
            tmux_bin=get("CCT_TMUX_BIN", "") or "tmux",
            tmux_no_new_privs=get("CCT_TMUX_NO_NEW_PRIVS", "") == "1",
            spawn_lock_wait=number("CCT_TMUX_SPAWN_LOCK_WAIT", "600"),
            ready_timeout=number("CCT_READY_TIMEOUT", "40"),
            send_transport=get("CCT_SEND_TRANSPORT", "auto"),
            send_throttle=number("CCT_SEND_THROTTLE", "0"),
            send_lock_timeout=number("CCT_SEND_LOCK_TIMEOUT", "300", empty="0"),
            ledger_lock_retry_s=number("CCT_LEDGER_LOCK_RETRY_S", "30"),
            send_settle_timeout=number("CCT_SEND_SETTLE_TIMEOUT", "120"),
            send_total_timeout=number("CCT_SEND_TOTAL_TIMEOUT", "150"),
            send_verify_timeout=number("CCT_SEND_VERIFY_TIMEOUT", "8"),
            hb_arm_wait=number("CCT_HB_ARM_WAIT", "3"),
            send_max_attempts=whole("CCT_SEND_MAX_ATTEMPTS", "3"),
            rename_verify_timeout=number("CCT_RENAME_VERIFY_TIMEOUT", "10"),
            auto_resume=(get("CCT_AUTO_RESUME", "full") or "full").strip().lower(),
            # STALL-SURFACE: 30m of fleet-wide bus silence is long enough that ordinary
            # long turns do not trip it, short enough to catch a wedge in the same sitting.
            stall_minutes=whole("CCT_STALL_MINUTES", "30"),
            wedge_minutes=_nonneg_float(get("CCT_WEDGE_MINUTES", "10"), 10.0),
            send_control=(get("CCT_SEND_CONTROL", "") or "").lower() in ("1", "on", "true", "yes"),
            send_fast=(get("CCT_SEND_FAST", "") or "") not in ("", "0"),
            send_wait_idle=(get("CCT_SEND_WAIT_IDLE", "") or "") not in ("", "0"),
            send_queued_grace=number("CCT_SEND_QUEUED_GRACE", str(_QUEUED_GRACE_DEFAULT)),
            remote_deadline=number("CCT_REMOTE_DEADLINE", "170"),
            remote_probe_deadline=number("CCT_REMOTE_PROBE_DEADLINE", "20"),
            alert_target=get("CCT_ALERT_TARGET", ""),
            broadcast_workers=whole("CCT_BROADCAST_WORKERS", "5"),
            transcripts_dest=get("CCT_TRANSCRIPTS_DEST", ""),
            state_shadow=get("CCT_STATE_SHADOW", "") == "1",
            db_enabled=db_enabled,
            cgroup_enabled=(get("CCT_CGROUP", "") or "").strip().lower() == "on",
            db_stores=db_stores,
            db_primary=(get("CCT_DB_PRIMARY", "") or "").strip(),
            db_ttl=_nonneg_float(get("CCT_DB_TTL", "300"), 300.0),
            db_deadline=_nonneg_float(get("CCT_DB_DEADLINE", "10"), 10.0),
            db_pull_min_s=_nonneg_float(get("CCT_DB_PULL_MIN_S", "60"), 60.0),
            db_litestream_dir=get("CCT_DB_LITESTREAM_DIR", ""),
            send_lock=get("CCT_SEND_LOCK", os.path.join(cct_dir, ".cct-send.lock")),
            send_stamp=get("CCT_SEND_STAMP", os.path.join(cct_dir, ".cct-send.last")),
            send_stamp_dir=get("CCT_SEND_STAMP_DIR", os.path.join(cct_dir, "send-stamps")),
            channels=tuple((get("CCT_CHANNELS", "human,updates") or "").split(",")),
            shadow_mark=get("CCT_SHADOW_MARK", ""),
            account_default=get("CCT_ACCOUNT_DEFAULT", ""),  # CFG-08 account-ladder default
            host_label=get("CCT_HOST", socket.gethostname()),
            forward_env=(
                tuple(x for x in (env.get("CCT_TEST_FORWARD_ENV", "") or "").split(",") if x)
                if test_mode
                else ()
            ),
            test_mode=test_mode,
            env=env,
            process_env=process_env,
        )

    def ensure_dirs(self) -> None:
        """Create the CCT_DIR skeleton lazily (X-07 structural).

        The skeleton is created ONLY here, and this is called ONLY by paths
        that actually WRITE state (spawn,
        send/dm, heartbeat, registry/mapping writers, backup, yolo-forever).
        Read-only and refused commands — --help/--version, usage errors,
        peek, ls, who, log — MUST never reach this, so a
        misconfigured invocation with the default CCT_DIR creates ZERO dirs
        (CFG-04b). First-run skeleton is satisfied lazily on first real use.
        """
        for d in (
            self.cct_dir,
            self.map_dir,
            self.hb_dir,
            self.mon_dir,
            self.status_dir,
            self.backup_dir,
        ):
            privdirs.makedirs(d)
