---
title: How to write a plugin
description: Write a plugin with a plugin.json manifest, a PLUGIN dict and a register function, then verify it with cct plugins check.
---

A plugin is a folder `plugins/<name>/` with two files: `plugin.json`, which declares what it needs, and `__init__.py`, which declares and registers what it adds. The full interface is in `docs/PLUGINS.md`.

A plugin runs with the same access as the core. The manifest makes it readable; it does not sandbox it.

## A minimal example

`~/.cct/plugins/hello/plugin.json`:

```json
{
  "name": "hello",
  "version": "1",
  "description": "A greeting verb.",
  "requires": {
    "python": {"stdlib": true},
    "host": {"os": ["linux", "macos"]},
    "binaries": [{"name": "git", "hard": false, "what": "only to show a soft requirement"}]
  }
}
```

`~/.cct/plugins/hello/__init__.py`:

```python
from cct.commands import Command

PLUGIN = {"name": "hello", "version": "1", "verbs": ["hello"]}


def _hello(cfg, argv):
    print("hello", *argv)
    return 0


def register(api):
    api.add_command(Command("hello", "INSPECT", "[words]", "print a greeting"), _hello)
```

Then:

```
chmod go-w ~/.cct && chmod -R go-w ~/.cct/plugins
# add hello to CCT_PLUGINS in ~/.cct/config
cct plugins check hello
cct hello world        # prints: hello world
```

## Manifest fields

`name`, `version`, `description` and `requires` are required. Unknown fields are refused. `name` must equal the folder name, and `name` and `version` must equal those in `PLUGIN`. The shape is `cct/plugin.schema.json`.

| Field | Declares |
|---|---|
| `requires.python` | required: `{"stdlib": true}` or `{"venv": "CCT_..."}` |
| `requires.host` | required: `os` list (`linux`, `macos`, `windows`), optional `note` |
| `requires.binaries` | `name`, `hard` |
| `requires.credentials` | `name`, `from` (`secret-provider`, `env`, `file`, `external`), `hard`; never a value |
| `requires.config` | `key`, `default`, optional `required`, `hard` |
| `requires.units` | systemd units: `name`, `scope`, `fix`, `hard` |
| `requires.network` | `kind` (`listen`, `outbound`), `address`, `scope` |
| `requires.privileges` | `who` (`root`, `sudo`, `human`), `step` |
| `requires.depends_on`, `requires.conflicts` | other plugin names |
| `dash` | routes, page paths and panel that `dash.py` serves |
| `unverified` | things nobody can check; reported as UNKNOWN |

A missing requirement marked `"hard": true` stops the plugin from loading. So do a wrong OS, a missing dependency and an active conflict.

## What register can add

| Call | Listed in `PLUGIN` |
|---|---|
| `api.add_command` | `verbs` |
| `api.add_hook` (`spawn`, `send`, `status`, `inbox`) | `hooks` |
| `api.add_doctor_check` | `doctor` |
| `api.add_keys` (only `CCT_PLUGIN_<NAME>_*`) | `keys` |
| `api.add_subcommand`, `api.add_service` (fixed core seams only) | `subcommands`, `services` |

`PLUGIN` must be a plain literal, because it is read without running the code. A verb may not shadow an existing command. Hooks take `**kwargs` and a failing hook only warns.

A `dash.py` next to `__init__.py` can define `get_routes`, `post_routes`, `spa_paths` and `panel`. Each must also be listed under `dash` in `plugin.json`.

To get a status hook without writing a plugin, see the `CCT_HOOK_STATE` setting in [Configuration](/config).

## Questions

### How do I check my plugin's manifest?

Run `cct plugins check <name>`, or add `--json`. It exits 1 when the manifest is bad or a hard requirement is missing. It reads no secret and opens no socket. Enabled plugins are still loaded, as for any command.

### Why is my plugin refused?

Read the line `cct` prints. Common causes are a registration missing from `PLUGIN`, an unknown field in `plugin.json`, or files that are group writable.

### How do I package a plugin for another host?

From a checkout, run `python3 scripts/build_pyz.py --plugin <name>`, then extract the zip into `~/.cct/plugins/` on that host.

## Related

- [Plugins](/plugins)
- [Configuration](/config)
- [CLI reference](/reference/cli)
- [Doctor](/doctor)
