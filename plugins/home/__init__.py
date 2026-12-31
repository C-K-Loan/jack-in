"""The `home` plugin: extra dashboard views (docs/PLUGINS.md). The code is dash.py."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from cct.plugins import PluginApi

PLUGIN = {"name": "home", "version": "1", "dash": True}


def register(api: PluginApi) -> None:
    """No CLI verbs, hooks or keys: `cct` loads this for CCT_PLUGINS=home and has nothing to add."""
