"""cct tag — free-form labels on sessions, orthogonal to fleet/project/role.

TAG section. Stored in the mapping `tags:[]` (F6 merge-write keeps them
through resume/restart/switch/rename) and mirrored to the tmux @tags option
(cosmetic, never load-bearing).
"""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING, Any

from . import mapping as mapping_mod
from . import names
from .errors import failed, usage

if TYPE_CHECKING:
    from collections.abc import Sequence
    from typing import TextIO

    from .config import Config
    from .resolve import World

__all__ = ["matches", "tag"]


def _validate_tag(t: str) -> str:
    t = names.slug(t)
    names.validate_name(t, what="tag")  # same strict allowlist (TAG-02)
    return t


def parse_ops(ops: Sequence[str]) -> list[tuple[str, str]]:
    """Validate ordered add/remove operations before taking the mapping lock."""
    parsed: list[tuple[str, str]] = []
    for op in ops:
        if op[:1] not in ("+", "-"):
            raise usage(f"cct tag: ops must be +tag or -tag (got '{op}')")
        parsed.append((op[0], _validate_tag(op[1:])))
    return parsed


def apply_ops(
    current: Sequence[str], ops: Sequence[tuple[str, str]]
) -> tuple[list[str], list[str]]:
    """Apply a validated tag intent to the current authoritative list."""
    tags = list(current)
    notes = []
    for sign, tag in ops:
        if sign == "+":
            if tag in tags:
                notes.append(f"cct tag: '{tag}' already set (no-op)")
            else:
                tags.append(tag)
        elif tag in tags:
            tags.remove(tag)
        else:
            notes.append(f"cct tag: '{tag}' not set — nothing to remove")
    return tags, notes


def tag(
    cfg: Config,
    world: World,
    name: str,
    ops: Sequence[str],
    *,
    out: TextIO | None = None,
    dry_run: bool = False,
) -> int:
    """Ops: list of '+foo'/'-bar'. Empty ops -> list current tags; dry_run shows the result."""
    out = sys.stdout if out is None else out
    name = names.slug(name)
    m = mapping_mod.load(cfg, name)
    if not m:
        raise failed(f"cct tag: no mapping for '{name}' (is it a cct session?)")

    if not ops:  # list
        tags = list(m.get("tags") or [])
        print(" ".join(tags) if tags else "(no tags)", file=out)
        return 0

    from . import headless

    # Validate every op BEFORE the lock (a usage refusal must not hold it), then apply them
    # to the list AS IT IS UNDER THE LOCK (RMW): applied to a copy read up here, `cct tag +a`
    # and `cct tag +b` concurrent on one session lost one of them.
    parsed = parse_ops(ops)
    headless.refuse_rewrite(cfg, world, name, m, "tag")
    if dry_run:  # DRYRUN: same validation, same notes, the resulting tags, and no write
        current, messages = apply_ops(m.get("tags") or [], parsed)
        for note in messages:
            print(note, file=sys.stderr)
        print(
            f"cct tag: would set tags of '{name}' to: {' '.join(current) or '(no tags)'}", file=out
        )
        return 0
    notes: list[str] = []

    def apply(prev: dict[str, Any]) -> dict[str, Any]:
        current, messages = apply_ops(prev.get("tags") or [], parsed)
        notes.extend(messages)
        return {"tags": current}

    from . import dbmappings

    if dbmappings.enabled(cfg):
        tags, notes = dbmappings.tags(cfg, name, [sign + tag for sign, tag in parsed])
    else:
        tags = list(mapping_mod.set_fields(cfg, name, merge=apply).get("tags") or [])
    for note in notes:
        print(note, file=sys.stderr)
    if world.tmux.has_session(name):
        world.tmux.set_option(name, "@tags", ",".join(tags))  # TAG-05 cosmetic
    print(" ".join(tags) if tags else "(no tags)", file=out)
    return 0


def matches(mapping_tags: Sequence[str] | None, wanted: Sequence[str]) -> bool:
    """--tag filter: multiple wanted tags = OR (TAG-04)."""
    have = set(mapping_tags or [])
    return any(w in have for w in wanted)
