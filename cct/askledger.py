"""The ask ledger: every ask USER makes of the fleet has a row with an owner and a state.

One file, `<cct_dir>/asks.jsonl` (0600, append only, never pruned, no backup, export or sync takes
it). A row is never edited: an ask is the fold of its events, in order. An ask has one id
(`a-<8 hex>`) and one of four states: `open`, `answered` (the owner told USER; his turn), `done`,
`dropped`.

WORDS. A capture row holds no words of the ask, only who, where from and when. Words exist only as
a title, a "done when", a note or a reason an owner wrote, one line each. For a private or isolated
owner, or while the privacy list is `undecided`, NO words are written: every agent runs as the same
user and can open the file, and it is never pruned. Such an ask shows `(private)` as its title.

WHO WRITES: a proven session (its process tree, not a name) or the human, as `cct inbox done`
proves them. WHO READS an open row: its owner, an agent of the owner's fleet, `cct-master`, the
human; `privacy.row_hidden` (the caller proven, never a name given) comes on top, so a private
fleet's row is left out for everybody outside it, with no count and no hint.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import sys
import time
from typing import TYPE_CHECKING, Any

from . import commands, items, jsonlappend, privacy, privdirs, provenance
from . import mapping as mapping_mod
from .errors import EXIT_BLOCKED, EXIT_OK, CctError, usage
from .resolve import World

if TYPE_CHECKING:
    from .config import Config

__all__ = ["MASTER", "STATES", "command", "fold", "path", "shown"]

MASTER = "cct-master"
HUMAN = items.HUMAN
STATES = ("open", "answered", "done", "dropped")
FINAL = ("done", "dropped")
SOURCES = ("chat", "call", "phone", "terminal")
FIRST_MIN = 30  # an ask with no `set` after this long is overdue ("no done-when")
NEXT_MAX_MIN = 24 * 60
SHOW_DAYS = 7  # dropped asks stay in the plain list this long
TITLE_MAX, WHEN_MAX, NOTE_MAX, WHY_MAX = 120, 200, 200, 120
PRIVATE_TITLE = "(private)"
UNDECIDED = "the privacy list cannot be read: asks may be missing"
# control, line separators, half characters (a stray byte) and text-direction characters
_CTRL = re.compile(
    "[\x00-\x1f\x7f-\x9f\u2028\u2029\u200e\u200f\u202a-\u202e\u2066-\u2069\ud800-\udfff]+"
)
_REF = re.compile(r"[A-Za-z0-9_-]{1,40}")
_ID = re.compile(r"a-[0-9a-f]{8}")
USAGE = commands.USAGES["ask"]
_CACHE: dict[str, tuple[tuple[int, int, int, int], dict[str, dict[str, Any]]]] = {}


def path(cfg: Config) -> str:
    """The one file of every ask."""
    return os.path.join(cfg.cct_dir, "asks.jsonl")


def _line(text: object, most: int) -> str:
    """One line: control characters out, cut to `most` characters."""
    return _CTRL.sub(" ", str(text)).strip()[:most]


# ---- the fold


def _opened(asks: dict[str, dict[str, Any]], aid: str, ev: dict[str, Any]) -> None:
    owner, owner_id = ev.get("owner"), ev.get("owner_id")
    if aid in asks or not (isinstance(owner, str) and owner and isinstance(owner_id, str)):
        return
    asks[aid] = {
        "id": aid,
        "src": _line(ev.get("src") or "", 16),
        "ref": _line(ev.get("ref") or "", 40),
        "owner": _line(owner, 64),
        "owner_id": owner_id,
        "opened": ev.get("ts"),
        "state": "open",
        "title": "",
        "done_when": "",
        "due": 0,
        "note": "",
        "by": _line(ev.get("by") or "", 64),
        "why": "",
        "changed": ev.get("ts"),
        "stamp": {},
    }


def _int(x: object) -> bool:
    return type(x) is int


def _apply(asks: dict[str, dict[str, Any]], ev: dict[str, Any]) -> None:
    kind, aid = ev.get("ev"), ev.get("id")
    if not isinstance(aid, str) or not _ID.fullmatch(aid):
        return
    if not _int(ev.get("ts")) or ("due" in ev and not _int(ev["due"])):
        return  # one bad line must not break the list for everybody
    if kind == "open":
        _opened(asks, aid, ev)
    if aid not in asks:  # a bad `open`, or an event of an ask this file does not hold
        return
    a = asks[aid]
    for key in privacy.STAMP_KEYS:
        if ev.get(key):
            was = set(a["stamp"].get(key, "").split(","))
            a["stamp"][key] = ",".join(sorted((was | set(str(ev[key]).split(","))) - {""}))
    if kind != "open" and a["state"] not in FINAL:  # a finished ask stays finished
        _change(a, kind, ev)


def _change(a: dict[str, Any], kind: object, ev: dict[str, Any]) -> None:
    a["changed"], a["by"] = ev.get("ts"), _line(ev.get("by") or "", 64)
    if kind == "set":
        a.update(
            {
                k: _line(ev[k], n)
                for k, n in (("title", TITLE_MAX), ("done_when", WHEN_MAX))
                if k in ev
            }
        )
        a["state"] = "open"  # new work on an answered ask: it is open again
    elif kind == "note":
        a["note"] = _line(ev.get("note") or "", NOTE_MAX)
    elif kind == "hand":
        a["owner"] = _line(ev.get("owner") or a["owner"], 64)
        a["owner_id"] = str(ev.get("owner_id") or "")
    elif kind in ("answered", "done", "dropped"):
        a["state"] = kind
        a["why"] = _line(ev.get("why") or "", WHY_MAX)
    if "due" in ev and kind in ("set", "note"):
        a["due"] = ev["due"]


def fold(cfg: Config) -> dict[str, dict[str, Any]]:
    """Every ask of the WHOLE file, by id. Raises CctError when the file is there and unreadable.

    Never only a tail: an old open ask is the one the ledger is for. Cached by size and inode.
    """
    p = path(cfg)
    try:
        fd = jsonlappend.open_read(p)
    except FileNotFoundError:
        return {}
    except OSError as e:
        raise CctError(
            f"cct ask: the ledger cannot be read ({e.strerror}); say so, never 'no asks'", 1
        ) from e
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(f.fileno())
        key = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
        hit = _CACHE.get(p)
        if hit and hit[0] == key:
            return hit[1]
        asks: dict[str, dict[str, Any]] = {}
        for raw in f:  # line by line: the file only grows
            try:
                ev = json.loads(raw)
            except (ValueError, RecursionError):
                continue
            if isinstance(ev, dict):
                _apply(asks, ev)
    _CACHE[p] = (key, asks)
    return asks


# ---- who


def _fail(verb: str, why: str) -> CctError:
    return CctError(f"cct ask {verb}: refused: {why}", EXIT_BLOCKED)


def actor(cfg: Config, world: World, verb: str) -> str:
    """The proven session that is writing, or HUMAN. Nobody else: a name is no proof."""
    me = provenance.proven_name(cfg, world)
    if me:
        return me
    try:
        return items.closer(cfg, world, {})
    except CctError:
        raise _fail(verb, "only a proven session or the human may use the ask ledger") from None


def _fleet_of(cfg: Config, name: str) -> set[str]:
    return privacy.fleets_of(cfg, name) - {"", privacy.UNPLACED}


def _words_ok(cfg: Config, a: dict[str, Any]) -> bool:
    """Words are written only for an owner who is surely not private."""
    return not (a["stamp"] or privacy.is_private(cfg, a["owner"]) or privacy.undecided(cfg))


def _names(cfg: Config) -> dict[str, str]:
    """The current name of every agent by its cct_uuid, from the host's own mappings."""
    out = {}
    for n in mapping_mod.all_names(cfg):
        if ident := str((mapping_mod.load_listing(cfg, n) or {}).get("cct_uuid") or ""):
            out[ident] = n
    return out


def _live(a: dict[str, Any], names: dict[str, str]) -> dict[str, Any]:
    """A COPY of the folded ask (the fold is cached) under its owner's name of NOW, by id.

    No agent holds the id any more: the stored name stays for the display and `active` is False,
    so no name check (words, fleet, hand-over) is ever made against a name somebody else may hold.
    """
    now = names.get(a["owner_id"])
    return {**a, "stamp": dict(a["stamp"]), "owner": now or a["owner"], "active": bool(now)}


def _is_owner(cfg: Config, a: dict[str, Any], viewer: str) -> bool:
    """By cct_uuid, not by name: a renamed owner keeps its ask, a name reused has none."""
    ident = privacy._self(cfg, viewer)[1]  # noqa: SLF001 -- the host's own record of the caller
    return bool(ident) and ident == a["owner_id"]


def _may_read(cfg: Config, a: dict[str, Any], viewer: str) -> bool:
    if privacy.row_hidden(cfg, {**a["stamp"]}, (a["owner"], a["owner_id"]), (), None):
        return False
    if viewer in (HUMAN, MASTER) or _is_owner(cfg, a, viewer):
        return True
    mine = privacy._self(cfg, viewer)[0]  # noqa: SLF001
    return a["active"] and bool(mine) and mine in _fleet_of(cfg, a["owner"])


def _write(
    cfg: Config, who: str, ev: str, aid: str, prior: dict[str, Any] | None, **fields: Any
) -> None:
    names = [n for n in ((prior or {}).get("owner"), fields.get("owner")) if n]
    row = {
        "ev": ev,
        "id": aid,
        "by": who,
        **fields,
        **privacy.stamp(cfg, *names, prior=(prior or {}).get("stamp")),
    }
    try:
        privdirs.makedirs(cfg.cct_dir)
        jsonlappend.append(path(cfg), row)
    except OSError as e:  # never the words, not even their start
        raise CctError(f"cct ask: could not write the ledger ({e.strerror})", 1) from e


def _pick(cfg: Config, aid: str, who: str, verb: str) -> dict[str, Any]:
    """The ask `aid` for a writer who may change it; one answer for 'none' and 'not yours'."""
    found = fold(cfg).get(aid)
    a = _live(found, _names(cfg)) if found else None
    if (
        not a
        or not (who in (HUMAN, MASTER) or _is_owner(cfg, a, who))
        or not _may_read(cfg, a, who)
    ):
        raise _fail(verb, f"no such ask {aid}")
    if a["state"] in FINAL:
        raise _fail(verb, f"{aid} is {a['state']}: a finished ask is not changed")
    return a


def _next(opts: dict[str, str], now: int) -> int:
    word = opts.get("next", "")
    if not word:
        return 0
    m = re.fullmatch(r"(\d{1,4})([mh])", word)
    mins = int(m[1]) * (60 if m[2] == "h" else 1) if m else 0
    if not 1 <= mins <= NEXT_MAX_MIN:
        raise usage(f"cct ask: --next is <n>m or <n>h, at most 24h — {USAGE}")
    return now + mins * 60


# ---- the list


def _row(a: dict[str, Any], now: int, words: bool, owner: str) -> dict[str, Any]:
    due = a["due"] or (int(a["opened"] or now) + FIRST_MIN * 60)
    out = {
        "id": a["id"],
        "state": a["state"],
        "owner": owner,
        "src": a["src"],
        "age_min": max(0, now - int(a["opened"] or now)) // 60,
        "due_in_min": (due - now) // 60,
        "overdue": a["state"] == "open" and now > due,
        "title": (a["title"] if words else PRIVATE_TITLE) or "(no title yet)",
        "done_when": a["done_when"] if words else "",
        "note": a["note"] if words else "",
    }
    if a["state"] in ("answered", "dropped", "done"):
        out["by"] = a["by"]
        out["why"] = a["why"] if words else ""
    return out


def shown(cfg: Config, viewer: str, *, everything: bool = False) -> list[dict[str, Any]]:
    """The asks `viewer` (a proven name or HUMAN) may read: overdue first, then the oldest."""
    now = int(time.time())
    out = []
    names = _names(cfg)
    for stored in fold(cfg).values():
        a = _live(stored, names)
        if not _may_read(cfg, a, viewer):
            continue
        if a["state"] == "done" and not everything:
            continue
        if (
            a["state"] == "dropped"
            and not everything
            and now - int(a["changed"] or 0) > SHOW_DAYS * 86400
        ):
            continue
        out.append(_row(a, now, _words_ok(cfg, a), a["owner"]))
    out.sort(key=lambda r: (not r["overdue"], r["state"] != "open", -r["age_min"]))
    return out


# ---- the verbs


def _opts(
    argv: list[str], valued: tuple[str, ...], bools: tuple[str, ...] = ()
) -> tuple[dict[str, str], list[str]]:
    opts: dict[str, str] = {}
    rest: list[str] = []
    it = iter(argv)
    for a in it:
        if a in bools:
            opts[a[2:]] = "1"
        elif a in valued:
            val = next(it, None)
            if val is None:
                raise usage(f"cct ask: {a} needs a value — {USAGE}")
            opts[a[2:].replace("-", "_")] = val
        elif a.startswith("--"):
            raise usage(f"cct ask: unknown flag {a} — {USAGE}")
        else:
            rest.append(a)
    return opts, rest


def _need(rest: list[str], n: int, verb: str) -> list[str]:
    if len(rest) != n:
        raise usage(f"cct ask {verb}: expected {n} argument(s) — {USAGE}")
    return rest


def _add(cfg: Config, who: str, argv: list[str]) -> int:
    opts, rest = _opts(argv, ("--src", "--ref"))
    (owner,) = _need(rest, 1, "add")
    src = opts.get("src", "terminal")
    if src not in SOURCES:
        raise usage(f"cct ask add: --src is one of {', '.join(SOURCES)} — {USAGE}")
    ident = str((mapping_mod.load_listing(cfg, owner) or {}).get("cct_uuid") or "")
    if not ident or who not in (HUMAN, MASTER, owner):
        raise _fail("add", f"no such agent {owner}")
    if "ref" in opts and not _REF.fullmatch(opts["ref"]):
        raise usage(f"cct ask add: --ref is letters, digits, - and _ (40 at most) — {USAGE}")
    ref = opts.get("ref", "") if _words_ok(cfg, {"stamp": {}, "owner": owner}) else ""
    aid = "a-" + secrets.token_hex(4)
    while aid in fold(cfg):
        aid = "a-" + secrets.token_hex(4)
    _write(
        cfg,
        who,
        "open",
        aid,
        None,
        owner=owner,
        owner_id=ident,
        src=src,
        ref=ref,
    )
    print(aid)
    return EXIT_OK


def _set(cfg: Config, who: str, argv: list[str], verb: str) -> int:
    flags = {
        "set": ("--title", "--done-when", "--next"),
        "note": ("--next",),
        "drop": ("--why",),
    }.get(verb, ())
    opts, rest = _opts(argv, flags)
    if verb == "note":
        aid, text = _need(rest, 2, verb)
        opts["note"] = text
    else:
        (aid,) = _need(rest, 1, verb)
    due = _next(opts, int(time.time()))
    a = _pick(cfg, aid, who, verb)
    words = {
        k: _line(opts[k], n)
        for k, n in (
            ("title", TITLE_MAX),
            ("done_when", WHEN_MAX),
            ("note", NOTE_MAX),
            ("why", WHY_MAX),
        )
        if k in opts
    }
    if verb == "drop" and not words.get("why"):
        raise usage(f"cct ask drop: --why is needed — {USAGE}")
    if words and not _words_ok(cfg, a):
        if verb != "drop":
            raise _fail(
                verb, "this ask is private: only --next is kept, no words are written for it"
            )
        words = {"why": ""}  # a private ask is dropped with a reason that is not kept
    fields: dict[str, Any] = {}
    if due:
        fields["due"] = due
    if verb in ("set", "note"):
        fields.update({k: v for k, v in words.items() if k != "why"})
        if verb == "set" and not (fields or due):
            raise usage(f"cct ask set: nothing to set — {USAGE}")
    else:
        fields.update(words)
    ev = {"set": "set", "note": "note", "answer": "answered", "done": "done", "drop": "dropped"}[
        verb
    ]
    _write(cfg, who, ev, aid, a, **fields)
    print(aid)
    return EXIT_OK


def _hand(cfg: Config, who: str, argv: list[str]) -> int:
    aid, new = _need(_opts(argv, ())[1], 2, "hand")
    a = _pick(cfg, aid, who, "hand")
    ident = str((mapping_mod.load_listing(cfg, new) or {}).get("cct_uuid") or "")
    private = bool(a["stamp"]) or privacy.is_private(cfg, a["owner"]) or privacy.undecided(cfg)
    there = privacy.fleets_of(cfg, new)
    # a private ask moves inside one fleet: exactly one, placed, and the owner's own
    same = len(there) == 1 and there == privacy.fleets_of(cfg, a["owner"]) != {privacy.UNPLACED}
    if not ident or (private and not same):
        raise _fail("hand", f"no such agent {new}")  # one answer for both, no hint
    _write(cfg, who, "hand", aid, a, owner=new, owner_id=ident)
    print(aid)
    return EXIT_OK


def _ls(cfg: Config, viewer: str, argv: list[str]) -> int:
    opts, rest = _opts(argv, (), ("--all", "--json"))
    _need(rest, 0, "ls")
    rows = shown(cfg, viewer, everything="all" in opts)
    blind = privacy.undecided(cfg)  # the same line whether or not a row was left out
    if "json" in opts:
        print(json.dumps({"asks": rows, **({"notice": UNDECIDED} if blind else {})}, indent=2))
        return EXIT_OK
    if blind:
        print(f"cct ask: {UNDECIDED}", file=sys.stderr)
    for r in rows:
        late = f"overdue {-r['due_in_min']}m" if r["overdue"] else f"due in {r['due_in_min']}m"
        who = f" by {r['by']}" if "by" in r else ""
        why = f" ({r['why']})" if r.get("why") else ""
        why += f" [{r['note']}]" if r["note"] else ""
        head = f"{r['id']}  {r['state']:<8} {r['owner']}  {r['src']}  {r['age_min']}m old"
        print(f"{head}  {late}  {r['title']}{who}{why}")
    if not rows and not blind:
        print("cct ask: no asks", file=sys.stderr)
    return EXIT_OK


def command(cfg: Config, argv: list[str]) -> int:
    """`cct ask ls|add|set|note|answer|done|drop|hand`."""
    verb, rest = (argv[0], argv[1:]) if argv else ("", [])
    if verb not in ("ls", "add", "set", "note", "answer", "done", "drop", "hand"):
        raise usage(USAGE)
    who = actor(cfg, World(cfg), verb)
    if verb == "ls":
        return _ls(cfg, who, rest)
    if verb == "add":
        return _add(cfg, who, rest)
    if verb == "hand":
        return _hand(cfg, who, rest)
    return _set(cfg, who, rest, verb)
