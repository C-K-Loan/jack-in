"""Spawn default model: claude spawns without -m get an explicit --model, never settings.json's."""

from __future__ import annotations

import dataclasses
import os

from cct import config, lifecycle


def _cfg(**env):
    return dataclasses.replace(config.Config.from_env({"CCT_PROFILE": os.devnull}), env=env)


def test_dmd_01_a_fresh_claude_spawn_without_a_flag_gets_sonnet():
    assert lifecycle.spawn_model(_cfg(), "claude", "fresh", "", {}) == "sonnet"


def test_dmd_02_the_env_or_config_value_overrides_the_default_and_blank_falls_back():
    assert (
        lifecycle.spawn_model(_cfg(CCT_DEFAULT_MODEL="opus"), "claude", "fresh", "", {}) == "opus"
    )
    assert (
        lifecycle.spawn_model(_cfg(CCT_DEFAULT_MODEL="  "), "claude", "fresh", "", {}) == "sonnet"
    )


def test_dmd_03_the_flag_wins_and_a_resume_keeps_the_recorded_model():
    assert lifecycle.spawn_model(_cfg(), "claude", "fresh", "fable", {"model": "x"}) == "fable"
    assert lifecycle.spawn_model(_cfg(), "claude", "resume", "", {"model": "opus"}) == "opus"
    # a resume with nothing recorded is left alone (no new model is imposed on old agents)
    assert lifecycle.spawn_model(_cfg(), "claude", "resume", "", {}) == ""


def test_dmd_05_managers_and_masters_default_to_opus_everyone_else_to_sonnet():
    def pick(name, **env):
        return lifecycle.spawn_model(_cfg(**env), "claude", "fresh", "", {}, name)

    assert pick("cct-manager") == pick("cct-master") == "opus"
    assert pick("cct-cli-cl") == pick("manager-notes") == pick("") == "sonnet"
    # the manager knob is its own; the general one does not move managers, and blank falls back
    assert pick("a-master", CCT_DEFAULT_MODEL="haiku") == "opus"
    assert pick("a-master", CCT_DEFAULT_MANAGER_MODEL="fable") == "fable"
    assert pick("a-master", CCT_DEFAULT_MANAGER_MODEL=" ") == "opus"
    assert pick("worker", CCT_DEFAULT_MANAGER_MODEL="fable") == "sonnet"


def test_dmd_06_flag_and_recorded_model_beat_the_manager_default_and_old_agents_stay():
    spawn = lifecycle.spawn_model
    assert spawn(_cfg(), "claude", "fresh", "sonnet", {}, "x-master") == "sonnet"
    assert spawn(_cfg(), "claude", "resume", "", {"model": "sonnet"}, "x-master") == "sonnet"
    assert (
        spawn(_cfg(), "claude", "resume", "", {}, "x-master") == ""
    )  # nothing imposed on a resume
    assert spawn(_cfg(), "codex", "fresh", "", {}, "x-master") == ""


def test_dmd_04_other_engines_are_untouched():
    assert lifecycle.spawn_model(_cfg(), "codex", "fresh", "", {}) == ""
    assert lifecycle.spawn_model(_cfg(), "opencode", "fresh", "", {}) == ""


def _model(iso, repo, name):
    from cct import registry

    d = registry.load(iso.cfg, repo)
    return next(v for v in d["agents"].values() if v["name"] == name)["model"]


def test_dmd_05_register_keeps_the_registry_model_over_the_mappings_default(iso):
    """The spawn now records `sonnet` in the mapping; a bare re-register must not let that
    overwrite a model the registry already holds (test_flt_03, F6 class)."""
    from cct import registry

    iso.repo("dm5")
    r, a, b = iso.name("dm5"), iso.name("ag-a"), iso.name("ag-b")
    registry.upsert(iso.cfg, r, a, model="sonnet-x", fleet=r)
    registry.upsert(iso.cfg, r, a, model="", model_default="sonnet", fleet=r)
    assert _model(iso, r, a) == "sonnet-x"  # kept
    registry.upsert(iso.cfg, r, b, model="", model_default="sonnet", fleet=r)
    assert _model(iso, r, b) == "sonnet"  # nothing recorded: the mapping's model fills in
    registry.upsert(iso.cfg, r, a, model="opus", fleet=r)
    assert _model(iso, r, a) == "opus"  # an explicit flag still wins
