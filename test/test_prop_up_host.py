"""Bug-class property: an option dropped on the way to another host (#1437).

`cct up <project> --host h <role>...` re-sends the command to host h. Until #1437 the re-sent
command held the project and the roles only: engine, model, account, fleet and brief were
dropped without a word, so the fleet came up on the far host with the default engine and
model, in no fleet, with no brief. (#1409, the neighbour, is "never a silent LOCAL spawn".)

The rule is a round trip, and it is stated without a list of flags, so a flag added to
`cct up` later is held to it as well: what the far host is asked to start is what this host
would have started had `--host` not been typed.

  U1  for any flags, values and roles: `cct up ... --host h` sends ONE command to h, and that
      command, given to `cct up` there, starts the same fleet (project, roles, engine, model,
      account, fleet, brief, cwd, pty) as the command without `--host` starts here; a command that
      is refused here is refused there
"""

from unittest import mock

from hypothesis import example, given, settings
from hypothesis import strategies as st

from cct import cli, fleet, remote
from cct.errors import CctError

BUGPROP = settings(derandomize=True, database=None, deadline=None, max_examples=300)

VALUE = st.one_of(
    st.sampled_from(["codex", "do $(x) `y`", "-x", "--no-pty", "--host", "", "a b", "é'\"\\"]),
    st.text("ab -$'\"\\=", max_size=5),
)
FLAG = st.tuples(
    st.sampled_from(
        ["--engine", "-m", "--model", "-a", "--account", "--fleet", "--brief", "--cwd"]
    ),
    VALUE,
).map(list)
WORD = st.one_of(
    st.sampled_from(["proj", "dev", "qa", "-", "--pty", "--no-pty", "--bogus"]),
    st.text("abc-", min_size=1, max_size=4),
)
# a command is a list of parts (a flag with its value, or one word): `--host h` goes BETWEEN
# parts, never between a flag and its value, where it would be that flag's value
PARTS = st.lists(st.one_of(FLAG, WORD.map(lambda w: [w])), max_size=7)
FULL = (
    ["--engine", "codex"],
    ["-m", "gpt-x"],
    ["-a", "B"],
    ["--fleet", "f"],
    ["--brief", "do it"],
    ["--cwd", "/w"],
)


def _up(argv):
    """Run `cct up argv`: what it started here, what it sent away, or that it refused."""
    started, sent = [], []
    with (
        mock.patch.object(fleet, "up", lambda cfg, world, *a, **kw: started.append((a, kw)) or 0),
        mock.patch.object(
            remote, "spawn_hop", lambda cfg, host, args: sent.append((host, args)) or 0
        ),
        mock.patch.object(remote, "spawn_target", lambda cfg, host: f"far-{host}"),
        mock.patch.object(cli, "World", return_value=None),
    ):
        try:
            rc = cli.cmd_up(None, argv)
        except CctError as e:
            rc = f"refused rc {e.exit_code}"
    return rc, started, sent


@BUGPROP
@given(PARTS, st.integers(0, 7))
@example([["p"], *FULL, ["dev"], ["qa"]], 3)
@example([["p"], ["dev"], ["--no-pty"]], 0)
@example([["--bogus"], ["p"], ["dev"]], 1)
@example([["p"], ["dev"], ["--engine"]], 0)
@example([["p"], ["--brief", "--host"]], 2)
def test_u1_the_far_host_starts_what_this_host_would_have_started(parts, at):
    cut = at % (len(parts) + 1)
    here = _up([w for part in parts for w in part])
    away = _up([w for part in [*parts[:cut], ["--host", "h"], *parts[cut:]] for w in part])
    rc, started, sent = away
    case = (parts, cut, here, away)
    assert started == [], case  # nothing starts on this host
    if rc == 0:
        assert [(host, args[0]) for host, args in sent] == [("far-h", "up")], case
        assert _up(sent[0][1][1:]) == here, case  # the far host starts, or refuses, the same
    else:
        assert away == here and sent == [], case  # refused before anything was sent
