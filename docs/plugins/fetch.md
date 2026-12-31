# Plugin `fetch`: download queue for a cell

Only download files you are legally allowed to. jack-in does not endorse downloading anything illegal.

Optional. Off until `CCT_PLUGINS` lists `fetch`. Linux only. It needs a host that runs cells and a
download-queue proxy that you run yourself (the proxy is not part of cct).

## What it does

Lets a sandbox cell search and download legal files (for example public-domain and openly licensed media, Linux ISOs): it queues them through that proxy
without general network access.
The plugin adds the proxy's one allowlist entry to the cell's egress, supplies the token secret, and
prints the agent's brief and the ordered setup commands:

```
cct sandbox-model brief              # the brief for the download agent
cct sandbox-model template <org>     # the ordered commands that set up such a cell
```

Inside the cell the tool is `cct-fetch` (`add`, `status`, `details`, `control`, `search`, `read`); its
operator guide is `plugins/fetch/DOWNLOAD-AGENT.md`. Turning `fetch=on` for a cell is a human-only action.

Without the plugin, a cell that asks for `fetch=on` refuses to launch and names the plugin. With the
plugin but no `CCT_SANDBOX_FETCH_ADDR`, the cell gets no route and does not start; the template says so.

## Settings

| Key | Default | Meaning |
|---|---|---|
| `CCT_SANDBOX_FETCH_ADDR` | none (required) | the proxy's `ip:port`; unset: no route, and the cell does not start |
| `CCT_SANDBOX_FETCH_KEY` | `sandbox_fetch_token` | NAME of the secret that holds the proxy token |

The address is also stored as the cell's podman secret `fetch_addr`: by the provisioning script you run, or, while the address is not on the cell's allowlist, by you running the line it prints as a comment.

## What it may touch

- Network: only the one proxy address above, from inside the cell, through the cell's egress broker.
- Secrets: the token is a podman secret of the cell's user, put in the container's environment; it is
  never printed or written. The host side only checks that the secret name exists.
- Files: none of its own; the downloaded items land on the proxy's host, not in the cell.
- Processes: none.
