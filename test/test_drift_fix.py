"""Docs-drift fixes: the reaper's protect patterns and `cct settings` refusing CCT_* keys."""

import pytest

from cct import monitor, settings
from cct.config import _KNOWN_PROFILE_KEYS, Config
from cct.errors import EXIT_USAGE, CctError
from cct.resolve import World


def _cfg(tmp_path, **env):
    return Config.from_env({"HOME": str(tmp_path), "CCT_DIR": str(tmp_path / "cct"), **env})


@pytest.mark.parametrize("pattern", ["boss-master", "*-master", "boss-?aster", "[ab]oss-*"])
def test_protect_takes_names_and_shell_patterns(tmp_path, pattern):
    cfg = _cfg(tmp_path)
    assert monitor.reap_block(cfg, World(cfg), "boss-master", (pattern,)) == "on the protect list"


@pytest.mark.parametrize("pattern", ["boss", "BOSS-MASTER", "*-manager"])
def test_protect_matches_the_whole_name_only(tmp_path, pattern):
    cfg = _cfg(tmp_path)
    why = monitor.reap_block(cfg, World(cfg), "boss-master", (pattern,))
    assert why != "on the protect list"


@pytest.mark.parametrize(
    ("key", "says"),
    [
        ("CCT_SEND_THROTTLE", "put `CCT_SEND_THROTTLE=<value>` in ~/.cct/config"),
        ("CCT_SEND_THROTLE", "unknown key CCT_SEND_THROTLE; did you mean CCT_SEND_THROTTLE"),
        ("CCT_QQQQQQQQ", "unknown key CCT_QQQQQQQQ"),
        ("CCT_ROUTED", "read from the process environment, never from settings"),
        ("CCT_BOXPROXY_ADDR", "cct-boxproxy"),
    ],
)
def test_settings_set_refuses_every_cct_key(tmp_path, key, says):
    cfg = _cfg(tmp_path)
    with pytest.raises(CctError) as e:
        settings.command(cfg, ["set", key, "1"])
    assert e.value.exit_code == EXIT_USAGE
    assert says in str(e.value)
    assert settings.rows(cfg) == []


def test_settings_shows_an_old_cct_row_as_ignored(tmp_path, capsys):
    cfg = _cfg(tmp_path)
    settings.set_value(cfg, "global", "", "CCT_SEND_THROTTLE", "6")
    assert settings.command(cfg, ["get", "CCT_SEND_THROTTLE"]) == 0
    assert "profile key" in capsys.readouterr().out
    assert settings.command(cfg, ["ls"]) == 0
    assert "profile key" in capsys.readouterr().out


def test_theme_is_a_profile_key(tmp_path, capsys):
    profile = tmp_path / "config"
    profile.write_text("CCT_THEME=dark\n")
    _cfg(tmp_path, CCT_PROFILE=str(profile))
    assert "CCT_THEME" in _KNOWN_PROFILE_KEYS
    assert "unknown key" not in capsys.readouterr().err
