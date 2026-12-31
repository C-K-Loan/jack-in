"""Which agent engine is calling cct, read from the environment (CALLER-ENV).

A SECOND SIGNAL, NEVER AN IDENTITY. Every variable here is set by the engine for the commands it
runs, and any same-user process can set them too, so nothing in this module can establish who a
sender is: ``provenance`` still decides that from the process tree. What the environment CAN say
is "this caller is an agent runtime, and of this kind", which is enough to
  * keep an agent-launched helper from being labelled as the human (``agent_runtime_env``),
  * say WHICH engine an unattributable send came from (``provenance.unknown_why``), and
  * count unknown-sender rows per engine (``alerts``: the ``caller`` field), so the codex-worker
    shape (a shared daemon freezing its first caller's origin) is visible as a number.

The variable names are the ones the engines export for their tool calls; facts, not code.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping

# (engine, exact variable names). First engine whose variable is set wins; order = most specific
# first, so a codex run that also exports a generic AI_AGENT reads as codex.
_ENGINES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("claude", ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT")),
    ("codex", ("CODEX_THREAD_ID", "CODEX_MANAGED_BY_NPM", "CODEX_MANAGED_PACKAGE_ROOT")),
    ("gemini", ("GEMINI_CLI",)),
    ("cursor", ("CURSOR_AGENT",)),
    ("opencode", ("OPENCODE",)),
    ("agent", ("AI_AGENT",)),
)

# every exact name above, for the marker check
EXACT_MARKERS: tuple[str, ...] = tuple(k for _e, ks in _ENGINES for k in ks)


def caller_engine(env: Mapping[str, str]) -> str:
    """The engine kind the environment names ('claude', 'codex', ...), or '' when none."""
    for engine, keys in _ENGINES:
        if any(env.get(k) for k in keys):
            return engine
    return ""
