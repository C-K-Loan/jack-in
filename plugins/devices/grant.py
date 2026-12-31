"""The `cct devices` verbs: grant, ls, clear, reattach (the devices plugin's surface).

A grant hands ONE fleet cell access to USB device nodes — physical hardware the cell's agent
could use to reach past the sandbox — so the flow is deliberately heavy:

  cct devices grant <org> --fleet F devices=<by-id,...> [transmit=filtered|full]
      1. the fleet must have its OWN cell (isolation on at the fleet level, provisioned at
         its cell root) — a whole-org or inherited cell gets no devices;
      2. every path must be a stable /dev/serial/by-id/... path whose device is plugged in
         right now (the grant needs the real identity);
      3. the hid-lockdown check must PASS (plugins/devices/lockdown.py): USBGuard active with
         an implicit deny, HID-capable allow rules pinned to present devices, and no HID
         door for the granted device — otherwise the grant is REFUSED;
      4. any loosening (a grant, a changed device set, transmit filtered->full) goes through
         the human-only proof gate (cct/isolation.py, #1327) and EVERY attempt lands a row
         in ~/.cct/isolation-audit.jsonl, allowed or refused (one that fails steps 1-3 or on
         its arguments too, with the reason);
      5. the row is written, and the ROOT-OWNED marker step prints for the human to run —
         the marker (<cell root>/devices) is what the runner and cct-enter actually enforce,
         and root ownership is what a same-uid agent cannot forge.

  cct devices clear <org> --fleet F    tightening: an agent may run it (audited like the rest),
      and it works for a fleet whose cell is off or gone
  cct devices ls [<org>] [--json]      the grants, the live nodes, the marker state
  cct devices reattach <org> --fleet F  after a replug: re-verify the device and the
      host, and print the cell recreate step (human only, audited; decision c)

The transmit toggle (decision e, default FILTERED): the runner bakes
CCT_DEVICES_TRANSMIT into the cell, and the in-box cct-flipper refuses transmit-capable RPCs
(subghz/IR/NFC/RFID/iButton/BadUSB/U2F/BLE apps, GPIO output, GUI button injection) while
filtered — the transmit rule. Flipping to full is a loosening: human only.
"""

from __future__ import annotations

import contextlib
import os
import re
import shlex
import stat
import time
from typing import TYPE_CHECKING, Any

from cct.errors import EXIT_BLOCKED, CctError, usage

from . import lockdown

if TYPE_CHECKING:
    from collections.abc import Iterator

    from cct.config import Config

__all__ = ["TRANSMIT", "command"]

TRANSMIT = ("filtered", "full")
SETTING_KEY = "devices"
BY_ID_ROOT = "/dev/serial/by-id"  # stable, serial-keyed paths only (test seam: a constant)
_BY_ID_NAME = re.compile(r"[A-Za-z0-9._+-]+")
USAGE = (
    "cct devices grant <org> --fleet <f> devices=<by-id path,...> [transmit=filtered|full]\n"
    "       cct devices clear <org> --fleet <f>\n"
    "       cct devices reattach <org> --fleet <f>\n"
    "       cct devices ls [<org>] [--json]"
)


def _args(rest: list[str]) -> tuple[str, bool, list[str]]:
    """Split --fleet/--json off the words; the fleet name is positional-free."""
    fleet, as_json, words = "", False, []
    i = 0
    while i < len(rest):
        a = rest[i]
        if a == "--fleet":
            if i + 1 >= len(rest):
                raise usage(f"cct devices: --fleet needs a value\n{USAGE}")
            fleet, i = rest[i + 1], i + 1
        elif a == "--json":
            as_json = True
        else:
            words.append(a)
        i += 1
    return fleet, as_json, words


def _cell_of(cfg: Config, org: str, fleet: str) -> str:
    """The fleet's OWN cell ('' when it has none): devices never ride an inherited box."""
    from cct import isolation

    if not fleet:
        raise usage(f"cct devices: a grant needs --fleet (one cell, one device)\n{USAGE}")
    if not isolation.cell_fleet(cfg, org, fleet):
        raise CctError(
            f"cct devices: fleet {org}/{fleet} has no cell of its own — devices go to a"
            f" fleet that runs its own container (`cct org set-isolation {org} --fleet"
            f" {fleet} on`)",
            EXIT_BLOCKED,
        )
    if not isolation.migrated(cfg, org, fleet):
        raise CctError(
            f"cct devices: the cell {org}/{fleet} is not provisioned at its cell root yet —"
            f" run `cct org provision-runner {org} --fleet {fleet}` first",
            EXIT_BLOCKED,
        )
    return fleet


@contextlib.contextmanager
def _audit_refusal(cfg: Config, org: str, fleet: str, verb: str, to: list[str]) -> Iterator[None]:
    """Audit an attempt that a precondition refuses before the human gate is reached (B8)."""
    from cct import isolation

    try:
        yield
    except CctError as e:
        who = isolation._not_human(cfg)  # noqa: SLF001 -- the shared human probe (isolation.py)
        isolation._audit(  # noqa: SLF001 -- the shared audit trail (isolation-audit.jsonl)
            cfg,
            {
                "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "scope": f"{org}/{fleet}",
                "verb": verb,
                "to": to,
                "by": "agent" if who else "human",
                "proof": isolation._proof_used(who),  # noqa: SLF001
                "verdict": "refused",
                "why": str(e),
            },
        )
        raise


def _by_id_ok(p: str) -> bool:
    """A stable /dev/serial/by-id/<name> path (the raw ttyACMx churns on replug)."""
    rest = p[len(BY_ID_ROOT) + 1 :] if p.startswith(BY_ID_ROOT + "/") else ""
    return bool(_BY_ID_NAME.fullmatch(rest)) and p != BY_ID_ROOT + "/"


def _validate(paths: list[str]) -> list[str]:
    """Every path must be a stable by-id path to a plugged-in device node."""
    seen: list[str] = []
    for p in paths:
        if not _by_id_ok(p):
            raise usage(
                "cct devices grant: devices= takes /dev/serial/by-id/... paths (stable,"
                " serial-keyed — a raw ttyACMx changes on replug), comma-separated"
            )
        if p in seen:
            raise usage(f"cct devices grant: {p} is listed twice")
        seen.append(p)
        try:
            real = os.path.realpath(p)
            st = os.stat(real)
        except OSError:
            raise CctError(
                f"cct devices grant: device {p} is not plugged in / reachable right now —"
                " a grant needs the device present",
                EXIT_BLOCKED,
            ) from None
        if not stat.S_ISCHR(st.st_mode):
            raise CctError(
                f"cct devices grant: {p} resolves to {real}, which is not a device node",
                EXIT_BLOCKED,
            )
    return seen


def _lockdown(paths: list[str]) -> None:
    """The precondition: refuse the grant unless hid-lockdown passes (fail closed)."""
    res = lockdown.check(paths)
    for w in res.warns:
        print(f"cct devices: WARN: {w}")
    if not res.ok:
        raise CctError(
            "cct devices grant: REFUSED — the hid-lockdown check failed (the device can"
            " re-enumerate as a USB keyboard and that must be contained first):\n  "
            + "\n  ".join(res.fails)
            + "\nFix the host state (infra), or ask infra; `cct doctor hid-lockdown` shows it.",
            EXIT_BLOCKED,
        )


def _row(cfg: Config, fleet: str) -> dict[str, Any]:
    """The stored grant row of a fleet ({} when none)."""
    from cct import settings

    row = settings.stored(cfg, "fleet", fleet, SETTING_KEY)
    return row if isinstance(row, dict) else {}


def _write(cfg: Config, fleet: str, row: dict[str, Any]) -> None:
    from cct import settings

    settings.set_value(cfg, "fleet", fleet, SETTING_KEY, row)


def _loosens(new: dict[str, Any]) -> list[str]:
    """What a grant write widens: ANY device grant is a loosening (r1-4).

    An identical re-add hands the cell the hardware again, so it is the human's action too
    — there is no agent-refreshable freshness here (the runner re-checks hid-lockdown at
    every spawn instead of trusting a stamp).
    """
    out: list[str] = []
    if new.get("paths"):
        out.append("grants the cell USB device access to " + ", ".join(new["paths"]))
    if new.get("transmit") == "full":
        out.append("unfilters transmit-capable RPCs (transmit=full)")
    return out


def _marker_step(cfg: Config, org: str, fleet: str, row: dict[str, Any]) -> str:
    """The provisioning line for the ROOT-OWNED marker (the runner and cct-enter enforce it)."""
    from cct import isolation

    slug = isolation.cell_name(cfg, org, fleet)
    root = os.path.join(isolation.CELLS_ROOT, slug)
    # every word is quoted: this line is pasted into the human's root shell (S3)
    lines = shlex.join([*row["paths"], f"transmit={row['transmit']}"])
    return (
        f"printf '%s\\n' {lines} | sudo tee {shlex.quote(root + '/devices')}"
        "   # root-owned; the cell's devices"
        " and the transmit filter the runner enforces"
    )


def _grant_args(words: list[str]) -> tuple[list[str], str]:
    """`devices=` and `transmit=` of a grant, checked: (paths, transmit or '')."""
    paths: list[str] = []
    transmit = ""
    for w in words:
        k, sep, v = w.partition("=")
        if not sep or k not in ("devices", "transmit"):
            raise usage(
                f"cct devices grant: {w!r} is not devices=<by-id,...> or transmit=\n{USAGE}"
            )
        if k == "devices":
            paths = [x.strip() for x in v.split(",") if x.strip()]
        elif v not in TRANSMIT:
            raise usage(f"cct devices grant: transmit= must be one of {', '.join(TRANSMIT)}")
        else:
            transmit = v
    if not paths:
        raise usage(f"cct devices grant: devices=<by-id path,...> is required\n{USAGE}")
    return paths, transmit


def _grant(cfg: Config, org: str, fleet: str, words: list[str]) -> int:
    from cct import isolation

    with _audit_refusal(cfg, org, fleet, "devices grant", words):
        _cell_of(cfg, org, fleet)
        # the row is stored by fleet name: ask under every org it can take effect in
        for o in isolation.scope_orgs(cfg, org, fleet, "devices grant"):
            if isolation.effective_sandbox(cfg, o, fleet)["browser"] != "off":
                raise CctError(
                    f"cct devices grant: refused: {o}/{fleet} has a browser, and a page must"
                    " never reach hardware; set browser=off first",
                    EXIT_BLOCKED,
                )
        paths, transmit = _grant_args(words)
        _validate(paths)
        _lockdown(paths)
    kept = _row(cfg, fleet).get("transmit")  # any same-uid agent can write the store (S3)
    new = {
        "paths": paths,
        "transmit": transmit or (kept if kept in TRANSMIT else "filtered"),
    }
    isolation.gate(cfg, f"{org}/{fleet}", "devices grant", new, _loosens(new))
    _write(cfg, fleet, new)
    print(f"cct devices: {org}/{fleet} granted {', '.join(paths)} (transmit={new['transmit']})")
    print(
        "NOTE: transmit=filtered is ADVISORY only — the filter runs inside the cell, so"
        " any code there can talk to the port directly. The hard boundaries are"
        " hid-lockdown (re-checked at every spawn) and the transmit rule (every transmit"
        " is the human's one-action OK)."
    )
    print("now run the marker step (the runner enforces exactly this):")
    print("  " + _marker_step(cfg, org, fleet, new))
    return 0


def _clear(cfg: Config, org: str, fleet: str) -> int:
    from cct import isolation, orgs

    # no _cell_of: a tightening is never blocked, also when the cell is off or gone (B7)
    if not fleet:
        raise usage(f"cct devices clear: --fleet is required\n{USAGE}")
    owner = orgs.org_of_fleet(cfg, fleet)
    if owner and owner != org:
        raise usage(f"cct devices clear: fleet {fleet} belongs to {owner}, not {org}")
    if not _row(cfg, fleet).get("paths"):
        print(f"cct devices: {org}/{fleet} has no devices grant (nothing to clear)")
        return 0
    isolation.gate(cfg, f"{org}/{fleet}", "devices clear", "clear", [])
    _write(cfg, fleet, {})
    slug = isolation.cell_name(cfg, org, fleet)
    print(f"cct devices: {org}/{fleet} cleared")
    print(
        "remove the marker the same way (sudo rm -f "
        f"{os.path.join(isolation.CELLS_ROOT, slug, 'devices')})"
    )
    return 0


def _reattach(cfg: Config, org: str, fleet: str) -> int:
    from cct import isolation, runnerplan

    with _audit_refusal(cfg, org, fleet, "devices reattach", []):
        _cell_of(cfg, org, fleet)
        old = _row(cfg, fleet)
        if not old.get("paths"):
            raise CctError(
                f"cct devices reattach: {org}/{fleet} has no devices grant", EXIT_BLOCKED
            )
        _validate(old["paths"])
        _lockdown(old["paths"])
    who = isolation._not_human(cfg)  # noqa: SLF001 -- the shared human probe (isolation.py)
    isolation._audit(  # noqa: SLF001 -- the shared audit trail (isolation-audit.jsonl)
        cfg,
        {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "scope": f"{org}/{fleet}",
            "verb": "devices reattach",
            "to": old["paths"],
            **isolation.who_fields(who),
            "verdict": "refused" if who else "ok",
        },
    )
    if who:
        raise CctError(
            f"cct devices reattach: refused — recreating the cell container kills the"
            f" agent that runs in it, so it is the human's action ({who})",
            EXIT_BLOCKED,
        )
    slug = isolation.cell_name(cfg, org, fleet)
    user = runnerplan.user_of(slug)
    for p in old["paths"]:
        print(f"cct devices: {p} -> {os.path.realpath(p)} now")
    print(
        "if the device moved (a replug/reboot changes the ttyACMx node), recreate the cell"
        f" container — the next spawn rebuilds it with the new node:\n"
        f"  sudo -u {user} podman rm -f {user}"
    )
    return 0


def _ls(cfg: Config, org: str | None, fleet: str, as_json: bool) -> int:
    import json

    from cct import containerrunner, orgs

    rows = []
    for fname, row in sorted(containerrunner.devices_rows(cfg).items()):
        org_of = orgs.org_of_fleet(cfg, fname) or ""
        if org and org_of != org:
            continue
        if fleet and fname != fleet:
            continue
        nodes = [os.path.realpath(p) if os.path.exists(p) else "(absent)" for p in row["paths"]]
        marker = containerrunner.devices_marker(cfg, org_of, fname) if org_of else None
        state = (
            "no marker (run the grant's step)"
            if marker is None
            else (
                "marker matches"
                if [marker[0], marker[1]] == [row["paths"], row["transmit"]]
                else "marker DIFFERS from the grant"
            )
        )
        rows.append(
            {
                "org": org_of,
                "fleet": fname,
                "paths": row["paths"],
                "transmit": row["transmit"],
                "nodes": nodes,
                "marker": state,
            }
        )
    if as_json:
        print(json.dumps({"grants": rows}, indent=2))
        return 0
    for r in rows:
        print(
            f"{r['org']}/{r['fleet']}  {', '.join(r['paths'])}"
            f"  transmit={r['transmit']}  [{r['marker']}]"
        )
    if not rows:
        print("no devices grants")
    return 0


def command(cfg: Config, argv: list[str]) -> int:
    """Dispatch `cct devices <grant|clear|reattach|ls> ...`."""
    if not argv:
        raise usage(USAGE)
    sub, rest = argv[0], argv[1:]
    if sub not in ("grant", "clear", "reattach", "ls"):
        raise usage(f"cct devices: unknown subcommand {sub!r}\n{USAGE}")
    fleet, as_json, words = _args(rest)
    from cct import orgs

    if sub == "ls":
        want = words[0] if words else ""
        org = orgs.resolve_org(cfg, want) if want else None
        if want and org is None:
            raise usage(f"cct devices ls: no such org {want!r} (cct org ls)\n{USAGE}")
        return _ls(cfg, org, fleet, as_json)
    if sub == "grant":
        pos = [w for w in words if "=" not in w]
        kv = [w for w in words if "=" in w]
        if len(pos) != 1:
            raise usage(f"cct devices grant: exactly one org\n{USAGE}")
        org = orgs.resolve_org(cfg, pos[0])
        if org is None:
            raise usage(f"cct devices grant: no such org {pos[0]!r} (cct org ls)\n{USAGE}")
        return _grant(cfg, org, fleet, kv)
    if len(words) != 1:
        raise usage(f"cct devices {sub}: exactly one org\n{USAGE}")
    org = orgs.resolve_org(cfg, words[0])
    if org is None:
        raise usage(f"cct devices {sub}: no such org {words[0]!r} (cct org ls)\n{USAGE}")
    if sub == "clear":
        return _clear(cfg, org, fleet)
    return _reattach(cfg, org, fleet)
