---
title: "Plugin hub"
description: "The jack-in plugins, sorted by what you want to do. Find the ones for running your agents and the ones for security and sandboxes, and switch on only what you need."
---

Plugins are extras you switch on by name. Starting agents, sending messages and the rest of the engine are the [core](/core): always there, not in this list.

Each plugin has one main category and can carry extra tags.

| Category | What it is for | Plugins |
|---|---|---|
| [Swarm ops](#swarm-ops) | Run, watch and steer your agents | 5 |
| [Security](#security) | Secrets, logins, proxies, sandboxes and containers | 3 |

<a id="swarm-ops"></a>

## Swarm ops

Run, watch and steer your agents.

| Plugin | What it does | Also in |
|---|---|---|
| [calls](/plugins/calls) | The audio bridge between the dashboard and a call host. |  |
| diffreview | Read an agent's changes in the dashboard, comment on lines, and send all comments back as one message. |  |
| [home](/plugins/home) | Your latest messages and the replies, in the fleet report. |  |
| [kanban](/plugins/kanban) | A task board in the dashboard. |  |
| preview | Shows a local dev server in the dashboard in desktop, tablet and phone sizes. |  |

<a id="security"></a>

## Security

Secrets, logins, proxies, sandboxes and containers.

| Plugin | What it does | Also in |
|---|---|---|
| [cellclaude](/plugins/cellclaude) | Runs a Claude inside a sealed box: a proxy on your machine keeps the API key, checks every request and holds a daily budget. Not in use yet. | Home lab |
| [fetch](/plugins/fetch) | Lets a sandboxed agent ask for downloads through a queue. |  |
| [sbie](/plugins/sbie) | Runs programs in Sandboxie on a Windows machine for a sandboxed agent. | Home lab |

## Where you use them

Plugins that have a screen show it in the [dashboard](/dashboard), which you open in your browser: **kanban**, **diffreview** and **preview** each add a tab, and **home** adds to the fleet report. The others work in the background. [Hyperspace](/hyperspace) is optional; no plugin needs it.

## Switch one on

```ini
# ~/.cct/config
CCT_PLUGINS=kanban,diffreview
```

Restart the dashboard afterwards. `cct plugins` lists what is installed and what is on; `cct plugins check <name>` says what a plugin needs. A plugin has the same access as jack-in itself, so switch on only code you trust. More in [Plugins](/plugins).
