"""The footer's Model segment: `@model` = the short form of what the agent was launched with."""

from __future__ import annotations

import pytest

from cct import modelpill


@pytest.mark.parametrize(
    ("engine", "model", "want"),
    [
        ("claude", "claude-opus-5-5", "opus-5.5"),
        ("claude", "sonnet-5-5", "sonnet-5.5"),
        ("claude", "claude-haiku-4-5-20251001", "haiku-4.5"),
        ("claude", "opus", "opus"),
        ("opencode", "mistral/mistral-large-latest", "mistral-large"),
        ("codex", "gpt-5", "gpt-5"),
        ("codex", "gpt-4-1106", "gpt-4-1106"),
        ("claude", "claude-opus-5-5[1m]", "opus-5.5[1m]"),
        ("codex", "", "codex"),
        ("claude", "  ", "claude"),
    ],
)
def test_mpl_01_short_form(engine, model, want):
    assert modelpill.short(engine, model) == want


@pytest.mark.integration
def test_mpl_02_a_spawn_paints_the_model_and_an_unknown_one_shows_the_engine(iso):
    named, plain = iso.name("mdlpill"), iso.name("mdlnone")
    iso.run(named, "--detach", "--new", "--model", "claude-opus-5-5", check=0)
    iso.run(plain, "--detach", "--new", check=0)
    for n in (named, plain):
        iso.wait_ready(n)
    assert iso.tmux("show-options", "-v", "-t", named, "@model").stdout.strip() == "opus-5.5"
    assert iso.tmux("show-options", "-v", "-t", plain, "@model").stdout.strip() == "sonnet"
