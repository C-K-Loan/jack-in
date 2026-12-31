---
title: sandbox plugin
description: "An optional plugin: a Windows sandbox (Sandboxie) on a separate Windows 11 Pro machine."
---

# `sbie`: the sandbox plugin, a Windows sandbox (Sandboxie)

**Optional.** cct works without it, and nothing loads until you name it in `CCT_PLUGINS`. It needs:

- a separate Windows 11 Pro machine (Windows Sandbox is not in the Home edition) with
  [Sandboxie-Plus](https://sandboxie-plus.com/), Python 3 and the OpenSSH server;
- a cct host that reaches that machine over ssh, with a key that may only run boxd's `rpc.cmd`;
- an administrator of the Windows machine who sets up the boxes, the firewall helper and the logon
  task by hand. Nothing in cct installs them.

`New-CellFirewallRule.ps1`, which the firewall helper calls, is not part of the repository: the administrator has to
write it, and without it no firewall rule is made and installs are refused. `docs/SBIE-NETEXC.md`
describes how it is called.

Two halves: **boxd**, which runs on a Windows host and installs and launches programs inside
Sandboxie boxes, and **boxproxy**, a loopback tool on the cct host that a cell calls.

```ini
CCT_PLUGINS=sbie
```

This enables `cct sandbox-model box-proxy`, `box-proxy-unit [show|install]` and `box-allow`.
boxd itself needs no `CCT_PLUGINS`: it runs from a source directory holding `plugins/sbie/` with
`python -m plugins.sbie.sbiemain`.

`python -m plugins.sbie.sbieetc render --out DIR` writes the scripts and task files for the Windows
machine; see `docs/SBIE-ROOTS.md`. Files directly in `C:\` are readable in every box: keep nothing
private there. boxd's audit log counts them at each start.

The isolation is **not** a proof of safety. An unknown installer is checked and first run in a
disposable VM, and a clean report means "nothing alarming", not "clean". The limits are listed in
`docs/SBIE-ISOLATION.md`; read them before relying on it.
