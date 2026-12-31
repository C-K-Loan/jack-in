"""The `preview` plugin: a dash tab showing a local dev server.

Phone, tablet and desktop sizes (docs/PLUGINS.md).

Off unless CCT_PLUGINS lists it. The code is dash.py.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from cct.plugins import PluginApi

PLUGIN = {
    "name": "preview",
    "version": "1",
    "dash": True,
    "keys": [
        (
            "CCT_PLUGIN_PREVIEW_PORTS",
            "profile",
            "preview: comma list of the loopback ports the dash may relay (default empty: nothing)",
        ),
    ],
}


def register(api: PluginApi) -> None:
    """No CLI verbs or hooks: the one key (the ports the dash may relay) is read by the dash."""
    api.add_keys(cast("list[tuple[str, str, str]]", PLUGIN["keys"]))
