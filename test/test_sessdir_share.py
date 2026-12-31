"""P1 release: the dash and cct share ONE session dir (a fresh box shows its sessions).

cct writes `~/.cct/sessions`; the dash used to read `~/.claude/tmux-sessions` unless
`CCT_MAP_DIR` said otherwise, so a stranger's dash listed nothing. The dash now resolves the
dir as cct/config.py does (`CCT_MAP_DIR`, else `<CCT_DIR>/sessions`, env or profile)."""

import importlib.util
import io
import json
import os
import subprocess
import sys

import pytest

from cct import initcmd, mapping
from cct.config import Config

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DASH_CONFIG = os.path.join(REPO, "dash", "srv", "config.py")


def _resolver():
    spec = importlib.util.spec_from_file_location("_dash_srv_config_t", DASH_CONFIG)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.resolve_map_dir


def _env(home, **extra):
    return {"HOME": str(home), "PATH": os.environ["PATH"], **extra}


def test_sdir_01_fresh_empty_home_cct_writes_dash_once_lists_it(tmp_path):
    home = tmp_path / "home"
    work = home / "work"
    work.mkdir(parents=True)
    env = _env(home)
    cfg = Config.from_env(env)
    mapping.upsert(
        cfg,
        "fresh-box-agent",
        cwd=str(work),
        uuid="aaaaaaaa-0000-4000-8000-000000000001",
        engine="claude",
    )
    assert (home / ".cct" / "sessions" / "fresh-box-agent.json").is_file()
    r = subprocess.run(
        [sys.executable, os.path.join(REPO, "dash", "app.py"), "--once"],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    data = json.loads(r.stdout)
    assert data["map_dir"] == str(home / ".cct" / "sessions")
    assert [row["name"] for row in data["rows"]] == ["fresh-box-agent"]


def test_sdir_02_resolver_follows_cct_precedence(tmp_path):
    resolve = _resolver()
    home = str(tmp_path)
    assert resolve({}, home) == f"{home}/.cct/sessions"
    assert resolve({"CCT_DIR": "/s/cct"}, home) == "/s/cct/sessions"
    assert resolve({"CCT_DIR": "/s/cct", "CCT_MAP_DIR": "/m"}, home) == "/m"
    assert resolve({"CCT_MAP_DIR": "~/maps"}, home) == os.path.expanduser("~/maps")
    assert resolve({"CCT_MAP_DIR": "$HOME/x"}, home) == os.path.expandvars("$HOME/x")
    os.makedirs(tmp_path / ".cct")
    (tmp_path / ".cct" / "config").write_text(
        "# c\nCCT_MAP_DIR=/old\nexport CCT_MAP_DIR='/from/profile'\nCCT_OTHER=1\n"
    )
    assert resolve({}, home) == "/from/profile"
    assert resolve({"CCT_MAP_DIR": "/env/wins"}, home) == "/env/wins"  # env beats the profile
    alt = tmp_path / "alt.cfg"
    alt.write_text("CCT_DIR=/alt\n")
    assert resolve({"CCT_PROFILE": str(alt)}, home) == "/alt/sessions"


def test_sdir_03_resolver_defaults_from_the_process_env(tmp_path, monkeypatch):
    resolve = _resolver()
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CCT_MAP_DIR", raising=False)
    monkeypatch.delenv("CCT_DIR", raising=False)
    monkeypatch.delenv("CCT_PROFILE", raising=False)
    assert resolve() == f"{tmp_path}/.cct/sessions"


@pytest.mark.parametrize("map_dir", ["", "/elsewhere/sessions"])
def test_sdir_04_doctor_warns_only_when_the_two_would_differ(tmp_path, monkeypatch, map_dir):
    cfg = Config.from_env(_env(tmp_path / "home"))
    monkeypatch.setattr(initcmd, "_dash_map_dir", lambda c: map_dir or c.map_dir)
    row = next(r for r in initcmd.checks(cfg) if r[0] == "session dir")
    assert row[1] is (not map_dir) and row[3] is False
    assert ("dash would read" in row[2]) is bool(map_dir)


def test_sdir_05_doctor_agrees_for_a_real_dash_and_skips_without_one(tmp_path, monkeypatch):
    cfg = Config.from_env(_env(tmp_path / "home"))
    assert next(r for r in initcmd.checks(cfg) if r[0] == "session dir")[1] is True
    assert initcmd._dash_map_dir(cfg) == cfg.map_dir
    out = io.StringIO()
    initcmd.doctor(cfg, [], out)
    assert "session dir" in out.getvalue()
    monkeypatch.setattr(initcmd.os.path, "isfile", lambda p: False)
    assert initcmd._dash_map_dir(cfg) is None
    assert not [r for r in initcmd.checks(cfg) if r[0] == "session dir"]
