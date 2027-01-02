"""The plugin manifest (plugin.json): schema, check, loader refusal, `cct plugins`, deploy note."""

from __future__ import annotations

import io
import json
import os
import re
import stat
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from cct import cli as cli_mod
from cct import (
    commands,
    initcmd,
    names,
    pluginmanifest,
    plugins,
    proxyshared,
    secretprov,
)
from cct.config import Config
from cct.errors import CctError

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import build_pyz  # noqa: E402
import plugin_deploy_note as deploy  # noqa: E402

REPO_NAMES = sorted(p.parent.name for p in (ROOT / "plugins").glob("*/__init__.py"))

CODE = """PLUGIN = {{"name": "{name}", "version": "1", "verbs": ["{name}-verb"]}}
def register(api):
    pass
"""


@pytest.fixture(autouse=True)
def _clean(monkeypatch, tmp_path):
    monkeypatch.setattr(plugins, "_REPO_PLUGINS", tmp_path / "repo-plugins")
    monkeypatch.setattr(plugins, "DOCTOR_CHECKS", {})
    yield
    for mod in [k for k in sys.modules if k.startswith("cct_plugin_")]:
        del sys.modules[mod]
    plugins._loaded.clear()
    plugins._warned.clear()
    plugins._refused.clear()


def _manifest(name="p1", **requires):
    req = {"python": {"stdlib": True}, "host": {"os": ["linux", "macos"]}, **requires}
    return {"name": name, "version": "1", "description": f"the {name} plugin", "requires": req}


def _cfg(tmp_path, enabled="", **env):
    base = {"HOME": str(tmp_path), "CCT_DIR": str(tmp_path / ".cct"), "PATH": "/nonexistent"}
    return Config.from_env({**base, "CCT_PLUGINS": enabled, "CCT_TEST_MODE": "1", **env})


def _install(tmp_path, name="p1", man=None, code=None):
    d = tmp_path / ".cct" / "plugins" / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "__init__.py").write_text(code or CODE.format(name=name))
    if man != "none":
        text = man if isinstance(man, str) else json.dumps(man or _manifest(name))
        (d / "plugin.json").write_text(text)
    return d


# ── every plugin in the tree ───────────────────────────────────────────────


def test_the_tree_has_the_expected_plugins():
    assert {"devices", "fetch", "home", "sbie"} <= set(REPO_NAMES)


@pytest.mark.parametrize("name", REPO_NAMES)
def test_every_plugin_manifest_agrees_with_its_code(name):
    d = ROOT / "plugins" / name
    man = pluginmanifest.load(d)
    code = plugins.read_manifest(d)
    assert (man["name"], man["version"]) == (code["name"], code["version"])
    config = {c["key"] for c in man["requires"].get("config", [])}
    assert {k for k, _, _ in code.get("keys", [])} <= config
    read = set()
    for src in d.glob("*.py"):
        read |= set(re.findall(r"""["'](CCT_[A-Z0-9_]+)["']""", src.read_text(encoding="utf-8")))
    # not profile keys: where cct lives, where its profile file lives, and the sender pin a child
    # env carries (cct/config.py)
    assert read - {"CCT_DIR", "CCT_PROFILE", "CCT_SEND_ORIGIN"} <= config
    for net in man["requires"].get("network", []):
        assert net["scope"] in ("loopback", "tailnet") or net["kind"] == "outbound"


def test_manifest_defaults_match_the_code():
    def defaults(name):
        man = pluginmanifest.load(ROOT / "plugins" / name)
        return {c["key"]: c["default"] for c in man["requires"]["config"]}

    sbie = defaults("sbie")
    assert sbie["CCT_SANDBOX_PROXY"] == proxyshared.DEFAULT_ADDR
    assert sbie["CCT_SANDBOX_VISION_MODEL"] == proxyshared.DEFAULT_VISION_MODEL
    assert sbie["CCT_BOXPROXY_ADDR"] == proxyshared.BOXPROXY_DEFAULT_ADDR
    assert defaults("fetch")["CCT_SANDBOX_FETCH_KEY"] == "sandbox_fetch_token"


def test_the_zipapp_carries_the_schema(tmp_path):
    pyz = build_pyz.build(ROOT / "cct", tmp_path / "cct.pyz")
    with zipfile.ZipFile(pyz) as zf:
        assert "cct/plugin.schema.json" in zf.namelist()


# ── load and validate ──────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("change", "field"),
    [
        (lambda m: m.pop("description"), "field description: missing"),
        (lambda m: m.update(extra=1), "field extra: unknown field"),
        (lambda m: m.update(version=""), "field version: must not be empty"),
        (lambda m: m.update(version=1), "field version: must be string"),
        (lambda m: m.update(name="../x"), "field name: does not match"),
        (lambda m: m.update(name="other"), "field name: must equal"),
        (lambda m: m["requires"].update(python={}), "field requires.python: needs exactly one"),
        (
            lambda m: m["requires"].update(python={"stdlib": True, "venv": "CCT_X"}),
            "field requires.python: needs exactly one",
        ),
        (
            lambda m: m["requires"].update(python={"stdlib": False}),
            "field requires.python.stdlib: must be one of true",
        ),
        (
            lambda m: m["requires"].update(binaries=[{"name": "ssh"}]),
            "field requires.binaries[0].hard: missing",
        ),
        (
            lambda m: m["requires"].update(config=[{"key": "CCT_X", "default": 3}]),
            "field requires.config[0].default: must be string or null",
        ),
    ],
)
def test_a_bad_manifest_names_the_file_and_the_field(tmp_path, change, field):
    man = _manifest()
    change(man)
    d = _install(tmp_path, man=man)
    with pytest.raises(pluginmanifest.ManifestError) as e:
        pluginmanifest.load(d)
    assert str(d / "plugin.json") in str(e.value) and field in str(e.value)


def test_top_level_type_missing_unreadable_and_escaping_files(tmp_path):
    cases = {"[]": "field (top level): must be object", "{": "not readable JSON", "none": "missing"}
    for text, why in cases.items():
        d = _install(tmp_path, man=text)
        with pytest.raises(pluginmanifest.ManifestError, match=re.escape(why)):
            pluginmanifest.load(d)
        (d / "plugin.json").unlink(missing_ok=True)
    outside = tmp_path / "outside.json"
    outside.write_text(json.dumps(_manifest()))
    os.symlink(outside, d / "plugin.json")
    with pytest.raises(pluginmanifest.ManifestError, match="outside the plugin dir"):
        pluginmanifest.load(d)


# ── check ──────────────────────────────────────────────────────────────────


def _statuses(man, env, enabled=(), platform="linux"):
    cct_dir = os.path.join(env["HOME"], ".cct")
    rows = pluginmanifest.check(man, env, cct_dir, enabled, platform)
    return {(r.kind, r.name): r.status for r in rows}


def test_check_reports_every_kind(tmp_path):
    bindir = tmp_path / "venv" / "bin"
    bindir.mkdir(parents=True)
    for exe in ("python", "tool"):
        (bindir / exe).write_text("#!/bin/sh\n")
        (bindir / exe).chmod(0o755)
    (tmp_path / "tokenfile").write_text("x")
    unit_dir = tmp_path / ".config" / "systemd" / "user"
    unit_dir.mkdir(parents=True)
    (unit_dir / "a.service").write_text("")
    man = _manifest(
        python={"venv": "CCT_P1_VENV"},
        depends_on=["base"],
        conflicts=["rival"],
        binaries=[{"name": "tool", "hard": True}, {"name": "absent", "hard": False}],
        credentials=[
            {"name": "SET_TOKEN", "from": "env", "hard": False},
            {"name": "NO_TOKEN", "from": "env", "hard": False},
            {"name": "tokenfile", "from": "file", "hard": False},
            {"name": "nofile", "from": "file", "hard": False},
        ],
        config=[
            {"key": "CCT_P1_SET", "default": None, "required": True},
            {"key": "CCT_P1_DEF", "default": "1"},
            {"key": "CCT_P1_OPT", "default": None},
            {"key": "CCT_P1_REQ", "default": None, "required": True, "hard": True},
        ],
        units=[
            {"name": "a.service", "scope": "user", "fix": "install a", "hard": False},
            {"name": "cct-no-such-unit.service", "scope": "system", "fix": "x", "hard": False},
        ],
        network=[{"kind": "listen", "address": "127.0.0.1:1", "scope": "loopback"}],
        privileges=[{"who": "sudo", "step": "do it"}],
    )
    man["unverified"] = ["a thing"]
    assert pluginmanifest.validate(man, pluginmanifest._schema()) == ""
    env = {
        "HOME": str(tmp_path),
        "PATH": str(bindir),
        "CCT_P1_VENV": str(tmp_path / "venv"),
        "SET_TOKEN": "v",
        "CCT_P1_SET": "v",
    }
    got = _statuses(man, env, enabled=["base"])
    assert got == {
        ("os", "linux, macos"): "PASS",
        ("python", "CCT_P1_VENV"): "PASS",
        ("depends_on", "base"): "PASS",
        ("conflicts", "rival"): "PASS",
        ("binary", "tool"): "PASS",
        ("binary", "absent"): "MISSING",
        ("credential", "SET_TOKEN"): "PASS",
        ("credential", "NO_TOKEN"): "MISSING",
        ("credential", "tokenfile"): "PASS",
        ("credential", "nofile"): "MISSING",
        ("config", "CCT_P1_SET"): "PASS",
        ("config", "CCT_P1_DEF"): "PASS",
        ("config", "CCT_P1_OPT"): "PASS",
        ("config", "CCT_P1_REQ"): "MISSING",
        ("unit", "a.service"): "PASS",
        ("unit", "cct-no-such-unit.service"): "MISSING",
        ("network", "listen 127.0.0.1:1 (loopback)"): "UNKNOWN",
        ("privilege", "sudo"): "UNKNOWN",
        ("unverified", "note"): "UNKNOWN",
    }
    # the other side of venv, depends_on, conflicts and the os
    bad = _statuses(man, {"HOME": str(tmp_path)}, enabled=["rival"], platform="sunos5")
    for key in (("os", "linux, macos"), ("python", "CCT_P1_VENV"), ("depends_on", "base")):
        assert bad[key] == "MISSING"
    assert bad[("conflicts", "rival")] == "MISSING"


def test_secret_presence_by_every_route_and_never_a_value(tmp_path):
    man = _manifest(
        credentials=[{"name": "tok", "from": "secret-provider", "config": "CCT_P1_K", "hard": True}]
    )
    key = ("credential", "tok")
    env = {"HOME": str(tmp_path), "CCT_P1_K": "box/key"}
    assert _statuses(man, env)[key] == "MISSING"
    assert _statuses(man, {**env, secretprov.env_name("box/key"): "v3ry"})[key] == "PASS"
    secret = tmp_path / ".cct" / "secrets" / "box" / "key"
    secret.parent.mkdir(parents=True)
    secret.write_text("v3ry")
    secret.chmod(0o644)
    assert _statuses(man, env)[key] == "MISSING"  # the provider would refuse this file
    secret.chmod(stat.S_IRUSR | stat.S_IWUSR)
    assert _statuses(man, env)[key] == "PASS"
    marker = tmp_path / "ran"
    env["CCT_SECRET_CMD"] = f"touch {marker}"
    rows = pluginmanifest.check(man, env, str(tmp_path / ".cct"), [], "linux")
    assert _statuses(man, env)[key] == "UNKNOWN" and not marker.exists()
    assert "v3ry" not in repr(rows)


def test_a_soft_venv_may_name_the_python_itself(tmp_path):
    exe = tmp_path / "python"
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)
    man = _manifest(python={"venv": "CCT_P1_PY", "hard": False})
    man["requires"]["credentials"] = [{"name": "login", "from": "external", "hard": False}]
    env = {"HOME": str(tmp_path), "CCT_P1_PY": str(exe)}
    assert _statuses(man, env)[("python", "CCT_P1_PY")] == "PASS"
    assert _statuses(man, env)[("credential", "login")] == "UNKNOWN"
    rows = pluginmanifest.check(man, {"HOME": str(tmp_path)}, str(tmp_path), [], "linux")
    assert pluginmanifest.blockers(rows) == []
    assert pluginmanifest.keys(man) == {"CCT_P1_PY"}


def test_a_plugins_own_profile_key_counts(tmp_path):
    man = _manifest(config=[{"key": "CCT_P1_OWN", "default": None, "required": True, "hard": True}])
    _install(tmp_path, man=man)
    (tmp_path / ".cct" / "config").write_text("CCT_P1_OWN=yes\n")
    assert plugins.load(_cfg(tmp_path, "p1")) == ["p1"]


# ── hostile manifests and mistakes (security review of #1397) ──────────────


def _cred(**fields):
    cred = {"name": "tok", "from": "secret-provider", "hard": False, **fields}
    return _manifest(credentials=[cred])


@pytest.mark.parametrize("how", ["absent", "secret-cmd"])
def test_a_key_pasted_where_its_name_belongs_is_never_printed(tmp_path, capsys, how):
    _install(tmp_path, man=_cred(config="CCT_SANDBOX_KEY"))
    extra = {"CCT_SECRET_CMD": "true"} if how == "secret-cmd" else {}
    cfg = _cfg(tmp_path, "p1", CCT_SANDBOX_KEY="S3CRET-value", **extra)
    plugins.load(cfg)
    plugins.command(cfg, ["check", "p1"])
    plugins.command(cfg, ["check", "p1", "--json"])
    initcmd.doctor(cfg, [], sys.stdout)
    out, err = capsys.readouterr()
    assert "S3CRET" not in (out + err).upper()
    assert "renamed by CCT_SANDBOX_KEY" in out


def test_a_credential_config_may_not_name_a_secret_variable(tmp_path, capsys):
    _install(tmp_path, man=_cred(config="CCT_SECRET_X"))
    cfg = _cfg(tmp_path, "p1", CCT_SECRET_X="S3CRET-value")  # noqa: S106 -- made up
    assert plugins.load(cfg) == []
    assert plugins.command(cfg, ["check", "p1"]) == 1
    assert plugins.command(cfg, ["check", "p1", "--json"]) == 1
    out, err = capsys.readouterr()
    assert "S3CRET" not in (out + err).upper()
    assert "field requires.credentials[0].config: does not match" in err


_HOSTILE = {
    "deep nesting": ("[" * 200_000, "not readable JSON"),
    "too big": (" " * (pluginmanifest.MAX_BYTES + 1), "larger than"),
    "NUL in a secret name": (_cred(name="a\0b"), "requires.credentials[0].name: has a control"),
    "escape codes": ({**_manifest(), "description": "x\x1b[2J\nplugin evil"}, "description: has a"),
    "lone surrogate": ({**_manifest(), "description": "\ud800"}, "description: has a control"),
    "right-to-left override": ({**_manifest(), "description": "a\u202eb"}, "description: has a"),
    "zero width": ({**_manifest(), "description": "a\u200bb"}, "an invisible character"),
    "token as a key": ({**_manifest(), "A1b2" * 10: 1}, "field (an odd name): unknown field"),
    "typo": ({**_manifest(), "descripton": "x"}, "field descripton: unknown field"),
    "bad unknown key": ({**_manifest(), "x\x1b[2J": 1}, "field (an odd name): unknown field"),
    "absolute file": (_cred(name="/etc/hostname", **{"from": "file"}), "relative to HOME"),
    "dotdot file": (_cred(name="a/../../b", **{"from": "file"}), "relative to HOME"),
    "fifo": (None, "not a regular file"),
}


@pytest.mark.parametrize("case", sorted(_HOSTILE))
def test_a_hostile_manifest_is_one_line_and_a_skipped_plugin(tmp_path, capsys, case):
    body, why = _HOSTILE[case]
    d = _install(tmp_path, man="none")
    if body is None:
        os.mkfifo(d / "plugin.json")
    else:
        text = body if isinstance(body, str) else json.dumps(body)
        (d / "plugin.json").write_text(text)
    _install(tmp_path, "good")
    cfg = _cfg(tmp_path, "p1,good")
    assert plugins.load(cfg) == ["good"]
    assert plugins.command(cfg, []) == 0
    assert plugins.command(cfg, ["check", "p1"]) == 1
    out, err = capsys.readouterr()
    assert len(err.splitlines()) == 1 and why in err
    assert why in out and "\x1b" not in out + err


@pytest.mark.parametrize("case", ["fifo", "too big"])
def test_an_init_that_is_no_small_regular_file_is_refused_without_blocking(tmp_path, case):
    d = _install(tmp_path)
    (d / "__init__.py").unlink()
    if case == "fifo":
        os.mkfifo(d / "__init__.py")
    else:
        (d / "__init__.py").write_text(" " * (pluginmanifest.MAX_BYTES + 1))
    with pytest.raises(CctError, match=r"not a regular file|larger than"):
        plugins.read_manifest(d)


# ── the loader ─────────────────────────────────────────────────────────────


def test_a_bad_manifest_is_refused_with_one_line_and_the_rest_load(tmp_path, capsys):
    _install(tmp_path, "nofile", man="none")
    _install(tmp_path, "drift", man={**_manifest("drift"), "version": "2"})
    _install(tmp_path, "good")
    cfg = _cfg(tmp_path, "nofile,drift,good")
    assert plugins.load(cfg) == ["good"]
    assert plugins.load(cfg) == []  # said once
    err = capsys.readouterr().err.splitlines()
    assert len(err) == 2
    assert "nofile/plugin.json: missing" in err[0]
    assert "drift/plugin.json: field version: does not match PLUGIN" in err[1]
    assert "cct_plugin_nofile" not in sys.modules


def test_a_missing_hard_requirement_refuses_with_the_fix_and_soft_warns(tmp_path, capsys):
    hard = _manifest("hard", binaries=[{"name": "nope", "hard": True}])
    soft = _manifest("soft", binaries=[{"name": "nope", "hard": False}])
    _install(tmp_path, "hard", man=hard)
    _install(tmp_path, "soft", man=soft)
    cfg = _cfg(tmp_path, "hard,soft")
    assert plugins.load(cfg) == ["soft"]
    err = capsys.readouterr().err
    assert "'hard' (CCT_PLUGINS) refused to load: binary nope is missing. Fix: install" in err
    assert "plugin 'soft': binary nope is missing" in err
    hint = plugins.disabled_verb_hint(cfg, "hard-verb")  # never falls through to spawn
    assert hint is not None and "refused: binary nope" in hint
    assert plugins.disabled_verb_hint(cfg, "soft-verb") is None
    with pytest.raises(CctError, match=r"not loaded .binary nope is missing"):
        plugins.require(cfg, "hard", "this")


# ── cct plugins, cct doctor ────────────────────────────────────────────────


def test_plugins_lists_every_plugin(tmp_path, capsys):
    _install(tmp_path, "on")
    _install(tmp_path, "off")
    _install(tmp_path, "bad", man="none")
    cfg = _cfg(tmp_path, "on,gone")
    assert plugins.command(cfg, []) == 0
    rows = {line.split()[0]: line for line in capsys.readouterr().out.splitlines()}
    assert rows["on"].split()[1:3] == ["enabled", "1"] and "the on plugin" in rows["on"]
    assert rows["off"].split()[1] == "disabled"
    assert "BROKEN: plugin manifest" in rows["bad"]
    assert "NOT FOUND" in rows["gone"]


def test_plugins_check_text_and_json(tmp_path, capsys):
    _install(tmp_path, man=_manifest(binaries=[{"name": "nope", "hard": True}]))
    _install(tmp_path, "ok")
    _install(tmp_path, "bad", man="none")
    assert plugins.command(_cfg(tmp_path), ["check", "p1"]) == 1
    out = capsys.readouterr().out
    assert "plugin p1 1 (disabled)" in out
    assert "MISSING hard binary nope" in out and "fix: install nope" in out
    assert plugins.command(_cfg(tmp_path, "ok"), ["check", "ok", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] and report["enabled"] and report["requirements"][0]["status"] == "PASS"
    assert plugins.command(_cfg(tmp_path), ["check", "bad"]) == 1
    assert "plugin bad: BROKEN" in capsys.readouterr().out
    for argv in (["check"], ["nonsense", "p1"], ["check", "absent"]):
        with pytest.raises(CctError):
            plugins.command(_cfg(tmp_path), argv)


def test_plugins_is_a_registered_verb(tmp_path, capsys):
    assert "plugins" in commands.all_names() and "plugins" in names.RESERVED
    assert cli_mod._DISPATCH["plugins"] == "cmd_plugins"
    assert cli_mod.cmd_plugins(_cfg(tmp_path), []) == 0
    assert capsys.readouterr().out == ""


def test_doctor_shows_one_row_per_enabled_plugin(tmp_path):
    soft = [{"name": "a", "hard": False}, {"name": "b", "hard": False}]
    _install(tmp_path, "fine")
    _install(tmp_path, "two", man=_manifest("two", binaries=soft))
    _install(tmp_path, "stop", man=_manifest("stop", binaries=[{"name": "c", "hard": True}]))
    _install(tmp_path, "off")
    cfg = _cfg(tmp_path, "fine,two,stop,gone,fine")
    rows = {r[0]: r[1:] for r in plugins.doctor_rows(cfg)}
    assert list(rows) == ["plugin fine", "plugin two", "plugin stop", "plugin gone"]
    assert rows["plugin fine"] == (True, "version 1, requirements met", False)
    assert rows["plugin two"][0] is False and rows["plugin two"][2] is False
    assert rows["plugin two"][1].endswith("(+1 more)")
    assert rows["plugin stop"][0] is False and rows["plugin stop"][2] is True
    assert rows["plugin gone"][0] is False and rows["plugin gone"][2] is True
    assert "NOT FOUND" in rows["plugin gone"][1]
    out = io.StringIO()
    initcmd.doctor(cfg, [], out)
    assert "plugin stop" in out.getvalue() and "plugin off" not in out.getvalue()


# ── the deploy note ────────────────────────────────────────────────────────


def _git(repo, *args):
    env = {**os.environ, "HOME": str(repo), "GIT_CONFIG_NOSYSTEM": "1"}
    who = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run(["git", "-C", str(repo), *who, *args], check=True, env=env, capture_output=True)


def _commit(repo, files):
    for path, text in files.items():
        target = repo / path
        if text is None:
            target.unlink()
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text if isinstance(text, str) else json.dumps(text))
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "x")


def test_deploy_note(tmp_path, capsys):
    repo = tmp_path / "r"
    repo.mkdir()
    _git(repo, "init", "-qb", "main")
    gone = {"name": "old", "hard": False}
    _commit(
        repo,
        {
            "plugins/a/__init__.py": "",
            "plugins/a/plugin.json": _manifest("a", binaries=[gone]),
            "plugins/z/plugin.json": _manifest("z"),
            "plugins/back/__init__.py": "",
        },
    )
    _git(repo, "branch", "base")
    assert deploy.note(str(repo), "base") == "Deploy note: no plugin manifest changed."
    changed = _manifest(
        "a",
        credentials=[{"name": "tok", "from": "env", "hard": False}],
        units=[{"name": "a.service", "scope": "user", "fix": "f", "hard": False}],
        network=[{"kind": "listen", "address": "127.0.0.1:9", "scope": "loopback"}],
        depends_on=["new"],
    )
    changed["requires"]["host"] = {"os": ["linux"]}
    _commit(repo, {"plugins/a/plugin.json": changed, "plugins/back/plugin.json": _manifest("back")})
    assert "no CCT_PLUGINS change" in deploy.note(str(repo), "base")
    _commit(
        repo,
        {
            "plugins/new/__init__.py": "",
            "plugins/new/plugin.json": _manifest("new"),
            "plugins/z/plugin.json": None,
        },
    )
    assert deploy.main(["base", "--repo", str(repo)]) == 0
    out = capsys.readouterr().out
    lines = out.splitlines()
    first = "FIRST, before the deploy: add new to CCT_PLUGINS (CCT_PLUGINS=<current>,new)."
    assert lines[1] == first
    for want in (
        "### a 1 (changed)",
        "- credentials: tok (new or changed)",
        "- binaries: old (removed)",
        "- depends_on: new",
        '- host: now {"os": ["linux"]}',
        "- units to restart after the deploy: a.service",
        "- listening ports: 127.0.0.1:9",
        "### back 1 (new manifest)",
        "- drop z from CCT_PLUGINS",
    ):
        assert want in out
    assert deploy.main(["no-such-ref", "--repo", str(repo)]) == 1
    assert deploy.main([]) == 64
    assert "usage" in capsys.readouterr().err


def test_deploy_note_runs_as_a_script():
    done = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "plugin_deploy_note.py")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 64
