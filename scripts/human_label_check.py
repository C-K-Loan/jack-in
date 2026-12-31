#!/usr/bin/env python3
"""Run on each host BEFORE the deploy that makes `user` the human's default label.

    python3 scripts/human_label_check.py

Run it as the account whose agents it is, from the checkout that will be deployed. It only reads.
Exit 1 with one line per reason when the deploy would change who the human is here:

- an agent is called `user`: active, archived, or on another host this one knows;
- old names are still read here, and the account's own ~/.cct/config lacks CCT_HUMAN or
  CCT_LEGACY_NAMES=required;
- the same for CCT_CALL_NAME, which must be the call agent's name after its move (`cct ls`), never
  a former one: with a former name the moved agent is not used;
- CCT_CALL_NAME cannot be the call agent's name.

Without a shared DB it says that other hosts were not checked: then run it on each of them.
"""

from __future__ import annotations

import contextlib
import os
import sqlite3
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from cct import db, display, legacy, mapping, registry, secretprov  # noqa: E402
from cct.config import Config  # noqa: E402
from cct.errors import CctError  # noqa: E402


def holders(cfg: Config, name: str) -> list[str]:
    """Where an agent of that name is: active, archived, registered, or in the shared DB."""
    found = [
        where
        for where, names in (
            ("active here", mapping.all_names(cfg)),
            ("archived here", mapping.archived_names(cfg)),
            ("in a registry here", registry.all_agent_names(cfg)),
        )
        if name in names
    ]
    if db.enabled(cfg, "mappings"):
        con = db.open_local(cfg)
        if con is None:
            raise CctError("the shared DB has no copy here yet, so other hosts are unknown")
        with contextlib.closing(con):
            rows = con.execute("SELECT DISTINCT host FROM mappings WHERE name = ?", (name,))
            found += [f"on host {host}" for (host,) in rows if host != cfg.host_label]
    else:
        print("other hosts were not checked: the shared DB is off here")
    return found


def problems(cfg: Config) -> list[str]:
    """Why this host is not ready ([] = ready). What cannot be read counts as a reason."""
    out = []
    try:
        out += [
            f"an agent is called {display.DEFAULT_HUMAN!r} ({where}): rename it first"
            for where in holders(cfg, display.DEFAULT_HUMAN)
        ]
    except (CctError, OSError, sqlite3.Error) as e:
        out.append(f"cannot tell whether an agent is called {display.DEFAULT_HUMAN!r}: {e}")
    try:
        own = secretprov.own_env()
        if legacy.names("human_labels"):
            if not own.get("CCT_HUMAN"):
                out.append("~/.cct/config has no CCT_HUMAN: set it to today's label")
            if own.get("CCT_LEGACY_NAMES") != "required":
                out.append("~/.cct/config has no CCT_LEGACY_NAMES=required")
            if not own.get("CCT_CALL_NAME"):
                out.append("~/.cct/config has no CCT_CALL_NAME: set it to the call agent's name")
            if own.get("CCT_CALL_NAME") in legacy.names("call_names"):
                out.append("CCT_CALL_NAME is a former name of the call agent: set its new name")
        print(f"human: {display.human_name(cfg)}, call agent: {display.call_name(cfg)}")
    except CctError as e:
        out.append(str(e))
    return out


def main() -> int:
    """Print every reason; 0 = this host is ready."""
    found = problems(Config.from_env())
    for why in found:
        print(f"REFUSED: {why}")
    print("not ready" if found else "ready")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
