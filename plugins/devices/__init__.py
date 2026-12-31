"""cct plugin ``devices``: USB devices for sandbox cells (Flipper Zero first).

One fleet cell gets access to USB device nodes — physical hardware — behind three gates:
the human-only audited grant verb (`cct devices grant`, cct/isolation.py proof #1327), the
hid-lockdown host check (USBGuard implicit deny + operator-exact interface rules; decision a),
and the root-owned cell marker enforced by the runner and cct-enter v17 (which also runs
the hid-lockdown helper live on every device bind — a --device flag or a device-node
--volume). The in-box half
(cct-flipper, the Flipper protobuf RPC client with a transmit filter) ships with the cell
image (etc/org-agent/ — the image build context).

See plugins/devices/README.md for
the operator flow.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from cct.plugins import PluginApi

PLUGIN = {
    "name": "devices",
    "version": "1",
    "cli": True,
    "verbs": ["devices"],
    "keys": [],
    "hooks": [],
    "doctor": ["hid-lockdown"],
}


def register(api: PluginApi) -> None:
    """Add the `devices` verb and the `hid-lockdown` doctor sub-check to this cct."""
    from cct.commands import Command

    from . import grant, lockdown

    api.add_command(
        Command(
            "devices",
            "SANDBOX",
            "grant|ls|clear|reattach ...",
            "USB devices for a cell (Flipper first): human-only grant, hid-lockdown gated",
        ),
        grant.command,
    )
    api.add_doctor_check("hid-lockdown", lockdown.doctor)
