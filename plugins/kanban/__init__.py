"""The `kanban` plugin: a board over the cct task rows in the dash (docs/PLUGINS.md).

Off unless CCT_PLUGINS lists it. The code is dash.py.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from cct.plugins import PluginApi

PLUGIN = {
    "name": "kanban",
    "version": "1",
    "dash": True,
    "keys": [
        (
            "CCT_PLUGIN_KANBAN_GH_TOKEN_FILE",
            "profile",
            "kanban: file (mode 0600, dash user's) with the token for the board's gh lookups",
        ),
        (
            "CCT_PLUGIN_KANBAN_GH_TOKEN_CMD",
            "profile",
            "kanban: command (no shell, 5 s) printing that token; used when no token file is set",
        ),
    ],
}


def register(api: PluginApi) -> None:
    """No CLI verbs or hooks: only the two optional token keys the dash side reads."""
    api.add_keys(cast("list[tuple[str, str, str]]", PLUGIN["keys"]))
