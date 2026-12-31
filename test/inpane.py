"""Run cct as a process started INSIDE a tmux pane (see conftest's `run_in`).

argv: <pane pid, or "-" when this process is in the pane already> <cct arguments...>. The harness
starts cct from pytest, which no sandbox pane
is an ancestor of, and cct takes its identity from the process tree alone. This puts the pane's
real process chain above this process, exactly where an engine's child has it, and makes the
sandbox server stand for this user's own (tmuxctl.default_socket). Then it runs bin/cct. Test code
only: cct itself has no switch for either.
"""

import os
import runpy
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

from cct import lifecycle, tmuxctl  # noqa: E402
from cct.config import Config  # noqa: E402

_real = lifecycle._ancestor_parents


def _under(pane_pid):
    def parents(pid):
        if pid != os.getpid():
            return _real(pid)
        return {**_real(pane_pid), pid: (pane_pid, "?")}

    return parents


if sys.argv[1] != "-":
    lifecycle._ancestor_parents = _under(int(sys.argv[1]))
_own = tmuxctl.named_socket(Config.from_env())
tmuxctl.default_socket = lambda: _own
sys.argv = [os.path.join(REPO, "bin", "cct"), *sys.argv[2:]]
runpy.run_path(sys.argv[0], run_name="__main__")
