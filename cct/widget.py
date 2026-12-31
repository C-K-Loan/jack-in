"""`cct widget`: which private apps may show one agent's chat (the embeddable chat widget).

The list is `<CCT_DIR>/widget-apps.json`: one web origin -> one agent. The dash reads it on every
request (dash/srv/embed.py) and lets exactly that origin frame exactly that agent's chat. Nothing
on the list means nothing is embeddable.

`allow` is human-only (the check and the audit file `cct org set-private` uses). That guards the
VERB, not the file: any process of the same user can write the file. So `read` judges every entry
again with the pattern `allow` uses, and an entry that fails is not embeddable.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from typing import TYPE_CHECKING, Any, NamedTuple

from . import isolation, privacy
from . import mapping as mapping_mod
from .commands import USAGES
from .errors import EXIT_BLOCKED, EXIT_OK, CctError, failed, usage
from .jsonio import locked, read_existing, write_json_atomic

if TYPE_CHECKING:
    from .config import Config

__all__ = ["App", "allow", "path", "read", "widget"]

# The origin goes into a response header (frame-ancestors): https only, lower case, no path, no
# wildcard, nothing that could end the directive.
_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
ORIGIN_RE = re.compile(rf"https://{_LABEL}(?:\.{_LABEL}){{0,8}}(?::[1-9][0-9]{{0,4}})?")
APP_LABEL_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,11}[a-z0-9])?")  # + "-widget" = a device label
AGENT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")


class App(NamedTuple):
    """One allowed app: its origin, the one agent it shows, and who that agent was at `allow`."""

    origin: str
    label: str
    agent: str
    fleet: str
    ids: tuple[str, str]  # (cct_uuid, uuid) at `allow`; "" = not known
    added: int
    mic: bool = False  # `--mic`: the chat may record the human and put the words in its box


def path(cfg: Config) -> str:
    """The list's file."""
    return os.path.join(cfg.cct_dir, "widget-apps.json")


def _entry(raw: Any) -> App | None:
    """One stored entry, or None when any part of it is not what `allow` would have written."""
    if not isinstance(raw, dict):
        return None
    texts = [raw.get(k) for k in ("origin", "label", "agent", "fleet")]
    ids, added, mic = raw.get("ids"), raw.get("added"), raw.get("mic", False)
    if (
        not all(isinstance(t, str) for t in texts)
        or type(added) is not int
        or type(mic) is not bool
    ):
        return None
    if not (isinstance(ids, list) and len(ids) == 2 and all(isinstance(i, str) for i in ids)):
        return None
    origin, label, agent, fleet = (str(t) for t in texts)
    good = ORIGIN_RE.fullmatch(origin) and APP_LABEL_RE.fullmatch(label)
    if not (good and AGENT_RE.fullmatch(agent) and fleet):
        return None
    return App(origin, label, agent, fleet, (ids[0], ids[1]), added, mic)


def read(cfg: Config) -> tuple[list[App], str]:
    """(usable apps, what is wrong with the file or ""). Never raises: a bad file allows none."""
    try:
        data = read_existing(path(cfg), {"v": 1, "apps": []})
    except (OSError, ValueError) as e:
        return [], f"{path(cfg)} cannot be read ({e}): no app is allowed"
    raw = data.get("apps") if isinstance(data, dict) and data.get("v") == 1 else None
    if not isinstance(raw, list):
        return [], f"{path(cfg)} is not a widget list: no app is allowed"
    found = [_entry(r) for r in raw]
    origins = [a.origin for a in found if a]
    labels = [a.label for a in found if a]
    apps = [  # one origin, one agent; one label, one app (it says which app a message came from)
        a for a in found if a and origins.count(a.origin) == 1 and labels.count(a.label) == 1
    ]
    bad = len(raw) - len(apps)
    return apps, f"{bad} bad or double entries in {path(cfg)} are ignored" if bad else ""


def _write(cfg: Config, apps: list[App]) -> None:
    write_json_atomic(path(cfg), {"v": 1, "apps": [a._asdict() for a in apps]}, indent=1)


def _sound(cfg: Config) -> list[App]:
    """The list for a writer: a file with anything wrong in it is never written over."""
    apps, wrong = read(cfg)
    if wrong:
        raise failed(f"cct widget: {wrong}. Repair or move the file first; nothing was changed")
    return apps


def _audit(cfg: Config, verb: str, origin: str, agent: str, who: str, *, mic: bool = False) -> None:
    ev = isolation._evidence_used(who)  # noqa: SLF001 -- the shared evidence
    row = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "scope": origin,
        "verb": verb,
        "to": {"agent": agent, **({"mic": True} if mic else {})},
        **isolation.who_fields(who),
        "verdict": "refused" if who and verb == "widget-allow" else "ok",
        **({"evidence": ev} if ev else {}),
    }
    isolation._audit(cfg, row)  # noqa: SLF001 -- the one shared audit file


def allow(cfg: Config, origin: str, agent: str, label: str = "", *, mic: bool = False) -> int:
    """Let `origin` show `agent`'s chat. Human-only; a private fleet's agent never."""
    if not ORIGIN_RE.fullmatch(origin):
        raise usage(
            f"cct widget allow: {origin!r} is not an app address: https://host or https://host:port,"
            " lower case, nothing after it"
        )
    label = label or origin[len("https://") :].split(":", 1)[0].split(".", 1)[0][:13].rstrip("-")
    if not APP_LABEL_RE.fullmatch(label):
        raise usage("cct widget allow: --label takes 1 to 13 of a-z, 0-9 and -")
    m = mapping_mod.load(cfg, agent) if AGENT_RE.fullmatch(agent) else None
    if not m:
        raise usage(f"cct widget allow: no agent {agent!r} on this machine (cct ls)")
    fleet = str(m.get("fleet") or "")
    if not fleet:
        raise usage(f"cct widget allow: {agent} has no fleet; give it one first (cct register)")
    if privacy.may_be_private(cfg, agent) or privacy.is_private_fleet(cfg, fleet):
        raise CctError(
            f"cct widget allow: refused: {agent} is in a private fleet, or may be",
            EXIT_BLOCKED,
        )
    who = isolation._not_human(cfg)  # noqa: SLF001 -- the one shared human check
    _audit(cfg, "widget-allow", origin, agent, who, mic=mic)
    if who:
        raise CctError(
            f"cct widget allow: refused: only the human may let an app show a chat ({who})",
            EXIT_BLOCKED,
        )
    ids = (str(m.get("cct_uuid") or ""), str(m.get("uuid") or ""))
    with locked(path(cfg)):
        apps = _sound(cfg)
        old = next((a for a in apps if a.origin == origin), None)
        if old:
            raise failed(
                f"cct widget allow: {origin} already shows {old.agent};"
                f" first: cct widget rm {origin}"
            )
        if any(a.label == label for a in apps):
            raise failed(
                f"cct widget allow: the label {label!r} is in use: give this app another with"
                " --label <name>"
            )
        _write(cfg, [*apps, App(origin, label, agent, fleet, ids, int(time.time()), mic)])
    isolation.warn_unproven(f"widget allow {origin} {agent}")
    print(f"cct widget: {origin} may show the chat of {agent}")
    if mic:
        print(
            f"cct widget: {origin} itself can then use the microphone as well: the browser asks in"
            " its name, and its own scripts can record without asking again"
        )
    return EXIT_OK


def _rm(cfg: Config, origin: str) -> int:
    """Take `origin` off the list. Closing never waits for a repair: other entries stay as they are.

    Only a file that is no list at all is refused; `read` allows nothing from that one anyway.
    """
    with locked(path(cfg)):
        try:
            data = read_existing(path(cfg), {"v": 1, "apps": []})
        except (OSError, ValueError):
            data = None
        raw = data.get("apps") if isinstance(data, dict) and data.get("v") == 1 else None
        if not isinstance(raw, list):
            raise failed(f"cct widget rm: {read(cfg)[1]}. Nothing was changed")
        gone = [r for r in raw if isinstance(r, dict) and r.get("origin") == origin]
        if not gone:
            raise failed(f"cct widget rm: {origin} is not on the list (cct widget ls)")
        kept = [r for r in raw if r not in gone]
        write_json_atomic(path(cfg), {**data, "apps": kept}, indent=1)
        wrong = read(cfg)[1]
    agents = ", ".join(str(r.get("agent")) for r in gone)
    who = isolation._not_human(cfg)  # noqa: SLF001 -- recorded only: closing access is free
    _audit(cfg, "widget-rm", origin, agents, who)
    print(f"cct widget: {origin} no longer shows the chat of {agents}")
    if wrong:
        print(f"cct widget: {wrong}", file=sys.stderr)
    return EXIT_OK


def _ls(cfg: Config, *, as_json: bool) -> int:
    apps, wrong = read(cfg)
    if as_json:
        print(json.dumps({"v": 1, "apps": [a._asdict() for a in apps], "problem": wrong}))
        return EXIT_OK
    if wrong:
        print(f"cct widget: {wrong}", file=sys.stderr)
    for a in apps:
        print(
            f"{a.origin}  {a.agent}  fleet={a.fleet}  label={a.label}{'  mic=on' if a.mic else ''}"
        )
    if not apps:
        print("cct widget: no app may show a chat (cct widget allow <origin> <agent>)")
    return EXIT_OK


def widget(cfg: Config, argv: list[str]) -> int:
    """Dispatch `cct widget allow|rm|ls`."""
    sub, rest = (argv[0], argv[1:]) if argv else ("", [])
    if sub == "allow" and len(rest) >= 2:
        flags, label, mic = rest[2:], "", False
        if "--mic" in flags:
            flags.remove("--mic")
            mic = True
        if len(flags) == 2 and flags[0] == "--label":
            label, flags = flags[1], []
        if not flags:
            return allow(cfg, rest[0], rest[1], label, mic=mic)
    if sub == "rm" and len(rest) == 1:
        return _rm(cfg, rest[0])
    if sub == "ls" and rest in ([], ["--json"]):
        return _ls(cfg, as_json=bool(rest))
    raise usage(USAGES["widget"])
