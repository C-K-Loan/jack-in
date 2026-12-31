"""The names the dash shares with cct: the human's label, its old spellings, and the call agent.

cct reads them from the account's own config and from its packed file of old names (cct/legacy.py). The dash asks cct instead of reading them a second time, so both follow one rule. Read once,
when the dash starts. A broken file of old names stops the start: who counts as the human is never guessed.
"""

import json
import os
import sys
import types

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # the repo root: dash/ sits beside cct/
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)
from cct import display, legacy  # noqa: E402
from cct.errors import CctError  # noqa: E402

from .config import MAP_DIR  # noqa: E402

OLD_LABELS = legacy.names("human_labels")
# the human's `role` in /api/v1. The phone apps read a fixed list of words, so a server that still has old names keeps sending the word those apps know.
HUMAN_ROLE = next(iter(OLD_LABELS), "human")


def old_call_agents(name):
    """The call agent's former names, as JSON for the page's script; none when `name` is "": then a press moves nothing."""
    return json.dumps(legacy.names("call_names") if name else []).replace("<", "\\u003c")


def human_name():
    """The label cct signs the human's sends with (CCT_HUMAN of the account's own config)."""
    return display.human_name(types.SimpleNamespace(map_dir=MAP_DIR))


def call_agent():
    """The call agent's name, "" when cct refuses the configured one: then a call has no fleet tools."""
    try:
        return display.call_name(types.SimpleNamespace(map_dir=MAP_DIR))
    except CctError as e:
        print(f"cct-dash: {e}", file=sys.stderr, flush=True)
        return ""
