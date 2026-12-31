"""The `diffreview` plugin: review an agent's worktree diff in the dash (docs/PLUGINS.md).

Off unless CCT_PLUGINS lists it. The code is dash.py and review.js.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from cct.plugins import PluginApi

PLUGIN = {"name": "diffreview", "version": "1", "dash": True}


def register(api: PluginApi) -> None:
    """No CLI verbs, hooks or keys: everything is on the dash side."""
