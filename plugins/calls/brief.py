"""What a voice clone is told at a call's start, read by `cct` (`cct calls tool --as <clone>`).

Here, and not in the dash, because cct says what is private: a row is served only when it carries
the master's present session id and the fleet it was written in is not private. The dash's own
words (the rules, the code, who the clone is) are not made here (toolsock.py).
"""

from __future__ import annotations

import os
import time
from typing import TYPE_CHECKING, Any

from cct import privacy

from . import clonefile, memory, style, summary
from .feed import mask

if TYPE_CHECKING:
    from cct.config import Config

PAGE_CHARS = 6000  # of updates, a page
STARTERS_SHOWN = 10


def _shown(row: dict[str, Any], master: str) -> dict[str, str]:
    """One summary row, with its date and who wrote it."""
    by = "the master" if row["by"] == master else f"not the master ({row['by']})"
    when = time.strftime("%Y-%m-%d %H:%M", time.localtime(row["ts"]))
    return {"written": when, "by": by, "text": row["text"]}


def _pages(updates: list[dict[str, str]]) -> list[list[dict[str, str]]]:
    """The updates, newest first, cut into pages; a page holds one update at least."""
    pages: list[list[dict[str, str]]] = [[]]
    size = 0
    for row in updates:
        if pages[-1] and size + len(row["text"]) > PAGE_CHARS:
            pages.append([])
            size = 0
        pages[-1].append(row)
        size += len(row["text"])
    return pages


def remembered(cfg: Config, master: str, ident: str, call: str) -> dict[str, Any]:
    """The clone's own memory: its notes, promises and the lines of a call without a note."""

    def rows(path: str, limit: int) -> list[dict[str, Any]]:
        return [
            r
            for r in clonefile.rows(path, limit)
            if r.get("master") == ident
            and isinstance(r.get("fleet"), str)
            and not privacy.is_private_fleet(cfg, r["fleet"])
        ]

    folder = os.path.dirname(summary.path(cfg, master))
    styler = style.Style(cfg.cct_dir, mask)
    return memory.Memory(
        call,
        lambda: os.path.join(folder, "notes.jsonl"),
        lambda: os.path.join(cfg.cct_dir, "call-profile.md"),
        lambda: os.path.join(folder, "lines.jsonl"),
        mask,
        lambda: styler.run("call_style", {}),
        rows=rows,
    ).bundle()


def data(cfg: Config, master: str, ident: str, call: str, page: int) -> dict[str, Any]:
    """Page `page` of the brief's data. The first holds everything but the older updates."""
    found = summary.current(summary.rows(cfg, master, ident))
    by_kind = {
        kind: [_shown(r, master) for r in found if r["kind"] == kind] for kind in summary.CAPS
    }
    pages = _pages(by_kind["update"])
    if page > len(pages):
        return {"updates": [], "older_updates": 0}
    older = sum(len(p) for p in pages[page:])
    out: dict[str, Any] = {"updates": pages[page - 1], "older_updates": older}
    if older:
        out["how_to_read_older"] = f"call_brief with page {page + 1}"
    if page > 1:
        return out
    starters = by_kind["starter"]
    return {
        "summary": by_kind["full"][0] if by_kind["full"] else "none written yet",
        **out,
        "starters": starters[-STARTERS_SHOWN:],
        "older_starters": max(0, len(starters) - STARTERS_SHOWN),
        "memory": remembered(cfg, master, ident, call),
    }
