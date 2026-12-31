"""MISTRAL: `mistral/...` opencode models use the provider's own key, never an OpenRouter key."""

import json
import os

import pytest
from conftest import DUMMY

from cct import fleet, lifecycle
from cct.config import Config
from cct.errors import CctError

FAKE_CRED = "mk-fakevalue-0123"


def keyfile(cfg, rel, value=FAKE_CRED):
    os.makedirs(cfg.key_dir, exist_ok=True)
    path = os.path.join(cfg.key_dir, rel)
    with open(path, "w") as fh:
        fh.write(value)
    return path


def test_mst_01_model_prefix_and_the_off_switch(iso):
    assert fleet.mistral_model(iso.cfg, "mistral/mistral-large-latest")
    assert not fleet.mistral_model(iso.cfg, "openrouter/anthropic/claude")
    assert not fleet.mistral_model(iso.cfg, "")
    off = Config.from_env({**iso.env, "CCT_MISTRAL": "off"})
    assert not fleet.mistral_model(off, "mistral/mistral-large-latest")


def test_mst_02_per_fleet_key_wins_over_the_shared_one(iso):
    shared = keyfile(iso.cfg, "mistral.key")
    assert fleet.resolve_mistral_key(iso.cfg, "n", fleet="f1") == shared
    assert fleet.resolve_mistral_key(iso.cfg, "n") == shared
    per = keyfile(iso.cfg, "f1.mistral.key")
    assert fleet.resolve_mistral_key(iso.cfg, "n", fleet="f1") == per
    assert fleet.resolve_mistral_key(iso.cfg, "n", fleet="other") == shared


@pytest.mark.parametrize("fleet_name", ["", "f1"])
def test_mst_03_missing_key_refuses_with_a_hint_and_no_secret(iso, fleet_name):
    with pytest.raises(CctError) as exc:
        fleet.resolve_mistral_key(iso.cfg, "foo-mistral", fleet=fleet_name)
    msg = str(exc.value)
    assert (
        "The human must create" in msg and "mistral.key" in msg and "never create or paste" in msg
    )
    assert ("f1.mistral.key" in msg) == bool(fleet_name)


def test_mst_04_provider_is_chosen_from_the_model_and_openrouter_is_unchanged(iso):
    shared = keyfile(iso.cfg, "mistral.key")
    assert lifecycle._opencode_key(iso.cfg, "n", "mistral/mistral-large-latest", "f", "") == (
        "mistral",
        shared,
        "f",
    )
    # no OpenRouter key exists: a mistral spawn must not need one
    orkey = keyfile(iso.cfg, "grove.key", "sk-or-v1-x")
    assert lifecycle._opencode_key(iso.cfg, "n", "", "grove", "") == ("openrouter", orkey, "grove")
    # the old path still derives the fleet from the key it found
    assert lifecycle._opencode_key(iso.cfg, "grove-dev", "", "", "") == (
        "openrouter",
        orkey,
        "grove",
    )
    off = Config.from_env({**iso.env, "CCT_MISTRAL": "off"})
    with pytest.raises(CctError, match="no resolvable fleet key"):
        lifecycle._opencode_key(off, "n", "mistral/mistral-large-latest", "nofleet", "")


@pytest.mark.integration
def test_mst_05_spawn_writes_a_mistral_auth_entry_and_never_echoes_the_key(iso, capsys):
    from cct.resolve import Resolution, SpawnArgs, World

    keyfile(iso.cfg, "mistral.key")  # no OpenRouter key anywhere
    name = iso.name("mst-oc")
    res = Resolution(name=name, mode="fresh", cwd=iso.repo("mst"), explicit_project="")
    cfg = Config.from_env({**iso.env, "CCT_ENGINE_CMD_OPENCODE": DUMMY})
    lifecycle.create_session(
        cfg,
        World(cfg),
        res,
        SpawnArgs(detach=True, engine="opencode", model="mistral/mistral-large-latest"),
    )
    auth = os.path.join(iso.cct_dir, "opencode-xdg", name, "opencode", "auth.json")
    assert json.load(open(auth)) == {"mistral": {"type": "api", "key": FAKE_CRED}}
    assert os.stat(auth).st_mode & 0o777 == 0o600
    out = capsys.readouterr()
    assert FAKE_CRED not in out.out + out.err
