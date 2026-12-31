---
title: Config & environment
description: "The configuration surface of cct: the profile file, the environment variables and where cct keeps its state."
---

# Configuration and the environment surface

cct needs no config file to run: defaults put its state under `~/.cct/`. A site profile
(`CCT_PROFILE`, default `~/.cct/config`, simple `KEY=VALUE` lines) can pin legacy paths.

## Precedence

**CLI flag > env var > profile > default.** There is one ruled exception: `CCT_REAP=off` beats an
explicit `--reap` flag (a kill-switch always wins). A profile key that unsets a critical variable
(empty value) is a hard error at startup, never a mid-command surprise. So is a profile that exists
but cannot be read (permissions, a directory at its path, an I/O error, not UTF-8, NUL bytes, a byte-order mark): cct exits 11 and
does nothing, because the settings and protections in it are unknown. No profile file at all means
the defaults. An unknown profile key is
warned about and ignored (forward-compatible).

The full generated list of `CCT_*` settings is `docs/CONFIG.md` in the repository.

## Selected environment variables

| Variable | Purpose |
|---|---|
| `CCT_DIR`, `CCT_ROOT`, `CCT_CLAUDE_DIR`, `CCT_CODEX_DIR` | state / agent-root / config-home locations |
| `CCT_PLUGINS` | comma list of [plugins](/plugins) to load (default none) |
| `CCT_SECRET_CMD` | secret provider command, run as `<cmd> <NAME>`; unset means `CCT_SECRET_<NAME>`, then a 0600 file under `~/.cct/secrets/` |
| `CCT_PTY_DEFAULT`, `CCT_PTY_ORPHAN_TTL` | [PTY supervision](/model/recover): default on; how long an engine outlives a dead tmux server |
| `CCT_AUTOREVIVE*` | [automatic revival](/model/recover) after a tmux crash |
| `CCT_HANDOFF_HOST`, `CCT_HANDOFF_ROOT` | where [`cct handoff`](/model/handoff) copies to |
| `CCT_MCP_DEFAULT` | `off` = new agents get no cct MCP tools |
| `CCT_ENGINE_CMD_<ENGINE>` | override an engine's launch binary (shlex-split, no shell; loud notice at each launch) |
| `CCT_HOST` | readable host label for cross-host attribution (hostname default) |
| `CCT_SSH`, `CCT_SSH_CONNECT_TIMEOUT` | ssh binary + connect timeout for remote |
| `CCT_INBOX_ITEMS_DIR` | typed human items written by `cct inbox post` / `send-human` (default `<cct_dir>/inbox-items`) |
| `CCT_OUTBOX_DIR` | the in-flight send journal (default `<cct_dir>/outbox`), listed by `cct outbox` |
| `CCT_PTY_DIR` | pty-host control/attach sockets + holder records (default `<cct_dir>/pty`, 0700); a socket path over 100 bytes is refused by name: point this at a shorter dir |
| `CCT_FLEET_REPORT_DIR` | fleet cards written by `cct fleet-report set` (default `<cct_dir>/fleet-reports`) |
| `CCT_DB` | `on` switches the central source-of-truth DB on ([DB](/db)); unset or any other word = the file store, byte-identical to before |
| `CCT_DB_STORES` | enabled stores, separated by commas or spaces (an unknown name is refused while `CCT_DB=on`), default `orgs`; add `fleet_reports` to opt in; empty disables all stores |
| `CCT_DB_PRIMARY` | the ssh alias of the primary host (`local` ON the primary itself); required when `CCT_DB=on`, refused by name when missing |
| `CCT_DB_DIR` | the primary (`primary.sqlite`) or this host's replica + meta (default `<cct_dir>/db`, 0700) |
| `CCT_DB_QUEUE_DIR` | the write-queue journals, refused tombstones and drain lock (default `<cct_dir>/dbq`) |
| `CCT_DB_TTL` | seconds before a replica read prints the stale note and the monitor sweep re-pulls (default 300) |
| `CCT_DB_DEADLINE` | sender-side seconds a DB hop may take before it is abandoned rc 3 (default 10; 0 = unbounded) |
| `CCT_DB_LITESTREAM_DIR` | the primary host's Litestream replica dir; `cct db status` is HARD when the primary changed >120 s after its newest file, the unit is down, or its journal has a recent `level=ERROR` (an idle DB with an old replica is healthy) |
| `CCT_REAP`, `CCT_REAP_AFTER`, `CCT_REAP_PROTECT` | idle reaper controls |
| `CCT_SEND_THROTTLE`, `CCT_SEND_*_TIMEOUT`, `CCT_SEND_MAX_ATTEMPTS`, `CCT_SEND_FAST`, `CCT_SEND_WAIT_IDLE` | send tuning; the throttle (default 0 = off) is a PER-PANE min-gap sends to different targets never pay each other's gap; `CCT_SEND_WAIT_IDLE=1` restores waiting for a busy claude/codex turn to end (the default now queues into it) |
| `CCT_SEND_STAMP_DIR` | per-pane min-gap stamps, `<name>.last` (default `<cct_dir>/send-stamps`); `CCT_SEND_STAMP` stays the legacy global stamp |
| `CCT_RENAME_VERIFY_TIMEOUT` | how long `cct rename` waits for the in-TUI title to land (default 10s) |

## Test-only hooks

Any `CCT_TEST_*` variable is a harness hook, honored **only** under `CCT_TEST_MODE=1`. Anywhere else
it is ignored and named in a warning, so a test env leaking into production is visible, never
silent.

## The env surface is a contract

The honored variable names are frozen and additive-only; the full, ratified surface (and which keys
a downstream integration may set) lives in `docs/INTEGRATION.md`. A structural invariant keeps every
honored key inside the profile allowlist, so a new variable can never be honored-but-unlisted.
