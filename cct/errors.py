"""Exit codes and the CctError refusal type. Carries feature 13 (verified send).

Exposes EXIT_* codes, CctError(message, exit_code=EXIT_USAGE) with .exit_code,
and the builders usage() (rc 1) and failed() (rc 3). No I/O.

Codes 0-4 are frozen (TEST_SPEC UX-04); 5/6 are ADDITIVE, pinned by
test_ux_send_rc_docs_match_the_frozen_contract (#50). Scripts depend on them:
  0 OK           turn started, or the command succeeded
  1 USAGE        usage error, permanent: never retry
  2 BLOCKED      refused before acting (dialog, cap, name guard): nothing typed, do not retry
  3 FAILED       failed, retryable - a PERMANENT refusal must not use this code (AT-06)
  4 NEEDS_LOGIN  target needs login
  5 UNCONFIRMED  Enter pressed; queued or unprovable: DO NOT RETRY, a re-send duplicates
  6 CONTESTED    a human contested the input line
  7 TAMPER       `cct verify chain` found a broken chain / seq gap / hard truncation (#59):
                 NOT a send code and NOT retryable — the ledger, not the delivery, is wrong
  8 HELD         the target's harness HOLDS unattested cross-session inbound (#129): the
                 socket line reached the harness, NOT Claude, and a re-send is held the same
                 way — the receiver's human reviews it; neither a delivery nor a duplicate
  9 QUEUED       cross-host send could not reach the host (ssh link down): durably QUEUED on
                 the SENDER (`cct outbox`), delivered later in order, exactly once (cct-15).
                 Not delivered yet, NOT a failure: do not retry (a re-send queues a second copy)
  11 PROFILE     (any verb) the host profile exists but cannot be read: refused before acting,
                 because its settings (state dirs, protections) are unknown. 10 is privacy's
  12 IN PROGRESS  `--dedup-key`: the first send with this key is still running. Nothing was
                 typed by this call; ask again later with the SAME key to get its verdict
"""

from __future__ import annotations

EXIT_OK = 0
EXIT_USAGE = 1
EXIT_BLOCKED = 2
EXIT_FAILED = 3
EXIT_NEEDS_LOGIN = 4
EXIT_UNCONFIRMED = 5
EXIT_CONTESTED = 6
EXIT_TAMPER = 7
EXIT_HELD = 8
EXIT_QUEUED = 9
EXIT_PROFILE = 11
EXIT_IN_PROGRESS = 12  # --dedup-key: the first send with this key has no verdict yet; ask again

__all__ = [
    "EXIT_BLOCKED",
    "EXIT_CONTESTED",
    "EXIT_FAILED",
    "EXIT_HELD",
    "EXIT_IN_PROGRESS",
    "EXIT_NEEDS_LOGIN",
    "EXIT_OK",
    "EXIT_PROFILE",
    "EXIT_QUEUED",
    "EXIT_TAMPER",
    "EXIT_UNCONFIRMED",
    "EXIT_USAGE",
    "CctError",
    "failed",
    "usage",
]


class CctError(Exception):
    """Refusal with an actionable message (house style: name the fix)."""

    def __init__(self, message: str, exit_code: int = EXIT_USAGE) -> None:
        """Record the message and the exit code scripts will observe."""
        super().__init__(message)
        self.exit_code = exit_code


class AlreadyUpError(CctError):
    """`create_session` found the name live under its spawn lock: a rival spawn or wake won.

    Nothing was written or started. Batch callers (restore, recover, fleet up) read it as
    "already up" for that name and go on with the next one.
    """


class NoMappingError(CctError):
    """A field write named an agent with no mapping (never saved, or renamed or removed since).

    Nothing was written: a write under a stale name would create a ghost identity there. Callers
    that work through a list, or only record an optimisation, skip that name and go on.
    """


def usage(message: str) -> CctError:
    """Build a usage-error refusal (EXIT_USAGE)."""
    return CctError(message, EXIT_USAGE)


def failed(message: str) -> CctError:
    """Build a runtime-failure refusal (EXIT_FAILED)."""
    return CctError(message, EXIT_FAILED)
