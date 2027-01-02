"""Entry point: --help/--version interception, spawn-flag parsing, dispatch.

RES-19: --help/--version NEVER reach the resolver. RES-20: an unknown spawn
flag is a hard error.
"""

from __future__ import annotations

import contextlib
import os
import sys
import time
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from . import (
    __version__,
    codexstart,
    commands,
    deprecations,
    errlog,
    legacy,
    lifecycle,
    namehint,
    names,
    privacy,
    queuewatch,
    spawnlock,
)
from . import ttl as ttl_mod
from .config import Config
from .errors import (
    EXIT_BLOCKED,
    EXIT_FAILED,
    EXIT_OK,
    EXIT_UNCONFIRMED,
    EXIT_USAGE,
    CctError,
    failed,
    usage,
)
from .resolve import Resolution, SpawnArgs, World, default_host, resolve

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

__all__ = ["main"]

# USAGE_TEXT's subcommand section is GENERATED from the commands.COMMANDS registry
# (the single source of truth) — never hand-edit the subcommand list here; add a
# Command entry in commands.py and it appears in --help, _KNOWN_SUBCOMMANDS, and
# the typo-guard at once. A test diffs the registry against _DISPATCH.
USAGE_TEXT = f"""cct {__version__} — host coding agents in tmux. Name-first.

SPAWN / ATTACH
  cct                        project from $PWD, role=dev
  cct <role>                 project from $PWD, given role
  cct <project> <role>       explicit (cwd = ~/Agent/<project> if it exists)
  cct <name>                 smart resolve: role > live > dormant > fresh
  cct <name> --id <uuid>     force-resume a specific conversation under <name>

FLAGS (spawn)
  --engine <e>  -m/--model <model>  --project <repo>  --cwd <abs>  --fleet <f>
  --ttl <dur|none>  --test   kill+archive after <dur> (test/sandbox names default to 2h)
  -a/--account <x>  --new (alias --fresh)  --yolo  --detach (-d)  --brief "<msg>"  --tag <t>
  --force-new-identity  with --new: a second identity on an ARCHIVED name (else `cct unarchive`)
  --effort <e>      reasoning effort for the session (engine-specific values)
  --last            codex: resume its newest conversation when no id is known (can cross sessions)
  --allow-topdir    human override: allow --cwd at ~/Agent/<name> when <name> is not an org
  --bench           a benchmark job: throwaway role docs, lands in the fleet's bench sub-fleet
  --role <r>        docs a NEW agent reads first: dev (default) | master | research | empty
                    (bench/test spawns: empty); see `cct roles`. Not the roster filter or `cct up`.
  --worktree        with --new: own git worktree + branch (<repo>/../wt/<name>); copies the
                    files `.worktreeinclude` lists; --base <ref> branches from <ref>
  --mcp             give the new claude session cct's tools (see cct mcp install)
  --engine-arg <f>  human only, a NEW claude agent: --remote-control[=<name>], kept on resume
                    (see `cct engine-args`)
  --host <alias>    spawn a NEW agent on that host (default: CCT_SPAWN_HOST); --local = here
                    (with a hosts registry, an unregistered alias is refused)
  --host auto       with --new: the awake host with the most headroom (says why; wakes none)
  --pty / --no-pty  override supervision; --no-pty records a durable opt-out
  --no-accept-inbound  skip the Claude inbound settings update for this launch
  CCT_PTY_DEFAULT=on|off (default on; fresh agents and legacy revives without a pty key)

{commands.render_subcommands()}

  cct --help | --version

SEND EXIT CODES — 0 AND 5 BOTH MEAN DELIVERED
  0  delivered, turn verified against the target's own transcript — or QUEUED: the target's
     own queue provably holds it (DELIVERED-QUEUED on stderr; it runs, or is merged into the
     running turn, when the engine gets to it). DO NOT RETRY: re-sending duplicates the message.
  5  delivered, turn UNCONFIRMED — typed and Enter pressed, nothing proves it ran or queued.
     DO NOT RETRY: re-sending duplicates the message.
  2  blocked (dialog / usage-capped / rate-limited)   3  failed — nothing delivered
  4  needs login                                      6  contested — a human was typing
  8  HELD by the target's inbound gate — reached its harness, NOT Claude; a re-send is held too
  9  QUEUED on the sender — the host is unreachable; delivered later, in order, exactly once.
     DO NOT RETRY: a re-send queues a second copy.
  12 (--dedup-key) the first send with this key is still running: ask again later with the
     SAME key. A key covers target and message only: adding --high or --fast changes nothing.
  7  (verify chain only) the history was tampered with; a send never returns it
  11 (any verb) the host profile (~/.cct/config) exists but cannot be read — nothing was done
"""

_FLAGS_WITH_VALUE = {
    "--id": "id_uuid",
    "--engine": "engine",
    "-m": "model",
    "--model": "model",
    "--effort": "effort",
    "--project": "project",
    "--cwd": "cwd",
    "--fleet": "fleet",
    "-a": "account",
    "--account": "account",
    "--brief": "brief",
    "--ttl": "ttl",
    "--host": "host",
    "--role": "role",
    "--base": "base",
    "--engine-arg": "engine_arg",
}
_BOOL_FLAGS = {
    "--would-accept": "would_accept",
    "--i-quit-it": "quit_it",
    "--new": "force_new",
    "--fresh": "force_new",
    "--force-new-identity": "force_new_identity",
    "--last": "allow_last",
    "--yolo": "yolo",
    "--no-accept-inbound": "no_accept_inbound",
    "--detach": "detach",
    "-d": "detach",
    "--mcp": "mcp",
    "--test": "test",
    "--bench": "bench",
    "--allow-topdir": "allow_topdir",
    "--worktree": "worktree",
}
_PTY_FLAGS = {"--pty": True, "--no-pty": False}


def _take_pty(argv: list[str]) -> tuple[bool | None, list[str]]:
    """Separate explicit PTY flags; like other spawn flags, the last spelling wins."""
    pty = None
    rest = []
    for arg in argv:
        if arg in _PTY_FLAGS:
            pty = _PTY_FLAGS[arg]
        else:
            rest.append(arg)
    return pty, rest


# Dropped verbs -> drop date. Still RESERVED, so they refuse instead of spawning.
REMOVED: dict[str, str] = {}


def _take_flags(
    argv: list[str],
    valued: Mapping[str, str] | None = None,
    bools: Mapping[str, str] | None = None,
    multi: tuple[str, ...] = (),
) -> tuple[dict[str, Any], list[str]]:
    """Split known flags out of argv -> (opts keyed by option name, the remaining words).

    A valued flag takes the next word whatever it looks like (last one wins; keys in `multi`
    accumulate a list). With no word after it, it stays in the remainder like any unknown
    word, so each caller keeps its own rule for those: ignore, treat as positional, or refuse.
    """
    valued, bools = valued or {}, bools or {}
    opts: dict[str, Any] = {}
    rest: list[str] = []
    i = 0
    while i < len(argv):
        a = argv[i]
        if a in valued and i + 1 < len(argv):
            if valued[a] in multi:
                opts.setdefault(valued[a], []).append(argv[i + 1])
            else:
                opts[valued[a]] = argv[i + 1]
            i += 2
            continue
        if a in bools:
            opts[bools[a]] = True
        else:
            rest.append(a)
        i += 1
    return opts, rest


def _free_text(verb: str, words: list[str]) -> str:
    """Join the free-text words of `verb`; a FIRST word that looks like a flag is refused.

    `cct set-task --json` used to set the task to the text "--json". A leading `--` ends the
    flags: the text after it may start with anything. Flag-like words later in a
    sentence stay text ("fixed the --dry path").
    """
    if words[:1] == ["--"]:
        words = words[1:]
    elif words and words[0].startswith("--") and len(words[0]) > 2:
        raise usage(
            f"cct {verb}: unknown flag {words[0]!r} (put -- before text that starts with --)"
        )
    return " ".join(words)


def cmd_agent_status(cfg: Config, argv: list[str]) -> int:
    """Dispatch `cct agent-status <state> [reason] [--on human|agent|machine|other]`."""
    from cct import status

    if argv[:1] == ["import"]:
        from cct import dbstatus

        return dbstatus.import_files(cfg, argv[1:])
    opts, rest = _take_flags(argv, {"--on": "on", "--name": "name"})
    if not rest:
        raise usage(status.STATE_USAGE)
    # A valueless --on stays in the remainder (_take_flags contract). Caught HERE, or it would
    # arrive as the state or as part of the reason and refuse with the wrong message.
    if "--on" in rest:
        raise usage(f"cct agent-status: --on needs a target: {' | '.join(status.ON_TARGETS)}")
    if "--name" in rest:
        raise usage("cct agent-status: --name needs a session name")
    if rest[0].startswith("-"):
        raise usage(status.STATE_USAGE)
    return status.agent_status(
        cfg,
        World(cfg),
        rest[0],
        _free_text("agent-status", rest[1:]),
        on=opts.get("on", ""),
        name=opts.get("name") or None,
    )


def cmd_set_task(cfg: Config, argv: list[str]) -> int:
    """Dispatch `cct set-task "<text>" [--ref t:id] [--done <outcome>] [--clear] [--name <n>]`."""
    from cct import status

    opts, rest = _take_flags(
        argv,
        {"--ref": "ref", "--done": "done", "--name": "name"},
        {"--clear": "clear"},
    )
    for flag in ("--ref", "--done", "--name"):
        if flag in rest:
            raise usage(f"cct set-task: {flag} needs a value\n{status.SET_USAGE}")
    return status.set_task(
        cfg,
        World(cfg),
        _free_text("set-task", rest),
        ref=opts.get("ref", ""),
        done=opts.get("done", ""),
        clear=bool(opts.get("clear")),
        name=opts.get("name") or None,
    )


_INBOX_USAGE = commands.USAGES["inbox"]
_INBOX_KIND_FLAGS = {"--q": "q", "--review": "review", "--hard": "hard", "--fyi": "fyi"}


def cmd_ask(cfg: Config, argv: list[str]) -> int:
    """`cct ask ls|add|set|note|answer|done|drop|hand`: the ask ledger (cct/askledger.py)."""
    from cct import askledger

    return askledger.command(cfg, argv)


def cmd_push(cfg: Config, argv: list[str]) -> int:
    """`cct push ls|rm|rotate`: the dash's phone push devices (cct/pushstore.py)."""
    from cct import isolation, pushstore

    verb, rest = (argv[0], argv[1:]) if argv else ("", [])
    if verb == "ls" and not rest:
        for did, d in sorted(pushstore.devices(cfg).items()):
            when = time.strftime("%Y-%m-%d %H:%M", time.localtime(d["created"]))
            print(f"{did}  {d['state']:<8} {when}  {d['device']}")
        return EXIT_OK
    if not (verb == "rm" and len(rest) == 1) and not (verb == "rotate" and not rest):
        raise usage(commands.USAGES["push"])
    why = isolation._not_human(cfg)  # noqa: SLF001 -- drops CCT_ROUTED: silencing has no relayed use
    if why:
        raise CctError(f"cct push {verb}: refused: only the human may do this; {why}", EXIT_BLOCKED)
    if verb == "rotate":
        moved = pushstore.rotate(cfg)
        said = "key moved aside; open the dash and enable again" if moved else "no key yet"
        print(f"cct push: {said}")
        return EXIT_OK
    try:
        pushstore.remove(cfg, rest[0], "cli")
    except pushstore.RefusedError as e:
        raise CctError(f"cct push rm: {e}", EXIT_BLOCKED) from None
    print(f"cct push: removed {rest[0]}; the dash tells the other devices and that one")
    return EXIT_OK


def cmd_inbox(cfg: Config, argv: list[str]) -> int:
    """Dispatch `cct inbox [--all] [--json]` plus `inbox post` / `inbox done` (#61 typed items).

    The listing shows the TYPED items first (records under inbox-items/, the dash's one human
    channel) and then the legacy `Q:`/`REVIEW:`/`HARD:` reason segments, read-only.
    """
    import json

    from cct import headless, items, status

    who_outside = headless.refuse_unproven(cfg)
    if argv[:1] == ["--headless"]:
        return headless.inbox_command(cfg, argv[1:], who_outside)
    if argv[:1] == ["post"]:
        return _inbox_post(cfg, argv[1:])
    if argv[:1] == ["done"]:
        return _inbox_done(cfg, argv[1:])
    show_all, as_json = "--all" in argv, "--json" in argv
    opts, rest = _take_flags([a for a in argv if a not in ("--all", "--json")], {"--name": "name"})
    # CLI-HARDEN c: an unknown flag is a LOUD error, never silently ignored -- the shape
    # `ls --josn` had, and the one `--names` refusals were written for.
    bad = [a for a in rest if a.startswith("-") and a not in ("-", "--")]
    if bad:
        raise usage(f"cct inbox: unknown flag(s) {' '.join(bad)} — {_INBOX_USAGE}")
    world, name = World(cfg), opts.get("name") or None
    from cct import callview

    if name and callview.on_call(cfg):  # a private name answers like one nobody has
        callview.gate(cfg, world, "inbox", name, argv)
    who = None if show_all else status.identity(cfg, world, name, "inbox")[0]
    heard = callview.rows_to_hear(
        cfg,
        items.rows(cfg, name=who),
        lambda r: (r.get("from"), r.get("cct_uuid") or r.get("identifier")),
        lambda r: (r.get("fleet"),),
    )
    typed = [_shown_item(cfg, r) for r in heard]
    callview.say_note(cfg)
    if as_json:
        segs = status.inbox_rows(cfg, world, show_all=show_all, name=name)
        print(json.dumps({"items": typed, "segments": segs}, indent=2))
        return EXIT_OK
    return status.inbox(cfg, world, show_all=show_all, name=name, typed=typed)


def _shown_item(cfg: Config, rec: dict[str, Any]) -> dict[str, Any]:
    """A typed inbox item as any reader may see it: no text from a private agent."""
    who = (rec.get("from"), rec.get("cct_uuid") or rec.get("identifier"))
    return privacy.blank(cfg, rec, ("text", "answer", "artifacts"), who, (rec.get("fleet"),))


# --retry <host>, --replay <target> and --revive are internal
_OUTBOX_USAGE = commands.USAGES["outbox"]


def _flush_net_outbox(cfg: Config) -> None:
    """`cct outbox --flush`: deliver every host's queued messages now, in order, and say why not."""
    from cct import netoutbox, remote

    for host in netoutbox.pending_hosts(cfg):
        _done, down = remote.replay(cfg, host, sys.stdout)
        left = netoutbox.pending(cfg, host)
        if left and down:
            print(f"cct outbox: '{host}' is unreachable — {len(left)} message(s) stay queued")
        elif left:
            print(
                f"cct outbox: '{host}' is up but {len(left)} message(s) are still being refused "
                f"(last: {left[0]['last_detail'] or 'no answer'}) — they stay queued"
            )


def _outbox_act(cfg: Config, opts: dict[str, Any]) -> int | None:
    """Run `--retry <host>` (internal retrier; ends the command) or `--flush` (then list).

    The retrier is what a queued send spawns to deliver it with backoff.
    """
    from cct import remote

    if opts.get("retry"):
        remote.retry_loop(
            cfg, str(opts["retry"]), base=float(cfg.env.get("CCT_OUTBOX_RETRY_BASE", "0.3"))
        )
        return EXIT_OK
    if opts.get("replay"):
        _watch_parked(cfg, str(opts["replay"]))
        return EXIT_OK
    if opts.get("revive"):
        remote.revive_retriers(cfg)
        _parked_tick(cfg)
        return EXIT_OK
    if opts.get("timer"):
        return _outbox_timer(cfg, str(opts["timer"]))
    if opts.get("flush"):
        _flush_net_outbox(cfg)
    return None


def _watch_parked(cfg: Config, name: str) -> None:
    """`cct outbox --replay <target>` (internal): the watcher a parked send starts (see outbox)."""
    from cct import monitor, outbox

    world = World(cfg)
    outbox.watch(cfg, name, lambda: monitor.watch_pass(cfg, world, name))


def _parked_tick(cfg: Config) -> None:
    """M22 A: the minute timer also replays local parked mail and visits stuck-box flags.

    Hosts without a running `cct monitor` (host-b, user) had no periodic trigger for it, only the
    next send. Best effort: a failure here must not fail the retrier revive it rides on.
    """
    from cct import monitor

    with errlog.swallow(cfg, "cli", "parked-message tick failed"):
        monitor.parked_tick(cfg, World(cfg))


def _outbox_timer(cfg: Config, how: str) -> int:
    """`cct outbox --timer on|off`: the opt-in systemd user timer that revives orphaned rows."""
    from cct import outboxtimer

    if how not in ("on", "off"):
        raise usage(f"cct outbox: --timer takes on|off — {_OUTBOX_USAGE}")
    if how == "off":
        outboxtimer.remove(cfg)
        print("cct outbox: timer removed")
        return EXIT_OK
    if outboxtimer.install(cfg):
        print(
            f"cct outbox: wrote the units to {outboxtimer.unit_dir(cfg)} but systemctl --user "
            f"could not enable {outboxtimer.TIMER} (is a user systemd running?)",
            file=sys.stderr,
        )
        return EXIT_FAILED
    print(f"cct outbox: timer on — {outboxtimer.TIMER} revives the outbox every minute")
    if outboxtimer.linger(cfg) is False:
        print(
            "cct outbox: warning — user lingering is off, so the timer stops when you log out "
            "and does not start at boot until you log in. To keep it running, run:\n"
            f"  loginctl enable-linger {outboxtimer.user(cfg)}\n"
            "(not changed by cct)",
            file=sys.stderr,
        )
    return EXIT_OK


def _journal_targets(cfg: Config, opts: dict[str, Any]) -> list[str]:
    """The #99 journal files to list: one named target, or every `<name>.jsonl`."""
    if opts.get("name"):
        return [names.validate_name(names.slug(str(opts["name"])), what="outbox target")]
    try:
        return sorted(
            f[: -len(".jsonl")] for f in os.listdir(cfg.outbox_dir) if f.endswith(".jsonl")
        )
    except OSError:
        return []


def _net_queue_rows(cfg: Config) -> list[dict[str, Any]]:
    """The sender-side network queue (cct-15/19) as `cct outbox` rows, oldest first, with age.

    `state` is `queued` (waiting) or `failed` (given up, sender notified; kept FAIL_KEEP days).
    """
    import time

    from cct import netoutbox

    now = time.time()
    out = [
        {
            "id": r["id"],
            "to": r["name"],
            "host": h,
            "from": r.get("origin") or "",
            "state": state,
            "ts": r.get("ts"),
            "age_s": int(now - float(r.get("ts") or now)),
            "last": r.get("reason") if state == "failed" else r.get("last_detail"),
            "text": str(r.get("msg") or "").replace("\n", " "),
        }
        for h in netoutbox.hosts(cfg)
        for state, rows in (
            ("queued", netoutbox.pending(cfg, h)),
            ("failed", netoutbox.failed(cfg, h)),
        )
        for r in rows
    ]
    return sorted(out, key=lambda r: float(r["ts"] or 0))


def _net_warn(cfg: Config, queued: list[dict[str, Any]]) -> str:
    """The aging warning: queued messages older than CCT_OUTBOX_WARN_MIN minutes (default 10)."""
    try:
        limit = float(cfg.env.get("CCT_OUTBOX_WARN_MIN", "10")) * 60
    except ValueError:
        limit = 600.0
    old = [q for q in queued if q["state"] == "queued" and q["age_s"] >= limit]
    if not old:
        return ""
    return (
        f"WARNING: {len(old)} queued cross-host message(s) older than {int(limit // 60)} min "
        f"(oldest {old[0]['age_s'] // 60} min, to {old[0]['to']} on {old[0]['host']}) — the host "
        f"is unreachable or refusing them; run `cct outbox --flush`, check the link, or re-send "
        f"once you know"
    )


_DIGEST_USAGE = commands.USAGES["digest"]


def cmd_errors(cfg: Config, argv: list[str]) -> int:
    """`cct errors`: read this host's structured error log (<cct_dir>/errors.jsonl)."""
    import json

    from cct import ttl

    use = commands.USAGES["errors"]
    opts, rest = _take_flags(
        argv,
        {"-n": "n", "--since": "since", "--component": "component"},
        {"--by-signature": "grouped", "--json": "json"},
    )
    if len(rest) == 1 and rest[0].isdigit() and "n" not in opts:
        opts["n"], rest = rest[0], []
    if rest or not str(opts.get("n", "20")).isdigit() or int(opts.get("n", 20)) < 1:
        raise usage(f"cct errors: {use}")
    since = time.time() - ttl.parse_duration(opts["since"]) if opts.get("since") else 0.0
    limit = int(opts.get("n", 20))
    rows = errlog.read(
        cfg.cct_dir,
        since=since,
        component=str(opts.get("component") or ""),
        limit=0 if opts.get("grouped") else limit,  # the counts need every row
    )
    if opts.get("json"):
        shown = errlog.by_signature(rows)[:limit] if opts.get("grouped") else rows[-limit:]
        print(json.dumps(shown, indent=1))
    else:
        print(errlog.render(rows, limit=limit, grouped=bool(opts.get("grouped"))))
    return EXIT_OK


def cmd_digest(cfg: Config, argv: list[str]) -> int:
    """`cct digest` (cct-11): write today's one-page state-of-the-world to <cct_dir>/digests."""
    from cct import digest

    opts, rest = _take_flags(
        argv,
        {"--hours": "hours", "--timer": "timer"},
        {"--post": "post", "--quiet": "quiet"},
    )
    if rest:
        raise usage(f"cct digest: unexpected {' '.join(rest)} — {_DIGEST_USAGE}")
    if opts.get("timer"):
        how = str(opts["timer"])
        if how not in ("on", "off"):
            raise usage(f"cct digest: --timer takes on|off — {_DIGEST_USAGE}")
        if how == "off":
            digest.remove(cfg)
            print("cct digest: timer removed")
            return EXIT_OK
        if digest.install(cfg):
            print(
                f"cct digest: wrote the units to {outboxtimer_dir(cfg)} but systemctl --user "
                f"could not enable {digest.TIMER} (is a user systemd running?)",
                file=sys.stderr,
            )
            return EXIT_FAILED
        print(f"cct digest: timer on — {digest.TIMER} writes the digest daily at 13:30 Berlin")
        return EXIT_OK
    hours = str(opts.get("hours") or "24")
    if not hours.isascii() or not hours.isdigit() or not 1 <= int(hours) <= 720:
        raise usage(f"cct digest: --hours takes 1..720 — {_DIGEST_USAGE}")
    now = time.time()
    text, _counts = digest.build(cfg, now, int(hours))
    path = digest.write(cfg, now, text)
    if opts.get("post"):
        digest.post(cfg, World(cfg), path)
    if not opts.get("quiet"):
        print(text, end="")
        print(f"cct digest: wrote {path}", file=sys.stderr)
    return EXIT_OK


def outboxtimer_dir(cfg: Config) -> str:
    """The systemd user unit dir (shared by the outbox and digest timers)."""
    from cct import outboxtimer

    return outboxtimer.unit_dir(cfg)


def cmd_outbox(cfg: Config, argv: list[str]) -> int:
    """`cct outbox [--name <target>] [--json]` -- the in-flight send journal (#99), read-only.

    Lists every send that has been journaled and not yet closed: IN FLIGHT when its sender is
    still running, STRANDED when the sender died without a verdict (replayed on the target's
    next idle by any send to it, its revive, or the monitor sweep). Nothing here types.
    """
    import json

    from cct import outbox

    opts, rest = _take_flags(
        argv,
        {"--name": "name", "--retry": "retry", "--timer": "timer", "--replay": "replay"},
        {"--json": "json", "--flush": "flush", "--revive": "revive"},
    )
    bad = [a for a in rest if a.startswith("-")]
    if bad or [a for a in rest if not a.startswith("-")]:
        raise usage(f"cct outbox: unexpected {' '.join(rest)} — {_OUTBOX_USAGE}")
    act = _outbox_act(cfg, opts)
    if act is not None:
        return act
    rows = []
    for t in _journal_targets(cfg, opts):
        for r in outbox.inflight(cfg, t):
            alive = outbox.writer_alive(r.get("pid"), r.get("pid_start") or "")
            parked = bool(r.get("parked"))
            out = {
                "id": r["id"],
                "to": t,
                "from": r.get("from"),
                "state": r.get("state"),
                "stranded": not alive and not parked,
                "parked": parked,
                "ts": r.get("ts"),
                "pid": r.get("pid"),
                "text": r.get("text"),
            }
            # `party` (who really sent it) hides the text; it is not shown
            who = (out["from"], out["to"], r.get("party"))
            rows.append(privacy.blank(cfg, out, ("text",), who))
    queued = [
        privacy.blank(cfg, r, ("text", "last"), (r.get("from"), r.get("to")))
        for r in _net_queue_rows(cfg)
    ]
    warn = _net_warn(cfg, queued)
    if opts.get("json"):
        print(json.dumps({"rows": rows, "queued": queued, "warning": warn}, indent=2))
        return EXIT_OK
    if warn:
        print(warn)
    for q in queued:
        label = "QUEUED" if q["state"] == "queued" else "FAILED"
        print(
            f"{q['to']:<24} {label:<7} age {q['age_s']}s  from {q['from']}  "
            f"{q['text'][:50]}" + (f"  [{q['last']}]" if q["last"] else "")
        )
    if not rows:
        if not queued:
            print("cct outbox: nothing in flight")
        return EXIT_OK
    for r in rows:
        # A parked row was answered rc 5 QUEUED on purpose: say QUEUED, the word the sender saw.
        flag = "STRANDED" if r["stranded"] else "QUEUED" if r["parked"] else "in-flight"
        text = str(r["text"] or "").replace("\n", " ")
        print(f"{r['to']:<24} {r['state']:<8} {flag:<9} from {r['from']}  {r['ts']}  {text[:60]}")
    return EXIT_OK


_HANDOFF_USAGE = commands.USAGES["handoff"]


def cmd_handoff(cfg: Config, argv: list[str]) -> int:
    """Dispatch `cct handoff <file|dir> [flags]` / `cct handoff ls [--json]` (HOF drop box)."""
    from cct import handoff

    opts, rest = _take_flags(
        argv,
        {"--note": "note", "--to": "to", "--max-mb": "max_mb"},
        {"--force-path": "force_path", "--json": "json"},
    )
    if rest and rest[0] == "ls":
        bad = [a for a in rest[1:] if a.startswith("-")]
        if bad or len(rest) > 1:
            raise usage(f"cct handoff: unexpected {' '.join(rest[1:])} — {_HANDOFF_USAGE}")
        return handoff.ls(cfg, json_out=bool(opts.get("json")))
    if len(rest) != 1:
        raise usage(_HANDOFF_USAGE)
    return handoff.run(
        cfg,
        World(cfg),
        rest[0],
        note=str(opts.get("note") or ""),
        to=str(opts.get("to") or ""),
        force_path=bool(opts.get("force_path")),
        max_mb=str(opts.get("max_mb") or ""),
    )


def _inbox_post(cfg: Config, argv: list[str]) -> int:
    """`cct inbox post --q|--review|--hard|--fyi "<text>" [--artifact p]... [--on t] [--json]`."""
    import json

    from cct import display, items, messaging

    opts, rest = _take_flags(
        argv,
        {"--on": "on", "--name": "name", "--artifact": "artifact"},
        {"--json": "json", **_INBOX_KIND_FLAGS},
        multi=("artifact",),
    )
    chosen = [k for k in _INBOX_KIND_FLAGS.values() if opts.get(k)]
    if len(chosen) != 1:
        raise usage(f"cct inbox post: exactly one of --q --review --hard --fyi — {_INBOX_USAGE}")
    bad = [a for a in rest if a.startswith("--")]  # a valueless --on/--artifact/--name lands here
    if bad:
        raise usage(f"cct inbox post: {bad[0]} needs a value — {_INBOX_USAGE}")
    world, voice = World(cfg), None
    if not opts.get("name") and display.voice_via_ok(cfg):
        # the human's voice front end has no session to be; an agent's ancestry still wins
        who = messaging.resolved_sender(cfg, world)
        voice = who if display.is_voice_label(cfg, who) else None
    rec = items.post(
        cfg,
        world,
        chosen[0],
        " ".join(rest),
        artifacts=opts.get("artifact") or [],
        on=opts.get("on", "human"),
        name=opts.get("name") or None,
        sender=voice,
    )
    if opts.get("json"):
        print(json.dumps(rec, indent=2))
    else:
        print(
            f"cct inbox: posted {rec['id']} from '{rec['from']}' (on {rec['on']})", file=sys.stderr
        )
        print(rec["id"])
    return EXIT_OK


def _inbox_done(cfg: Config, argv: list[str]) -> int:
    """`cct inbox done <id> [--answer "<text>"] [--json]` -- close one typed item.

    Its poster or the human only (`items.closer`). The dash proves its request with the one-time
    token of `--dash-proof` (stdin, never argv).
    """
    import json

    from cct import items, modelswitch

    dash_proof, argv = modelswitch.take_dash_proof(argv)
    opts, rest = _take_flags(argv, {"--answer": "answer", "--host": "host"}, {"--json": "json"})
    if len(rest) != 1 or rest[0].startswith("-"):
        raise usage(f"cct inbox done: one item id — {_INBOX_USAGE}")
    items.check_id(rest[0])
    world, relayed = World(cfg), cfg.env.get("CCT_INBOX_NO_FORWARD") == "1"
    local_labels = items.local_host_labels(cfg)
    if opts.get("host"):
        # #80: the item lives in the POSTER's store, so this host has no copy to load. The
        # caller names the host (the dash shows it as host:name) and the close goes there.
        rec: dict[str, Any] = {}
        host: Any = opts["host"]
        hostname: Any = None
        local_item = host in local_labels
    else:
        rec = items.load(cfg, rest[0])
        host = rec.get("host")
        hostname = rec.get("hostname")
        local_item = (isinstance(host, str) and host in local_labels) or (
            isinstance(hostname, str) and hostname in local_labels
        )
    if not relayed and not local_item and isinstance(host, str) and host:
        from cct import remote

        if host not in remote.list_hosts(cfg):
            raise CctError(
                f"cct inbox done: poster host '{host}' is not configured in "
                f"{remote.hosts_file(cfg)}; item remains open",
                EXIT_BLOCKED,
            )
        # the poster lives there, so from here only the human may close it
        items.closer(cfg, world, {}, dash_proof=dash_proof)
        remote_args = ["inbox", "done", rest[0]]
        if opts.get("answer"):
            remote_args += ["--answer", opts["answer"]]
        if opts.get("json"):
            remote_args.append("--json")
        return remote.simple(cfg, host, remote_args, env={"CCT_INBOX_NO_FORWARD": "1"})
    by = items.closer(cfg, world, items.load(cfg, rest[0]), dash_proof=dash_proof, relayed=relayed)
    rec = items.done(cfg, rest[0], answer=opts.get("answer", ""), by=by)
    if opts.get("json"):
        print(json.dumps(_shown_item(cfg, rec), indent=2))
    else:
        print(f"cct inbox: {rec['id']} is {rec['status']}", file=sys.stderr)
    return EXIT_OK


_RUN_USAGE = commands.USAGES["run"]


def cmd_run(cfg: Config, argv: list[str]) -> int:
    """Dispatch `cct run` (#55): register a headless engine run under a fleet, then run it."""
    import json

    from cct import runs

    if argv[:1] == ["ls"]:
        opts, rest = _take_flags(
            argv[1:], {"--fleet": "fleet"}, {"--open": "open", "--json": "json"}
        )
        if rest:
            raise usage(_RUN_USAGE)
        found = runs.rows(cfg, fleet=opts.get("fleet", ""), open_only=bool(opts.get("open")))
        print(
            json.dumps(found, indent=2)
            if opts.get("json")
            else (runs.render(found) or "cct run: none")
        )
        return EXIT_OK
    if "--" not in argv:
        raise usage(_RUN_USAGE)
    i = argv.index("--")
    opts, rest = _take_flags(
        argv[:i],
        {"--fleet": "fleet", "--name": "name", "--project": "project", "--engine": "engine"},
    )
    if rest or not opts.get("fleet") or not opts.get("name"):
        raise usage(_RUN_USAGE)
    return runs.run(
        cfg,
        World(cfg),
        name=opts["name"],
        fleet=opts["fleet"],
        argv=argv[i + 1 :],
        project=opts.get("project", ""),
        engine=opts.get("engine", ""),
    )


_TASK_USAGE = commands.USAGES["task"]
_PROJECT_USAGE = commands.USAGES["project"]


def _task_add(cfg: Config, opts: dict[str, Any], rest: list[str]) -> dict[str, Any]:
    from cct import tasks

    # ASCII digits only (COR): '²'.isdigit() is true and int('²') raises ValueError
    deps = [
        int(x)
        for x in (p.strip() for p in str(opts.get("depends") or "").split(","))
        if x.isascii() and x.isdigit()
    ]
    return tasks.add(
        cfg,
        World(cfg),
        " ".join(rest),
        project=opts.get("project", ""),
        priority=opts.get("priority", "medium"),
        assigned_to=opts.get("assign", ""),
        role_for=opts.get("role", ""),
        ref=opts.get("ref", ""),
        description=opts.get("desc", ""),
        depends_on=deps,
        name=opts.get("name") or None,
    )


def _task_ls(cfg: Config, opts: dict[str, Any]) -> list[dict[str, Any]]:
    from cct import tasks

    project = (
        ""
        if opts.get("all")
        else tasks.scope(cfg, World(cfg), opts.get("name") or None, opts.get("project", ""))
    )
    return tasks.rows(
        cfg,
        project=project,
        status=opts.get("status", ""),
        assigned_to=opts.get("assigned", ""),
        open_only=bool(opts.get("open")),
    )


def _task_names_on_call(cfg: Config, verb: str, opts: dict[str, Any]) -> dict[str, Any]:
    """`task`'s name flags on a call: a private name answers like one that nobody has.

    `add` and `status` write under `--name`, and resolve a project by it: refused instead.
    """
    from cct import callview

    for key in ("name", "assigned"):
        if opts.get(key) and callview.hidden_name(cfg, opts[key]):
            if key == "name" and verb in ("add", "status"):
                raise failed(f"cct task: {callview.UNKNOWN}")
            opts = opts if verb in ("add", "status") else {**opts, key: "no-such-agent"}
    return opts


def _task_known_to_call(
    cfg: Config, world: World, raw_id: str, opts: dict[str, Any]
) -> dict[str, Any]:
    """The task a call asks for; one it may not know of answers like a number nobody has."""
    from cct import callview, prverb, tasks

    rec = tasks.show(
        cfg, world, raw_id, project=opts.get("project", ""), name=opts.get("name") or None
    )
    out = callview.task(cfg, tasks.shown(cfg, prverb.annotate(cfg, [rec])[0]))
    if out is None:
        raise usage(f"cct task: no task {rec['id']}")
    return out


def _task_on_call(
    cfg: Config, world: World, verb: str, rest: list[str], opts: dict[str, Any]
) -> int:
    """`cct task ls|show` on a call (callview.task)."""
    import json

    from cct import callview, prverb, tasks

    as_json = bool(opts.get("json"))
    if verb == "ls" and not rest:
        rows = prverb.annotate(cfg, _task_ls(cfg, opts))
        found = [r for t in rows if (r := callview.task(cfg, tasks.shown(cfg, t)))]
        print(json.dumps(found, indent=2) if as_json else (tasks.render(found) or "cct task: none"))
        print(callview.TASK_NOTE, file=sys.stderr)
        return EXIT_OK
    if verb == "show" and len(rest) == 1:
        out = _task_known_to_call(cfg, world, rest[0], opts)
        print(json.dumps(out, indent=2) if as_json else tasks.render([out]))
        return EXIT_OK
    raise usage(_TASK_USAGE)


def cmd_task(cfg: Config, argv: list[str]) -> int:
    """Dispatch `cct task add|status|ls|show` (#65, the cct-native store)."""
    import json

    from cct import callview, prverb, tasks

    opts, rest = _take_flags(
        argv,
        {
            "--project": "project", "--priority": "priority", "--assign": "assign",
            "--role": "role", "--ref": "ref", "--desc": "desc", "--depends": "depends",
            "--note": "note", "--status": "status", "--assigned": "assigned", "--name": "name",
        },
        {"--json": "json", "--all": "all", "--open": "open"},
    )  # fmt: skip
    if [a for a in rest if a.startswith("--")] or not rest:
        raise usage(_TASK_USAGE)
    verb, rest = rest[0], rest[1:]
    if callview.on_call(cfg):
        opts = _task_names_on_call(cfg, verb, opts)
    world, as_json = World(cfg), bool(opts.get("json"))
    if verb == "add" and rest:
        rec: Any = _task_add(cfg, opts, rest)
        print(json.dumps(tasks.shown(cfg, rec), indent=2) if as_json else rec["id"])
        return EXIT_OK
    if callview.on_call(cfg):
        if verb == "status" and len(rest) == 2:  # one it may not know of has no number
            _task_known_to_call(cfg, world, rest[0], opts)
        else:
            return _task_on_call(cfg, world, verb, rest, opts)
    if verb == "status" and len(rest) == 2:
        rec = tasks.set_status(
            cfg, world, rest[0], rest[1], note=opts.get("note", ""),
            project=opts.get("project", ""), assigned_to=opts.get("assign"),
            name=opts.get("name") or None,
        )  # fmt: skip
        line = f"cct task: {rec['id']} -> {rec['status']}"
        print(json.dumps(tasks.shown(cfg, rec), indent=2) if as_json else line)
        return EXIT_OK
    if verb == "ls" and not rest:
        found = [tasks.shown(cfg, t) for t in prverb.annotate(cfg, _task_ls(cfg, opts))]
        print(json.dumps(found, indent=2) if as_json else (tasks.render(found) or "cct task: none"))
        return EXIT_OK
    if verb == "show" and len(rest) == 1:
        rec = tasks.show(
            cfg, world, rest[0], project=opts.get("project", ""), name=opts.get("name") or None
        )
        rec = tasks.shown(cfg, prverb.annotate(cfg, [rec])[0])
        print(json.dumps(rec, indent=2) if as_json else tasks.render([rec]))
        return EXIT_OK
    raise usage(_TASK_USAGE)


def cmd_pr(cfg: Config, argv: list[str]) -> int:
    """Dispatch `cct pr open|ready|status [<branch>]` (gh for this worktree's branch)."""
    import json

    from cct import prverb

    opts, rest = _take_flags(
        argv,
        {"--body-file": "body", "--title": "title", "--base": "base", "--task": "task"},
        {"--ready": "ready", "--json": "json"},
    )
    if not 1 <= len(rest) <= 2 or any(a.startswith("-") for a in rest):
        raise usage(commands.USAGES["pr"])
    verb, branch = rest[0], rest[1] if len(rest) == 2 else ""
    task, body = opts.get("task", ""), opts.get("body", "")
    if verb == "open" and body:
        url = prverb.open_pr(
            cfg,
            branch,
            body_file=body,
            title=opts.get("title", ""),
            base=opts.get("base", ""),
            draft=not opts.get("ready"),
            task=task,
        )
        print(url)
        return EXIT_OK
    if verb == "ready":
        print(f"cct pr: {prverb.ready(cfg, branch, body_file=body)} marked ready")
        return EXIT_OK
    if verb == "status":
        row = prverb.status(cfg, branch, task=task)
        line = f"#{row['number']} {row['state']}  {row['url']}  {row['title']}"
        print(json.dumps(row) if opts.get("json") else line)
        return EXIT_OK
    raise usage(commands.USAGES["pr"])


def _shown_project(cfg: Config, rec: dict[str, Any]) -> dict[str, Any]:
    """A project row as any reader may see it: no display name a private agent wrote."""
    return privacy.blank(
        cfg, rec, ("display_name",), (rec.get("registered_by"),), (rec.get("fleet"),)
    )


def _project_on_call(cfg: Config, rest: list[str], *, as_json: bool) -> int:
    """`cct project ls|show` on a call (callview.project); registering is refused."""
    import json

    from cct import callview, tasks

    if rest == ["ls"]:
        rows = [_shown_project(cfg, p) for p in tasks.project_ls(cfg) if callview.project(cfg, p)]
        lines = [f"  {p['name']:<28} {p.get('fleet') or '-':<20} {p.get('tier')}" for p in rows]
        print(json.dumps(rows, indent=2) if as_json else ("\n".join(lines) or "cct project: none"))
        return EXIT_OK
    if rest[:1] == ["show"] and len(rest) == 2:
        rec = tasks.project_show(cfg, rest[1])
        if not callview.project(cfg, rec):
            raise usage(  # the words of tasks.project_show for a name nobody has
                f"cct project: no project {rest[1]!r} — cct project register --project {rest[1]}"
            )
        print(json.dumps(_shown_project(cfg, rec), indent=2))
        return EXIT_OK
    raise usage("cct project: only ls and show run on a call")  # register would tell and change


def cmd_project(cfg: Config, argv: list[str]) -> int:
    """Dispatch `cct project register|ls|show` (#65)."""
    import json

    from cct import callview, tasks

    opts, rest = _take_flags(
        argv,
        {
            "--project": "project", "--fleet": "fleet", "--tier": "tier",
            "--review-target": "review", "--path": "path", "--org": "org",
            "--display-name": "display", "--name": "name",
        },
        {"--json": "json"},
    )  # fmt: skip
    as_json = bool(opts.get("json"))
    if callview.on_call(cfg):
        return _project_on_call(cfg, rest, as_json=as_json)
    if rest[:1] == ["register"] and len(rest) == 1 and opts.get("project"):
        rec = tasks.project_register(
            cfg, World(cfg), opts["project"], fleet=opts.get("fleet", ""),
            tier=opts.get("tier", ""), review_target=opts.get("review", ""),
            path=opts.get("path", ""), org=opts.get("org", ""),
            display_name=opts.get("display", ""), name=opts.get("name") or None,
        )  # fmt: skip
        print(json.dumps(rec, indent=2) if as_json else f"cct project: registered {rec['name']}")
        return EXIT_OK
    if rest == ["ls"]:
        found = [_shown_project(cfg, p) for p in tasks.project_ls(cfg)]
        lines = [f"  {p['name']:<28} {p.get('fleet') or '-':<20} {p.get('tier')}" for p in found]
        print(json.dumps(found, indent=2) if as_json else ("\n".join(lines) or "cct project: none"))
        return EXIT_OK
    if rest[:1] == ["show"] and len(rest) == 2:
        rec = _shown_project(cfg, tasks.project_show(cfg, rest[1]))
        print(json.dumps(rec, indent=2))
        return EXIT_OK
    raise usage(_PROJECT_USAGE)


def cmd_settings(cfg: Config, argv: list[str]) -> int:
    from . import settings

    return settings.command(cfg, argv)


_FLEET_REPORT_USAGE = commands.USAGES["fleet-report"]


def _split_lane(spec: str) -> tuple[str, list[str], str]:
    lane, _, tail = spec.partition(":")
    agents, _, doing = tail.partition(":")
    if not lane:
        raise usage(f"cct fleet-report: --lane needs lane:agent[,agent][:doing] (got {spec!r})")
    return lane, [a for a in agents.split(",") if a], doing


def _split_roadmap(spec: str) -> tuple[str, str, str]:
    item, _, tail = spec.partition("=")
    state, _, note = tail.partition("=")
    if not item:
        raise usage(f"cct fleet-report: --roadmap-add needs item[=state[=note]] (got {spec!r})")
    return item, state, note


_EXTRA_FLAG = {
    "rm_why": "roadmap-why",
    "rm_task": "roadmap-task",
    "rm_agent": "roadmap-agent",
    "rm_since": "roadmap-since",
    "ln_since": "lane-since",
    "nk_blocks": "needs-blocks",
    "nk_task": "needs-task",
    "nk_agent": "needs-agent",
    "nk_since": "needs-since",
    "nk_rec": "needs-recommendation",
}


def _extras(opts: dict[str, Any], *pairs: tuple[str, str]) -> list[tuple[str, str, str | None]]:
    """`--<flag> key=value` specs as (key, field, value); an empty value means 'leave it'."""
    from cct import fleetreport

    out: list[tuple[str, str, str | None]] = []
    for opt, field in pairs:
        flag = f"--{_EXTRA_FLAG[opt]}"
        for spec in opts.get(opt) or []:
            item, eq, value = spec.partition("=")
            if not item or not eq:
                raise usage(f"cct fleet-report: {flag} needs item=text (got {spec!r})")
            if field == "since" and value:  # a stamp the dash cannot age is refused here
                value = fleetreport.check_since(value, flag)
            out.append((item, field, value or None))
    return out


def _yn(opts: dict[str, Any], opt: str, flag: str) -> list[tuple[str, str, str | None]]:
    """`--<flag> item` sets answer_type=yn (YES/NO buttons on the dash); `item=off` clears it."""
    out: list[tuple[str, str, str | None]] = []
    for spec in opts.get(opt) or []:
        item, _, value = spec.partition("=")
        if not item or value not in ("", "off"):
            raise usage(f"cct fleet-report: {flag} needs item or item=off (got {spec!r})")
        out.append((item, "answer_type", "" if value else "yn"))
    return out


def _report_warnings(path: str, warnings: list[str]) -> None:
    """A legacy card's repairs, one stderr line each, naming the file (never deleted)."""
    for w in warnings:
        print(f"cct fleet-report: warning: {path}: {w}", file=sys.stderr)
    if warnings:
        print(
            "cct fleet-report: the card was read tolerantly; rewrite it through "
            "`cct fleet-report set --fresh ...` (the file is never deleted)",
            file=sys.stderr,
        )


def cmd_fleet_report(cfg: Config, argv: list[str]) -> int:
    """Dispatch `cct fleet-report set|show` (#60): the manager's board card, through a verb."""
    import json

    from cct import fleetreport, status

    if argv[:1] == ["import"]:
        from . import dbreports

        return dbreports.import_files(cfg, argv[1:])
    if argv[:1] in (["view"], ["split"], ["tmux-keys"]):
        from . import fleetview

        return fleetview.command(cfg, World(cfg).tmux, argv)
    if argv[:1] not in (["set"], ["show"]):
        raise usage(_FLEET_REPORT_USAGE)
    opts, rest = _take_flags(
        argv[1:],
        {
            "--cooking": "cooking",
            "--roadmap-add": "roadmap",
            "--roadmap-done": "roadmap_done",
            "--roadmap-drop": "roadmap_drop",
            "--lane": "lanes",
            "--lane-done": "lane_done",
            "--needs-human": "needs",
            **dict.fromkeys(legacy.renamed("flags"), "needs"),  # the old names
            "--needs-done": "needs_done",
            "--needs-check": "needs_check",
            "--roadmap-check": "roadmap_check",
            "--roadmap-why": "rm_why",
            "--roadmap-task": "rm_task",
            "--roadmap-agent": "rm_agent",
            "--roadmap-since": "rm_since",
            "--roadmap-yn": "rm_yn",
            "--lane-since": "ln_since",
            "--needs-blocks": "nk_blocks",
            "--needs-task": "nk_task",
            "--needs-agent": "nk_agent",
            "--needs-since": "nk_since",
            "--needs-yn": "nk_yn",
            "--needs-recommendation": "nk_rec",
            "--fleet": "fleet",
            "--name": "name",
        },
        {"--force": "force", "--json": "json", "--fresh": "fresh"},
        multi=(
            "roadmap",
            "roadmap_done",
            "roadmap_drop",
            "lanes",
            "lane_done",
            "needs",
            "needs_done",
            "needs_check",
            "roadmap_check",
            "rm_why",
            "rm_task",
            "rm_agent",
            "rm_since",
            "rm_yn",
            "ln_since",
            "nk_blocks",
            "nk_task",
            "nk_agent",
            "nk_since",
            "nk_yn",
            "nk_rec",
        ),
    )
    if rest:
        raise usage(f"cct fleet-report: unexpected {' '.join(rest)!r} — {_FLEET_REPORT_USAGE}")
    world, name = World(cfg), opts.get("name") or None
    if argv[0] == "show":
        fleet = opts.get("fleet") or status.self_fleet(cfg, world, name)
        from cct import callview

        # a private fleet's card is agent-written text; a call may not even hear it is private
        hushed = privacy.is_private_fleet(cfg, fleet)
        if hushed and not callview.on_call(cfg):
            raise CctError(f"cct fleet-report: fleet {fleet}: {privacy.STUB}", privacy.EXIT_PRIVATE)
        rep, warnings = (None, []) if hushed else fleetreport.show(cfg, fleet)
        if rep is None:
            print(f"cct fleet-report: no report for fleet '{fleet}'", file=sys.stderr)
            return EXIT_FAILED
        _report_warnings(fleetreport.report_path(cfg, fleet), warnings)
        rep = callview.card(cfg, rep)
        print(json.dumps(rep, indent=2) if opts.get("json") else fleetreport.render(rep))
        return EXIT_OK
    rm_pairs = (
        ("rm_why", "why"),
        ("rm_task", "task"),
        ("rm_agent", "agent"),
        ("rm_since", "since"),
    )
    nk_pairs = (
        ("nk_blocks", "blocks"),
        ("nk_task", "task"),
        ("nk_agent", "agent"),
        ("nk_rec", "recommendation"),
    )
    path, rep, warnings = fleetreport.set_report(
        cfg,
        world,
        cooking=opts.get("cooking"),
        roadmap=[_split_roadmap(s) for s in opts.get("roadmap") or []],
        roadmap_done=opts.get("roadmap_done"),
        roadmap_drop=opts.get("roadmap_drop"),
        roadmap_extra=_extras(opts, *rm_pairs) + _yn(opts, "rm_yn", "--roadmap-yn"),
        lanes=[_split_lane(s) for s in opts.get("lanes") or []],
        lane_done=opts.get("lane_done"),
        lane_extra=_extras(opts, ("ln_since", "since")),
        needs=[(s.partition("=")[0], s.partition("=")[2]) for s in opts.get("needs") or []],
        needs_done=opts.get("needs_done"),
        needs_check=opts.get("needs_check"),
        roadmap_check=opts.get("roadmap_check"),
        needs_extra=_extras(opts, *nk_pairs, ("nk_since", "since"))
        + _yn(opts, "nk_yn", "--needs-yn"),
        fleet=opts.get("fleet"),
        name=name,
        force=bool(opts.get("force")),
        fresh=bool(opts.get("fresh")),
    )
    _report_warnings(path, warnings)
    for hint in fleetreport.missing_recommendations(rep):
        print(f"cct fleet-report: {hint}", file=sys.stderr)
    from . import fleetview

    fleetview.spawn_warm(cfg, str(rep.get("fleet") or ""))  # an open Alt+R picks the change up
    if opts.get("json"):
        print(json.dumps({"path": path, "report": rep}, indent=2))
    else:
        from . import db

        if db.enabled(cfg, "fleet_reports"):
            print(
                f"cct fleet-report: applied to primary; this host's mirror {path} (other hosts' "
                "mirrors refresh on their next `cct db pull`; the dash and its nudges read the "
                "central DB, not the mirror)",
                file=sys.stderr,
            )
        else:
            print(f"cct fleet-report: wrote {path}", file=sys.stderr)
    return EXIT_OK


def remote_sep(target: str) -> bool:
    """AT-SEP gate: does this positional carry a host separator (':' or '@')?

    Thin re-export so the four target-taking verbs share ONE definition of
    "looks remote" — the pre-AT-SEP code repeated `":" in x` at each site, and
    a fifth verb added later would have repeated it again with only ':'.
    """
    from cct import remote

    return remote.has_host_sep(target)


# CLU U1: fields that STATE an intent to create or to shape a new session. Any one of them
# makes `cct <name>` a spawn request rather than "take me to <name>", so cross-host routing
# must not fire. Listed positively (not `not sa.engine and not sa.model and ...`) so a field
# added to SpawnArgs later shows up here as a MISSING name rather than as silent routing.
_SPAWN_SHAPING = (
    "id_uuid",
    "engine",
    "model",
    "effort",
    "project",
    "cwd",
    "worktree",  # --worktree states a new agent in its own worktree
    "base",  # --base is that worktree's start ref
    "role",  # --role states a role profile for a NEW agent
    "host",  # --host/--local state where to create it: never "attach to whoever has this name"
    "fleet",
    "account",
    "force_new",
    "force_new_identity",
    "quit_it",  # answers the guard of a resume by --id: a launch, never a route
    "adopted",  # `cct adopt` records a conversation HERE: never routed to a peer
    "would_accept",  # a preflight is a spawn request that must never route to a peer
    "allow_last",
    "yolo",
    "no_accept_inbound",
    "brief",
    "tags",
    "mcp",  # #101 Unit B: "give the NEW session cct's tools" is an intent to create
    "pty",  # #112 PR-2: a supervised launch is an intent to create, never a route to a peer
    "ttl",  # cct-ident: `cct <name> --ttl 2h` creates a time-boxed agent, never routes to a peer
    "test",  # cct-ident: `--test` states an intent to spawn a test/sandbox agent
    "allow_topdir",
    "bench",  # #557: `--bench` picks the bench sub-fleet for a NEW spawn: an intent to create
    "engine_arg",  # --engine-arg is refused for anything but a NEW agent: a spawn, never a route
)


def _bare_name_invocation(sa: SpawnArgs) -> bool:
    """True iff this is `cct <name>` and nothing else -- no flag that shapes a new session.

    --detach is deliberately NOT shaping: it only says "do not take my terminal", and a
    headless caller gets it implied, so treating it as intent-to-create would turn off
    routing for every agent-driven invocation.
    """
    return len(sa.positionals) == 1 and not any(
        getattr(sa, f) is not None if f == "pty" else getattr(sa, f) for f in _SPAWN_SHAPING
    )


_LS_VALUED = ("--role", "--host", "--org", "--fleet")


def _ls_filter(cfg: Config, argv: list[str]) -> tuple[Any, list[str]]:
    """Take the `cct ls` roster filters out of argv -> (LsFilter, the remaining argv).

    Taken out FIRST so every later `in argv` test in cmd_ls sees only the original flag set. A
    valued filter with no value is refused by name; a filter combined with a mode that has no
    roster to narrow (--archived/--names/--all/--unscoped) is refused rather than half-honoured.
    """
    from cct.lsfilter import from_ls_opts

    fopts, rest = _take_flags(
        argv,
        {"--role": "role", "--host": "host", "--org": "org", "--fleet": "fleet"},
        {"--active": "active", "--no-subfleets": "no_subfleets"},
    )
    missing = next((a for a in rest if a in _LS_VALUED), "")
    if missing:
        raise usage(f"cct ls: {missing} needs a value")
    flt = from_ls_opts(cfg, fopts)
    if flt.any and any(a in rest for a in ("--archived", "--names", "--all", "--unscoped")):
        raise usage(
            "cct ls: --role/--active/--host/--org/--fleet filter the roster and do not combine "
            "with --archived, --names, --all or --unscoped (names of one host: "
            "`cct ls --names --remote`)"
        )
    return flt, rest


def _ls_write_cache(cfg: Config, argv: list[str]) -> int:
    """`ls --names --remote --write-cache`: the post-move hook (rewrite/invalidate TAB's file)."""
    if set(argv) != {"ls", "--names", "--remote", "--write-cache"}:
        raise usage("cct ls: --write-cache is only `cct ls --names --remote --write-cache`")
    from . import remotels

    remotels.refresh_names_cache(cfg, pull=False)
    return 0


def _ls_no_fleet(cfg: Config, argv: list[str]) -> int:
    """`cct ls --no-fleet [--json]`: every agent with no fleet, or a fleet no org owns."""
    import json as _json

    from . import fleetreq

    if not set(argv) <= {"ls", "--no-fleet", "--json"}:
        raise usage("cct ls: --no-fleet combines only with --json")
    rows = fleetreq.audit(cfg)
    if "--json" in argv:
        print(_json.dumps(rows))
    else:
        for r in rows:
            print(f"{r['name']}\t{r['host']}\t{r['reason']}")
        print(f"cct ls --no-fleet: {len(rows)} agent(s) without a fleet/org", file=sys.stderr)
    return 0


def _ls_special(cfg: Config, argv: list[str]) -> int | None:
    """The ls forms that are not a listing of the roster: --archived, --no-fleet, --write-cache."""
    if "--archived" in argv:
        from . import archive

        if any(a not in {"ls", "--archived", "--json"} for a in argv):
            raise usage("cct ls: --archived combines only with --json")
        return archive.listing(cfg, as_json="--json" in argv)
    if "--no-fleet" in argv:
        return _ls_no_fleet(cfg, argv)
    if "--write-cache" in argv:
        return _ls_write_cache(cfg, argv)
    return None


def cmd_ls(cfg: Config, argv: list[str]) -> int:
    """Dispatch `cct ls [--all] [--unscoped] [--json] [--table|--plain]`.

    Extracted from the inline dispatch (LS-TABLE) so it is shaped like every
    other verb AND so the flag-to-renderer mapping is testable in process:
    `--plain` is only OBSERVABLE on a tty, so without a direct handle on this
    function the flag could be dropped on the floor and every piped test would
    still pass.
    """
    from cct import callview, fleet

    # CLI-HARDEN c: ls previously only *looked for* --all/--unscoped/--json via
    # membership and silently ignored anything else (`ls --josn` looked like it
    # worked). Reject unknown flags loudly instead.
    _ls_known = {
        "--all",
        "--unscoped",
        "--json",
        "--table",
        "--plain",
        "--names",
        "--archived",
        "--remote",
        "--live",
        "--write-cache",
        "--no-fleet",
        "--groups",
    }
    asked = argv
    flt, argv = _ls_filter(cfg, argv)
    _ls_bad = [
        a for a in argv[1:] if a.startswith("-") and a not in ("-", "--") and a not in _ls_known
    ]
    if _ls_bad:
        raise usage(f"cct ls: unknown flag '{_ls_bad[0]}' (see cct --help)")
    _ls_groups_gate(argv)
    if callview.on_call(cfg):  # every form: a call never hears of a private agent
        return callview.ls(cfg, World(cfg), argv, flt)
    # --names IS THE R1 NAME-ONLY QUERY (cluster U0), and it HONOURS OR REFUSES every other ls
    # flag rather than ignoring it -- SND-24's rule, applied to my own new flag: a flag accepted
    # for a verb must reach its body or be refused. The name query has no table to render and no
    # scope to narrow (it is the whole mapping store by definition), so those combinations are
    # not quietly dropped, they error.
    special = _ls_special(cfg, argv)
    if special is not None:
        return special
    if "--live" in argv and "--names" not in argv:
        raise usage("cct ls: --live is a modifier of --names (cct ls --names --live)")
    if "--remote" in argv and "--names" not in argv:
        raise usage("cct ls: --remote is a modifier of --names (cct ls --names --remote)")
    if "--names" in argv:
        for bad, why in (
            ("--all", "the name query is already the WHOLE mapping store, so there is no subset"),
            ("--unscoped", "scoping applies to the adoptable scan, which --names does not run"),
            ("--table", "--names emits one name per line; there is no table"),
            ("--plain", "--names is already plain; --json is the other form"),
        ):
            if bad in argv:
                raise usage(f"cct ls: --names does not combine with {bad} — {why}")
        return fleet.ls_names(
            cfg, as_json="--json" in argv, remote="--remote" in argv, live="--live" in argv
        )
    show_all = "--all" in argv
    unscoped = "--unscoped" in argv
    if unscoped and not show_all:
        raise usage("cct ls: --unscoped is only valid with --all")
    if "--table" in argv and "--plain" in argv:
        raise usage("cct ls: --table and --plain contradict each other — pick one")
    rc = _ls_ask_host(cfg, asked, flt)
    return _ls_roster(cfg, argv, flt, show_all, unscoped) if rc is None else rc


def _ls_ask_host(cfg: Config, asked: list[str], flt: Any) -> int | None:
    """`ls --host <h>` when the replica has no row of <h>: that host's own `ls`, over ssh.

    Without the central database there is no replica, and an empty list with rc 0 said "no agents
    there" about a host nobody had asked. Every other flag travels. None = the caller lists: the
    rows are here, or <h> is this machine under another name (`flt` then says so).
    """
    from cct import remote

    if not flt.unanswered():
        return None
    opts, relay = _take_flags(asked, {"--host": "host"})
    host = opts["host"]
    if host in remote.self_labels(cfg):
        flt.host = cfg.host_label.casefold()
        return None
    # the hop has no terminal: ask for the table this one would have shown
    if sys.stdout.isatty() and not {"--json", "--table", "--plain"} & set(relay):
        relay.append("--table")
    alias = next((a for a in remote.list_hosts(cfg) if flt.is_host(a)), None)
    return remote.simple(cfg, alias or remote.typed_host(cfg, host), relay)


def _ls_groups_gate(argv: list[str]) -> None:
    """`--groups` modifies the JSON roster listing only: refuse it with anything else."""
    if "--groups" in argv and (
        "--json" not in argv or {"--names", "--archived", "--no-fleet", "--write-cache"} & set(argv)
    ):
        raise usage("cct ls: --groups is a modifier of the listing: cct ls --json --groups")


def _ls_roster(cfg: Config, argv: list[str], flt: Any, show_all: bool, unscoped: bool) -> int:
    """The roster listing; `--json --groups` adds each live row's group (cct/groups.py)."""
    import io
    import json

    from cct import fleet, groups

    grouped = "--groups" in argv
    buf = io.StringIO()
    rc = fleet.ls(
        cfg,
        World(cfg),
        as_json="--json" in argv,
        show_all=show_all,
        unscoped=unscoped,
        # None = decide by tty; the flags force it either way (LS-TABLE)
        table=True if "--table" in argv else (False if "--plain" in argv else None),
        flt=flt,
        **({"out": buf} if grouped else {}),
    )
    if grouped and rc == 0:
        sys.stdout.write(json.dumps(groups.annotate(json.loads(buf.getvalue()))))
    return rc


_BRANCH_USAGE = commands.USAGES["branch"]


def cmd_branch(cfg: Config, argv: list[str]) -> int:
    """Dispatch `cct branch <topic> ["<question>"] [--from|--cwd|--as|--no-brief|--new]`."""
    from cct import branch

    opts, rest = _take_flags(
        argv,
        {
            "--from": "parent",
            "--cwd": "cwd",
            "--as": "as_name",
        },
        {
            "--no-brief": "no_brief",
            "--new": "force_new",
            "--allow-topdir": "allow_topdir",
        },
    )
    pty, rest = _take_pty(rest)
    no_brief = opts.get("no_brief", False)
    # <topic> is ALWAYS required (it labels the fork's context); the question is
    # required only when something is going to be delivered.
    if not rest or (len(rest) < 2 and not no_brief):
        raise usage(_BRANCH_USAGE)
    return branch.branch(
        cfg,
        World(cfg),
        rest[0],
        " ".join(rest[1:]),
        parent=opts.get("parent"),
        cwd=opts.get("cwd", ""),
        allow_topdir=opts.get("allow_topdir", False),
        as_name=opts.get("as_name", ""),
        no_brief=no_brief,
        force_new=opts.get("force_new", False),
        pty=pty,
    )


def _int_arg(verb: str, what: str, raw: str) -> int:
    """`int(raw)` as a USAGE refusal, never a traceback (COR).

    `str.isdigit()` is true for '²' and int() then raises; a `--interval` with no number raised
    ValueError straight through main(). Decimal ASCII digits only, which is what every caller
    means by a count or a number of seconds.
    """
    if not (raw.isascii() and raw.isdigit()):
        raise usage(f"cct {verb}: {what} must be a whole number (got '{raw}')")
    return int(raw)


def cmd_backup(cfg: Config, argv: list[str]) -> int:
    """Dispatch `cct backup [--dest <path>]`."""
    import time

    from cct import backup

    dest = None
    rest = list(argv)
    if "--dest" in rest:
        di = rest.index("--dest")
        if di + 1 >= len(rest):
            raise usage("cct backup: --dest needs a path")
        dest = rest[di + 1]
        del rest[di : di + 2]
    if rest:  # CLI-HARDEN (COR): an unknown word was silently ignored and the snapshot taken anyway
        raise usage(f"cct backup: unknown arg '{rest[0]}' (usage: cct backup [--dest <path>])")
    stamp = cfg.test_hook("CCT_TEST_BACKUP_STAMP") or time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    backup.backup(cfg, World(cfg), stamp=stamp, dest=dest)
    return EXIT_OK


def _check_moved_to(opts: dict[str, Any], *, restore: bool, selectors: bool) -> None:
    """--moved-to <host> records where an archived agent went; explicit-name archive only."""
    if not opts.get("moved_to"):
        return
    if restore or selectors:
        raise usage("cct archive: --moved-to goes with explicit names, not unarchive/selectors")
    names.validate_name(opts["moved_to"], what="--moved-to host")


def cmd_archive(cfg: Config, argv: list[str], *, restore: bool = False) -> int:
    """Archive explicit names, or preview intersected stale-session selectors."""
    import math

    from . import archive

    split = 0
    while split < len(argv) and argv[split] != "--":
        # A valued option consumes its next token, even a literal "--" reason.
        split += 2 if argv[split] in ("--why", "--older-than", "--moved-to") else 1
    opts, targets = _take_flags(
        argv[:split],
        {"--why": "why", "--older-than": "days", "--moved-to": "moved_to"},
        {"--dry-run": "dry", "--apply": "apply", "--broken": "broken", "--unplaced": "unplaced"},
    )
    if any(t.startswith("-") for t in targets):
        raise usage("cct archive: unknown flag — use -- before a literal stored name")
    targets.extend(argv[split + 1 :])
    selectors = bool(opts.get("broken") or opts.get("unplaced") or "days" in opts)
    if opts.get("dry") and opts.get("apply"):
        raise usage("cct archive: --dry-run and --apply contradict each other")
    _check_moved_to(opts, restore=restore, selectors=selectors)
    if restore and (selectors or opts.get("apply") or opts.get("dry")):
        raise usage("cct unarchive: use <name>... [--why <text>]")
    days = None
    if "days" in opts:
        try:
            days = float(opts["days"])
        except ValueError:
            raise usage("cct archive: --older-than needs a positive number of days") from None
        if not math.isfinite(days) or days <= 0:
            raise usage("cct archive: --older-than needs a positive number of days")
    if selectors and targets:
        raise usage("cct archive: choose names OR selectors")
    world = World(cfg)
    if selectors:
        targets = archive.select(
            cfg,
            world,
            broken=bool(opts.get("broken")),
            unplaced=bool(opts.get("unplaced")),
            older_than=days,
        )
    elif not targets:
        raise usage("cct archive: use <name>... or --broken / --unplaced / --older-than <days>")
    return archive.run(
        cfg,
        world,
        list(dict.fromkeys(targets)),
        restore=restore,
        dry_run=bool(opts.get("dry")) or (selectors and not opts.get("apply")),
        why=opts.get("why", "") or ("selectors: " + " ".join(argv) if selectors else ""),
        moved_to=opts.get("moved_to", ""),
    )


def cmd_unarchive(cfg: Config, argv: list[str]) -> int:
    """Restore explicitly named mappings through the archive command parser."""
    return cmd_archive(cfg, argv, restore=True)


def cmd_migrate_ids(cfg: Config, argv: list[str]) -> int:
    """Dispatch `cct migrate-ids [--apply]` (#50-A legacy -> v2 identity sweep)."""
    from cct import ids as ids_mod

    apply = "--apply" in argv
    if [a for a in argv if a != "--apply"]:
        raise usage("cct: usage: cct migrate-ids [--apply]")
    if not ids_mod.enabled(cfg):
        # writing records the read path ignores would only manufacture drift
        print(
            "cct migrate-ids: CCT_IDV2=off — refusing while the kill-switch is on",
            file=sys.stderr,
        )
        return EXIT_FAILED
    if apply:
        cfg.ensure_dirs()  # dry-run stays read-only (CFG-04b: creates ZERO dirs)
    return ids_mod.migrate(cfg, set(World(cfg).tmux.list_session_names()), apply=apply)


_MIGRATE_CWDS_USAGE = commands.USAGES["migrate-cwds"]


def cmd_migrate_cwds(cfg: Config, argv: list[str]) -> int:
    """Dispatch `cct migrate-cwds [--apply]` (CWM compat-symlink cwd sweep).

    Same shape as `migrate-ids`, deliberately: the operator who has run one should not have to
    learn a second convention for the other, and dry-run-by-default is the half that matters.
    """
    from cct import cwdmig

    rest = [a for a in argv if a != "--apply"]
    plan_out = ""
    if rest[:1] == ["--out"]:
        if len(rest) != 2:
            raise usage(_MIGRATE_CWDS_USAGE)
        plan_out, rest = rest[1], []
    if rest:
        raise usage(_MIGRATE_CWDS_USAGE)
    apply = "--apply" in argv
    if apply:
        cfg.ensure_dirs()  # dry-run stays read-only (CFG-04b: creates ZERO dirs)
    return cwdmig.run(cfg, apply=apply, plan_out=plan_out)


def cmd_repoint(cfg: Config, argv: list[str]) -> int:
    """Dispatch `cct repoint <name> <dir> [--apply]` (CWM, one session's recorded cwd).

    ACTION-CARRYING: a bare `cct repoint` is a usage error and never a dry run of nothing, so
    the typo-guard in `commands` keeps it from reaching the spawn path.
    """
    from cct import cwdmig

    apply = "--apply" in argv
    rest = [a for a in argv if a != "--apply"]
    if len(rest) != 2:
        raise usage("cct: usage: cct repoint <name> <dir> [--apply]")
    if apply:
        cfg.ensure_dirs()  # dry-run stays read-only (CFG-04b: creates ZERO dirs)
    return cwdmig.repoint(cfg, rest[0], rest[1], apply=apply)


def cmd_verify(cfg: Config, argv: list[str]) -> int:
    """Dispatch `cct verify chain` (FED-F/F1 history-integrity check).

    ACTION-CARRYING for the same reason `journal` is, and it matters more here: verify is the
    command an operator reaches for DURING an incident, which is exactly when they may be
    typing it at a host running an older cct. There, `verify` is not a known subcommand, so a
    bare word would fall through the dispatch and SPAWN A LIVE SESSION NAMED "verify" — the
    `cct draft` hazard again. Requiring the action makes the worst case rc1 on an old peer
    instead of a stray engine, and `verify` is in the registry so a new peer routes here.
    """
    from cct import verify as verify_mod

    if argv[:1] != ["chain"] or argv[1:] not in ([], ["--deep"]):
        raise usage("cct: usage: cct verify chain [--deep]")
    return verify_mod.verify_chain(cfg, out=sys.stdout, deep="--deep" in argv[1:])


def _journal_reconcile(cfg: Config, rest: list[str]) -> int:
    """`cct journal reconcile [--apply]`: list, or repair, ghost mirrors and unreadable records."""
    from cct import journal

    apply = "--apply" in rest
    if [a for a in rest if a != "--apply"]:
        raise usage("cct: usage: cct journal reconcile [--apply]")
    if apply:
        cfg.ensure_dirs()  # dry-run stays read-only
    drifts = journal.reconcile(cfg, apply=apply)
    ghosts = [d for d in drifts if d["kind"] == "stale-mirror"]
    broken = [d for d in drifts if d["kind"] == "unreadable-record"]
    for d in ghosts:
        print(
            f"stale-mirror: {d['stale_name']} -> {d['cct_uuid']} "
            f"(record lives under '{d['record_name']}')"
        )
    for d in broken:
        tail = f"restored; the old file is {d['aside']}" if d["healed"] else "not restored"
        print(f"unreadable-record: {d['cct_uuid']} ({d['why']}){f' — {tail}' if apply else ''}")
    mode = "moved aside" if apply else "dry-run (use --apply)"
    print(
        f"cct journal reconcile: {len(ghosts)} stale mirror(s), "
        f"{len(broken)} unreadable record(s) — {mode}"
    )
    if apply and not all(d["healed"] for d in broken):
        print(
            "cct journal reconcile: no journal event or mirror holds the records marked"
            " 'not restored'; their files were left as they are",
            file=sys.stderr,
        )
        return EXIT_BLOCKED
    return 0


def cmd_journal(cfg: Config, argv: list[str]) -> int:
    """Dispatch `cct journal reconcile [--apply]` (FED-E identity-journal maintenance).

    ACTION-carrying (A-contract): a bare `cct journal` or an unknown action is a usage error
    (rc1), NEVER a session spawn — an old peer lacking this subcommand would otherwise fall
    through the dispatch and launch a session named "journal"; the required action makes it
    rc1 (`journal` is in _KNOWN_SUBCOMMANDS so a NEW peer routes here). `compact` (rotation)
    lands in S5d.
    """
    from cct import journal

    action = argv[0] if argv else ""
    if action == "reconcile":
        return _journal_reconcile(cfg, argv[1:])
    if action == "compact":
        if argv[1:]:
            raise usage("cct: usage: cct journal compact")
        cfg.ensure_dirs()
        n = journal.compact(cfg)
        print(f"cct journal compact: checkpoint written as of seq {n}")
        return 0
    if action == "rotate":
        if argv[1:]:
            raise usage("cct: usage: cct journal rotate")
        cfg.ensure_dirs()
        done = journal.rotate(cfg, force=True)
        print(f"cct journal rotate: {'sealed the active segment' if done else 'nothing to seal'}")
        return 0
    if action == "prune":
        keep = None
        if argv[1:2] == ["--keep"] and len(argv) == 3:
            keep = _int_arg("journal prune", "--keep", argv[2])
        elif argv[1:]:
            raise usage("cct: usage: cct journal prune [--keep N]")
        moved = journal.prune(cfg, keep)
        print(f"cct journal prune: {len(moved)} sealed segment(s) moved to journal/archive/")
        return 0
    raise usage("cct: usage: cct journal reconcile [--apply] | compact | rotate | prune [--keep N]")


def cmd_register(cfg: Config, argv: list[str]) -> int:
    """Dispatch `cct register` (record an agent's status line)."""
    from cct import fleet

    opts, status_parts = _take_flags(
        argv,
        {
            "--project": "project",
            "--fleet": "fleet",
            "--engine": "engine",
            "-m": "model",
            "--model": "model",
            "--also": "also",
            "--name": "name",
            "--org": "org",
        },
        {"--create-org": "create_org", "--headless": "headless"},
    )
    if opts.get("headless"):
        # CALLS: a pane-less identity (kind=call) — no session to self-identify, so --name
        # carries it, and the mapping/registry rows are written by the headless register.
        from cct import headless

        if not opts.get("name"):
            raise usage(
                "cct register --headless: pass --name <session> (there is no pane to infer it)"
            )
        return headless.register(
            cfg,
            opts["name"],
            desc=_free_text("register", status_parts),
            project=opts.get("project", ""),
            fleet=opts.get("fleet", ""),
            engine=opts.get("engine", "") or "claude",
        )
    return fleet.register(
        cfg,
        World(cfg),
        _free_text("register", status_parts),
        project=opts.get("project", ""),
        fleet=opts.get("fleet", ""),
        engine=opts.get("engine", ""),
        model=opts.get("model", ""),
        also=opts.get("also", ""),
        name_override=opts.get("name", ""),
        org=opts.get("org", ""),
        create_org=bool(opts.get("create_org")),
    )


def cmd_org(cfg: Config, argv: list[str]) -> int:
    """Dispatch `cct org <sub> ...` — the org registry verbs (#121, DESIGN-DB §8; cct/dbcli.py)."""
    from cct import dbcli

    if argv[:1] == ["provision-runner"]:  # prints sudo steps for USER; runs nothing
        from cct import runnerplan

        return runnerplan.run(cfg, argv[1:], sys.stdout)
    rc = dbcli.cmd_org(cfg, argv)
    if rc == 0:  # who is private may have moved with the registry: the dash reads a file
        from cct import privacy

        with contextlib.suppress(Exception):  # the next org verb writes it
            privacy.refresh_mirror(cfg)
    sub = next((a for a in argv if not a.startswith("-")), "")
    if rc == 0 and sub in ("add-fleet", "move-fleet", "remove-fleet") and "--queue" not in argv:
        # the fleet's org changed under sessions already running: refresh their `@org` footer.
        # rc 0 means dbcli's `_need` already saw the verb's positionals (add-fleet <org> <fleet>,
        # move-fleet <fleet> <org>, remove-fleet <fleet>), so the indexes below always exist.
        rest = [a for a in argv if not a.startswith("-")]
        fleet = names.slug(rest[2] if sub == "add-fleet" else rest[1])
        with contextlib.suppress(Exception):  # a footer refresh never fails the verb
            from cct import orgs

            orgs.refresh_org_pills(cfg, World(cfg), fleet)
    return rc


def cmd_transcripts(cfg: Config, argv: list[str]) -> int:
    from . import transcriptbackup

    return transcriptbackup.command(cfg, argv)


def _cell_snapshot(_cfg: Config, argv: list[str]) -> int:
    from . import transcriptbackup

    return transcriptbackup.cell_snapshot(argv)


def _transcript_store(cfg: Config, argv: list[str]) -> int:
    from . import transcriptbackup

    return transcriptbackup.worker(cfg, argv)


def cmd_db(cfg: Config, argv: list[str]) -> int:
    """Dispatch `cct db <sub> ...` — the central DB's own verbs (#122; cct/dbcli.py)."""
    from cct import dbcli

    return dbcli.cmd_db(cfg, argv)


def _dbq_drain(cfg: Config, argv: list[str]) -> int:
    """`cct _dbq-drain --cct-dir <d>`: the detached write-queue drainer (pinned, #122)."""
    from cct import dbcli

    return dbcli.dbq_drain(cfg, argv)


def _index_build(cfg: Config, argv: list[str]) -> int:
    """`cct _index-build --cct-dir <d>`: the detached title-index builder (pinned)."""
    from cct import transcripts

    if argv:
        raise usage("cct _index-build: takes no arguments besides --cct-dir")
    transcripts.build_index(cfg)  # False = another builder holds the lock: nothing to do
    return 0


# `cct up --host h`: the flags re-sent to the far host, (parsed key, flag) in a fixed order
_UP_FORWARDED = (
    ("engine", "--engine"),
    ("model", "--model"),
    ("account", "--account"),
    ("fleet", "--fleet"),
    ("brief", "--brief"),
)


def cmd_up(cfg: Config, argv: list[str]) -> int:
    """Dispatch `cct up <project> [flags] <role>...`."""
    from cct import fleet

    opts, rest = _take_flags(
        argv,
        {
            "--host": "host",
            "--engine": "engine",
            "-m": "model",
            "--model": "model",
            "-a": "account",
            "--account": "account",
            "--fleet": "fleet",
            "--brief": "brief",
            "--cwd": "cwd",
        },
    )
    pty, rest = _take_pty(rest)
    for a in rest:
        if a.startswith("-") and a != "-":
            # D-E2E-1: an unknown flag must NOT be swallowed as a role name
            # (UX-01/RES-20) — that spawned garbage like 'proj---fleet'.
            raise usage(f"cct up: unknown flag '{a}' (see cct --help)")
    project, roles = (rest[0], rest[1:]) if rest else (None, [])
    host = ""
    if "host" in opts:
        from cct import remote

        host = remote.spawn_target(cfg, opts["host"])
    if host:
        remote_args = ["up"] + ([project] if project else [])
        for key, flag in _UP_FORWARDED:  # every flag the caller typed travels, --host excepted
            if opts.get(key):
                remote_args += [flag, str(opts[key])]
        remote_args += roles
        if pty is not None:
            remote_args.append("--pty" if pty else "--no-pty")
        if "cwd" in opts:
            remote_args += ["--cwd", opts["cwd"]]
        return remote.spawn_hop(cfg, host, remote_args)
    if not project or not roles:
        raise usage(
            "cct: usage: cct up <project> [--engine e -m model -a acct "
            "--fleet f --brief msg --cwd dir] <role> [role...]"
        )
    return fleet.up(
        cfg,
        World(cfg),
        project,
        roles,
        engine=opts.get("engine", ""),
        model=opts.get("model", ""),
        account=opts.get("account", ""),
        brief=opts.get("brief", ""),
        fleet=opts.get("fleet", ""),
        pty=pty,
        cwd=opts.get("cwd", ""),
    )


def cmd_human_log(cfg: Config, argv: list[str]) -> int:
    """`cct human-log [--since ISO] [--until ISO] [--all] [--json]`: the human's messages, metadata.

    Rows to bench / harness agents are left out unless --all (each row says its `origin`).
    """
    import json as _json

    from . import humanlog

    opts, rest = _take_flags(
        argv, {"--since": "since", "--until": "until"}, {"--json": "json", "--all": "all"}
    )
    if rest:
        raise usage(
            "cct human-log: usage: cct human-log [--since ISO] [--until ISO] [--all] [--json]"
        )
    for key in ("since", "until"):
        if opts.get(key) and not humanlog.valid_iso(str(opts[key])):
            raise usage(f"cct human-log: --{key} wants an ISO timestamp (2026-11-29T00:00:00Z)")
    found = humanlog.rows(
        cfg,
        str(opts.get("since") or ""),
        str(opts.get("until") or ""),
        all_origins=bool(opts.get("all")),
    )
    if opts.get("json"):
        print(_json.dumps(found))
    else:
        for r in found:
            print(
                f"{r['ts']}\t{r['agent']}\t{r['host']}\t{r['source']}\t{r['origin']}\t"
                f"{r['fleet']}\t{r['org']}"
            )
    return EXIT_OK


def cmd_tag(cfg: Config, argv: list[str]) -> int:
    """Dispatch `cct tag <name> [+tag -tag ...]`."""
    from cct import tags

    dry = "--dry-run" in argv
    argv = [a for a in argv if a != "--dry-run"]
    if not argv:
        raise usage("cct: usage: cct tag <name> [+tag -tag ...] [--dry-run]")
    return tags.tag(cfg, World(cfg), argv[0], argv[1:], dry_run=dry)


def cmd_set_fleet(cfg: Config, argv: list[str]) -> int:
    """Dispatch `cct set-fleet <name|host:name> <fleet>`: relabel a fleet (needs an org)."""
    from cct import fleetreq, remote

    if len(argv) != 2 or any(a.startswith("-") for a in argv):
        raise usage("cct: usage: cct set-fleet <name|host:name> <fleet>")
    target, fleet = argv
    addr = remote.parse_target(target)
    if addr is None:
        msg = fleetreq.relabel(cfg, World(cfg), names.validate_name(names.slug(target)), fleet)
        print(msg)
        return 0
    host, name = remote.typed_host(cfg, addr[0]), addr[1]
    # An older peer reads an unknown subcommand as a NAME and would SPAWN an agent called
    # 'set-fleet': never send it unless the peer says it has the verb.
    if "set-fleet" not in remote.peer_features(cfg, host):
        raise failed(
            f"cct set-fleet: '{host}' does not advertise set-fleet (older cct) — run "
            f"`cct set-fleet {name} {fleet}` ON {host} after updating it; nothing was sent"
        )
    return remote.simple(cfg, host, ["set-fleet", name, fleet])


def cmd_account(cfg: Config, argv: list[str]) -> int:
    """Dispatch `cct account ls|add|set-fleet|keep-history`."""
    from cct import accounts

    opts, rest = _take_flags(argv, {"--engine": "engine"})
    engine = opts.get("engine", "claude")
    sub = rest[0] if rest else "ls"
    world = World(cfg)
    if sub == "ls":
        return accounts.ls(cfg, world, engine=engine, out=sys.stdout)
    if sub == "add":
        if len(rest) < 2:
            raise usage("cct: usage: cct account add <name> [--engine claude|codex]")
        return accounts.add(cfg, world, rest[1], engine=engine)
    if sub == "set-fleet":
        if len(rest) < 3:
            raise usage("cct: usage: cct account set-fleet <fleet> <account|a>")
        return accounts.set_fleet(cfg, world, rest[1], rest[2])
    if rest == ["keep-history"]:
        return accounts.keep_history(cfg, engine=engine)
    raise usage(
        "cct: usage: cct account <ls|add <x> [--engine e]|set-fleet <fleet> <x>|keep-history>"
    )


def _broadcast_words(
    cfg: Config, bare: list[str], tail: list[str] | None, file: str, selector: bool
) -> tuple[str, list[str] | None]:
    """(message, explicit targets) from the words of `cct broadcast`; one rule, like `send`.

    Selector form (--fleet/--all/--tag): every bare word is the message. Names form: the words
    before `--` are the targets and everything after it is the message (joined, like `send`);
    `--file` takes the message from a file; with neither, the LAST word is the message and every
    word before it must be a known session (else the words were an unquoted message: refuse).
    """
    if file:
        body = _body_from_file(file, [], dm_only=True)[-1]
        return body, (bare or None) if not selector else None
    if tail is not None:
        return " ".join(tail), (bare or None) if not selector else None
    if selector:
        return " ".join(bare), None
    if len(bare) < 2:
        raise usage("cct broadcast: [--fleet f | --all | --tag t | <name>...] <message>")
    from cct import mapping as mapping_mod
    from cct.messaging import human_channels

    world = World(cfg)
    # a CHANNEL label ('human', 'projects', CCT_CHANNELS) is a valid target: send()'s own gate
    # refuses it loudly (#44's incident), which is a different and better error than "unquoted"
    known_labels = human_channels(cfg)
    unknown = [
        n
        for n in bare[:-1]
        if ":" not in n
        and n not in known_labels
        and not (world.has_live(n) or mapping_mod.exists(cfg, n))
    ]
    if unknown:
        raise usage(
            f"cct broadcast: {' '.join(unknown)!r} is not a known session. Quote the message "
            f'(cct broadcast a b "the whole message"), or put it after `--`, or use --file'
        )
    return bare[-1], bare[:-1]


def cmd_broadcast(cfg: Config, argv: list[str]) -> int:
    """Dispatch `cct broadcast [--fleet|--all|--tag|<name>...] [--file f | -- <message>]`."""
    from cct import broadcast, headless

    headless.refuse_unproven(cfg)  # it carries text, as send does

    tail = None
    if "--" in argv:
        cut = argv.index("--")
        argv, tail = argv[:cut], argv[cut + 1 :]
    opts, bare = _take_flags(
        argv,
        {"--fleet": "fleet", "--tag": "tag", "--file": "file", "--dedup-key": "dedup_key"},
        {
            "--high": "high",
            "--all": "all_live",
            "--wake": "wake",
            "--on-wake": "on_wake",
            "--json": "as_json",
        },
        multi=("tag",),
    )
    fleet, tag, all_live = opts.get("fleet"), opts.get("tag", []), opts.get("all_live", False)
    msg, names_list = _broadcast_words(
        cfg, bare, tail, opts.get("file", ""), bool(all_live or fleet or tag)
    )
    if not msg.strip():
        raise usage("cct broadcast: empty message")
    if opts.get("wake", False) and opts.get("on_wake", False):
        # ONE LETTER APART, OPPOSITE MEANINGS: --wake resumes a dormant member and delivers
        # now; --on-wake parks and refuses to resume. Taking both silently would have to pick
        # one and would look like the other worked, so refuse and say which is which.
        raise usage(
            "cct broadcast: --wake and --on-wake are opposites — --wake resumes dormant "
            "members and delivers now, --on-wake parks the message and never resumes. Pick one."
        )
    return broadcast.broadcast(
        cfg,
        World(cfg),
        msg,
        fleet=fleet,
        all_live=all_live,
        tag=tag or None,
        names=names_list,
        high=opts.get("high", False),
        wake=opts.get("wake", False),
        on_wake=opts.get("on_wake", False),
        dedup_key=opts.get("dedup_key"),
        as_json=opts.get("as_json", False),
    )


def cmd_model(cfg: Config, argv: list[str]) -> int:
    """Dispatch `cct model [--from o] [--why t] <name|host:name> <id>` or `--log`."""
    from cct import modelswitch

    return modelswitch.run(cfg, World(cfg), argv, route=_cluster_route_send_target)


def cmd_compact(cfg: Config, argv: list[str]) -> int:
    """Dispatch `cct compact [--timeout s] <name|host:name> ["keep text"]` (compact)."""
    from cct import compact

    return compact.run(cfg, World(cfg), argv, route=_cluster_route_send_target)


def _draft_world(cfg: Config, name: str, argv: list[str]) -> Any:
    """The World for `cct draft <name>`, after every refusal: a call's gate, privacy, the name."""
    from cct import callview
    from cct.resolve import World

    if callview.on_call(cfg):
        callview.gate(cfg, World(cfg), "draft", name, argv)
    privacy.refuse(cfg, name, "draft")  # reading (or saving) a private fleet's input line is off
    world = World(cfg)
    if ":" not in name:
        namehint.check_typed(cfg, world, "draft", name)
    if not world.tmux.has_session(name):
        namehint.unknown(cfg, world, "draft", name, f"cct draft: no live session '{name}'.")
        raise CctError(
            f"cct draft: no live session '{name}' — a draft only exists in a live pane",
            EXIT_FAILED,
        )
    return world


def cmd_draft(cfg: Config, argv: list[str]) -> int:
    """Dispatch `cct draft <name> [--recover|--restore]` — DRAFT-RESCUE (#49).

    Standalone rather than folded into doctor, by ruling: doctor is READ-ONLY by law
    (DOC-04), and --recover writes and clears. A read-only command that sometimes mutates is
    how a safe habit becomes an unsafe one.
    """
    from cct import drafts
    from cct import mapping as mapping_mod

    do_recover = "--recover" in argv
    do_restore = "--restore" in argv
    argv = [a for a in argv if a not in ("--", "--recover", "--restore")]
    if not argv:
        raise usage("cct: usage: cct draft <name> [--recover|--restore]")
    name = argv[0]
    world = _draft_world(cfg, name, argv)
    eng = (mapping_mod.load(cfg, name) or {}).get("engine") or "claude"

    if do_restore:
        return drafts.restore(cfg, world, name)

    if not do_recover:  # SHOW: read-only, types nothing, creates nothing
        for kept in drafts.set_aside(cfg, name):
            print(f"cct draft: an earlier stash of '{name}' is kept at {kept}", file=sys.stderr)
        state, text = drafts.classify(world, name, eng)
        if state is drafts.EMPTY:
            print(f"cct draft: '{name}' input line is empty", file=sys.stderr)
            return EXIT_OK
        print(f"cct draft: '{name}' [{state}] {len(text)} chars", file=sys.stderr)
        print(text)
        # P1 2026-12-21: OUR OWN collapsed vibe marker is recoverable (the exact count proves
        # it cct's), so the chip advice must not tell the operator --recover refuses.
        from cct import engines as engines_mod
        from cct import messaging as messaging_mod

        visible = (
            engines_mod.input_line_text(eng, world.tmux.capture_pane(name, scrollback=50)) or ""
        )
        if visible and messaging_mod.own_vibe_chip(cfg, name, visible):
            print(
                f"cct draft: that is cct's OWN collapsed paste ({visible.strip()}) — "
                f"--recover will save the marker and clear the box",
                file=sys.stderr,
            )
        elif drafts.has_placeholder(text):
            print(
                "cct draft: that is a collapsed paste/image chip, not the draft itself — "
                "--recover will save what is visible and refuse to clear",
                file=sys.stderr,
            )
        if state is drafts.HUMAN_ATTACHED:
            print(
                "cct draft: a client is ATTACHED — this may be someone mid-sentence; "
                "--recover will refuse it",
                file=sys.stderr,
            )
        return EXIT_OK

    state, path = drafts.recover(cfg, world, name, eng)
    if state is drafts.PLACEHOLDER:
        print(
            f"cct draft: '{name}' holds a collapsed paste/image chip — the content is NOT on"
            f" screen, so clearing would lose it. What was visible is saved at {path}; nothing"
            f" was cleared. Attach (cct {name}) and expand, submit or clear it yourself",
            file=sys.stderr,
        )
        return EXIT_BLOCKED
    if path or state is drafts.EMPTY:
        message = (
            f"recovered '{name}' -> {path} (input line cleared)"
            if path
            else f"'{name}' input line is empty — nothing to recover"
        )
        print(f"cct draft: {message}", file=sys.stderr)
        return EXIT_OK
    why = (
        "a client is ATTACHED and may be mid-sentence"
        if state is drafts.HUMAN_ATTACHED
        else "the input line could not be read conclusively"
    )
    print(
        f"cct draft: REFUSED to recover '{name}' — {why}; nothing was cleared. "
        f"Attach and check it yourself (cct {name})",
        file=sys.stderr,
    )
    return EXIT_BLOCKED


def cmd_rollout(cfg: Config, argv: list[str]) -> int:
    """Cct rollout: which live pty faces run stale code; --apply reloads the idle ones."""
    from cct import rollout

    return rollout.cmd_rollout(cfg, argv)


def cmd_paste(cfg: Config, argv: list[str]) -> int:
    """Cct paste: a clipboard image (or --file) to a local or remote session, via the relay."""
    from cct import paste

    return paste.cmd_paste(cfg, argv)


def _on_peer(cfg: Config, name: str, *args: str) -> int | None:
    """Run `cct <verb> ... <name> ...` on the peer a bare name lives on; None = stay local.

    `args` is the remote argv with "{}" standing for the name (where.locate decides the host).
    """
    from cct import remote, where

    routed = where.reroute(cfg, World(cfg), name)
    if routed is None:
        return None
    host, _, n = routed.partition(":")
    return remote.simple(cfg, host, [n if a == "{}" else a for a in args], env=remote.ROUTED_ENV)


def _as_typed(cfg: Config, verb: str, norm: Callable[[str], str]) -> Callable[[str], str]:
    """`norm` for a verb's LOCAL name, after refusing a spelling it would rewrite.

    The verb's CLI entry only; `_relay` hands a remote name to its own host untouched.
    """

    def checked(typed: str) -> str:
        namehint.check_typed(cfg, World(cfg), verb, typed)
        return norm(typed)

    return checked


def _relay(
    cfg: Config, target: str, norm: Callable[[str], str], *args: str
) -> tuple[int | None, str]:
    """One relay rule for the target-taking verbs: (rc | None to stay local, the local name).

    `host:name` goes to that host; a bare name that lives on a peer goes there; both with the
    ROUTED env and `args` as the remote argv ("{}" = the name). `norm` normalises a LOCAL name.
    """
    from cct import remote

    typed, target = target, remote.strip_self(cfg, target)
    if target != typed:  # `<this-host>:name` is the one HERE: never ssh to self
        return None, norm(target)
    if remote_sep(target):
        parsed = remote.parse_addr(cfg, target)
        assert parsed is not None  # noqa: S101 — remote_sep guarantees a remote target
        h, n = parsed
        rc = remote.simple(cfg, h, [n if a == "{}" else a for a in args], env=remote.ROUTED_ENV)
        return rc, n
    name = norm(target)
    return _on_peer(cfg, name, *args), name


def cmd_peek(cfg: Config, argv: list[str]) -> int:
    """Dispatch `cct peek <name> [lines] [--full] [--json]`."""
    from cct import callview, peek

    as_json = "--json" in argv
    full = "--full" in argv or "--code" in argv
    argv = [a for a in argv if a not in ("--", "--json", "--full", "--code")]
    # a hop must carry both (MCP gets text without --json, O11). AFTER the line count: an older
    # peer ignores a trailing word, but would drop a count that came behind one.
    flags = (["--json"] if as_json else []) + (["--full"] if full else [])
    if not argv:
        raise usage("cct: usage: cct peek <name> [lines] [--full] [--json]")
    lines = (
        _int_arg("peek", "the line count", argv[1]) if len(argv) > 1 and argv[1].isdigit() else None
    )
    if callview.on_call(cfg):  # before the relay: a call asks no other computer about a name
        callview.gate(cfg, World(cfg), "peek", names.slug(argv[0]), argv)
    rc, target = _relay(
        cfg,
        argv[0],
        _as_typed(cfg, "peek", names.slug),
        "peek",
        "--",
        "{}",
        *argv[1:],
        *flags,
    )
    if rc is not None:
        return rc
    return peek.peek(cfg, World(cfg), target, lines=lines, as_json=as_json, full=full)


def cmd_log(cfg: Config, argv: list[str]) -> int:
    """Dispatch `cct log [n] [project] [--json]`."""
    from cct import peek

    as_json = "--json" in argv
    n, project = 30, None
    for a in argv:
        if a == "--json":
            continue
        if a.isdigit():
            n = _int_arg("log", "the row count", a)
        elif a.startswith("-") and a not in ("-", "--"):
            # CLI-HARDEN c: unknown flag -> loud error, not silently taken as the project
            raise usage(f"cct log: unknown flag '{a}' (see cct --help)")
        else:
            project = a
    return peek.log(cfg, World(cfg), n=n, project=project, as_json=as_json)


def cmd_bus(cfg: Config, argv: list[str]) -> int:
    from . import dbbus

    if not argv or argv[0] != "import":
        raise usage(f"usage: {dbbus.USAGE}")
    return dbbus.cmd_import(cfg, argv[1:])


def cmd_heartbeat(cfg: Config, argv: list[str]) -> int:
    """Dispatch `cct heartbeat "<msg>" <interval> <duration>` (or --stop/--list)."""
    from cct import heartbeat

    world = World(cfg)
    if argv and argv[0] == "--stop":
        return heartbeat.stop(cfg, world)
    if argv and argv[0] == "--list":
        return heartbeat.list_all(cfg, world)
    if argv and argv[0] == "status":  # HB-STATUS: cct heartbeat status [name]
        return heartbeat.status_report(cfg, world, argv[1] if len(argv) > 1 else None)
    if len(argv) < 3:
        raise usage(
            'cct: usage: cct heartbeat "<message>" <interval> <duration>  (or --stop / --list)'
        )
    msg, interval, duration = argv[0], argv[-2], argv[-1]
    return heartbeat.start(cfg, world, msg, interval, duration)


def cmd_rename_fleet(cfg: Config, argv: list[str]) -> int:
    """Dispatch `cct rename-fleet <old-fleet> <new-fleet>`."""
    from cct.rename import rename_fleet

    dry = "--dry-run" in argv
    argv = [a for a in argv if a != "--dry-run"]
    if len(argv) != 2:
        raise usage("cct: usage: cct rename-fleet <old-fleet> <new-fleet> [--dry-run]")
    return rename_fleet(
        cfg,
        World(cfg),
        names.slug(argv[0]),
        names.slug(argv[1]),
        out=sys.stdout if dry else None,
        dry_run=dry,
    )


def cmd_idle(cfg: Config, argv: list[str]) -> int:
    """Cct idle [--days N] [--json]: sessions idle for N+ days (default 2) and what the reaper does.

    Read-only: lists, never types or kills. `cct monitor --reap` is what asks then reaps.
    """
    import json as _json

    from cct import monitor, reaper

    opts, rest = _take_flags(argv, valued={"--days": "days"}, bools={"--json": "json"})
    if rest:
        raise usage(f"cct idle: unknown arg '{rest[0]}'")
    try:
        days = float(opts.get("days", 2))
    except ValueError:
        raise usage(f"cct idle: --days needs a number, got '{opts['days']}'") from None
    protect = tuple((cfg.env.get("CCT_REAP_PROTECT", "") or "").split())
    rows = monitor.idle_report(cfg, World(cfg), days, protect)
    if opts.get("json"):
        print(_json.dumps(rows))
        return 0
    if not rows:
        print(f"no session idle for {days:g}+ days")
        return 0
    for r in rows:
        tail = f"  {r['why']}" if r["why"] else ""
        print(f"{r['name']:<28} idle {reaper.human_age(r['idle']):<4} {r['state']}{tail}")
    return 0


def cmd_sweep(cfg: Config, argv: list[str]) -> int:
    """Cct sweep [--apply] [--json]: reap leaked dmypy daemons, test orphans, test tmux servers.

    Own uid, exact pids, age-gated; dry run unless --apply; every action goes to CCT_DIR/reaper.log.
    """
    import json as _json

    from cct import reaper, sweep

    opts, rest = _take_flags(argv, bools={"--apply": "apply", "--json": "json"})
    if rest:
        raise usage(f"cct sweep: unknown arg '{rest[0]}'")
    now = time.time()
    sockdir = f"/tmp/tmux-{os.getuid()}"  # noqa: S108 -- tmux's fixed socket dir
    rows = sweep.plan(cfg, sweep.scan(), now, sockdir=sockdir, tmux_alive=sweep.tmux_alive)
    done = sweep.apply(cfg, rows, now, sockdir=sockdir) if opts.get("apply") else []
    if opts.get("json"):
        res = {id(r): o for r, o in done}
        print(
            _json.dumps(
                [
                    {
                        "class": r.cls,
                        "pid": r.pid,
                        "age": int(r.age),
                        "head": r.head,
                        "result": res.get(id(r), "dry-run"),
                    }
                    for r in rows
                ]
            )
        )
        return 0
    res = {id(r): o for r, o in done}
    for r in rows:
        verb = res.get(id(r), "would reap")
        print(
            f"{verb:<10} {r.cls:<7} pid {r.pid:<8} age {reaper.human_age(r.age):<4} {r.head[:90]}"
        )
    counts = {c: sum(1 for r in rows if r.cls == c) for c in ("dmypy", "orphan", "tmux", "socket")}
    print(
        "sweep: "
        + ", ".join(f"{n} {c}" for c, n in counts.items())
        + ("" if opts.get("apply") else " (dry run; --apply to act)")
    )
    return 0


def cmd_budget(cfg: Config, argv: list[str]) -> int:
    """Cct budget [--json]: weekly quota % and agents over their daily cap (% only, warn-only)."""
    import json as _json

    from cct import budget

    opts, rest = _take_flags(argv, bools={"--json": "json"})
    if rest:
        raise usage(f"cct budget: unknown arg '{rest[0]}'")
    if not cfg.env.get("CCT_BURN_URL"):
        raise failed("cct budget: no exporter configured; set CCT_BURN_URL to its stats.json URL")
    stats = budget.fetch_stats(cfg)
    if stats is None:
        raise failed("cct budget: stats.json unreachable (needs tailnet access)")
    rep = budget.evaluate(cfg, stats)
    if opts.get("json"):
        print(_json.dumps(rep))
        return 0
    wk = rep["week"]
    now = "unknown (live feed offline)" if wk["pct"] is None else f"{wk['pct']:g}%"
    flag = "  WARNING" if wk["warn"] else ""
    print(f"weekly quota: {now} (warn at {wk['warn_at']:g}%){flag}")
    print(f"agents over {rep['day_cap']:g}%/day: " + ("" if rep["over"] else "none"))
    for r in rep["over"]:
        print(f"  {r['name']:<34} {r['pct_24h']:g}% of one {r['of']} limit (cap {r['cap']:g}%)")
    return 0


def cmd_monitor(cfg: Config, argv: list[str]) -> int:
    """Cct monitor [--auto] [--once] [--reap] [--dry] [--interval N].

    Watch live sessions; classify; (with --auto) nudge recoverable ones; reap
    long-idle claude sessions. Reaper: --reap enables killing, default 'dry'
    prints candidates only. CCT_REAP=off is the SOLE override that beats --reap
    (the env kill-switch always wins — an explicit notice is printed).
    """
    from cct import monitor

    auto = once = heal_dry = False
    interval = 30
    reap = None
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--auto":
            auto = True
        elif a == "--once":
            once = True
        elif a == "--reap":
            reap = "on"
        elif a == "--dry":
            reap = "dry"  # preview: print who WOULD be asked/reaped, send and kill nothing
        elif a == "--heal-dry":
            heal_dry = True
        elif a == "--interval" and i + 1 < len(argv):
            interval = _int_arg("monitor", "--interval", argv[i + 1])
            i += 1
        else:
            raise usage(f"cct monitor: unknown arg '{a}'")
        i += 1
    if heal_dry:  # one read-only pass: what a healer WOULD fix (cct/healer.py)
        from cct import healer

        return healer.run(cfg, World(cfg))
    return monitor.run(cfg, World(cfg), auto=auto, once=once, interval=interval, reap=reap)


def cmd_relocate(cfg: Config, argv: list[str]) -> int:
    """Dispatch relocation, including the recent transcript writer quiet window."""
    from .relocate import relocate

    argv = list(argv)
    recent_seconds = 120
    if "--recent-seconds" in argv:
        i = argv.index("--recent-seconds")
        if i + 1 >= len(argv):
            raise usage("cct relocate: --recent-seconds needs a positive number of seconds")
        recent_seconds = _int_arg("relocate", "--recent-seconds", argv[i + 1])
        del argv[i : i + 2]
    flags = {"--dry-run", "--restart-live"}
    paths = [a for a in argv if a not in flags]
    if len(paths) != 2 or any(a.startswith("--") for a in paths):
        raise usage(
            "cct: usage: cct relocate <old-dir> <new-dir> [--dry-run] [--restart-live] "
            "[--recent-seconds N]"
        )
    return relocate(
        cfg,
        World(cfg),
        *paths,
        dry_run="--dry-run" in argv,
        restart_live="--restart-live" in argv,
        recent_seconds=recent_seconds,
    )


def cmd_rename(cfg: Config, argv: list[str]) -> int:
    """Dispatch `cct rename <old> <new>`."""
    from cct.rename import rename_session

    dry = "--dry-run" in argv
    argv = [a for a in argv if a != "--dry-run"]
    if len(argv) != 2:
        raise usage("cct: usage: cct rename <old> <new> [--dry-run]")
    old = names.validate_name(names.slug(argv[0]))
    new = names.validate_name(names.slug(argv[1]))
    world = World(cfg)
    if dry:
        return rename_session(cfg, world, old, new, dry_run=True)
    rename_session(cfg, world, old, new)
    print(f"cct: renamed '{old}' → '{new}'", file=sys.stderr)
    return EXIT_OK


def _send_human_cli(
    cfg: Config, world: World, rest: list[str], *, high: bool, fyi: bool, origin: str = ""
) -> int:
    """SHV-2 (#44 human-send canon): the CHANNEL-LESS send-human/dm body.

    The whole rest is the message; to='human' (or 'projects' with --fyi).
    Deprecation window: an explicit channel positional still works-with-warn
    and MAPS ('projects' -> the FYI feed, anything else -> the human DM).
    'human'/'projects' are recognized as CANONICAL labels even when absent from
    cfg.channels (relay hops emit them). Removed with the window in the later
    cleanup pass.
    """
    from cct import messaging

    if not rest:
        raise usage(
            'cct: usage: cct send-human [--high] [--fyi] [--fast] [--file <path>] "<message>"'
        )
    known = messaging.human_channels(cfg)  # ONE membership test (shared with send()'s gate)
    if len(rest) >= 2 and names.slug(rest[0]) in known:
        ch = names.slug(rest[0])
        fyi = fyi or ch == "projects"
        rest = rest[1:]
        flag = "--fyi " if ch == "projects" else ""
        print(
            f"cct send-human: channel positional '{ch}' is deprecated — "
            f'use: cct send-human {flag}"<msg>"',
            file=sys.stderr,
        )
    msg = " ".join(rest)
    # #61: no relay hop and no notify hook any more. The bus row plus the typed inbox item
    # (`fyi`, read by the dash) ARE the delivery; the Telegram leg is gone.
    return messaging.send_human(cfg, world, msg, high=high, fyi=fyi, origin=origin)


def _body_from_file(path: str, rest: list[str], *, dm_only: bool) -> list[str]:
    """`rest` with the file's contents appended as the message body.

    WHY THE PARSER RESOLVES THIS INSTEAD OF cmd_send: appending the body to `rest` makes a
    --file send indistinguishable downstream from a typed one, so `cmd_send` and
    `_send_human_cli` need no new branch. That matters here specifically -- `_parse_send_flags`
    exists at all because `--fast` pushed `cmd_send` past the C901 ceiling of 12, so a feature
    that adds branches to the dispatch is the one shape this file cannot absorb.

    WHY THE FLAG EXISTS. A body passed as argv goes through the shell, and three agents on
    2026-10-20 had bodies silently mangled by it: backticks around a function name, a code
    phrase, and a flag name were COMMAND-SUBSTITUTED before cct ever saw them, so each message
    arrived with a hole where the phrase belonged. All three already held a
    no-backticks-in-send-bodies rule. The discipline is the half that failed, so this removes the
    shell from the path rather than asking anyone to remember it is there.

    REFUSALS, because a body is typed into someone else's pane and a wrong one cannot be recalled:
    a missing file, an UNREADABLE one, a body that is NOT UTF-8 TEXT, one carrying CONTROL
    CHARACTERS, an EMPTY or whitespace-only body (which would type a bare Enter), and a message
    given BOTH ways, which is ambiguous about which one the sender meant.
    """
    if not os.path.isfile(path):
        raise usage(f"cct send: --file: no such file: {path}")
    try:
        # newline="" keeps a LONE CR as the CR it is: text mode's universal newlines turned it into
        # "\n" BEFORE the control-character check, so --file delivered what argv refuses (M23 D14).
        # CRLF is still a plain line ending (Windows files), folded to "\n" here.
        with open(path, encoding="utf-8", newline="") as fh:
            body = fh.read().replace("\r\n", "\n")
    except UnicodeDecodeError as e:
        # A SEPARATE ARM BECAUSE UnicodeDecodeError IS A ValueError, NOT AN OSError, so the arm
        # below could never catch it and `cct send --file <a PNG>` raised an uncaught traceback
        # instead of a named refusal (cct-rev-lastact, 2026-10-20). The shape is ordinary rather
        # than contrived: the whole point of --file is that people point it at files, so a PDF,
        # an image, a .pyc or a BOM'd UTF-16 document all land right here.
        raise usage(
            f"cct send: --file: {path} is not UTF-8 text (byte {e.start}: {e.reason}). "
            f"A message body must be text -- this looks like a binary or non-UTF-8 file."
        ) from e
    except OSError as e:
        raise usage(f"cct send: --file: cannot read {path}: {e}") from e
    # TRAILING NEWLINES STRIPPED (measured): a file ends with "\n", which a TUI input line SUBMITS
    # during the paste, so the explicit Enter lands on an empty line and the turn cannot be proven
    # (rc 5 DELIVERED-UNCONFIRMED instead of 0). rstrip, not one char: "x\n\n\n" submits three
    # times.
    body = body.rstrip("\n")
    # CONTROL CHARACTERS REFUSED: valid UTF-8 is not typeable text (UTF-16LE without a BOM decodes
    # to "p\x00i\x00..." and passes the decode arm and the emptiness check). The check lives in
    # messaging (`refuse_control_chars`, every body passes it); this early call keeps the --file
    # wording.
    from cct.messaging import control_chars

    bad = control_chars(body)
    if bad:
        raise usage(
            f"cct send: --file: {path} contains control characters "
            f"({', '.join(hex(ord(c)) for c in bad)}). The body is pasted into the target's "
            f"pane, where these do not type as text. Tabs and newlines are fine."
        )
    if not body.strip():
        raise usage(
            f"cct send: --file: {path} is empty (or whitespace only). An empty body would "
            f"type a bare Enter into the target's pane."
        )
    want = 0 if dm_only else 1  # send-human takes no target; send takes exactly one
    if len(rest) > want:
        extra = " ".join(rest[want:])
        raise usage(
            f"cct send: a message was given BOTH ways -- --file {path} and the trailing "
            f"{extra!r}. Pass one or the other, never both."
        )
    return [*rest, body]


# The send flag tables are module level so SND-SYN can assert the synopsis invariant: every
# accepted flag not starting with `--_` (the internal convention) must appear in the verb's usage
# string. (`--file` once shipped in no help surface at all.)
SEND_BOOL_FLAGS = {
    "--high": "high",
    "--fast": "fast",
    "--on-wake": "on_wake",
    "--_no-attribution": "no_attribution",
}
SEND_VALUE_FLAGS = {
    "--from": "from_override",
    "--file": "body_file",
    "--as-worker-of": "worker_of",
    "--dedup-key": "dedup_key",
}
SEND_DM_ONLY_FLAGS = {"--fyi": "fyi"}


@dataclass(frozen=True)
class SendOpts:
    """The delivery options of one `cct send` / `send-human`, parsed once and passed down whole."""

    high: bool = False
    fast: bool = False  # BUSY-FAST: flag form of CCT_SEND_FAST (type into a cooking pane)
    on_wake: bool = False  # INB: park for a DORMANT target instead of reviving it
    # PST/F-HB: the heartbeat's named exception to the attribution stamp. Spelled internal
    # (`--_no-attribution`): cct's own plumbing. UNAUTHENTICATED until the identity unit, like
    # --from / CCT_SEND_ORIGIN, which is why it never crosses a host hop or the human feed.
    no_attribution: bool = False
    fyi: bool = False  # SHV-2: send-human --fyi routes to the projects/FYI feed
    from_override: str = ""  # RMT-11: a cross-host origin ('<session>@<host>')
    worker_of: str = ""  # --as-worker-of: local-only worker proof
    # the session `send --async` was run in, which its detached child can no longer see. Set by
    # cmd_send for that child only, never by a flag a caller can pass.
    tree: str = ""
    dedup_key: str | None = None  # --dedup-key: a retry is not typed twice (cct/sendkeys.py)


# send-human refuses, rather than drops, the options that mean nothing on the human feed (a file
# append plus a notify hook: no pane, no dormant agent, no attribution stamp to hide). Order is
# the order the checks run in. `from_override` and `high`/`fyi` are forwarded, not refused.
_DM_REFUSED = {
    "dedup_key": "cct send-human: --dedup-key is for agent sends only",
    "worker_of": "cct send-human: --as-worker-of is for local agent sends only",
    "tree": "cct send-human: the sending session is named by `cct send --async` only",
    "on_wake": (
        "cct send-human: --on-wake does not apply to the human feed — there is no "
        "agent to wake and nothing would ever drain it. Drop the flag, or send to an "
        "agent by name."
    ),
    "no_attribution": (
        "cct send-human: --_no-attribution does not apply to the human feed — the human "
        "needs to know who is talking."
    ),
    "fast": (
        "cct send-human: --fast does not apply to the human feed — there is no pane to "
        "type into and no queue verdict to prove, so there is nothing to skip waiting "
        "for. Drop the flag."
    ),
}


def _parse_send_flags(argv: list[str], *, dm_only: bool) -> tuple[SendOpts, list[str]]:
    """Parse delivery flags, explicit origin/worker parent, and positional arguments.

    TABLE-DRIVEN: the loop's branch count is constant, a new flag is a dict entry (SEND_*_FLAGS
    hold the SendOpts field names).
    """
    flags = dict(SEND_BOOL_FLAGS)
    if dm_only:  # SHV-2: --fyi exists only on the human feed
        flags.update(SEND_DM_ONLY_FLAGS)
    got: dict[str, Any] = {}
    rest = []
    opts_done = False
    i = 0
    while i < len(argv):
        a = argv[i]
        if not opts_done and a == "--":  # option terminator (RMT-09): the rest is verbatim
            opts_done = True
            i += 1
        elif not opts_done and a in flags:
            got[flags[a]] = True
            i += 1
        elif not opts_done and a == "--_tree":
            raise usage("cct send: --_tree is internal to `cct send --async`")
        elif not opts_done and a in SEND_VALUE_FLAGS:
            if i + 1 >= len(argv):
                raise usage(f"cct: {a} needs a value")
            got[SEND_VALUE_FLAGS[a]] = argv[i + 1]
            i += 2
        else:
            rest.append(a)
            i += 1
    if "worker_of" in got:
        names.validate_name(got["worker_of"], what="worker parent")
    body_file = got.pop("body_file", "")
    if body_file:
        rest = _body_from_file(body_file, rest, dm_only=dm_only)
    return SendOpts(**got), rest


def _cluster_reroute_once(
    cfg: Config, name: str, tried: str, rc: int, *, routed: bool
) -> str | None:
    """CLU U1: the host to retry a REFUSED routed hop on, or None to keep rc as it stands.

    THE ONE RETRY, and only for a hop THIS CODE chose off a cached slice. rc 3 is a refusal: the
    name is unknown there, or its session is busy. Only the first may be re-addressed, so
    `reroute_after_miss` asks the hosts again and raises when the refusing one still has the name
    and another has it too. rc 5 is the exact opposite -- the message may
    already sit in that pane, and a second hop would DOUBLE it. That is the rc-5 boundary:
    once the far end may have taken it, nothing re-sends. A host:name the USER typed is never
    re-addressed either; that is their address, not an inference of ours a refresh can correct.
    """
    if rc != EXIT_FAILED or not routed:
        return None
    from cct import cluster

    alt = cluster.reroute_after_miss(cfg, name, tried)
    if alt:
        print(
            f"cct send: {tried} REFUSED '{name}' (rc 3) and no longer lists it; {alt} does. "
            f"Retrying there once.",
            file=sys.stderr,
        )
    return alt


def _cluster_route_send_target(cfg: Config, world: World, target: str) -> tuple[str, bool]:
    """CLU U1: rewrite a bare name THIS HOST DOES NOT KNOW into host:name when a peer has it.

    Returns (target, routed). Rewriting rather than calling the remote transport from here is
    deliberate: the host:name branch in cmd_send already validates the remote name pre-ssh,
    stamps the RMT-11 origin, carries --on-wake and refuses --_no-attribution across a hop. A second
    path into the same transport is how exactly one of those guards goes missing.
    """
    if remote_sep(target):
        return target, False
    from cct import cluster, mapping

    local = names.slug(target)
    from cct import where

    rerouted = where.reroute(cfg, world, local)
    if rerouted:
        return rerouted, True
    mapping.refuse_archived(cfg, local)
    # The local authority, asked in the same two parts messaging.send asks it in: a record OR
    # a live pane. Not a third notion of "known here".
    if world.mapping(local) or world.has_live(local):
        return target, False
    host = None if where.already_routed(cfg) else cluster.route(cfg, local)
    if not host:
        return target, False
    print(
        f"cct send: '{local}' is not on this host; it is mapped on {host} — routing there.",
        file=sys.stderr,
    )
    return f"{host}:{local}", True


def _send_remote(
    cfg: Config,
    world: World,
    target: str,
    msg: str,
    *,
    opts: SendOpts,
    clu_routed: bool,
) -> int | None:
    """Remote dispatch only; None leaves the target on the local send path."""
    from cct import messaging, sendledger

    if remote_sep(target) and target not in cfg.channels:  # RMT-01: host:name | host@name
        from cct import remote

        parsed = remote.parse_addr(cfg, target)
        if parsed:
            if opts.worker_of:
                raise usage(
                    "cct send: --as-worker-of is local-only; worker proof cannot cross a host hop"
                )
            # C8 shadow-bridge: validate the remote name HERE, before ssh, so a
            # leading-dash / metachar name is refused rather than shipped. This is
            # what lets remote.send drop the rebuild-only `--` terminator safely —
            # RES-23 (no leading '-') is now enforced pre-ssh for remote targets too.
            names.validate_name(parsed[1], what="remote session name")
            # RMT-11: attribute the ORIGIN at the sending host (the remote's own send would re-tag
            # it '[from human-cli]'); addressing is the DEST (parsed[0]), origin is the SOURCE
            # (<session>@<host>). #46.1: the origin comes from THE resolved_sender ladder and is
            # validated here, before any ssh; a src already carrying @host passes through un-
            # suffixed.
            src = messaging.resolved_sender(cfg, world, opts.from_override)
            # the far side cannot see this process tree, so a contradicted name never crosses as
            # the origin: the real session does, and the claim is said in the body, which every
            # peer version shows
            real = messaging.behind_claim(cfg, world, src, tree=opts.tree)
            if real:
                src, msg = real, f"(sent as {src}) {msg}"
            origin = messaging.relay_origin(src, cfg.host_label)
            # --on-wake crosses the hop as a REAL flag with the same attribution as any relayed
            # send (`--from <session>@<host>`); the far side parks for a dormant target and a
            # peer that cannot is refused there (remote._send_cmd), never revived.
            if opts.no_attribution:
                # REFUSED, NOT DROPPED: `remote.send`'s surface is frozen (C8), so the flag could
                # only ride as an env prefix, which would carry an unauthenticated "do not stamp
                # me" across a host hop. Nothing needs it: the only producer is the heartbeat
                # beater, whose target is its own session.
                raise usage(
                    "cct send: --_no-attribution is local-only — it cannot cross a host hop "
                    f"(target '{target}'). The stamp is applied by the RECEIVING host, which "
                    "cannot authenticate the request to omit it."
                )
            sendledger.depart(cfg, f"{parsed[0]}:{parsed[1]}")  # it leaves with the hop
            rc = remote.send(
                cfg,
                parsed[0],
                parsed[1],
                msg,
                high=opts.high,
                from_origin=origin,
                fast=opts.fast,
                on_wake=opts.on_wake,
            )
            alt = _cluster_reroute_once(cfg, parsed[1], parsed[0], rc, routed=clu_routed)
            if alt:
                return remote.send(
                    cfg,
                    alt,
                    parsed[1],
                    msg,
                    high=opts.high,
                    from_origin=origin,
                    fast=opts.fast,
                    on_wake=opts.on_wake,
                )
            return rc
    return None


def cmd_send(cfg: Config, argv: list[str], *, dm_only: bool = False) -> int:
    """Cct send, behind the receiver-side DEDUPE of a replayed cross-host message (cct-15).

    A sender's network outbox replays under the SAME id (`CCT_SEND_ID`, the remote env prefix),
    possibly after an uncertain delivery; an id this host already Entered is answered with its
    recorded rc and NOT typed again. No id (every ordinary send) = the path below, unchanged.
    """
    from cct import sendasync, sendledger

    if not dm_only:  # #99: --async / --status / the detached child; send-human has no ledger
        mode, mid, argv = sendasync.take(argv)
        if mode == "async" and cfg.env.get("CCT_HEADLESS_AS"):
            raise usage("cct send: --async cannot carry CCT_HEADLESS_AS; send without --async")
        if mode == "async":
            return sendasync.launch(cfg, argv)
        if mode == "status":
            return sendasync.status(cfg, mid, argv)
        if mode == "child":
            tree, argv = sendasync.handed_tree(argv)
            return sendasync.run_child(
                cfg, mid, lambda: _cmd_send_dedup(cfg, argv, dm_only=False, tree=tree)
            )
        return sendasync.run_recorded(
            cfg, sendledger.plan(), lambda: _cmd_send_dedup(cfg, argv, dm_only=False)
        )
    return _cmd_send_dedup(cfg, argv, dm_only=dm_only)


def _cmd_send_dedup(cfg: Config, argv: list[str], *, dm_only: bool, tree: str = "") -> int:
    """The receiver-side dedupe half of cmd_send (split out so the ledger wraps it whole)."""
    from cct import netoutbox

    # only a RELAYED send (the hop sets CCT_ROUTED=1 with the id) is deduped; an id that merely
    # leaked into an agent's env (tmux global) has no hop behind it and must not eat its sends
    sid = cfg.env.get("CCT_SEND_ID", "") if cfg.env.get("CCT_ROUTED") == "1" else ""
    if not netoutbox.valid_id(sid):
        return _cmd_send(cfg, argv, dm_only=dm_only, tree=tree)
    with netoutbox.claim(cfg, sid) as (state, prior):
        if state != "new":
            why = (
                "was already delivered here"
                if state == "seen"
                else "was claimed here by a run that never finished (it may have been typed)"
            )
            print(
                f"cct send: message {sid[:8]} {why} (rc {prior}); duplicate replay NOT typed again",
                file=sys.stderr,
            )
            return prior
        rc = _cmd_send(cfg, argv, dm_only=dm_only, tree=tree)
        netoutbox.mark_seen(cfg, sid, rc)
        return rc


def _cmd_send(cfg: Config, argv: list[str], *, dm_only: bool = False, tree: str = "") -> int:
    """Cct send [--high] <target> <msg...>.

    dm/send-human are the channel-only forms (one mental model: send = deliver
    to anyone).
    """
    from cct import sendoutcome

    opts, rest = _parse_send_flags(argv, dm_only=dm_only)
    opts = replace(opts, tree=tree)
    from cct import headless

    # before a host hop, a park or a revive
    headless.refuse_unproven(cfg, other_claim=bool(opts.from_override or opts.worker_of))
    world = World(cfg)
    if dm_only:
        for field, why in _DM_REFUSED.items():
            if getattr(opts, field):
                raise usage(why)
        return _send_human_cli(
            cfg, world, rest, high=opts.high, fyi=opts.fyi, origin=opts.from_override
        )
    if len(rest) < 2:
        raise usage(
            "cct: usage: cct send [--high] [--fast] [--on-wake] [--from <session>[@host]] "
            "[--file <path>] [--as-worker-of <parent>] [--dedup-key <k>] <name|host:name> <message>"
        )
    target, msg = rest[0], " ".join(rest[1:])
    if names.slug(target) in cfg.channels:
        # CHANNEL-REFUSAL (#44 human-send canon; incident 2026-07-28): on a host
        # where a ssh-alias doubles as a channel name, `cct send user <msg>` (an
        # agent that meant host:name and dropped the ':name') would silently DM
        # the human. Reaching a HUMAN channel must be a conscious verb — plain
        # `send` refuses BEFORE any delivery/bus write; send-human/dm still work.
        raise CctError(
            f"cct send: '{target}' is a human channel — use: cct send-human \"<msg>\"",
            EXIT_BLOCKED,
        )
    # M24: every send that does not deliver leaves one sender-side bus row (see sendoutcome)
    started = time.time()
    try:
        rc, duplicate = _send_keyed(cfg, world, target, msg, opts=opts)
    except CctError as e:
        said = str(getattr(e, "brief", e))  # never the suggestions: they were for this caller
        sendoutcome.record(cfg, world, target, e.exit_code, said, started, opts.from_override)
        raise
    if not duplicate:  # the attempt that typed (or failed to) already left its row
        sendoutcome.record(cfg, world, target, rc, "", started, opts.from_override)
    return rc


def _unstamped_body(cfg: Config, world: World, target: str, msg: str) -> str:
    """The body `--_no-attribution` may type: a heartbeat tick into the caller's own session.

    An unstamped line reads as typed by the person at that pane, so the flag licenses exactly the
    one shape it exists for, and no line of the tick can pass for another sender's header.
    """
    from cct import messaging, provenance

    if not msg.startswith("[heartbeat] "):
        raise usage(
            "cct send: --_no-attribution is only for a heartbeat tick ('[heartbeat] ...'); an "
            "ordinary message always says who sent it"
        )
    real = provenance.tree_name(cfg, world)
    if real and real != names.slug(target):
        raise usage(
            f"cct send: --_no-attribution only reaches the caller's own session: this is "
            f"'{real}', not '{target}'"
        )
    return messaging._one_header(msg)  # noqa: SLF001 -- the one header rule


def _send_keyed(
    cfg: Config, world: World, target: str, msg: str, *, opts: SendOpts
) -> tuple[int, bool]:
    """The send behind its `--dedup-key` -> (rc, True when an earlier send already covers it)."""

    def run() -> int:
        return _send_routed(cfg, world, target, msg, opts=opts)

    if opts.dedup_key is None:
        return run(), False
    from cct import sendkeys

    return sendkeys.once(
        cfg,
        run,
        sender=sendkeys.owner(cfg, world, opts.from_override, opts.tree),
        key=opts.dedup_key,
        target=target,
        msg=msg,
    )


def _heartbeat_inbound(cfg: Config, rc: int, target: str, no_attribution: bool) -> None:
    """Restart the agent's heartbeat tick count after a real message reached it.

    The beater itself sends with --_no-attribution, so its ticks never reset the count.
    """
    if rc in (0, EXIT_UNCONFIRMED) and not no_attribution:
        from cct import heartbeat

        with errlog.swallow(cfg, "cli", "heartbeat inbound note failed"):
            heartbeat.note_inbound(cfg, target)


def _send_routed(cfg: Config, world: World, target: str, msg: str, *, opts: SendOpts) -> int:
    """The body of `cct send <target> <msg>`: channel refusal, cluster route, remote hop, local."""
    # CLU U1: a bare name THIS HOST DOES NOT KNOW, which a peer does, is the universal-name
    # case. It REWRITES the target to host:name instead of calling the remote transport from
    # here, because the branch below already validates the remote name pre-ssh, stamps the
    # RMT-11 origin, and refuses --on-wake/--_no-attribution across a hop. A second path to
    # the same transport is how exactly one of those guards goes missing.
    from cct import ledger, mapping, messaging, reaper, remote

    typed, target = target, remote.strip_self(cfg, target)
    clu_routed = False
    if target == typed:
        target, clu_routed = _cluster_route_send_target(cfg, world, target)
    else:  # `<this-host>:name` is the one HERE: never ssh to self, never a namesake elsewhere
        mapping.refuse_archived(cfg, names.slug(target))
    remote_rc = _send_remote(cfg, world, target, msg, opts=opts, clu_routed=clu_routed)
    if remote_rc is not None:
        return remote_rc
    if ":" not in target and "@" not in target and names.slug(target) != reaper.REAPER_TARGET:
        namehint.check_typed(cfg, world, "send", target)
    if opts.no_attribution and not opts.worker_of:  # with a worker, `send` refuses the pair
        msg = _unstamped_body(cfg, world, target, msg)
    # F1b: minted at CLI entry (see cmd_send_human). The remote hop deliberately does NOT
    # carry it yet — threading a txn over ssh needs F2's _txn_supported version gate, and an
    # old peer would read `--txn` as a session name.
    try:
        with lifecycle.ps_snapshot():  # M19 #2: one `ps -e` scan for the whole send
            rc = messaging.send(
                cfg,
                world,
                target,
                msg,
                high=opts.high,
                from_override=opts.from_override,
                txn=ledger.mint_txn(),
                fast=opts.fast,
                on_wake=opts.on_wake,
                attribute=not opts.no_attribution,
                worker_of=opts.worker_of,
                tree=opts.tree,
            )
            _heartbeat_inbound(cfg, rc, target, opts.no_attribution)
            return rc
    finally:
        # review3 #3: say so when an earlier QUEUED send was dropped. AFTER the caller's own send
        # (Fable 4 #9): the sweep's tmux captures and nested notices no longer delay it, and the
        # residue guard has by construction read the box and journal before any sweep.
        with errlog.swallow(cfg, "cli", "queued-send sweep after a send failed"):
            queuewatch.sweep(cfg)


# --effort's accepted values. REFUSED-NOT-COERCED, and the error NAMES the set: an effort typo
# that silently became a default would change how the model thinks with nothing on screen saying
# so, which is the class of failure this unit exists to make impossible on its face.
EFFORT_VALUES = ("low", "medium", "high", "xhigh", "max", "ultra")


def parse_spawn_args(argv: list[str]) -> SpawnArgs:
    """Parse spawn flags/positionals into a SpawnArgs (unknown flag = hard error)."""
    sa = SpawnArgs()
    # `--engine-arg=--x=y` is the two words `--engine-arg`, `--x=y`
    argv = [w for a in argv for w in (a.split("=", 1) if a.startswith("--engine-arg=") else [a])]
    i = 0
    while i < len(argv):
        a = argv[i]
        if a in _FLAGS_WITH_VALUE:
            if i + 1 >= len(argv):
                raise usage(f"cct: flag {a} needs a value")
            setattr(sa, _FLAGS_WITH_VALUE[a], argv[i + 1])
            i += 2
        elif a in _BOOL_FLAGS:
            setattr(sa, _BOOL_FLAGS[a], True)
            if a == "--force-new-identity":
                sa.force_new = True  # it is `--new` with the archived-name refusal lifted
            i += 1
        elif a in _PTY_FLAGS:
            sa.pty = _PTY_FLAGS[a]
            i += 1
        elif a == "--local":
            sa.host = HOST_HERE
            i += 1
        elif a == "--tag":
            if i + 1 >= len(argv):
                raise usage("cct: flag --tag needs a value")
            sa.tags.append(argv[i + 1])
            i += 2
        elif a.startswith("-") and a != "-":
            # RES-20: an unknown flag must NEVER fall through to the resolver
            # (the --help-spawned-a-session bug class).
            raise usage(f"cct: unknown flag '{a}' (see cct --help)")
        else:
            sa.positionals.append(a)
            i += 1
    # VALIDATED AT PARSE TIME, before any tmux or mapping work: a bad value must cost nothing but
    # the error, and the message names the whole accepted set so the operator does not have to
    # guess which spelling was wrong.
    if sa.effort and sa.effort not in EFFORT_VALUES:
        raise usage(f"cct: --effort '{sa.effort}' is not one of: {', '.join(EFFORT_VALUES)}")
    return sa


def cmd_uninstall(cfg: Config, argv: list[str]) -> int:
    """Dispatch `cct uninstall`: take cct off this account, data kept."""
    from cct import uninstall

    return uninstall.command(cfg, argv)


def cmd_init(cfg: Config, argv: list[str]) -> int:
    """Dispatch `cct init`: first-run setup of this host."""
    from cct import initcmd

    return initcmd.init(cfg, argv)


def cmd_selfcheck(cfg: Config, argv: list[str]) -> int:
    """Dispatch `cct selfcheck`: the install round trip with the fake engine."""
    from cct import selfcheck

    return selfcheck.selfcheck(cfg, argv)


def cmd_plugins(cfg: Config, argv: list[str]) -> int:
    """Dispatch `cct plugins`: list, or check one plugin's requirements (read-only)."""
    from . import plugins

    return plugins.command(cfg, argv)


def cmd_plugin(cfg: Config, argv: list[str]) -> int:
    """Dispatch `cct plugin list|info`: what plugins and bundles declare (read-only)."""
    from . import pluginhub

    return pluginhub.command(cfg, argv)


def cmd_doctor(cfg: Config, argv: list[str]) -> int:
    """Dispatch `cct doctor`: the read-only host checks."""
    from cct import initcmd

    return initcmd.doctor(cfg, argv)


def cmd_roles(cfg: Config, argv: list[str]) -> int:
    """Dispatch `cct roles`: the spawn role profiles and their docs."""
    if argv:
        raise usage("cct: usage: cct roles")
    from cct import roles

    return roles.show(cfg, sys.stdout)


def cmd_engine_args(cfg: Config, argv: list[str]) -> int:
    """Dispatch `cct engine-args <name> [--set F | --clear]`: an agent's engine flags."""
    from cct import engineargs

    return engineargs.command(cfg, World(cfg), argv, sys.stdout)


def cmd_role(cfg: Config, argv: list[str]) -> int:
    """Dispatch `cct role <name> [<role>] [--no-tell]`: an agent's role, changed in place."""
    from cct import roles

    rest = [a for a in argv if a != "--no-tell"]
    if len(rest) not in (1, 2) or any(a.startswith("-") for a in rest):
        raise usage("cct: usage: cct role <name> [<role>] [--no-tell]")
    return roles.change(cfg, World(cfg), *rest, tell=rest == argv, out=sys.stdout)


HOST_HERE = "here"  # `--host here` / `--local`: spawn on THIS host whatever the default is
HOST_AUTO = "auto"  # `--host auto` with --new: the awake host with the most headroom


def _auto_host(cfg: Config, sa: SpawnArgs) -> str:
    """`sa.host`, with `--host auto` resolved to a registered alias or HOST_HERE (new agents)."""
    if sa.host != HOST_AUTO:
        return sa.host
    from cct import hostload

    if not sa.force_new:
        raise usage(
            "cct: --host auto places a NEW agent: add --new (an existing agent stays on its host)"
        )
    return hostload.pick(cfg)


def _route_default_host(
    cfg: Config, world: World, sa: SpawnArgs, res: Resolution, argv: list[str]
) -> int | None:
    """The default-host hop for a NEW agent (None: spawn here)."""
    host = default_host(cfg, world, sa, res.name) if res.mode == "fresh" else ""
    if not host:
        return None
    print(f"cct: new agent '{res.name}' goes to the default host {host}", file=sys.stderr)
    return _spawn_remote(cfg, host, sa, argv)


def _spawn_remote(cfg: Config, host: str, sa: SpawnArgs, argv: list[str]) -> int:
    """Spawn on `host` (detached, over ssh) with the caller's own flags, then attach if asked.

    The host flags are dropped and the hop is marked routed, so the far side spawns THERE
    whatever its own CCT_SPAWN_HOST says. `--detach` is forced: the far spawn has no terminal
    of ours. An interactive caller is then attached like `cct host:name`.
    """
    from cct import remote

    args: list[str] = []
    skip = False
    for a in argv:
        if skip:
            skip = False
        elif a == "--host":
            skip = True
        elif a != "--local":
            args.append(a)
    if not (sa.detach or "--detach" in args or "-d" in args):
        args.append("--detach")
    print(f"cct: spawning on host {host}", file=sys.stderr)
    rc = remote.spawn_hop(cfg, host, args, env=remote.ROUTED_ENV)
    if rc != EXIT_OK or sa.detach or not sys.stdin.isatty() or not sa.positionals:
        return rc
    return remote.attach(
        cfg, host, names.slug(sa.positionals[0]), **({"pty": sa.pty} if sa.pty is not None else {})
    )


def _record_ttl(cfg: Config, world: World, name: str, sa: SpawnArgs, secs: float | None) -> None:
    """cct-ident: stamp a TTL on a test/sandbox spawn (real agents get none)."""
    if secs is None:
        return
    why = "--ttl" if sa.ttl else "--test" if sa.test else "test-name"
    m = world.mapping(name) or {}
    ident = str(m.get("cct_uuid") or "")
    ttl_mod.record(cfg, name, str(m.get("uuid") or ""), secs, why, ident=ident)
    print(
        f"cct: '{name}' has a TTL of {secs:.0f}s ({why}); it is reaped when it expires",
        file=sys.stderr,
    )


def _is_hop(cfg: Config) -> bool:
    """True when a cct hop started this process (CCT_ROUTED): no second routing decision."""
    from cct import where

    return where.already_routed(cfg)


def _spawn_on_peer(cfg: Config, world: World, sa: SpawnArgs) -> int | None:
    """WHERE-RULE routing for a bare name; an exit code = handled here, None = not.

    Live anywhere beats a dormant record; an archived-here name a peer has goes there (cct-21).
    Decided BEFORE resolve(), whose refuse_archived and local-record arms would otherwise
    answer for a name that lives elsewhere.
    """
    from cct import remote, where

    n = names.slug(sa.positionals[0])
    w = where.locate(cfg, world, n)
    if w.kind != "peer":
        return None
    print(f"cct: '{n}' is {w.why}; going there.", file=sys.stderr)
    if sa.detach:
        print(f"cct: attach it with: cct {w.host}:{n}", file=sys.stderr)
        return EXIT_OK
    return remote.attach(cfg, w.host, n)  # ssh runs as a child; its exit code is ours


def _attach_addr(cfg: Config, sa: SpawnArgs) -> int | None:
    """RMT-02: `cct host:name` -> ssh -t attach to the remote session; its exit code, or None."""
    if len(sa.positionals) != 1 or not remote_sep(sa.positionals[0]):
        return None
    from cct import remote

    own = remote.strip_self(cfg, sa.positionals[0])
    if own != sa.positionals[0]:  # `<this-host>:name`: the one here, never a namesake elsewhere
        sa.positionals[0], sa.host = own, HOST_HERE
        return None
    parsed = remote.parse_addr(cfg, sa.positionals[0])
    if not parsed:
        return None
    return remote.attach(
        cfg, parsed[0], parsed[1], **({"pty": sa.pty} if sa.pty is not None else {})
    )


def _route_mapped_peer(cfg: Config, sa: SpawnArgs, res: Resolution) -> int | None:
    """CLU U1: a bare name that resolves to a fresh session here but is mapped on a peer.

    Returns the exit code (detach, or the attach's own) when it went there, None when not.
    """
    if not (res.mode == "fresh" and _bare_name_invocation(sa) and not _is_hop(cfg)):
        return None
    from cct import cluster, remote

    host = cluster.route(cfg, res.name)
    if not host:
        return None
    print(
        f"cct: '{res.name}' is not on this host; it is mapped on {host} — "
        f"going there. (To make a LOCAL session of that name instead: "
        f"cct --new {res.name})",
        file=sys.stderr,
    )
    if sa.detach:
        print(f"cct: attach it with: cct {host}:{res.name}", file=sys.stderr)
        return EXIT_OK
    return remote.attach(cfg, host, res.name)  # ssh child; its exit code is ours


def _preflight_or_route(cfg: Config, world: World, sa: SpawnArgs, res: Resolution) -> int | None:
    """`--would-accept` (the `cct move` preflight): resolve's guards + the fleet's, no spawn."""
    if sa.would_accept and res.mode == "attach":  # a live NAME here: a move would claim it
        raise CctError(
            f"cct: '{res.name}' is already live on this host; a move would claim it "
            f"(nothing was touched)",
            EXIT_BLOCKED,
        )
    if sa.would_accept:
        lifecycle.judge_preflight(cfg, world, res, sa)
        print(f"cct: ok — '{res.name}' would be accepted here ({res.mode})", file=sys.stderr)
        return EXIT_OK
    return _route_mapped_peer(cfg, sa, res)


def _resolve_burying_dead(cfg: Config, world: World, sa: SpawnArgs) -> Resolution:
    """`resolve`, but a cell pane kept dead by remain-on-exit is buried first and the name revived.

    Without this `cct <name>` would "attach" to a pane whose engine already exited.
    """
    res = resolve(cfg, world, sa)
    if res.mode == "attach" and not sa.would_accept:
        from . import panegone

        if panegone.bury(cfg, world, res.name):
            res = resolve(cfg, world, sa)
    return res


def cmd_spawn(cfg: Config, argv: list[str]) -> int:
    """Resolve a bare invocation and attach/resume/spawn the session."""
    sa = parse_spawn_args(argv)
    if cfg.env.get("CCT_ATTACH_ONLY") == "1":  # a reconnect: nothing below may run
        return _attach_again(cfg, sa)
    return _spawn_or_attach(cfg, sa, argv)


def _spawn_or_attach(cfg: Config, sa: SpawnArgs, argv: list[str]) -> int:
    from cct import reattach, roles

    roles.validate(cfg, sa.role)
    _apply_worktree(sa)  # local only: refused with `--host auto`, before any host is asked
    sa.host = _auto_host(cfg, sa)
    rc = _attach_addr(cfg, sa)  # ssh runs as a child; its exit code is ours
    if rc is None and sa.host != HOST_HERE and (sa.host or "--host" in argv):
        from cct import remote

        sa.host = remote.spawn_target(cfg, sa.host) or HOST_HERE
        if sa.host != HOST_HERE:  # explicit --host: no local resolution
            rc = _spawn_remote(cfg, sa.host, sa, argv)
    if rc is not None:
        return rc
    # #48a (#50-B): a HEADLESS invocation (agent-driven, no tty on stdin) can
    # never usefully exec `tmux attach` — imply --detach on the spawn AND
    # attach paths so the caller gets a positive confirmation + rc 0 instead
    # of a wedged/failed attach.
    if not sa.detach and not sys.stdin.isatty():
        sa.detach = True
        print("cct: headless (no tty) — implying --detach", file=sys.stderr)
    world = World(cfg)
    if _bare_name_invocation(sa):
        rc = _spawn_on_peer(cfg, world, sa)
        if rc is not None:
            return rc
    res = _resolve_burying_dead(cfg, world, sa)
    for n in res.notes:
        print(n, file=sys.stderr)
    rc = _preflight_or_route(cfg, world, sa, res)
    if rc is None:
        rc = _route_default_host(cfg, world, sa, res, argv)
    if rc is not None:
        return rc
    joined = res.mode != "attach" and _spawn_one(cfg, world, sa, res)  # True: a rival won
    reattach.remember(cfg, res.name)  # a remote attach: WHICH session a reconnect may rejoin
    if res.mode == "attach" or joined:
        return _attach_live(world, sa, res.name, joined=joined)
    if sa.detach:
        # a codex model the account cannot use only shows on the first turn: wait for it
        return _spawned_detached(cfg, world, sa, res.name)
    world.tmux.attach(res.name)
    return EXIT_OK


def _apply_worktree(sa: SpawnArgs) -> None:
    """`--worktree`: make the agent's worktree + branch and spawn inside it (opt-in, NEW agents)."""
    if sa.base and not sa.worktree:
        raise usage("cct: --base only goes with --worktree")
    if not sa.worktree:
        return
    if not sa.force_new or len(sa.positionals) != 1 or (sa.host and sa.host != HOST_HERE):
        raise usage("cct: usage: cct <name> --new --worktree [--base <ref>]  (local, new agent)")
    if sa.would_accept:
        return
    from cct import worktree

    sa.cwd = worktree.create(sa.cwd or os.getcwd(), names.slug(sa.positionals[0]), sa.base)
    sa.worktree = False
    sa.host = HOST_HERE  # it exists on this host only: never on to CCT_SPAWN_HOST


def cmd_worktree_clean(cfg: Config, argv: list[str]) -> int:
    """Dispatch `cct worktree-clean <name> [--base <ref>] [--cwd <repo>]`."""
    opts = {"--base": "", "--cwd": ""}
    rest: list[str] = []
    i = 0
    while i < len(argv):
        if argv[i] in opts and i + 1 < len(argv):
            opts[argv[i]] = argv[i + 1]
            i += 2
        else:
            rest.append(argv[i])
            i += 1
    if len(rest) != 1 or rest[0].startswith("-"):
        raise usage("cct: usage: cct worktree-clean <name> [--base <ref>] [--cwd <repo>]")
    from cct import worktree

    name = names.slug(rest[0])
    moved = worktree.clean(
        opts["--cwd"] or os.getcwd(), name, opts["--base"], World(cfg).has_live(name)
    )
    print(f"cct: moved the worktree of '{name}' to {moved} (branch kept; nothing deleted)")
    return EXIT_OK


def _attach_again(cfg: Config, sa: SpawnArgs) -> int:
    """A remote attach whose link dropped: the same session, or say why not. Never a spawn."""
    from cct import reattach

    if len(sa.positionals) != 1:
        raise usage("cct: CCT_ATTACH_ONLY takes exactly one session name")
    world, name = World(cfg), names.slug(sa.positionals[0])
    why = reattach.gone_reason(world.tmux, name)
    if why:
        print(f"cct: {why}", file=sys.stderr)
        return EXIT_BLOCKED
    world.tmux.attach(name)
    return EXIT_OK


def _spawned_detached(cfg: Config, world: World, sa: SpawnArgs, name: str) -> int:
    """Report a detached spawn; a codex one with a brief first waits for its first turn.

    A codex model the account cannot use only shows there, so "up" alone would be a false success.
    """
    if sa.brief and (world.mapping(name) or {}).get("engine") == "codex":
        why = codexstart.await_verdict(cfg, name, lifecycle.titler_of(name))
        if why:
            print(f"cct: {why}", file=sys.stderr)
            return EXIT_FAILED
    print(f"cct: '{name}' up (detached). Attach: cct {name}", file=sys.stderr)
    return EXIT_OK


def _spawn_one(cfg: Config, world: World, sa: SpawnArgs, res: Resolution) -> bool:
    """Bring `res.name` up under its spawn lock (W9); True when a rival already had (join it).

    One spawn of a NAME at a time, from the liveness decision to the new-session: a rival spawn
    or wake that got there first while we waited for the lock is joined, never duplicated.
    """
    from cct import autorevive

    with spawnlock.spawn_lock(cfg, res.name):
        if world.has_live(res.name):
            return True
        # a bad --ttl refuses BEFORE spawning. The test-NAME rule is for a fresh spawn only: a
        # name with a mapping is a real agent being resumed, never a throwaway to time-box.
        fresh = res.mode == "fresh" and world.mapping(res.name) is None
        secs = ttl_mod.effective(cfg, res.name, sa.ttl, sa.test, fresh=fresh)
        lifecycle.create_session(cfg, world, res, sa)
        autorevive.person_started(cfg, world, res.name)
        if secs is None and res.mode == "fresh" and not res.uuid:
            ttl_mod.forget(cfg, res.name)  # W1: a new agent never inherits the old one's TTL
        _record_ttl(cfg, world, res.name, sa, secs)
    return False


def _attach_live(world: World, sa: SpawnArgs, name: str, *, joined: bool = False) -> int:
    """The session is live (already, or a rival just made it): say so, or attach to it.

    `joined` = a rival spawn or wake won the race: this spawn's --brief was never typed, say so.
    """
    if joined and sa.brief:
        print(
            f"cct: '{name}' was brought up by another spawn or wake first; your --brief was NOT "
            f"typed. Send it: cct send {name} ...",
            file=sys.stderr,
        )
        return EXIT_UNCONFIRMED
    if sa.detach:
        print(f"cct: '{name}' is live (attach: cct {name})", file=sys.stderr)
    else:
        world.tmux.attach(name)  # exec, does not return
    return EXIT_OK


def cmd_yolo(cfg: Config, argv: list[str]) -> int:
    """Dispatch `cct yolo forever|off|status`; `forever` lowers a protection: human only."""
    mode = argv[0] if argv else "status"
    path = lifecycle.yolo_state_path(cfg)
    if mode == "forever":
        from cct import isolation

        lowers = ["turns the permission prompts off for every new spawn"]
        isolation.gate(cfg, "this host", "yolo", "forever", lowers, cmd="cct yolo forever")
        cfg.ensure_dirs()
        # ATOMIC (RMW): `open(path, "w")` truncates first, so a reader (every spawn checks
        # yolo_forever) between the truncate and the write saw an EMPTY file -- clean OFF --
        # and a crash there left it that way. Write beside, then replace.
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(tmp, "w") as fh:
            fh.write("forever\n")
        os.replace(tmp, path)
        print(
            "cct: yolo FOREVER — every spawn now passes the engine's "
            "skip-permissions flags. Undo: cct yolo off",
            file=sys.stderr,
        )
        return EXIT_OK
    if mode == "off":
        with contextlib.suppress(FileNotFoundError):
            os.unlink(path)
        print("cct: yolo off — spawns launch plain unless --yolo is given", file=sys.stderr)
        return EXIT_OK
    if mode == "status":
        print("forever" if lifecycle.yolo_forever(cfg) else "off")
        return EXIT_OK
    raise usage("cct: usage: cct yolo forever|off|status")


def cmd_kill(cfg: Config, argv: list[str]) -> int:
    """Dispatch `cct kill <name>` (kill the tmux host, keep the mapping)."""
    argv = [a for a in argv if a != "--"]  # tolerate RMT-9 option terminator
    dry = "--dry-run" in argv
    argv = [a for a in argv if a != "--dry-run"]
    if not argv:
        raise usage(
            "cct: usage: cct kill <name> [--dry-run]  (kills the tmux host; the "
            "mapping stays — resume with `cct <name>`)"
        )
    rc, name = _relay(
        cfg,
        argv[0],
        _as_typed(cfg, "kill", lambda t: names.validate_name(names.slug(t))),
        "kill",
        *(["--dry-run"] if dry else []),
        "--",
        "{}",
    )
    if rc is not None:
        return rc
    if dry:
        return lifecycle.kill(cfg, World(cfg), name, dry_run=True)
    return lifecycle.kill(cfg, World(cfg), name)


def _take_wait_idle(argv: list[str]) -> tuple[float | None, list[str]]:
    """`--wait-idle` / `--wait-idle=SECONDS` -> (cap seconds | None, argv without it)."""
    from cct import move

    cap: float | None = None
    rest: list[str] = []
    for a in argv:
        if a == "--wait-idle":
            cap = move.IDLE_WAIT_DEFAULT
        elif a.startswith("--wait-idle="):
            try:
                cap = float(a.split("=", 1)[1])
            except ValueError:
                cap = -1.0
            if cap <= 0:
                raise usage(f"cct move: {a} wants a positive number of seconds")
        else:
            rest.append(a)
    return cap, rest


def cmd_teleport(cfg: Config, argv: list[str]) -> int:
    """Dispatch `cct teleport <name> <host>` / `cct teleport <name> --back`."""
    from cct import teleport

    opts, rest = _take_flags(
        argv,
        {"--to-cwd": "to_cwd", "--session": "session", "--cwd": "cwd"},
        {
            "--apply": "apply",
            "--force": "force",
            "--desktop": "desktop",
            "--back": "back",
            "--merge": "merge",
            "--no-cwd": "no_cwd",
            "--big": "big",
        },
    )
    is_back = bool(opts.pop("back", False))
    if len(rest) != (1 if is_back else 2) or (is_back and set(opts) - {"apply"}):
        raise usage(
            "cct: usage: cct teleport <name> <host> [--apply] [--force] [--desktop] [--no-cwd] "
            "[--session <id> [--cwd <abs path>]] [--to-cwd <abs path>] [--merge] [--big] | "
            "cct teleport <name> --back [--apply]"
        )
    name = names.validate_name(names.slug(rest[0]))
    if is_back:
        return teleport.back(cfg, World(cfg), name, apply=bool(opts.get("apply")))
    return teleport.run(cfg, World(cfg), name, rest[1], **opts)


def cmd_move(cfg: Config, argv: list[str]) -> int:
    """Dispatch `cct move <name> <host> | --many a,b,c <host> | --fleet <f> <host> [flags]`."""
    from cct import move

    wait_idle, argv = _take_wait_idle(argv)
    opts, rest = _take_flags(
        argv,
        {
            "--many": "many",
            "--exclude": "exclude",
            "--to-cwd": "to_cwd",
            "--fleet": "fleet",
            "--cwd-map": "cwd_map",
            "--set-fleet": "set_fleet",
        },
        {
            "--apply": "apply",
            "--force": "force",
            "--yolo": "yolo",
            "--merge": "merge",
            "--no-copy": "no_copy",
            "--mark": "mark",
            "--dormant": "dormant",
            "--big": "big",
            "--force-preflight": "force_preflight",
        },
        multi=("exclude", "cwd_map"),
    )
    usage_msg = (
        "cct: usage: cct move <name> <host> | --many a,b,c <host> | --fleet <fleet> <host> "
        "[--apply] [--force] [--yolo] [--wait-idle[=SECONDS]] [--mark] [--big] "
        "[--force-preflight] [--dormant] [--set-fleet <fleet>] [--exclude <pattern>]... "
        "[--merge | --no-copy | --to-cwd <abs path> | --cwd-map name=<abs path>...]"
    )
    many = [n for n in str(opts.get("many", "")).split(",") if n]
    sel = ("many" in opts) + ("fleet" in opts)
    if sel > 1 or len(rest) != (1 if sel else 2) or ("many" in opts and not many):
        raise usage(usage_msg)
    if "fleet" in opts:
        targets = move.fleet_members(cfg, names.validate_name(names.slug(str(opts["fleet"]))))
    else:
        targets = [names.validate_name(names.slug(n)) for n in (many or rest[:1])]
    return move.run(
        cfg,
        World(cfg),
        targets,
        rest[-1],
        apply=bool(opts.get("apply")),
        force=bool(opts.get("force")),
        yolo=bool(opts.get("yolo")),
        exclude=tuple(opts.get("exclude", ())),
        merge=bool(opts.get("merge")),
        no_copy=bool(opts.get("no_copy")),
        to_cwd=str(opts.get("to_cwd", "")),
        cwd_map=move.parse_cwd_map(list(opts.get("cwd_map", ())), targets),
        wait_idle=wait_idle,
        mark=bool(opts.get("mark")),
        dormant=bool(opts.get("dormant")),
        set_fleet=str(opts.get("set_fleet", "")),
        big=bool(opts.get("big")),
        force_preflight=bool(opts.get("force_preflight")),
    )


def cmd_who(cfg: Config, argv: list[str]) -> int:
    """Dispatch `cct who [target] [--tag t] [--host h] [--json]`."""
    from cct import callview, fleet

    opts, rest = _take_flags(
        argv, {"--tag": "tag", "--host": "host"}, {"--json": "as_json"}, multi=("tag",)
    )
    target = None
    for a in rest:
        if a.startswith("-") and a not in ("-", "--"):
            # CLI-HARDEN c: an unknown flag (or a --tag/--host missing its value) is a LOUD
            # error, never silently swallowed as the target.
            raise usage(f"cct who: unknown or malformed flag '{a}' (see cct --help)")
        target = a
    if callview.on_call(cfg):
        if opts.get("host"):  # the other computer would answer without this filter
            raise usage("cct who: another computer's agents are not listed on a call")
        as_json = bool(opts.get("as_json"))
        return callview.who(cfg, World(cfg), target, opts.get("tag") or None, as_json=as_json)
    if opts.get("host"):
        from cct import remote

        relay = ["who"] + ([target] if target else []) + ["--json"] * bool(opts.get("as_json"))
        for t in opts.get("tag") or []:
            relay += ["--tag", t]
        return remote.simple(cfg, opts["host"], relay)
    return fleet.who(
        cfg, World(cfg), target, tag=opts.get("tag") or None, as_json=opts.get("as_json", False)
    )


def cmd_grid(cfg: Config, argv: list[str]) -> int:
    """Dispatch `cct grid <fleet>`."""
    from cct import fleet

    if not argv:
        raise usage("cct: usage: cct grid <fleet>")
    return fleet.grid(cfg, World(cfg), argv[0])


def cmd_adopt(cfg: Config, argv: list[str]) -> int:
    """Dispatch `cct adopt [<uuid|title> --as <name> [--i-quit-it]]`."""
    from cct import adopt as adopt_mod

    if not argv:
        return adopt_mod.list_unmanaged(cfg, sys.stdout)
    mine = argv[0] == "--self"
    target = argv[0]
    as_name = fleet = ""
    quit_it = False
    rest = argv[1:]
    while rest:
        if mine and rest[0] == "--fleet" and len(rest) > 1:
            fleet, rest = rest[1], rest[2:]
        elif rest[0] == "--as" and len(rest) > 1:
            as_name, rest = rest[1], rest[2:]
        elif rest[0] == "--i-quit-it" and not mine:
            quit_it, rest = True, rest[1:]
        else:
            raise usage(
                f"cct adopt: unknown argument '{rest[0]}' — "
                f"usage: cct adopt [<uuid|title> --as <name>]"
            )
    if not as_name:
        raise usage(
            "cct adopt: --as <name> is required (usage: cct adopt <uuid|title> --as <name>)"
        )
    if mine:
        from cct import adoptself

        return adoptself.adopt_self(cfg, World(cfg), as_name, fleet)
    return adopt_mod.adopt(cfg, World(cfg), target, as_name, quit_it=quit_it)


# The typo-guard's universe of known subcommands — names + aliases, straight from
# the registry (was a hand-maintained frozenset that had already drifted: it was
# missing `restart` and `top`, which are dispatched below).
_KNOWN_SUBCOMMANDS = commands.known_subcommands()
_VERB_PREFIXES = ("unstick", "recover", "resume", "restart", "draft")


# What a stranger types first. None of these is a verb, so without this guard `cct init` would
# launch an agent named `init` on their account. An existing session of that name still wins.
_FIRST_RUN_WORDS = frozenset(["setup", "config", "install", "version", "upgrade", "update"])


def _maybe_subcommand_typo(cfg: Config, word: str, *, force_new: bool = False) -> None:
    """Refuse a first word that is a subcommand typo, not a session name.

    Only near-verbs and reserved verb prefixes change the bare-form contract
    (A1, #147). Existing live/mapped/title names win; --new explicitly opts out.
    """
    from cct import names as _names
    from cct.resolve import World

    if force_new or word in _KNOWN_SUBCOMMANDS:
        return
    if _names.is_role(word):
        # #50-B D2: a bare role word gets the RESOLVER's dedicated refusal
        # (live/record grandfathers first, then the two-arg hint) — 'dev' must
        # not die here as a 'dm' typo with the wrong message.
        return
    near = _names.near_misses(word, _KNOWN_SUBCOMMANDS, maxd=2)
    first_run = word in _FIRST_RUN_WORDS
    if not near and not first_run and not word.startswith(_VERB_PREFIXES):
        return
    world = World(cfg)
    # A claimed name remains reachable, including a broken/empty mapping: let
    # the resolver give its existing fork-guard diagnostic instead of a typo hint.
    if world.has_live(word) or world.mapping(word) is not None or world.scan_title(word):
        return
    if first_run:  # `install` is one letter from `uninstall`: still not a command
        raise usage(
            f"cct: '{word}' is not a cct command (see `cct --help`). To create a session named "
            f"'{word}' on purpose, use 'cct {word} --new'."
        )
    closest = (
        near[0]
        if near
        else min(
            _KNOWN_SUBCOMMANDS,
            key=lambda verb: (_names.levenshtein(word, verb, cap=max(len(word), len(verb))), verb),
        )
    )
    raise usage(
        f"cct: unknown command '{word}' — did you mean 'cct {closest}'? "
        f"To create this name explicitly, use 'cct {word} --new'."
    )


def _maybe_verb_before_agent(cfg: Config, word: str, positionals: list[str]) -> None:
    """Refuse `cct <not-a-verb> <existing-agent>` (e.g. `cct resolve foo`): it is a wrong verb.

    The two-arg spawn form is `<name> <role>`; a second positional that is an existing
    agent (not a role word) means the first word was meant as a verb. A first word that
    is itself a claimed name stays reachable.
    """
    from cct import names as _names
    from cct.resolve import World

    if len(positionals) < 2 or word in _KNOWN_SUBCOMMANDS or _names.is_role(positionals[1]):
        return
    world = World(cfg)
    if world.has_live(word) or world.mapping(word) is not None:
        return
    other = _names.slug(positionals[1])
    if world.has_live(other) or world.mapping(other) is not None:
        raise usage(
            f"cct: unknown verb '{word}' (and '{other}' is an existing agent) — "
            f"nothing spawned. To create '{word}' anyway, use 'cct {word} --new'."
        )


def cmd_send_human(cfg: Config, argv: list[str]) -> int:
    """Dispatch `cct send-human|dm`: the channel-only form of send."""
    return cmd_send(cfg, argv, dm_only=True)


def cmd_restart(cfg: Config, argv: list[str]) -> int:
    """Dispatch `cct restart <name> [--pty|--no-pty] [--fresh]`."""
    pty, rest = _take_pty(argv)
    dry = "--dry-run" in rest
    fresh = "--fresh" in rest
    rest = [a for a in rest if a not in ("--dry-run", "--fresh")]
    if len(rest) != 1 or rest[0].startswith("-"):
        raise usage("cct: usage: cct restart <name> [--pty|--no-pty] [--fresh] [--dry-run]")
    flag = [] if pty is None else ["--pty" if pty else "--no-pty"]
    if dry:
        flag.append("--dry-run")
    if fresh:
        flag.append("--fresh")
    # no `--` before the name: an older remote restart refuses it (mixed-version fleet)
    rc, name = _relay(
        cfg,
        rest[0],
        _as_typed(cfg, "restart", names.slug),
        "restart",
        "{}",
        *flag,
    )
    if rc is not None:
        return rc
    from cct import autorevive

    world = World(cfg)
    rc = lifecycle.restart(cfg, world, name, pty=pty, dry_run=dry, fresh=fresh)
    if not rc and not dry:
        autorevive.person_started(cfg, world, name)
    return rc


def _plugin_sub(cfg: Config, argv: list[str], plugin: str) -> int:
    """A `cct sandbox-model` sub-verb that `plugin` serves (the seams in cct/plugins.py)."""
    from cct import plugins

    handler = plugins.SUBCOMMANDS.get(f"sandbox-model {argv[0]}")
    if handler is None and (argv == ["box-proxy"] or argv[0] == "claude-proxy"):
        # what cct-boxproxy and cct-claude-<cell> run, Restart=on-failure: a non-zero
        # exit for a plugin nobody asked for would restart them every 5 s for good. One that IS
        # asked for but absent is a broken install: that has to show as a failed unit
        if plugin in plugins.enabled_names(cfg):
            dirs = " or ".join(map(str, plugins.load_dirs(cfg, plugin)))
            raise CctError(
                f"cct: 'sandbox-model {argv[0]}' cannot run: plugin '{plugin}' is in CCT_PLUGINS "
                f"but its folder is missing (no {dirs}). Install it there",
                EXIT_FAILED,
            )
        print(
            f"cct: 'sandbox-model {argv[0]}' is NOT running: plugin '{plugin}' is not enabled. "
            f"Add {plugin} to CCT_PLUGINS in your profile, then start it again (exit 0, so "
            f"systemd does not restart it in a loop)",
            file=sys.stderr,
        )
        return 0
    if handler is None:
        raise CctError(
            f"cct: 'sandbox-model {argv[0]}' needs plugin '{plugin}' (add {plugin} to "
            f"CCT_PLUGINS in your profile to enable it)",
            EXIT_USAGE,
        )
    return handler(cfg, argv)


def _setting_row(label: str, value: Callable[[], str]) -> int:
    """Print one setting; one that needs a plugin which is not loaded says so in its place."""
    try:
        print(f"{label:<11} {value()}")
    except CctError as e:
        print(f"{label:<11} REFUSED: {e}")
        return e.exit_code
    return 0


def cmd_sandbox_model(cfg: Config, argv: list[str]) -> int:
    """`cct sandbox-model [show | usage]`: the sandbox model settings, or the key's own budget."""
    from cct import sandboxmodel

    if argv in ([], ["show"]):
        print(f"mode        {sandboxmodel.mode(cfg)}")
        print(f"orgs        {cfg.env.get('CCT_SANDBOX_ORGS') or '(none: nothing changes)'}")
        rcs = [
            _setting_row("model", lambda: sandboxmodel.model_name(cfg)),
            _setting_row("allowlist", lambda: ", ".join(sandboxmodel.allow(cfg)) or "(none)"),
        ]
        return max(rcs)
    if argv == ["brief"] or (len(argv) == 2 and argv[0] == "template"):
        return _plugin_sub(cfg, argv, "fetch")
    if argv[:1] in (["claude-proxy"], ["claude-key"], ["claude-unit"]) and len(argv) == 3:
        return _plugin_sub(cfg, argv, "cellclaude")
    if argv in (
        ["box-proxy"],
        ["box-allow"],
        ["box-proxy-unit"],
        ["box-proxy-unit", "show"],
        ["box-proxy-unit", "install"],
    ):
        return _plugin_sub(cfg, argv, "sbie")
    if argv == ["usage"]:
        u = sandboxmodel.usage(cfg)
        print(f"usage ${u['usage']}  limit ${u['limit']}  remaining ${u['limit_remaining']}")
        return 0
    raise usage(commands.USAGES["sandbox-model"])


def cmd_refresh_env(cfg: Config, argv: list[str]) -> int:
    """Dispatch `cct refresh-env [--apply] [--max N] [--json]` (dry run unless --apply)."""
    from cct import envrefresh

    return envrefresh.run(cfg, World(cfg), **envrefresh.parse(argv))


def cmd_gate_route(cfg: Config, argv: list[str]) -> int:
    """Dispatch `cct gate-route [--dry-run] [--max N] [--stats]` (default off)."""
    from cct import gateroute

    return gateroute.run(cfg, World(cfg), gateroute.parse(argv))


def cmd_wait(cfg: Config, argv: list[str]) -> int:
    """Dispatch `cct wait --children [--any|--all] [--timeout S] | --orphans`."""
    from cct import children

    return children.run(cfg, World(cfg), children.parse(argv))


def cmd_rollback(cfg: Config, argv: list[str]) -> int:
    """Dispatch `cct rollback <name> [--turns N | --to <uuid>] [--why T] [--dry-run|--apply]`."""
    from cct import rollback

    opts = rollback.parse(argv)
    flags = [a for a in argv if a != opts["name"]]
    rc, name = _relay(cfg, opts["name"], names.slug, "rollback", "{}", *flags)
    if rc is not None:
        return rc
    opts.pop("name")
    return rollback.run(cfg, World(cfg), name, **opts)


def cmd_recover(cfg: Config, argv: list[str]) -> int:
    """Dispatch `cct recover [name...] [--apply] [--include-exited] [--since <hours>]` (cct-6)."""
    from cct import recover

    return recover.cmd_recover(cfg, World(cfg), argv)


def cmd_autorevive(cfg: Config, argv: list[str]) -> int:
    """Dispatch `cct autorevive [status | hold | tick]` (safe rollout: the tmux-death watcher)."""
    from cct import autorevive

    return autorevive.cmd_autorevive(cfg, World(cfg), argv)


def cmd_switch(cfg: Config, argv: list[str]) -> int:
    """Dispatch `cct switch <name> <account> [--drop-limits] | --fleet <fleet> <acct> [--force]`."""
    force = "--force" in argv  # ACC-12: force-switch cooking members (lose their turn)
    dry = "--dry-run" in argv
    drop = "--drop-limits" in argv  # the human's word to go on without the sandbox or cgroup
    rest = [a for a in argv if a not in ("--force", "--dry-run", "--drop-limits")]
    if rest[:1] == ["--fleet"]:
        if dry:
            raise usage("cct switch: --dry-run is for one session, not --fleet (yet)")
        if drop:
            raise usage("cct switch: --drop-limits is for one session, never a whole --fleet")
        if len(rest) != 3:
            raise usage("cct: usage: cct switch --fleet <fleet> <account|a> [--force]")
        return lifecycle.switch_fleet(cfg, World(cfg), names.slug(rest[1]), rest[2], force=force)
    if len(rest) != 2:
        raise usage("cct: usage: cct switch <name> <account|a> | switch --fleet <f> <acct>")
    world, name = World(cfg), names.slug(rest[0])
    if not dry:
        lifecycle.warn_mid_turn(cfg, world, name)
    return lifecycle.switch(cfg, world, name, rest[1], dry_run=dry, drop_limits=drop)


def cmd_restore(cfg: Config, argv: list[str]) -> int:
    """Dispatch `cct restore <fleet> | --tag <t>`."""
    dry = "--dry-run" in argv
    argv = [a for a in argv if a != "--dry-run"]
    opts, rest = _take_flags(argv, {"--tag": "tag"}, multi=("tag",))
    fleet_arg = rest[-1] if rest else None
    tags = opts.get("tag")
    if not fleet_arg and not tags:
        raise usage("cct: usage: cct restore <fleet> | --tag <t> [--dry-run]")
    return lifecycle.restore(
        cfg,
        World(cfg),
        names.slug(fleet_arg) if fleet_arg else None,
        tags=tags or None,
        dry_run=dry,
    )


def cmd_top(cfg: Config, argv: list[str]) -> int:
    """Dispatch `cct top [interval]`."""
    from . import callview, top

    if callview.on_call(cfg):
        return callview.top(cfg, World(cfg), argv)
    return top.top(cfg, World(cfg), argv)


def cmd_widget(cfg: Config, argv: list[str]) -> int:
    """Dispatch `cct widget allow|rm|ls`: the apps that may show an agent's chat."""
    from . import widget

    return widget.widget(cfg, argv)


def cmd_mcp(cfg: Config, argv: list[str]) -> int:
    """Dispatch `cct mcp` (serve on stdio) and `cct mcp install` (print the client config)."""
    from cct import mcp

    if argv[:1] == ["install"]:
        if argv[1:2] == ["--desktop"]:
            return mcp.install_desktop(argv[2:])
        if len(argv) == 1:
            print(mcp.INSTALL_TEXT, end="")
            return EXIT_OK
    require = "--require-identity" in argv  # what a codex launch passes (mcp.codex_argv)
    argv = [a for a in argv if a != "--require-identity"]
    profile = cfg.mcp_profile
    if len(argv) == 2 and argv[0] == "--profile" and argv[1] in mcp.PROFILES:
        profile, argv = argv[1], []
    if argv:
        raise usage("cct: usage: cct mcp [--profile core|full|voice] | cct mcp install")
    if require and profile == mcp.VOICE:  # an agent's server is never the human's front end
        raise usage("cct mcp: --profile voice does not take --require-identity")
    extra = {"require_identity": True} if require else {}
    return mcp.serve(cfg, profile=profile, **extra)


def cmd_hosts(cfg: Config, argv: list[str]) -> int:
    """Dispatch `cct hosts check`."""
    from cct import remote

    if argv[:1] == ["check"]:
        return remote.hosts_check(cfg, out=sys.stdout)
    raise usage("cct: usage: cct hosts check")


def cmd_engines(cfg: Config, argv: list[str]) -> int:
    """Cct engines [name] [--json]: is each engine installed, signed in, and why a spawn would fail.

    Read-only and local: runs `<binary> --version` (4 s cap) and looks for a login FILE or key
    NAME, never its contents. With a name, exit 1 when that engine would not spawn.
    """
    import json as _json

    from cct import enginecheck

    opts, rest = _take_flags(argv, bools={"--json": "json"})
    if len(rest) > 1 or (rest and rest[0] not in enginecheck.listed()):
        raise usage(f"cct engines: usage: cct engines [{'|'.join(enginecheck.listed())}] [--json]")
    rows = enginecheck.probe_all(cfg, rest[0] if rest else "")
    print(_json.dumps(rows) if opts.get("json") else enginecheck.render(rows))
    return 1 if rest and not rows[0]["ready"] else 0


def _ls(cfg: Config, argv: list[str]) -> int:
    return cmd_ls(cfg, ["ls", *argv])


def _hb_loop(cfg: Config, argv: list[str]) -> int:
    if len(argv) < 4:
        raise usage("cct: _hb-loop <name> <interval> <end_ts> <msg>")
    from cct import heartbeat

    return heartbeat.hb_loop(
        cfg,
        World(cfg),
        argv[0],
        _int_arg("_hb-loop", "<interval>", argv[1]),
        _int_arg("_hb-loop", "<end_ts>", argv[2]),
        " ".join(argv[3:]),
    )


def _hb_beat(cfg: Config, argv: list[str]) -> int:
    if len(argv) != 2:
        raise usage("cct: _hb-beat <name> <msg>")
    from cct import heartbeat

    return heartbeat.beat(cfg, World(cfg), argv[0], argv[1])


def _hb_expire(cfg: Config, argv: list[str]) -> int:
    if len(argv) != 2:
        raise usage("cct: _hb-expire <name> <pid>")
    from cct import heartbeat

    return heartbeat.expire(cfg, argv[0], _int_arg("_hb-expire", "<pid>", argv[1]))


def _hb_status(cfg: Config, argv: list[str]) -> int:
    from cct import heartbeat

    return heartbeat.hb_status(cfg, World(cfg), argv[0]) if argv else EXIT_OK


def _batch_recv(cfg: Config, argv: list[str]) -> int:
    """`cct _batch-recv <nonce> <json>` (M24f): a relayed batch of sends, ONE process."""
    from cct import batchrecv

    return batchrecv.run(cfg, argv)


def _daemon_cmd(cfg: Config, argv: list[str]) -> int:
    """`cct _daemon [--ttl S]` (cct-46): the per-host poll helper, run by its systemd user unit."""
    from cct import daemon

    return daemon.main(argv, cfg.process_env)


def _kill_exec(cfg: Config, argv: list[str]) -> int:
    return lifecycle.kill_exec(cfg, World(cfg), argv[0])


def _relaunch(cfg: Config, argv: list[str]) -> int:
    cfg.env.pop("TMUX", None)  # a relauncher must be able to new-session
    cfg.env.pop("TMUX_PANE", None)
    cfg.process_env.pop("TMUX", None)
    cfg.process_env.pop("TMUX_PANE", None)
    acct = ""
    if "--account" in argv:
        ai = argv.index("--account")
        if ai + 1 >= len(argv):
            raise usage("cct _relaunch: --account needs a name")
        acct = argv[ai + 1]
        argv = argv[:ai] + argv[ai + 2 :]
    pty, argv = _take_pty(argv)
    return lifecycle.relaunch(cfg, World(cfg), argv[0], account=acct, pty=pty)


def _clip_shim(cfg: Config, argv: list[str]) -> int:
    from cct import clip

    if not argv or argv[0] not in clip.SHIM_TOOLS:
        raise usage(f"cct: _clip-shim <{'|'.join(clip.SHIM_TOOLS)}> [tool args...]")
    return clip.clip_shim(cfg, argv[0], argv[1:])


def _clip_read(cfg: Config, argv: list[str]) -> int:
    from cct import clip

    return clip.clip_read(cfg, argv)


def cmd_prompts(cfg: Config, argv: list[str]) -> int:
    """Dispatch `cct prompts [--json] [--local]` (promptcli)."""
    from cct import promptcli

    return promptcli.run_prompts(cfg, World(cfg), argv)


def cmd_answer(cfg: Config, argv: list[str]) -> int:
    """Dispatch `cct answer <name|host:name> --hash H (--pick N | --text T | --keys K)`."""
    from cct import promptcli

    return promptcli.run_answer(cfg, World(cfg), argv)


def cmd_pty_host(cfg: Config, argv: list[str]) -> int:
    """Dispatch `cct pty-host --ident <id> --launch <token> -- <engine argv>` (the pane face)."""
    from cct import ptyhost

    return ptyhost.run_face(cfg, argv)


def _pty_holder(cfg: Config, argv: list[str]) -> int:
    from cct import ptyhost

    if len(argv) != 1:
        raise usage("cct: _pty-holder <ident>")
    return ptyhost.run_holder(cfg, argv[0])


def _rename_when_ready(cfg: Config, argv: list[str]) -> int:
    if not argv:
        raise usage("cct: _rename-when-ready <name>")
    # NAM-08 lesson: an internal entrypoint validates its name like a public one, so a
    # stray flag arriving as the name is a LOUD refusal, not a silent no-op (RES-23).
    names.validate_name(argv[0], what="rename-when-ready target")
    return lifecycle.rename_when_ready(
        cfg,
        World(cfg),
        argv[0],
        force="--force" in argv,
        new_engine="--new-engine" in argv,
        dialog_only="--dialog-only" in argv,
        launch=argv[argv.index("--launch") + 1] if "--launch" in argv else "",
    )


# subcommand -> handler NAME (called as handler(cfg, words after the subcommand)). Names, not
# function objects, so the handler is looked up at call time like any other module global.
# A test diffs the public keys against the commands.COMMANDS registry.
_DISPATCH = {
    "yolo": "cmd_yolo",
    "kill": "cmd_kill",
    "move": "cmd_move",
    "teleport": "cmd_teleport",
    "handoff": "cmd_handoff",
    "send": "cmd_send",
    "model": "cmd_model",
    "compact": "cmd_compact",
    "prompts": "cmd_prompts",
    "answer": "cmd_answer",
    "dm": "cmd_send_human",
    "send-human": "cmd_send_human",
    "restart": "cmd_restart",
    "rollback": "cmd_rollback",
    "gate-route": "cmd_gate_route",
    "wait": "cmd_wait",
    "refresh-env": "cmd_refresh_env",
    "sandbox-model": "cmd_sandbox_model",
    "recover": "cmd_recover",
    "autorevive": "cmd_autorevive",
    "switch": "cmd_switch",
    "restore": "cmd_restore",
    "who": "cmd_who",
    "top": "cmd_top",
    "widget": "cmd_widget",
    "register": "cmd_register",
    "org": "cmd_org",
    "transcripts": "cmd_transcripts",
    "_cell-snapshot": "_cell_snapshot",
    "_transcript-store": "_transcript_store",
    "db": "cmd_db",
    "_dbq-drain": "_dbq_drain",
    "_index-build": "_index_build",
    "ls": "_ls",
    "up": "cmd_up",
    "grid": "cmd_grid",
    "tag": "cmd_tag",
    "human-log": "cmd_human_log",
    "set-fleet": "cmd_set_fleet",
    "account": "cmd_account",
    "branch": "cmd_branch",
    "backup": "cmd_backup",
    "archive": "cmd_archive",
    "unarchive": "cmd_unarchive",
    "migrate-ids": "cmd_migrate_ids",
    "migrate-cwds": "cmd_migrate_cwds",
    "repoint": "cmd_repoint",
    "journal": "cmd_journal",
    "verify": "cmd_verify",
    "hosts": "cmd_hosts",
    "engines": "cmd_engines",
    "role": "cmd_role",
    "engine-args": "cmd_engine_args",
    "roles": "cmd_roles",
    "worktree-clean": "cmd_worktree_clean",
    "init": "cmd_init",
    "uninstall": "cmd_uninstall",
    "doctor": "cmd_doctor",
    "selfcheck": "cmd_selfcheck",
    "plugin": "cmd_plugin",
    "plugins": "cmd_plugins",
    "mcp": "cmd_mcp",
    "agent-status": "cmd_agent_status",
    "set-task": "cmd_set_task",
    "monitor": "cmd_monitor",
    "idle": "cmd_idle",
    "sweep": "cmd_sweep",
    "budget": "cmd_budget",
    "inbox": "cmd_inbox",
    "ask": "cmd_ask",
    "push": "cmd_push",
    "outbox": "cmd_outbox",
    "digest": "cmd_digest",
    "errors": "cmd_errors",
    "fleet-report": "cmd_fleet_report",
    "task": "cmd_task",
    "pr": "cmd_pr",
    "project": "cmd_project",
    "settings": "cmd_settings",
    "run": "cmd_run",
    "rename": "cmd_rename",
    "relocate": "cmd_relocate",
    "rename-fleet": "cmd_rename_fleet",
    "broadcast": "cmd_broadcast",
    "peek": "cmd_peek",
    "paste": "cmd_paste",
    "draft": "cmd_draft",
    "log": "cmd_log",
    "bus": "cmd_bus",
    "heartbeat": "cmd_heartbeat",
    "adopt": "cmd_adopt",
    "_hb-loop": "_hb_loop",
    "_hb-beat": "_hb_beat",
    "_hb-expire": "_hb_expire",
    "_hb-status": "_hb_status",
    "_batch-recv": "_batch_recv",
    "_daemon": "_daemon_cmd",
    "_kill-exec": "_kill_exec",
    "_relaunch": "_relaunch",
    "_rename-when-ready": "_rename_when_ready",
    "_clip-shim": "_clip_shim",
    "_clip-read": "_clip_read",
    "pty-host": "cmd_pty_host",
    "rollout": "cmd_rollout",
    "_pty-holder": "_pty_holder",
}
# Detached background children can outlive their parent in an env-stripped context, so they
# MUST be handed CCT_DIR via --cct-dir and refuse to run without it: an orphan falling back
# to the default ~/.cct is the prod-fire vector (X-07 defense-in-depth).
_PINNED = (
    "_rename-when-ready",
    "_relaunch",
    "_hb-loop",
    "_hb-beat",
    "_hb-expire",
    "_kill-exec",
    "_pty-holder",
    "_dbq-drain",  # #122: the detached write-queue drainer
    "_index-build",  # the detached title-index builder (single-flight)
)


def _dispatch(cfg: Config, argv: list[str]) -> int:
    """Route a non-empty argv to its subcommand handler, or fall through to spawn."""
    # VER-06: a deprecated spelling still WORKS but WARNS, naming its replacement.
    sub, dep_warning = deprecations.resolve(argv[0])
    if dep_warning:
        print(dep_warning, file=sys.stderr)
        argv = [sub, *argv[1:]]
    # `cct <verb> --help` is handled here once, off the command table: for a verb that joins its
    # free text the flag would otherwise become DATA (`cct set-task --help` set the task to "--
    # help"). Only when --help is the FIRST token after the verb (a message may contain it). Known
    # limit: `cct set-task --name x --help` is still read as text.
    if argv[1:2] and argv[1] in ("--help", "-h"):
        one = commands.help_for(sub)
        if one:
            print(one)
            return EXIT_OK
    if sub in _DISPATCH:
        handler: Callable[[Config, list[str]], int] = globals()[_DISPATCH[sub]]
        return handler(cfg, argv[1:])
    if sub in REMOVED:
        raise CctError(f"cct: '{sub}' was removed (dropped {REMOVED[sub]})", EXIT_USAGE)
    if sub in names.RETIRED:
        raise CctError(f"cct: '{sub}' is not a cct command any more", EXIT_USAGE)
    # PLG-01: a verb a PRESENT but disabled plugin declares answers a loud hint instead of
    # spawning a session named like it (same disposal as REMOVED/RETIRED). Static manifest
    # read, never an import; nothing to find (no plugin dirs) is the ordinary no-plugin case.
    from . import plugins

    hint = plugins.disabled_verb_hint(cfg, sub)
    if hint:
        raise CctError(hint, EXIT_USAGE)
    # UX-02: a first word that is a NEAR-MISS of a known subcommand is a
    # typo, not a session name — suggest + refuse, NEVER fall through to
    # spawn (the 'cct sedn ...' spawned-an-agent bug class).
    parsed = parse_spawn_args(argv)
    _maybe_subcommand_typo(cfg, names.slug(sub), force_new=parsed.force_new)
    if not parsed.force_new:
        _maybe_verb_before_agent(cfg, names.slug(sub), parsed.positionals)
    return cmd_spawn(cfg, argv)


def _net_journal_has_rows(cfg: Config) -> bool:
    """No import: is some cross-host journal non-empty? (an empty one holds nothing)."""
    try:
        with os.scandir(os.path.join(cfg.outbox_dir, "net")) as it:
            return any(e.name.endswith(".jsonl") and e.stat().st_size > 0 for e in it)
    except OSError:
        return False


def _revive_outbox(cfg: Config, argv: list[str]) -> None:
    """Any cct invocation restarts the retrier of a queued-but-orphaned cross-host outbox.

    A stat when nothing is queued; the retrier itself (`outbox --retry`) never recurses, and
    `outbox --revive` runs its own revive (one retrier start per tick, not two).
    """
    if "--retry" in argv or "--revive" in argv or not _net_journal_has_rows(cfg):
        return
    from cct import remote

    with contextlib.suppress(Exception):  # best effort: never fails the verb the user typed
        remote.revive_retriers(cfg)


def _before_dispatch(cfg: Config, argv: list[str]) -> None:
    """What every command starts with, except `cct plugin`: it only SHOWS plugins.

    So it runs no plugin code and starts nothing, and it still answers when a broken plugin makes
    every other command refuse.
    """
    if argv[0] == "plugin":
        return
    _revive_outbox(cfg, argv)
    from . import plugins, userhooks

    plugins.load(cfg)  # PLG-01: CCT_PLUGINS (default empty) — no plugins, no change
    userhooks.install(cfg)  # CCT_HOOK_STATE (default unset): subscribes nothing


def _quiet_stdout() -> None:
    """After a closed pipe: send stdout (and its pending buffer) to /dev/null, never raise."""
    with contextlib.suppress(Exception):
        sys.stdout.flush()
    with contextlib.suppress(Exception):
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, sys.stdout.fileno())
        os.close(devnull)


def _record_error(argv: list[str], exc: BaseException, env: Mapping[str, str] | None) -> None:
    """Put an unexpected failure of this invocation into <CCT_DIR>/errors.jsonl (never raises)."""
    with contextlib.suppress(Exception):
        env = os.environ if env is None else env
        cct_dir = env.get("CCT_DIR") or os.path.join(os.path.expanduser("~"), ".cct")
        errlog.record_exception(
            cct_dir,
            "cli",
            exc,
            host=env.get("CCT_HOST", ""),
            verb=argv[0] if argv else "",
            cwd=os.getcwd(),
        )


def _own_label() -> str:
    """What this host calls itself; '' under a broken profile (it must not break --version)."""
    with contextlib.suppress(CctError):
        return Config.from_env().host_label
    return ""


def main(argv: list[str] | None = None) -> int:  # noqa: PLR0911 one early return per outcome
    """Parse argv, dispatch the subcommand, and return the process exit code."""
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] in ("--help", "-h"):
        print(USAGE_TEXT)
        return EXIT_OK
    if argv and argv[0] in ("--version", "-V"):
        from . import version

        print(version.version_json(_own_label()) if "--json" in argv else version.version_line())
        return EXIT_OK
    env_override = None
    if argv and argv[0] in _PINNED:
        if "--cct-dir" not in argv:
            sys.stderr.write(
                f"cct: {argv[0]} refuses to run without --cct-dir "
                f"(detached children must not use the default "
                f"CCT_DIR — X-07 defense-in-depth)\n"
            )
            return EXIT_FAILED
        # pinned BEFORE Config so the whole path tree derives from the argv value
        ci = argv.index("--cct-dir")
        if ci + 1 >= len(argv):  # COR: a trailing --cct-dir raised IndexError outside the try
            sys.stderr.write(f"cct: {argv[0]}: --cct-dir needs a path\n")
            return EXIT_FAILED
        env_override = {**os.environ, "CCT_DIR": argv[ci + 1]}
        argv = argv[:ci] + argv[ci + 2 :]

    try:
        cfg = Config.from_env(env_override)
        if not argv:
            from . import picker  # PICK-01: bare cct -> picker (TTY) / usage (non-TTY)

            return picker.bare_cct(cfg)
        _before_dispatch(cfg, argv)
        return _dispatch(cfg, argv)
    except CctError as e:
        print(e, file=sys.stderr)
        return e.exit_code
    except BrokenPipeError:
        # `cct ... | head`: the reader left on purpose. Not an error, not a filesystem fault, and
        # no "Exception ignored" line from the flush at exit: point stdout at /dev/null first.
        _quiet_stdout()
        return EXIT_OK
    except OSError as e:
        # CFG-04: a read-only / unwritable CCT_DIR (or any fs error) fails
        # CLEANLY — no traceback.
        print(
            f"cct: filesystem error ({e.strerror or e}) — check CCT_DIR permissions / mount",
            file=sys.stderr,
        )
        _record_error(argv, e, env_override)
        return EXIT_FAILED
    except KeyboardInterrupt:
        return 130
    except Exception as e:
        # An unexpected exception used to exist only as a traceback in whatever pane or journal
        # ran the command. It still raises (same exit, same traceback); it is now also on record.
        _record_error(argv, e, env_override)
        raise
