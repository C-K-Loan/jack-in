"""Single source of truth for cct's subcommand set (CLI-HARDENING a).

Every user-facing subcommand is declared ONCE here. Three things that used to be
hand-maintained in `cli.py` and drifted apart now DERIVE from this registry:

  * ``--help`` (the subcommand section of USAGE_TEXT)  -> ``render_subcommands()``
  * the typo-guard's ``_KNOWN_SUBCOMMANDS``            -> ``known_subcommands()``
  * the reserved session names (``names.RESERVED``)     -> ``all_names()``

A test (``test_cli_registry_matches_dispatch``) diffs this registry against the keys
of ``cli._DISPATCH`` and against the rendered ``--help``, so a subcommand can never
exist in one place and be missing from the others (USER's headline: "--help has no
heartbeat data").

Internal, underscore-prefixed entrypoints (``_hb-loop`` etc.) are deliberately
NOT registered here: they are excluded from ``--help`` and the typo-guard by the
same underscore rule the diff-test applies, so they need no declaration.
"""

from __future__ import annotations

from typing import NamedTuple


class Command(NamedTuple):
    """One public subcommand: its name, help group, arg-hint, and one-line blurb."""

    name: str
    group: str
    args: str  # arg hint rendered after the name, e.g. "[--high] <name> <msg>"
    blurb: str  # one-line description, right-column in --help
    aliases: tuple[str, ...] = ()  # deprecated/alternate spellings (known, but not listed)


# Ordered; groups render in first-seen order, commands within a group in list order.
COMMANDS: tuple[Command, ...] = (
    # ── COORDINATE ──
    Command(
        "send",
        "COORDINATE",
        "[--high] [--fast] [--on-wake] [--file f] [--from s] [--as-worker-of "
        "<parent>] [--dedup-key k] <name> <msg>",
        "verified delivery (see SEND EXIT CODES: 0/5/9 are not retried)",
    ),
    Command(
        "send-human",
        "COORDINATE",
        '[--high] [--fyi] "<msg>"',
        "DM the human (--fyi: projects/FYI feed)",
        aliases=("dm",),
    ),
    Command(
        "broadcast",
        "COORDINATE",
        "[--high] [--wake] [--on-wake] [--fleet f|--all|--tag t|<name>...] [--file f] "
        "[--dedup-key k] [--json] [--] <msg>",
        "message every member of a fleet",
    ),
    Command(
        "peek",
        "COORDINATE",
        "<name> [lines] [--full] [--json]",
        "show what a session said (--full: its terminal)",
    ),
    Command(
        "paste",
        "COORDINATE",
        '<name|host:name> ["caption"] | --file <path> <target> | --install',
        "send a clipboard image (or file) to a session, local or remote",
    ),
    Command(
        "model",
        "COORDINATE",
        "[--why <text>] <name|host:name> <model-id> | --log [<name>] [--json]",
        "switch a live claude session's model (human only; audited, --log shows it)",
    ),
    Command(
        "compact",
        "COORDINATE",
        '[--timeout s] <name|host:name> ["keep text"]',
        "type /compact into an IDLE claude session (refused while busy or a draft is open)",
    ),
    Command(
        "prompts",
        "COORDINATE",
        "[--json] [--local]",
        "agents waiting on input (any host): kind, screen tail, parsed options, screen hash",
    ),
    Command(
        "answer",
        "COORDINATE",
        "<name|host:name> --hash H (--pick N... | --text T | --keys K,...)",
        "answer a waiting agent's prompt (human origin only; refused if the screen moved)",
    ),
    Command("log", "COORDINATE", "[n] [project] [--json]", "recent fleet activity log"),
    Command(
        "bus",
        "COORDINATE",
        "import [<file>] [--dry-run|--apply] [--skip-invalid]",
        "backfill the DB bus",
    ),
    Command(
        "monitor",
        "COORDINATE",
        "[--once] [--auto] [--reap] [--dry] [--heal-dry] [--interval s] [interval]",
        "live fleet monitor pane (--dry only prints; --heal-dry logs what a healer would fix)",
    ),
    Command("idle", "COORDINATE", "[--days N] [--json]", "multi-day idle sessions + reaper plan"),
    Command(
        "sweep",
        "COORDINATE",
        "[--apply] [--json]",
        "dry-run (or --apply) reap of leaked dmypy daemons, test orphans and test tmux servers",
    ),
    Command("budget", "COORDINATE", "[--json]", "weekly quota % and agents over the daily cap"),
    Command(
        "inbox",
        "COORDINATE",
        '[--all] [--name n] [--json] | post --q|--review|--hard|--fyi "<text>" '
        "[--artifact p] | done <id> | --headless <name> [done <seq>]",
        "typed items for the human (q/review/hard/fyi) + open Q:/REVIEW:/HARD segments",
    ),
    Command(
        "ask",
        "COORDINATE",
        "ls [--all] [--json] | add <owner> | set|note|answer|done|drop|hand <id> ...",
        "the ask ledger: every ask of USER's has an owner, a done-when and a state",
    ),
    Command(
        "push",
        "COORDINATE",
        "ls | rm <id> | rotate",
        "phone push devices of the dash: list, remove a lost phone, renew the key",
    ),
    Command(
        "outbox",
        "COORDINATE",
        "[--name <n>] [--json] [--flush] [--timer on|off]",
        "in-flight send journal (#99): what a killed sender left behind, replayed on next idle",
    ),
    Command(
        "handoff",
        "COORDINATE",
        "<file|dir> [--note <text>] [--to <org>/<fleet>] [--max-mb <n>] [--force-path]",
        "hand a file to the human for review (handoff tree + inbox notice,"
        " not ~/Downloads); 'handoff ls' lists recent ones",
    ),
    Command(
        "digest",
        "COORDINATE",
        "[--hours N] [--post] [--quiet] [--timer on|off]",
        "write today's one-page digest (done / in flight / needs the human);"
        " --post to the dash inbox",
    ),
    Command(
        "errors",
        "INSPECT",
        "[-n N] [--by-signature] [--since 24h] [--component c] [--json]",
        "this host's structured error log (errors.jsonl): the last N, or grouped by signature",
    ),
    Command(
        "fleet-report",
        "COORDINATE",
        'set [--fresh] [--cooking "<t>"] [--roadmap-add i[=state]] [--lane l:a,b] '
        "[--needs-human i] [--needs-agent i=s] [--needs-yn i] | show | view [--watch s]"
        " | tmux-keys",
        "write (managers) or show the fleet's board card, validated against the contract",
    ),
    # ── LIFECYCLE ──
    Command(
        "up",
        "LIFECYCLE",
        "<project> [--engine e -m|--model model -a|--account acct --fleet f --brief msg "
        "--cwd dir --host h] [--pty|--no-pty] <role>...",
        "spawn a fleet of roles for a project",
    ),
    Command(
        "restart",
        "LIFECYCLE",
        "<name> [--pty|--no-pty] [--fresh] [--dry-run]",
        "resume the SAME conversation; PTY conversion requires a ready pane; "
        "--fresh stops an orphaned (pane-less) engine instead of reattaching it",
    ),
    Command(
        "sandbox-model",
        "LIFECYCLE",
        "[show | usage | brief | template <org> |"
        ""
        " box-proxy[-unit] | box-allow | claude-proxy|claude-key|claude-unit <org> <fleet>]",
        "the sandbox orgs' model (OpenRouter or local): settings, and the key's own USD budget",
    ),
    Command(
        "refresh-env",
        "LIFECYCLE",
        "[--apply] [--max N] [--json]",
        "restart IDLE, unattached claude agents that still carry a stale SSH env (dry run first)",
    ),
    Command(
        "rollback",
        "LIFECYCLE",
        "<name> [--turns N | --to <msg-uuid>] [--why TEXT] [--dry-run | --apply] "
        "[--wait-idle] [--json]",
        "cut a claude chat back N turns into a NEW session; the old one is kept, superseded",
    ),
    Command(
        "gate-route",
        "LIFECYCLE",
        "[--dry-run] [--max N] [--stats] [--json]",
        "tell the owning dev when the merge train turns their PR red (CCT_GATE_ROUTE=1; "
        "default off)",
    ),
    Command(
        "wait",
        "LIFECYCLE",
        "--children [--any|--all] [--timeout S] [--idle] [--fresh | --since-turn N] [--name <me>] "
        "[--json] | --idle <name>... [--any|--all] [--timeout S] | --orphans",
        "block until the sessions I spawned report done, or any named peer goes idle (rc 0 done, "
        "20 needs answer, 21 timeout, 22 refused, 23 no signal, 24 peer gone); --orphans lists "
        "live children whose spawner is gone",
    ),
    Command(
        "switch",
        "LIFECYCLE",
        "<name> <account> [--dry-run] [--drop-limits] | --fleet <f> <account> [--force]",
        "move to another account, lossless append",
    ),
    Command(
        "restore",
        "LIFECYCLE",
        "<fleet> | --tag <t> [--dry-run]",
        "resume every dormant member of a fleet (one agent: `cct <name>`; after a "
        "crash: `cct recover`)",
    ),
    Command(
        "recover",
        "LIFECYCLE",
        "[<name>...] [--apply] [--include-exited] [--since <hours>]",
        "after a crash: list what was live, clear stale pty debris, revive (dry-run "
        "by default; a fleet: `cct restore`)",
    ),
    Command(
        "autorevive",
        "LIFECYCLE",
        "[status | hold | tick]",
        "the daemon revives live agents after an UNEXPECTED tmux death; `hold` first makes "
        "the next kill-server/deploy restart deliberate",
    ),
    Command(
        "adopt",
        "LIFECYCLE",
        "[<uuid|title> --as <name> [--i-quit-it] | --self --as <name> [--fleet <f>]]",
        "bring an unmanaged session under cct",
    ),
    Command(
        "kill",
        "LIFECYCLE",
        "<name> [--dry-run]",
        "kill the tmux host, keep the mapping (resumable); --dry-run only says what would happen",
    ),
    Command(
        "move",
        "LIFECYCLE",
        "<name> <host> | --many a,b,c <host> | --fleet <fleet> <host> [--apply] [--force] "
        "[--yolo] [--wait-idle[=SECS]] [--mark] [--big] [--force-preflight] [--dormant] "
        "[--set-fleet f] "
        "[--exclude pat]... "
        "[--merge | --no-copy | --to-cwd path | --cwd-map name=path...]",
        "move an agent or a whole fleet (cwd + transcript + mapping) to another host; "
        "dry-run unless --apply; refreshes the replica + TAB cache on both ends",
    ),
    Command(
        "teleport",
        "LIFECYCLE",
        "<name> <host> | <name> --back [--apply] [--force] [--desktop] [--no-cwd] "
        "[--session id [--cwd path]] [--to-cwd path] [--merge] [--big]",
        "take an agent's conversation to another of your own hosts (CCT_TELEPORT_HOSTS), copy "
        "only; --back brings it home; dry-run unless --apply; private fleets refused",
    ),
    Command(
        "rollout",
        "LIFECYCLE",
        "[--apply] [<name>...]",
        "live pty faces still on pre-deploy code; --apply reloads idle ones (engine untouched); "
        "exit 3 unless every face is proven current (stale, hung, missing, commit unknown)",
    ),
    Command(
        "pty-host",
        "LIFECYCLE",
        "--ident <id> --launch <token> -- <engine argv>",
        "run an engine under cct's PTY supervisor (default for new agents; not for direct use)",
    ),
    Command(
        "transcripts",
        "INSPECT",
        "backup [--dry-run] [--host h] | find <name|uuid> | restore <uuid> --to <path> [--dry-run] "
        "| purge --fleet <org>/<fleet> (a dry run; --apply is switched off)",
        "append-aware transcript backups and the DB pointer index (opt-in store; "
        "`restore` here is a backup restore, not `cct restore`)",
    ),
    # ── INSPECT ──
    Command(
        "who",
        "INSPECT",
        "[target] [--tag t] [--host h] [--json]",
        "list managed sessions (live/dormant, warnings)",
    ),
    Command(
        "archive",
        "LIFECYCLE",
        "<name>... [--why text] [--moved-to host] [--dry-run] | "
        "--broken|--unplaced|--older-than days [--apply]",
        "move stale mappings into the reversible archive (selectors preview by default)",
    ),
    Command(
        "unarchive",
        "LIFECYCLE",
        "<name>... [--why text]",
        "bring archived mappings back; never touches transcripts (backups: `cct "
        "transcripts restore`)",
    ),
    Command(
        "ls",
        "INSPECT",
        "[--all [--unscoped] | --archived] [--json [--groups]] [--table|--plain] | --names [--json]"
        " | [--role r] [--active] [--host h] [--org o] [--fleet f]",
        "list live + dormant + adoptable (all engines)",
    ),
    Command(
        "draft",
        "INSPECT",
        "<name> [--recover|--restore]",
        "inspect draft; --recover saves/clears, --restore retries a PTY stash",
    ),
    Command(
        "top",
        "INSPECT",
        "[--fleet f] [--tag t] [--host h] [--all] [--interval s] [--json] [--full]",
        "live resource view of managed sessions",
    ),
    Command("grid", "INSPECT", "<fleet>", "open a tmux grid of a fleet's panes"),
    Command("hosts", "INSPECT", "check", "check reachability of configured remote hosts"),
    Command(
        "init",
        "INSPECT",
        "[--human NAME] [--root DIR] [--yes]",
        "first run: check this host, write a profile",
    ),
    Command(
        "uninstall",
        "INSPECT",
        "[--apply]",
        "take cct off this account, your data kept (lists only without --apply)",
    ),
    Command(
        "doctor",
        "INSPECT",
        "[tmux-cgroup | --json]",
        "read-only host checks; tmux-cgroup: rc 1 if tmux sits in a service cgroup",
    ),
    Command(
        "selfcheck",
        "INSPECT",
        "",
        "start, message and stop a fake agent in a throwaway folder: GREEN or RED",
    ),
    Command(
        "plugin",
        "INSPECT",
        "list | info <name> [--json]",
        "what each plugin and bundle declares it needs (read-only; runs no plugin code)",
    ),
    Command(
        "plugins",
        "INSPECT",
        "[check <name> [--json]]",
        "list plugins, or check one's declared requirements",
    ),
    Command(
        "engines",
        "INSPECT",
        "[engine] [--json]",
        "is each engine installed and signed in, and why a spawn would fail (local, read-only)",
    ),
    Command(
        "worktree-clean",
        "LIFECYCLE",
        "<name> [--base <ref>] [--cwd <repo>]",
        "move a merged agent's worktree aside (refuses with uncommitted work; never deletes)",
    ),
    Command("roles", "INSPECT", "", "list the spawn role profiles (`cct <name> --role r`)"),
    Command(
        "mcp",
        "COORDINATE",
        "[install [--desktop [--merge FILE]]] [--profile core|full|voice] [--require-identity]",
        "MCP server on stdio: the fleet verbs as typed tool calls (identity = the process); "
        "voice = the human's reduced, token-gated profile; install --desktop prints the "
        "Claude Desktop entry",
    ),
    Command(
        "agent-status",
        "INSPECT",
        "<state> [reason] [--on <target>] [--name <n>]",
        "record this agent's state: working|waiting|blocked|idle|done",
    ),
    Command(
        "set-task",
        "INSPECT",
        '"<text>" [--ref t:id] [--done "<outcome>"] [--clear] [--name n]',
        "record what this agent is working on (no args: show it)",
    ),
    # ── NAME & TAG ──
    Command(
        "rename",
        "NAME & TAG",
        "<old> <new> [--dry-run]",
        "rename a session (identity-preserving)",
    ),
    Command(
        "relocate",
        "NAME & TAG",
        "<old-dir> <new-dir> [--dry-run] [--restart-live] [--recent-seconds N]",
        "repair sessions after moving a project directory",
    ),
    Command(
        "rename-fleet",
        "NAME & TAG",
        "<old-fleet> <new-fleet> [--dry-run]",
        "rename every member of a fleet",
    ),
    Command(
        "human-log",
        "COORDINATE",
        "[--since ISO] [--until ISO] [--all] [--json]",
        "when the human typed to an agent here (metadata only; bench/harness need --all)",
    ),
    Command(
        "widget",
        "COORDINATE",
        "allow <origin> <agent> [--label l] [--mic] | rm <origin> | ls [--json]",
        "which private web apps may show one agent's chat (allow is human-only)",
    ),
    Command(
        "tag", "NAME & TAG", "<name> [+tag -tag ...] [--dry-run]", "add / remove tags on a session"
    ),
    Command(
        "role",
        "NAME & TAG",
        "<name> [<role>] [--no-tell]",
        "show or change an agent's role without a restart (manager = all MCP tools + the fleet "
        "report; a change that adds rights is human-only)",
    ),
    Command(
        "engine-args",
        "NAME & TAG",
        "<name> [--set <flag>|--clear]",
        "Remote Control for an agent (--set --remote-control[=name]: the Claude app can read AND "
        "type into it); human-only, kept across resumes",
    ),
    Command(
        "set-fleet",
        "NAME & TAG",
        "<name|host:name> <fleet>",
        "relabel an agent's fleet (the fleet must belong to an org); live, dormant or "
        "remote (not `cct account set-fleet`)",
    ),
    Command(
        "branch",
        "NAME & TAG",
        '<topic> ["<question>"] [--from <p>] [--cwd d] [--allow-topdir] [--as <name>] [--no-brief] '
        "[--new] [--pty|--no-pty]",
        "fork a child conversation off a parent (inherits its account + fleet)",
    ),
    # ── CONFIG ──
    Command(
        "account",
        "CONFIG",
        "ls | add <x> [--engine e] | set-fleet <fleet> <x> | keep-history",
        "manage engine accounts (`set-fleet` here sets a FLEET's account; an agent's "
        "fleet: `cct set-fleet`)",
    ),
    Command("yolo", "CONFIG", "forever|off|status", "persist skip-permissions for all spawns"),
    Command(
        "register",
        "CONFIG",
        '"<desc>" [--project p --fleet f --org o --name s --also n --create-org '
        "--engine e -m|--model m] | --headless --name s --project p [--fleet f]",
        "register this agent (or --name <s>) in the fleet roster; --headless: a pane-less "
        "identity (kind=call) whose sends are stored in its inbox",
    ),
    Command(
        "org",
        "COORDINATE",
        "add <org> | add-fleet <org> <fleet> | move-fleet <fleet> <org> | ls|show "
        "<org> | [--queue] | ...",
        "the org registry: list / assign fleets to organizations (`cct org` lists every subverb)",
    ),
    Command(
        "run",
        "LIFECYCLE",
        "--fleet <f> --name <lane> [--project p] [--engine e] -- <cmd...>",
        "register a headless engine run under a fleet (uuid -> lane), run it; `run ls` lists",
    ),
    # ── TASKS ──
    Command(
        "task",
        "TASKS",
        'add "<title>" [--project p] | status <id> <word> | ls [--open] | show <id>',
        "the cct task store (one file per project)",
    ),
    Command(
        "pr",
        "TASKS",
        "open [<branch>] --body-file <f> | ready [<branch>] | status [<branch>]",
        "GitHub PR of this worktree's branch via gh: draft by default; never merges",
    ),
    Command(
        "project",
        "TASKS",
        "register --project <p> [--fleet f --tier t] | ls | show <p>",
        "register / list projects (cct-native, #65)",
    ),
    Command(
        "settings",
        "TASKS",
        "get <key> | set <key> <value> [--json] | ls [scope]",
        "read or set global, fleet, org or account settings",
    ),
    # ── MAINTENANCE ──
    Command(
        "heartbeat",
        "MAINTENANCE",
        '"<msg>" <interval> <duration> | --stop | --list | status [name]',
        "run / manage a session heartbeat",
    ),
    Command(
        "migrate-ids", "MAINTENANCE", "[--apply]", "create v2 identity records for legacy mappings"
    ),
    Command(
        "migrate-cwds",
        "MAINTENANCE",
        "[--apply] [--out <file>]",
        "classify stored cwds the root lock made unusable; repoint the derivable ones",
    ),
    Command(
        "repoint",
        "MAINTENANCE",
        "<name> <dir> [--apply]",
        "point ONE session's recorded cwd elsewhere (records only; moved a tree? relocate)",
    ),
    Command(
        "journal",
        "MAINTENANCE",
        "reconcile [--apply] | compact | rotate | prune [--keep N]",
        "identity-journal maintenance (FED-E)",
    ),
    Command("backup", "MAINTENANCE", "[--dest <path>]", "snapshot the cct store"),
    Command(
        "db",
        "MAINTENANCE",
        "status [--json] | pull | drain [<store>] [--guarded] | init | import <store> [--apply]"
        " | ...",
        "the central DB (#122): replica status / pull / queue drain; primary-only init + apply",
    ),
    Command(
        "verify",
        "MAINTENANCE",
        "chain [--deep]",
        "check the journal + comm-ledger history is intact (read-only)",
    ),
)


# The full synopsis of the verbs whose one-line registry row cannot hold every flag. cli.py raises
# these and `cct <verb> --help` prints them: ONE copy per verb.
USAGES: dict[str, str] = {
    "peek": "cct: usage: cct peek <name> [lines] [--full] [--json]  (--code: the same as --full)",
    "widget": (
        "cct: usage: cct widget allow <https://host[:port]> <agent> [--label l] [--mic]"
        "  (human-only)\n"
        "       cct widget rm <https://host[:port]>\n"
        "       cct widget ls [--json]\n"
        "       (one app shows one agent of this machine; never one of a private fleet)"
    ),
    "task": (
        'cct: usage: cct task add "<title>" [--project p] [--priority '
        "critical|high|medium|low|backlog]"
        ' [--assign <name>] [--role r] [--ref t:id] [--desc "<text>"] [--depends 1,2] [--json]\n'
        '       cct task status <id> <word> [--note "<text>"] [--assign <name>] [--project p]'
        " [--json]\n"
        "       cct task ls [--project p | --all] [--status s] [--assigned n] [--open] [--json]\n"
        "       cct task show <id> [--project p] [--json]\n"
        "       (every task verb takes --name <as-agent> to act as another session)"
    ),
    "pr": (
        "cct: usage: cct pr open [<branch>] --body-file <f> [--title t] [--base b] [--ready]"
        " [--task <id>]\n"
        "       cct pr ready [<branch>] [--body-file <f>]\n"
        "       cct pr status [<branch>] [--task <id>] [--json]\n"
        "       (the branch must be pushed; a repo with `make prepush` needs its last line in"
        " the body; --task shows the PR on that task's row)"
    ),
    "project": (
        "cct: usage: cct project register --project <p> [--fleet f] [--tier t] [--review-target r]"
        " [--path /abs] [--org o] [--display-name n] [--json] | ls [--json] | show <p> [--json]"
        "  (--name <as-agent> acts as another session)"
    ),
    "fleet-report": (
        'cct: usage: cct fleet-report set [--fresh] [--cooking "<text>"] '
        '[--roadmap-add "item[=state[=note]]"]... [--roadmap-done item]... '
        "[--roadmap-drop item]... "
        '[--roadmap-why "item=why"]... [--roadmap-task "item=task"]... '
        '[--roadmap-agent "item=session"]... [--roadmap-since "item=ISO"]... '
        '[--roadmap-yn "item[=off]"]... '
        '[--lane "lane:a1,a2[:doing]"]... [--lane-since "lane=ISO"]... [--lane-done lane]... '
        '[--needs-human "item[=why]"]... [--needs-blocks "item=what"]... '
        '[--needs-task "item=task"]... '
        '[--needs-agent "item=session"]... [--needs-since "item=ISO"]... '
        '[--needs-yn "item[=off]"]... '
        '[--needs-recommendation "item|#id=text"]... '
        "[--needs-done item]... [--needs-check item]... [--roadmap-check item]... "
        "[--fleet <f>] [--name <n>] [--force] [--json]\n"
        "       cct fleet-report import [<directory>|<file>] [--dry-run|--apply]\n"
        "       cct fleet-report show [--fleet <f>] [--name <n>] [--json]\n"
        "       cct fleet-report view [--fleet <f>|--pane <id>] [--watch <s>] "
        "[--pager] [--no-color]\n"
        "       cct fleet-report tmux-keys [--install [--conf <file>]]  (Alt+R "
        "overlay, Alt+Shift+R)\n"
        "  --fresh replaces the whole card with this invocation's flags (merge is the default);\n"
        "  --needs-human writes the same rows as the older flag of the human's asks;\n"
        "  --needs-check / --roadmap-check re-confirm an ask by its exact text (no '=' split);\n"
        "  every needs-human row takes a --needs-recommendation (set names each one without);\n"
        "  a needs-human row with no --needs-agent is owned by the writer; ISO = "
        "YYYY-MM-DD[THH:MM:SSZ]"
    ),
    "ask": (
        "cct: usage: cct ask ls [--all] [--json]\n"
        "       cct ask add <owner> [--src terminal|chat|call|phone] [--ref <ref>]\n"
        '       cct ask set <id> [--title "<line>"] [--done-when "<line>"] [--next <n>m|<n>h]\n'
        '       cct ask note <id> "<line>" [--next <n>m|<n>h]\n'
        "       cct ask answer|done <id>\n"
        '       cct ask drop <id> --why "<line>"\n'
        "       cct ask hand <id> <new-owner>"
    ),
    "push": "cct: usage: cct push ls | rm <id> | rotate",
    "inbox": (
        "cct: usage: cct inbox [--all] [--name <n>] [--json]\n"
        '       cct inbox post --q|--review|--hard|--fyi "<text>" [--artifact <abs-path>]... '
        "[--on human|agent|machine|other] [--name <n>] [--json]\n"
        '       cct inbox done <id> [--host <poster-host>] [--answer "<text>"] [--json]\n'
        "       cct inbox --headless <name> [--since <seq>] [--json] | done <seq>"
    ),
    "run": (
        "cct: usage: cct run --fleet <f> --name <lane> [--project p] [--engine e] -- <command...>\n"
        "       cct run ls [--fleet f] [--open] [--json]"
    ),
    "sandbox-model": (
        "usage: cct sandbox-model [show | usage | brief | template <org> |"
        ""
        " box-proxy |"
        " box-proxy-unit [show|install] | box-allow |"
        " claude-proxy|claude-key|claude-unit <org> <fleet>]"
    ),
    "refresh-env": "usage: cct refresh-env [--apply] [--max N] [--json]",
    "outbox": "usage: cct outbox [--name <target>] [--json] [--flush] [--timer on|off]",
    "handoff": (
        "cct: usage: cct handoff <file|dir> [--note <text>] [--to <org>/<fleet>] [--max-mb <n>]\n"
        "                      [--force-path]\n"
        "       cct handoff ls [--json]"
    ),
    "sweep": "usage: cct sweep [--apply] [--json]",
    "digest": "usage: cct digest [--hours N] [--post] [--quiet] [--timer on|off]",
    "errors": "usage: cct errors [-n N] [--by-signature] [--since 24h] [--component c] [--json]",
    "branch": (
        'cct: usage: cct branch <topic> "<question>" [--from <parent>] [--cwd <dir>]\n'
        "                      [--allow-topdir] [--as <final-name>] [--no-brief] [--new]\n"
        "       <topic> is NORMALIZED first (lowercased, spaces → hyphens); the branch name is\n"
        "       <parent>-branch-<topic> unless --as names it, and is capped at "
        "64 chars either way.\n"
        "       --no-brief forks an IDLE clone (no <question> needed) — WAIT for "
        "its pane to render\n"
        "       before sending to it: a first send to a still-booting session can double-deliver."
    ),
    "migrate-cwds": "cct: usage: cct migrate-cwds [--apply] [--out <file>]",
}


def all_names() -> frozenset[str]:
    """Every primary name AND alias — the full set of words that dispatch."""
    out: set[str] = set()
    for c in COMMANDS:
        out.add(c.name)
        out.update(c.aliases)
    return frozenset(out)


def known_subcommands() -> frozenset[str]:
    """Names + aliases for the typo-guard (was the hand-maintained frozenset)."""
    return all_names()


def help_for(name: str) -> str | None:
    """The one-verb help for `cct <verb> --help`, or None when the table has no such verb.

    Built from the SAME row that renders in `cct --help`, so a verb cannot carry two copies of
    its own synopsis and drift between them -- the SND-23 shape, where a usage string is a
    separate literal from the parser. Aliases resolve to their canonical row.
    """
    for c in COMMANDS:
        if name == c.name or name in c.aliases:
            args = f" {c.args}" if c.args else ""
            full = f"\n{USAGES[c.name]}" if c.name in USAGES else ""
            return f"cct {c.name}{args}\n  {c.blurb}{full}"
    return None


def render_subcommands(width: int = 46) -> str:
    """Render the grouped subcommand section of ``--help`` from the registry."""
    seen: list[str] = []
    by_group: dict[str, list[Command]] = {}
    for c in COMMANDS:
        if c.group not in by_group:
            by_group[c.group] = []
            seen.append(c.group)
        by_group[c.group].append(c)
    blocks: list[str] = []
    for group in seen:
        lines = [group]
        for c in by_group[group]:
            invoc = f"  cct {c.name} {c.args}".rstrip()
            alias_note = f"  (alias: {', '.join(c.aliases)})" if c.aliases else ""
            lines.append(f"{invoc:<{width}}{c.blurb}{alias_note}")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)
