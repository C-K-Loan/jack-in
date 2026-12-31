# ruff: noqa: INP001
# ruff: noqa: E501, D103
"""Regenerate cct/knownkeys.py (the KNOWN_KEYS table) and docs/CONFIG.md from the source.

Every `CCT_*` name written in cct/ or bin/ is a key. Tier: `profile` = readable from
~/.cct/config (the allowlist in cct/config.py), `test` = CCT_TEST_*, `internal` = env only.
The one-line doc is the first trailing comment found beside the name (config.py first), kept
by hand once edited: re-running only adds new names and never rewrites a doc or tier already there
(the OVERRIDES below only seed a name that has no row yet). A family row (a key ending in `_`, e.g.
CCT_BOXPROXY_LIMIT_: the code builds `CCT_BOXPROXY_LIMIT_<VERB>` at run time, so no source text
spells it) is added to the table by hand and then survives, covers the names under it, and their own rows are not added.
The output is ruff-format clean, so regenerating on a clean tree changes nothing.
Usage: python3 scripts/gen_known_keys.py   (then commit both files)
"""

from __future__ import annotations

import json
import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
NAME = re.compile(r"\bCCT_[A-Z0-9_]*[A-Z0-9]\b")
WIDTH = 100  # ruff line-length: a row longer than this is written in the split form

# keys only dash/ reads, which source_names() does not scan
DASH_KEYS = ("CCT_DASH_ALLOW_NO_BROWSER", "CCT_DASH_ROSTERS_DIR")

OVERRIDES = {
    "CCT_DASH_ALLOW_NO_BROWSER": "1 on a host with no browser: dash browser tests there are counted skips, not FAILs (dash/tests/run_sharded.py; default: FAIL)",
    "CCT_CELL_BROWSER": "on = this host may run a browser in a sandbox cell (`cct org set-isolation ... browser=headless|desktop`); default off; it approves nothing by itself",
    "CCT_RUNNER_DENY_PATHS": "`:`-separated extra data roots every cell user is denied by ACL (provision-runner), added to the built-in /mnt:/media",
    "CCT_AUTOREVIVE": "off stops the daemon's tmux-death watcher (default on): after an UNEXPECTED tmux server death it revives the agents that were live",
    "CCT_PTY_ORPHAN_TTL": "seconds a pty engine outlives a dead or replaced tmux server, waiting for `cct recover`/`cct <name>` to give it a new pane (default 3600; 0 = the old behaviour: the engine dies with its pane)",
    "CCT_AUTOREVIVE_INTERVAL": "seconds between the daemon's tmux-death watcher ticks (default 5)",
    "CCT_AUTOREVIVE_BATCH": "agents revived per batch after a tmux death (default 3)",
    "CCT_AUTOREVIVE_GAP": "seconds between revive batches (default 30)",
    "CCT_AUTOREVIVE_MAX_TRIES": "revive attempts in a row on one agent that keeps going down with tmux (or fails to start) before autorevive leaves it down and raises one inbox item (default 3; an agent still live an hour after its last attempt starts from zero)",
    "CCT_AUTOREVIVE_MAX_LOAD": "a revive batch waits while load1 is above this (default: the CPU count, at least 8); a kept engine that only needs a pane does not wait",
    "CCT_AUTOREVIVE_MAX_WAIT": "seconds a revive waits for the load to drop; then a second fyi, and the rest comes back one at a time (default 900)",
    "CCT_AUTOREVIVE_SETTLE": "seconds autorevive waits after a tmux death for pty holders that are still shutting down, so their agents are revived too (default 180)",
    "CCT_AUTOREVIVE_MAX_AGE": "seconds: a tmux death whose last sighting is older than this is a host outage, not revived (default 600)",
    "CCT_ATTACH_ID": "set by cct on a remote attach: a random id under which the far host records which session it attached; never inherited by agents",
    "CCT_ATTACH_ONLY": "1, set by cct when a dropped remote attach reconnects: re-attach the session recorded under CCT_ATTACH_ID or say it ended, never start one",
    "CCT_RECONNECT_WAIT": "seconds `cct <name>` waits for a vanished session to come back and reattaches before giving up (default 600; 0 = old exec attach)",
    "CCT_LIVE_WEBVPN": "1 runs test/test_webvpn_live.py: real calls through the web-vpn cell, by hand after the owner's OK (default skipped)",
    "CCT_LIVE_WEBVPN_CELL": "the cell the live web-vpn test checks, <org>/<fleet> (no default: the test fails without it)",
    "CCT_LIVE_WEBVPN_KILL": "seconds: also run the live kill-switch tests (stop the vpn relay; watch the tunnel's owner stop and start it) in that window",
    "CCT_PANE_DISPLAY": "a new pane's DISPLAY: 1 (default) = the desktop session's, so claude pastes screenshots through the clip shim; 0 = none; :N = that display",
    "CCT_CHANNEL": "engine channel interface mode: off (default) | shadow (compare to the pane reading, deliver nothing) | on",
    "CCT_GATE_RESULTS": "the merge train's results file read by `cct gate-route` (default <CCT_DIR>/gate-results.jsonl)",
    "CCT_CHILD_REPORT": "1 makes a child's `cct agent-status done` message its live parent (parked until it wakes); default off",
    "CCT_GATE_ROUTE": "1 lets `cct gate-route` send RED/ERROR verdicts to the owning dev; default off",
    "CCT_FETCH_ADDR": "host:port of the sandbox download proxy, read by cct-fetch in a cell (podman secret fetch_addr; no default)",
    "CCT_FETCH_DONE_DIR": "the finished-downloads folder `cct-fetch status` shows in a cell, display only (podman secret fetch_done_dir, optional; default <quarantine>)",
    "CCT_FETCH_TOKEN": "bearer token for the sandbox download proxy; set inside the box from the torrent_token podman secret, read by cct-fetch",
    "CCT_MODEL_FWD": "set INSIDE a sandbox box (127.0.0.1:<port>, from the launch): cct-fwd also listens there and CONNECTs it through the egress broker, so the plain-http model route reaches the host path filter",
    "CCT_BOXPROXY_ADDR": "loopback host:port of cct-boxproxy, the cell's tool into the Sandboxie wrapper (default 127.0.0.1:18796; the unit install refuses a taken port)",
    "CCT_BOXPROXY_SSH": "user@host[:port] of the Windows box host for cct-boxproxy (unset = the proxy refuses to start; its host key must be the pinned one)",
    "CCT_BOXPROXY_KNOWN_HOSTS": "cct-boxproxy's OWN known_hosts file holding only the pinned box host's key (default <CCT_DIR>/boxproxy/known_hosts)",
    "CCT_BOXPROXY_KEY": "secret-store name of the cct-boxproxy ssh key (default boxrpc_ssh_key; never printed)",
    "CCT_BOXPROXY_GPU_URL": "the GPU state URL cct-boxproxy checks before every call (os must be windows, no HOLD; unset = every call is refused)",
    "CCT_BOXPROXY_KEY_ALIAS": "known_hosts alias of the pinned box host for cct-boxproxy (default: the ssh target's own host; never a site name)",
    "CCT_DASH_WAKE_URL": "the dash's power API wake URL (apiv1_chats); read at import — restart the dash after changing; unset = wake returns 503",
    "CCT_DASH_WAKE_HOSTS": "the dash's comma-separated wakeable hosts (apiv1_chats); read at import — restart the dash after changing; unset = none",
    "CCT_DASH_HOST_META": "the dash's alias=os/machine,... host table (`local` = this machine); read at import; unset = only this machine, under its own hostname",
    "CCT_DASH_HOST_ALIASES": "typed=name,... host spellings an address also accepts, in cct and the dash (name = a listed host or this one); the dash reads it at import; unset = none",
    "CCT_DASH_ORG_OPTIONS": "the comma-separated options of the dash's org filter; read at import; unset = only 'all orgs'",
    "CCT_DASH_HOST_LABELS": "the dash's host=label,... display labels (apiv1_chats); read at import — restart the dash after changing; unset = none",
    "CCT_TELEPORT_HOSTS": "`cct teleport`: comma-separated ssh aliases it may send a conversation to, read only from the account's own ~/.cct/config (unset = none)",
    "CCT_MOVE_BULK_HOSTS": "`cct move`: comma-separated ssh aliases with a bulk disk (unset = no bulk hosts, same-location rule everywhere)",
    "CCT_SANDBOX_VISION_MODEL": "the second model id of the loopback model proxy, for cct-boxproxy's look(): one marked PNG per request, JSON out, 150 tokens (default local-vision-model)",
    "CCT_APT": "image BUILD arg (not an env var): apt packages of the cell's tools= (made by cct from its fixed catalog, never free text)",
    "CCT_PIP": "image BUILD arg (not an env var): pip packages of the cell's tools= (from the fixed catalog)",
    "CCT_NPM": "image BUILD arg (not an env var): npm packages of the cell's tools= (from the fixed catalog)",
    "CCT_TOOLS_LABEL": "image BUILD label (not an env var): the cct.tools hash of the cell's tools= row, baked into the image and staged in cct-image-args for the publish script",
    "CCT_SANDBOX_ORGS": "org folders (space separated) whose opencode gets the sandbox model; empty = nothing changes",
    "CCT_SANDBOX_MODEL": "sandbox model mode: openrouter (default) | local | off",
    "CCT_SANDBOX_KEY": "secret-store name of the sandbox OpenRouter key (the only place the key name lives)",
    "CCT_SANDBOX_OR_MODEL": "the OpenRouter model for sandbox orgs (default qwen/qwen3.7-flash)",
    "CCT_SANDBOX_LOCAL": "ip:port of the local OpenAI-compatible model server for sandbox orgs",
    "CCT_SANDBOX_LOCAL_MODEL": "the model name the local sandbox server answers to",
    "CCT_SANDBOX_FETCH": "on: sandbox orgs also get the download helper for legal files (secret + allowlist entry)",
    "CCT_SANDBOX_FETCH_KEY": "secret-store name of the download-queue proxy token",
    "CCT_SANDBOX_FETCH_ADDR": "ip:port of the download-queue proxy (allowlisted for sandbox orgs)",
    "CCT_SECRET_CMD": "secret provider: a command run as `<cmd> <NAME>` whose stdout is the value (default empty: then env CCT_SECRET_<NAME>, then file ~/.cct/secrets/<NAME>, mode 0600)",
    "CCT_SECRET_LIST_CMD": "command that lists the secret store: `<cmd>` prints its groups, `<cmd> <group>` the names in one (first word of each line; a group starting with _ is skipped); read ONLY from the account's own ~/.cct/config; needed when CCT_PAYLOAD_REAL_SECRETS is on",
    "CCT_PAYLOAD_REAL_SECRETS": "1 = `cct handoff` and the live payload test also look for every value of the secret store and refuse on a hit, or when the store cannot be read whole (default off; a value set in the account's own ~/.cct/config cannot be switched off by the environment)",
    "CCT_VOICE_TOKEN": "the voice-profile token VALUE passed by the client config env (cct mcp --profile voice); checked against the secret in constant time, never printed",
    "CCT_CALL_NAME": "name of the one agent that voice calls run as (default call-master); read ONLY from the account's own ~/.cct/config; a reserved name or the human's own is refused",
    "CCT_CELL_REPORT_TO": "session that receives the reports of sandbox cells (`cct org cell-report`); read ONLY from the account's own ~/.cct/config; unset or not a usable session name = reports are refused and the cell-report log says why",
    "CCT_LEGACY_NAMES": "`required` = a build without cct/legacy-names.json (the old names this host still reads, and its deny entries) is an error; read ONLY from the account's own ~/.cct/config",
    "CCT_VOICE_TOKEN_NAME": "secret NAME the voice MCP token is checked against (default cct/voice_mcp_token); read ONLY from the account's own ~/.cct/config, never from the caller's environment",
    "CCT_VOICE_VIA": "marker a VERIFIED voice MCP server sets for its verb children: the sender becomes '<human> via <tag>' (counts only with the voice token)",
    "CCT_DASH_ORIGINS": "comma-separated private host names a reverse proxy fronts for the dash (unset = none: loopback and the node's own name only; env or profile)",
    "CCT_PUBLIC_HOST": "name clients reach the dash by, for the desktop installer URL and the pairing QR (host or host:port; unset = loopback 127.0.0.1:8765; env or profile)",
    "CCT_DIGEST_REPOS": "owner/repo[,owner/repo] the digest reads merged PRs from (unset = no GitHub section)",
    "CCT_GH_TOKEN_FILE": "`cct pr` and task rows: file (mode 0600) with gh's token (unset = gh's own login)",
    "CCT_GH_TOKEN_CMD": "`cct pr` and task rows: command (no shell, 5 s) printing gh's token; used when no token file is set",
    "CCT_DASH_REPO": "owner/repo the dash 'In flight' panel reads (env or profile; unset = no GitHub panel)",
    "CCT_BURN_URL": "budget exporter stats.json URL(s), comma-separated; unset = the monitor makes no request",
    "CCT_ACCT_MAP": "JSON file mapping fleets to Claude accounts (default fleet-accounts.json)",
    "CCT_ANSWER_GAP_S": "seconds between keystrokes when `cct answer` presses a prompt choice",
    "CCT_ANSWER_SETTLE_S": "seconds `cct answer` waits after pressing before it re-reads the screen",
    "CCT_BACKUP_DIR": "where `cct backup` writes (default <CCT_DIR>/backups)",
    "CCT_BUDGET_DAY_PCT": "daily share of the weekly allowance one agent may use before the monitor warns (default 15)",
    "CCT_BUDGET_WEEK_WARN": "percent of the weekly allowance at which the monitor warns (default 70)",
    "CCT_BUS_MAX_BYTES": "rotate the message bus past this many bytes (default 32 MiB): to <bus>.1, then to numbered segments, all kept",
    "CCT_CODEX_DIR": "codex config/session directory",
    "CCT_DAEMON_MAX_RSS_MB": "the helper daemon exits after a reply once its memory passes this (default 100)",
    "CCT_DAEMON_TTL": "seconds the helper daemon caches an identical read-only request (default 1.0; ls and top 3.0 unless set)",
    "CCT_DASH_FAVS": "file of the dashboard's favourite sessions (default dash-favs.json)",
    "CCT_DASH_FLEET_REPOS": "file mapping fleets to repos for the dashboard (default fleet-repos.json)",
    "CCT_DASH_ROSTERS_DIR": "folder whose subfolders hold the per-repo agent rosters the dash reads (default ~/Agent; the dash's env only, read at import)",
    "CCT_DASH_NEEDS_ARCHIVE": "file of archived dashboard needs (default dash-needs-archive.json)",
    "CCT_DASH_ORG_ASSIGN": "file of dashboard fleet-to-org assignments (default dash-org-assign.json)",
    "CCT_DASH_SENDLOG": "JSONL log of sends made from the dashboard (default ~/.cct/dash-sends.jsonl)",
    "CCT_DB_FULL_CHAIN": "central DB: re-base the replica after this many incremental pulls",
    "CCT_DB_FULL_EVERY_S": "central DB: re-base the replica from a full copy every this many seconds",
    "CCT_DB_PRIMARY": "central DB: ssh alias of the primary host, or `local` on the primary itself",
    "CCT_DB_PULL_INCREMENTAL": "0 = the replica always pulls a full copy instead of increments",
    "CCT_DB_ROWS_MAX": "central DB: more changed rows than this and the primary sends a full snapshot (default 20000)",
    "CCT_DB_ROWS_WHOLE_MAX": "central DB: a table with at most this many rows travels whole (default 2000)",
    "CCT_DIGEST_TZ": "time zone the digest uses for its day boundaries (default Europe/Berlin; UTC if unknown)",
    "CCT_DM_RELAY": "retired: no longer read",
    "CCT_EGRESS_SOCK": "container runner: unix socket of the egress proxy (set by cct, not by hand)",
    "CCT_DEVICES_TRANSMIT": "set INSIDE a devices cell by the runner (filtered|full): cct-flipper's transmit filter mode — the devices grant's transmit=, never set by hand",
    "CCT_ENGINE_CMD_DUMMY": "test-only: command the `dummy` engine runs",
    "CCT_FLEET_REPORT_DIR": "directory of fleet-report files (default <CCT_DIR>/fleet-reports)",
    "CCT_FLEET_VIEW": "off = no fleet-view tmux key bindings",
    "CCT_GH": "the `gh` command the digest and `cct pr` use (default gh)",
    "CCT_HB_DIR": "heartbeat state directory",
    "CCT_HB_TOKEN": "set by cct for a heartbeat process; identifies its lock file",
    "CCT_HOST": "display label for this host (default: the hostname)",
    "CCT_INBOUND_ACCEPT": "off = do not set crossSessionInbound=accept in a bypass-mode Claude account's settings",
    "CCT_INBOX_DIR": "directory of per-agent parked-message inboxes",
    "CCT_INBOX_ITEMS_DIR": "directory of dashboard inbox items (questions, reviews, blockers)",
    "CCT_INBOX_NO_FORWARD": "1 = do not forward inbox items to the central store",
    "CCT_IPC_SOCK_DIR": "directory for engine IPC sockets (tests redirect it)",
    "CCT_JOURNAL_KEEP": "sealed identity-journal segments kept by prune (default 4)",
    "CCT_JOURNAL_MAX_BYTES": "rotate the identity journal's active segment past this (default 16 MiB)",
    "CCT_KEY_DIR": "directory of API key files cct reads (default <CCT_DIR>/keys)",
    "CCT_LOGINCTL": "the `loginctl` command cct calls (default loginctl)",
    "CCT_LS_ADOPT_TTL": "seconds `cct ls` caches the adoptable-session scan (default 30; 0 = off)",
    "CCT_MCP_DEFAULT": "off = fresh claude/codex/opencode spawns get no cct MCP tools (`--mcp` forces them on)",
    "CCT_AUTOCOMPACT_TOKENS": "monitor policy (default OFF): an IDLE claude agent whose context is over this many tokens gets `cct compact`, once per idle stretch, never while busy or a draft is open",
    "CCT_MODEL_SETTLE_S": "seconds `cct model` waits for a model dialog before checking the pane",
    "CCT_MON_DIR": "monitor state directory",
    "CCT_MOVE_BULK_ROOT": "`cct move`: root on the destination host for bulk project data",
    "CCT_NOTIFY_CMD": "retired: no longer read",
    "CCT_NO_DAEMON": "1 = never use the helper daemon; every call runs in a fresh process",
    "CCT_OPENCODE_DIR": "opencode config/session directory",
    "CCT_OUTBOX_DIR": "directory of queued (undelivered) cross-host sends",
    "CCT_PROJECTS_FILE": "file of recorded projects",
    "CCT_READY_TIMEOUT": "seconds a spawn waits for the engine's prompt before reporting not-ready (default 40)",
    "CCT_REAP_AFTER": "seconds of idleness before an agent may be reaped",
    "CCT_REAP_PROTECT": "space-separated session names or shell patterns (`*`, `?`, `[...]`) the reaper never touches",
    "CCT_HEADLESS_AS": "the pane-less identity an outside session speaks as; counts only with CCT_HEADLESS_TOKEN, never a profile key (docs/OUTSIDE-SESSIONS.md)",
    "CCT_HEADLESS_TOKEN": "the VALUE that proves CCT_HEADLESS_AS, put in the env by a launcher from the secret store; checked in constant time, never printed, never a profile key",
    "CCT_HEADLESS_MAX_BYTES": "per-message cap in bytes for a pane-less agent's inbox (default 4096; a longer message is refused, never truncated)",
    "CCT_HEADLESS_RETENTION_HOURS": "hours a pane-less agent's stored rows stay in its inbox before the next write moves them to headless/archive/ (default 24)",
    "CCT_REGISTRY_FILE": "file name of the per-project agent registry (default cct-agents.json)",
    "CCT_REMOTE_PROBE_TTL": "seconds a reachability probe of a remote host is cached (default 600)",
    "CCT_RUN_DIR": "directory of `cct run` lane records",
    "CCT_RUN_UUID": "set by cct for a `cct run` child; its lane's conversation id",
    "CCT_SEND_BURST": "agent sends to one target per window before more are queued (default 20; 0 = off; a guard against accidental loops, not against a hostile agent: --high and 0 still send)",
    "CCT_SEND_BURST_WINDOW": "seconds of the CCT_SEND_BURST window (default 60)",
    "CCT_SEND_DEVICE": "device label (e.g. iphone) a dashboard send carries into the pane attribution",
    "CCT_SEND_DIRCHECK": "off = send even when the target's working directory looks unreachable",
    "CCT_SEND_FAST": "1 = skip the post-delivery settle wait (never the delivery check)",
    "CCT_SEND_ID": "set by cct on a relayed send; dedupe id, never inherited by agents",
    "CCT_SEND_LOCK": "path of the lock file that serialises typing into panes",
    "CCT_SEND_LOCK_TIMEOUT": "seconds a send waits for the typing lock (0 = no limit)",
    "CCT_SEND_LOOP": "times two agents may trade the same text before it is queued (default 6; 0 = off)",
    "CCT_SEND_LOOP_WINDOW": "seconds of the CCT_SEND_LOOP window (default 600)",
    "CCT_SEND_MAX_ATTEMPTS": "most delivery attempts for one send (default 3)",
    "CCT_SEND_ORIGIN": "who a send is attributed to; set by cct for agents and `cct run` lanes",
    "CCT_SEND_SETTLE_TIMEOUT": "seconds a send waits for the pane to settle (default 120)",
    "CCT_SEND_STAMP": "file recording the time of the last send (spacing between sends)",
    "CCT_SEND_STAMP_DIR": "directory of per-target last-send stamps",
    "CCT_SEND_THROTTLE": "minimum gap in seconds between sends into the same pane (default 0 = none)",
    "CCT_SEND_TOTAL_TIMEOUT": "overall seconds one send may take before giving up",
    "CCT_SEND_TRANSPORT": "force a transport for sends: pty or ipc (default: auto)",
    "CCT_SEND_VERIFY_TIMEOUT": "seconds a send waits to see its message arrive",
    "CCT_SEND_WAIT_IDLE": "1 = a send waits for the target to be idle before typing",
    "CCT_SESSION": "nothing sets it; `cct rollback` records it as who rolled back, else $USER",
    "CCT_SETTINGS_FILE": "file of cct's own settings (default settings.json)",
    "CCT_SHADOW_MARK": "when set, stamped as `via` on bus records this process writes (default empty)",
    "CCT_SPEC": "not a setting: names the behaviour-spec document in comments",
    "CCT_SSH": "the ssh command cct uses (default ssh)",
    "CCT_SSH_CONNECT_TIMEOUT": "ssh ConnectTimeout in seconds for cross-host calls",
    "CCT_SSH_MUX": "on/off: reuse ssh connections (default on, off in tests)",
    "CCT_STATUS_DIR": "directory of per-agent status records",
    "CCT_SYSTEMCTL": "the `systemctl` command cct calls for --user units (default systemctl)",
    "CCT_TASK_DIR": "directory of task files",
    "CCT_TEST_BACKUP_FAIL_ON": "test hook: make `cct backup` fail at a named step",
    "CCT_TEST_BACKUP_STAMP": "test hook: fixed timestamp for backup names",
    "CCT_TEST_CONTAINER_HOP": "test hook: fake command for container hops",
    "CCT_TEST_CONTROL_DIE": "test hook: kill the control process at a named point",
    "CCT_TEST_DB_NOW": "test hook: fixed clock for the central DB",
    "CCT_TEST_FORWARD_ENV": "test hook: extra env vars forwarded across a hop",
    "CCT_TEST_HOLDER_SITE": "test hook: where the pty holder process is made to fail",
    "CCT_TEST_JOURNAL_KILL_AFTER": "test hook: SIGKILL after a named journal phase",
    "CCT_TEST_MODE": "1 = enable the CCT_TEST_* hooks (never set outside tests)",
    "CCT_TEST_MON_NOW": "test hook: fixed clock for the monitor",
    "CCT_TEST_SYSTEMCTL": "test hook: fake systemctl used under test mode",
    "CCT_TEST_SYSTEMD_RUN": "test hook: fake systemd-run used under test mode",
    "CCT_TEST_TTL": "seconds before a throwaway test spawn expires (default 2h)",
    "CCT_THEME": "light, dark or auto: colour theme for cct's tmux status line",
    "CCT_TRANSCRIPTS_VERIFY_S": "seconds between full verifications of the transcript backup",
    "CCT_TTL": "off = no automatic expiry for throwaway spawns",
    # hand-written docs for the keys a new user meets first
    "CCT_ROOT": "directory new agents start in (default ~/Agent); when it does not exist, the directory you run cct from; --cwd and --project override it",
    "CCT_HUMAN": "the human's own origin label on the bus and in panes (`cct init` writes it; default user; unset: a shell send is labelled human-cli); read from the account's own ~/.cct/config only, never from the environment",
    "CCT_PROFILE": "path of the profile file to read instead of ~/.cct/config",
    "CCT_DIR": "cct state directory (default ~/.cct)",
    "CCT_ALERT_TARGET": "session that gets the unknown-sender alert DM (default none: no alert is sent)",
    "CCT_TRANSCRIPTS_DEST": "where `cct transcripts backup` copies to: a path, or host:/path over ssh (unset = refuses)",
    "CCT_BUDGET": "off = the monitor never calls the burn exporter",
    "CCT_CLAUDE_DIR": "Claude config dir (default ~/.claude)",
    "CCT_MAP_DIR": "dir of the session-name to conversation mappings",
    "CCT_BUS": "path of the message bus jsonl",
    "CCT_CHANNELS": "comma list of reserved channel names (default human,updates)",
    "CCT_DB": "on = central database mode; off or unset = everything lives in plain files",
    "CCT_CGROUP": "on = run agents inside a resource-limited cgroup (default off)",
    "CCT_REAP": "idle reaper: on = may reap, dry = only print would-ask / would-reap (default), off = never, even with `cct monitor --reap`",
    "CCT_TMUX_SOCKET": "tmux socket name or path cct uses (default: tmux's own); the human-only gate never reads it (nor TMUX/TMUX_PANE) - it derives its verdict from the caller's /proc ancestry only",
    "CCT_ENGINE_CMD_": "family CCT_ENGINE_CMD_<ENGINE>: override the command that launches that engine",
    "CCT_TEST_": "family of test hooks, inert without CCT_TEST_MODE=1",
    "CCT_BODY_": "internal family: message-body transport variables",
}


def source_names() -> dict[str, str]:
    docs: dict[str, str] = {}
    files = [f for d in ("cct", "plugins") for f in sorted((ROOT / d).rglob("*.py"))]
    files += sorted((ROOT / "bin").glob("*"))
    files.sort(key=lambda p: p.name != "config.py")  # config.py's comments win
    for f in files:
        if not f.is_file():
            continue
        try:
            lines = f.read_text(encoding="utf-8").splitlines()
        except (UnicodeDecodeError, OSError):
            continue
        for ln in lines:
            for m in NAME.finditer(ln):
                name = m.group(0)
                tail = ln[m.end() :]
                c = re.search(r"#\s*(.+)$", tail)
                text = c.group(1).strip() if c else ""
                if name not in docs or (not docs[name] and text):
                    docs[name] = text
    for name in DASH_KEYS:
        docs.setdefault(name, "")
    return docs


def profile_keys() -> set[str]:
    sys.path.insert(0, str(ROOT))
    from cct.config import _KNOWN_PROFILE_KEYS

    return set(_KNOWN_PROFILE_KEYS)


def existing() -> dict[str, tuple[str, str]]:
    p = ROOT / "cct" / "knownkeys.py"
    if not p.exists():
        return {}
    ns: dict = {}
    exec(compile(p.read_text(encoding="utf-8"), str(p), "exec"), ns)  # noqa: S102 - our own file
    return dict(ns["KNOWN_KEYS"])


def existing_env_only() -> set[str]:
    """The hand-marked ENV_ONLY set of the current table (kept across regeneration)."""
    p = ROOT / "cct" / "knownkeys.py"
    if not p.exists():
        return set()
    ns: dict = {}
    exec(compile(p.read_text(encoding="utf-8"), str(p), "exec"), ns)  # noqa: S102 - our own file
    return set(ns.get("ENV_ONLY", ()))


def _q(text: str) -> str:
    """A string literal the way ruff format writes it: double quotes unless the text has some."""
    return repr(text) if '"' in text else json.dumps(text, ensure_ascii=False)


def _row(key: str, tier: str, doc: str) -> list[str]:
    one = f"    {_q(key)}: ({_q(tier)}, {_q(doc)}),"
    if len(one) <= WIDTH:
        return [one]
    return [f"    {_q(key)}: (", f"        {_q(tier)},", f"        {_q(doc)},", "    ),"]


def build_table(
    found: dict[str, str], prof: set[str], old: dict[str, tuple[str, str]]
) -> dict[str, tuple[str, str]]:
    families = {k for k in old if k.endswith("_")}
    table: dict[str, tuple[str, str]] = {}
    for name in found:
        if name in old and old[name][1]:  # a row already there is hand-kept: tier and doc stay
            table[name] = old[name]
        elif name not in old and name.startswith(tuple(families)):
            continue  # a member of a family row: the family documents it
        elif name in OVERRIDES:
            table[name] = (
                "test" if name.startswith("CCT_TEST_") else _tier(name, prof),
                OVERRIDES[name],
            )
        else:
            tier = "test" if name.startswith("CCT_TEST_") else _tier(name, prof)
            table[name] = (tier, found[name].replace('"', "'")[:140])
    for fam in families:  # no source text spells a family name, so it never comes from `found`
        table[fam] = old[fam]
    return dict(sorted(table.items()))


def _tier(name: str, prof: set[str]) -> str:
    return "profile" if name in prof else "internal"


def main() -> int:
    table = build_table(source_names(), profile_keys(), existing())
    out = [
        '"""The CCT_* settings table. GENERATED by scripts/gen_known_keys.py; edit docs by hand."""',
        "# ruff: noqa: E501",
        "",
        "from __future__ import annotations",
        "",
        "KNOWN_KEYS: dict[str, tuple[str, str]] = {",
    ]
    for k, (t, d) in table.items():
        out += _row(k, t, d)
    out += ["}", ""]
    env_only = sorted(existing_env_only() & set(table))
    out += [
        "# Keys read only from the process env of a separate daemon: `cct settings set` refuses them.",
        "# Marked by hand (the generator keeps the set); grep the readers before adding a key.",
        "ENV_ONLY: frozenset[str] = frozenset(",
        "    {",
        *[f"        {_q(k)}," for k in env_only],
        "    }",
        ")",
        "",
    ]
    (ROOT / "cct" / "knownkeys.py").write_text("\n".join(out), encoding="utf-8")
    md = [
        "# cct settings",
        "",
        "Generated from `cct/knownkeys.py` by `scripts/gen_known_keys.py`. Precedence: environment, then `~/.cct/config` (`KEY=VALUE` lines; `CCT_PROFILE` points elsewhere), then the built-in default.",
        "",
        "Tiers: **profile** = may be set in `~/.cct/config`; **internal** = environment only, tuning or kill-switches; **test** = test hooks, inert without `CCT_TEST_MODE=1`. A key marked **env-only** is read only from the process environment of a separate daemon (e.g. cct-boxproxy): set it in that daemon's systemd unit drop-in. `cct settings` is a separate store that no `CCT_*` key is read from, so `cct settings set CCT_...` is refused.",
        "",
    ]
    for tier in ("profile", "internal", "test"):
        md += [f"## {tier}", "", "| key | what it does |", "|---|---|"]
        md += [
            f"| `{k}` | {'**env-only** (daemon env; `cct settings set` refuses it): ' if k in env_only else ''}{d.replace('|', '/') or '—'} |"
            for k, (t, d) in table.items()
            if t == tier
        ]
        md.append("")
    (ROOT / "docs" / "CONFIG.md").write_text("\n".join(md), encoding="utf-8")
    print(f"{len(table)} keys", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
