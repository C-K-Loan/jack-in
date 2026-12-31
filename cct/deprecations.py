"""VER-06 — CLI deprecation policy + registry.

Renaming or removing a flag/subcommand requires >= 1 MINOR release where the OLD spelling still
WORKS and WARNS, and the warning names BOTH the replacement and the removal version. DEPRECATIONS
below is the single source of truth; the policy is enforced by test/test_cov_dep.py (every entry
must resolve to a replacement + warn + name its removal version, and remove_in must be at least one
MINOR past `since`). First real entry: `dm` -> `send-human` (SHV-2, 2026-07-28).
"""

from __future__ import annotations

from typing import NamedTuple


class Deprecation(NamedTuple):
    """One deprecated spelling: what it becomes, when it was deprecated, when it is removed."""

    replacement: str  # the canonical spelling to use instead
    since: str  # semver the deprecation began
    remove_in: str  # semver it will be removed (must be >= 1 MINOR past `since`)
    kind: str = "subcommand"  # "subcommand" | "flag"


# old spelling -> Deprecation. Adding an entry here is what makes the old
# spelling keep working + start warning; the policy test guards the ramp.
DEPRECATIONS: dict[str, Deprecation] = {
    # SHV-2 (#44 human-send canon, 2026-07-28): send-human is THE human verb;
    # `cct dm` rides the VER-06 ramp and dispatches identically meanwhile.
    "dm": Deprecation("send-human", "1.1.0", "1.3.0"),
}


def resolve(spelling: str) -> tuple[str, str | None]:
    """Map an input spelling to (canonical, warning).

    A deprecated spelling returns its replacement + a warning naming BOTH the replacement and the
    removal version (VER-06 contract), or "a later release" where `since` is not on this release
    line. A current/unknown spelling passes through unchanged with no warning — deprecation NEVER
    rejects, it warns and keeps working for its ramp.
    """
    dep = DEPRECATIONS.get(spelling)
    if dep is None:
        return (spelling, None)
    since, remove_in = f" since {dep.since}", dep.remove_in
    if not _on_release_line(dep.since):
        since, remove_in = "", "a later release"
    warning = (
        f"cct: '{spelling}' is deprecated{since} — use '{dep.replacement}' instead; "
        f"it will be removed in {remove_in}."
    )
    return (dep.replacement, warning)


def _on_release_line(since: str) -> bool:
    """True iff the running cct is at or past `since`.

    The public releases count from 0.0.1: there, a 1.x number names no release a user can find.
    """
    from . import __version__
    from .version import semver_tuple

    return semver_tuple(__version__) >= semver_tuple(since)


def expired(version: str) -> list[str]:
    """The spellings whose removal version `version` has reached (a -dev build counts).

    The policy test asks it for the running version, so the release that promised the removal
    does not build until the entry moves to `cli.REMOVED`.
    """
    from .version import semver_tuple

    now = semver_tuple(version)[:3]
    return [s for s, d in DEPRECATIONS.items() if semver_tuple(d.remove_in)[:3] <= now]


def _minor_ramp_ok(since: str, remove_in: str) -> bool:
    """True iff remove_in is at least one MINOR release past since (a major bump also qualifies).

    A patch-only bump (1.1.0 -> 1.1.5) is NOT enough ramp — the (major, minor) must advance.
    """
    from .version import semver_tuple

    return semver_tuple(remove_in)[:2] > semver_tuple(since)[:2]
