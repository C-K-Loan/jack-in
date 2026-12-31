"""The `cellclaude` plugin: a claude in an isolation cell, with its key on the host.

  cct sandbox-model claude-unit  <org> <fleet>   print the cell's two user units (writes nothing)
  cct sandbox-model claude-key   <org> <fleet>   run by the first unit: the key, into memory
  cct sandbox-model claude-proxy <org> <fleet>   run by the second unit: the proxy

Design: reviews/DESIGN-claude-in-cell-2026-12-26.md. See proxy.py, vet.py, money.py, unit.py.
Slice 1: no cell has the `claude=proxy` setting yet, so the proxy refuses every call.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from cct import names, orgs
from cct.errors import usage

if TYPE_CHECKING:
    from cct.config import Config

PLUGIN = {
    "name": "cellclaude",
    "version": "1",
    "keys": [
        (
            "CCT_PLUGIN_CELLCLAUDE_HIDE",
            "profile",
            "colon list of folders the claude proxy of a cell must not read, next to the usual"
            " logins: name the secret provider's own store here",
        )
    ],
    "subcommands": [
        "sandbox-model claude-proxy",
        "sandbox-model claude-key",
        "sandbox-model claude-unit",
    ],
}


def _cmd(cfg: Config, argv: list[str]) -> int:
    from . import proxy, unit  # lazy: http.server stays out of every cct invocation

    verb, raw, fleet = argv[0], argv[1], names.slug(argv[2])
    org = orgs.resolve_org(cfg, raw)
    if org is None:
        raise usage(f"cct sandbox-model {verb}: no such org {raw!r} (cct org ls)")
    run = {"claude-proxy": proxy.serve, "claude-key": unit.store_key, "claude-unit": unit.show}
    return run[verb](cfg, org, fleet)


def register(api: Any) -> None:
    """Serve the three verbs."""
    api.add_keys(PLUGIN["keys"])
    for verb in ("claude-proxy", "claude-key", "claude-unit"):
        api.add_subcommand("sandbox-model", verb, _cmd)


__all__ = ["PLUGIN", "register"]
