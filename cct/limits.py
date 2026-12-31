"""Org/fleet resource limits for the cgroup runner: parse, default, merge, and apply to systemd.

WHERE THEY LIVE. In the scoped settings store (`cct settings`, scope org=<org> or fleet=<fleet>,
key `limits`), so they replicate with the rest of the registry through the central DB when the
`settings` store is on, and are host-local (settings.json) otherwise. No schema change.

DEFAULTS (approved by cct-master, percent of MemTotal so every host adapts):
  host guard  cct.slice        MemoryHigh 80%, MemoryMax 88%, TasksMax 16000, CPUQuota (ncpu-1)*100%
  per org     cct-<org>.slice  MemoryHigh 40%, MemoryMax 55%, MemorySwapMax 0, TasksMax 4000,
                               CPUWeight 100 (fair share; no quota)
  per fleet   only when set, else the fleet shares its org slice.
Memory/pids/cpu keys are applied only where that controller is delegated to the user manager
(one host has memory+pids, another cpu+memory+pids). Without memory or pids a launch is refused
(`ensure`); without cpu its keys are stored and ignored with a note.

WHO MAY WRITE. Only the human (isolation.gate, the shared check): a cap set too low kills every
agent of an org as surely as one set too high frees them. No value may be below FLOOR, the least one
agent runs in. A `%` size keeps its percent beside the bytes, so each host resolves its own.

HITTING A LIMIT: MemoryHigh throttles and reclaims inside THAT slice; MemoryMax OOM-kills inside
it (the agent scope's OOMPolicy=kill takes that agent whole). The machine is guarded by cct.slice.
"""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import sys
from typing import TYPE_CHECKING, Any

from . import runner
from .errors import EXIT_FAILED, CctError, usage

if TYPE_CHECKING:
    from .config import Config

__all__ = [
    "defaults",
    "delegated_controllers",
    "effective",
    "ensure",
    "host_defaults",
    "parse_pairs",
    "parse_size",
    "properties",
]

KEYS = ("mem_high", "mem_max", "swap_max", "cpu_quota", "cpu_weight", "pids")
_SIZE = re.compile(r"^(\d+(?:\.\d+)?)([KMGT]?)(B?)$", re.IGNORECASE)
_UNIT = {"": 1, "K": 1 << 10, "M": 1 << 20, "G": 1 << 30, "T": 1 << 40}
SETTING_KEY = "limits"
PCT = "pct"  # stored beside the byte values: {key: percent}, which wins on every host that knows it
# The least one agent (engine, its MCP servers, a build) runs in; anything lower only kills it.
FLOOR = {"mem_max": 512 << 20, "mem_high": 256 << 20, "cpu_quota": 10, "pids": 64}
_SIZED = {"mem": "mem_max", "mem_high": "mem_high", "swap": "swap_max"}
# systemd keeps a property until told otherwise, so an unset key is sent as "no limit".
NO_LIMIT = (
    ("memory", "mem_high", "MemoryHigh=infinity"),
    ("memory", "mem_max", "MemoryMax=infinity"),
    ("memory", "swap_max", "MemorySwapMax=infinity"),
    ("pids", "pids", "TasksMax=infinity"),
    ("cpu", "cpu_quota", "CPUQuota="),
    ("cpu", "cpu_weight", "CPUWeight="),
)
HOST_SLICE = "cct.slice"
REQUIRED = frozenset({"memory", "pids"})  # without these a slice bounds nothing that matters


def mem_total(path: str = "/proc/meminfo") -> int:
    """Bytes of RAM on this host (/proc/meminfo)."""
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("MemTotal:"):
                    return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    return 8 << 30  # unreadable: a modest, finite guess beats no limit


def parse_size(text: str, total: int) -> int:
    """`8G`, `512M`, `1048576` or `40%` (of `total`) as bytes; a usage error otherwise."""
    t = str(text).strip()
    if t.endswith("%"):
        try:
            pct = float(t[:-1])
        except ValueError:
            raise usage(f"cct org set-limits: {text!r} is not a size") from None
        if not 0 < pct <= 100:
            raise usage(f"cct org set-limits: {text!r} must be between 0% and 100%")
        return int(total * pct / 100)
    m = _SIZE.fullmatch(t)
    if not m or float(m.group(1)) <= 0:
        raise usage(f"cct org set-limits: {text!r} is not a size (8G, 512M, 40%)")
    return int(float(m.group(1)) * _UNIT[m.group(2).upper()])


def _int_between(v: str, lo: int, hi: int, what: str) -> int:
    if not v.isdigit() or not lo <= int(v) <= hi:
        raise usage(f"cct org set-limits: {what} must be a number from {lo} to {hi}")
    return int(v)


def _cpu(v: str) -> int:
    m = re.fullmatch(r"(\d+)%", v)
    if not m or int(m.group(1)) <= 0:
        raise usage(f"cct org set-limits: cpu={v!r} must look like 400%")
    return int(m.group(1))


def _parse_one(k: str, v: str, total: int) -> tuple[str, int]:
    sized = {"mem": "mem_max", "mem_high": "mem_high"}
    if k in sized:
        return sized[k], parse_size(v, total)
    if k == "swap":
        return "swap_max", 0 if v == "0" else parse_size(v, total)
    if k == "cpu":
        return "cpu_quota", _cpu(v)
    if k == "weight":
        return "cpu_weight", _int_between(v, 1, 10000, "weight")
    if k == "pids":
        return "pids", _int_between(v, 1, 4194304, "pids")
    raise usage(f"cct org set-limits: unknown key {k!r} (mem, mem_high, swap, cpu, weight, pids)")


def _check_floor(key: str, val: int, shown: str) -> None:
    low = FLOOR.get(key, 0)
    if val >= low:
        return
    if key in ("mem_max", "mem_high"):
        need = f"{low >> 20}M (a number without a unit is bytes: write 8G, 512M or 40%)"
    else:
        need = f"{low}%" if key == "cpu_quota" else str(low)
    raise usage(f"cct org set-limits: {shown} is too low to run one agent; the least is {need}")


def percents(args: list[str]) -> dict[str, float]:
    """The `%` sizes of already validated pairs as {key: percent} (mem also derives mem_high)."""
    given = dict(a.split("=", 1) for a in args)
    out = {_SIZED[k]: float(v[:-1]) for k, v in given.items() if k in _SIZED and v.endswith("%")}
    if "mem_max" in out and "mem_high" not in given:
        out["mem_high"] = out["mem_max"] * 0.9
    return out


def parse_pairs(args: list[str], total: int | None = None) -> dict[str, Any]:
    """`mem=8G cpu=400% pids=4000 [mem_high=.. swap=..]` as a validated limits dict.

    `mem=X` sets the hard cap and, unless `mem_high` is given, a throttle point at 90% of it.
    """
    total = mem_total() if total is None else total
    out: dict[str, Any] = {}
    for a in args:
        k, sep, v = a.partition("=")
        if not sep or not v:
            raise usage(f"cct org set-limits: {a!r} is not key=value")
        key, val = _parse_one(k, v, total)
        _check_floor(key, val, a)
        out[key] = val
    if "mem_max" in out and "mem_high" not in out:
        out["mem_high"] = int(out["mem_max"] * 0.9)
    if "mem_max" in out and out["mem_high"] > out["mem_max"]:
        raise usage("cct org set-limits: mem_high must not exceed mem (the hard cap)")
    return out


def host_defaults(total: int, ncpu: int) -> dict[str, Any]:
    """The `cct.slice` guard: the machine never goes below ~12% RAM / one core for the system."""
    return {
        "mem_high": int(total * 0.80),
        "mem_max": int(total * 0.88),
        "pids": 16000,
        "cpu_quota": max(1, ncpu - 1) * 100,
    }


def defaults(total: int) -> dict[str, Any]:
    """The per-org slice limits when nothing is set."""
    return {
        "mem_high": int(total * 0.40),
        "mem_max": int(total * 0.55),
        "swap_max": 0,
        "pids": 4000,
        "cpu_weight": 100,
    }


def _damaged_pct(pct: Any) -> bool:
    """True for percents `set-limits` never writes (a dict of known keys, each in (0, 100])."""
    if not isinstance(pct, dict):
        return True
    return any(
        k not in KEYS or isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 < v <= 100
        for k, v in pct.items()
    )


def _damaged_value(val: Any) -> bool:
    """True for a value `set-limits` never writes (`{}` = cleared; only swap may be 0)."""
    if not isinstance(val, dict):
        return True
    known = {k: v for k, v in val.items() if k in KEYS}  # an extra key beside good ones is ignored
    bad = any(type(v) is not int or v < (0 if k == "swap_max" else 1) for k, v in known.items())
    return bad or bool(val and not known) or (PCT in val and _damaged_pct(val[PCT]))


def _row(cfg: Config, kind: str, scope: str) -> dict[str, Any] | None:
    from . import settings

    want = (kind, scope, SETTING_KEY)
    return next(
        (r for r in settings.rows(cfg) if (r["scope_kind"], r["scope"], r["key"]) == want), None
    )


def _damaged(cfg: Config, kind: str, scope: str) -> bool:
    row = _row(cfg, kind, scope)
    return row is not None and _damaged_value(row.get("value"))


def refuse_damaged(cfg: Config, org: str, fleet: str = "") -> None:
    """Refuse while a `limits` row that applies here is damaged: the defaults may be looser."""
    for kind, scope in (("org", org), ("fleet", fleet)):
        if scope and _damaged(cfg, kind, scope):
            raise CctError(
                f"cct: the limits row of {kind} {scope} is damaged, so this agent's resource"
                " limits are unknown. Set it again with `cct org set-limits`. Not starting an"
                " agent under looser defaults.",
                EXIT_FAILED,
            )


def _resolve(row: dict[str, Any], total: int) -> dict[str, Any]:
    """A stored row as plain limits on THIS host: its percents become bytes of `total`."""
    out = {k: v for k, v in row.items() if k in KEYS}
    for k, pct in (row.get(PCT) or {}).items():
        if k in out:
            out[k] = max(FLOOR.get(k, 0), int(total * pct / 100))
    return out


def _stored(cfg: Config, kind: str, scope: str, total: int | None = None) -> dict[str, Any]:
    """One level's limits on this host (percents as bytes of `total`); `{}` for a damaged row."""
    row = _row(cfg, kind, scope)
    if row is None or _damaged_value(row.get("value")):
        return {}
    return _resolve(row["value"], mem_total() if total is None else total)


def _merged(row: dict[str, Any], args: list[str]) -> dict[str, Any]:
    """Stored row `row` with the pairs `args` written over it (a plain size drops the percent)."""
    new = parse_pairs(args)
    pct = {k: v for k, v in (row.get(PCT) or {}).items() if k not in new} | percents(args)
    out = {k: v for k, v in row.items() if k in KEYS} | new
    return out | ({PCT: pct} if pct else {})


def effective(cfg: Config, org: str, fleet: str = "", total: int | None = None) -> dict[str, Any]:
    """Defaults, then the org's setting, then (for a fleet slice) the fleet's."""
    total = mem_total() if total is None else total
    base = defaults(total)
    base.update(_stored(cfg, "org", org, total))
    if fleet:
        base.update(_stored(cfg, "fleet", fleet, total))
    return base


def fleet_has_limits(cfg: Config, fleet: str) -> bool:
    """True when `fleet` carries limits of its own (so it gets a slice under its org's)."""
    return bool(fleet) and bool(_stored(cfg, "fleet", fleet))


def delegated_controllers(uid: int | None = None, root: str = "/sys/fs/cgroup") -> frozenset[str]:
    """Controllers the user manager may hand to units (`cgroup.controllers` of user@UID)."""
    uid = os.getuid() if uid is None else uid
    p = f"{root}/user.slice/user-{uid}.slice/user@{uid}.service/cgroup.controllers"
    try:
        with open(p, encoding="utf-8") as fh:
            return frozenset(fh.read().split())
    except OSError:
        return frozenset()


def properties(lim: dict[str, Any], delegated: frozenset[str]) -> list[str]:
    """`systemctl set-property` assignments for `lim`, only for delegated controllers."""
    out: list[str] = []
    if "memory" in delegated:
        for key, prop in (("mem_high", "MemoryHigh"), ("mem_max", "MemoryMax")):
            if key in lim:
                out.append(f"{prop}={int(lim[key])}")
        if "swap_max" in lim:
            out.append(f"MemorySwapMax={int(lim['swap_max'])}")
    if "pids" in delegated and "pids" in lim:
        out.append(f"TasksMax={int(lim['pids'])}")
    if "cpu" in delegated:
        if "cpu_quota" in lim:
            out.append(f"CPUQuota={int(lim['cpu_quota'])}%")
        if "cpu_weight" in lim:
            out.append(f"CPUWeight={int(lim['cpu_weight'])}")
    return out


def full_properties(lim: dict[str, Any], delegated: frozenset[str]) -> list[str]:
    """`properties`, plus "no limit" for every delegated key `lim` does not set."""
    unset = [p for ctl, key, p in NO_LIMIT if ctl in delegated and key not in lim]
    return properties(lim, delegated) + unset


def _systemctl(cfg: Config) -> str | None:
    """`systemctl` on the profile's PATH.

    Under CCT_TEST_MODE only a fake named by CCT_TEST_SYSTEMCTL is ever run: a test must never
    reach the real user manager.
    """
    if cfg.test_mode:
        return cfg.env.get("CCT_TEST_SYSTEMCTL") or None
    return shutil.which("systemctl", path=cfg.env.get("PATH"))


def _apply_one(cfg: Config, unit: str, props: list[str]) -> bool:
    """Create `unit` (a slice) if absent and set `props` on it; False when systemd did not.

    Asked at every launch, with no note of what was applied before: a note in the state dir can be
    written by any process of the user, and a forged one would skip the limits.
    """
    exe = _systemctl(cfg)
    if exe is None:
        return False
    ctl = [exe, "--user"]
    try:
        for cmd in ([*ctl, "start", unit], [*ctl, "set-property", unit, *props]):
            r = subprocess.run(
                cmd, capture_output=True, timeout=10, check=False, env=cfg.child_env()
            )
            if r.returncode != 0:
                return False
    except (OSError, subprocess.SubprocessError):
        return False
    return True


def ensure(cfg: Config, org: str, fleet: str = "") -> None:
    """Make cct.slice, the org slice and (if it has limits) the fleet slice carry their limits.

    Raises when one of them does not carry them now: a launch then stops (an agent in an unlimited
    slice is what `CCT_CGROUP=on` rules out). Every slice is still tried first. The memory and pids
    controllers are required; a host that does not delegate cpu goes without the cpu keys, which
    `cct org limits` says. Org and fleet slices also get "no limit" for what is unset, so a cleared
    limit is lifted. A fleet whose limits were CLEARED is lifted last and only warns: a launch there
    goes into the org slice, and a failed lift leaves the old slice tighter.
    """
    delegated = delegated_controllers()
    refuse_damaged(cfg, org, fleet)  # a damaged row: leave every slice as it is
    total = mem_total()
    guard = host_defaults(total, os.cpu_count() or 1)
    applied = {
        HOST_SLICE: properties(guard, delegated),
        runner.slice_name(org): full_properties(effective(cfg, org, "", total), delegated),
    }
    if fleet_has_limits(cfg, fleet):
        lim = effective(cfg, org, fleet, total)
        applied[runner.slice_name(org, fleet)] = full_properties(lim, delegated)
    bad = [unit for unit, props in applied.items() if props and not _apply_one(cfg, unit, props)]
    missing = sorted(REQUIRED - delegated)
    if missing or bad:
        why = [f"the user manager has no {c} controller" for c in missing]
        why += [f"systemd did not take the limits of {unit}" for unit in bad]
        raise CctError(
            f"cct: CCT_CGROUP=on but {'; '.join(why)}: refusing to start an agent without its"
            " limits. Check `systemctl --user status`; on an overloaded host, try again",
            EXIT_FAILED,
        )
    row = _row(cfg, "fleet", fleet) if fleet else None
    if row is not None and row.get("value") == {}:
        unit = runner.slice_name(org, fleet)
        if not _apply_one(cfg, unit, full_properties({}, delegated)):
            print(f"cct: WARN: the cleared limits of {unit} are still in force", file=sys.stderr)


def _fmt(lim: dict[str, Any]) -> str:
    def b(n: int) -> str:
        return f"{n / (1 << 30):.1f}G"

    parts = []
    if "mem_high" in lim or "mem_max" in lim:
        parts.append(f"mem high {b(lim.get('mem_high', 0))} / max {b(lim.get('mem_max', 0))}")
    if "swap_max" in lim:
        parts.append(f"swap {b(lim['swap_max'])}")
    if "cpu_quota" in lim:
        parts.append(f"cpu quota {lim['cpu_quota']}%")
    if "cpu_weight" in lim:
        parts.append(f"cpu weight {lim['cpu_weight']}")
    if "pids" in lim:
        parts.append(f"pids {lim['pids']}")
    return ", ".join(parts)


def _changes(cfg: Config, under: list[str], fleet: str, new: dict[str, Any]) -> list[str]:
    """What writing row `new` raises or lowers (an absent limit is unbounded)."""
    base = defaults(mem_total())
    out: list[str] = []
    if _damaged(cfg, "fleet", fleet) if fleet else _damaged(cfg, "org", under[0]):
        out.append("replaces a damaged limits row")  # what it held is unknown: the human's call
    for org in under:
        org_row = _stored(cfg, "org", org)
        fleet_row = _stored(cfg, "fleet", fleet) if fleet else {}
        before = {**base, **org_row, **fleet_row}
        after = {**base, **org_row, **new} if fleet else {**base, **new}
        if after["mem_high"] > after["mem_max"]:
            raise usage(
                "cct org set-limits: mem_high must not exceed mem, the hard cap"
                f" ({after['mem_max'] / (1 << 30):.1f}G in force under {org})"
            )
        for k in KEYS:
            was, now = before.get(k, math.inf), after.get(k, math.inf)
            if was != now:
                out.append(f"{'raises' if now > was else 'lowers'} {k}")
    return list(dict.fromkeys(out))


def command(cfg: Config, sub: str, rest: list[str], fleet: str, as_json: bool) -> int:  # noqa: C901, PLR0912 — one verb, two subcommands
    """`cct org set-limits <org> [--fleet F] k=v...|clear` and `cct org limits [<org>]`."""
    from . import isolation, orgs, settings

    if sub == "set-limits":
        if not rest:
            raise usage("cct org set-limits: <org> [--fleet <fleet>] mem=8G cpu=400% pids=4000")
        org = orgs.resolve_org(cfg, rest[0])
        if org is None:
            raise usage(f"cct org set-limits: no such org {rest[0]!r} (cct org ls)")
        kind, scope = ("fleet", fleet) if fleet else ("org", org)
        if rest[1:] == ["clear"]:
            new: dict[str, Any] = {}
        elif len(rest) < 2:
            raise usage("cct org set-limits: give key=value pairs, or `clear` (see cct org limits)")
        else:
            # a damaged row is replaced, not carried: the repair must not write its keys back
            row = (
                {} if _damaged(cfg, kind, scope) else settings.stored(cfg, kind, scope, SETTING_KEY)
            )
            new = _merged(row, rest[1:])
        under = isolation.scope_orgs(cfg, org, fleet, "set-limits")
        label = f"{org}/{fleet}" if fleet else org
        plain = _resolve(new, mem_total())
        # Every write needs the human: raising frees an org, lowering can kill all of its agents,
        # and what is left (the values already in force) is no reason to let an agent write.
        what = _changes(cfg, under, fleet, plain) or ["writes the limits row"]
        isolation.gate(cfg, label, "set-limits", new or "clear", what, hint="No agent sets limits.")
        settings.set_value(cfg, kind, scope, SETTING_KEY, new)
        print(f"cct org: {kind} {scope} limits: {_fmt(plain) or 'cleared (defaults apply)'}")
        if cfg.cgroup_enabled:
            try:
                ensure(cfg, org, fleet)  # a running slice picks the change up now
            except CctError as e:  # the row is stored; every launch asks for it again
                print(f"cct org: WARN: stored, but not in force yet ({e})", file=sys.stderr)
        return 0
    want = orgs.resolve_org(cfg, rest[0]) if rest else None
    if rest and want is None:
        raise usage(f"cct org limits: no such org {rest[0]!r} (cct org ls)")
    total = mem_total()
    guard = host_defaults(total, os.cpu_count() or 1)
    names = [want] if want else sorted(_org_names(cfg))
    fleets: list[dict[str, Any]] = [
        {"org": o, "fleet": f, "limits": effective(cfg, o, f, total)}
        for f in _limited_fleets(cfg)
        for o in [orgs.org_of_fleet(cfg, f) or ""]
        if (o in names or not (o or want)) and fleet in ("", f)
    ]
    rows: list[dict[str, Any]] = [
        {
            "org": o,
            "source": "damaged"
            if _damaged(cfg, "org", o)
            else ("set" if _stored(cfg, "org", o) else "default"),
            "limits": effective(cfg, o, "", total),
        }
        for o in names
    ]
    if as_json:
        print(json.dumps({"host_guard": guard, "orgs": rows, "fleets": fleets}))
        return 0
    print(f"cct.slice (host guard): {_fmt(guard)}")
    for r in rows:
        print(f"{r['org']:<20} {r['source']:<8} {_fmt(r['limits'])}")
    for r in fleets:
        print(f"{(r['org'] or '?') + '/' + r['fleet']:<20} {'set':<8} {_fmt(r['limits'])}")
    missing = sorted({"memory", "pids", "cpu"} - delegated_controllers())
    if missing:
        print(f"note: not delegated on this host (stored, not applied): {', '.join(missing)}")
    return 0


def _limited_fleets(cfg: Config) -> list[str]:
    """The fleets that carry a limits row of their own."""
    from . import settings

    found = {
        str(r["scope"])
        for r in settings.rows(cfg)
        if r["scope_kind"] == "fleet" and r["key"] == SETTING_KEY and r.get("value")
    }
    return sorted(found)


def _org_names(cfg: Config) -> list[str]:
    from . import orgs

    doc, _facts = orgs.registry_doc(cfg)
    return [str(r["org"]) for r in doc.get("orgs", []) if isinstance(r, dict) and r.get("org")]
