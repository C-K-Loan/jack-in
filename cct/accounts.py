"""cct account — ENGINE-GENERIC subscription accounts (ACC, v1.1 generalization).

Account is engine-generic: each engine driver (engines.py) declares its
config-home env var, the base dir, which subpaths are symlink-SHARED across
accounts for resume continuity (claude: projects/; codex: sessions/), the creds
file, and whether the config home must be pre-created. `account add/ls/switch/
set-fleet` dispatch through the driver, never claude-special-cased.

API-KEY engines (opencode/OpenRouter) are NOT accounts — that's the fleet-key
mechanism; `--account` on them refuses with a fleet-key pointer (ACC-07).

The DEFAULT account prepends NO env (ACC-04/ACC-10: byte-identical to
no-account) — that guarantee lives in lifecycle._account_env, unchanged by this
refactor.
"""

from __future__ import annotations

import glob
import os
import sys
from typing import TYPE_CHECKING, Any

from . import db, dbsmall, engines, historykeep, privdirs
from .errors import EXIT_FAILED, failed, usage
from .jsonio import read_json, write_json_atomic

if TYPE_CHECKING:
    from typing import TextIO

    from .config import Config
    from .engines import Engine
    from .resolve import World

KEEP_CMD = "cct account keep-history"
DEFAULT_NAMES = ("a", "default", "main")


def canonical(account: str, what: str = "account name") -> str:
    """The ONE spelling of an account name, "" for the default account in any of its names.

    Checks, config homes, token files and records all use this string: `--account B` was checked
    as `b` and then looked for in `<base>-B`.
    """
    from . import names

    x = names.slug(account or "")
    return "" if not x or x in DEFAULT_NAMES else names.validate_name(x, what=what)


def _home(cfg: Config, eng: Engine, account: str) -> str:
    x = canonical(account)
    return eng.account_dir(cfg, x) if x else eng.account_base(cfg)


def _conversation(store: str, uuid: str, cwd: str) -> str:
    """The conversation file of `uuid` in `store`, relative to it ("" = none there).

    claude keeps `<project>/<uuid>.jsonl`, codex `<y>/<m>/<d>/rollout-*-<uuid>.jsonl`; a subagent's
    file lies deeper and is not it. Of several copies: the one the engine opens from `cwd`, else
    the newest.
    """
    from .transcripts import encode

    ident = glob.escape(uuid)
    found: list[str] = []
    for pattern in (f"*/{ident}.jsonl", f"*/*/*/rollout-*-{ident}.jsonl"):
        found += glob.glob(os.path.join(glob.escape(store), pattern))
    here = os.path.join(store, encode(cwd), f"{uuid}.jsonl")
    best = here if here in found else max(found, key=os.path.getmtime, default="")
    return os.path.relpath(best, store) if best else ""


def _behind(src: str, dst: str) -> str:
    """Why `dst` does not carry all of conversation `src` ("" when it does, or goes on from it)."""
    chunk = 1 << 20
    try:
        with open(src, "rb") as a, open(dst, "rb") as b:
            while want := a.read(chunk):
                got = b.read(len(want))
                if got != want:
                    older = want.startswith(got)
                    return "holds an older copy of it" if older else "holds a different copy of it"
    except FileNotFoundError:
        return "does not hold it in that folder"
    except OSError as e:
        return f"cannot be compared with it ({e.strerror})"
    return ""


def refuse_split(
    cfg: Config, eng: Engine, name: str, m: dict[str, Any], new: str, *uuids: str
) -> None:
    """Refuse to resume `name` under account `new` when it would not go on from where it is.

    A home that was logged in before `cct account add` has a real directory where the shared store
    should be linked. The engine then finds nothing there, or an old copy somebody made by hand,
    and the agent goes on from that. So the new store must hold each conversation in `uuids` at the
    same place, with everything the recorded account's store has.
    """
    was, now = _home(cfg, eng, m.get("account") or ""), _home(cfg, eng, new)
    for sub in eng.shared_subpaths:
        here, there = os.path.join(was, sub), os.path.join(now, sub)
        if os.path.realpath(here) == os.path.realpath(there):
            continue
        for uuid in filter(None, dict.fromkeys(uuids)):
            rel = _conversation(here, uuid, str(m.get("cwd") or ""))
            src, dst = os.path.join(here, rel), os.path.join(there, rel)
            why = _behind(src, dst) if rel else ""  # no conversation yet: nothing to lose
            if why:
                raise failed(
                    f"cct: '{name}' cannot move to account '{canonical(new) or 'a'}': that account"
                    f" has its own conversation store ({there}), which {why}, so the agent would"
                    " lose its conversation or go on from an old state. Nothing was changed.\n"
                    f"       To carry it: stop the agent (`cct kill {name}`), move {dst} aside if"
                    f" it exists, copy {src} there (and the folder {src.removesuffix('.jsonl')}"
                    " if there is one), then run this again."
                )


def _is_set_up(cfg: Config, x: str) -> bool:
    """Is `x` logged in for at least one account engine on this host?"""
    return any(
        os.path.isfile(os.path.join(e.account_dir(cfg, x), e.creds_file))
        for e in engines.ENGINES.values()
        if e.supports_account and e.config_home_env
    )


def _account_engine(cfg: Config, engine_name: str) -> Engine:
    """The engine driver, requiring it to be an ACCOUNT (subscription) engine.

    Key-based engines refuse with a fleet-key hint (ACC-07).
    """
    eng = engines.get(cfg, engine_name)
    if not eng.supports_account or not eng.config_home_env:
        raise usage(
            f"cct account: '{eng.name}' is a key-based engine, not a "
            f"subscription account. Use per-fleet keys instead: "
            f"{cfg.key_dir}/<fleet>.key (see cct up --fleet / --project)."
        )
    return eng


def add(
    cfg: Config, _world: World, x: str, *, engine: str = "claude", out: TextIO | None = None
) -> int:
    """Scaffold a non-default account dir for `engine` (ACC-01, engine-generic).

    Symlinks the driver's shared subpaths to the default account's store so resume works
    across accounts.
    """
    out = sys.stderr if out is None else out
    raw, x = x, canonical(x)
    if not x:
        raise usage(f"cct account add: '{raw or ''}'/'a'/'default' is the built-in account")
    eng = _account_engine(cfg, engine)
    base = eng.account_base(cfg)
    acct_dir = eng.account_dir(cfg, x)
    for sub in eng.shared_subpaths:
        own, shared = os.path.join(acct_dir, sub), os.path.join(base, sub)
        if os.path.isdir(own) and os.path.realpath(own) != os.path.realpath(shared):
            if os.path.islink(own):
                continue  # a link to the wrong place is repaired below
            raise failed(
                f"cct account add: {own} is a real directory (this home was logged in before"
                f" `cct account add`), so its conversations are not shared. Nothing was changed."
                f" Merge what is in it into {shared} (both may have the same project folders; keep"
                " the longer copy of a conversation), move the old directory aside, then run this"
                " again."
            )
    privdirs.makedirs(acct_dir)
    if eng.account_mkdir:  # codex REQUIRES base to exist
        privdirs.makedirs(base)

    # symlink each shared subpath to the DEFAULT account's store (resume
    # continuity). Per-driver: no cwd-encode walk is forced on flat-store codex.
    for sub in eng.shared_subpaths:
        shared = os.path.join(base, sub)
        privdirs.makedirs(shared)
        link = os.path.join(acct_dir, sub)
        _ensure_symlink(link, shared, out)

    if os.path.isfile(os.path.join(acct_dir, eng.creds_file)):
        print(
            f"cct account: '{x}' [{eng.name}] scaffolded ({acct_dir}) — already has creds", file=out
        )
    else:
        print(
            f"cct account: '{x}' [{eng.name}] scaffolded ({acct_dir}, "
            f"{'/'.join(eng.shared_subpaths)} → shared). Log in under "
            f"{eng.config_home_env}={acct_dir}, then it's ready.",
            file=out,
        )
    return _keep([acct_dir], out) if eng.expires_history else 0


def _keep(homes: list[str], out: TextIO) -> int:
    """Switch the engine's own transcript cleanup off in `homes`; a refusal is said, rc 1."""
    rc = 0
    for home in homes:
        try:
            wrote = historykeep.ensure(home)
        except historykeep.RefusedError as e:
            print(f"cct account: {e}; left as it is. Old transcripts there may be", file=out)
            print(
                f"  deleted by the engine: fix the file, then run `{KEEP_CMD}`",
                file=out,
            )
            rc = EXIT_FAILED
            continue
        what = "set to" if wrote else "already at least"
        print(f"cct account: {home}: {historykeep.KEY} {what} {historykeep.DAYS}", file=out)
    return rc


def homes(cfg: Config, eng: Engine) -> list[str]:
    """The config homes of `eng` that exist here: the default one, then each `<base>-<x>`."""
    base = eng.account_base(cfg)
    parent, prefix = os.path.dirname(base) or "/", os.path.basename(base) + "-"
    try:
        entries = sorted(os.listdir(parent))
    except OSError:
        entries = []
    found = [os.path.join(parent, e) for e in entries if e.startswith(prefix)]
    marks = (eng.creds_file, *eng.shared_subpaths)
    # some other tool's `<base>-<word>` (no login and no store) is not an account home
    other = [d for d in found if any(os.path.lexists(os.path.join(d, m)) for m in marks)]
    return [d for d in (base, *other) if os.path.isdir(d)]


def keep_history(cfg: Config, *, engine: str = "claude", out: TextIO | None = None) -> int:
    """`cct account keep-history`: every config home here keeps its old transcripts."""
    eng = _account_engine(cfg, engine)
    if not eng.expires_history:
        raise usage(f"cct account: cct knows no transcript cleanup setting for {eng.name}")
    return _keep(homes(cfg, eng), sys.stderr if out is None else out)


def _ensure_symlink(link: str, target: str, out: TextIO) -> None:
    """(Re)point link -> target; repair a broken/wrong symlink (ACC-01)."""
    if os.path.islink(link) or os.path.exists(link):
        if os.path.realpath(link) == os.path.realpath(target):
            return
        if os.path.islink(link) or not os.path.isdir(link):
            try:
                os.unlink(link)
            except OSError:
                return
            os.symlink(target, link)
            print(f"cct account: repaired {os.path.basename(link)} symlink", file=out)
    else:
        os.symlink(target, link)


def ls(cfg: Config, _world: World, *, engine: str = "claude", out: TextIO | None = None) -> int:
    """List configured accounts for `engine` and the fleet -> account map."""
    out = sys.stdout if out is None else out
    eng = _account_engine(cfg, engine)
    base = eng.account_base(cfg)
    print(f"{eng.name} accounts:", file=out)
    print(f"  a (default)  {base}", file=out)
    for d in homes(cfg, eng):
        if d == base:
            continue
        x = d[len(base) + 1 :]
        creds = "ok" if os.path.isfile(os.path.join(d, eng.creds_file)) else "MISSING-login"
        shares = []
        for sub in eng.shared_subpaths:
            link = os.path.join(d, sub)
            shared = os.path.realpath(os.path.join(base, sub))
            shares.append(
                f"{sub}:{'shared' if os.path.realpath(link) == shared else 'NOT-SHARED!'}"
            )
        print(f"  {x:<12} {d}   creds:{creds}  {' '.join(shares)}", file=out)
    fmap = (
        dbsmall.read_config(cfg, "account_ownership")
        if db.enabled(cfg, "account_ownership")
        else read_json(cfg.acct_map)
    )
    if isinstance(fmap, dict) and fmap:
        print(f"fleet → account map ({cfg.acct_map}):", file=out)
        for k, v in fmap.items():
            print(f"  {k} → {v}", file=out)
    return 0


def set_fleet(
    cfg: Config,
    _world: World,
    fleet: str,
    account: str,
    *,
    hint: bool = True,
    out: TextIO | None = None,
) -> int:
    """Map a fleet to a non-default account, or clear it back to the default (ACC-05)."""
    out = sys.stderr if out is None else out
    if not fleet or not account:
        raise usage("cct account set-fleet <fleet> <account|a>")
    account = canonical(account)
    clear = not account
    if account and not _is_set_up(cfg, account):
        raise usage(
            f"cct account set-fleet: account '{account}' is not set up on this host, and every"
            f" later spawn in '{fleet}' would be refused. Run: cct account add {account}"
        )
    if db.enabled(cfg, "account_ownership"):
        args = {"action": "remove" if clear else "put", "key": fleet, "value": account}
        dbsmall.write(cfg, "account_ownership", "edit", args)
    else:
        privdirs.makedirs(os.path.dirname(cfg.acct_map) or ".")
        d = read_json(cfg.acct_map)
        if not isinstance(d, dict):
            d = {}
        if clear:
            d.pop(fleet, None)
        else:
            d[fleet] = account
        write_json_atomic(cfg.acct_map, d, indent=2)
    msg = f"cleared {fleet} → default a" if clear else f"set {fleet} → {account}"
    print(f"cct account: {msg}", file=out)
    # ACC-13: set-fleet only changes the DEFAULT for future spawns — LIVE members don't move. Point
    # the operator at the mover so the set-fleet/live-agents split never silently surprises them.
    if hint and account:
        print(f"  (live members do NOT move — run: cct switch --fleet {fleet} {account})", file=out)
    return 0
