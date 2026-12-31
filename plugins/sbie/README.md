# The sandbox plugin (`sbie`)

The Windows sandbox (Sandboxie): **boxd** (`sbie*.py`, runs on the Windows box host) and **boxproxy**
(`boxproxy.py`, the loopback tool a cell calls, on the cct host). Windows-side files are in `etc/`.

Enable it on the cct host with `CCT_PLUGINS=sbie` in `~/.cct/config`. That adds
`cct sandbox-model box-proxy`, `box-proxy-unit [show|install]` and `box-allow`; without it they
refuse and name this plugin.

boxd needs no `CCT_PLUGINS`: it runs `python -m plugins.sbie.sbiemain` from a source dir that holds
`plugins/sbie/` and needs nothing from `cct/`. Design notes: `docs/SBIE-*.md`.

## GPU hold signal (boxd)

Set `gpu_url` in boxd's `config.json` to the URL of your GPU state endpoint (JSON
`{"gpu": {"os": "windows"}, "hold": null}`). boxd then refuses to drive a box while the answer
says HOLD, says another OS, or cannot be read. `"gpu_url": ""` means no GPU hold source (the
other idle signals still apply; without the key boxd does not start); boxd says so on stderr and in its start audit line.
`python -m plugins.sbie.sbiemain --check-config --data <dir>` checks `config.json` and starts nothing
(exit 0 ok, 2 and one line otherwise).
