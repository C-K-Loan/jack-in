"""The fleet's four work groups, for `cct ls --json --groups`.

The dash's /api/groups and /api/v1/groups use the same names.

needs-input       an agent that cannot go on until somebody answers
                  (declared blocked, or waiting on a human)
ready-for-review  an agent that declared itself done: its result waits for a look
working           an agent mid-task
idle              every other live agent (idle, waiting on a peer, no declared state)

Pure functions over the declared fields a live `ls --json` row already carries
(`state`, `on`); no pane, no transcript, no network. The dash adds what only it knows
(an open dialog on the pane, an open REVIEW item).
"""

from __future__ import annotations

from typing import Any

GROUPS = ("needs-input", "ready-for-review", "working", "idle")
GROUPS_SCHEMA = 1


def group_of(row: dict[str, Any]) -> str:
    """The group of one live `ls --json` row, from its declared `state` and `on`."""
    state = str(row.get("state") or "").lower()
    on = str(row.get("on") or "").lower()
    if state == "blocked" or (state == "waiting" and on == "human"):
        return "needs-input"
    if state == "done":
        return "ready-for-review"
    if state == "working":
        return "working"
    return "idle"


def annotate(envelope: dict[str, Any]) -> dict[str, Any]:
    """Add `group` to every live row, plus `groups` (group -> names) and `groups_schema`.

    Additive: `schema` stays 1 and no existing key changes, so a reader of the plain
    envelope is untouched.
    """
    names: dict[str, list[str]] = {g: [] for g in GROUPS}
    for row in envelope.get("live") or []:
        g = group_of(row)
        row["group"] = g
        names[g].append(row["name"])
    envelope["groups_schema"] = GROUPS_SCHEMA
    envelope["groups"] = names
    return envelope
