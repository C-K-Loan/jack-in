#!/usr/bin/env python3
"""Write "raised -> sent" and "raised -> answered" per fleet and day, into a file.

    python3 scripts/asktimes_report.py --out reviews/HUMAN-COMM-METRICS.md

Read only on the data (`<cct_dir>/asktimes.jsonl`, cct/asktimes.py). Only the marked section of
`--out` is rewritten. A private ask is not in the log; one whose fleet turned private since is left
out here, and while the privacy list is `undecided` no fleet line is written at all.
"""

from __future__ import annotations

import argparse
import math
import os
import statistics
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from cct import asktimes, privacy
from cct.config import Config

BEGIN = "<!-- asktimes:begin (written by scripts/asktimes_report.py) -->"
END = "<!-- asktimes:end -->"


def _minutes(values: list[int]) -> str:
    """Median and p90 in minutes, then the count; p90 is the nearest rank."""
    if not values:
        return "-"
    values = sorted(values)
    p90 = values[math.ceil(0.9 * len(values)) - 1]
    return f"{statistics.median(values) / 60:.1f} / {p90 / 60:.1f} ({len(values)})"


def table(cfg: Config) -> list[str]:
    """One line per UTC day of the raise and fleet, oldest first."""
    if privacy.undecided(cfg):
        return ["The privacy list cannot be read: no fleet lines."]
    groups: dict[tuple[str, str], list[dict]] = {}
    for rounds in asktimes.fold(cfg).values():
        for r in rounds:
            if not asktimes.private(cfg, (r["from"],), r["fleet"]):
                day = time.strftime("%Y-%m-%d", time.gmtime(r["raised"]))
                groups.setdefault((day, r["fleet"] or "(no fleet)"), []).append(r)
    if not groups:
        return ["No asks logged yet."]
    out = [
        "| day (UTC) | fleet | raised | raised -> sent | raised -> answered |",
        "|---|---|---|---|---|",
    ]
    for (day, fleet), rows in sorted(groups.items()):
        sent = [r["sent"] - r["raised"] for r in rows if r["sent"] is not None]
        answered = [r["answered"] - r["raised"] for r in rows if r["by"] == "human"]
        cell = fleet.replace("|", "/").replace("\n", " ")
        out.append(f"| {day} | {cell} | {len(rows)} | {_minutes(sent)} | {_minutes(answered)} |")
    return out


def section(cfg: Config) -> str:
    """The whole marked section, without a final newline."""
    return "\n".join(
        [
            BEGIN,
            "## Ask times (measured)",
            "Minutes, median / p90 (count). sent = served to a dash page poll,",
            "not seen (the header check is a filter, not proof). answered = USER",
            "answered or closed it. Asks: inbox q, review, hard and needs_human rows,",
            "this host only, raised since the log exists. No private fleets.",
            "An ask USER answered elsewhere and its manager then removed counts as withdrawn,",
            "so 'answered' is a lower bound.",
            "",
            *table(cfg),
            END,
        ]
    )


def write(path: str, new: str) -> None:
    """Replace the marked section, or add it at the end; the rest of the file stays."""
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except FileNotFoundError:
        text = ""
    head, mark, rest = text.partition(BEGIN)
    if mark:
        _, end, tail = rest.partition(END)
        if not end:
            raise SystemExit(f"{path}: the section has no end mark; nothing written")
        text = head + new + tail
    else:
        text = text + ("\n" if text else "") + new + "\n"
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


def main(argv: list[str] | None = None) -> int:
    """Rewrite the section of `--out`."""
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    ap.add_argument("--out", required=True, help="the metrics file")
    args = ap.parse_args(argv)
    write(args.out, section(Config.from_env(dict(os.environ))))
    return 0


if __name__ == "__main__":
    sys.exit(main())
