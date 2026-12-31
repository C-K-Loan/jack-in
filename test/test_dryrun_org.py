"""DRYRUN (org): `--dry-run` on the writing org verbs says what would happen, writes nothing."""

from __future__ import annotations

import pytest

from cct.config import Config


@pytest.fixture
def cfg(tmp_path):
    return Config.from_env(
        {"HOME": str(tmp_path), "CCT_TEST_MODE": "1", "CCT_DIR": str(tmp_path / ".cct")}
    )


@pytest.mark.parametrize(
    "argv",
    [
        ["set-mission", "o", "text"],
        ["set-folder", "o", "/tmp/x"],
        ["set-net", "o", "none"],
        ["set-limits", "o", "mem=8G"],
        ["add-fleet", "o", "f"],
        ["move-fleet", "f", "o"],
        ["remove-fleet", "f"],
        ["add", "o"],
        ["rm", "o"],
    ],
)
def test_dry_org_org_dry_run_writes_nothing(cfg, monkeypatch, capsys, argv):
    from cct import dbcli, orgs

    writes = []
    monkeypatch.setattr(orgs, "write_ops", lambda *a, **k: writes.append("write_ops"))
    monkeypatch.setattr(orgs, "add_fleet", lambda *a, **k: writes.append("add_fleet"))
    monkeypatch.setattr(dbcli, "_org_write", lambda *a, **k: writes.append("_org_write"))
    assert dbcli.cmd_org(cfg, [*argv, "--dry-run"]) == 0
    assert writes == []
    out = capsys.readouterr().out
    assert f"cct org {argv[0]}: would run with" in out and "nothing written" in out
