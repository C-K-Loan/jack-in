"""Friendly machine names for what a HUMAN reads (`host-a` instead of an ssh alias or hostname).

DISPLAY ONLY. The internal host keys (`CCT_HOST` / the DB `host` column / ssh aliases such as
`box-01`) are what identify a machine in every store, route and `host:name` address, and
none of that changes. This is the one place that turns a key into the name a person says, so a
surface that shows a host to a human calls `friendly()` and a new machine is one line here.

The registry is the optional `<CCT_DIR>/machines` file of `key=name` lines (comments with `#`);
nothing is built in. A key with no entry is shown as it is: this module never invents or guesses
a name. `cct doctor` warns about a host the mapping or `<CCT_DIR>/hosts` names that has no entry.
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .config import Config

__all__ = ["DEFAULTS", "friendly", "machine_line", "referenced_hosts", "unregistered"]

DEFAULTS: dict[str, str] = {}  # empty on purpose: names come from <CCT_DIR>/machines
_CACHE: dict[str, tuple[tuple[int, int, int], dict[str, str]]] = {}  # path -> (file stamp, names)


def _registry(cfg: Config) -> dict[str, str]:
    """The names in `<CCT_DIR>/machines`, parsed again only when the file changed."""
    path = os.path.join(cfg.cct_dir, "machines")
    try:
        st = os.stat(path)
    except OSError:
        return dict(DEFAULTS)
    stamp = (st.st_mtime_ns, st.st_size, st.st_ino)
    if path not in _CACHE or _CACHE[path][0] != stamp:
        _CACHE[path] = (stamp, _parse(path))
    return _CACHE[path][1]


def _parse(path: str) -> dict[str, str]:
    reg = dict(DEFAULTS)
    try:
        with open(path, encoding="utf-8") as fh:
            for raw in fh:
                line = raw.split("#", 1)[0].strip()
                key, sep, name = line.partition("=")
                if sep and key.strip() and name.strip():
                    reg[key.strip().casefold()] = name.strip()
    except OSError:
        pass
    return reg


def friendly(cfg: Config, host: str) -> str:
    """The human name for a host key (case-insensitive), or the key itself when unregistered."""
    return _registry(cfg).get((host or "").casefold(), host)


def machine_line(cfg: Config) -> str:
    """`machine: <name>` for THIS host, the label a human view carries in its header."""
    return f"machine: {friendly(cfg, cfg.host_label)}"


def referenced_hosts(cfg: Config) -> list[str]:
    """Every host key the hosts registry or the replicated mappings name, sorted; not this host."""
    from . import remote, remotels

    keys = set(remote.list_hosts(cfg)) | {e["host"] for e in remotels.remote_agents(cfg)}
    return sorted(k for k in keys - remote.self_labels(cfg) if k)


def unregistered(cfg: Config) -> list[str]:
    """Referenced hosts with no `machines` entry (they show under their raw key).

    This host counts too, but only once another host is referenced, so a one-machine setup
    stays quiet.
    """
    ref = referenced_hosts(cfg)
    reg = _registry(cfg)
    return [h for h in ([cfg.host_label, *ref] if ref else []) if h and h.casefold() not in reg]
