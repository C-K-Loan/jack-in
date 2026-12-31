"""One-time dash request proofs: the mint and the verify of the gate's NARROWEST exception.

THE EXCEPTION (cct-master decision, #1357): `cct answer`, `cct model` and, for the calls
plugin's first Call press, `cct calls adopt`, only when the dash serves an
AUTHENTICATED request. The dash's own login/session check IS the human proof for those; every
other verb (set-private, set-net, set-backup, register --headless, archive, ...) has NO dash
exception and never reads a token. `calls adopt` can do one thing: move a dormant agent that
holds the call master's name aside and register that one name.

HOW IT FLOWS. The dash mints IN-PROCESS, in the authenticated handler, right before spawning
the subprocess; the token rides the subprocess's STDIN (`--dash-proof` is a bare flag that
says "one token line follows on stdin" — the VALUE is never an environment variable and
never an argv word, both of which any same-uid process can read out of /proc). The gate
verifies and CONSUMES it: a token works exactly once, within a short TTL, and a replay is
just an invalid token.

SAME-UID RESIDUAL, stated plainly: this is NOT a closed door. TODAY any same-uid agent can
reach those verbs through this exception — it can mint a token itself
(this module is same-uid importable and the store is same-uid writable) and run detached,
no dash driving needed. What the design buys is narrower: every OTHER human-gated verb
(set-private, set-net, set-backup, register --headless of any other name, archive) has NO such
path — no token exists for them, the CLI lane stays closed (no environment knob reaches the verdict,
the /proc walk refuses the detached shapes), and a token does NOT lift the pane or marker
refusals. The proof is one-time and short-lived (never a reusable value). In strict mode
(#1327) the dash arm does not exist (modelswitch._bare_verdict checks humanproof.strict()
first).

NO MODE IS A BOUNDARY against a same-uid process, strict included: the gate runs inside the
caller's own process, and the keys these two verbs type can be typed with `tmux send-keys`
directly, without cct. A mint secret held in the running dash's memory would NOT close this.
The gate stops an agent that uses cct as documented and records what it judged; a real boundary
needs another uid, or a cell without the tmux/pty sockets (docs/ISOLATION.md, "What the gate
can and cannot stop").
"""

from __future__ import annotations

import hmac
import os
import secrets
import time
from typing import TYPE_CHECKING

from .jsonio import locked, read_json, write_json_atomic

if TYPE_CHECKING:
    from .config import Config

__all__ = ["TTL_S", "mint", "store_path", "verify_and_consume"]

TTL_S = (
    60.0  # the dash spawns the subprocess within seconds of minting; a request never waits a minute
)


def store_path(cfg: Config) -> str:
    """The one-time token store, under the cct dir (0600; same-uid readable — see the residual)."""
    return os.path.join(cfg.cct_dir, "dash-proofs.json")


def _live(cfg: Config, now: float) -> dict[str, float]:
    """The unexpired tokens. Callers hold the store's lock across this read and their write."""
    rows = read_json(store_path(cfg), {})
    if not isinstance(rows, dict):
        return {}
    return {t: exp for t, exp in rows.items() if isinstance(exp, (int, float)) and exp > now}


def _save(cfg: Config, rows: dict[str, float]) -> None:
    write_json_atomic(store_path(cfg), rows)
    os.chmod(store_path(cfg), 0o600)


def mint(cfg: Config, ttl_s: float = TTL_S) -> str:
    """One fresh one-time token, or '' when the store cannot be written.

    The caller treats '' as 'cannot mint' and the verb runs without the exception — fail closed.
    Read, change and write happen under one lock: two dash requests at once each keep their token.
    """
    now = time.time()
    token = secrets.token_urlsafe(32)
    try:
        with locked(store_path(cfg)):
            _save(cfg, {**_live(cfg, now), token: now + max(0.0, ttl_s)})
    except OSError:
        return ""
    return token


def verify_and_consume(cfg: Config, token: str) -> bool:
    """True exactly once per token.

    The token is REMOVED on success (a replay is invalid); an expired, unknown or unreadable
    store is False — never a pass.
    """
    if not token:
        return False
    try:
        with locked(store_path(cfg)):
            rows = _live(cfg, time.time())
            hit = next((t for t in rows if hmac.compare_digest(t.encode(), token.encode())), "")
            if not hit:
                return False
            del rows[hit]
            _save(cfg, rows)
    except OSError:
        return False  # the consume failed: refuse rather than leave a replayable token
    return True
