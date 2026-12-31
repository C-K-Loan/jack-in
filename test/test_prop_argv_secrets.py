"""Bug-class properties: a secret in a launch environment never rides a command line.

Any local user can read another process's argv, and the tmux server keeps the first session's
argv for life. `Tmux.new_session_detached` and `Tmux.set_session_env` are run for real with a
recording `run` over generated environments: names with and without a secret word in any case,
values with and without a known token prefix, values full of shell syntax.

  S1  no value of a secret variable appears in any argv element of any tmux call; it reaches the
      session only through stdin, and every other variable rides `-e NAME=value` unchanged
      (#1203: only five name words and one value prefix counted as secret)
  S2  what the pane's shell gets is exactly what was passed: the launch command is run by a real
      `sh`, which sources the 0600 file in the 0700 dir, removes it and then sees every secret
      variable with its exact value, whatever quotes, dollars, backticks or newlines it holds
  S3  a secret variable whose NAME is not an identifier is refused before anything is written
      or sent: the pane sources the name as a shell word, so it would run as code (#1203)
"""

import dataclasses
import itertools
import os
import shlex
import stat
import subprocess

import proptest_gens as g
import pytest
from conftest import Iso
from hypothesis import example, given, settings
from hypothesis import strategies as st

from cct import tmuxctl
from cct.errors import CctError

PARTS = ["TOKEN", "SECRET", "PASSWORD", "PASSWD", "API_KEY", "APIKEY", "_KEY", "CREDENTIAL"]
PARTS += ["BEARER", "COOKIE", "PRIVATE"]
PREFIXES = ["sk-", "ghp_", "gho_", "ghs_", "github_pat_", "xox", "AKIA", "eyJ"]
_dir = itertools.count()

# letters that cannot spell a secret word, so a name is secret exactly when a PART was put in
STEM = st.text("qxzQXZ09", max_size=4)
PART = st.one_of(st.none(), st.sampled_from(PARTS), st.sampled_from(PARTS).map(str.lower))
JUNK = st.text("ab '\"$`\\;&|=#*\n\t(){}<>~é", max_size=10)
VAR = st.tuples(STEM, PART, STEM, st.one_of(st.none(), st.sampled_from(PREFIXES)), JUNK)
ENV = st.lists(VAR, min_size=1, max_size=5)
BAD_NAME = st.sampled_from(
    ["A TOKEN", "TOKEN;id", "TOKEN-1", "1TOKEN", "TOKEN$(id)", "", "TOKEN\n"]
)


@pytest.fixture(scope="module")
def cfg():
    box = Iso()
    yield box.cfg
    box.kill_server()


def _tmux(cfg):
    """A Tmux on a fresh state dir whose `run` only records (argv, stdin)."""
    cfg = dataclasses.replace(cfg, cct_dir=os.path.join(cfg.cct_dir, f"argv{next(_dir)}"))
    os.makedirs(cfg.cct_dir)
    t, calls = tmuxctl.Tmux(cfg), []

    def run(*args, **kw):
        calls.append((args, kw.get("stdin") or ""))
        return subprocess.CompletedProcess(args, 0, "", "")

    t.run = run
    return t, calls, os.path.join(cfg.cct_dir, "launch-env")


def _split(env):
    """(secret, plain) dicts: unique names, a unique marker in every value."""
    secret, plain = {}, {}
    for i, (head, part, tail, prefix, junk) in enumerate(env):
        name = f"q{i}{head}{part or ''}{tail}"
        value = f"{prefix or ''}<{i}>{junk}"
        (secret if part or prefix else plain)[name] = value
    return secret, plain


@settings(g.BUGPROP, deadline=None)
@given(ENV)
@example([("", "TOKEN", "", None, "'; id #"), ("", None, "", None, "v")])
@example([("", None, "", p, "") for p in PREFIXES])  # 1203: every known token prefix
@example([("", p, "", None, "$(id)`id`\n") for p in PARTS])  # 1203: every secret name word
def test_s1_s2_a_secret_reaches_the_pane_through_a_private_file_and_never_through_argv(cfg, env):
    t, calls, folder = _tmux(cfg)
    secret, plain = _split(env)
    t.new_session_detached("n", "/", "env -0", {**plain, **secret})
    for name, value in secret.items():
        t.set_session_env("n", name, value)

    argv = [a for args, _ in calls for a in args]
    launch = next(args for args, _ in calls if args[0] == "new-session")
    assert [(v in a) for v in secret.values() for a in argv].count(True) == 0  # S1
    marks = [v[v.index("<") : v.index(">") + 1] for v in secret.values()]
    assert all(any(m in stdin for _, stdin in calls) for m in marks)
    assert {launch[i + 1] for i, a in enumerate(launch) if a == "-e"} == {
        f"{k}={v}" for k, v in plain.items()
    }

    files = sorted(os.listdir(folder)) if secret else []  # S2
    assert len(files) == bool(secret)
    modes = [
        stat.S_IMODE(os.stat(p).st_mode)
        for p in ([folder, f"{folder}/{files[0]}"] if files else [])
    ]
    assert modes == [0o700, 0o600][: 2 * len(files)]
    assert shlex.split(launch[-1])[-2:] == ["env", "-0"]
    seen = subprocess.run(
        ["/bin/sh", "-c", launch[-1]],
        env={"PATH": "/usr/bin:/bin"},
        capture_output=True,
        check=True,
    ).stdout.decode()
    got = dict(pair.split("=", 1) for pair in seen.split("\0") if pair)
    assert {k: got.get(k) for k in secret} == secret
    assert not secret or os.listdir(folder) == []


@g.BUGPROP
@given(BAD_NAME, st.sampled_from(PREFIXES))
@example("TOKEN;id", "sk-")
def test_s3_a_secret_whose_name_is_not_an_identifier_is_refused_before_anything_is_written(
    cfg, name, prefix
):
    t, calls, folder = _tmux(cfg)
    refused = []
    for launch in (
        lambda: t.new_session_detached("n", "/", "cmd", {name: prefix + "x"}),
        lambda: t.set_session_env("n", name, prefix + "x"),
    ):
        with pytest.raises(CctError, match="not an identifier"):
            launch()
        refused.append((calls, os.path.exists(folder)))
    assert refused == [([], False)] * 2
