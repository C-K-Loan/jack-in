"""Bug-class property: a loosening that goes around the human gate by another verb (#1391).

A cell's resource limits (memory, swap, cpu, pids) are part of what contains it. Until #1391
`cct org set-limits` wrote them for whoever asked: an agent could raise or clear its own cell's
limits, while set-isolation and set-net next to it were the human's. A write that raises a limit,
or removes one (an absent limit is unbounded), is a loosening; a cap set too low kills every agent
of an org just as well. So every `set-limits` write is the human's.

Generated: chains of `set-limits` commands by agents and by the human, at org scope and at
fleet scope (a fleet of the org, a fleet of the other org, a fleet no org knows), with values on
both sides of the defaults and `clear`. What a slice may use is read from `limits.effective`
before and after every command, for every org and fleet, not from the verb's own reasons.

  L1  no command by an agent ever raises or removes a limit of any slice; a command that is
      refused changes nothing
  L2  no agent's write goes through, tightening ones included; what the gate refuses an agent,
      the human can do; the human is never refused
"""

import contextlib
import io
import math
import tempfile
from unittest import mock

from hypothesis import example, given, settings
from hypothesis import strategies as st

from cct import errors, isolation, limits, orgs
from cct.config import Config
from cct.errors import CctError

BUGPROP = settings(derandomize=True, database=None, deadline=None, max_examples=120)

TOTAL = 64 << 30  # the host's RAM for this test: the defaults and `%` values follow from it
ORGS = {"Aorg": ["fa"], "Borg": ["fb"]}
FLEETS = ["", "fa", "fb", "fz"]  # the org itself, one fleet of each org, a fleet no org knows
PAIRS = [
    "mem=4G", "mem=60G", "mem=50%", "mem_high=2G", "mem_high=40G", "swap=0", "swap=1G",
    "cpu=100%", "cpu=800%", "weight=50", "weight=500", "pids=100", "pids=6000", "pids=8000",
]  # fmt: skip
COMMAND = st.tuples(
    st.booleans(),  # the human (else an agent)
    st.sampled_from(sorted(ORGS)),
    st.sampled_from(FLEETS),
    st.one_of(st.just(["clear"]), st.lists(st.sampled_from(PAIRS), min_size=1, max_size=3)),
)


def _slices(cfg):
    """What every slice may use: {(org, fleet): limits}, a missing limit as infinity."""
    views = [(org, f) for org, fleets in ORGS.items() for f in ["", *fleets, "fz"]]
    return {
        view: {k: limits.effective(cfg, *view, TOTAL).get(k, math.inf) for k in limits.KEYS}
        for view in views
    }


def _raised(before, after):
    """The (slice, limit) pairs that are higher, or gone, in `after`."""
    return sorted((v, k) for v in before for k in limits.KEYS if after[v][k] > before[v][k])


def _set(cfg, human, org, fleet, words):
    """One `cct org set-limits`, as the human or as an agent: its exit code."""
    who = "" if human else "an agent's pane"
    said = io.StringIO()
    with (
        mock.patch.object(isolation, "_not_human", return_value=who),
        contextlib.redirect_stdout(said),
        contextlib.redirect_stderr(said),
    ):
        try:
            return limits.command(cfg, "set-limits", [org, *words], fleet, False)
        except CctError as e:
            return e.exit_code


@BUGPROP
@given(st.lists(COMMAND, min_size=1, max_size=6))
@example([(False, "Aorg", "", ["mem=60G"])])  # the bug: an agent raises its org's memory
@example([(True, "Aorg", "", ["pids=100"]), (False, "Aorg", "", ["clear"])])  # ...or clears it
@example([(True, "Aorg", "", ["cpu=100%"]), (False, "Aorg", "", ["clear"])])  # a limit removed
@example([(True, "Aorg", "fa", ["pids=100"]), (False, "Aorg", "fa", ["clear"])])  # a fleet's own
@example([(True, "Aorg", "", ["pids=8000"]), (False, "Aorg", "fz", ["pids=6000"])])  # under Borg
@example([(False, "Aorg", "fz", ["pids=8000"]), (False, "Borg", "fa", ["pids=100"])])
@example(
    [(False, "Aorg", "fa", ["mem=4G", "swap=0"]), (False, "Aorg", "", ["mem_high=40G", "mem=4G"])]
)
def test_l1_l2_no_agent_writes_limits(commands):
    with (
        tempfile.TemporaryDirectory(prefix="lg-") as tmp,
        mock.patch.object(limits, "mem_total", return_value=TOTAL),
    ):
        cfg = Config.from_env({"HOME": tmp, "CCT_DIR": f"{tmp}/cct"})
        for org, fleets in ORGS.items():
            for fleet in fleets:
                orgs.add_fleet(cfg, org, fleet, create_org=True)
        for n, (human, org, fleet, words) in enumerate(commands):
            before = _slices(cfg)
            rc = _set(cfg, human, org, fleet, words)
            after = _slices(cfg)
            case = (commands, n, rc)
            # L1
            assert human or _raised(before, after) == [], (case, _raised(before, after))
            assert rc == 0 or after == before, case
            # L2: no agent write goes through, and a refusal for being one is not the human's
            assert human or rc != 0, case
            blocked = rc == errors.EXIT_BLOCKED
            again = _set(cfg, True, org, fleet, words) if blocked else errors.EXIT_BLOCKED
            assert not blocked or again == 0, case
            assert rc in (0, errors.EXIT_USAGE, errors.EXIT_BLOCKED), case
            assert not (human and blocked), case  # the human is never refused for who he is
