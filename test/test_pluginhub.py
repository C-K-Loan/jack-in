"""`cct plugin list|info`: read-only, runs no plugin code, shows refused ones by name and reason."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from cct import cli as cli_mod
from cct import commands, names, pluginhub, pluginmanifest, plugins
from cct.config import Config
from cct.errors import EXIT_FAILED, EXIT_USAGE, CctError

ROOT = Path(__file__).resolve().parent.parent
REPO_NAMES = sorted(p.parent.name for p in (ROOT / "plugins").glob("*/__init__.py"))
CODE = "PLUGIN = {{'name': '{name}', 'version': '1'}}\n\ndef register(api):\n    pass\n"
CANARY = "CANARY-text-of-the-file"


@pytest.fixture(autouse=True)
def _box(monkeypatch, tmp_path):
    """Both plugin dirs and the bundle dir are throwaway folders."""
    monkeypatch.setattr(plugins, "_REPO_PLUGINS", tmp_path / "repo" / "plugins")
    monkeypatch.setattr(pluginhub, "_REPO_BUNDLES", tmp_path / "repo" / "bundles")
    yield
    plugins._warned.clear()


def _man(name, **requires):
    req = {"python": {"stdlib": True}, "host": {"os": ["linux", "macos"]}, **requires}
    return {"name": name, "version": "1", "description": f"the {name} plugin", "requires": req}


def _cfg(tmp_path, enabled="", **env):
    base = {"HOME": str(tmp_path), "CCT_DIR": str(tmp_path / ".cct"), "PATH": "/nonexistent"}
    return Config.from_env({**base, "CCT_PLUGINS": enabled, "CCT_TEST_MODE": "1", **env})


def _put(base, name, man=None, code=None):
    d = base / name
    d.mkdir(parents=True, mode=0o755)
    (d / "__init__.py").write_text(code or CODE.format(name=name))
    (d / "plugin.json").write_text(json.dumps(man or _man(name)))
    for p in (base, d, d / "__init__.py", d / "plugin.json"):
        p.chmod(0o755 if p.is_dir() else 0o644)  # whatever the umask: else "group writable"
    return d


def _host(tmp_path, name, man=None, code=None):
    (tmp_path / ".cct").mkdir(mode=0o755, exist_ok=True)
    return _put(tmp_path / ".cct" / "plugins", name, man, code)


def _repo(tmp_path, name, man=None, code=None):
    return _put(tmp_path / "repo" / "plugins", name, man, code)


def _bundle(tmp_path, file, body):
    d = tmp_path / "repo" / "bundles"
    d.mkdir(parents=True, exist_ok=True)
    text = body if isinstance(body, str) else json.dumps(body)
    (d / file).write_text(text)


def _b(name="b1", items=({"plugin": "p1"},), **over):
    base = {"bundle": name, "version": "1", "description": "a list", "visibility": "public"}
    return {**base, "items": list(items), **over}


def _list(cfg, capsys):
    assert pluginhub.command(cfg, ["list", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    return {r["name"]: r for r in data["plugins"]}, {b["name"]: b for b in data["bundles"]}


# ── the verb ───────────────────────────────────────────────────────────────


def test_plugin_is_a_core_verb_no_session_or_plugin_can_take():
    assert "plugin" in commands.all_names() and "plugin" in names.RESERVED
    assert cli_mod._DISPATCH["plugin"] == "cmd_plugin"
    man = {"name": "x", "version": "1", "verbs": ["plugin"]}
    with pytest.raises(CctError, match="is taken"):
        plugins.PluginApi("x", man).add_command(commands.Command("plugin", "INSPECT", "", ""), len)


def test_main_answers_plugin_before_any_plugin_code_or_retrier(tmp_path, monkeypatch, capsys):
    ran = []
    monkeypatch.setattr(cli_mod, "_revive_outbox", lambda *_a: ran.append("outbox"))
    monkeypatch.setattr(plugins, "load", lambda _cfg: ran.append("load"))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CCT_DIR", str(tmp_path / ".cct"))
    monkeypatch.setenv("CCT_PLUGINS", "boom")
    monkeypatch.delenv("CCT_PROFILE", raising=False)
    _repo(tmp_path, "boom", code=CODE.format(name="boom") + "raise RuntimeError('ran')\n")
    assert cli_mod.main(["plugin", "list"]) == 0
    assert "boom" in capsys.readouterr().out and ran == []
    assert "cct_plugin_boom" not in sys.modules
    assert cli_mod.main(["plugins"]) == 0  # every other verb starts as before
    assert ran == ["outbox", "load"]


@pytest.mark.parametrize("argv", [[], ["info"], ["nope"], ["list", "x"], ["info", "a", "b"]])
def test_usage(tmp_path, argv):
    with pytest.raises(CctError, match="usage: cct plugin") as e:
        pluginhub.command(_cfg(tmp_path), argv)
    assert e.value.exit_code == EXIT_USAGE


@pytest.mark.parametrize("name", ["../x", "a/b", "a\u202eb", "\x1b[2J", ""])
def test_info_never_makes_a_path_of_a_bad_name_and_prints_it_escaped(tmp_path, monkeypatch, name):
    asked = []
    monkeypatch.setattr(plugins, "placed", asked.append)
    with pytest.raises(CctError, match="is not a plugin or bundle name") as e:
        pluginhub.command(_cfg(tmp_path), ["info", name])
    assert asked == [] and ascii(name) in str(e.value)


def test_info_of_an_unknown_name(tmp_path):
    with pytest.raises(CctError, match="no plugin or bundle 'nope'"):
        pluginhub.command(_cfg(tmp_path), ["info", "nope"])


# ── nothing is looked up, run or written ───────────────────────────────────


def test_every_repo_plugin_is_shown_without_a_check_a_secret_or_a_process(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.setattr(plugins, "_REPO_PLUGINS", ROOT / "plugins")
    monkeypatch.setattr(pluginhub, "_REPO_BUNDLES", ROOT / "bundles")
    used = []
    for mod, fn in (
        (pluginmanifest, "check"),
        (pluginmanifest, "_secret"),
        (plugins, "_rows"),
        (plugins, "_import_plugin"),
        (os, "fork"),
    ):
        monkeypatch.setattr(mod, fn, lambda *_a, _fn=fn, **_k: used.append(_fn))
    monkeypatch.setattr("subprocess.Popen", lambda *_a, **_k: used.append("Popen"))
    monkeypatch.setattr("socket.socket", lambda *_a, **_k: used.append("socket"))
    cfg = _cfg(tmp_path, ",".join(REPO_NAMES))
    before = sorted(tmp_path.rglob("*"))
    rows, lists = _list(cfg, capsys)
    assert sorted(rows) == REPO_NAMES and not [r for r in rows.values() if "refused" in r]
    assert not [b for b in lists.values() if "refused" in b]
    for name in REPO_NAMES + sorted(lists):
        assert pluginhub.command(cfg, ["info", name]) == 0
        out = capsys.readouterr().out
        assert name in out and "REFUSED" not in out
    assert pluginhub.command(cfg, ["list"]) == 0
    assert used == [] and sorted(tmp_path.rglob("*")) == before


def test_a_setting_is_set_or_not_and_its_value_never_shows(tmp_path, capsys):
    settings = [
        {"key": "CCT_PLUGIN_P1_ENV", "default": None},
        {"key": "CCT_PLUGIN_P1_FILE", "default": None, "required": True},
        {"key": "CCT_PLUGIN_P1_BLANK", "default": "dflt", "what": "a thing"},
    ]
    cred = {"name": "p1_token", "from": "secret-provider", "config": "CCT_PLUGIN_P1_ENV"}
    _repo(tmp_path, "p1", _man("p1", config=settings, credentials=[{**cred, "hard": True}]))
    profile = tmp_path / "profile"
    profile.write_text("CCT_PLUGIN_P1_FILE=value-in-profile\n")
    cfg = _cfg(tmp_path, CCT_PROFILE=str(profile), CCT_PLUGIN_P1_ENV="value-in-env")
    rows, _ = _list(cfg, capsys)
    assert [s["set"] for s in rows["p1"]["settings"]] == [True, True, False]
    assert pluginhub.command(cfg, ["info", "p1"]) == 0
    out = capsys.readouterr().out
    assert "CCT_PLUGIN_P1_ENV (optional, set, no default)" in out
    assert "CCT_PLUGIN_P1_FILE (required, set, no default)" in out
    assert "CCT_PLUGIN_P1_BLANK (optional, not set, default dflt): a thing" in out
    assert "p1_token (required, from secret-provider, CCT_PLUGIN_P1_ENV can rename it" in out
    assert "value-in" not in out + json.dumps(rows)


def test_info_shows_every_kind_of_declaration(tmp_path, capsys):
    man = _man(
        "p1",
        python={"venv": "CCT_PLUGIN_P1_PY"},
        host={"os": ["linux"], "note": "one host"},
        credentials=[{"name": "tok", "from": "env", "hard": False}],
        network=[{"kind": "listen", "address": "127.0.0.1:1", "scope": "loopback"}],
        units=[{"name": "u.service", "scope": "user", "fix": "f", "hard": False}],
        privileges=[{"who": "root", "step": "do it"}],
        binaries=[{"name": "tool", "hard": True}],
        depends_on=["p2"],
        conflicts=["p3"],
    )
    _repo(tmp_path, "p1", {**man, "unverified": ["a doubt"]})
    assert pluginhub.command(_cfg(tmp_path, "p1"), ["info", "p1"]) == 0
    out = capsys.readouterr().out
    for text in (
        "tier            optional",
        "enabled (named in CCT_PLUGINS for this call; it does not say loaded or approved)",
        "does not cover the plugin's code",
        "tok (optional, from env; not looked up)",
        "listen 127.0.0.1:1 (loopback)",
        "u.service (optional, user)",
        "root: do it",
        "tool (required)",
        "a venv named by CCT_PLUGIN_P1_PY (required)",
        "linux (one host)",
        "needs plugin    p2",
        "conflicts       p3",
        "unverified      a doubt",
    ):
        assert text in out


def test_the_digest_is_of_the_manifest_file_and_the_tier_is_cores(tmp_path, capsys):
    import hashlib

    d = _repo(tmp_path, "sbie")
    _repo(tmp_path, "plain")
    rows, _ = _list(_cfg(tmp_path), capsys)
    want = hashlib.sha256((d / "plugin.json").read_bytes()).hexdigest()
    assert rows["sbie"]["manifest_sha256"] == want
    assert (rows["sbie"]["tier"], rows["plain"]["tier"]) == ("security", "optional")


# ── refused plugins ────────────────────────────────────────────────────────


def _refused(cfg, capsys, name, why):
    """Refused in the list, in info (rc) and in `cct plugins`, by name and reason only."""
    rows, _ = _list(cfg, capsys)
    assert set(rows[name]) == {"name", "refused"} and why in rows[name]["refused"]
    assert pluginhub.command(cfg, ["list"]) == 0
    assert pluginhub.command(cfg, ["info", name]) == EXIT_FAILED
    assert plugins.command(cfg, []) == 0
    out = capsys.readouterr().out
    assert out.count(why) >= 3 and CANARY not in out + json.dumps(rows) and "\x1b" not in out


def test_a_second_copy_of_a_security_plugin_is_refused_not_shown(tmp_path, capsys):
    _repo(tmp_path, "sbie")
    _host(tmp_path, "sbie", {**_man("sbie"), "description": CANARY})
    _refused(_cfg(tmp_path), capsys, "sbie", "is a security plugin and loads only from")


def test_a_link_out_of_the_plugin_dir_stays_visible(tmp_path, capsys):
    away = _put(tmp_path / "away", "p1", {**_man("p1"), "description": CANARY})
    base = tmp_path / "repo" / "plugins"
    base.mkdir(parents=True)
    (base / "p1").symlink_to(away)
    (base / "gone").symlink_to(tmp_path / "nowhere")
    (base / "README").write_text("not a plugin\n")
    (base / "empty").mkdir()
    cfg = _cfg(tmp_path)
    _refused(cfg, capsys, "p1", "OUTSIDE the allowlisted plugin dir")
    _refused(cfg, capsys, "gone", "cannot be read")
    assert sorted(_list(cfg, capsys)[0]) == ["gone", "p1"]


def test_a_folder_others_can_write_a_bad_manifest_and_an_absent_name(tmp_path, capsys):
    _host(tmp_path, "open", {**_man("open"), "description": CANARY}).chmod(0o777)
    _repo(tmp_path, "bad", {**_man("bad"), "description": CANARY, "x\x1b[2J" + CANARY * 9: 1})
    _repo(tmp_path, "drift", {**_man("drift"), "version": "2", "description": CANARY})
    cfg = _cfg(tmp_path, "gone")
    _refused(cfg, capsys, "open", "group or world writable")
    _refused(cfg, capsys, "drift", "does not match PLUGIN")
    rows, _ = _list(cfg, capsys)
    assert "unknown field" in rows["bad"]["refused"] and len(rows["bad"]["refused"]) < 400
    assert "named in CCT_PLUGINS, but not found" in rows["gone"]["refused"]


def test_an_odd_folder_name_is_one_escaped_warning(tmp_path, capsys):
    _repo(tmp_path, "ok")
    _repo(tmp_path, "a\u202eb", _man("ok"))
    rows, _ = _list(_cfg(tmp_path), capsys)
    plugins._warned.clear()
    assert pluginhub.command(_cfg(tmp_path), ["list"]) == 0
    assert sorted(rows) == ["ok"]
    assert "bad name, not listed: 'a\\u202eb'" in capsys.readouterr().err


# ── bundles ────────────────────────────────────────────────────────────────


def test_a_bundle_lists_its_members_and_where_each_stands(tmp_path, capsys):
    _repo(tmp_path, "p1")
    _repo(tmp_path, "sbie")
    _host(tmp_path, "sbie")
    items = [{"plugin": "p1"}, {"plugin": "sbie", "optional": True}, {"plugin": "nope"}]
    _bundle(tmp_path, "b1.json", _b(items=items))
    _bundle(tmp_path, "README.md", "not a bundle")
    cfg = _cfg(tmp_path, "p1")
    members = _list(cfg, capsys)[1]["b1"]["members"]
    assert [(m["plugin"], m["tier"], m["enabled"], m["state"]) for m in members] == [
        ("p1", "optional", True, "found"),
        ("sbie", "security", False, "refused"),
        ("nope", "optional", False, "not found"),
    ]
    assert pluginhub.command(cfg, ["list"]) == 0
    assert "p1, sbie (optional), nope  a list" in capsys.readouterr().out
    assert pluginhub.command(cfg, ["info", "b1", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["members"] == members
    assert pluginhub.command(cfg, ["info", "b1"]) == 0
    assert "nothing is installed or enabled by it" in capsys.readouterr().out


_PRIVATE = {k: v for k, v in _b(description=CANARY).items() if k != "visibility"}
_BAD = {
    "private": (_b(visibility="private", description=CANARY), "is not public"),
    "no visibility": (_PRIVATE, "is not public"),
    "an app item": (_b(items=[{"plugin": "p1", "app": CANARY}]), "items[0].app: unknown field"),
    "a hidden character": (_b(description="a\u202e" + CANARY), "an invisible character"),
    "another name": (_b("b2", description=CANARY), "must equal the file name"),
    "no members": (_b(items=[], description=CANARY), "at least one plugin"),
    "twice": (_b(items=[{"plugin": "p1"}] * 2, description=CANARY), "each only once"),
    "a path": (_b(items=[{"plugin": "../" + CANARY}]), "items[0].plugin: does not match"),
    "not json": (CANARY, "not readable JSON"),
    "a list": ([CANARY], "must be object"),
    "too big": (" " * (pluginmanifest.MAX_BYTES + 1), "larger than"),
}


@pytest.mark.parametrize("case", sorted(_BAD))
def test_a_bad_bundle_is_its_name_and_the_reason(tmp_path, capsys, case):
    body, why = _BAD[case]
    _bundle(tmp_path, "b1.json", body)
    cfg = _cfg(tmp_path)
    row = _list(cfg, capsys)[1]["b1"]
    assert set(row) == {"name", "refused"} and why in row["refused"]
    assert pluginhub.command(cfg, ["list"]) == 0
    assert pluginhub.command(cfg, ["info", "b1"]) == EXIT_FAILED
    out = capsys.readouterr().out
    assert out.count(why) == 2 and CANARY not in out + row["refused"]


def test_a_bundle_link_an_unreadable_one_a_plugins_name_and_an_odd_name(tmp_path, capsys):
    _repo(tmp_path, "P1")
    _bundle(tmp_path, "p1.json", _b("p1"))
    _bundle(tmp_path, "a\u202eb.json", _b("b1"))
    d = tmp_path / "repo" / "bundles"
    (tmp_path / "away.json").write_text(json.dumps(_b("link")))
    (d / "link.json").symlink_to(tmp_path / "away.json")
    (d / "dir.json").mkdir()
    lists = _list(_cfg(tmp_path), capsys)[1]
    assert {n: b["refused"].split(" (")[0] for n, b in lists.items()} == {
        "p1": "a plugin has the same name",
        "a\\u202eb": "field bundle: must equal the file name",
        "link": "is a link",
        "dir": "not readable JSON",
    }
