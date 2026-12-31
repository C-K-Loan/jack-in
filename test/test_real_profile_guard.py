"""The guard in conftest.py: no test reads the machine's own cct config."""

import os
import pwd

import conftest
import pytest

from cct import config, dbenv
from cct.config import Config

REAL_HOME = pwd.getpwuid(os.getuid()).pw_dir
OWN = "this machine's own cct config"


def test_rpg_01_a_bare_from_env_with_the_real_home_is_refused_and_named(monkeypatch):
    monkeypatch.setenv("HOME", REAL_HOME)
    monkeypatch.delenv("CCT_PROFILE", raising=False)
    path = os.path.join(REAL_HOME, ".cct", "config")
    with pytest.raises(AssertionError, match=OWN) as e, conftest.real_profile_guard("test_x"):
        Config.from_env()
    assert "test_x" in str(e.value) and path in str(e.value)


@pytest.mark.parametrize("mod", [config, dbenv], ids=["config", "dbenv"])
def test_rpg_02_a_swallowed_refusal_still_fails_at_the_end(mod):
    seen = []

    def product_code():
        try:
            mod._load_profile(os.path.join(REAL_HOME, ".cct", "config"))
        except Exception as e:  # a broad handler
            seen.append(e)

    with pytest.raises(AssertionError, match=OWN), conftest.real_profile_guard("test_x"):
        product_code()
    assert len(seen) == 1  # refused at the read too, not only at the end


def test_rpg_03_the_refusal_comes_before_the_open_also_for_a_link_or_a_missing_file(
    tmp_path, monkeypatch
):
    real = tmp_path / "real-config"  # never written: a host without a config
    link = tmp_path / "link"
    link.symlink_to(real)
    monkeypatch.setattr(conftest, "REAL_PROFILES", frozenset({str(real.resolve())}))
    for path in (real, link):
        with pytest.raises(AssertionError, match=OWN), conftest.real_profile_guard("test_x"):
            config._load_profile(str(path))


def test_rpg_04_the_sandbox_env_passes_and_the_readers_are_put_back(iso):
    before = config._load_profile, dbenv._load_profile
    with conftest.real_profile_guard("test_x"):
        assert (config._load_profile, dbenv._load_profile) != before
        assert Config.from_env(iso.env).cct_dir == iso.cfg.cct_dir
    assert (config._load_profile, dbenv._load_profile) == before


def test_rpg_05_every_test_runs_under_the_guard():
    for mod in (config, dbenv):
        assert mod._load_profile.__wrapped__.__name__ == "_load_profile"
