"""cct inbox items — typed human-facing items: ask (q), review, blocker (hard), fyi (#61).

THE ONE HUMAN CHANNEL. A question, a review request, a hard blocker or a heads-up for the human is a
RECORD, not a segment of a reason string: a routine re-stamp cannot drop it, a length limit
cannot eat it, and the dash reads it first. `cct send-human` posts an fyi; the Telegram relay is
gone. Store: one JSON file per item under `<cct_dir>/inbox-items/<id>.json` (atomic writes, no
lock contention, a stat() answers "anything open?"), published as the `inbox-item` contract.

A `hard` item ALSO sets the poster's state to blocked (--on <target>, default human), because
the state IS the report: the dash's blocked badge and the item must never disagree.

WHO MAY CLOSE ONE: its poster, or the human (`closer`). `closed_by` says which. Only the human's
close writes `answer`; a poster's own closing words go to `note`, so no agent's text can be read
as the human's answer.
"""

from __future__ import annotations

import os
import platform
import re
import secrets
import socket
import time
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from . import asktimes, privdirs
from . import mapping as mapping_mod
from .errors import EXIT_BLOCKED, CctError, usage
from .jsonio import read_json, write_json_atomic
from .lifecycle import agent_runtime_env

if TYPE_CHECKING:
    from .config import Config
    from .resolve import World

__all__ = [
    "HUMAN",
    "KINDS",
    "check_id",
    "closer",
    "done",
    "items_dir",
    "load",
    "local_host_labels",
    "post",
    "render",
    "rows",
]

KINDS = ("q", "review", "hard", "fyi")
_FLAG = {"q": "--q", "review": "--review", "hard": "--hard", "fyi": "--fyi"}
_LABEL = {"q": "Q", "review": "REVIEW", "hard": "HARD", "fyi": "FYI"}
TEXT_MAX = 2000
ARTIFACTS_MAX = 8
ON_TARGETS = ("human", "agent", "machine", "other")
HUMAN = "human"  # `closed_by` of the human's close; a reserved name, so no session can carry it
_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")  # one path component, never a path


def items_dir(cfg: Config) -> str:
    """Where the item records live (one `<kind>-<hex>.json` each)."""
    return cfg.inbox_items_dir


def _path(cfg: Config, item_id: str) -> str:
    return os.path.join(items_dir(cfg), item_id + ".json")


def _check_artifacts(artifacts: list[str]) -> list[str]:
    out = []
    for a in artifacts:
        if not isinstance(a, str) or not a.startswith("/") or "\x00" in a or len(a) > 500:
            raise usage(f"cct inbox: artifact must be an absolute local path (got {a!r})")
        out.append(a)
    if len(out) > ARTIFACTS_MAX:
        raise usage(f"cct inbox: at most {ARTIFACTS_MAX} artifacts per item")
    return out


def post(
    cfg: Config,
    world: World,
    kind: str,
    text: str,
    *,
    artifacts: list[str] | None = None,
    on: str = "human",
    name: str | None = None,
    sender: str | None = None,
    claimed: str = "",
    high: bool = False,
    clip: bool = False,
) -> dict[str, Any]:
    """Write one item for the calling agent and return it. `hard` also sets blocked.

    `sender` is the ONE bypass of the identity ladder: `send-human` has already resolved its
    sender (a human at a terminal has no session to climb to) and posts an fyi under it.
    `claimed` is the name that sender asked to post under, when the process tree says otherwise.
    """
    from . import provenance
    from . import status as status_mod  # local: status imports lifecycle

    if kind not in KINDS:
        raise usage(f"cct inbox post: kind must be one of {', '.join(_FLAG.values())}")
    if not text or not text.strip():
        raise usage("cct inbox post: empty text")
    if clip and len(text.strip()) > TEXT_MAX:
        # send-human's item is a SUMMARY of a bus row that already carries the full text: never
        # refuse here (the bus write has happened), clip with an ellipsis marker instead.
        text = text.strip()[: TEXT_MAX - 1] + "…"
    if len(text) > TEXT_MAX:
        raise usage(f"cct inbox post: text is {len(text)} chars, limit {TEXT_MAX}")
    if on not in ON_TARGETS:
        raise usage(f"cct inbox post: --on must be one of {', '.join(ON_TARGETS)}")
    if sender is not None:
        if kind == "hard":
            raise usage("cct inbox post: a hard item needs a session identity, not a sender label")
        who, ident = sender, sender
    else:
        provenance.refuse_foreign(cfg, world, name, "inbox post")
        who, ident = status_mod.identity(cfg, world, name, "inbox post")
    m = mapping_mod.load_listing(cfg, who) or {}
    rec: dict[str, Any] = {
        "v": 1,
        "id": "",  # minted by _create, which owns the uniqueness
        "kind": kind,
        "from": who,
        "identifier": ident,
        "fleet": str(m.get("fleet") or ""),
        "host": cfg.host_label,
        "hostname": socket.gethostname(),
        "text": text.strip(),
        "artifacts": _check_artifacts(list(artifacts or [])),
        "on": on,
        "status": "open",
        "answer": "",
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "closed_ts": "",
    }
    if high:
        rec["high"] = True  # additive: absent on a plain item
    if claimed:
        rec["claimed"] = claimed  # additive: only when the poster asked for another name
    _create(cfg, rec)
    if kind in asktimes.ASKS:
        asktimes.raised(cfg, rec["id"], kind, (who, ident), rec["fleet"])
    if kind == "hard":
        import io

        status_mod.agent_status(
            cfg, world, "blocked", f"HARD: {rec['text']}", on=on, name=who, out=io.StringIO()
        )
    return rec


def _create(cfg: Config, rec: dict[str, Any]) -> None:
    """Mint the id and write the record; an id already on disk is never reused or replaced."""
    privdirs.makedirs(items_dir(cfg))
    while True:
        rec["id"] = f"{rec['kind']}-{secrets.token_hex(8)}"
        try:  # O_EXCL claims the name; an empty file reads as "no record" until the replace
            os.close(os.open(_path(cfg, rec["id"]), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        except FileExistsError:
            continue
        write_json_atomic(_path(cfg, rec["id"]), rec, indent=2)
        return


def check_id(item_id: str) -> str:
    """The id, or a usage refusal: it becomes a file name here and an argv word on a peer."""
    if not _ID_RE.fullmatch(item_id):
        raise usage(f"cct inbox done: no item {item_id!r}")
    return item_id


def _relayed_without_proc(cfg: Config) -> bool:
    """A relayed close on a host with no /proc (macOS): the ssh hop cannot be proven there.

    The shared human check refuses such a host outright, which would strand every item a Mac agent
    posts. The sending host has already made the check, so a hop that says it came over ssh and
    carries no agent marker is taken at its word.
    """
    from . import modelswitch

    return (
        not modelswitch._proc_mounted()  # noqa: SLF001
        and bool(cfg.env.get("SSH_CONNECTION"))
        and not agent_runtime_env(cfg.env)
    )


def closer(
    cfg: Config,
    world: World,
    rec: dict[str, Any],
    *,
    dash_proof: str | None = None,
    relayed: bool = False,
) -> str:
    """Who is closing `rec`: its poster's session name, or HUMAN. Anyone else is refused.

    The human is the dash serving a browser (its one-time token), a person's own terminal, their
    voice front end (its secret token; never from inside an agent's session), or a close another
    host relayed over ssh after making this same check (`relayed`). An empty `rec` is an item that
    lives on another host: nobody here can be its poster. In strict mode only the root-issued
    proof makes the human: no token and no relay does.
    """
    from . import dashproof, display, humanproof, isolation, provenance

    strict = humanproof.strict()
    if dash_proof and not strict and dashproof.verify_and_consume(cfg, dash_proof):
        return HUMAN
    me = provenance.proven_name(cfg, world)
    if me:
        uuid = str((mapping_mod.load_listing(cfg, me) or {}).get("uuid") or "")
        if rec and (rec.get("from") == me or (uuid and rec.get("identifier") == uuid)):
            return me
        why = f"this is '{me}'"
    else:
        if not strict and display.voice_via_ok(cfg):
            return HUMAN
        if relayed and not strict and _relayed_without_proc(cfg):
            return HUMAN
        env = {**cfg.env, "CCT_ROUTED": "1"} if relayed else cfg.env
        why = isolation.not_human_typed(replace(cfg, env=env))
        if not why:
            return HUMAN
    raise CctError(
        f"cct inbox done: refused: only its poster or the human may close an item; {why}. "
        "The item stays open.",
        EXIT_BLOCKED,
    )


def load(cfg: Config, item_id: str) -> dict[str, Any]:
    """Load one item by id, refusing missing, corrupt, or mismatched records."""
    check_id(item_id)
    rec = read_json(_path(cfg, item_id))
    if not isinstance(rec, dict) or rec.get("id") != item_id:
        raise usage(f"cct inbox done: no item {item_id!r}")
    return rec


def local_host_labels(cfg: Config) -> set[str]:
    """Host labels that refer to this machine, including historical short hostnames."""
    labels = {cfg.host_label, cfg.env.get("CCT_HOST", ""), socket.gethostname(), platform.node()}
    return {label for host in labels if host for label in (host, host.split(".")[0])}


def done(cfg: Config, item_id: str, *, answer: str = "", by: str = HUMAN) -> dict[str, Any]:
    """Close an item: `answered` when the human gives an answer, else `done`.

    `by` is `closer`'s verdict (the caller asks it first). A poster's own text is a `note`.
    """
    rec = load(cfg, item_id)
    if rec.get("status") != "open":
        return rec  # closing twice is not an error: the second caller wanted the same thing
    if by != HUMAN:
        if answer:
            rec["note"] = answer
        answer = ""
    rec["closed_by"] = by
    rec["status"] = "answered" if answer else "done"
    rec["answer"] = answer
    rec["closed_ts"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    write_json_atomic(_path(cfg, item_id), rec, indent=2)
    asktimes.answered(cfg, item_id, "human" if by == HUMAN else "owner")
    return rec


def rows(cfg: Config, *, name: str | None = None, open_only: bool = True) -> list[dict[str, Any]]:
    """Items, oldest first; `name` keeps one poster's, None keeps everyone's."""
    d = items_dir(cfg)
    try:
        files = sorted(f for f in os.listdir(d) if f.endswith(".json"))
    except OSError:
        return []
    out = []
    for f in files:
        rec = read_json(os.path.join(d, f))
        if not isinstance(rec, dict) or not rec.get("id"):
            continue
        if open_only and rec.get("status") != "open":
            continue
        if name is not None and rec.get("from") != name:
            continue
        out.append(rec)
    out.sort(key=lambda r: str(r.get("ts") or ""))
    return out


def render(items: list[dict[str, Any]]) -> str:
    """The items as scan-able lines: kind, poster, id, text, artifact count."""
    if not items:
        return ""
    wide = max(len(str(r.get("from") or "")) for r in items)
    lines = []
    for r in items:
        art = f"  [{len(r['artifacts'])} artifact(s)]" if r.get("artifacts") else ""
        lines.append(
            f"  {_LABEL[r['kind']]:<8} {r['from']:<{wide}}  {r['id']:<23} {r['text']}{art}"
        )
    return "\n".join(lines)
