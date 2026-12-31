"""Side-by-side recovery conflict reports; no writes or implicit adoption."""

from __future__ import annotations

import json
from typing import Any


def same(left: Any, right: Any) -> bool:
    """JSON equality keeps booleans distinct from integers and ignores object key order."""
    return json.dumps(left, sort_keys=True) == json.dumps(right, sort_keys=True)


def report(
    label: str,
    mirror: dict[str, Any],
    current: dict[str, Any],
    out: Any,
    *,
    verdict: str = "REFUSED",
) -> None:
    """Show every differing field, distinguishing absent values from explicit nulls."""
    print(f"  {verdict} {label}", file=out)
    for key in sorted(mirror.keys() | current.keys()):
        if key in mirror and key in current and same(mirror[key], current[key]):
            continue
        left = json.dumps(mirror[key], sort_keys=True) if key in mirror else "<absent>"
        right = json.dumps(current[key], sort_keys=True) if key in current else "<absent>"
        print(f"    {key}: mirror={left} | DB={right}", file=out)
