"""Name slugging, validation (RES-22/23), typo guard (RES-16..18), uuid checks."""

from __future__ import annotations

import re
import string
from typing import TYPE_CHECKING

from . import commands, legacy
from .config import VALID_ROLES
from .errors import usage

if TYPE_CHECKING:
    from collections.abc import Iterable

__all__ = [
    "NAME_MAX",
    "RESERVED",
    "RESERVED_NAMES",
    "RETIRED",
    "VALID_ROLES",
    "identity_names",
    "infer_project",
    "is_reserved",
    "is_role",
    "is_uuid",
    "levenshtein",
    "near_misses",
    "slug",
    "validate_name",
    "validate_spawn_name",
    "validate_uuid",
]

_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)

# Words that were verbs once (or are internal ones) and stay unusable as session names, so they
# refuse loudly instead of spawning. Every LIVE verb is reserved through the registry below.
RETIRED = (
    "new",
    "slave",
    "suggest",
    "tile",
    "_finalize-title",
    "_hb-status",
    "_hb-beat",
    "_hb-expire",
    "_rename-when-ready",
)
# Dispatch subcommands, never session names: reserved words never fall through to the
# resolver (RES-21, UX-02's bug class). ONE source: the command registry (every verb and alias)
# plus the retired words, so a new verb is reserved the day it is registered.
RESERVED = commands.all_names() | frozenset(RETIRED)

# RES-27 reserved session names (identity-collision class): refused for NEW spawns, adopt
# --as and rename-to only (validate_spawn_name); existing sessions with such a name are
# GRANDFATHERED (CCT_SPEC 1.3 never-lost). -grid/cctt are suffix/prefix rules, not members.
_RESERVED_CHANNELS = frozenset(["human", "updates", "user", "projects", "all"])
# SND-ATTR-FALLBACK: the low-trust sender label; a session so named could impersonate it.
# SND-SENTINEL adds the alert author for the SAME disposal and a sharper reason (architect,
# verified at 7c2b99c): `cct-sentinel` is the name the unknown-sender alarm signs its DMs with,
# and it is CLAIMED -- convention, not authentication. A session actually SPAWNED under that name
# resolves by ancestry, so its sends carry ESTABLISHED provenance under the alert author's name
# and would OUTRANK the real sentinel's own rows. Forged alerts are precisely what a reservation
# exists to prevent, and an alarm whose voice can be borrowed is worse than no alarm: it is a
# channel a reader has been trained to trust. Both literals are spelled here rather than imported
# (names is below messaging and alerts in the import order); the tests pin each against its
# constant -- test_attr_08 for unknown-agent, SEN-19 for this one.
# `human-cli` signs a human's sends where CCT_HUMAN is unset.
_RESERVED_IDENTITIES = frozenset(["unknown-agent", "cct-sentinel", "human-cli"])
RESERVED_NAMES = RESERVED | _RESERVED_CHANNELS | _RESERVED_IDENTITIES


def identity_names() -> frozenset[str]:
    """Names that are never a sender's own choice; LegacyError when the old ones are unreadable."""
    return _RESERVED_CHANNELS | _RESERVED_IDENTITIES | frozenset(legacy.names("human_labels"))


_SLUG = str.maketrans(string.ascii_uppercase + " ", string.ascii_lowercase + "-")


def slug(s: str) -> str:
    """Monolith parity: tr '[:upper:] ' '[:lower:]-', ASCII only.

    `str.lower()` turns the Kelvin sign into `k`, so a look-alike would pass validation as the
    real name; left as it is, `validate_name` refuses it.
    """
    return s.translate(_SLUG)


# RES-23 STRICT ALLOWLIST (ruling 2026-07-11): allowlist beats denylist, so zero-width,
# Cf-char and shell-metachar spoofing dies wholesale. The regex lives in EXACTLY ONE place
# (grep-proof: FLT-07c) and validate_name is the SOLE choke point.
# `\Z` AND NOT `$`, which is the whole defect (cct-rev-lastact, 2026-10-24): in Python `$`
# matches at end-of-string OR JUST BEFORE A TRAILING NEWLINE, so this one place that is supposed
# to guarantee the charset accepted exactly one illegal character in exactly one position --
# `validate_name("cct-sentinel\n")` and `validate_name("unknown-agent\n")` both passed. Measured
# consequence, which is why a one-character fix is in SND-SENTINEL's scope rather than its own
# round: `is_reserved` is exact-set membership, so the newline variant was not in the set,
# `validate_spawn_name` ACCEPTED it, and tmux then STRIPS the trailing newline when it stores the
# session name. The validator inspected the caller's spelling while tmux kept a normalisation of
# it, so the session created was EXACTLY the reserved identity. `\Z` changes nothing for any
# legitimate name (verified over 53, including every member of RESERVED_NAMES) and rejects the
# three newline spellings. 26 call sites inherit this, among them lifecycle.py's token-account
# name, whose comment states the validation IS what makes the value a safe path string.
_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]*\Z")
NAME_MAX = 64


def validate_name(name: str, *, what: str = "session name") -> str:
    """RES-23 strict allowlist. Returns the name or raises usage().

    ONE code path for every name-shaped input (spawn, rename, adopt --as,
    --project, roles, fleet-member composition) — never copy this logic.
    """
    if not name:
        raise usage(f"cct: empty {what} — give a real name (e.g. myapp-dev)")
    if ":" in name:
        raise usage(
            f"cct: {name!r} contains ':' — reserved for remote addressing "
            f"(<host>:<name>); local names must not contain ':'"
        )
    if "@" in name:
        # AT-SEP: '@' joins a session to a HOST (addresses and RMT-11 bus origins), so the
        # name itself must be @-free; the allowlist already rejected it, this names the reason.
        raise usage(
            f"cct: {name!r} contains '@' — reserved for host addressing "
            f"(<host>@<name> / <name>@<host>); local names must not contain '@'"
        )
    if len(name) > NAME_MAX:
        # BRI-03: say WHAT was measured; the normalized, possibly prefixed name rarely has
        # the length the operator typed.
        raise usage(
            f"cct: {what} too long ({len(name)} > {NAME_MAX} chars) — measured on "
            f"{name!r}, the NORMALIZED name (lowercased, spaces → hyphens)"
        )
    if not _NAME_RE.match(name) or "--" in name or name.endswith("-"):
        raise usage(
            f"cct: invalid {what} {name!r} — after slugging a name must be "
            f"lowercase [a-z0-9] plus single inner hyphens "
            f"(pattern {_NAME_RE.pattern}, no trailing/double hyphen)"
        )
    return name


def is_reserved(name: str, *, test_mode: bool = False) -> bool:
    """RES-27: a name that would be unreachable/mis-routed.

    A subcommand word, a channel label, 'all', or the -grid/cctt conventions.
    The `cctt` prefix is the X-07 TEST namespace — reserved in PROD, but the
    harness legitimately uses it, so it's allowed under test_mode.
    """
    if name in RESERVED_NAMES | identity_names() or name.endswith("-grid"):
        return True
    return name.startswith("cctt") and not test_mode


def validate_spawn_name(name: str, *, what: str = "session name", test_mode: bool = False) -> str:
    """RES-27 choke point: validate_name PLUS the reserved-name refusal.

    Used ONLY on NEW-spawn / adopt --as / rename-to paths (never on
    resolve-existing, so a grandfathered session named like a reserved word
    still resolves).
    """
    # MEMBERSHIP IS CHECKED AGAINST THE VALIDATED VALUE, NOT THE CALLER'S SPELLING (architect
    # order, respin 2). It is a no-op today because validate_name returns its input unchanged --
    # RES-23 is an allowlist, not a normaliser -- and it is written this way so the property holds
    # BY CONSTRUCTION rather than by that coincidence: the moment validation ever canonicalises
    # anything, the reservation follows it instead of being left behind. That gap is exactly what
    # the trailing-newline bypass was: `is_reserved` is exact-set membership, so a spelling the
    # validator tolerated but tmux normalised ONTO a reserved name was simply not in the set.
    # THE STANDING PRINCIPLE: a validator judges the value the system will STORE, post
    # normalisation. Validating a spelling nothing keeps is a guard on nothing.
    checked = validate_name(name, what=what)
    if is_reserved(checked, test_mode=test_mode):
        raise usage(
            f"cct: '{checked}' is a reserved name (subcommand word / channel label "
            f"/ -grid|cctt convention) — a session named that would be "
            f"unreachable or mis-routed. Pick another name."
        )
    if is_uuid(checked):
        raise usage(
            f"cct: '{checked}' has the form of a session or cct uuid — a session named that "
            f"could pass for another one. Pick another name."
        )
    return checked


def is_uuid(word: str) -> bool:
    """True if word has the 8-4-4-4-12 hex form."""
    return bool(_UUID_RE.fullmatch(word))


def validate_uuid(u: str) -> str:
    """RES-24 uuid check: return the lowercased uuid or raise usage()."""
    if not _UUID_RE.fullmatch(u or ""):
        raise usage(f"cct: '--id {u}' is not a valid uuid (want 8-4-4-4-12 hex)")
    return u.lower()


def is_role(word: str) -> bool:
    """True if word is one of the standard role words (VALID_ROLES)."""
    return word in VALID_ROLES


def levenshtein(a: str, b: str, cap: int = 3) -> int:
    """Edit distance between a and b, short-circuited once it exceeds cap."""
    if a == b:
        return 0
    if abs(len(a) - len(b)) > cap:
        return cap + 1
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[-1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def near_misses(target: str, candidates: Iterable[str], maxd: int = 2) -> list[str]:
    """Existing names within edit distance maxd of target (RES-16..18)."""
    hits = []
    for n in candidates:
        if not n or n == target:
            continue
        d = levenshtein(target, n, cap=maxd)
        if d <= maxd:
            hits.append((d, n))
    return [n for _, n in sorted(hits)]


def infer_project(cwd: str, agent_root: str, org_folders: Iterable[str] = ()) -> str:
    """Project name from $PWD (monolith infer_project).

    NAME inference only — never used to pick a spawn cwd (CWD rule, RES-12/14).

    ORG-AWARE SINCE THE ROOT LOCK (2026-11-09). `~/Agent` holds ONLY org folders now, so the
    first component under the root is the ORG for a moved project and the PROJECT for a legacy
    one. Without the discriminator this function returned the org for every moved project --
    measured: `cct/board-app` read as 'cct', `org-h/bench` as 'org-h' -- which collapses
    every project in an org onto one name on the bus, in task rows and in registry keys.

    `org_folders` is passed IN rather than looked up because this module sits UNDER the registry
    that owns it: orgs.py imports names, so names cannot import orgs. `orgs.project_of_cwd` is
    the one-line way to call this correctly, and an EMPTY set is exactly the pre-lock behaviour,
    which is what keeps a legacy depth-1 path (`cct-prod`) reading as itself.

    An ORG FOLDER ALONE is not a project: `<root>/cct` is 'global', the same answer the bare root
    gives, because the org is a container and claiming it as a project would re-create the very
    collision this fixes (item 2's fallback cwd is an org folder, so this case is reachable).
    """
    cwd = (cwd or "").rstrip("/")
    agent_root = agent_root.rstrip("/")
    if cwd == agent_root:
        return "global"
    if not cwd.startswith(agent_root + "/"):
        return "global"
    first, _, tail = cwd[len(agent_root) + 1 :].partition("/")
    if first in set(org_folders):
        return slug(tail.split("/", 1)[0]) if tail else "global"
    return slug(first)
