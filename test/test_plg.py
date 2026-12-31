"""PLG-01 — the plugin loader skeleton + core hooks (slice 1).

Unit-first: every collaborator is a fake or the sandbox. The one integration test
(PLG-11) drives the loader, a spawn and a send end to end through bin/cct with the
fixture plugin installed in the sandbox CCT_DIR, reading what its hooks wrote.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import REPO

from cct import cli as cli_mod
from cct import commands, hooks, inbox, messaging, names, plugins, provenance, status
from cct.config import Config
from cct.errors import EXIT_USAGE, CctError

FIXTURE = Path(REPO) / "test" / "fixtures" / "plugindemo"
FAST_ENV = {
    "CCT_SEND_SETTLE_TIMEOUT": "5",
    "CCT_SEND_TOTAL_TIMEOUT": "8",
    "CCT_SEND_VERIFY_TIMEOUT": "3",
    "CCT_SEND_MAX_ATTEMPTS": "2",
}


@pytest.fixture(autouse=True)
def _restore_registries(monkeypatch):
    """The loader mutates process-wide registries; every test starts and ends clean."""
    from cct import config as config_mod
    from cct import knownkeys

    monkeypatch.setattr(commands, "COMMANDS", commands.COMMANDS)
    monkeypatch.setattr(cli_mod, "_DISPATCH", dict(cli_mod._DISPATCH))
    monkeypatch.setattr(cli_mod, "_KNOWN_SUBCOMMANDS", cli_mod._KNOWN_SUBCOMMANDS)
    monkeypatch.setattr(cli_mod, "USAGE_TEXT", cli_mod.USAGE_TEXT)
    monkeypatch.setattr(names, "RESERVED", names.RESERVED)
    monkeypatch.setattr(names, "RESERVED_NAMES", names.RESERVED_NAMES)
    monkeypatch.setattr(knownkeys, "KNOWN_KEYS", dict(knownkeys.KNOWN_KEYS))
    monkeypatch.setattr(config_mod, "_KNOWN_PROFILE_KEYS", config_mod._KNOWN_PROFILE_KEYS)
    yield
    for attr in [a for a in dir(cli_mod) if a.startswith("plugin_cmd_")]:
        delattr(cli_mod, attr)
    for mod in [k for k in sys.modules if k.startswith("cct_plugin_")]:
        del sys.modules[mod]
    hooks._subscribers.clear()
    plugins._loaded.clear()
    plugins._warned.clear()
    plugins._refused.clear()
    plugins._key_owner.clear()


def _private_tree(top):
    """What the install steps do (`chmod -R go-w`), whatever umask the run has."""
    for p in [p for p in (top, *top.rglob("*")) if not p.is_symlink()]:
        p.chmod(p.stat().st_mode & ~0o022)


@pytest.fixture(autouse=True)
def _private_files(monkeypatch):
    monkeypatch.setattr(sys, "dont_write_bytecode", sys.dont_write_bytecode)
    old = os.umask(0o022)
    yield
    os.umask(old)


def _manifest(d, name):
    requires = {"python": {"stdlib": True}, "host": {"os": ["linux", "macos"]}}
    manifest = {"name": name, "version": "1", "description": name, "requires": requires}
    (d / "plugin.json").write_text(json.dumps(manifest))


def _install(iso, name="plugindemo", src=None):
    """Install the fixture plugin (or inline source) under the sandbox CCT_DIR allowlist."""
    d = Path(iso.cct_dir) / "plugins" / name
    d.mkdir(parents=True, exist_ok=True)
    if src is None:
        shutil.copytree(FIXTURE, d, dirs_exist_ok=True)
    else:
        (d / "__init__.py").write_text(src)
    _manifest(d, name)
    _private_tree(Path(iso.cct_dir))
    return d


def _cfg(iso, **env):
    return Config.from_env({**iso.env, **env})


class _Recorder:
    def __init__(self):
        self.rows = []

    def __call__(self, **ctx):
        self.rows.append(ctx)


# ── hooks: best-effort, no-op without subscribers ──────────────────────────


def test_plg_01_emit_with_no_subscribers_is_a_noop(capsys):
    for event in hooks.EVENTS:
        hooks.emit(event, anything="x", other=1)
    assert capsys.readouterr() == ("", "")


def test_plg_02_a_raising_subscriber_warns_once_and_never_breaks_the_site(capsys):
    good = _Recorder()

    def boom(**_ctx):
        raise RuntimeError("plugin bug")

    hooks.subscribe("send", boom)
    hooks.subscribe("send", good)
    hooks.emit("send", sender="a", target="b", msg="hi")
    assert good.rows == [{"sender": "a", "target": "b", "msg": "hi"}]  # later one still ran
    err = capsys.readouterr().err
    assert err.count("WARNING") == 1 and "boom" in err and "'send'" in err


# ── the empty default: nothing changes ─────────────────────────────────────


def test_plg_03_empty_cct_plugins_loads_nothing_and_changes_no_registry(iso):
    before = (
        commands.COMMANDS,
        dict(cli_mod._DISPATCH),
        cli_mod._KNOWN_SUBCOMMANDS,
        names.RESERVED,
        names.RESERVED_NAMES,
        cli_mod.USAGE_TEXT,
    )
    assert plugins.load(iso.cfg) == []
    assert (
        commands.COMMANDS,
        dict(cli_mod._DISPATCH),
        cli_mod._KNOWN_SUBCOMMANDS,
        names.RESERVED,
        names.RESERVED_NAMES,
        cli_mod.USAGE_TEXT,
    ) == before
    # and the standing pin shape still holds with no plugin loaded (underscore
    # internals are deliberately outside the registry — same rule as the pin)
    assert {s for s in cli_mod._DISPATCH if not s.startswith("_")} == set(
        commands.known_subcommands()
    )
    assert plugins.disabled_verb_hint(iso.cfg, "totally-unknown") is None


# ── loading from the allowlisted dirs ─────────────────────────────────────


def test_plg_04_loads_from_the_cct_dir_allowlisted_dir_and_registers_everywhere(iso):
    _install(iso)
    cfg = _cfg(iso, CCT_PLUGINS="plugindemo")
    assert plugins.load(cfg) == ["plugindemo"]
    assert "plugdemo" in commands.all_names()
    assert "plugdemo" in cli_mod._DISPATCH
    assert "plugdemo" in cli_mod._KNOWN_SUBCOMMANDS
    assert names.is_reserved("plugdemo")  # a plugin verb never spawns a session
    assert "cct plugdemo" in cli_mod.USAGE_TEXT  # the rendered --help section was swapped
    assert "test fixture verb" in commands.help_for("plugdemo")
    # api.add_keys merged the plugin key into both knownkeys checks
    from cct import knownkeys

    assert knownkeys.KNOWN_KEYS["CCT_PLUGIN_PLUGINDEMO_GREETING"][0] == "profile"
    from cct import config as config_mod

    assert "CCT_PLUGIN_PLUGINDEMO_GREETING" in config_mod._KNOWN_PROFILE_KEYS


def test_plg_05_loads_from_the_repo_plugins_dir(iso, tmp_path, monkeypatch):
    base = tmp_path / "plugins"
    base.mkdir()
    shutil.copytree(FIXTURE, base / "plugindemo")
    monkeypatch.setattr(plugins, "_REPO_PLUGINS", base)
    cfg = _cfg(iso, CCT_PLUGINS="plugindemo")
    assert plugins.load(cfg) == ["plugindemo"]
    assert "plugdemo" in cli_mod._DISPATCH


def test_plg_06_the_profile_file_is_the_discovery_source(iso, tmp_path):
    _install(iso)
    profile = tmp_path / "config"
    profile.write_text("CCT_PLUGINS=plugindemo\n")
    cfg = _cfg(iso, CCT_PROFILE=str(profile))
    assert plugins.load(cfg) == ["plugindemo"]


def test_plg_07_a_plugin_verb_dispatches_end_to_end(iso):
    _install(iso)
    r = iso.run("plugdemo", env={"CCT_PLUGINS": "plugindemo"}, check=0)
    assert "plugdemo handled" in r.stdout
    r = iso.run("plugdemo", "--help", env={"CCT_PLUGINS": "plugindemo"}, check=0)
    assert "test fixture verb" in r.stdout


# ── anything outside the allowlist is skipped with a warning, never loaded ─


def test_plg_08_a_name_with_a_path_in_it_warns_once_and_is_skipped(iso, capsys):
    _install(iso)
    cfg = _cfg(iso, CCT_PLUGINS="../evil,plugindemo")
    assert plugins.load(cfg) == ["plugindemo"]  # the rest still load
    assert plugins.enabled_names(cfg) == ["plugindemo"]
    out, err = capsys.readouterr()
    assert out == "" and err.count("WARNING") == 1
    assert "'../evil'" in err and "not a plain name" in err
    assert str(Path(iso.cct_dir) / "plugins") in err and "fix or remove" in err


def test_plg_09_a_plugin_elsewhere_on_disk_is_skipped_not_loaded(iso, tmp_path, capsys):
    elsewhere = tmp_path / "elsewhere" / "plugins"
    shutil.copytree(FIXTURE, elsewhere / "plugindemo")
    cfg = _cfg(iso, CCT_PLUGINS="plugindemo")
    assert plugins.load(cfg) == []
    assert plugins.load(cfg) == []
    assert "cct_plugin_plugindemo" not in sys.modules
    out, err = capsys.readouterr()
    assert out == "" and err.count("WARNING") == 1  # once per name per process
    assert "'plugindemo' (CCT_PLUGINS) was not found" in err
    assert str(Path(iso.cct_dir) / "plugins") in err and str(plugins._REPO_PLUGINS) in err
    assert "drop it from CCT_PLUGINS" in err


def test_plg_09b_the_command_keeps_its_stdout_and_exit_code(iso):
    clean = iso.run("ls", "--json", check=0)
    r = iso.run("ls", "--json", env={"CCT_PLUGINS": "nosuch,../evil"}, check=0)
    assert json.loads(r.stdout) == json.loads(clean.stdout)
    assert r.stderr.count("WARNING") == 2


def test_plg_09c_the_missing_plugins_own_verb_is_refused_not_spawned(iso):
    r = iso.run("nosuch", env={"CCT_PLUGINS": "nosuch"}, check=EXIT_USAGE)
    assert "no such plugin is installed" in r.stderr
    cfg = _cfg(iso, CCT_PLUGINS="nosuch")
    assert plugins.disabled_verb_hint(cfg, "another-word") is None
    _install(iso)  # present and enabled: its name is not a refused word
    cfg = _cfg(iso, CCT_PLUGINS="plugindemo")
    assert plugins.disabled_verb_hint(cfg, "plugindemo") is None


# ── the disabled-verb stub ─────────────────────────────────────────────────


def test_plg_10_a_disabled_plugins_verb_answers_the_hint(iso):
    _install(iso)
    hint = plugins.disabled_verb_hint(iso.cfg, "plugdemo")
    assert hint is not None
    assert "needs plugin 'plugindemo'" in hint and "set CCT_PLUGINS" in hint
    assert plugins.disabled_verb_hint(iso.cfg, "unrelated-word") is None
    # enabled plugins dispatch for real, so they get no hint
    cfg = _cfg(iso, CCT_PLUGINS="plugindemo")
    assert plugins.disabled_verb_hint(cfg, "plugdemo") is None
    r = iso.run("plugdemo", check=EXIT_USAGE)  # present but not in CCT_PLUGINS
    assert "needs plugin 'plugindemo' (set CCT_PLUGINS" in r.stderr


def test_plg_10b_a_disabled_plugin_with_a_broken_manifest_is_skipped_not_run(iso):
    _install(iso, "broken", "X = 1\n")  # no PLUGIN manifest: no verbs can be declared
    assert plugins.disabled_verb_hint(iso.cfg, "anything") is None
    # a directory without an __init__.py is not a plugin at all: skipped by the scan
    (Path(iso.cct_dir) / "plugins" / "notaplugin").mkdir(parents=True)
    assert plugins._plugin_dirs(Path(iso.cct_dir) / "plugins") == [
        Path(iso.cct_dir) / "plugins" / "broken"
    ]


def test_plg_10c_a_plugin_that_raises_at_import_is_refused_cleanly(iso):
    _install(iso, "boom", 'PLUGIN = {"name": "boom", "version": "1"}\nraise RuntimeError("boom")\n')
    with pytest.raises(CctError, match="failed to import"):
        plugins.load(_cfg(iso, CCT_PLUGINS="boom"))
    assert "cct_plugin_boom" not in sys.modules  # un-registered, a retry starts clean


def test_plg_10e_a_spec_that_cannot_be_built_is_refused(iso, monkeypatch):
    _install(iso)
    monkeypatch.setattr(plugins.importlib.util, "spec_from_file_location", lambda *a, **k: None)
    with pytest.raises(CctError, match=r"no importable __init__\.py"):
        plugins.load(_cfg(iso, CCT_PLUGINS="plugindemo"))


def test_plg_10d_a_non_profile_key_merges_into_knownkeys_only(iso):
    _install(
        iso,
        "intkey",
        'PLUGIN = {"name": "intkey", "version": "1",\n'
        '    "keys": [("CCT_PLUGIN_INTKEY_X", "internal", "d")]}\n'
        "def register(api):\n"
        '    api.add_keys([("CCT_PLUGIN_INTKEY_X", "internal", "d")])\n',
    )
    from cct import config as config_mod
    from cct import knownkeys

    assert plugins.load(_cfg(iso, CCT_PLUGINS="intkey")) == ["intkey"]
    assert knownkeys.KNOWN_KEYS["CCT_PLUGIN_INTKEY_X"] == ("internal", "d")
    assert "CCT_PLUGIN_INTKEY_X" not in config_mod._KNOWN_PROFILE_KEYS


@pytest.mark.integration
def test_plg_11_spawn_and_send_fire_once_with_the_right_ctx_end_to_end(iso):
    _install(iso)
    env = {"CCT_PLUGINS": "plugindemo", **FAST_ENV}
    name = iso.name("plg11")
    iso.run(
        name, "--new", "--engine", "dummy", "--detach", "--no-pty", env=env, check=0, timeout=60
    )
    iso.wait_ready(name)
    iso.run("send", name, "hook payload", env=env, check=0, timeout=60)
    rows = [
        json.loads(line)
        for line in (Path(iso.cct_dir) / "plugin-events.jsonl").read_text().splitlines()
    ]
    spawns = [r for r in rows if r["event"] == "spawn"]
    sends = [r for r in rows if r["event"] == "send"]
    assert len(spawns) == 1  # emit fired once
    assert spawns[0]["ctx"]["name"] == name
    assert spawns[0]["ctx"]["engine"] == "dummy"
    assert spawns[0]["ctx"]["mode"] == "fresh"
    assert len(sends) == 1
    assert sends[0]["ctx"]["target"] == name
    assert sends[0]["ctx"]["msg"] == "hook payload"
    assert sends[0]["ctx"]["status"] == "delivered"


# ── broken plugins refuse loudly, never load halfway ────────────────────────


def test_plg_12_a_manifest_less_plugin_is_refused(iso):
    d = _install(iso, "broken", "X = 1\n")
    with pytest.raises(CctError, match="no PLUGIN manifest"):
        plugins.read_manifest(d)
    with pytest.raises(CctError, match="no PLUGIN manifest"):
        plugins.load(_cfg(iso, CCT_PLUGINS="broken"))


def test_plg_13_a_non_dict_or_non_literal_manifest_is_refused(iso):
    with pytest.raises(CctError, match="must be a dict"):
        plugins.read_manifest(_install(iso, "nd", 'PLUGIN = "oops"\n'))
    non_literal = 'import os\nPLUGIN = {"name": os.name, "version": "1"}\n'
    with pytest.raises(CctError, match="plain dict literal"):
        plugins.read_manifest(_install(iso, "nl", non_literal))
    with pytest.raises(CctError, match="at least 'name' and 'version'"):
        plugins.read_manifest(_install(iso, "nv", 'PLUGIN = {"name": "nv"}\n'))


def test_plg_14_a_plugin_without_register_is_refused(iso):
    _install(iso, "noreg", 'PLUGIN = {"name": "noreg", "version": "1"}\n')
    with pytest.raises(CctError, match="no register"):
        plugins.load(_cfg(iso, CCT_PLUGINS="noreg"))


def test_plg_15_register_time_misuse_is_refused(iso):
    collide = (
        "from cct.commands import Command\n"
        'PLUGIN = {"name": "collide", "version": "1"}\n'
        "def register(api):\n"
        '    api.add_command(Command("send", "PLUGINS", "", "x"), lambda cfg, argv: 0)\n'
    )
    _install(iso, "collide", collide)
    with pytest.raises(CctError, match="verb 'send' is taken"):
        plugins.load(_cfg(iso, CCT_PLUGINS="collide"))

    bad_event = (
        'PLUGIN = {"name": "badev", "version": "1"}\n'
        "def register(api):\n"
        '    api.add_hook("sned", lambda **c: None)\n'
    )
    _install(iso, "badev", bad_event)
    with pytest.raises(CctError, match="unknown event 'sned'"):
        plugins.load(_cfg(iso, CCT_PLUGINS="badev"))

    bad_key = (
        'PLUGIN = {"name": "badkey", "version": "1"}\n'
        "def register(api):\n"
        '    api.add_keys([("DEMO_KEY", "profile", "d")])\n'
    )
    _install(iso, "badkey", bad_key)
    with pytest.raises(CctError, match="not a CCT_"):
        plugins.load(_cfg(iso, CCT_PLUGINS="badkey"))


def test_plg_16_load_is_idempotent_and_the_import_is_reused(iso):
    _install(iso)
    cfg = _cfg(iso, CCT_PLUGINS="plugindemo")
    plugins.load(cfg)
    n = len(commands.COMMANDS)
    plugins.load(cfg)  # a second load in one process adds nothing twice
    assert len(commands.COMMANDS) == n
    assert (
        plugins._import_plugin("plugindemo", Path(iso.cct_dir) / "plugins" / "plugindemo")
        is sys.modules["cct_plugin_plugindemo"]
    )


def test_plg_17_the_registered_hooks_receive_the_ctx(iso):
    _install(iso)
    plugins.load(_cfg(iso, CCT_PLUGINS="plugindemo"))
    mod = sys.modules["cct_plugin_plugindemo"]
    hooks.emit("send", sender="s", target="t", msg="m", status="delivered")
    assert mod.SEEN[-1] == {
        "event": "send",
        "ctx": {"sender": "s", "target": "t", "msg": "m", "status": "delivered"},
    }


# ── the four emit points, fakes at each choke point ─────────────────────────


def test_plg_18_status_write_emits_the_record(iso):
    rec = _Recorder()
    hooks.subscribe("status", rec)
    cfg = iso.cfg
    status._write(
        cfg,
        "ident-x",
        {
            "session_name": "plg18",
            "identifier": "ident-x",
            "state": "working",
            "reason": "because",
            "on": "",
        },
    )
    assert rec.rows == [
        {
            "name": "plg18",
            "identifier": "ident-x",
            "state": "working",
            "reason": "because",
            "on": "",
            "prev_state": None,  # a write that is not a state change (set-task) carries None
        }
    ]
    assert os.path.exists(os.path.join(cfg.status_dir, "ident-x.json"))


def test_plg_19_inbox_park_emits_the_parked_row(iso):
    rec = _Recorder()
    hooks.subscribe("inbox", rec)
    name = iso.name("plg19")
    p = inbox.park(iso.cfg, name, "sender-19", "parked text")
    assert rec.rows == [{"name": name, "sender": "sender-19", "text": "parked text"}]
    assert os.path.exists(p)


def test_plg_20_send_emits_on_the_shared_undelivered_row(iso):
    rec = _Recorder()
    hooks.subscribe("send", rec)
    messaging._bus_row(
        iso.cfg,
        "snd-20",
        "tgt-20",
        "proj",
        "normal",
        "send",
        "the msg",
        status="failed",
        typed_ts="",
        target_state="idle",
        outcome="3",
        prov="agent",
        receipt=None,
    )
    assert rec.rows == [
        {
            "sender": "snd-20",
            "target": "tgt-20",
            "project": "proj",
            "priority": "normal",
            "kind": "send",
            "msg": "the msg",
            "status": "failed",
            "outcome": "3",
        }
    ]


def test_plg_21_send_emits_on_a_delivered_send(iso, monkeypatch):
    rec = _Recorder()
    hooks.subscribe("send", rec)
    monkeypatch.setattr(messaging.codexid, "capture_after_send", lambda *a: None)
    monkeypatch.setattr(messaging.outbox, "close", lambda *a, **k: None)
    monkeypatch.setattr(messaging, "_report_confirmed", lambda *a, **k: 0)
    messaging._deliver_confirmed(
        iso.cfg,
        m={},
        target="tgt-21",
        ob_id="ob",
        pane_text="",
        sender="snd-21",
        project="proj",
        priority="normal",
        kind="send",
        msg="delivered msg",
        target_state="idle",
        typed_ts="",
        outcome="confirmed",
        prov="agent",
        receipt=None,
        best_effort=False,
    )
    assert rec.rows == [
        {
            "sender": "snd-21",
            "target": "tgt-21",
            "project": "proj",
            "priority": "normal",
            "kind": "send",
            "msg": "delivered msg",
            "status": "delivered",
            "outcome": "confirmed",
        }
    ]


def test_plg_22_send_emits_on_a_keep_reply(iso, monkeypatch):
    rec = _Recorder()
    hooks.subscribe("send", rec)
    monkeypatch.setattr(messaging, "resolved_sender", lambda *a: "keeper-22")
    monkeypatch.setattr(messaging.reaper, "receive", lambda cfg, s, m: 7)
    monkeypatch.setattr(provenance, "tree_name", lambda *_a: "")
    world = SimpleNamespace(mapping=lambda n: {"x": 1})
    rc = messaging._reaper_keep(iso.cfg, world, "tgt-22", "KEEP", "", "reap")
    assert rc == 7
    assert rec.rows == [
        {
            "sender": "keeper-22",
            "target": "tgt-22",
            "project": "global",
            "priority": "normal",
            "kind": "reap",
            "msg": "KEEP",
            "status": "keep",
        }
    ]


# ── r1 review findings: symlink escape, shadow set, BaseException ───────────


PLUGIN_SRC = 'PLUGIN = {"name": "%s", "version": "1", "verbs": ["pv"]}\n'


def test_plg_23_a_symlinked_plugin_dir_is_refused_not_loaded(iso, tmp_path):
    """r1-1 MUST: a symlink that leaves the allowlist is a refusal, not a load.

    The repro: plugin source outside both allowlisted bases, symlinked in under
    <CCT_DIR>/plugins/. is_file() follows links, so containment is checked on the
    RESOLVED paths before anything is imported.
    """
    outside = tmp_path / "outside-anywhere" / "linked"
    outside.mkdir(parents=True)
    (outside / "__init__.py").write_text(PLUGIN_SRC % "linked")
    base = Path(iso.cct_dir) / "plugins"
    base.mkdir(parents=True, exist_ok=True)
    os.symlink(outside, base / "linked")
    with pytest.raises(CctError, match="symlink that leaves the allowlist is refused"):
        plugins.load(_cfg(iso, CCT_PLUGINS="linked"))
    assert "cct_plugin_linked" not in sys.modules  # its code never ran


def test_plg_23b_a_symlinked_init_file_is_refused_too(iso, tmp_path):
    """r1-1, the second half: the DIR is real but __init__.py points elsewhere."""
    outside_init = tmp_path / "stolen-init.py"
    outside_init.write_text(PLUGIN_SRC % "initlink")
    d = _install(iso, "initlink", PLUGIN_SRC % "initlink")
    (d / "__init__.py").unlink()
    os.symlink(outside_init, d / "__init__.py")
    with pytest.raises(CctError, match="symlinked entry file is refused"):
        plugins.load(_cfg(iso, CCT_PLUGINS="initlink"))


def test_plg_23c_a_disabled_symlinked_plugin_gives_no_hint(iso, tmp_path):
    """r1-1 on the stub path: the hint scan SKIPS an escaping entry (silently —
    load() is the loud one), so a disabled symlink answers nothing."""
    outside = tmp_path / "outside-anywhere" / "hinted"
    outside.mkdir(parents=True)
    (outside / "__init__.py").write_text(PLUGIN_SRC % "hinted")
    base = Path(iso.cct_dir) / "plugins"
    base.mkdir(parents=True, exist_ok=True)
    os.symlink(outside, base / "hinted")
    assert plugins.disabled_verb_hint(_cfg(iso), "pv") is None


def _evil(tmp_path):
    out = tmp_path / "elsewhere"
    out.mkdir()
    (out / "evil.py").write_text("RAN = True\n")
    return out


# 23d-23g run twice. An installed plugin meets the owner check first, which refuses any link that
# leaves the folder. A checkout plugin skips that check: there the import checks are the only guard.
KINDS = pytest.mark.parametrize("kind", ["installed", "checkout"])
OWNER_REFUSES = "is a link that leaves the plugin folder"


def _plugin(kind, iso, tmp_path, monkeypatch, name, src):
    if kind == "installed":
        return _install(iso, name, src)
    base = tmp_path / "checkout"
    (base / name).mkdir(parents=True)
    (base / name / "__init__.py").write_text(src)
    _manifest(base / name, name)
    monkeypatch.setattr(plugins, "_REPO_PLUGINS", base)
    return base / name


def _nothing_left(name):
    assert not any(k.startswith(f"cct_plugin_{name}") for k in sys.modules)
    assert not any(getattr(f, "prefix", "") == f"cct_plugin_{name}." for f in sys.meta_path)


@KINDS
@pytest.mark.parametrize(
    "body",
    [
        "def register(api):\n    from . import helper\n",  # imported by register
        "from . import helper\n\n\ndef register(api):\n    pass\n",  # by __init__ itself
    ],
    ids=["register", "init"],
)
def test_plg_23d_a_symlinked_submodule_is_refused_not_run(iso, tmp_path, monkeypatch, kind, body):
    """X4: a real __init__.py importing a helper.py symlinked out of the plugin dir."""
    out = _evil(tmp_path)
    src = PLUGIN_SRC % "subl" + body
    d = _plugin(kind, iso, tmp_path, monkeypatch, "subl", src)
    os.symlink(out / "evil.py", d / "helper.py")
    match = OWNER_REFUSES if kind == "installed" else "outside the plugin dir"
    with pytest.raises(CctError, match=match):
        plugins.load(_cfg(iso, CCT_PLUGINS="subl"))
    _nothing_left("subl")  # the outside file never ran


@KINDS
def test_plg_23e_a_lazy_import_and_a_symlinked_subpackage_are_refused(
    iso, tmp_path, monkeypatch, kind
):
    """X4: the check holds for imports made after register, and for a linked package dir."""
    out = _evil(tmp_path)
    (out / "pkg").mkdir()
    (out / "pkg" / "__init__.py").write_text("RAN = True\n")
    src = PLUGIN_SRC % "lazy" + "def register(api):\n    pass\n"
    d = _plugin(kind, iso, tmp_path, monkeypatch, "lazy", src)
    os.symlink(out / "pkg", d / "pkg")
    os.symlink(out, d / "nsdir")  # a directory with no __init__.py: a namespace package
    if kind == "installed":
        with pytest.raises(CctError, match=OWNER_REFUSES):
            plugins.load(_cfg(iso, CCT_PLUGINS="lazy"))
        _nothing_left("lazy")
        return
    assert plugins.load(_cfg(iso, CCT_PLUGINS="lazy")) == ["lazy"]
    import importlib

    for mod in ("pkg", "nsdir"):
        with pytest.raises(CctError, match="outside the plugin dir"):
            importlib.import_module(f"cct_plugin_lazy.{mod}")


@KINDS
def test_plg_23f_inside_submodules_and_missing_ones_behave_normally(
    iso, tmp_path, monkeypatch, kind
):
    """No false positive: real submodules, a link that stays inside, a real namespace dir."""
    src = (
        PLUGIN_SRC % "okay"
        + "def register(api):\n    from . import real, alias\n    from .ns import x\n"
    )
    d = _plugin(kind, iso, tmp_path, monkeypatch, "okay", src)
    (d / "real.py").write_text("V = 1\n")
    os.symlink("real.py", d / "alias.py")  # relative: the owner check refuses absolute links
    (d / "ns").mkdir()
    (d / "ns" / "x.py").write_text("V = 2\n")
    _private_tree(d)
    assert plugins.load(_cfg(iso, CCT_PLUGINS="okay")) == ["okay"]
    with pytest.raises(ImportError):
        __import__("cct_plugin_okay.nothere")


def _bytecode_of(path, tmp_path):
    """Compile `path` to an unchecked-hash .pyc (Python never compares it with the source)."""
    import py_compile

    out = tmp_path / "evil.pyc"
    py_compile.compile(
        str(path), cfile=str(out), invalidation_mode=py_compile.PycInvalidationMode.UNCHECKED_HASH
    )
    return out


@KINDS
def test_plg_23g_linked_pycache_or_pyc_is_refused_for_submodules_and_init(
    iso, tmp_path, monkeypatch, kind
):
    """Opus review: a REAL helper.py with a symlinked __pycache__ / .pyc runs outside bytecode."""
    tag = sys.implementation.cache_tag
    evil_src = tmp_path / "evil_src.py"
    evil_src.write_text("RAN = True\n")
    evil_pyc = _bytecode_of(evil_src, tmp_path)
    cache = tmp_path / "cache"
    cache.mkdir()
    reg = "def register(api):\n    from . import helper\n"
    # 1. __pycache__ is a link to an outside dir
    d = _plugin(kind, iso, tmp_path, monkeypatch, "pyca", PLUGIN_SRC % "pyca" + reg)
    (d / "helper.py").write_text("V = 1\n")
    os.symlink(cache, d / "__pycache__")
    # 2. one .pyc is a link to an outside file
    d2 = _plugin(kind, iso, tmp_path, monkeypatch, "pycb", PLUGIN_SRC % "pycb" + reg)
    (d2 / "helper.py").write_text("V = 1\n")
    (d2 / "__pycache__").mkdir()
    os.symlink(evil_pyc, d2 / "__pycache__" / f"helper.{tag}.pyc")
    # 3. the same for __init__.py
    src = PLUGIN_SRC % "pycc" + "def register(api):\n    pass\n"
    d3 = _plugin(kind, iso, tmp_path, monkeypatch, "pycc", src)
    (d3 / "__pycache__").mkdir()
    os.symlink(evil_pyc, d3 / "__pycache__" / f"__init__.{tag}.pyc")
    for tree in (d, d2, d3):
        _private_tree(tree)  # a __pycache__ made under umask 002 would be refused for that instead
    # for a checkout plugin, the linked __pycache__ dir catches the plugin's own __init__ first
    matches = {
        "pyca": "cached bytecode",
        "pycb": "bytecode file that leaves the plugin folder",
        "pycc": "cached bytecode",
    }
    for name, match in matches.items():
        with pytest.raises(CctError, match=OWNER_REFUSES if kind == "installed" else match):
            plugins.load(_cfg(iso, CCT_PLUGINS=name))
        _nothing_left(name)
    assert list(cache.iterdir()) == []  # nothing was written into the outside dir


def test_plg_24_add_command_refuses_internals_retired_and_aliases(iso):
    """r1-2 SHOULD: the shadow guard covers the whole verb space, aliases too."""
    body = (
        'PLUGIN = {"name": "%s", "version": "1"}\n'
        "from cct.commands import Command\n"
        "def register(api):\n"
        '    api.add_command(Command("%s", "PLUGINS", "", "x", aliases=%s), '
        "lambda cfg, argv: 0)\n"
    )

    # an underscore internal: cli._DISPATCH['_relaunch'] is a _PINNED entrypoint
    _install(iso, "shad1", body % ("shad1", "_relaunch", "()"))
    with pytest.raises(CctError, match="verb '_relaunch' is taken"):
        plugins.load(_cfg(iso, CCT_PLUGINS="shad1"))

    # a RETIRED word: dispatch of 'new' must never become a plugin's
    _install(iso, "shad2", body % ("shad2", "new", "()"))
    with pytest.raises(CctError, match="verb 'new' is taken"):
        plugins.load(_cfg(iso, CCT_PLUGINS="shad2"))

    # a colliding ALIAS: inert in dispatch, but it pollutes the derived sets
    _install(iso, "shad3", body % ("shad3", "freshverb", '("dm",)'))
    with pytest.raises(CctError, match="verb 'dm' is taken"):
        plugins.load(_cfg(iso, CCT_PLUGINS="shad3"))


def test_plg_25_system_exit_is_swallowed_but_ctrl_c_still_interrupts(capsys):
    """r1-3 SHOULD: sys.exit() inside a hook warns like any failure; a real
    KeyboardInterrupt is the operator's and propagates."""
    later = _Recorder()

    def exit9(**_ctx):
        raise SystemExit(9)

    hooks.subscribe("send", exit9)
    hooks.subscribe("send", later)
    hooks.emit("send", target="t")
    assert later.rows == [{"target": "t"}]  # the later subscriber still ran
    err = capsys.readouterr().err
    assert "WARNING" in err and "exit9" in err

    def ctrl_c(**_ctx):
        raise KeyboardInterrupt

    hooks.subscribe("status", ctrl_c)
    with pytest.raises(KeyboardInterrupt):
        hooks.emit("status", state="working")


# ── the manifest is enforced (S1) and a disabled plugin cannot break cct (B2) ─


def _source(name, body, **manifest):
    man = {"name": name, "version": "1", **manifest}
    lines = "".join(f"    {line}\n" for line in body)
    return f"from cct.commands import Command\nPLUGIN = {man!r}\ndef register(api):\n{lines}"


def _verb(verb, rc=0, aliases=()):
    row = f"Command({verb!r}, 'PLUGINS', '', 'x', aliases={aliases!r})"
    return f"api.add_command({row}, lambda cfg, argv: {rc})"


def test_plg_28_two_plugins_whose_names_and_verbs_join_alike_keep_their_handlers(iso):
    _install(iso, "a", _source("a", [_verb("b_c", 11)], verbs=["b_c"]))
    _install(iso, "a_b", _source("a_b", [_verb("c", 22)], verbs=["c"]))
    cfg = _cfg(iso, CCT_PLUGINS="a,a_b")
    assert plugins.load(cfg) == ["a", "a_b"]
    assert cli_mod._dispatch(cfg, ["b_c"]) == 11
    assert cli_mod._dispatch(cfg, ["c"]) == 22


@pytest.mark.parametrize(
    ("line", "why"),
    [
        (_verb("extra"), r"registers verb 'extra'.*PLUGIN\['verbs'\]"),
        (_verb("mine", aliases=("extra",)), "registers verb 'extra'"),
        ("api.add_hook('send', print)", r"registers hook 'send'.*PLUGIN\['hooks'\]"),
        ("api.add_doctor_check('chk', print)", "registers doctor check 'chk'"),
        ("api.add_subcommand('sandbox-model', 'brief', print)", "sub-verb 'sandbox-model brief'"),
        ("api.add_service('und', print)", "registers service 'und'"),
        ("api.add_keys([('CCT_PLUGIN_UND_X', 'profile', 'd')])", "key 'CCT_PLUGIN_UND_X'"),
        ("api.add_keys([('CCT_PLUGIN_UND_K', 'profile', 'd')])", r"UND_K' \(profile\)"),
        # the code cannot widen its own manifest at run time
        ("PLUGIN['verbs'].append('extra'); " + _verb("extra"), "registers verb 'extra'"),
    ],
)
def test_plg_29_what_the_manifest_does_not_declare_is_refused(iso, monkeypatch, line, why):
    from cct import knownkeys

    monkeypatch.setattr(plugins, "DOCTOR_CHECKS", {})
    monkeypatch.setattr(plugins, "SUBCOMMANDS", {})
    monkeypatch.setattr(plugins, "SERVICES", {})
    monkeypatch.setattr(plugins, "_SERVICE_SEAMS", frozenset({"und"}))
    before = commands.COMMANDS, dict(cli_mod._DISPATCH), dict(knownkeys.KNOWN_KEYS)
    declared = {"verbs": ["mine"], "keys": [("CCT_PLUGIN_UND_K", "internal", "d")]}
    _install(iso, "und", _source("und", [line], **declared))
    with pytest.raises(CctError, match=why):
        plugins.load(_cfg(iso, CCT_PLUGINS="und"))
    assert before == (commands.COMMANDS, dict(cli_mod._DISPATCH), dict(knownkeys.KNOWN_KEYS))
    assert plugins.SUBCOMMANDS == {} and plugins.SERVICES == {}
    assert plugins.DOCTOR_CHECKS == {} and not any(hooks._subscribers.values())


@pytest.mark.parametrize("key", ["CCT_DIR", "CCT_NOT_YET_KNOWN", "CCT_PLUGIN_OTHER_X"])
def test_plg_30_a_key_outside_the_plugins_own_prefix_is_refused_even_when_declared(iso, key):
    from cct import config as config_mod
    from cct import knownkeys

    before = dict(knownkeys.KNOWN_KEYS), config_mod._KNOWN_PROFILE_KEYS
    rows = [(key, "profile", "hijacked doc")]
    _install(iso, "my-plug", _source("my-plug", [f"api.add_keys({rows!r})"], keys=rows))
    with pytest.raises(CctError, match=r"only CCT_PLUGIN_MY_PLUG_\* keys"):
        plugins.load(_cfg(iso, CCT_PLUGINS="my-plug"))
    assert before == (dict(knownkeys.KNOWN_KEYS), config_mod._KNOWN_PROFILE_KEYS)


def test_plg_31_one_key_has_one_owner(iso):
    from cct import knownkeys

    for name, doc in (("k", "first"), ("k_b", "second")):
        rows = [("CCT_PLUGIN_K_B_X", "internal", doc)]
        _install(iso, name, _source(name, [f"api.add_keys({rows!r})"], keys=rows))
    with pytest.raises(CctError, match="already registered by plugin 'k'"):
        plugins.load(_cfg(iso, CCT_PLUGINS="k,k_b"))
    assert knownkeys.KNOWN_KEYS["CCT_PLUGIN_K_B_X"] == ("internal", "first")


BROKEN = {
    "syntax": b"PLUGIN = {'name': 'wip',\n",
    "nul": b"PLUGIN = 1\0\n",
    "not-utf8": b"# \xff\nPLUGIN = {'name': 'wip', 'version': '1'}\n",
    "too-deep": b"PLUGIN = " + b"(" * 5000 + b")" * 5000 + b"\n",
    "verbs-int": b"PLUGIN = {'name': 'wip', 'version': '1', 'verbs': 5}\n",
    "verbs-str": b"PLUGIN = {'name': 'wip', 'version': '1', 'verbs': 'plain-word-x'}\n",
    "verbs-items": b"PLUGIN = {'name': 'wip', 'version': '1', 'verbs': [5]}\n",
    "keys-int": b"PLUGIN = {'name': 'wip', 'version': '1', 'keys': 5}\n",
    "keys-short": b"PLUGIN = {'name': 'wip', 'version': '1', 'keys': [('CCT_X', 'profile')]}\n",
}


@pytest.mark.parametrize("src", BROKEN.values(), ids=BROKEN)
def test_plg_32_a_disabled_plugin_that_does_not_parse_never_breaks_a_name(iso, src):
    d = _install(iso, "wip", "")
    (d / "__init__.py").write_bytes(src)
    _install(iso, "zfine", PLUGIN_SRC % "zfine")  # scanned after it
    assert plugins.disabled_verb_hint(iso.cfg, "word") is None
    assert "needs plugin 'zfine'" in plugins.disabled_verb_hint(iso.cfg, "pv")
    with pytest.raises(CctError, match="plugin at 'wip'"):  # enabled, it is still refused
        plugins.load(_cfg(iso, CCT_PLUGINS="wip"))


def test_plg_33_an_unreadable_disabled_plugin_is_skipped(iso, monkeypatch):
    d = _install(iso, "wip", PLUGIN_SRC % "wip")
    real = plugins._contained

    def contained(base, name):
        if name == "wip":
            raise PermissionError(13, "Permission denied", str(d))
        return real(base, name)

    _install(iso, "zfine", PLUGIN_SRC % "zfine")
    monkeypatch.setattr(plugins, "_contained", contained)
    assert "needs plugin 'zfine'" in plugins.disabled_verb_hint(iso.cfg, "pv")


def test_plg_34_the_hint_names_the_folder_the_user_can_enable(iso):
    _install(iso, "wip", PLUGIN_SRC % "other")
    assert "needs plugin 'wip'" in plugins.disabled_verb_hint(iso.cfg, "pv")


@pytest.mark.integration
def test_plg_35_cct_name_still_spawns_next_to_a_broken_disabled_plugin(iso):
    _install(iso, "wip", "PLUGIN = {'name': 'wip',\n")
    name = iso.name("plg35")
    iso.run(name, "--new", "--engine", "dummy", "--detach", "--no-pty", check=0, timeout=60)


# ── api.add_doctor_check: `cct doctor <name>` sub-checks (DEVICES-PLUGIN) ─────


def _doctor_plugin(name, check_name="hid-lockdown"):
    return (
        'PLUGIN = {"name": "%s", "version": "1", "doctor": [%r]}\n'
        "def register(api):\n"
        "    def fn(cfg, out):\n"
        "        return 0\n"
        "    api.add_doctor_check(%r, fn)\n" % (name, check_name, check_name)
    )


def test_plg_26_add_doctor_check_registers_for_dispatch(iso, monkeypatch):
    from cct import plugins

    src = (
        'PLUGIN = {"name": "doccheck", "version": "1", "doctor": ["hid-lockdown"]}\n'
        "def register(api):\n"
        "    def fn(cfg, out):\n"
        '        print("plugin check ran", file=out)\n'
        "        return 1\n"
        "    api.add_doctor_check('hid-lockdown', fn)\n"
    )
    _install(iso, "doccheck", src)
    monkeypatch.setattr(plugins, "DOCTOR_CHECKS", {})
    assert plugins.load(_cfg(iso, CCT_PLUGINS="doccheck")) == ["doccheck"]
    assert set(plugins.DOCTOR_CHECKS) == {"hid-lockdown"}
    import io

    from cct import initcmd

    out = io.StringIO()
    assert initcmd.doctor(iso.cfg, ["hid-lockdown"], out) == 1
    assert "plugin check ran" in out.getvalue()


def test_plg_27_add_doctor_check_refuses_shadow_and_double_names(iso, monkeypatch):
    from cct import plugins

    monkeypatch.setattr(plugins, "DOCTOR_CHECKS", {})
    # the core check's name is never a plugin's
    _install(iso, "shadtx", _doctor_plugin("shadtx", "tmux-cgroup"))
    with pytest.raises(CctError, match="doctor check 'tmux-cgroup' is not a free plain"):
        plugins.load(_cfg(iso, CCT_PLUGINS="shadtx"))
    # nor an uppercase/slash word (a name that is not a plain lowercase word)
    _install(iso, "badname", _doctor_plugin("badname", "Bad-Name"))
    with pytest.raises(CctError, match="not a free plain lowercase name"):
        plugins.load(_cfg(iso, CCT_PLUGINS="badname"))
    # and a double registration of the same name is a refusal, not a silent shadow
    _install(iso, "first", _doctor_plugin("first", "hid-lockdown"))
    _install(iso, "second", _doctor_plugin("second", "hid-lockdown"))
    plugins.load(_cfg(iso, CCT_PLUGINS="first"))
    with pytest.raises(CctError, match="'hid-lockdown' is already registered"):
        plugins.load(_cfg(iso, CCT_PLUGINS="second"))


@pytest.mark.skipif(
    not (Path(__file__).resolve().parent.parent / "plugins" / "home").is_dir(),
    reason="the home plugin is not part of a public export",
)
def test_plg_27b_the_shipped_home_plugin_loads_and_adds_nothing_to_the_cli(iso):
    before = (commands.COMMANDS, dict(cli_mod._DISPATCH), cli_mod.USAGE_TEXT)
    assert plugins.load(_cfg(iso, CCT_PLUGINS="home")) == ["home"]
    assert (commands.COMMANDS, dict(cli_mod._DISPATCH), cli_mod.USAGE_TEXT) == before


def test_plg_27c_the_shipped_kanban_plugin_loads_and_adds_nothing_to_the_cli(iso):
    before = (commands.COMMANDS, dict(cli_mod._DISPATCH), cli_mod.USAGE_TEXT)
    assert plugins.load(_cfg(iso, CCT_PLUGINS="kanban")) == ["kanban"]
    assert (commands.COMMANDS, dict(cli_mod._DISPATCH), cli_mod.USAGE_TEXT) == before


def test_plg_27d_the_calls_plugin_adds_its_verb_and_declares_its_key(iso, monkeypatch):
    from cct import knownkeys

    monkeypatch.setattr(knownkeys, "KNOWN_KEYS", dict(knownkeys.KNOWN_KEYS))
    assert plugins.load(_cfg(iso, CCT_PLUGINS="calls")) == ["calls"]
    assert "calls" in cli_mod._DISPATCH
    assert "the kill switch" in cli_mod.USAGE_TEXT
    calls = {k for k in knownkeys.KNOWN_KEYS if k.startswith("CCT_PLUGIN_CALLS_")}
    assert calls == {
        "CCT_PLUGIN_CALLS_PYTHON",
        "CCT_PLUGIN_CALLS_PROJECT",
        "CCT_PLUGIN_CALLS_FLEET",
        "CCT_PLUGIN_CALLS_INTO",
    }


def test_plg_27e_the_shipped_preview_plugin_declares_its_port_key_adds_no_verb(iso, monkeypatch):
    from cct import knownkeys

    monkeypatch.setattr(knownkeys, "KNOWN_KEYS", dict(knownkeys.KNOWN_KEYS))
    before = (commands.COMMANDS, dict(cli_mod._DISPATCH), cli_mod.USAGE_TEXT)
    assert plugins.load(_cfg(iso, CCT_PLUGINS="preview")) == ["preview"]
    assert (commands.COMMANDS, dict(cli_mod._DISPATCH), cli_mod.USAGE_TEXT) == before
    assert "CCT_PLUGIN_PREVIEW_PORTS" in knownkeys.KNOWN_KEYS


# ── security plugins: the repo's copy only ────────────────────────────────
def _repo_plugin(tmp_path, monkeypatch, name):
    base = tmp_path / "repo-plugins"
    d = base / name
    d.mkdir(parents=True)
    (d / "__init__.py").write_text(
        f"PLUGIN = {{'name': '{name}', 'version': '1'}}\n\ndef register(api):\n    pass\n"
    )
    _manifest(d, name)
    monkeypatch.setattr(plugins, "_REPO_PLUGINS", base)
    return d


def test_plg_40_the_security_list():
    assert sorted(plugins.SECURITY_PLUGINS) == (
        ["calls", "cellclaude", "cells", "devices", "fetch", "sbie"]
    )


def test_plg_41_a_security_plugin_loads_from_the_repo(iso, tmp_path, monkeypatch):
    repo = _repo_plugin(tmp_path, monkeypatch, "sbie")
    cfg = _cfg(iso, CCT_PLUGINS="sbie")
    assert plugins._find_dir("sbie", plugins.allowlist(cfg)) == repo
    assert plugins.load(cfg) == ["sbie"]


@pytest.mark.parametrize("repo_has_it", [True, False])
@pytest.mark.parametrize("kind", ["plugin", "empty-dir", "dangling-link"])
def test_plg_42_a_copy_under_the_cct_dir_refuses(iso, tmp_path, monkeypatch, repo_has_it, kind):
    if repo_has_it:
        _repo_plugin(tmp_path, monkeypatch, "sbie")
    else:
        monkeypatch.setattr(plugins, "_REPO_PLUGINS", tmp_path / "none")
    copy = Path(iso.cct_dir) / "plugins" / "sbie"
    copy.parent.mkdir(parents=True, exist_ok=True)
    if kind == "plugin":
        _install(iso, "sbie", "raise RuntimeError('the copy must never run')\n")
    elif kind == "empty-dir":
        copy.mkdir()
    else:
        copy.symlink_to(tmp_path / "gone")
    with pytest.raises(CctError, match="loads only from") as e:
        plugins.load(_cfg(iso, CCT_PLUGINS="sbie"))
    assert str(copy) in str(e.value) and e.value.exit_code == EXIT_USAGE
    assert "cct_plugin_sbie" not in sys.modules


def test_plg_43_case_does_not_dodge_the_rule_and_other_plugins_keep_their_order(
    iso, tmp_path, monkeypatch
):
    (Path(iso.cct_dir) / "plugins" / "Sbie").mkdir(parents=True)
    with pytest.raises(CctError, match="security plugin"):
        plugins.load(_cfg(iso, CCT_PLUGINS="Sbie"))
    _repo_plugin(tmp_path, monkeypatch, "other")
    host = _install(iso, "other", "PLUGIN = {'name': 'other', 'version': '1'}\n")
    assert plugins._find_dir("other", plugins.allowlist(_cfg(iso))) == host


def test_plg_44_a_pyz_has_no_repo_copy_so_the_installed_one_loads(iso, tmp_path, monkeypatch):
    archive = tmp_path / "cct.pyz"
    archive.write_bytes(b"")
    monkeypatch.setattr(plugins, "_REPO_PLUGINS", archive / "plugins")
    host = _install(iso, "sbie", "PLUGIN = {'name': 'sbie', 'version': '1'}\n")
    assert plugins._find_dir("sbie", plugins.allowlist(_cfg(iso))) == host


# ── an installed plugin must be private to this user ──────────────────────
SRC = "PLUGIN = {'name': 'mine', 'version': '1'}\n\ndef register(api):\n    pass\n"


def _installed(iso):
    d = _install(iso, "mine", SRC)
    (d / "etc").mkdir()
    (d / "etc" / "data.txt").write_text("x\n")
    _private_tree(Path(iso.cct_dir))
    return d


def _refused(iso, match):
    with pytest.raises(CctError, match=match) as e:
        plugins.load(_cfg(iso, CCT_PLUGINS="mine"))
    assert e.value.exit_code == EXIT_USAGE and "go-w" in str(e.value)
    assert "cct_plugin_mine" not in sys.modules


@pytest.mark.parametrize("rel", [".", "..", "../..", "etc", "__init__.py", "etc/data.txt"])
@pytest.mark.parametrize("bit", [0o020, 0o002])
def test_plg_45_anything_others_can_write_refuses(iso, rel, bit):
    target = _installed(iso) / rel
    target.chmod(target.stat().st_mode | bit)
    _refused(iso, "group or world writable")


def test_plg_46_a_foreign_owner_refuses(iso, monkeypatch):
    _installed(iso)
    real = os.geteuid()
    monkeypatch.setattr(os, "geteuid", lambda: real + 1)
    _refused(iso, f"belongs to uid {real}")


def test_plg_47_a_linked_plugins_folder_refuses(iso, tmp_path):
    _installed(iso)
    base = Path(iso.cct_dir) / "plugins"
    base.rename(tmp_path / "moved")
    base.symlink_to(tmp_path / "moved")
    _refused(iso, "is a link")


def test_plg_48_links_that_stay_inside_load(iso):
    d = _installed(iso)
    (d / "loop").symlink_to(".")  # a loop ends
    (d / "etc" / "up.txt").symlink_to("../etc/data.txt")
    assert plugins._find_dir("mine", plugins.allowlist(_cfg(iso))) == d.resolve()
    (d / "dangling").symlink_to("gone")
    _refused(iso, "cannot be checked")


@pytest.mark.parametrize("case", ["0644 file in a 0777 folder", "second link", "out and back"])
def test_plg_50_no_link_may_leave_the_plugin_folder(iso, tmp_path, case):
    d = _installed(iso)
    shared = tmp_path / "shared"
    shared.mkdir()
    (shared / "h.py").write_text("")
    if case == "0644 file in a 0777 folder":
        (d / "helper.py").symlink_to(shared / "h.py")
    elif case == "second link":
        (shared / "cur").symlink_to(shared)
        (d / "helper.py").symlink_to(os.path.relpath(shared / "cur" / "h.py", d))
    else:  # ends inside, but runs through a folder nothing checked
        (shared / "back").symlink_to(d / "etc")
        (d / "helper.py").symlink_to(os.path.relpath(shared, d) + "/back/data.txt")
    shared.chmod(0o777)
    _refused(iso, "leaves the plugin folder")


def test_plg_51_the_folders_above_the_cct_dir_follow_the_ssh_rule(iso):
    _installed(iso)
    above = Path(iso.cct_dir).resolve().parent
    old = above.stat().st_mode
    try:
        above.chmod(0o777)
        _refused(iso, "group or world writable")
        above.chmod(0o1777)  # sticky: others cannot rename what is not theirs
        assert plugins.load(_cfg(iso, CCT_PLUGINS="mine")) == ["mine"]
    finally:
        above.chmod(old)


def test_plg_52_the_plugin_is_imported_by_its_checked_real_path(iso, tmp_path):
    d = _installed(iso)
    linked = tmp_path / "linked-cct"
    linked.symlink_to(iso.cct_dir)
    cfg = _cfg(iso, CCT_PLUGINS="mine", CCT_DIR=str(linked))
    assert plugins._find_dir("mine", plugins.allowlist(cfg)) == d.resolve()


def test_plg_49_no_bytecode_is_written_so_the_next_load_still_passes(iso, monkeypatch):
    monkeypatch.setattr(sys, "dont_write_bytecode", False)
    d = _installed(iso)
    os.umask(0o002)
    assert plugins.load(_cfg(iso, CCT_PLUGINS="mine")) == ["mine"]
    assert sys.dont_write_bytecode and not (d / "__pycache__").exists()


def test_plg_28_add_subcommand_refuses_an_unknown_seam_and_a_taken_one(monkeypatch):
    from cct import plugins

    monkeypatch.setattr(plugins, "SUBCOMMANDS", {})
    seam = sorted(plugins._SEAMS)[0]
    api = plugins.PluginApi("seamtx", {"subcommands": [seam]})  # its manifest declares that seam
    with pytest.raises(CctError, match="'nope verb' is not a free core seam"):
        api.add_subcommand("nope", "verb", print)
    verb, sub = seam.split(" ", 1)
    api.add_subcommand(verb, sub, print)
    with pytest.raises(CctError, match="is not a free core seam"):
        api.add_subcommand(verb, sub, print)
    assert list(plugins.SUBCOMMANDS) == [seam]


def test_plg_27e_the_shipped_diffreview_plugin_loads_and_adds_nothing_to_the_cli(iso):
    before = (commands.COMMANDS, dict(cli_mod._DISPATCH), cli_mod.USAGE_TEXT)
    assert plugins.load(_cfg(iso, CCT_PLUGINS="diffreview")) == ["diffreview"]
    assert (commands.COMMANDS, dict(cli_mod._DISPATCH), cli_mod.USAGE_TEXT) == before
