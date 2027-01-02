r"""cct release identity: the `cct --version` surface (VER-01/05/08). No numbered feature.

version_line(): "cct <__version__> (<sha>)", e.g. "cct 1.1.0-dev (e944053)"; cli prints it for
--version / -V. <sha> is _EMBEDDED_COMMIT when non-empty (scripts/build_pyz.py writes there the
commit it packed), else `git rev-parse --short HEAD` run in the dir above cct/ (timeout 2 s, check
False), else the literal "unknown" when git raises OSError or SubprocessError (a timeout included),
exits non-zero or prints only whitespace. A zipapp built outside a checkout gets "unknown": the cwd
it passes to git is a path through the .pyz file, so subprocess raises NotADirectoryError (an
OSError). This git
call is the only I/O. Readers: ~/.cct/deploy-prod.sh (outside the repo) only DISPLAYS the
first --version line at its line 27, with no rc check and no content match, so it is not a gate;
test_cli_version_line_exact_format is the only enforcement of the format. remote.is_cct_banner wants
the first line to match ^cct [0-9]+\.[0-9]+ (RMT-06), and remote._probe's banner fallback takes the
token after "cct " as the peer version, with contract BASELINE_CONTRACT. version_json():
json.dumps(version_info(), indent=2), keys in this order: name "cct", version __version__, commit
(the <sha> above), commit_id (all 40 digits of the packed commit, "" unless built),
python platform.python_version(), contract CONTRACT. remote._probe accepts it iff
rc 0, a dict, name == "cct" and version non-empty; a missing contract reads as BASELINE_CONTRACT.
CONTRACT = BASELINE_CONTRACT = "v1"; version_handshake refuses (rc 3) a peer whose contract !=
CONTRACT. The refusal is permanent (a v2 peer means upgrade), yet errors.py row 3 defines rc 3 as
retryable and forbids it for a permanent refusal: a known conflict, DEFECTS D6 (this raise is
remote.py:302 at 951071e). is_semver(v): v matches ^\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?$ (no leading
v, no +build; $ also lets one trailing newline through). semver_tuple(v): ints of the first 3 dot
parts of v cut at its first "-" (prerelease ignored, no validation, ValueError on fewer than 3 or
non-int parts). Callers: remote._from_supported (>= (1, 1, 0) gates --from and --file for a
peer that does not advertise RELAY_SEND_FEATURE) and
deprecations._minor_ramp_ok.
"""

from __future__ import annotations

import json
import os
import platform
import re
import subprocess
import sys
from typing import Any

from . import __version__

CONTRACT = "v1"  # INTEGRATION.md contract version pinned here (VER-08 linkage)
# A peer that reports NO `contract` (old bash cct, or any binary predating VER) is BASELINE —
# missing==baseline, mirroring schema.BASELINE. It matches a baseline-contract local, so the
# cross-version shadow bridge (cct2-1.1 <-> old-cct-0.9) is never severed by VER-05 (RMT).
BASELINE_CONTRACT = "v1"
# `features` entry: `cct send` here parses the relay flags `--from` and `--file`. Peers check this,
# not the release number, so differently numbered release lines work together.
RELAY_SEND_FEATURE = "relay-send"
_SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?$")
_EMBEDDED_COMMIT = ""  # a non-empty sha here wins over git; scripts/build_pyz.py writes it
_EMBEDDED_COMMIT_ID = ""  # all 40 digits of it, "" in a checkout; the install page compares these


def is_semver(v: str) -> bool:
    """True iff v is MAJOR.MINOR.PATCH with an optional -prerelease (VER-01)."""
    return bool(_SEMVER_RE.fullmatch(v))


def semver_tuple(v: str) -> tuple[int, int, int]:
    """(major, minor, patch) from a semver string (prerelease suffix ignored)."""
    major, minor, patch = v.split("-", 1)[0].split(".")[:3]
    return (int(major), int(minor), int(patch))


def code_root() -> str:
    """The directory this code runs from (the checkout a deploy rewrites in place)."""
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def is_zipapp() -> bool:
    """True in the single-file build: the "directory" the code runs from is the `.pyz` file."""
    return os.path.isfile(code_root())


def entry_path() -> str:
    """The launcher of THIS code: `<root>/bin/cct`, or the single-file build itself."""
    root = code_root()
    return root if is_zipapp() else os.path.join(root, "bin", "cct")


def entry_argv() -> list[str]:
    """`entry_path` as an argv prefix.

    A `.pyz` runs under this interpreter: a copied file may have lost its executable bit.
    """
    return [sys.executable, entry_path()] if is_zipapp() else [entry_path()]


_STARTED: list[str] = []


def started_commit() -> str:
    """The commit this PROCESS started on: read once, never re-read (cct-28 rollout).

    A long-lived process (a pty-host face) keeps the modules it imported; a deploy that
    checks out a new commit under it changes `_commit()` but not the code it runs. This is
    the half of that comparison only the process itself can supply.
    """
    if not _STARTED:
        _STARTED.append(_commit())
    return _STARTED[0]


def _commit(repo: str = "") -> str:
    """Short commit sha: build-embedded if pinned, else git, else 'unknown' (shipped pyz)."""
    if _EMBEDDED_COMMIT:
        return _EMBEDDED_COMMIT
    from .gitsafe import clean_env

    repo = repo or code_root()
    try:
        r = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=repo,
            env=clean_env(),
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    return r.stdout.strip() if r.returncode == 0 and r.stdout.strip() else "unknown"


def version_info() -> dict[str, Any]:
    """Machine-readable release identity for `--version --json` (VER-01/08)."""
    return {
        "name": "cct",
        "version": __version__,
        "commit": _commit(),
        "commit_id": _EMBEDDED_COMMIT_ID,
        "python": platform.python_version(),
        "contract": CONTRACT,
        "features": [
            "batch-recv",
            "on-wake-send",
            "model-switch",
            "compact",
            "answer-prompts",
            "human-log",
            "set-fleet",
            RELAY_SEND_FEATURE,
            "attach-only",
        ],  # what a sender may rely on (M24f; INB relay)
    }


def version_line() -> str:
    """Human `--version` line: `cct <semver> (<sha>)`."""
    return f"cct {__version__} ({_commit()})"


def version_json(host: str = "") -> str:
    """`--version --json` payload; `host` = what this machine calls itself (`cct hosts check`)."""
    return json.dumps(version_info() | ({"host": host} if host else {}), indent=2)
