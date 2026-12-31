# devices (cct plugin)

USB devices for sandbox cells — first a Flipper Zero (USB CDC serial) — with `full
control` (CLI passthrough, storage ls/get/put, screen) for ONE cell, exclusive, and three
gates in front of the hardware:

1. **The grant is the human's.** `cct devices grant <org> --fleet F devices=<by-id,...>
   [transmit=filtered|full]` — any grant or widening goes through the #1327 human proof and
   every attempt (allowed or refused) lands a row in `~/.cct/isolation-audit.jsonl`. An
   agent can only tighten (`clear`, which also works when the fleet's cell is off or gone). The grant refuses unless `cct doctor hid-lockdown`
   passes, and prints the marker provisioning step the human runs with sudo.
2. **hid-lockdown (the BadUSB precondition), re-run at EVERY spawn of a granted cell —
   never a cached pass.** USBGuard must be active with an implicit block policy; every
   allow rule that can bind more than a serial port or a hub (HID, mass storage, network,
   vendor-specific, any other class, or any rule without an exact vid:pid, because many Linux
   drivers bind by vid:pid alone) must be pinned (serial + physical port) to a currently
   present device. A rule for a granted device names its exact vid:pid and matches the WHOLE
   interface set, CDC-ACM (`02:02:00` to `02:02:06`) and CDC-data (`0a`) only:

   `allow id <vid:pid> serial "<serial>" via-port "<port>" with-interface equals-ordered
   { 02:02:01 0a:00:00 }`

   with the triples the device really has, in its own order (`usbguard list-devices` shows
   them). Use `equals-ordered`: plain `equals` is accepted only when no two items can match
   the same interface, because usbguard then lets a repeated item hide another interface.
   `usbguard list-rules` prints `equals` without its operator (`{ A B }`, or just `A`); the
   check reads it that way too. `02:*:*` is refused (it also matches CDC-ECM/NCM and RNDIS
   network cards), and so are `all-of` (a composite CDC+HID re-enumeration satisfies it),
   `one-of`, `none-of` and no interface condition at all. A USB-serial converter (ttyUSB) has
   vendor interfaces: its rule takes exact `ff:xx:xx` triples and must pin serial and port.
   An allow rule the check cannot parse fails it. State is read from the
   daemon's IPC (`usbguard get-parameter ImplicitTarget` + `list-rules`, read-only
   privileges) or a root-written status file at `/var/lib/cct/usbguard-status.json`
   (root-owned file AND directory, no group/world write, 15 min freshness); neither
   readable is a fail-closed refusal that names the ask. Serial/VID/PID/name are
   device-reported and SPOOFABLE: the containment is the physical-port pin + the
   interface-class set, not the serial.
3. **The root-owned marker.** `<cell root>/devices` (root-owned, provisioned by the human
   with the step the grant prints) is the enforced device list: `cct-enter` v17 refuses any
   `--device=` the marker does not resolve to, and the runner refuses a row/marker
   disagreement. A same-uid agent cannot forge a root-owned file. cct-enter v17 ALSO runs
   the root-owned hid-lockdown helper (`cct-devices-lockdown`, installed by
   provision-runner) LIVE for every invocation that binds a device — `--device=`, or a
   `--volume` whose source is or resolves under /dev (or is any character/block node):
   the sudoers hop makes cct-enter callable by any operator-uid process, so the live
   check cannot live only in the runner, and a device node can never ride in as a plain
   volume. A device-node volume source must BE the resolved node (a symlinked source is
   refused: the gate and the bind must be the same file). The helper is verified
   root-owned with no group/world write bit before it runs, and resolves python and
   usbguard through fixed paths (never the caller's PATH); the check FAILS a granted
   path that exists but is not a serial device (a directory marker like /dev included).

The transmit filter (default `filtered`): the runner bakes `CCT_DEVICES_TRANSMIT` into the
cell and the in-box `cct-flipper` runs only the eight calls in `flipper_rpc.METHODS` (ping,
device info, storage, screen); app starts, GPIO, GUI input and every other RPC are refused
(the transmit rule). It reads the mode from the environment of the container's first process,
never from its caller's. `transmit=full` is a loosening: human only, and ANY grant
write (an identical re-grant included) is the human's too. The filter is ADVISORY, not a
security boundary: it runs inside the cell, pyserial ships in the image and the node is rw
for the cell uid, so ANY code in the cell can talk raw RPC to the port. The hard
boundaries are on the host: hid-lockdown (the HID classes never bind) and the transmit rule
as the owner's policy. True transmit blocking needs a host-side RPC proxy (roadmap).

Replug/reboot changes the ttyACMx node, so the running container's bind is dead: run
`cct devices ls [<org>]` shows the grants. `cct devices reattach <org> --fleet F` (human), which re-verifies the grant + lockdown and
prints the cell recreate step (`sudo -u <user> podman rm -f <user>`); the next spawn
rebuilds the container with the new node. A `podman restart` is NOT enough — the recorded
source is the old node — and no device-cgroup rule can help (a rule never creates the node
in the box, and rootless podman cannot program one anyway).

In-cell tooling: the `flipper` tools row (`cct org set-isolation ... tools=flipper`) bakes
pyserial + protobuf + the official flipperzero-protobuf into the image, and
`etc/org-agent/cct-flipper` (+ `flipper_rpc.py`) ships with it. The device appears at
`/dev/cct/dev0` — a stable in-box path; the by-id name never crosses the boundary.

Real device serials/IDs live only in config (the settings row, the marker), never in code
or tests — the privacy gate enforces synthetic IDs everywhere else.
