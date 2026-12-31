"""`cct engines`: readiness probe (installed, version, login found, why a spawn would fail).

Everything here is local: a stub binary in tmp_path, a throwaway HOME. A found login is a FILE or an
env NAME, never its contents (the stub login files are empty on purpose).
"""

import dataclasses
import json
import os
import pathlib
import stat
from types import SimpleNamespace

from cct import enginecheck


def _bin(path, out="stubcli 9.9.9", rc=0, sleep=0):
    path.write_text(f"#!/bin/sh\nsleep {sleep}\necho '{out}'\nexit {rc}\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return str(path)


def _cfg(tmp_path, env=None):
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    cct_dir = tmp_path / "cct"
    cct_dir.mkdir(exist_ok=True)
    return SimpleNamespace(env=dict(env or {}), home=str(home), cct_dir=str(cct_dir))


def test_ech_01_an_installed_signed_in_engine_is_ready(tmp_path):
    stub = _bin(tmp_path / "pi-stub")
    cfg = _cfg(tmp_path, {"CCT_ENGINE_CMD_PI": stub, "OPENAI_API_KEY": "sk-not-read"})
    r = enginecheck.probe(cfg, "pi")
    assert (r["installed"], r["version"], r["auth"], r["via"]) == (
        True,
        "stubcli 9.9.9",
        "found",
        "$OPENAI_API_KEY",
    )
    assert r["ready"] is True and r["why"] == []
    assert "sk-not-read" not in json.dumps(r)


def test_ech_02_a_missing_binary_says_which_one_and_why(tmp_path):
    cfg = _cfg(tmp_path, {"CCT_ENGINE_CMD_PI": str(tmp_path / "nowhere")})
    r = enginecheck.probe(cfg, "pi")
    assert r["installed"] is False and r["ready"] is False
    assert "not found on PATH" in r["why"][0] and "CCT_ENGINE_CMD_PI" in r["why"][0]


def test_ech_03_no_login_is_named_and_a_login_file_counts(tmp_path):
    cfg = _cfg(tmp_path, {"CCT_ENGINE_CMD_QWEN": _bin(tmp_path / "q")})
    r = enginecheck.probe(cfg, "qwen")
    assert r["auth"] == "none" and r["ready"] is False
    assert any("no login or API key found" in w for w in r["why"])
    login = os.path.join(cfg.home, ".qwen", "oauth_creds.json")
    os.makedirs(os.path.dirname(login))
    open(login, "w").close()
    r = enginecheck.probe(cfg, "qwen")
    assert (r["auth"], r["via"], r["ready"]) == ("found", "~/.qwen/oauth_creds.json", True)


def test_ech_04_an_engine_cct_cannot_judge_reads_unknown_not_failed(tmp_path):
    cfg = _cfg(tmp_path, {"CCT_ENGINE_CMD_AGY": _bin(tmp_path / "a")})
    r = enginecheck.probe(cfg, "agy")
    assert r["auth"] == "unknown" and r["ready"] is True


def test_ech_05_a_failing_version_probe_is_a_reason(tmp_path):
    cfg = _cfg(tmp_path, {"CCT_ENGINE_CMD_AGY": _bin(tmp_path / "a", rc=3)})
    r = enginecheck.probe(cfg, "agy")
    assert r["ready"] is False and "--version' failed" in r["why"][0]


def test_ech_06_a_hung_version_probe_is_capped(tmp_path, monkeypatch):
    monkeypatch.setattr(enginecheck, "VERSION_TIMEOUT_S", 0.3)
    cfg = _cfg(tmp_path, {"CCT_ENGINE_CMD_AGY": _bin(tmp_path / "a", sleep=5)})
    r = enginecheck.probe(cfg, "agy")
    assert r["ready"] is False and r["ms"] < 3000


def test_ech_07_every_probe_leaves_its_latency_in_the_metric_file(tmp_path):
    cfg = _cfg(tmp_path, {"CCT_ENGINE_CMD_PI": _bin(tmp_path / "p")})
    r = enginecheck.probe(cfg, "pi")
    rows = [json.loads(ln) for ln in open(os.path.join(cfg.cct_dir, "engine-probe.jsonl"))]
    assert len(rows) == 1
    assert rows[0]["engine"] == "pi" and rows[0]["ms"] == r["ms"] and rows[0]["installed"] is True
    assert set(rows[0]) == {"ts", "engine", "ms", "installed", "auth"}  # no path, no key name


def test_ech_08_the_list_is_the_real_engines_and_render_has_a_why_column(tmp_path):
    names = enginecheck.listed()
    assert "dummy" not in names and {"claude", "codex", "gemini", "opencode"} <= set(names)
    cfg = _cfg(tmp_path, {"CCT_ENGINE_CMD_PI": str(tmp_path / "nowhere")})
    text = enginecheck.render([enginecheck.probe(cfg, "pi")])
    assert text.splitlines()[0].split()[-1] == "why" and "NO" in text


def test_ech_09_the_verb_lists_json_and_exits_1_for_a_named_engine_that_cannot_spawn(iso):
    stub = _bin(pathlib.Path(iso.state_dir) / "pi-stub")
    env = {"CCT_ENGINE_CMD_PI": stub, "OPENAI_API_KEY": "x"}
    ok = iso.run("engines", "pi", "--json", env=env)
    assert ok.returncode == 0 and json.loads(ok.stdout)[0]["ready"] is True
    bad = iso.run("engines", "qwen", env={"CCT_ENGINE_CMD_QWEN": "/nonexistent/qwen"})
    assert bad.returncode == 1 and "not found on PATH" in bad.stdout
    # every listed engine is stubbed: a real claude/codex/gemini/opencode --version run is 5 s of
    # host-dependent PR gate wall (and says nothing about the verb)
    every = {
        f"CCT_ENGINE_CMD_{n.upper()}": _bin(pathlib.Path(iso.state_dir) / f"{n}-all-stub")
        for n in enginecheck.listed()
    }
    allrows = iso.run("engines", "--json", env={**env, **every})
    assert allrows.returncode == 0 and len(json.loads(allrows.stdout)) == len(enginecheck.listed())
    refused = iso.run("engines", "nope")
    assert refused.returncode != 0 and "usage: cct engines" in refused.stderr


def test_ech_06_the_version_line_is_the_one_a_codex_launch_reads_too(tmp_path):
    stub = _bin(tmp_path / "pi-stub", out="stubcli 1.2.3")
    row = enginecheck.probe(_cfg(tmp_path, {"CCT_ENGINE_CMD_PI": stub}), "pi")
    assert row["version"] == enginecheck.version_line(stub) == "stubcli 1.2.3"


def test_ech_10_claude_settings_alone_read_unknown_a_key_or_credentials_found(tmp_path):
    cfg = _cfg(tmp_path)
    assert enginecheck._auth(cfg, "claude") == ("none", "")
    home = pathlib.Path(cfg.home)
    (home / ".claude.json").write_text("")
    assert enginecheck._auth(cfg, "claude") == ("unknown", "~/.claude.json")
    keyed = _cfg(tmp_path, {"ANTHROPIC_API_KEY": "sk-not-read"})
    assert enginecheck._auth(keyed, "claude") == ("found", "$ANTHROPIC_API_KEY")
    (home / ".claude").mkdir()
    (home / ".claude" / ".credentials.json").write_text("")
    assert enginecheck._auth(cfg, "claude") == ("found", "~/.claude/.credentials.json")


def test_ech_11_installed_starts_nothing_and_skips_unreadable_overrides(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    # opencode's default is an absolute path on a host that has ~/.opencode/bin, past any PATH
    opencode = dataclasses.replace(
        enginecheck.engines.ENGINES["opencode"], binary_default="opencode"
    )
    monkeypatch.setitem(enginecheck.engines.ENGINES, "opencode", opencode)
    ran = tmp_path / "ran"
    stub = tmp_path / "codex"
    stub.write_text(f"#!/bin/sh\n: > {ran}\n")
    stub.chmod(0o755)
    env = {"CCT_ENGINE_CMD_PI": "'unclosed", "CCT_ENGINE_CMD_QWEN": "  "}
    cfg = _cfg(tmp_path, env)
    assert enginecheck.installed(cfg) == [("codex", "none", "")]
    assert not ran.exists() and os.listdir(cfg.cct_dir) == []
