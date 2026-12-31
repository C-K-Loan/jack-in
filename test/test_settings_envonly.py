"""Env-only keys (registry tier `env-only`): `cct settings set` refuses them at every scope."""

import json

import pytest
from test_isolation import _cfg

from cct import knownkeys, orgs, settings
from cct.errors import CctError

SCOPES = [[], ["--global"], ["--org", "acme"], ["--fleet", "f1"]]
UNC = "CCT_SANDBOX_PROXY"


def test_eo_01_registry_marks_every_daemon_read_key():
    marked = knownkeys.ENV_ONLY
    assert marked <= set(knownkeys.KNOWN_KEYS)
    assert {k for k in knownkeys.KNOWN_KEYS if k.startswith("CCT_SANDBOX_PROXY")} <= marked
    assert {k for k in knownkeys.KNOWN_KEYS if k.startswith("CCT_BOXPROXY_")} <= marked
    assert len(marked) == 10
    assert knownkeys.KNOWN_KEYS["CCT_SANDBOX_MODEL"][0] == "profile"  # read by the cct CLI itself


@pytest.mark.parametrize("scope", SCOPES)
def test_eo_02_set_is_refused_at_every_scope_with_a_hint(tmp_path, scope):
    cfg = _cfg(tmp_path)
    orgs.add_org_file(cfg, "acme")
    with pytest.raises(CctError) as e:
        settings.command(cfg, [*scope, "set", UNC, "5"])
    msg = str(e.value)
    assert e.value.exit_code != 0 and "\n" not in msg
    assert UNC in msg and "cct-boxproxy.service.d/*.conf" in msg and f"Environment={UNC}=" in msg
    assert settings.rows(cfg) == []  # nothing written


def test_eo_03_boxproxy_hint_and_unit_less_fallback(monkeypatch):
    assert "cct-boxproxy.service.d" in settings.env_only_hint("CCT_BOXPROXY_SSH")
    monkeypatch.setattr(knownkeys, "ENV_ONLY", knownkeys.ENV_ONLY | {"CCT_X_DAEMON"})
    assert "process environment of its daemon" in settings.env_only_hint("CCT_X_DAEMON")
    assert settings.env_only_hint("CCT_SANDBOX_MODEL") == ""
    assert settings.env_only_hint("not-a-cct-key") == ""


def test_eo_04_normal_keys_still_set_and_get(tmp_path, capsys):
    cfg = _cfg(tmp_path)
    assert settings.command(cfg, ["set", "model", "x"]) == 0
    capsys.readouterr()
    assert settings.command(cfg, ["get", "model"]) == 0
    assert json.loads(capsys.readouterr().out) == "x"
    assert settings.command(cfg, ["ls"]) == 0
    (row,) = json.loads(capsys.readouterr().out)
    assert row["value"] == "x" and "ignored" not in row


def test_eo_05_a_row_stored_earlier_is_shown_ignored_and_kept(tmp_path, capsys):
    cfg = _cfg(tmp_path)
    settings.set_value(cfg, "global", "", UNC, "5")  # stored before the refusal existed
    settings.set_value(cfg, "global", "", "model", "x")
    assert settings.command(cfg, ["get", UNC]) == 0
    got = json.loads(capsys.readouterr().out)
    assert got["value"] == "5" and "cct-boxproxy" in got["ignored"]
    assert settings.command(cfg, ["ls"]) == 0
    rows = {r["key"]: r for r in json.loads(capsys.readouterr().out)}
    assert "cct-boxproxy" in rows[UNC]["ignored"] and "ignored" not in rows["model"]
    assert {r["key"] for r in settings.rows(cfg)} == {UNC, "model"}  # stored rows untouched
    assert "ignored" not in settings.rows(cfg)[0]


def test_eo_limit_family_is_env_only_for_every_verb(tmp_path):
    cfg = _cfg(tmp_path)
    with pytest.raises(CctError, match=r"cct-boxproxy\.service\.d"):
        settings.command(cfg, ["set", "CCT_BOXPROXY_LIMIT_INSTALL", "20/3600"])
    assert settings.env_only_hint("CCT_BOXPROXY_LIMIT_INSTALL").startswith(
        "CCT_BOXPROXY_LIMIT_INSTALL is read"
    )
    assert settings.env_only_hint("CCT_SOMETHING_ELSE") == ""
