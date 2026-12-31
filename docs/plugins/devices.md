# Plugin `devices`: USB devices for a cell

Optional. Off until `CCT_PLUGINS` lists `devices`. Linux only. It needs a host that runs cells, USBGuard,
`sudo` for the person who grants, and the USB serial device itself (the first supported is a Flipper Zero).

## What it does

Gives ONE cell exclusive use of a USB serial device, behind three gates:

1. The grant is the human's: `cct devices grant <org> --fleet F devices=<by-id,...> [transmit=filtered|full]`
   goes through the human proof, and every attempt lands a row in the isolation audit log. An agent may only
   tighten (`cct devices clear`).
2. `cct doctor hid-lockdown` (USBGuard active with an implicit block policy, no rule that could bind a
   keyboard, disk or network class) is re-run at every spawn of a granted cell, never cached.
3. A root-owned marker file `<cell root>/devices` lists what the cell may bind; the cell runner refuses
   anything else.

Other verbs: `cct devices ls [<org>]`, `cct devices reattach <org> --fleet F` (human, after a replug).
The transmit filter (`filtered`, the default) is advisory: code inside the cell can talk to the port
directly. The hard boundaries are on the host. Details: `plugins/devices/README.md`.

Without the plugin, a cell with a device grant refuses to launch and the verbs say the plugin is off.
When USBGuard cannot be read, the check fails closed and names what it asked for.

## Settings

The plugin has no `CCT_*` keys of its own. Two inputs:

| Input | Meaning |
|---|---|
| `usbguard` on PATH | the live USBGuard state (read-only IPC) |
| `/var/lib/cct/usbguard-status.json` | a root-written status file used when the daemon cannot be asked (root-owned, at most 15 minutes old) |

## What it may touch

- USB: reads USBGuard state; never changes a rule.
- Files: the fleet's device grant in the cct state folder; reads the root-owned marker. It never writes the
  marker: `grant` prints the one `sudo` line the human runs.
- Audit: appends to `~/.cct/isolation-audit.jsonl`.
- Network and secrets: none.
