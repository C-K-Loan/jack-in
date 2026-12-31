"""Bug-class properties: a spawn asked onto another host never lands here in silence (#1409).

Before #1409 a spawn hop was not marked as routed, so a target whose own CCT_SPAWN_HOST pointed
back sent the new agent home again; and `--host ""` or a mistyped alias fell through to a local
spawn nobody had asked for.

The real `remote.spawn_target`, `resolve.default_host` and `cli._spawn_remote` run here against a
generated host setup (a hosts registry or none, fallback aliases, a default host, this machine's
own names) and a generated `--host` value:

  R1  `--host` means this host ONLY for `here` and for a name of this machine, and the second is
      said out loud; a blank value is a usage error, never "here"
  R2  with a hosts registry a name that is neither registered, a fallback nor the default host is
      refused before anything is spawned; every other name is the hop target, unchanged
  R3  the default host takes a new agent exactly when nobody pinned a host, the call is not a
      preflight, the name has no record here and the call is not itself a hop
  R4  a hop is always marked routed and carries no host flag, so the far side spawns there
      whatever its own default host says: no setup of two hosts bounces a spawn
"""

import contextlib
import io
import itertools
import subprocess
import types
from unittest.mock import patch

import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from cct import cli, remote, resolve
from cct.config import Config
from cct.errors import EXIT_USAGE, CctError

BUGPROP = settings(derandomize=True, database=None, deadline=None, max_examples=120)

PEERS = ["boxb", "boxc", "gpu-rig", "far.example"]
FALLBACK_ALIASES = ["gpu-win", "boxb-alt"]
OWN_ALIASES = ["selfa", "me.lan"]
STRANGERS = ["nope", "boxbb", "BOXB", "here ", "box b"]
BLANK = ["", " ", "\t", "  \n"]
PEER = st.sampled_from(PEERS)
SETUP = st.fixed_dictionaries(
    {
        "registry": st.lists(PEER, unique=True, max_size=3),
        "fallback": st.lists(
            st.tuples(PEER, st.sampled_from(FALLBACK_ALIASES)), unique=True, max_size=2
        ),
        "default": st.sampled_from(["", *PEERS, "elsewhere"]),
        "aliases": st.lists(st.sampled_from(OWN_ALIASES), unique=True, max_size=2),
    }
)
ASKED = st.sampled_from(
    [*PEERS, *FALLBACK_ALIASES, *OWN_ALIASES, *STRANGERS, *BLANK, "here", "boxa", "me", "elsewhere"]
)

_dirs = itertools.count()


@pytest.fixture(scope="module")
def home(tmp_path_factory):
    return tmp_path_factory.mktemp("spawnhost")


def _cfg(home, setup, *, label="boxa", routed=None):
    root = home / f"d{next(_dirs)}"
    (root / "cct").mkdir(parents=True)
    (root / "cct" / "hosts").write_text("".join(f"{h}\n" for h in setup["registry"]))
    return Config.from_env(
        {
            "HOME": str(root),
            "CCT_DIR": str(root / "cct"),
            "CCT_HOST": label,
            "CCT_HOST_ALIASES": ",".join(setup["aliases"]),
            "CCT_HOST_FALLBACK": " ".join(f"{h}:{alias}" for h, alias in setup["fallback"]),
            "CCT_SPAWN_HOST": setup["default"],
            **(routed or {}),
        }
    )


def _spawn_target(cfg, asked):
    """-> (the hop target or '', the refusal or None, what was said on stderr)."""
    said = io.StringIO()
    with contextlib.redirect_stderr(said):
        try:
            return remote.spawn_target(cfg, asked), None, said.getvalue()
        except CctError as refusal:
            return None, refusal, said.getvalue()


@BUGPROP
@given(SETUP, ASKED)
@example({"registry": ["boxb"], "fallback": [], "default": "", "aliases": []}, "").via("#1409")
@example({"registry": ["boxb"], "fallback": [], "default": "", "aliases": []}, "boxbb")
@example({"registry": [], "fallback": [], "default": "", "aliases": []}, "nope")
@example({"registry": ["boxb"], "fallback": [], "default": "", "aliases": ["me.lan"]}, "me")
@example(
    {"registry": ["gpu-rig"], "fallback": [("gpu-rig", "gpu-win")], "default": "", "aliases": []},
    "gpu-win",
)
@example({"registry": ["boxb"], "fallback": [], "default": "elsewhere", "aliases": []}, "elsewhere")
def test_r1_r2_an_explicit_host_is_never_silently_this_host(home, setup, asked):
    cfg = _cfg(home, setup)
    mine = {"boxa", *setup["aliases"], *(a.split(".")[0] for a in setup["aliases"])}
    registered = {
        *setup["registry"],
        *(alias for h, alias in setup["fallback"] if h in setup["registry"]),
        *[setup["default"]][: bool(setup["default"])],
    }

    target, refusal, said = _spawn_target(cfg, asked)

    # R1: "this host" needs the caller to have named it
    assert (target == "") == (asked == "here" or asked in mine)
    assert ("is this host; spawning here" in said) == (asked in mine)
    blank = not asked.strip()
    unknown = bool(setup["registry"]) and asked not in registered | mine | {"here"}
    assert (refusal is not None) == (blank or unknown)  # R2
    assert getattr(refusal, "exit_code", EXIT_USAGE) == EXIT_USAGE
    assert not unknown or blank or "nothing was spawned" in str(refusal)
    assert target in (None, "", asked)  # R2: a hop goes to the name that was asked for


FLAGS = st.lists(
    st.sampled_from([["--host", "boxb"], ["--local"], ["--would-accept"], ["--detach"], ["-d"]]),
    unique_by=tuple,
    max_size=3,
).map(lambda groups: [word for group in groups for word in group])


def _world(known):
    return types.SimpleNamespace(mapping=lambda _name: {"name": "agent"} if known else None)


@BUGPROP
@given(SETUP, FLAGS, st.booleans(), st.booleans())
@example({"registry": [], "fallback": [], "default": "boxb", "aliases": []}, [], False, False)
@example({"registry": [], "fallback": [], "default": "boxb", "aliases": []}, [], False, True).via(
    "#1409: a hop is never routed again"
)
def test_r3_the_default_host_takes_only_an_unpinned_unknown_unrouted_spawn(
    home, setup, flags, known, routed
):
    cfg = _cfg(home, setup, routed=remote.ROUTED_ENV if routed else None)
    sa = cli.parse_spawn_args([*flags, "agent"])
    pinned = "--host" in flags or "--local" in flags
    goes = not (pinned or "--would-accept" in flags or known or routed)

    assert resolve.default_host(cfg, _world(known), sa, "agent") == (setup["default"] * goes)


@BUGPROP
@given(SETUP, SETUP, FLAGS, PEER)
@example(
    {"registry": [], "fallback": [], "default": "boxb", "aliases": []},
    {"registry": [], "fallback": [], "default": "boxa", "aliases": []},
    [],
    "boxb",
).via("#1409: both defaults point at the other host")
def test_r4_a_hop_is_marked_routed_and_no_two_hosts_bounce_a_spawn(home, near, far, flags, host):
    near_cfg = _cfg(home, near)
    argv = [*flags, "agent", "--brief", "go"]
    hops = []

    def ssh(_cfg, to, args, *, env=None, **_kw):  # under `spawn_hop`, which runs for real
        hops.append((to, list(args), dict(env or {})))
        return subprocess.CompletedProcess(args, 0, "", "")

    with patch.object(remote, "run", ssh), contextlib.redirect_stderr(io.StringIO()) as said:
        rc = cli._spawn_remote(near_cfg, host, cli.parse_spawn_args(argv), argv)

    assert rc == 0 and [to for to, _args, _env in hops] == [host]  # one hop, to that host
    assert f"cct: spawning on host {host}" in said.getvalue()  # and it is said
    _to, far_argv, far_env = hops[0]
    assert "--host" not in far_argv and "--local" not in far_argv and "boxb" not in far_argv
    assert [a for a in far_argv if a in ("--detach", "-d")]  # no terminal of ours over there
    assert [a for a in far_argv if not a.startswith("-")] == ["agent", "go"]
    far_cfg = _cfg(home, far, label=host, routed=far_env)
    far_sa = cli.parse_spawn_args(far_argv)
    assert resolve.default_host(far_cfg, _world(False), far_sa, "agent") == ""  # it stays there
