---
title: devices plugin
description: "An optional plugin that gives one sandbox cell access to a USB device, guarded by USBGuard."
---

# `devices`: USB devices for a cell

An optional plugin. It needs a Linux host that runs [cells](/plugins/cells), USBGuard, `sudo` for
the person who grants, and the USB serial device itself.

Gives **one** [cell](/plugins/cells) exclusive use of a USB serial device; the first supported is
the Flipper Zero.

```ini
CCT_PLUGINS=devices
```

```
cct devices grant <org> --fleet F devices=<by-id,...> [transmit=filtered|full]   # human only
cct devices ls
cct devices clear ...        # tightening, agents may do it
cct devices reattach <org> --fleet F    # after a replug, human only
cct doctor hid-lockdown
```

Three gates stand in front of the hardware: the grant is the human's, a USBGuard check
(`hid-lockdown`, re-run at every spawn) makes sure the device cannot act as a keyboard, a disk or a network card, and a
root-owned marker file lists what the cell may bind.

The **transmit filter is advisory, not a security boundary**: code inside the cell can talk to the
serial port directly. The hard boundaries are on the host.
