"""The `cct org` and `cct db` verb surfaces (#122 / #121; DESIGN-DB.md §8). Parsing + printing only.

Every mutation here is an OP (cct/db.py vocabulary) shipped through the write queue (cct/dbq.py);
every read opens this host's replica and never the network. Exit codes follow the §8 ladder: 0
for `applied | noop | found | read`, 1 for a usage error or an invariant refusal (permanent — the
primary's detail names the fix), 3 for an unreachable or timed-out primary, a contract hard stop,
or a host with no replica at all.
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import os
import subprocess
import sys
from typing import TYPE_CHECKING, Any

from . import db, dbq, orgs
from .errors import EXIT_BLOCKED, EXIT_FAILED, EXIT_OK, EXIT_USAGE, CctError, usage
from .jsonio import read_json

if TYPE_CHECKING:
    from collections.abc import Callable

    from .config import Config

__all__ = ["ORG_USAGE", "cmd_db", "cmd_org", "dbq_drain"]

ORG_USAGE = (
    "usage: cct org ls [--json] | show <org> [--json] | export [--out <path>] | "
    "add <org> [--mission <text>] | rm <org> | set-mission <org> <text> | "
    "set-folder <org> <folder> | limits [<org>] [--json] | "
    "set-limits <org> [--fleet <fleet>] mem=8G cpu=400% pids=4000 [mem_high= swap= weight=] "
    "(or `clear`) | sandbox [<org>] [--json] | "
    "set-sandbox <org> [--fleet <fleet>] on|off|clear [net=a,b exclude=p,q deny_read=p,q "
    "allow_write=p,q] | "
    "isolation [<org>] [--fleet <fleet> [--agent <agent>]] [--json] | "
    "set-isolation <org> [--fleet <fleet>] [on|off|clear] [model=local fetch=on "
    "allow=host:port,.. project=<folder> root=on tools=build,sqlite browser=headless "
    "browser_profile=keep browser_key=own-capped rate=60 hostrate=20 conns=16 "
    "down=2G up=200M] | "
    "cell-profile show [locked|builder|web-vpn|browser] [<org>] [--fleet <fleet>] "
    "(prints the set-isolation + set-net lines of a preset; runs nothing) | "
    "net [<org>] [--fleet <fleet>] [--json] | "
    "set-net <org> [--fleet <fleet>] none|allowlist|web-vpn|full "
    "[allow=host:port|@pkg-mirrors|@git-mirrors,...] [ports=80,443] | "
    "set-private <org> --fleet <fleet> on|off "
    "(human only: no pane or transcript text of that fleet's agents is read or shown) | "
    "set-backup <org> --fleet <fleet> on|off "
    "(off = no transcript backup for that fleet; off, and on for a private fleet: human only) | "
    "egress-unit <org> [--fleet <fleet>] [print|install|enable|disable|status|rm] "
    "(the managed systemd user unit of a cell's egress broker; print = dry) | "
    "cell-report <org> [--fleet <fleet>] --agent <cell agent> [--port <n>] "
    "[print|install|enable|disable|status|rm] "
    "(the one-way report relay unit: the cell agent's `cct-fetch report` reaches the session "
    "CCT_CELL_REPORT_TO names) | "
    "vpn-relay [--service vpn|model|report|ctl] [--port <n>]"
    " [print|install|enable|disable|status|rm] "
    "(a fixed-target unix -> 127.0.0.1:<port> relay unit; the target is fixed at install; "
    "install|enable|disable|rm are human-only) | "
    "runner [<org>] [--json] | set-runner <org> [--fleet <fleet>] scope|container|clear | "
    "provision-runner <org> [--fleet <fleet>] [--probe | --script] "
    "(the sudo steps for a container runner; "
    "--script = one script to run once) | "
    "add-fleet <org> <fleet> [--create-org] [--parent <f> [--kind bench]] | "
    "set-parent <fleet> (--parent <f> [--kind bench] | --none) | "
    "remove-fleet <fleet> | move-fleet <fleet> <org> | "
    "prefix add|rm <org> <prefix> | hide|unhide fleet|agent-prefix <pattern> | "
    "import <file> [--overlay <file>] [--dry-run] [--replace] [--allow-unknown-keys] "
    "(writes take --queue)"
)
DB_USAGE = (
    "usage: cct db status [--json] [--prune-refused] | "
    "pull [--accept-rewind] [--force-mirror] [--full] | "
    "doctor (--env [--json] | --refs) | drain [<store>] [--guarded] | "
    "snapshot --stdout [--gzip [--resume <token> --offset <n>]] | "
    "rows-since <seq> [--have=<digests>] [--gzip] | "
    "where <name> --json | "
    "init [--wipe] | migrate | "
    "apply --stdin [--snapshot] [--atomic] | "
    "import <store> [<file>|<directory>] [--dry-run|--apply] [--reconcile] | "
    "edit <store> --stdin | "
    "import-mappings [<directory>] [--host <owner>] [--dry-run|--apply] | "
    "export-mappings [--force-mirror] | "
    "restore --from-replica <file> | restore --from-litestream [--timestamp <RFC3339>] | "
    "ops-archive [--days N] [--dry-run] | ops-archive verify | "
    "compact [--dry-run|--apply] [--backup-dir <dir>] | "
    "paused -- <command> [args...] (stop Litestream, run it, restart + confirm)"
)
_ORG_DRY_RUN = ("add", "rm", "add-fleet", "move-fleet", "remove-fleet")


def _flags(argv: list[str], valued: tuple[str, ...] = ()) -> tuple[dict[str, Any], list[str]]:
    """Split `--x` flags (and `--k v` for `valued`) out of argv; the rest are positionals."""
    opts: dict[str, Any] = {}
    rest: list[str] = []
    i = 0
    while i < len(argv):
        a = argv[i]
        if a in valued:
            if i + 1 >= len(argv):
                raise usage(f"cct: {a} needs a value")
            opts[a] = argv[i + 1]
            i += 2
            continue
        if a.startswith("--"):
            opts[a] = True
        else:
            rest.append(a)
        i += 1
    return opts, rest


def _need(rest: list[str], n: int, verb: str) -> None:
    if len(rest) != n:
        raise usage(f"cct org {verb}: wrong arguments — {ORG_USAGE}")


def _emit(results: list[dict[str, Any]], verb: str, what: str, *, out: Any) -> int:
    """Print the verdict of a through-write; rc 0 (applied / noop / found)."""
    if not results:
        print(f"cct org {verb}: {what} queued (a detached drainer ships it)", file=out)
        return EXIT_OK
    outcome = results[-1]["outcome"]
    word = {db.APPLIED: "done", db.NOOP: "already so", db.FOUND: "already applied"}.get(
        outcome, outcome
    )
    print(f"cct org {verb}: {what} — {word} (seq {results[-1].get('seq')})", file=out)
    return EXIT_OK


def _note_stale(cfg: Config) -> None:
    if db.enabled(cfg, "orgs"):
        note = db.stale_note(cfg)
        if note:
            print(note, file=sys.stderr)


# ── reads ───────────────────────────────────────────────────────────────────────────────
def _org_ls(cfg: Config, as_json: bool) -> int:
    doc, facts = orgs.registry_doc(cfg)
    _note_stale(cfg)
    if as_json:
        print(json.dumps({"schema": 1, **doc, "read": facts}, indent=2))
        return EXIT_OK
    from . import isolation

    iso = isolation.load(cfg)
    for o in doc.get("orgs") or []:
        mission = f"  — {o.get('mission')}" if o.get("mission") else ""
        print(f"{o.get('org')}{mission}")
        if "folder" in o:
            print(f"  folder: {o['folder']}")
        print(f"  fleets: {', '.join(o.get('fleets') or []) or '-'}")
        if o.get("agent_prefixes"):
            print(f"  agent prefixes: {', '.join(o['agent_prefixes'])}")
        for line in isolation.lines(cfg, str(o.get("org")), list(o.get("fleets") or []), iso):
            print(f"  {line}")
    hidden: dict[str, Any] = doc["hidden"] if isinstance(doc.get("hidden"), dict) else {}
    if hidden.get("fleets") or hidden.get("agent_prefixes"):
        print(
            f"hidden: fleets {', '.join(hidden.get('fleets') or []) or '-'}; agent prefixes "
            f"{', '.join(hidden.get('agent_prefixes') or []) or '-'}"
        )
    if facts.get("role") != "file":
        age = facts.get("replica_age_s")
        print(
            f"(read from the {facts['role']} at seq {facts['seq']}"
            f"{'' if age is None else f', {int(age)}s old'})",
            file=sys.stderr,
        )
    return EXIT_OK


def _org_show(cfg: Config, org: str, as_json: bool) -> int:
    doc, facts = orgs.registry_doc(cfg)
    _note_stale(cfg)
    want = (orgs.resolve_org(cfg, org) or org).casefold()
    row = next((o for o in doc.get("orgs") or [] if str(o.get("org", "")).casefold() == want), None)
    if row is None:
        raise usage(f"cct org show: no org {org!r} (`cct org ls` lists them)")
    if as_json:
        print(json.dumps({"schema": 1, **row, "read": facts}, indent=2))
        return EXIT_OK
    print(f"{row['org']}: {row.get('mission') or '(no mission)'}")
    if "folder" in row:
        print(f"  folder: {row['folder']}")
    print(f"  fleets: {', '.join(row.get('fleets') or []) or '-'}")
    if row.get("agent_prefixes"):
        print(f"  agent prefixes: {', '.join(row['agent_prefixes'])}")
    from . import containerrunner

    if containerrunner.effective(cfg, str(row["org"])) != "scope":  # silent for every other org
        print(f"  runner: {containerrunner.summary(cfg, str(row['org']))}")
    from . import isolation

    for line in isolation.lines(cfg, str(row["org"]), list(row.get("fleets") or [])):
        print(f"  {line}")
    from . import egressunit, privacy

    for line in egressunit.lines(cfg, str(row["org"]), list(row.get("fleets") or [])):
        print(f"  {line}")
    for line in privacy.lines(cfg, list(row.get("fleets") or [])):
        print(f"  {line}")
    from . import backupflag

    for line in backupflag.lines(cfg, list(row.get("fleets") or [])):
        print(f"  {line}")
    return EXIT_OK


def _org_export(cfg: Config, out_path: str) -> int:
    doc, _facts = orgs.registry_doc(cfg)
    text = json.dumps(doc, indent=2)
    if out_path:
        from .jsonio import write_json_atomic

        write_json_atomic(out_path, doc, indent=2)
        print(f"cct org export: wrote {out_path}", file=sys.stderr)
    else:
        print(text)
    return EXIT_OK


# ── writes ──────────────────────────────────────────────────────────────────────────────
def _org_write(cfg: Config, verb: str, op: str, args: dict[str, Any], *, queue: bool) -> int:
    from . import membership

    ops = [db.make_op(cfg, "orgs", op, args, writer=dbq.writer_label(cfg))]
    membership.check_ops(cfg, f"cct org {verb}", ops)
    what = " ".join(f"{k}={v!r}" for k, v in args.items())
    return _emit(orgs.write_ops(cfg, f"org {verb}", ops, queue=queue), verb, what, out=sys.stdout)


def _org_import(cfg: Config, rest: list[str], opts: dict[str, Any]) -> int:
    _need(rest, 1, "import")
    doc = read_json(rest[0])
    if doc is None:
        raise usage(f"cct org import: cannot read {rest[0]} as JSON")
    unknown = db.import_unknown_keys(doc)
    for key in unknown:
        print(f"cct org import: WARNING unsupported {key} — not carried by the DB", file=sys.stderr)
    allow_unknown = bool(opts.get("--allow-unknown-keys"))
    if unknown and not (opts.get("--dry-run") or allow_unknown):
        raise usage(
            "cct org import: refusing data loss; pass --allow-unknown-keys to acknowledge it"
        )
    overlay = None
    if opts.get("--overlay"):
        overlay = db.overlay_map(read_json(str(opts["--overlay"])))
    ops, warnings = db.import_ops(
        cfg,
        doc,
        overlay=overlay,
        replace=bool(opts.get("--replace")),
        writer=dbq.writer_label(cfg),
        allow_unknown_keys=bool(opts.get("--dry-run") or allow_unknown),
    )
    for w in warnings:
        print(f"cct org import: WARNING {w}", file=sys.stderr)
    if opts.get("--dry-run"):
        for op in ops:
            print(f"  {op['op']} {json.dumps(op['args'], sort_keys=True)}")
        print(f"cct org import: dry run — {len(ops)} op(s), nothing written", file=sys.stderr)
        return EXIT_OK
    if not ops:
        print(
            "cct org import: nothing to do — the registry already matches the file", file=sys.stderr
        )
        return EXIT_OK
    from . import membership

    membership.check_ops(cfg, "cct org import", ops)
    results = orgs.write_ops(cfg, "org import", ops, atomic=True)
    applied = sum(1 for r in results if r["outcome"] == db.APPLIED)
    print(
        f"cct org import: {applied} applied, {len(results) - applied} already so "
        f"(seq {results[-1].get('seq')})",
        file=sys.stderr,
    )
    return EXIT_OK


def _org_add_file(cfg: Config, rest: list[str], opts: dict[str, Any]) -> int:
    """`cct org add <org> [--mission t]` while the orgs store is off: a file write (#70)."""
    _need(rest, 1, "add")
    if opts.get("--queue"):
        raise usage(f"cct org add: --queue needs the DB (the orgs store is off) — {ORG_USAGE}")
    made = orgs.add_org_file(cfg, rest[0], str(opts.get("--mission") or ""))
    print(f"cct org: {rest[0]} {'created' if made else 'already exists'}")
    return EXIT_OK


def _set_parent(cfg: Config, rest: list[str], opts: dict[str, Any]) -> int:
    """`cct org set-parent <fleet> (--parent <p> [--kind bench] | --none)`."""
    _need(rest, 1, "set-parent")
    if not opts.get("--parent") and not opts.get("--none"):
        raise usage("cct: usage: cct org set-parent <fleet> (--parent <f> [--kind bench] | --none)")
    changed = orgs.set_parent(
        cfg, rest[0], str(opts.get("--parent") or ""), str(opts.get("--kind") or "")
    )
    print(f"cct org: {rest[0]} {'updated' if changed else 'unchanged'}")
    return EXIT_OK


def cmd_org(cfg: Config, argv: list[str]) -> int:  # noqa: C901, PLR0911, PLR0912, PLR0915 one branch per subverb; a table of 14 closures would hide the arg shapes
    """Dispatch `cct org <sub> ...` (DESIGN-DB §8)."""
    opts, rest = _flags(
        argv,
        valued=(
            "--mission",
            "--out",
            "--overlay",
            "--fleet",
            "--parent",
            "--kind",
            "--agent",
            "--port",
            "--service",
        ),
    )
    if not rest:
        raise usage(f"cct: {ORG_USAGE}")
    sub, rest = rest[0], rest[1:]
    as_json = bool(opts.get("--json"))
    queue = bool(opts.get("--queue"))
    if opts.get("--dry-run") and (sub in _ORG_DRY_RUN or sub.startswith("set-")):
        # DRYRUN: say what WOULD be written and write nothing (no store open, no op queued, no
        # footer refresh). The arguments are NOT validated here: the real verb does that.
        shown = " ".join(rest)
        print(
            f"cct org {sub}: would run with: {shown} "
            "(dry run, nothing written; arguments not validated)"
        )
        return 0
    if sub == "add-fleet":
        # OFF mode keeps the pre-DB surface and wording byte-identical (DB-17)
        _need(rest, 2, "add-fleet")
        if not db.enabled(cfg, "orgs") and (opts.keys() - {"--create-org", "--parent", "--kind"}):
            raise usage(
                "cct: usage: cct org add-fleet <org> <fleet> [--parent <fleet> [--kind bench]]"
            )
        if queue and db.enabled(cfg, "orgs"):
            return _org_write(
                cfg,
                "add-fleet",
                "add-fleet",
                {"org": orgs.resolve_org(cfg, rest[0]) or rest[0], "fleet": rest[1]},
                queue=True,
            )
        from . import membership

        membership.check_add_fleet(cfg, "cct org add-fleet", rest[0], rest[1])
        changed = orgs.add_fleet(
            cfg,
            rest[0],
            rest[1],
            create_org=bool(opts.get("--create-org")),
            parent=str(opts.get("--parent") or ""),
            kind=str(opts.get("--kind") or ""),
        )
        print(
            f"cct org: {rest[1]} {'added to' if changed else 'already in'} "
            f"{orgs.resolve_org(cfg, rest[0]) or rest[0]}"
        )
        return EXIT_OK
    if sub in ("set-limits", "limits"):  # resource limits live in the scoped settings store
        from . import limits

        return limits.command(cfg, sub, rest, str(opts.get("--fleet") or ""), as_json)
    if sub in ("set-net", "net"):  # the org container's egress mode (cct/egressbroker.py)
        from . import egressbroker

        return egressbroker.command(cfg, sub, rest, as_json, str(opts.get("--fleet") or ""))
    if sub == "set-private":  # a fleet's privacy flag, human only (cct/privacy.py)
        from . import privacy

        return privacy.command(cfg, rest, str(opts.get("--fleet") or ""))
    if sub == "set-backup":  # a fleet's transcript-backup flag (cct/backupflag.py)
        from . import backupflag

        return backupflag.command(cfg, rest, str(opts.get("--fleet") or ""))
    if sub == "egress-unit":  # a cell's managed broker unit (cct/egressunit.py)
        from . import egressunit

        return egressunit.command(cfg, rest, str(opts.get("--fleet") or ""))
    if sub == "cell-report":  # the one-way cell report relay unit (cct/cellreport.py)
        from . import cellreport

        return cellreport.command(
            cfg,
            rest,
            str(opts.get("--fleet") or ""),
            str(opts.get("--agent") or ""),
            str(opts.get("--port") or ""),
        )
    if sub == "cell-report-serve":  # the relay process itself (the unit's ExecStart)
        from . import cellreport

        _need(rest, 1, "cell-report-serve")
        return cellreport.serve(
            cfg,
            orgs.resolve_org(cfg, rest[0]) or rest[0],
            str(opts.get("--agent") or ""),
            str(opts.get("--fleet") or ""),
            int(str(opts.get("--port") or cellreport.DEFAULT_PORT)),
        )
    if sub == "vpn-relay":  # the fixed-target relay units (cct/relay.py)
        from . import relay

        return relay.command(
            cfg, rest, str(opts.get("--service") or ""), str(opts.get("--port") or "")
        )
    if sub == "relay-serve":  # the relay process itself (the unit's ExecStart)
        from . import relay

        return relay.serve_cli(cfg, rest, str(opts.get("--port") or ""))
    if sub == "egress-serve":  # the per-org broker process (started by the container runner)
        from . import egressbroker

        _need(rest, 1, "egress-serve")
        return egressbroker.serve(
            cfg, orgs.resolve_org(cfg, rest[0]) or rest[0], str(opts.get("--fleet") or "")
        )
    if sub in ("set-runner", "runner"):  # which runner an org/fleet launches under
        from . import containerrunner

        return containerrunner.command(cfg, sub, rest, str(opts.get("--fleet") or ""), as_json)
    if sub in ("set-sandbox", "sandbox"):  # opt-in vendor per-command sandboxes (cct/sandbox.py)
        from . import sandbox

        return sandbox.command(cfg, sub, rest, str(opts.get("--fleet") or ""), as_json)
    if sub in ("set-isolation", "isolation"):  # sandbox cell setting: org / fleet levels
        from . import isolation

        return isolation.command(
            cfg, sub, rest, str(opts.get("--fleet") or ""), as_json, str(opts.get("--agent") or "")
        )
    if sub == "cell-profile":  # a preset's lines, printed (never run)
        from . import isolation

        return isolation.cell_profile(rest, str(opts.get("--fleet") or ""))
    if sub == "set-parent":
        return _set_parent(cfg, rest, opts)
    if sub == "ls":
        _need(rest, 0, "ls")
        return _org_ls(cfg, as_json)
    if sub == "show":
        _need(rest, 1, "show")
        return _org_show(cfg, rest[0], as_json)
    if sub == "export":
        _need(rest, 0, "export")
        return _org_export(cfg, str(opts.get("--out") or ""))
    if sub == "add" and not db.enabled(cfg, "orgs"):  # #70: creating an org works without the DB
        return _org_add_file(cfg, rest, opts)
    db.require_enabled(cfg, f"org {sub}", "orgs")  # every remaining subverb mutates the DB
    if sub == "add":
        _need(rest, 1, "add")
        args = {"org": rest[0], "mission": str(opts.get("--mission") or "")}
        return _org_write(cfg, sub, "add", args, queue=queue)
    if sub == "rm":
        _need(rest, 1, "rm")
        return _org_write(cfg, sub, "rm", {"org": rest[0]}, queue=queue)
    if sub == "set-mission":
        _need(rest, 2, "set-mission")
        return _org_write(
            cfg, sub, "set-mission", {"org": rest[0], "mission": rest[1]}, queue=queue
        )
    if sub == "set-folder":
        _need(rest, 2, sub)
        return _org_write(cfg, sub, "set-folder", {"org": rest[0], "folder": rest[1]}, queue=queue)
    if sub == "remove-fleet":
        _need(rest, 1, "remove-fleet")
        return _org_write(cfg, sub, "remove-fleet", {"fleet": rest[0]}, queue=queue)
    if sub == "move-fleet":
        _need(rest, 2, "move-fleet")
        return _org_write(cfg, sub, "move-fleet", {"fleet": rest[0], "org": rest[1]}, queue=queue)
    if sub == "prefix":
        _need(rest, 3, "prefix")
        if rest[0] not in ("add", "rm"):
            raise usage(f"cct org prefix: add|rm, not {rest[0]!r} — {ORG_USAGE}")
        return _org_write(
            cfg,
            f"prefix {rest[0]}",
            f"prefix-{rest[0]}",
            {"org": rest[1], "prefix": rest[2]},
            queue=queue,
        )
    if sub in ("hide", "unhide"):
        _need(rest, 2, sub)
        kinds = {"fleet": "fleet", "agent-prefix": "agent_prefix"}
        if rest[0] not in kinds:
            raise usage(f"cct org {sub}: fleet|agent-prefix, not {rest[0]!r} — {ORG_USAGE}")
        return _org_write(cfg, sub, sub, {"kind": kinds[rest[0]], "pattern": rest[1]}, queue=queue)
    if sub == "import":
        return _org_import(cfg, rest, opts)
    raise usage(f"cct org: unknown subcommand {sub!r} — {ORG_USAGE}")


# ── cct db ──────────────────────────────────────────────────────────────────────────────
def _db_status(cfg: Config, opts: dict[str, Any]) -> int:
    db.require_enabled(cfg, "db status")
    if opts.get("--prune-refused"):
        n = dbq.prune_refused(cfg)
        print(
            f"cct db status: pruned {n} refused tombstone(s) older than 24h"
            + (f", kept in {dbq.refused_archive_dir(cfg)}" if n else ""),
            file=sys.stderr,
        )
    st = db.status(cfg)
    if opts.get("--json"):
        print(json.dumps({"schema": 1, **st}, indent=2))
    else:
        print(db.render_status(st))
    return db.hard_exit(st)


def _raw_ops_refusal(cfg: Config) -> str:
    """Why this caller may not feed `db apply` raw ops ('' when it may).

    The ops skip every verb's own gate (limits, isolation, fleet moves), so only two callers
    pass: the proven human, and the ssh hop a replica's own write arrives on (`dbq._ship`).
    The hop is the shared check's relayed rule (root sshd above, no tmux, no agent marker),
    asked here rather than sent on the wire, so an older replica keeps writing.
    """
    from . import isolation, modelswitch
    from .resolve import World

    who = isolation._not_human(cfg)  # noqa: SLF001 -- the one shared check
    if not who:
        return ""
    hop = dataclasses.replace(cfg, env={**cfg.env, "CCT_ROUTED": "1"})
    return who if modelswitch._not_human(hop, World(hop)) else ""  # noqa: SLF001


def _require_human(cfg: Config, sub: str, why: str) -> None:
    """Refuse (rc 2) a `db` verb that takes raw data from anyone but `_raw_ops_refusal`'s two."""
    if who := _raw_ops_refusal(cfg):
        raise CctError(
            f"cct db {sub}: refused: {why}, so only the human runs this ({who}). Use the cct verb"
            " for the change, or ask the human to run it.",
            EXIT_BLOCKED,
        )


def _db_apply(cfg: Config, opts: dict[str, Any]) -> int:
    if not opts.get("--stdin"):
        raise usage(f"cct db apply: ops arrive on stdin; pass --stdin — {DB_USAGE}")
    db._refuse_unless_primary(cfg, "apply")  # noqa: SLF001 -- the clearer refusal first
    text = sys.stdin.read()
    if _raw_ops_refusal(cfg):
        from . import isolation

        # first the per-op check: its refusal of a gated key names the verb and leaves an audit row
        isolation.check_raw_ops(cfg, db.parse_ops(text))
    _require_human(cfg, "apply", "raw ops skip every verb's own gate")
    from . import isolation

    sys.stdout.write(
        db.apply_lines(
            cfg,
            text,
            atomic=bool(opts.get("--atomic")),
            snapshot=bool(opts.get("--snapshot")),
            # a replica's hop was judged elsewhere and is compared; the proven human's own op is not
            judge=bool(isolation._not_human(cfg)),  # noqa: SLF001 -- the one shared check
        )
    )
    sys.stdout.flush()
    return EXIT_OK


def _db_snapshot(cfg: Config, opts: dict[str, Any]) -> int:
    if not opts.get("--stdout"):
        raise usage(f"cct db snapshot: the snapshot goes to stdout; pass --stdout — {DB_USAGE}")
    if opts.get("--gzip"):
        return _db_snapshot_gz(cfg, opts)  # an old primary ignores the flag and sends plain bytes
    path = db.snapshot_file(cfg)  # streamed from this file: the primary holds one chunk, not 263 MB
    try:
        header = db.snapshot_header_file(cfg, path)
        out = sys.stdout.buffer
        out.write(json.dumps(header).encode("utf-8") + b"\n")
        with open(path, "rb") as fh:
            while chunk := fh.read(1 << 20):
                out.write(chunk)
        out.flush()
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(path)
    return EXIT_OK


def _db_snapshot_gz(cfg: Config, opts: dict[str, Any]) -> int:
    """The compressed snapshot from a staged file; `--resume <token> --offset <n>` continues it."""
    token = str(opts.get("--resume") or "")
    offset = int(opts["--offset"]) if str(opts.get("--offset") or "").isdigit() else 0
    hit = db.staged(cfg, token) if token else None
    if hit is None or offset > hit[1]["wire_bytes"]:
        token, header = db.stage_snapshot(cfg)
        gz, offset = db._stage_paths(cfg, token)[0], 0  # noqa: SLF001
    else:
        gz, header = hit
    out = sys.stdout.buffer
    head = {**header, "encoding": "gzip", "token": token, "offset": offset}
    out.write(json.dumps(head).encode("utf-8") + b"\n")
    with open(gz, "rb") as fh:
        fh.seek(offset)
        while chunk := fh.read(1 << 20):
            out.write(chunk)
    out.flush()
    return EXIT_OK


def _db_rows_since(cfg: Config, rest: list[str], opts: dict[str, Any]) -> int:
    """`cct db rows-since <seq>`: the rows changed after <seq> + per-table proof (cct-db c)."""
    from . import dbrows

    if len(rest) != 1 or not rest[0].isdigit():
        raise usage(f"cct db rows-since: <seq> must be a number — {DB_USAGE}")
    have = next((k[len(dbrows.HAVE_FLAG) :] for k in opts if k.startswith(dbrows.HAVE_FLAG)), "")
    header, body = dbrows.rows_since(cfg, int(rest[0]), dbrows.parse_have(have) if have else None)
    if opts.get("--gzip"):
        # Negotiated: only a client that asked gets it; `bytes`/`sha256` keep describing the
        # UNCOMPRESSED body (what the replica verifies), `wire_bytes` is what travelled.
        import gzip

        body = gzip.compress(body, compresslevel=6, mtime=0)
        header = {**header, "encoding": "gzip", "wire_bytes": len(body)}
    out = sys.stdout.buffer
    out.write(json.dumps(header).encode("utf-8") + b"\n")
    out.write(body)
    out.flush()
    return EXIT_OK


def _db_where(cfg: Config, rest: list[str], opts: dict[str, Any]) -> int:
    """`cct db where <name> --json`: every host's active mapping of one name (the cheap probe)."""
    from . import names, remotels

    if len(rest) != 1 or not opts.get("--json") or set(opts) - {"--json"}:
        raise usage("usage: cct db where <name> --json")
    db.require_enabled(cfg, "db where")
    rows = remotels.remote_agents(cfg, name=names.validate_name(rest[0]), all_hosts=True)
    print(json.dumps(rows))
    return EXIT_OK


def _db_small(cfg: Config, sub: str, rest: list[str], opts: dict[str, Any]) -> int:
    from . import dbsmall

    if sub == "import":
        if (
            not 1 <= len(rest) <= 2
            or set(opts) - {"--dry-run", "--apply", "--reconcile"}
            or ("--dry-run" in opts and "--apply" in opts)
        ):
            raise usage("usage: cct db import <store> [<file>|<directory>] [--dry-run|--apply]")
        return dbsmall.import_files(
            cfg,
            rest[0],
            rest[1] if len(rest) == 2 else "",
            apply=bool(opts.get("--apply")),
            reconcile=bool(opts.get("--reconcile")),
        )
    if len(rest) != 1 or rest[0] not in dbsmall.CONFIGS or set(opts) != {"--stdin"}:
        raise usage("usage: cct db edit <config-store> --stdin (one JSON intent)")
    doc = dbsmall.object_body(sys.stdin.read())
    print(dbsmall.encode(dbsmall.write(cfg, rest[0], "edit", doc)))
    return EXIT_OK


def _db_restore(cfg: Config, opts: dict[str, Any]) -> int:
    src, ls = opts.get("--from-replica"), opts.get("--from-litestream")
    if bool(src) == bool(ls):
        raise usage(
            f"cct db restore: exactly one of --from-replica <file> | --from-litestream — {DB_USAGE}"
        )
    db._refuse_unless_primary(cfg, "restore")  # noqa: SLF001 -- the clearer refusal first
    _require_human(cfg, "restore", "the file replaces every guarded setting")
    if src:
        aside = db.restore_from_file(cfg, str(src))
    else:
        aside = db.restore_from_litestream(
            cfg,
            timestamp=str(opts.get("--timestamp") or ""),
            config=str(opts.get("--config") or ""),
        )
    print(
        f"cct db restore: primary replaced{f' (previous moved to {aside})' if aside else ''}; "
        f"replicas that held a higher seq refuse their next pull until `--accept-rewind`",
        file=sys.stderr,
    )
    return EXIT_OK


def _db_mappings(cfg: Config, sub: str, rest: list[str], opts: dict[str, Any]) -> int:
    if sub == "import-mappings":
        from . import dbmappingimport

        if (
            len(rest) > 1
            or opts.keys() - {"--host", "--dry-run", "--apply"}
            or {"--apply", "--dry-run"} <= opts.keys()
        ):
            raise usage(f"cct: {DB_USAGE}")
        return dbmappingimport.run(
            cfg,
            rest[0] if rest else "",
            str(opts.get("--host") or ""),
            apply=bool(opts.get("--apply")),
        )
    from . import dbmappingmirror

    if rest or opts.keys() - {"--force-mirror"}:
        raise usage(f"cct: {DB_USAGE}")
    db.require_enabled(cfg, "db export-mappings", "mappings")
    return (
        EXIT_OK
        if dbmappingmirror.export(cfg, force=bool(opts.get("--force-mirror")))
        else EXIT_FAILED
    )


_STORE_VERBS: dict[str, Callable[[Config, str, list[str], dict[str, Any]], int]] = {
    "doctor": lambda cfg, _sub, rest, opts: _db_doctor(cfg, rest, opts),
    "import": _db_small,
    "edit": _db_small,
    "import-mappings": _db_mappings,
    "export-mappings": _db_mappings,
    "where": lambda cfg, _sub, rest, opts: _db_where(cfg, rest, opts),
}


def _db_doctor_refs(cfg: Config) -> int:
    """`cct db doctor --refs`: a transcript version that exists nowhere is LOUD (rc 1)."""
    import contextlib

    with contextlib.closing(db.open_read(cfg, bootstrap=False)) as con:
        lost = db.lost_versions(con, cfg)
    if not lost:
        print("cct db doctor --refs: every pointer op still has its record")
        return EXIT_OK
    print(
        f"cct db doctor --refs: {len(lost)} transcript version(s) LOST (op seq {lost[:20]}"
        f"{'...' if len(lost) > 20 else ''}): a pointer op with no row and no successor `prev`, "
        "live or archived. Code older than schema 9 wrote on this DB; the record is in "
        "litestream / an older replica, if anywhere.",
        file=sys.stderr,
    )
    return EXIT_FAILED


def _db_doctor(cfg: Config, rest: list[str], opts: dict[str, Any]) -> int:
    from . import dbenv
    from .resolve import World

    if "--refs" in opts and not rest and set(opts) <= {"--refs"}:
        return _db_doctor_refs(cfg)
    if rest or "--env" not in opts or set(opts) - {"--env", "--json"}:
        raise usage("usage: cct db doctor --env [--json] | cct db doctor --refs")
    report = dbenv.diagnose(cfg, World(cfg))
    print(json.dumps(report, indent=2) if opts.get("--json") else dbenv.render(report))
    return EXIT_OK


def _db_ops_archive(cfg: Config, _sub: str, rest: list[str], opts: dict[str, Any]) -> int:
    from . import dbarchive

    if rest == ["verify"]:
        return dbarchive.verify(cfg, sys.stdout)
    if rest:
        raise usage(f"cct db ops-archive: unexpected {' '.join(rest)} — {DB_USAGE}")
    try:
        days = float(opts.get("--days", dbarchive.DEFAULT_DAYS))
    except ValueError:
        raise usage("cct db ops-archive: --days takes a number") from None
    if days < 1:
        raise usage("cct db ops-archive: --days must be at least 1")
    r = dbarchive.archive(cfg, days=days, dry_run=bool(opts.get("--dry-run")))
    verb = "would move" if opts.get("--dry-run") else "moved"
    n = r["candidates"] if opts.get("--dry-run") else r["moved"]
    print(
        f"cct db ops-archive: {verb} {n} op(s) older than {days:g} days"
        + (f" into {r['file']}" if r.get("file") else "")
        + (f"; finished {r['finished']} left by an interrupted run" if r["finished"] else ""),
        file=sys.stderr,
    )
    return EXIT_OK


_STORE_VERBS["ops-archive"] = _db_ops_archive


def _db_compact(cfg: Config, _sub: str, rest: list[str], opts: dict[str, Any]) -> int:
    from . import dbcompact

    if rest or (opts.get("--apply") and opts.get("--dry-run")):
        raise usage(f"cct db compact: --dry-run or --apply, nothing else — {DB_USAGE}")
    apply = bool(opts.get("--apply"))
    r = dbcompact.compact(cfg, apply=apply, backup_root=str(opts.get("--backup-dir") or ""))
    saved = r["args_bytes_before"] - r["args_bytes_after"]
    print(
        f"cct db compact: {'rewrote' if apply else 'would rewrite'} {r['ops']} op(s) "
        f"({r['bus']} bus, {r['transcripts']} transcripts; {r['skipped_chains']} chain(s) left "
        f"alone); args {saved} bytes smaller; "
        + (
            f"file {r['size']} -> {r['new_size']} bytes in {r['seconds']} s; lossless proof over "
            f"{r['ops_checked']} ops and every table OK; backup {r['backup']}"
            if apply
            else f"projected file {r['projected_size']} bytes (now {r['size']}); nothing written"
        ),
        file=sys.stderr,
    )
    return EXIT_OK


_STORE_VERBS["compact"] = _db_compact


def _db_paused(cfg: Config, command: list[str]) -> int:
    """`cct db paused -- <command>`: the one wrapper for a script that rewrites primary.sqlite."""
    if not command:
        raise usage(f"cct db paused: give the command after `--` — {DB_USAGE}")
    db._refuse_unless_primary(cfg, "paused")  # noqa: SLF001
    with db._litestream_paused(cfg, "paused"):  # noqa: SLF001
        try:
            return subprocess.run(command, check=False).returncode
        except OSError as e:
            print(f"cct db paused: cannot run {command[0]}: {e}", file=sys.stderr)
            return EXIT_FAILED


def cmd_db(cfg: Config, argv: list[str]) -> int:  # noqa: PLR0911, PLR0912, C901 one return per subverb
    """Dispatch `cct db <sub> ...` (DESIGN-DB §8)."""
    if argv[:1] == ["paused"]:
        if argv[1:2] != ["--"]:
            raise usage(f"cct db paused: the command goes after `--` — {DB_USAGE}")
        return _db_paused(cfg, argv[2:])
    opts, rest = _flags(
        argv,
        valued=(
            "--from-replica",
            "--timestamp",
            "--config",
            "--host",
            "--days",
            "--backup-dir",
            "--resume",
            "--offset",
        ),
    )
    if not rest:
        raise usage(f"cct: {DB_USAGE}")
    sub, rest = rest[0], rest[1:]
    if sub == "status":
        return _db_status(cfg, opts)
    if sub == "pull":
        if rest:
            raise usage(f"cct db pull: unexpected {' '.join(rest)} — {DB_USAGE}")
        meta = db.pull(
            cfg,
            accept_rewind=bool(opts.get("--accept-rewind")),
            force_mirror=bool(opts.get("--force-mirror")),
            force_full=bool(opts.get("--full")),
        )
        print(
            "cct db pull: this host is the primary; its mirrors are written from the DB"
            if db.is_primary(cfg)
            else f"cct db pull: replica at seq {meta['seq']} from {meta['source_host']}",
            file=sys.stderr,
        )
        return EXIT_OK
    if sub == "drain":
        db.require_enabled(cfg, "db drain")
        if len(rest) > 1:
            raise usage(f"cct db drain: at most one store — {DB_USAGE}")
        _require_human(cfg, "drain", "it ships whatever the queue files hold")
        store, guarded = rest[0] if rest else None, bool(opts.get("--guarded"))
        from . import isolation

        # an ssh hop passes the check above too, so `--guarded` alone does not prove the human
        judge = not (guarded and not isolation._not_human(cfg))  # noqa: SLF001
        n = dbq.drain(cfg, store, guarded=guarded, judge=judge)
        for line in [] if guarded else dbq.held(cfg, store):
            print(f"  held: {line}", file=sys.stderr)
        print(f"cct db drain: shipped {n} queued op(s)", file=sys.stderr)
        return EXIT_OK
    if sub == "snapshot":
        return _db_snapshot(cfg, opts)
    if sub == "rows-since":
        return _db_rows_since(cfg, rest, opts)
    if sub in ("init", "migrate"):
        p = db.init(cfg, wipe=bool(opts.get("--wipe")) and sub == "init")
        print(f"cct db {sub}: primary ready at {p} (schema {db.SCHEMA_VERSION})", file=sys.stderr)
        return EXIT_OK
    if sub == "apply":
        return _db_apply(cfg, opts)
    handler = _STORE_VERBS.get(sub)
    if handler is not None:
        return handler(cfg, sub, rest, opts)
    if sub == "restore":
        return _db_restore(cfg, opts)
    raise usage(f"cct db: unknown subcommand {sub!r} — {DB_USAGE}")


def dbq_drain(cfg: Config, argv: list[str]) -> int:
    """`cct _dbq-drain --cct-dir <d>`: the detached drainer a `--queue` write spawns (pinned)."""
    if argv:
        raise usage("cct _dbq-drain: takes no arguments besides --cct-dir")
    if not db.enabled(cfg):
        return EXIT_USAGE
    try:
        dbq.drain(cfg)
    except Exception as e:  # noqa: BLE001 -- a detached child: nothing to raise to; rows stay pending
        print(f"cct _dbq-drain: {e}", file=sys.stderr)
        return EXIT_FAILED
    return EXIT_OK
