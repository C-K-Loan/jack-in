---
title: fetch plugin
description: "An optional plugin that gives a sandbox cell a download queue for legal files through a proxy you run yourself."
---

# `fetch`: download queue for a cell

Only download files you are legally allowed to. jack-in does not endorse downloading anything illegal.

An optional plugin. It needs a Linux host that runs [cells](/plugins/cells) and a download-queue
proxy that you run yourself, for example on a home server. The proxy is not part of cct.

Lets a [sandbox cell](/plugins/cells) search and download legal files (for example public-domain and openly licensed media, Linux ISOs):
it queues them through a proxy you run, without giving it general network access. It adds the proxy's allowlist entry, the token secret,
and:

```
cct sandbox-model brief              # the brief for the download agent
cct sandbox-model template <org>     # the ordered commands that set up such a cell
```

```ini
CCT_PLUGINS=fetch
```

| Setting | Meaning |
|---|---|
| `CCT_SANDBOX_FETCH_ADDR` | the proxy's `ip:port`. No default: unset means no route |
| `CCT_SANDBOX_FETCH_KEY` | the secret name of the proxy token |

Turning `fetch=on` for a cell is a human-only action. Inside the cell the tool is `cct-fetch`.
