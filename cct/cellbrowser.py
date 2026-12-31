"""A browser in a cell: `browser=off|headless|desktop` (docs/ISOLATION.md, "A browser in the cell").

Chromium runs inside the cell's own container, driven by Playwright. The walls are the ones every
cell has: no network but the egress broker, no host mounts, its own Linux user. Chromium's own
sandbox is OFF (`--no-sandbox`): it needs user namespaces, which the cell's seccomp profile denies
on purpose. So a page that breaks Chromium owns the cell, and any page can try to talk the agent
into something. What follows from that is enforced here, at the setting AND at every launch:

  - no key worth stealing in the cell (`browser_key`), and never the claude login token,
  - no `root=on`, no devices grant, no net mode `full` next to a browser,
  - a fresh Chromium: warned about at `WARN_DAYS`, refused at `MAX_DAYS` (by the image's launcher,
    etc/org-agent/cct-browser.js, so the cell itself still starts).

`CCT_CELL_BROWSER=on` says this host may run cell browsers at all. It approves nothing: turning
`browser=` on is a loosening, human-only like the others.
"""

from __future__ import annotations

import datetime
import os
import subprocess
import sys
import time
from typing import TYPE_CHECKING, Any

from . import toolscatalog
from .errors import EXIT_BLOCKED, CctError, usage

if TYPE_CHECKING:
    from collections.abc import Iterable

    from .config import Config

__all__ = [
    "BRIEF",
    "DEFAULTS",
    "FIELDS",
    "age_days",
    "age_text",
    "check_launch",
    "check_other",
    "check_write",
    "conflicts",
    "guard",
    "loosens",
    "mcp_entry",
    "notes",
    "parse",
    "provision_steps",
    "view_argv",
    "view_refusal",
]

VALUES = {
    "browser": ("off", "headless", "desktop"),
    "browser_profile": ("fresh", "keep"),
    "browser_key": ("none", "own-capped"),
}
DEFAULTS = {k: v[0] for k, v in VALUES.items()}  # the first value is always the tight one
FIELDS = tuple(VALUES)
WARN_DAYS, MAX_DAYS = 14, 30  # mirrored in etc/org-agent/cct-browser.js (a test compares them)
CLAUDE_SECRET = "claude_token"  # noqa: S105 -- a secret NAME (runnerplan's cct-enter table)
GUARD = "cct-browser-guard"
BRIEF = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "etc", "org-agent", "browser.md"
)


def parse(k: str, v: str) -> str:
    """A `browser*=` value, checked."""
    if v not in VALUES[k]:
        raise usage(f"cct org set-isolation: {k} must be one of {', '.join(VALUES[k])}")
    return v


def loosens(before: dict[str, Any], after: dict[str, Any]) -> list[str]:
    """What a change of the browser fields opens (empty: nothing)."""
    why = {
        "browser": "puts a web browser in the cell (a page can steer this agent)"
        if before["browser"] == "off"
        else "gives the cell's browser a desktop",
        "browser_profile": "keeps the browser's logins on disk",
        "browser_key": "lets a real key into a browser cell (cct cannot check its spend cap)",
    }
    return [why[k] for k in FIELDS if VALUES[k].index(after[k]) > VALUES[k].index(before[k])]


def notes(eff: dict[str, Any]) -> list[str]:
    """What the human must know about a cell with a browser, printed when it is set."""
    if eff["browser"] == "off":
        return []
    out = [
        "a page can steer this agent; do not give a browser cell anything a stranger must not have"
    ]
    if eff["browser_profile"] == "keep":
        out.append(
            "browser_profile=keep: logins in it are readable by the agent and stay on disk until"
            " a person removes them"
        )
    if eff["browser_key"] == "own-capped":
        out.append(
            "browser_key=own-capped is YOUR word that the key in this cell is its own and has a"
            " spend cap at the vendor: cct cannot check the cap"
        )
    return out


def _keys(eff: dict[str, Any]) -> list[str]:
    """The real keys this cell's settings put in its environment."""
    out = ["the OpenRouter key (model=openrouter)"] if eff["model"] == "openrouter" else []
    return out + (["the download-queue token (fetch=on)"] if eff["fetch"] else [])


def conflicts(
    cfg: Config, eff: dict[str, Any], org: str, fleet: str, net: dict[str, Any] | None = None
) -> list[str]:
    """Why the effective setting `eff` may not have a browser (empty: it may, or has none).

    `net` is the egress row about to be stored; without it, the one in force counts.
    """
    if eff["browser"] == "off" or eff["state"] != "on":
        return []
    from . import containerrunner, egressbroker

    if "/" not in eff["cell"]:
        return ["it needs a fleet cell of its own (--fleet, state on at the fleet)"]
    out = []
    if (cfg.env.get("CCT_CELL_BROWSER") or "").strip().lower() != "on":
        out.append("this host does not run cell browsers (CCT_CELL_BROWSER is not on)")
    if eff["root"]:
        out.append("root=on would run Chromium as root in the cell")
    if fleet in containerrunner.devices_rows(cfg):
        out.append("a devices grant would put hardware within a page's reach")
    if (net or egressbroker.effective(cfg, org, fleet))["mode"] == "full":
        out.append("net mode full would show pages this host's own address, without limits")
    keys = _keys(eff)
    if keys and eff["browser_key"] != "own-capped":
        out.append(
            f"{' and '.join(keys)} would be in reach of any page: use model=local"
            " fetch=off (it needs no key), or say browser_key=own-capped if the key is"
            " this cell's own and has a spend cap at the vendor (cct cannot check the cap)"
        )
    return out


def _refuse(what: str, label: str, why: Iterable[str]) -> CctError:
    return CctError(
        f"{what}: refused: {label} may not have a browser this way: {'; '.join(why)}", EXIT_BLOCKED
    )


def _audited(cfg: Config, label: str, verb: str, to: Any, why: list[str]) -> CctError:
    """One audit row for a refused write, and the error to raise."""
    from . import isolation

    who = isolation._not_human(cfg)  # noqa: SLF001 -- the shared human probe
    isolation._audit(  # noqa: SLF001 -- the shared audit trail
        cfg,
        {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "scope": label,
            "verb": verb,
            "to": to,
            **isolation.who_fields(who),
            "verdict": "refused",
            "why": "; ".join(why),
        },
    )
    return _refuse(f"cct org {verb}", label, why)


def secret_names(cfg: Config, org: str, fleet: str) -> list[str] | None:
    """The podman secret names of the cell's user; None when they cannot be read from here."""
    import pwd

    from . import containerrunner, isolation, runnerplan

    user = runnerplan.user_of(isolation.cell_name(cfg, org, fleet))
    try:
        uid = pwd.getpwnam(user).pw_uid
    except KeyError:
        return []  # no such user yet: nothing is provisioned, so no secret exists
    env = ["env", f"XDG_RUNTIME_DIR=/run/user/{uid}"]
    ask = ["podman", "secret", "ls", "--format", "{{.Name}}"]
    try:
        r = containerrunner._exec(cfg, ["sudo", "-n", "-u", user, *env, *ask])  # noqa: SLF001
    except (CctError, subprocess.SubprocessError):
        return None
    return r.stdout.split() if r.returncode == 0 else None


def check_write(
    cfg: Config, views: list[tuple[str, str]], store: Any, after: Any, label: str, new: Any
) -> None:
    """REFUSE a set-isolation write that would put a browser next to something it may not have.

    `views` are the (org, fleet) pairs the write reaches. Only what the write ADDS counts, so a
    tightening is never held up by an older conflict (every launch checks again).
    """
    from . import isolation

    for org, fleet in views:
        old = isolation.resolve(cfg, store, org, fleet)
        eff = isolation.resolve(cfg, after, org, fleet)
        had = conflicts(cfg, old, org, fleet)
        why = [w for w in conflicts(cfg, eff, org, fleet) if w not in had]
        if not why and eff["browser"] != "off" and eff["state"] == "on" and old != eff:
            names = secret_names(cfg, org, fleet)
            if names is None:
                print(
                    f"cct org set-isolation: could not list the secrets of the cell {label}; the"
                    " provisioning script and every launch refuse a claude login token there",
                    file=sys.stderr,
                )
            elif CLAUDE_SECRET in names:
                why = [f"the cell holds the {CLAUDE_SECRET} secret, a login to a real account"]
        if why:
            raise _audited(cfg, label, "set-isolation", new, why)


def check_other(
    cfg: Config, org: str, fleet: str, verb: str, to: Any, net: dict[str, Any] | None = None
) -> None:
    """REFUSE another setting (`verb`: set-net) that a cell with a browser may not get."""
    from . import isolation

    eff = isolation.effective_sandbox(cfg, org, fleet)
    had = conflicts(cfg, eff, org, fleet)
    why = [w for w in conflicts(cfg, eff, org, fleet, net) if w not in had]
    if why:
        raise _audited(cfg, f"{org}/{fleet}", verb, to, why)


def age_days(epoch: str | None, today: datetime.date | None = None) -> int | None:
    """Days since the image's browser epoch; None when that cannot be told (count it as too old)."""
    try:
        born = datetime.date.fromisoformat(epoch or "")
    except ValueError:
        return None
    days = ((today or datetime.datetime.now(datetime.timezone.utc).date()) - born).days
    return days if days >= -1 else None  # a day ahead is a time zone, more is a broken stamp


def age_text(eff: dict[str, Any], stamp: str | None) -> str:
    """`browser 3 days old` for a cell with a browser, saying so when it is due or refused."""
    if eff["browser"] == "off":
        return ""
    epoch = toolscatalog.stamp_epoch(stamp)
    desktop = toolscatalog.DESKTOP in (stamp or "").strip().split(",")
    if epoch is None or (eff["browser"] == "desktop" and not desktop):
        return "browser not in the image: provision again"
    days = age_days(epoch)
    if days is None or days >= MAX_DAYS:
        old = "of unknown age" if days is None else f"{days} days old"
        return f"browser {old}: it will NOT start; rebuild the image"
    due = ": rebuild the image soon" if days >= WARN_DAYS else ""
    return f"browser {max(days, 0)} days old{due}"


def check_launch(cfg: Config, org: str, fleet: str, engine: str) -> bool:
    """True when this launch gets a browser. REFUSES one whose cell may not have it.

    An old browser only warns: the cell starts, its browser does not.
    """
    from . import isolation

    eff = isolation.effective_sandbox(cfg, org, fleet)
    if eff["browser"] == "off" or eff["state"] != "on":
        return False
    label = f"{org}/{fleet}"
    why = conflicts(cfg, eff, org, fleet)
    if engine != "opencode":
        why.append(f"only opencode gets a browser in this version, not {engine}")
    if why:
        raise _refuse("cct", label, why)
    text = age_text(eff, isolation.image_stamp(cfg, org, fleet))
    if text.startswith("browser not in the image"):
        raise CctError(
            f"cct: {label} has browser={eff['browser']}, but its image does not have it: run"
            f" `cct org provision-runner {org} --fleet {fleet}` again",
            EXIT_BLOCKED,
        )
    if "rebuild" in text:
        print(f"cct: WARN: {label}: {text}", file=sys.stderr)
    return True


def guard(cfg: Config, org: str, fleet: str, argv: list[str]) -> list[str]:
    """`argv` behind the image's key check: it refuses in the box, on the keys really there."""
    from . import isolation

    eff = isolation.effective_sandbox(cfg, org, fleet)
    if eff["browser"] == "off" or eff["state"] != "on":
        return argv
    said = ["--own-capped-key"] if eff["browser_key"] == "own-capped" else []
    return [GUARD, *said, "--", os.path.basename(argv[0]), *argv[1:]]


def mcp_entry(eff: dict[str, Any]) -> dict[str, Any]:
    """Opencode's `mcp` block for a cell with a browser: a stdio child, never a port."""
    return {
        "browser": {
            "type": "local",
            "command": ["cct-browser", "mcp"],
            "enabled": True,
            "environment": {
                "CCT_BROWSER_MODE": eff["browser"],
                "CCT_BROWSER_PROFILE": eff["browser_profile"],
            },
        }
    }


def view_refusal(cfg: Config, org: str, fleet: str) -> str:
    """Why nobody may watch this cell's desktop now ("" = they may). Asked again during a view."""
    try:
        return _view_refusal(cfg, org, fleet)
    except Exception:  # noqa: BLE001 what cannot be read may be private, off or root
        return "the cell's settings cannot be read"


def _view_refusal(cfg: Config, org: str, fleet: str) -> str:
    from . import isolation, orgs, privacy, settings

    if not fleet or orgs.org_of_fleet(cfg, fleet) != org:
        return "no such cell"
    rows = settings.rows(cfg)  # ONE read: `desktop` and `not private` are from the same moment
    for r in rows:
        if (r["scope_kind"], r["scope"], r["key"]) == ("fleet", fleet, privacy.SETTING_KEY):
            value = r.get("value")
            if not isinstance(value, dict) or value.get("on") is not False:
                return "the fleet is private"
    eff = isolation.resolve(cfg, isolation.load(cfg, rows), org, fleet)
    if eff["state"] != "on" or eff["browser"] != "desktop":
        return "the cell has no desktop"
    return "the cell may not have a browser now" if conflicts(cfg, eff, org, fleet) else ""


def view_argv(cfg: Config, org: str, fleet: str) -> list[str]:
    """The hop that pipes the desktop of this cell: fixed words and cct's own name for its user."""
    from . import isolation, runnerplan

    user = runnerplan.user_of(isolation.cell_name(cfg, org, fleet))
    return ["sudo", "-n", "-u", user, runnerplan.ENTER, "--view"]


def provision_steps(user: str) -> list[tuple[str, str]]:
    """The provisioning step that stops the script when the cell holds a claude login token."""
    pod = f"sudo -u {user} env XDG_RUNTIME_DIR=/run/user/$(id -u {user}) podman"
    return [
        (
            f"a browser cell never holds a claude login: stop if {user} has {CLAUDE_SECRET}",
            f"if {pod} secret exists {CLAUDE_SECRET}; then\n"
            f"  echo 'cct: {user} has the secret {CLAUDE_SECRET}: remove it, or set browser=off'"
            " >&2\n"
            "  exit 1\n"
            "fi",
        )
    ]
