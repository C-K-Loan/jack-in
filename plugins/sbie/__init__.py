"""cct plugin ``sbie``: the Sandboxie wrapper (boxd on Windows) and its cell tool, boxproxy.

Two halves. ``boxproxy`` runs on the cct host behind ``cct sandbox-model box-proxy``; ``sbiemain``
and the other ``sbie*`` modules are boxd, which runs on the Windows host from its own copy of this
directory (``python -m plugins.sbie.sbiemain``). boxd imports nothing from ``cct``, so neither may
this file at import time. See plugins/sbie/README.md.
"""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from cct.config import Config
    from cct.plugins import PluginApi

PLUGIN = {
    "name": "sbie",
    "version": "1",
    "cli": True,
    "verbs": [],
    "subcommands": [
        "sandbox-model box-proxy",
        "sandbox-model box-proxy-unit",
        "sandbox-model box-allow",
    ],
    "keys": [],
    "hooks": [],
}


def _box_proxy(cfg: Config, argv: list[str]) -> int:
    """`box-proxy` (foreground), `box-proxy-unit [show|install]`, `box-allow`."""
    from . import boxproxy  # lazy: every cct invocation imports this package

    if argv == ["box-proxy"]:
        return boxproxy.serve(cfg)
    if argv == ["box-allow"]:
        print(boxproxy.allow_hint(cfg))
        return 0
    if argv[1:] == ["install"]:
        return boxproxy.install_unit(cfg)
    sys.stdout.write(boxproxy.unit_text(cfg))
    return 0


def register(api: PluginApi) -> None:
    """Serve the box-proxy sub-verbs of the core `cct sandbox-model` verb."""
    for sub in ("box-proxy", "box-proxy-unit", "box-allow"):
        api.add_subcommand("sandbox-model", sub, _box_proxy)
