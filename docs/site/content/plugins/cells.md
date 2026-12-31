---
title: Sandbox cells
description: "Sandbox cells: an isolated Linux user and container with no network of its own and one allowlisted way out."
---

# Cells

An isolated agent runs inside a **cell**: its own Linux user and container, no network of its own,
and one way out, an egress broker that passes only what the cell's allowlist names. Cells are part
of the core today; parts have moved into the [fetch](/plugins/fetch)
plugins. They need Linux, podman and a one-time root provisioning step.

```
cct org set-isolation <org> [--fleet F] [on|off|clear] [model=<mode>] [fetch=on|off] [allow=host:port,...] ...
cct org isolation [<org>] [--fleet F]                  # what a launch there gets, and why
cct org provision-runner <org> [--fleet F]             # prints the root steps
```

Settings live on two levels, org and fleet. The fleet's wins, field by field. One agent alone cannot
be isolated: give it its own fleet.

**Agents may only tighten.** Turning a cell off, adding an allowed host, enabling `fetch` or
changing the project folder is [human-only](/model/human-gate). An isolated cell always runs in
the container: if it cannot, it does not start.

Full reference: `docs/ISOLATION.md`.
