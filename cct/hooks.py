"""In-process hooks: the live extension point plugins subscribe to (PLG-01).

Four events, emitted at the exact choke points a plugin may observe (see
docs/PLUGINS.md for the contract):

* ``spawn``  — a session launch completed (cct/lifecycle.py ``_launch_prepared``)
* ``send``   — a send outcome settled, delivered or not (cct/messaging.py)
* ``status`` — an agent's status record was written (cct/status.py ``_write``)
* ``inbox``  — a message was parked for a dormant target (cct/inbox.py ``park``)

The DB bus row (``cct/bus.py``) stays the durable audit trail; hooks are the live,
in-process seam. ``emit`` is synchronous and best-effort by the same never-fatal
rule as the bus: a subscriber that raises gets ONE stderr warning and the core
path that emitted continues untouched. With no subscriber — the default, since
plugins load only when CCT_PLUGINS names them — ``emit`` is a no-op.
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from typing import Any

__all__ = ["EVENTS", "emit", "subscribe"]

# The events core emits (slice 1). api.add_hook refuses anything else: a hook on a
# misspelled event would subscribe to silence, the exact drift this guard prevents.
EVENTS = ("spawn", "send", "status", "inbox")

Subscriber = Callable[..., None]

# event -> subscribers, in subscription order. Module state, not a class: the
# registry is process-wide and the loader is the only writer.
_subscribers: dict[str, list[Subscriber]] = {}


def subscribe(event: str, fn: Subscriber) -> None:
    """Register ``fn`` for ``event``; it is called as ``fn(**ctx)`` on every emit."""
    _subscribers.setdefault(event, []).append(fn)


def subscribers(event: str) -> tuple[Subscriber, ...]:
    """What is registered for ``event``, for a caller that must not subscribe twice."""
    return tuple(_subscribers.get(event, ()))


def _call(fn: Subscriber, event: str, ctx: dict[str, Any]) -> None:
    """Run one subscriber, isolated: its failure is warned about, never raised.

    ``BaseException``, not ``Exception``: a plugin calling ``sys.exit()`` (SystemExit)
    inside a hook is a realistic accident and must not exit cct mid-core — the emit
    sites sit between an outbox close and its bus row. KeyboardInterrupt alone is
    re-raised: a Ctrl-C is the operator's, not the plugin's.
    """
    try:
        fn(**ctx)
    except KeyboardInterrupt:
        raise
    except BaseException as e:  # noqa: BLE001 — the whole point: never fatal (the bus.py rule)
        print(
            f"cct: WARNING — hook subscriber {getattr(fn, '__name__', fn)!r} "
            f"failed on '{event}' ({e}); ignored, the operation stands",
            file=sys.stderr,
        )


def emit(event: str, **ctx: Any) -> None:
    """Notify every ``event`` subscriber synchronously; never raise.

    Each subscriber gets the emit's context as KEYWORD arguments and should take
    ``**_ctx`` for the keys it does not use (the set is additive, like the bus).
    A raising subscriber is swallowed with one stderr warning naming it and the
    event — a plugin must never break the core call site that emitted.
    """
    for fn in _subscribers.get(event, ()):
        _call(fn, event, ctx)
