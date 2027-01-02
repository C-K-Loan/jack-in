"""The `fetch` plugin: a sandbox cell's download-queue helper for legal files.

See plugins/fetch/DOWNLOAD-AGENT.md.

Core keeps the ASK (`CCT_SANDBOX_FETCH`, the `fetch=` isolation field and its human gate) and
refuses a cell that asks while this plugin is not loaded. This plugin serves it: the proxy's
allowlist entry, the token secret, and `cct sandbox-model brief|template`.

The in-box files stay in `etc/org-agent/` (the image build's whole input): `cct-fetch.js` also
carries `cct-fetch report`, which every cell uses, and moving `download-agent.md` out would
change the image key.

  CCT_SANDBOX_FETCH_KEY    the secret NAME of the proxy token (default sandbox_fetch_token)
  CCT_SANDBOX_FETCH_ADDR   the proxy's ip:port (no shipped default: unset: no route, no cell start)
"""

from __future__ import annotations

import os
import sys
from typing import TYPE_CHECKING, Any

from cct import names, sandboxmodel

if TYPE_CHECKING:
    from cct.config import Config

PLUGIN = {
    "name": "fetch",
    "version": "1",
    "services": ["fetch"],
    "subcommands": ["sandbox-model brief", "sandbox-model template"],
}

DEFAULT_KEY = "sandbox_fetch_token"  # a secret NAME
DEFAULT_ADDR = ""  # no shipped address
BRIEF = os.path.join(sandboxmodel.ETC_DIR, "download-agent.md")


def _get(cfg: Config, key: str, default: str) -> str:
    return (cfg.env.get(key) or "").strip() or default


def address(cfg: Config) -> str:
    """The proxy's `ip:port` as configured; '' when unset."""
    return _get(cfg, "CCT_SANDBOX_FETCH_ADDR", DEFAULT_ADDR)


def allow(cfg: Config) -> list[str]:
    """The proxy's allowlist entry; none when its address is unset (fail closed)."""
    addr = address(cfg)
    return [addr] if addr else []


def secret(cfg: Config) -> tuple[str, str]:
    """(the cell's podman secret, the secret provider's name it is read from)."""
    return "torrent_token", _get(cfg, "CCT_SANDBOX_FETCH_KEY", DEFAULT_KEY)


def brief() -> str:
    """The download agent's brief (etc/org-agent/download-agent.md)."""
    with open(BRIEF, encoding="utf-8") as fh:
        return fh.read()


def template(cfg: Config, org: str) -> list[str]:
    """The ordered commands that make `org` a download-agent sandbox org (printed, never run).

    The box may reach only the model endpoint and the queue proxy: `sandboxmodel.allow()` is the
    whole allowlist, the proxy token is a podman secret, nothing is bound to a public address
    (the egress broker is a unix socket). Root-level steps stay in `provision-runner`'s script.
    """
    route = ", ".join(sandboxmodel.allow(cfg)) or "(none yet)"
    return [
        f'# 1. ~/.cct/config:  CCT_SANDBOX_ORGS="<existing orgs> {org}"  CCT_SANDBOX_FETCH=on',
        f"cct org add {org} --mission 'download agents (torrent queue only)'",
        f"cct org add-fleet {org} {org}-dl",
        f"cct org set-runner {org} container",
        f'mkdir -p "$HOME/Agent/{org}"  # the org folder must exist BEFORE provisioning (its ACLs)',
        *sandboxmodel.script_steps(org),
        f"cct org net {org}  # must read: allowlist {route}",
        f'cct <name> --fleet {org}-dl --engine opencode -d --brief "$(cct sandbox-model brief)"',
    ]


def _cmd_brief(_cfg: Config, _argv: list[str]) -> int:
    sys.stdout.write(brief())
    return 0


def _cmd_template(cfg: Config, argv: list[str]) -> int:
    print("\n".join(template(cfg, names.slug(argv[1]))))
    return 0


def register(api: Any) -> None:
    """Serve the fetch seams of core."""
    api.add_service("fetch", sys.modules[__name__])
    api.add_subcommand("sandbox-model", "brief", _cmd_brief)
    api.add_subcommand("sandbox-model", "template", _cmd_template)
