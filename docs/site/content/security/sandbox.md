---
title: "The sandbox"
description: "Run a coding agent in a sealed box - its own Linux user and container, only its project folder, and no network except the addresses you allow. Optional, for Linux."
---

A normal agent can do everything you can do on your computer. A **sandboxed agent** works in a sealed box: it sees its project's folder, and it can only reach the internet addresses you allowed.

The sandbox is **optional**. Nothing is sandboxed until you set it up.

> **Why the commands say "cell":** a *cell* is jack-in's name for one such box. One cell holds one fleet, or a whole org.

## What the box does

| | Normal agent | Sandboxed agent |
|---|---|---|
| Runs as | you | its own Linux user, in a container |
| Files | everything you can open | the folder of its project, or of the whole org if you sandbox an org |
| Network | everything | one way out, which passes only the addresses on your list |
| Other agents | can message them | has no jack-in commands |
| If the box cannot start | | the agent does not start either; it never falls back to running unprotected |

## What you need

Linux, [podman](https://podman.io), and a one-time setup as root. You sandbox a fleet or an org, not a single agent: to seal off one agent, give it a fleet of its own.

## Set one up

```sh
cct org set-isolation acme --fleet untrusted on     # say that this fleet runs in a box
cct org provision-runner acme --fleet untrusted     # prints the setup steps; read them, then run them as root
cct org isolation acme --fleet untrusted            # shows what an agent there really gets
```

Run the last command after every change.

## Open it up, carefully

| Setting | What it does |
|---|---|
| `cct org set-isolation ... allow=host:port` | lets the box reach one more address |
| `cct org set-net <org> --fleet <fleet> none` | no network at all |
| `cct org set-net <org> --fleet <fleet> allowlist` | only the addresses on the list |
| `cct org set-net <org> --fleet <fleet> full` | everything; the box then only protects your files |
| `cct org set-limits <org> --fleet <fleet> mem=8G cpu=400% pids=4000` | limits what it can use up |

**Agents can only make the box tighter.** Turning it off, adding an address or changing the project folder needs a person, see [The human gate](/model/human-gate).

## For the paranoid: how the box is closed

- The container starts with every Linux capability dropped, no network (`--network=none`) and `no-new-privileges`, and with a system-call filter (seccomp).
- The project folder is mounted `nosuid,nodev`, so nothing inside can plant a program that gains rights, or a device.
- The only way out is one socket to a small gatekeeper outside the box. It checks every connection against your list.
- A `--cwd` outside the project folder is refused, and so are links that lead out of it.
- Settings in the caller's environment cannot switch the box off. If the settings cannot be read, the agent does not start.
- Attempts to open the network further are logged, allowed or not.

## What it does not promise

- What you allow, you allow: an agent can send the project's files to any address on its list.
- A container shares the machine's Linux kernel. For code you believe is hostile, use a separate machine.

## For Windows programs

The [sbie](/plugins/sbie) plugin runs Windows programs in Sandboxie on a separate Windows machine. It needs an administrator to set it up, and it is not a proof of safety.

Every setting: [Sandbox settings](/plugins/cells). Everything else on security: [Security](/security).
