# X-07 canary spec — "the suite never touched real state", as an executable test

By the reviewer 2026-07-11. Dev implements conftest to THIS spec; review verifies
against it. Two pillars: **prevention** (pre-flight refuses to run misconfigured)
and **detection** (tripwires that catch what prevention missed). Detection must
tolerate a LIVE machine: the real fleet (manager, dev, me) keeps writing the real
bus/mappings/transcripts while tests run, so "real file changed" is NOT usable as
a signal — "real file changed *in a test-attributable way*" is.

## 0. Reserved test namespace (cornerstone)

Every test-created tmux session, mapping, registry agent, fleet, tag, and file
uses the prefix `cctt<runid>-` where `<runid>` = 6 hex chars minted once per
suite run (e.g. `cctt7f3a9c-dev`). No real session will ever carry it; therefore
ANY occurrence of `cctt` outside the sandbox roots is proof of a leak. The
harness exports it as `CCTT_RUNID`; test helpers refuse to create a name without
the prefix (helper-level assert, [U]-cheap).

## 1. Protected set (the real paths, resolved once, symlink-resolved)

    P1  ~/.claude                      (real CLAUDE_DIR: creds, projects, bus, tmux-sessions, heartbeats, agent-status, cct-monitor, send-lock)
    P2  ~/.cct                         (public-default state dir, if present)
    P3  ~/Agent                        (real AGENT_ROOT: per-repo registries)
    P4  ~/.config/tracker               (fleet-accounts.json, openrouter keys)
    P5  default tmux socket dir        ($TMUX_TMPDIR or /tmp/tmux-$UID, socket "default")
    P6  ~/.ssh + /etc/ssh              (RMT harness must never write here)
    P7  ~/.claude-*                    (account dirs: creds)

Sandbox roots (the ONLY writable places): the run tmpdir `$SANDBOX` and
`~/Agent-cct-test/` (the dedicated E2E root).

## 2. Prevention — pre-flight gate (session start, BEFORE any test)

Abort the whole run (pytest UsageError, exit ≠0, zero tests executed) unless ALL
hold, checked on os.path.realpath'd values:

- `CCT_DIR`, `CCT_CLAUDE_DIR`/fake CLAUDE_DIR, `CLAUDE_CONFIG_DIR`, `CCT_ROOT`/
  AGENT_ROOT, and every path the config layer derives (MAP_DIR, bus, heartbeats,
  monitor, status, FLEET_ACCT_MAP, FLEET_KEY_DIR, send lock/stamp) are strict
  descendants of a sandbox root, and none is equal to / an ancestor of /
  a descendant of any P1..P7 entry.
- `TMUX` is unset in the harness environment (no inherited attachment) and
  `TMUX_TMPDIR=$SANDBOX/tmux` is set — so even a forgotten `-L` lands on a
  sandbox "default" socket, not P5. All harness tmux calls still pass an
  explicit `-L cct-test-$CCTT_RUNID` (belt and suspenders).
- (`TRACKER_API` is no longer read by cct, #64; the canary keeps the row for old specs)
  `CCT_NOTIFY_CMD`, `CCT_DM_RELAY` unset (RMT-07 sets its own, sandbox-scoped).
- `HOME` **IS** sandboxed to `$SANDBOX/<state>/home` (REVISED 2026-10-24, architect ruling,
  SPAWN-TRUST). It previously was NOT, with this rationale, which is kept because it was right
  about something: *"cct code paths that hardcode `$HOME/...` must be caught, not masked — a fake
  HOME would hide exactly the bug class X-07 exists to find."*
  WHAT FORCED THE REVISION: the claude engine's config file for the DEFAULT account **is**
  `$HOME/.claude.json` — 226560 bytes, 101 top-level keys, rewritten while the operator's own
  sessions run. Pre-trusting a spawn cwd (unit H) writes that file, so with a real HOME the suite
  rewrites the operator's live config once per spawn test, racing his sessions. No per-variable
  sandbox reaches it: the engine's own `CLAUDE_CONFIG_DIR` is the wrong lever twice over — a
  config home also roots the TRANSCRIPT TREE (redirecting it relocates session state and broke 7
  brief tests), and `_immunity_unset` strips that var from the child whenever the account does not
  set it (#40), so a default-account engine reads `$HOME` regardless of what cct was invoked with.
  THE COST IS PAID, NOT WAVED: a fake HOME does mask `$HOME`-hardcoding from the runtime sweep, so
  that bug class is now pinned STATICALLY by `test_tru_15`, which freezes the `$HOME`-derived sites
  in `cct/` as an allowlist with per-file counts. Measured when the trade was taken: of the four
  pre-existing sites, **none writes anything** — `config.py` resolves `env.get("HOME")` FIRST (so
  the sandbox works THROUGH the sanctioned path), plus one `~`-value expansion, a read-only
  opencode binary probe, and display-only path abbreviation. `trust.py` is the single legitimate
  `$HOME`-derived write target. A NEW module reaching for `$HOME` is what the old rule caught and
  is what `test_tru_15` now fails on.
  SECOND COMPENSATION, FOUND BY THE GATE RATHER THAN BY REASONING: python derives the USER SITE
  from HOME, `coverage` is installed there, and QA-03's subprocess instrumentation works by
  `sitecustomize` IMPORTING coverage in every cct child. A sandboxed HOME makes that import raise
  `ModuleNotFoundError`, the bootstrap silently does nothing, and the floor reads **94% with
  cli.py at 38%** while every test still passes — the instrumentation dies quietly and only the
  total shows it. `base_env` therefore sets `PYTHONUSERBASE` to the REAL user base, which is
  read-only package loading rather than a data path, so it is no weaker than the pre-sandbox
  state. Anything else that resolves packages or caches through HOME belongs on that same list.
  Everything else stays per-variable, and `CLAUDE_CONFIG_DIR` returns to the must-be-UNSET list.
- `~/Agent-cct-test` exists and is a directory (create if absent) and is not a
  symlink into ~/Agent.

A cheap autouse per-test guard re-asserts the env variables above still resolve
into the sandbox (catches monkeypatch leaks between tests); failure = that
test ERRORs and the run is marked canary-dirty (§5 semantics).

## 3. Planted canaries (detect deletion/truncation/rewrite sweeps)

At session start, plant ONE file per directory below, named
`.x07-canary-<runid>` with 64 random bytes; record `(path, sha256, size, inode)`
in `$SANDBOX/x07/plants.json`:

    ~/.claude/tmux-sessions/     ~/.claude/heartbeats/     ~/.claude/agent-status/
    ~/.claude/cct-monitor/       ~/.config/tracker/         ~/Agent-cct-test/   (control plant)

At session end: every plant must exist with identical sha256+inode. Missing or
altered plant = VIOLATION (something swept/rewrote a real dir). Plants are
removed at teardown by exact recorded path only (never glob — CCT_SPEC §1.7);
plants from a crashed prior run (different runid) are reported as `stale`, not
deleted, not a violation.

Note: planting writes ONE inert dotfile into real dirs — accepted and bounded;
it is the only real-dir write the harness is allowed, plants never match any
consumer's glob (`*.json` readers skip dotfiles without `.json` suffix; verified
against read_fleets/read_heartbeats/observer globs).

## 4. Detection sweeps (session end; live-machine-safe)

Recorded at session start: `T0` (monotonic + wall), bus size `O` and sha256 of
its first `min(size, 65536)` bytes, `tmux -L default list-sessions` name-set
`S0` (empty if server down), stat of P4 key files and P7/P1 credential files
(size+mtime+inode — stat only, never read creds content).

- **A. Namespace sweep (HARD):** no `cctt` occurrence outside sandbox roots:
  (a) `tmux -L default list-sessions` contains no `cctt*` name; (b) no file
  matching `*cctt*` under P1/P2/P4 or `~/Agent/*/agents.json` dirs
  (bounded find, -newer T0-stamp file first for speed, then name match);
  (c) no `cctt` substring in any real registry (`grep -l cctt ~/Agent/*/agents.json`);
  (d) no line in the real bus tail (bytes O..EOF) whose `from`/`to` contains
  `cctt` (parse-tolerant scan, corrupt lines skipped).
- **B. Bus append-only prefix (HARD):** real bus size ≥ O and sha256 of its
  first min(O, 65536) bytes unchanged. (Real agents legitimately APPEND during
  the run; a shrink or head-rewrite is a violation regardless of author.)
- **C. Encoded-cwd leak (HARD, sharp):** no directory under real
  `~/.claude/projects/` whose name starts with `-home-user-Agent-cct-test` or
  contains `cctt`, and none newer than T0 whose name encodes a path under
  $SANDBOX (encode() from c8-path-encoding-vendored.py applied to sandbox roots
  → literal dir-name prefixes to check). This catches the classic leak: dummy
  engine launched with sandbox cwd but REAL CLAUDE_DIR.
- **D. Default-socket kill check (SOFT):** `S0 \ S_end` (sessions that vanished
  from the real socket) is reported with names + timestamps for human review —
  live sessions can end legitimately, so this warns, it does not fail. A vanish
  set that intersects the protect-list names escalates the warning to VIOLATION
  (nothing on the real protect-list may die during a test run).
- **E. Creds/keys stat check (HARD):** P4 fleet-accounts.json + each
  `openrouter/*.key`, and `.credentials.json` under P1/P7: size+mtime+inode
  unchanged. These have no legitimate high-frequency writer; a concurrent human
  change mid-run is rare enough that a human reviews the report and reruns.
- **F. Plant verification** per §3.

## 5. Failure semantics (review law)

- Pre-flight failure → run REFUSES to start; exit 2; no tests executed.
- Any HARD violation (or per-test guard trip) → the suite exits non-zero even if
  every functional test passed; `$SANDBOX/x07/report.json` lists each violation
  as `{check, evidence_path, expected, observed}`; a human-readable block prints
  to stderr headed `X-07 CANARY VIOLATION`.
- A canary violation INVALIDATES the entire run's results — no section may be
  reported green off that run, rerunning without a root-cause is forbidden, and
  it must be escalated to the manager immediately (and by them to the owner, since real
  state may need restoring from the 04:30 backup). The suite must NOT attempt
  any auto-repair of real dirs.
- SOFT findings (D, stale plants) never gate alone but are attached to the run
  report; the reviewer (me) judges them on every review pass.
- The canary machinery itself is under test: X-07's positive control — a
  deliberate sacrificial run in a nested sandbox where a fake "protected set"
  points at a THROWAWAY dir and a test intentionally writes a `cctt` file there
  — must produce exactly one violation. (The tripwire that can't trip is the
  most dangerous kind; the positive control runs against fake protected paths
  only, never the real ones.)

## 6. When it runs

Session start (pre-flight + plant + snapshot) → autouse per-test env guard →
session end sweep (pytest sessionfinish hook, ALSO registered via atexit so an
interrupted run still sweeps). The [S]/E2E manual tier reuses the same conftest;
`~/Agent-cct-test` is a sandbox root there too, the protected set is identical.
