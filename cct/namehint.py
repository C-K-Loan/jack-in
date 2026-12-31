"""Names typed wrong: what the name verbs add to a refusal (JANK-SIM 1, 2, 4).

It only words refusals. Nothing here delivers, resumes or stops anything, and no caller may act on a
name it returns. A name `privacy.hidden` keeps from the caller is left out, so the refusal for it is
the one an unknown name gets. A voice front end gets "no such agent" and nothing else.
"""

from __future__ import annotations

import re
import time
from typing import TYPE_CHECKING

from . import mapping, names, privacy
from .display import voice_via_ok
from .errors import EXIT_FAILED, EXIT_USAGE, CctError

if TYPE_CHECKING:
    from .config import Config
    from .resolve import World

# the verbs that stop a process: a reader must not be handed a command to run on another agent
_STOPPING = {"kill": "nothing was killed", "restart": "nothing was restarted"}
_ECHOABLE = re.compile(r"[A-Za-z0-9 _-]{1,64}")
_PREFIX_MIN = 3
_MAX_NAMES = 5


class NameRefusedError(CctError):
    """A refusal whose `brief` (no suggestion) is all that may be written where others read it."""

    def __init__(self, brief: str, rest: str, exit_code: int) -> None:
        """`brief` is the first sentence; `rest` is for the caller's eyes only."""
        super().__init__(f"{brief}{rest}", exit_code)
        self.brief = brief


def shown(typed: str) -> str:
    """The typed name as a refusal echoes it: it can hold control characters."""
    return f"'{typed}'" if _ECHOABLE.fullmatch(typed) else repr(typed[:64])


def _voice(cfg: Config, from_override: str) -> bool:
    claim = from_override or cfg.env.get("CCT_SEND_ORIGIN") or ""
    return " via " in claim or bool(voice_via_ok(cfg))


def _no_agent(verb: str, typed: str) -> CctError:
    return CctError(f"cct {verb}: no such agent {shown(typed)}", EXIT_FAILED)


def _active(cfg: Config, world: World) -> set[str]:
    return set(world.live_names()) | set(mapping.all_names(cfg))


def _near(cfg: Config, world: World, typed: str) -> list[str]:
    """Visible active names close to `typed`, or starting with it. A suggestion, never a target."""
    want = names.slug(typed)
    have = {n for n in _active(cfg, world) if not n.endswith("-grid")}
    found = names.near_misses(want, sorted(have), maxd=2)
    if len(want) >= _PREFIX_MIN:
        found += [n for n in sorted(have) if n.startswith(want) and n not in found]
    return [n for n in found if not privacy.hidden(cfg, (n,))][:_MAX_NAMES]


def _listed(verb: str, found: list[str]) -> str:
    if verb in _STOPPING:
        return f" Did you mean: {', '.join(found)}? Check with cct ls first."
    return f" Did you mean {' or '.join(found)}?"


def check_typed(cfg: Config, world: World, verb: str, typed: str) -> None:
    """Refuse a name that cct would have to rewrite (capitals, spaces): never silently map it.

    The CLI entry of the verbs only: internal callers pass the names cct itself wrote.
    """
    if names.slug(typed) == typed:
        return
    if _voice(cfg, ""):
        raise _no_agent(verb, typed)
    said = f"{_STOPPING[verb]}. " if verb in _STOPPING else ""
    brief = (
        f"cct {verb}: {said}Names are lowercase with '-' for spaces, so {shown(typed)} is not one."
    )
    want = names.slug(typed)
    there = want in _active(cfg, world) and not privacy.hidden(cfg, (want,))
    raise NameRefusedError(brief, _listed(verb, [want]) if there else "", EXIT_USAGE)


def _known(cfg: Config, world: World, name: str) -> bool:
    """A live pane or any record, active or archived, is called `name`: it is not unknown."""
    return (
        world.has_live(name)
        or world.mapping(name) is not None
        or mapping.load(cfg, name, include_archived=True) is not None
        or mapping.load_archived(cfg, name) is not None
    )


def _renamed(cfg: Config, verb: str, name: str) -> str:
    """The note for a former name with ONE owner the caller may see, else ''."""
    from . import ids as ids_mod
    from .resolve import former_name_owners

    owners = former_name_owners(cfg, name)
    if len(owners) != 1 or privacy.hidden(cfg, (owners[0],)):
        return ""
    new = owners[0]
    if mapping.load(cfg, new) is not None:
        then = ". Check with cct ls first." if verb in _STOPPING else "."
        then = "; send there." if verb == "send" else then
    elif mapping.load_archived(cfg, new) is not None:
        then = ", which is archived."
    else:
        return ""
    when = ""
    if ids_mod.enabled(cfg):
        for _cid, rec in ids_mod.iter_raw_records(cfg):
            if rec.get("name") == new and rec.get("former_name") == name and rec.get("renamed_at"):
                when = time.strftime(" on %Y-%m-%d", time.localtime(int(rec["renamed_at"])))
    return f" {shown(name)} was renamed to '{new}'{when}{then}"


def refuse_voice_unknown(
    cfg: Config, world: World, verb: str, name: str, from_override: str = ""
) -> None:
    """Ahead of a refusal with words of its own: a voice front end gets "no such agent".

    `send --on-wake` to a name with no record is refused by `_park_on_wake` ("has no mapping"), and
    those words and rc set an unknown name apart from a private one (`_refuse_voice_to_private`).
    """
    if _voice(cfg, from_override) and not _known(cfg, world, name):
        raise _no_agent(verb, name)


def unknown(
    cfg: Config,
    world: World,
    verb: str,
    name: str,
    brief: str,
    *,
    exit_code: int = EXIT_FAILED,
    from_override: str = "",
) -> None:
    """At a FINAL "there is no such agent" refusal: raise the helpful one, if there is one.

    Returns when the name is known or nothing can be added, and the caller's own words stand.
    `brief` is the caller's first sentence.
    """
    if _known(cfg, world, name):
        return
    if _voice(cfg, from_override):
        raise _no_agent(verb, name)
    rest = _renamed(cfg, verb, name)
    if not rest:
        found = _near(cfg, world, name)
        if not found:
            return
        rest = _listed(verb, found)
    if verb in _STOPPING:
        brief = brief.replace(f"cct {verb}: ", f"cct {verb}: {_STOPPING[verb]}. ", 1)
    elif verb == "send":
        rest = f"{rest} Nothing was sent."
    raise NameRefusedError(brief, rest, exit_code)
