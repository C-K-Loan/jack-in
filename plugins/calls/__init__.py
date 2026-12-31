"""The `calls` plugin: voice calls between the dash and the app on the call host.

dash.py is the dash side (the WebRTC bridge), toolsock.py the socket the app asks its fleet tools
on, tools.py the answers, switch.py the `cct calls` verb, check.py its `check`, and etc/calls/ holds
what root installs on the call host. docs/CALLS-BRIDGE.md has the design and the deploy steps.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from cct.plugins import PluginApi

PLUGIN = {
    "name": "calls",
    "version": "2",
    "cli": True,
    "dash": True,
    "verbs": ["calls"],
    "keys": [
        (
            "CCT_PLUGIN_CALLS_PYTHON",
            "profile",
            "calls: the python (a venv with `pip install aiortc`) that runs the call helper; "
            "default the dash's own",
        ),
        (
            "CCT_PLUGIN_CALLS_PROJECT",
            "profile",
            "calls: the project of the pane-less identity the first Call press registers; "
            "profile file only, needed",
        ),
        (
            "CCT_PLUGIN_CALLS_FLEET",
            "profile",
            "calls: the fleet of that identity (in an org); profile file only, needed",
        ),
        (
            "CCT_PLUGIN_CALLS_INTO",
            "profile",
            "calls: sessions on other computers that may be called, "
            "session=sshhost:/path/of/the.sock, comma separated; profile file only, default none",
        ),
    ],
}


def register(api: PluginApi) -> None:
    """Add the `calls` verb and declare the key."""
    from cct.commands import Command

    from . import switch

    api.add_keys(PLUGIN["keys"])  # type: ignore[arg-type]
    api.add_command(
        Command(
            "calls",
            "SANDBOX",
            "[status|off|on|check|smoke|summary]",
            "voice calls: what is up, the kill switch (off: anyone; on: the human), check "
            "(do the press helper's pictures still fit the app? no call, no click), smoke (one "
            "real test call), and the summary a master writes for its voice clone",
        ),
        switch.command,
    )
