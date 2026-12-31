"""Channels: a structured control path to an engine, tried before the pane.

See reviews/harness-re/CHANNEL-DESIGN.md. Step 1 is the interface, the fallback rules and the state
helpers; no engine is wired and the flag defaults to `off`, so nothing here runs on a send today.
"""

from . import opencode  # noqa: F401  (registers the adapter)
from .base import (
    OPEN_TIMEOUT_S,
    Approval,
    Channel,
    ChannelError,
    Cursor,
    DeadMemory,
    Endpoint,
    NotWrittenError,
    Receipt,
    State,
    WriteUnknownError,
    attempt,
    effective_state,
    mode,
    open_channel,
    plan_send,
    publish_state,
    read_state,
    register,
    shadow_log,
    timed_state,
)

__all__ = [
    "OPEN_TIMEOUT_S",
    "Approval",
    "Channel",
    "ChannelError",
    "Cursor",
    "DeadMemory",
    "Endpoint",
    "NotWrittenError",
    "Receipt",
    "State",
    "WriteUnknownError",
    "attempt",
    "effective_state",
    "mode",
    "open_channel",
    "plan_send",
    "publish_state",
    "read_state",
    "register",
    "shadow_log",
    "timed_state",
]
