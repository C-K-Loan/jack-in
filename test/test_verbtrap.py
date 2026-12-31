"""RES-29..32: narrowly guard accidental verbs at the bare-form boundary (#147)."""

from pathlib import Path
from unittest.mock import Mock

import pytest

from cct import cli
from cct.errors import CctError


@pytest.mark.parametrize(
    "word",
    ["unstick", "recoverx", "resume", "restart-worker", "draft-copy", "unstickfoo", "send-humn"],
)
def test_res_29_verb_traps_refuse_without_spawning(iso, word):
    # FIX-REVERT: restore the old distance-only/hyphen-exempt guard -> rc 0 + new session.
    before = iso.live_sessions()
    result = iso.run(word, "foo")
    assert result.returncode == 1
    assert f"unknown command '{word}'" in result.stderr
    assert "did you mean 'cct " in result.stderr
    assert f"cct {word} --new" in result.stderr
    assert iso.live_sessions() == before
    assert list(Path(iso.cfg.map_dir).glob("*.json")) == []


@pytest.mark.parametrize("word", ["unstick", "sedn", "restart-worker"])
@pytest.mark.parametrize("flag", ["--new", "--fresh"])
def test_res_30_explicit_new_bypasses_the_verb_guard(iso, word, flag):
    # A real CLI launch proves this is wired to the parsed flag, not merely a helper seam.
    result = iso.run(word, flag, "--detach", check=0)
    assert "unknown command" not in result.stderr
    assert word in iso.live_sessions()
    assert iso.read_mapping(word)["tmux_name"] == word


def test_res_30_flag_value_is_not_a_new_override(iso):
    result = iso.run("unstick", "--brief", "--new")
    assert result.returncode == 1
    assert "unknown command 'unstick'" in result.stderr
    assert iso.live_sessions() == []


@pytest.mark.parametrize("source", ["live", "mapping", "empty-mapping", "title"])
def test_res_31_existing_names_win(iso, monkeypatch, source):
    world = Mock()
    world.has_live.return_value = source == "live"
    world.mapping.return_value = (
        {} if source == "empty-mapping" else {"uuid": "known"} if source == "mapping" else None
    )
    world.scan_title.return_value = [(1, "uuid", "cwd", "file")] if source == "title" else []
    monkeypatch.setattr("cct.resolve.World", lambda cfg: world)
    cli._maybe_subcommand_typo(iso.cfg, "unstick")


def test_res_31_live_and_dormant_names_are_reachable(iso):
    iso.run("unstick", "--new", "--detach", check=0)
    iso.wait_ready("unstick")
    uuid = iso.read_mapping("unstick")["uuid"]
    assert "is live" in iso.run("unstick", "--detach", check=0).stderr
    iso.run("kill", "unstick", check=0)
    iso.run("unstick", "--detach", check=0)
    assert iso.read_mapping("unstick")["uuid"] == uuid
    assert iso.live_sessions() == ["unstick"]


def test_res_32_ordinary_names_and_two_arg_form_still_spawn(iso):
    iso.run("nebula", "--detach", check=0)
    iso.run("nebula", "dev", "--detach", check=0)
    assert set(iso.live_sessions()) == {"nebula", "nebula-dev"}


def test_res_29_repos_do_not_exempt_unknown_verbs(iso):
    # A directory is not a live/dormant conversation. --new remains the explicit escape.
    Path(iso.agent_root, "unstick").mkdir()
    assert iso.run("unstick", "foo").returncode == 1
    assert iso.live_sessions() == []


def test_res_29_exact_verbs_and_role_words_keep_their_handlers(iso):
    cli._maybe_subcommand_typo(iso.cfg, "send")
    cli._maybe_subcommand_typo(iso.cfg, "dev")
    with pytest.raises(CctError, match=r"unknown command 'sedn'.*cct send"):
        cli._maybe_subcommand_typo(iso.cfg, "sedn")


def test_res_33_non_verb_before_existing_agent_refuses(iso):
    # `cct resolve <agent>` once spawned dormant 'resolve-<agent>' sessions.
    iso.run("nebula", "--detach", check=0)
    before = iso.live_sessions()
    result = iso.run("resolve", "nebula")
    assert result.returncode == 1
    assert "unknown verb 'resolve'" in result.stderr
    assert "cct resolve --new" in result.stderr
    assert iso.live_sessions() == before
    iso.run("resolve", "nebula", "--new", "--detach", check=0)  # --new is the escape
    assert "resolve-nebula" in iso.live_sessions()


def test_res_33_roles_and_claimed_first_words_still_spawn(iso):
    iso.run("nebula", "--detach", check=0)
    iso.run("nebula", "dev", "--detach", check=0)  # second word is a role
    assert set(iso.live_sessions()) == {"nebula", "nebula-dev"}
    # first word is a claimed name
    assert "unknown verb" not in iso.run("nebula", "nebula-dev", "--detach").stderr
    iso.run("fresh", "nobody", "--detach", check=0)  # second word is no agent


@pytest.mark.parametrize("word", ["setup", "config", "install", "version"])
def test_first_run_words_refuse_instead_of_spawning(iso, word):
    """A stranger's first `cct init` must not launch an agent called `init`."""
    result = iso.run(word, "--detach", check=1)
    assert result.returncode == 1
    assert (
        f"'{word}' is not a cct command" in result.stderr and f"cct {word} --new" in result.stderr
    )
    assert iso.live_sessions() == []


def test_first_run_word_with_new_still_creates_and_an_existing_name_wins(iso):
    iso.run("config", "--new", "--detach", check=0)
    iso.wait_ready("config")
    assert iso.live_sessions() == ["config"]
    assert "is live" in iso.run("config", "--detach", check=0).stderr  # grandfathered
