"""G8: the known load-sensitive tests, each with an owner and an expiry, rerun ONCE by the gate.

A listed test that fails is run a second time; if that passes it is reported FLAKE (not RED) and
the run stays green. Nothing else is retried: the pinned plugin set deliberately has no
rerunfailures (an undeclared retry plugin changes what the gate measures), so this is a ten-line
hook, not a plugin. The list cannot grow quietly: every entry names an owner, a reason and an
expiry at most MAX_DAYS ahead, and an EXPIRED entry stops being retried (the flake is RED again),
which is the push to fix the test or renew the entry on purpose. Dash browser tests are listed in
dash/tests/flaky.json and rerun by dash/tests/run_sharded.py.
"""

from __future__ import annotations

import datetime
import fnmatch
import functools
import json
from pathlib import Path
from typing import Any

FLAKY_FILE = Path(__file__).with_name("flaky.json")
DASH_FLAKY_FILE = Path(__file__).resolve().parent.parent / "dash" / "tests" / "flaky.json"
MAX_DAYS = 30


@functools.cache
def load(path: Path = FLAKY_FILE) -> list[dict[str, Any]]:
    """The entries of a flake list ([] when the file is absent)."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    return list(data)


def active(entries: list[dict[str, Any]], nodeid: str, today: datetime.date) -> bool:
    """True iff an UNEXPIRED entry's glob matches `nodeid` (parametrised ids match their base)."""
    base = nodeid.split("[", 1)[0]
    return any(
        fnmatch.fnmatchcase(base, e["test"]) and datetime.date.fromisoformat(e["expires"]) >= today
        for e in entries
    )


def problems(entries: list[dict[str, Any]], today: datetime.date) -> list[str]:
    """What is wrong with a flake list: a missing owner/why/test, a bad or too distant expiry."""
    out = []
    for e in entries:
        name = e.get("test", "?")
        for key in ("test", "owner", "why", "expires"):
            if not str(e.get(key) or "").strip():
                out.append(f"{name}: no {key}")
        try:
            exp = datetime.date.fromisoformat(str(e.get("expires")))
        except ValueError:
            out.append(f"{name}: expires is not an ISO date")
            continue
        if (exp - today).days > MAX_DAYS:
            out.append(f"{name}: expires more than {MAX_DAYS} days ahead")
    return out


def protocol(
    item: Any, nextitem: Any, entries: list[dict[str, Any]], today: datetime.date, runner: Any
) -> bool:
    """The body of `pytest_runtest_protocol` for a LISTED test: run it, once more if it failed.

    True when it handled the item (the caller returns True), False for every other test. A rerun
    that passes is announced with a PytestWarning "FLAKE ..." (xdist forwards warnings to the
    controller's summary); one that fails again is reported as the failure it is.
    """
    if not active(entries, item.nodeid, today):
        return False
    item.ihook.pytest_runtest_logstart(nodeid=item.nodeid, location=item.location)
    reports = runner(item, nextitem=nextitem, log=False)
    if any(r.failed for r in reports):
        again = runner(item, nextitem=nextitem, log=False)
        if not any(r.failed for r in again):
            import warnings

            import pytest

            warnings.warn(
                pytest.PytestWarning(f"FLAKE {item.nodeid}: failed once, passed on the rerun"),
                None,  # category: the warning object is its own
                1,
            )
        reports = again
    for report in reports:
        item.ihook.pytest_runtest_logreport(report=report)
    item.ihook.pytest_runtest_logfinish(nodeid=item.nodeid, location=item.location)
    return True
