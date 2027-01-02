---
title: Plugins and how to enable them
description: Optional features of {{product}} ship as plugins. None load by default. See what each adds, where it loads from and how to enable it.
---

A plugin is an optional feature that you switch on with the `CCT_PLUGINS` setting in `~/.cct/config`. The default is empty, so nothing loads until you name it.

```ini
# ~/.cct/config
CCT_PLUGINS=home,kanban
```

A plugin is **trusted code with the same access as the core**. It sees every send, spawn and status change, and can add dashboard routes. Enable only code you have read. Restart the dashboard and any `cct` service after changing the list.

## The plugins

| Plugin | What it adds | On by default | Security plugin |
|---|---|---|---|
| [home](/plugins/home) | your recent messages and the replies, in the fleet report | no | no |
| [kanban](/plugins/kanban) | a task board tab in the dashboard | no | no |
| [calls](/plugins/calls) | voice calls from the dashboard to a Claude desktop app on the dashboard's host | no | yes |
| preview | a dashboard tab that shows a local dev server in desktop, tablet and phone sizes; only the ports in `CCT_PLUGIN_PREVIEW_PORTS` are relayed | no | no |
| diffreview | a "Diff" tab in the dashboard: read an agent's changes, comment on lines, send the comments back as one message | no | no |
| [cellclaude](/plugins/cellclaude) | the host side of a claude in a cell, its key kept on the host (not in use yet) | no | yes |
| [sbie](/plugins/sbie) | the sandbox plugin: a Windows sandbox (Sandboxie) and the proxy that cells call | no | yes |
| [fetch](/plugins/fetch) | a download helper for a sandbox cell: search and download legal files (for example public-domain and openly licensed media, Linux ISOs) | no | yes |
| [devices](/plugins/devices) | a USB device for one sandbox cell | no | yes |

The [sandbox](/security/sandbox) is a setting, not a plugin. Work that is not merged is listed under [Coming](/plugins/coming).

## Where a plugin loads from

Each name is looked up in two places only, in this order:

1. `<CCT_DIR>/plugins/<name>/` (by default `~/.cct/plugins/<name>/`)
2. `plugins/<name>/` of the checkout that `cct` runs from

A plugin under `<CCT_DIR>/plugins/` is refused if another user could change it: wrong owner, or group or world writable. After installing one, run `chmod go-w ~/.cct && chmod -R go-w ~/.cct/plugins`. These checks protect against other users, not against another process of your own account.

## The security plugin rule

`calls`, `cellclaude`, `fetch`, `devices` and `sbie` hold a security boundary (the name `cells` is reserved the same way). A checkout loads them from its own `plugins/` only. If `<CCT_DIR>/plugins/<name>` also exists, `cct` refuses and names both paths. The single file `cct.pyz` carries no plugin code, so a `cct.pyz` install loads them from `<CCT_DIR>/plugins/`.

## The manifest is enforced

Every plugin has a `plugin.json` that declares what it needs, and a `PLUGIN` dict in its code that declares what it registers. The loader refuses a verb, hook, doctor check, sub-command, service or setting that `PLUGIN` does not list. The dashboard skips a plugin that serves a route or panel not listed in `plugin.json`. This lets you read what a plugin does. It is not a sandbox. See [Writing a plugin](/plugins/writing).

## When something is wrong

| Situation | Result |
|---|---|
| Unknown or malformed name in `CCT_PLUGINS` | one warning, that name is skipped, the rest load |
| Bad `plugin.json`, or a missing hard requirement | that plugin is not loaded, one line says why |
| Missing soft binary or credential | one warning, the plugin loads |
| Plugin code is broken (import or register fails) | every `cct` command refuses except `--help` and `--version` |
| Plugin present but not enabled | its verbs answer that they need the plugin |
| A cell asks for a plugin that is not loaded | the cell does not start |

To get one command through while a plugin is broken, override the list for that call: `CCT_PLUGINS= cct ls`.

## Questions

### How do I see which plugins are installed?

Run `cct plugins`. It lists every plugin found, whether it is enabled, its version and a one-line description.

### How do I check what a plugin needs before enabling it?

Run `cct plugins check <name>`. It prints each requirement as PASS, MISSING or UNKNOWN with a fix. Add `--json` for scripts.

### How do I turn all plugins off?

Set `CCT_PLUGINS=` (empty) in `~/.cct/config`, then restart the dashboard. That is also the default.

## Related

- [Writing a plugin](/plugins/writing)
- [Sandbox cells](/plugins/cells)
- [Configuration](/config)
- [Dashboard](/dashboard)
