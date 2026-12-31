"""The model segment of the tmux footer: `@model` on the session, e.g. `opus-5.5`.

Pure string work from what the agent was launched with (the mapping's engine + model): no network,
no transcript read, nothing that could slow the status bar, which only expands `#{@model}`.
"""

from __future__ import annotations

import re

__all__ = ["short"]

_DATE = re.compile(r"-\d{8}$")
# one or two digits each (`gpt-4-1106` is a date, not a version); a `[1m]` suffix stays behind it
_VERSION = re.compile(r"-(\d{1,2})-(\d{1,2})(\[\w+\])?$")


def short(engine: str, model: str) -> str:
    """`claude-opus-5-5` -> `opus-5.5`, `mistral/mistral-large-latest` -> `mistral-large`.

    An unknown (empty) model shows the engine name instead.
    """
    m = (model or "").strip().rsplit("/", 1)[-1]
    m = _DATE.sub("", m.removeprefix("claude-").removesuffix("-latest"))
    m = _VERSION.sub(r"-\1.\2\3", m)
    return m or engine
