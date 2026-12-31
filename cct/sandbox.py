"""Vendor per-command sandboxes as an opt-in layer, per org (default OFF, never fail-open).

Claude Code and Codex can confine the COMMANDS an agent runs (bubblewrap on Linux, Seatbelt on
macOS): a filesystem deny/allow list and a network allowlist. The agent process itself stays
outside. That is the complement of the cgroup runner (`cct/runner.py`): a scope bounds how much
a runaway can EAT, the sandbox bounds what a bad COMMAND can TOUCH. Neither replaces the other.

  cct org set-sandbox <org> [--fleet F] on|off|clear [net=a,b] [exclude=p,q] [deny_read=p,q]
                                                      [allow_write=p,q]
  cct org sandbox [<org>] [--json]    this host's probe (fresh) + each org's setting

OFF unless an org (or one of its fleets) says `on`. The setting is a scoped settings row (key
`sandbox`), so it replicates like the limits do; the PROBE is per host (a sandbox that works on
one box can be blocked on the next: Ubuntu's AppArmor can forbid unprivileged user namespaces).

ONLY THE HUMAN LOWERS IT. `off`, `clear`, and an `on` whose lists let a command do more than the
lists in force now (`_wider`) go through the shared human check (`isolation.gate`: refused for an
agent, audited both ways). Switching it on, or on with the same or narrower lists, is open to all.
So does every other way out: another fleet or org for the agent (`cct/membership.py`), and an
engine command that brings its own sandbox flags (`_own_flags`). `rename-fleet` takes the row along.

NEVER FAIL-OPEN. An org that says `on` on a host whose probe says no REFUSES the spawn with the
reason and the fix, instead of starting an agent its owner believes is confined. Claude gets
`failIfUnavailable` and `allowUnsandboxedCommands: false` too, so the engine's own "retry without
the sandbox" escape and its silent downgrade are both off. An engine with no known profile
(anything but claude and codex) is refused the same way.

CODEX: cct's yolo flag is `--dangerously-bypass-approvals-and-sandbox`, which turns the sandbox
OFF. With the sandbox on, that flag is replaced by `--sandbox workspace-write --ask-for-approval
never` (still autonomous, now confined). CLAUDE: `--settings <file>` with a `sandbox` object;
`--dangerously-skip-permissions` stays (the OS sandbox is enforced regardless of the permission
mode). `cct *` is an excluded command because cct talks to tmux and ~/.cct on the agent's behalf.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from typing import IO, TYPE_CHECKING, Any

from . import privdirs
from .errors import EXIT_FAILED, CctError, usage

if TYPE_CHECKING:
    from .config import Config

__all__ = [
    "any_on",
    "apply",
    "carried",
    "carry",
    "command",
    "effective",
    "enabled",
    "loosens",
    "probe",
]

SETTING_KEY = "sandbox"
KEYS = ("mode", "net", "exclude", "deny_read", "allow_write")
LIST_KEYS = ("net", "exclude", "deny_read", "allow_write")
PROBE_TTL = 600.0
# what a command must not read by default (/run/cct-call: the sockets of a voice call);
# ~/.ssh is NOT here (git over ssh would break): an org
# that wants it hardened adds `deny_read=~/.ssh exclude=git *`
DEFAULT_DENY_READ = ("~/.aws", "~/.gnupg", "~/.config/gcloud", "~/.cct", "/run/cct-call")
DEFAULT_EXCLUDE = ("cct *",)
INSTALL_FIX = "apt install bubblewrap socat"
APPARMOR_FIX = (
    "an AppArmor profile for /usr/bin/bwrap with `userns,` (Claude Code docs), or, host-wide and "
    "weaker, sysctl kernel.apparmor_restrict_unprivileged_userns=0"
)


def _read_int(path: str) -> int | None:
    try:
        with open(path, encoding="utf-8") as fh:
            return int(fh.read().strip())
    except (OSError, ValueError):
        return None


def _bwrap_works(cfg: Config, bwrap: str) -> bool:
    try:
        r = subprocess.run(
            [bwrap, "--unshare-user", "--ro-bind", "/", "/", "true"],
            capture_output=True,
            timeout=5,
            check=False,
            env=cfg.child_env(),
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return r.returncode == 0


def _which(cfg: Config, tool: str) -> str:
    """A tool's path; under test mode only a fake named by CCT_TEST_<TOOL>, never the host's."""
    if cfg.test_mode:
        return cfg.test_hook(f"CCT_TEST_{tool.upper()}") or ""
    return shutil.which(tool, path=cfg.env.get("PATH")) or ""


def _probe_now(cfg: Config, platform: str, proc_root: str) -> dict[str, Any]:
    if platform == "darwin":  # Seatbelt ships with the OS: nothing to install, nothing to block
        return {"ok": True, "kind": "seatbelt", "reason": "Seatbelt (macOS)", "fix": ""}
    out: dict[str, Any] = {"ok": False, "kind": "bubblewrap", "reason": "", "fix": ""}
    if not platform.startswith("linux"):
        out.update(kind="none", reason=f"no sandbox backend on {platform}")
        return out
    restrict = _read_int(f"{proc_root}/kernel/apparmor_restrict_unprivileged_userns")
    max_ns = _read_int(f"{proc_root}/user/max_user_namespaces")
    out.update(restrict_userns=restrict, max_user_namespaces=max_ns)
    bwrap, socat = _which(cfg, "bwrap"), _which(cfg, "socat")
    missing = [n for n, p in (("bubblewrap", bwrap), ("socat", socat)) if not p]
    if missing:
        out.update(reason=f"{' and '.join(missing)} not installed", fix=INSTALL_FIX)
    elif max_ns == 0:
        out.update(reason="user namespaces are disabled (user.max_user_namespaces=0)")
        out["fix"] = "sysctl user.max_user_namespaces=<n> (root)"
    elif not _bwrap_works(cfg, bwrap):
        why = "AppArmor restricts them" if restrict == 1 else "the kernel refused"
        out.update(reason=f"bubblewrap cannot create a user namespace ({why})", fix=APPARMOR_FIX)
    else:
        out.update(ok=True, reason="bubblewrap runs")
    return out


def probe(
    cfg: Config,
    *,
    fresh: bool = False,
    platform: str | None = None,
    proc_root: str = "/proc/sys",
) -> dict[str, Any]:
    """Can THIS host run the vendor sandboxes? Cached 10 min; a failure is data, never a raise."""
    stamp = os.path.join(cfg.cct_dir, "cache", "sandbox-probe")
    if not fresh:
        with contextlib.suppress(OSError, ValueError):
            if time.time() - os.path.getmtime(stamp) < PROBE_TTL:
                with open(stamp, encoding="utf-8") as fh:
                    got = json.load(fh)
                if isinstance(got, dict) and "ok" in got:
                    return got
    out = _probe_now(cfg, platform or sys.platform, proc_root)
    with contextlib.suppress(OSError):
        privdirs.makedirs(os.path.dirname(stamp))
        with open(stamp, "w", encoding="utf-8") as fh:
            json.dump(out, fh)
    return out


def damaged(row: dict[str, Any]) -> bool:
    """True for a value `set-sandbox` never writes (`{}` = cleared)."""
    val = row.get("value")
    if not isinstance(val, dict):
        return True
    lists = (val.get(k, []) for k in LIST_KEYS)
    return val != {} and (
        val.get("mode") not in ("on", "off")
        or not all(isinstance(v, list) and all(isinstance(x, str) for x in v) for v in lists)
    )


def _stored(cfg: Config, kind: str, scope: str) -> dict[str, Any]:
    """One level's setting. FAILS CLOSED: a damaged row reads as on, with every list unknown."""
    from . import settings

    row = settings.find(cfg, kind, scope, SETTING_KEY)
    if not row:
        return {}
    if damaged(row):
        settings.note_damaged(row, "refuses every launch", "sandbox")
        return {"mode": "on", **dict.fromkeys(LIST_KEYS)}
    return {k: v for k, v in row["value"].items() if k in KEYS}


def effective(cfg: Config, org: str, fleet: str = "") -> dict[str, Any]:
    """The org's setting, overlaid by the fleet's; `{}` (= OFF) when nothing is set."""
    out = _stored(cfg, "org", org) if org else {}
    if fleet:
        out.update(_stored(cfg, "fleet", fleet))
    return out


def enabled(cfg: Config, org: str, fleet: str = "") -> bool:
    """True when the sandbox is switched on for this org/fleet."""
    return effective(cfg, org, fleet).get("mode") == "on"


def any_on(cfg: Config) -> bool:
    """Is the sandbox switched on for any org or fleet at all?"""
    from . import settings

    return any(
        r["key"] == SETTING_KEY and (damaged(r) or r["value"].get("mode") == "on")
        for r in settings.rows(cfg)
    )


def looser(was: dict[str, Any], now: dict[str, Any]) -> str:
    """Why setting `now` confines less than `was`, '' when it does not (`effective` gives both)."""
    if was.get("mode") != "on":
        return ""
    if now.get("mode") != "on":
        return "it is off there"
    if any(k in was and was[k] is None and now.get(k, []) is not None for k in LIST_KEYS):
        return "what it allowed here is unknown"
    old, new = ({k: set(st.get(k) or ()) for k in LIST_KEYS} for st in (was, now))
    worse = [k for k in ("exclude", "allow_write") if new[k] - old[k]]
    if old["net"] and (not new["net"] or new["net"] - old["net"]):  # no list = the whole network
        worse.append("net")
    if old["deny_read"] - new["deny_read"]:
        worse.append("deny_read")
    return f"it allows more there ({', '.join(worse)})" if worse else ""


def claude_settings(cfg: Config, org: str, st: dict[str, Any]) -> dict[str, Any]:
    """The `--settings` document for a Claude agent of `org` under setting `st`."""
    from . import orgs

    folder = orgs.folder_of(cfg, org) if org else None
    write = ([os.path.join(cfg.agent_root, folder)] if folder else []) + list(
        st.get("allow_write", [])
    )
    box: dict[str, Any] = {
        "enabled": True,
        "failIfUnavailable": True,
        "allowUnsandboxedCommands": False,
        "excludedCommands": [*DEFAULT_EXCLUDE, *st.get("exclude", [])],
        "filesystem": {"denyRead": [*DEFAULT_DENY_READ, *st.get("deny_read", [])]},
    }
    if write:
        box["filesystem"]["allowWrite"] = write
    if st.get("net"):
        box["network"] = {"allowedDomains": list(st["net"]), "strictAllowlist": True}
    return {"sandbox": box}


def _write_profile(cfg: Config, org: str, doc: dict[str, Any]) -> str:
    from .runner import unit_part

    d = os.path.join(cfg.cct_dir, "sandbox")
    privdirs.makedirs(d, 0o700)
    path = os.path.join(d, f"{unit_part(org)}.claude.json")
    body = json.dumps(doc, indent=1, sort_keys=True) + "\n"
    with contextlib.suppress(OSError), open(path, encoding="utf-8") as fh:
        if fh.read() == body:
            return path
    tmp = f"{path}.tmp{os.getpid()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(body)
    os.replace(tmp, path)
    return path


_CODEX_BYPASS = ("--dangerously-bypass-approvals-and-sandbox", "--yolo")
_CODEX_CONFINED = ("read-only", "workspace-write")
_CODEX_BOX_KEYS = ("sandbox_", "permissions", "default_permissions", "profile")  # `-c <key>=`


def _values(argv: list[str], long: str, short: str = "") -> list[str]:
    """Every value `argv` gives a flag: `--x v`, `--x=v`, `-x v`, `-xv` ('' = given without one)."""
    out = []
    for i, a in enumerate(argv):
        if a == long or (short and a == short):
            out.append(argv[i + 1] if i + 1 < len(argv) else "")
        elif a.startswith(long + "="):
            out.append(a[len(long) + 1 :])
        elif short and a.startswith(short) and not a.startswith("--"):
            out.append(a[len(short) :].removeprefix("="))
    return out


def _own_flags(engine: str, argv: list[str], command_len: int) -> list[str]:
    """The flags of an engine command that would replace or widen the box cct puts around it.

    codex's `-C` (another folder to write) and `-p` (a profile may set the sandbox) count only in
    the first `command_len` tokens, the operator's own: cct picks the rest.
    """
    out = [f"--add-dir {v}" for v in _values(argv, "--add-dir")]
    if engine == "claude":
        return out + ["--settings" for _ in _values(argv, "--settings")]
    own = argv[:command_len]
    out += [f"--cd {v}" for v in _values(own, "--cd", "-C")]
    out += [f"--profile {v}" for v in _values(own, "--profile", "-p")]
    modes = _values(argv, "--sandbox", "-s")
    out += [f"--sandbox {v}" for v in modes if v not in _CODEX_CONFINED]
    keys = [v.partition("=")[0].strip() for v in _values(argv, "--config", "-c")]
    return out + [f"-c {k}" for k in keys if k.startswith(_CODEX_BOX_KEYS)]


def _judge_flags(cfg: Config, engine: str, argv: list[str], command_len: int, label: str) -> None:
    """Refuse an agent's launch whose engine command brings its own sandbox flags; audited."""
    from . import isolation

    if flags := list(dict.fromkeys(_own_flags(engine, argv, command_len))):
        why = f"starts {engine} with its own {', '.join(flags)}, past the command sandbox,"
        cmd = f"cct: launch of {engine} (CCT_ENGINE_CMD_{engine.upper()})"
        isolation.gate(cfg, label, "launch", {"engine": engine, "flags": flags}, [why], cmd=cmd)


def apply(
    cfg: Config, engine: str, argv: list[str], org: str, fleet: str, command_len: int
) -> list[str]:
    """`argv` with the org's sandbox profile applied; `argv` itself (same object) when OFF.

    `command_len` is how many leading tokens are the engine's own command (global flags go right
    after them, BEFORE any subcommand such as codex's `resume`). Raises when the setting is on
    and the host or engine cannot honour it: a refused spawn, never an unconfined agent. An engine
    command with its own sandbox flags is the human's to launch (`_judge_flags`).
    """
    from .containerrunner import refuse_damaged

    refuse_damaged(cfg, org, fleet)  # every launch passes here, before anything is created
    st = effective(cfg, org, fleet)
    if st.get("mode") != "on":
        return argv
    who = f"org {org or '(none)'}" + (f"/fleet {fleet}" if fleet else "")
    got = probe(cfg)
    if not got.get("ok"):
        raise CctError(
            f"cct: the sandbox is ON for {who} but this host cannot run it: {got.get('reason')}."
            f" Fix: {got.get('fix') or 'see cct org sandbox'}; or `cct org set-sandbox"
            f" {org} off` (human only). Not spawning an agent that would run unconfined.",
            EXIT_FAILED,
        )
    if engine in ("claude", "codex"):
        _judge_flags(cfg, engine, argv, command_len, "/".join(p for p in (org, fleet) if p))
    if engine == "claude":
        if _values(argv, "--settings"):
            return argv
        return [*argv, "--settings", _write_profile(cfg, org, claude_settings(cfg, org, st))]
    if engine == "codex":
        rest = [a for a in argv if a not in _CODEX_BYPASS]
        flags: list[str] = []
        if not _values(rest, "--sandbox", "-s"):
            flags += ["--sandbox", "workspace-write"]
        if len(rest) != len(argv) and not {"-a", "--ask-for-approval"} & set(rest):
            flags += ["--ask-for-approval", "never"]  # yolo stays autonomous, now confined
        return [*rest[:command_len], *flags, *rest[command_len:]]
    raise CctError(
        f"cct: the sandbox is ON for {who} but engine '{engine}' has no sandbox profile"
        f" (claude and codex do). `cct org set-sandbox {org} off` (human only),"
        " or run that agent elsewhere.",
        EXIT_FAILED,
    )


def applied(cfg: Config, engine: str, argv: list[str]) -> bool:
    """Does this engine command carry a sandbox profile, as `apply` writes one?"""
    if engine == "codex":
        return "--sandbox" in argv
    return any(a.startswith(os.path.join(cfg.cct_dir, "sandbox", "")) for a in argv)


def _parse_lists(args: list[str]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for a in args:
        k, sep, v = a.partition("=")
        if not sep or k not in LIST_KEYS or not v:
            raise usage(f"cct org set-sandbox: {a!r} is not key=a,b with key in {LIST_KEYS}")
        out[k] = [x.strip() for x in re.split(r",", v) if x.strip()]
    return out


def _wider(before: dict[str, Any], after: dict[str, Any]) -> list[str]:
    """What the lists of `after` let a command do that those of `before` do not.

    `net` empty means NO network limit, so emptying it widens and a first list narrows. More
    `exclude` (commands run outside the box) or `allow_write` widens, less `deny_read` does. The
    names are compared as written: `x.a.com` under `*.a.com` counts as new (the human's call).
    """
    out: list[str] = []
    for k in LIST_KEYS:
        old, new = before.get(k, []), after.get(k, [])
        if old == new:
            continue
        if new is None:  # a damaged row there: what it allows once repaired is unknown
            out.append(f"goes under a damaged {k} list")
        elif not isinstance(old, list):  # what it held is unknown: the human's call
            out.append(f"replaces a damaged {k} list")
        elif k == "net" and not new:
            out.append("lifts the network allowlist")
        elif k == "net" and not old:
            continue
        elif k == "deny_read":
            if gone := [x for x in old if x not in new]:
                out.append(f"lets commands read {','.join(gone)}")
        elif added := [x for x in new if x not in old]:
            out.append(f"adds {','.join(added)} to {k}")
    return out


def loosens(before: dict[str, Any], after: dict[str, Any]) -> list[str]:
    """What going from setting `before` to `after` lets commands do (empty = nothing new)."""
    if before.get("mode") != "on":
        return []
    if after.get("mode") != "on":
        return ["takes it out of the command sandbox"]
    return _wider(before, after)


def carried(cfg: Config, old: str, new: str) -> dict[str, Any]:
    """The row `cct rename-fleet` takes to `new`: `old`'s own, unless `new` has one already."""
    return {} if _stored(cfg, "fleet", new) else _stored(cfg, "fleet", old)


def carry(cfg: Config, old: str, new: str, out: IO[str], *, dry_run: bool = False) -> None:
    """Give fleet `new` the sandbox row of `old` (if it has one); the old row stays.

    Judged before, by `membership.check_rename_fleet`. A failed write raises: nothing is renamed.
    """
    from . import isolation, settings

    row = {} if dry_run or old == new else carried(cfg, old, new)
    if not row:
        return
    isolation.gate(cfg, new, "rename-fleet", {SETTING_KEY: row, "from": old}, [])
    settings.set_value(cfg, "fleet", new, SETTING_KEY, row)
    print(f"  command sandbox: {old} -> {new} ({_fmt(row)})", file=out)


def _lowers(cfg: Config, org: str, fleet: str, mode: str, new: dict[str, Any]) -> list[str]:
    """What writing row `new` at this level lowers (empty = the same or tighter: open to all).

    An `on` is judged where it takes effect: a fleet's lists replace its org's, and an org's lists
    reach every fleet that has none of its own. The yardstick is the setting in force before,
    switched off or not (its lists wait for the next `on`); with none at all, `on` only raises.
    """
    from . import isolation, orgs, settings

    under = isolation.scope_orgs(cfg, org, fleet, "set-sandbox")
    if mode != "on":
        return ["switches the command sandbox off"]
    if fleet:
        views = [(o, fleet) for o in under]
        if not orgs.org_of_fleet(cfg, fleet):
            views.append(("", fleet))  # in no org yet: launched outside every org folder too
    else:
        store: isolation.Store = {
            (r["scope_kind"], r["scope"], SETTING_KEY): {}
            for r in settings.rows(cfg)
            if r["key"] == SETTING_KEY
        }
        views = [(org, ""), *((org, f) for f in isolation.fleet_rows(cfg, store, org))]
    out: list[str] = []
    for o, f in views:
        before = effective(cfg, o, f)
        after = {**_stored(cfg, "org", o), **new} if fleet else {**new, **_stored(cfg, "fleet", f)}
        if before:
            out += _wider(before, after)
    return list(dict.fromkeys(out))


def _fmt(st: dict[str, Any]) -> str:
    if not st:
        return "off (default)"
    parts = [f"mode={st.get('mode', 'off')}"]
    parts += [f"{k}={','.join(st[k])}" for k in LIST_KEYS if st.get(k)]
    return " ".join(parts)


def command(cfg: Config, sub: str, rest: list[str], fleet: str, as_json: bool) -> int:
    """`cct org set-sandbox <org> [--fleet F] on|off|clear [k=a,b..]`, `cct org sandbox`."""
    from . import isolation, limits, orgs, settings

    if sub == "set-sandbox":
        if len(rest) < 2 or rest[1] not in ("on", "off", "clear"):
            raise usage("cct org set-sandbox: <org> [--fleet <fleet>] on|off|clear [net=a,b ...]")
        org = orgs.resolve_org(cfg, rest[0])
        if org is None:
            raise usage(f"cct org set-sandbox: no such org {rest[0]!r} (cct org ls)")
        kind, scope = ("fleet", fleet) if fleet else ("org", org)
        mode, extra = rest[1], _parse_lists(rest[2:])
        if mode == "clear":
            new: dict[str, Any] = {}
        else:
            row = settings.find(cfg, kind, scope, SETTING_KEY)
            kept = {} if row and damaged(row) else _stored(cfg, kind, scope)  # never store None
            new = {**kept, "mode": mode, **extra}
        lowers = _lowers(cfg, org, fleet, mode, new)
        label = f"{org}/{fleet}" if fleet else org
        isolation.gate(cfg, label, "set-sandbox", new or "clear", lowers)
        settings.set_value(cfg, kind, scope, SETTING_KEY, new)
        print(f"cct org: {kind} {scope} sandbox: {_fmt(new)}")
        if mode == "on" and not (got := probe(cfg, fresh=True)).get("ok"):
            print(
                f"warning: this host cannot run it ({got.get('reason')}); spawns here will be"
                f" REFUSED until: {got.get('fix')}",
                file=sys.stderr,
            )
        return 0
    want = orgs.resolve_org(cfg, rest[0]) if rest else None
    if rest and want is None:
        raise usage(f"cct org sandbox: no such org {rest[0]!r} (cct org ls)")
    got = probe(cfg, fresh=True)
    names = [want] if want else sorted(limits._org_names(cfg))  # noqa: SLF001
    rows: list[dict[str, Any]] = [{"org": o, "setting": _stored(cfg, "org", o)} for o in names]
    if as_json:
        print(json.dumps({"probe": got, "orgs": rows}))
        return 0
    verdict = "OK" if got.get("ok") else f"NO: {got.get('reason')} (fix: {got.get('fix')})"
    print(f"this host ({got.get('kind')}): {verdict}")
    for r in rows:
        print(f"{r['org']:<20} {_fmt(r['setting'])}")
    return 0
