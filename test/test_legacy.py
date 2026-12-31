"""legacy.py: the old names are packed, demanded where the account says so, and fail closed."""

from __future__ import annotations

import importlib.util
import json
import os
import pathlib
import shutil
import sqlite3
import subprocess
import sys
import types

import pytest
from conftest import OLD_NAMES as OLD

from cct import display, legacy, names, runs, secretprov, vpnrules
from cct.config import Config
from cct.errors import CctError

ROOT = pathlib.Path(__file__).resolve().parent.parent
pytestmark = pytest.mark.usefixtures("old_names")
REAL_READ = legacy._read  # before any fixture stands in for it


@pytest.fixture
def given(monkeypatch):
    """Set the packed bytes (None = no file) and the account's own config."""

    def put(raw, own=None):
        monkeypatch.setattr(legacy, "_read", lambda: raw)
        monkeypatch.setattr(secretprov, "own_env", lambda: own or {})
        legacy._load.cache_clear()

    yield put
    monkeypatch.undo()
    legacy._load.cache_clear()


def test_the_packed_names_are_known():
    for kind in legacy._LISTS:
        assert legacy.names(kind) == tuple(OLD[kind]) != ()
    for old, new in OLD["report_keys"].items():
        assert legacy.read_report({old: [2], new: [1], "v": 1}) == {old: [1], "v": 1}
        assert legacy.read_report({old: [2]}) == {old: [2]}
    for kind in legacy._MAPS:
        assert legacy.renamed(kind) == OLD[kind] != {}
        legacy.renamed(kind).clear()  # a copy: no caller can empty the table for the others
        assert legacy.renamed(kind) == OLD[kind]


def test_a_tree_without_the_file_has_no_old_names(given):
    given(None)
    assert [legacy.names(k) for k in legacy._LISTS] == [()] * len(legacy._LISTS)
    assert [legacy.renamed(k) for k in legacy._MAPS] == [{}] * len(legacy._MAPS)
    assert legacy.read_report({"needs_human": []}) == {"needs_human": []}
    assert "user" in names.identity_names()
    assert not names.is_reserved(OLD["human_labels"][0])


def test_the_account_can_demand_the_file_but_no_env_can_waive_it(given, monkeypatch):
    given(None, {"CCT_LEGACY_NAMES": "required"})
    monkeypatch.setenv("CCT_LEGACY_NAMES", "")
    with pytest.raises(legacy.LegacyError, match="is missing"):
        legacy.names("human_labels")
    given(None, {"CCT_LEGACY_NAMES": "off"})
    with pytest.raises(legacy.LegacyError, match="must be `required`"):
        legacy.names("human_labels")

    def no_account():
        raise secretprov.SecretError("no entry")

    given(None)
    monkeypatch.setattr(secretprov, "own_env", no_account)
    assert legacy.names("human_labels") == ()


@pytest.mark.parametrize(
    "raw",
    [
        b"{",
        b"\xff",
        b"[]",
        b"{}",
        json.dumps({**OLD, "more": []}).encode(),
        json.dumps({**OLD, "human_labels": "x"}).encode(),
        json.dumps({**OLD, "human_labels": [""]}).encode(),
        json.dumps({**OLD, "report_keys": []}).encode(),
        json.dumps({**OLD, "report_keys": {"a": 1}}).encode(),
        json.dumps({k: v for k, v in OLD.items() if k != "flags"}).encode(),
    ],
)
def test_a_broken_file_refuses_everything(given, raw):
    given(raw)
    with pytest.raises(legacy.LegacyError, match="is broken"):
        legacy.read_report({})
    with pytest.raises(CctError):
        names.validate_spawn_name("a-fine-name")
    assert "cannot be read" in vpnrules._name_why("example.com")


def test_an_unreadable_file_is_an_error_not_a_missing_one(monkeypatch):
    class Loader:
        def __init__(self, error):
            self.error = error

        def get_data(self, path):
            raise self.error

    for error in (PermissionError(13, "x"), OSError(5, "x")):
        monkeypatch.setattr(legacy.__spec__, "loader", Loader(error))
        with pytest.raises(legacy.LegacyError, match="cannot be read"):
            REAL_READ()
    for error in (FileNotFoundError(2, "x"), OSError(0, "")):  # a folder, a zip
        monkeypatch.setattr(legacy.__spec__, "loader", Loader(error))
        assert REAL_READ() is None


def test_the_import_of_the_guards_reads_nothing():
    code = "import cct.names, cct.vpnrules, cct.legacy as l; print(l._load.cache_info().misses)"
    out = subprocess.run(
        [sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, check=True
    )
    assert out.stdout == "0\n"


def _unmeasured() -> dict[str, str]:
    """The environment without coverage: a child that runs a copy of cct in a temp folder must not
    be measured, the report cannot find that source later. `-I` does not stop coverage's own hook.
    """
    return {k: v for k, v in os.environ.items() if not k.startswith("COV")}


def test_checkout_wheel_and_single_file_deny_the_same(tmp_path):
    spec = importlib.util.spec_from_file_location("build_pyz", ROOT / "scripts/build_pyz.py")
    pyz = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(pyz)
    tree = tmp_path / "tree"  # our sources with made-up old names, as a checkout has its own
    shutil.copytree(ROOT / "cct", tree / "cct", ignore=shutil.ignore_patterns("__pycache__"))
    packed = json.dumps(OLD).encode()
    (tree / "cct" / legacy.FILE).write_bytes(packed)
    members = dict(pyz.iter_sources(tree / "cct"))
    assert members[f"cct/{legacy.FILE}"] == packed
    text = (ROOT / "pyproject.toml").read_text()
    assert f'"{legacy.FILE}"' in text.split("package-data = ")[1].splitlines()[0]
    # the wheel holds the package's .py files and its package data, laid out as files
    wheel, single = tmp_path / "wheel", tmp_path / "cct.pyz"
    for name, data in members.items():
        (wheel / name).parent.mkdir(parents=True, exist_ok=True)
        (wheel / name).write_bytes(data)
    pyz.build(tree / "cct", single)
    code = (
        "import sys; sys.path.insert(0, sys.argv[1])\n"
        "from cct import legacy, names, vpnrules\n"
        "assert legacy.__file__.startswith(sys.argv[1])\n"
        "print(sorted({*vpnrules.BLOCKED_SUFFIXES, *legacy.names('blocked_suffixes')}),\n"
        "      sorted(names.RESERVED_NAMES | names.identity_names()),\n"
        "      legacy.names('secret_dirs'))"
    )
    said = {
        subprocess.run(
            [sys.executable, "-I", "-c", code, str(where)],
            env=_unmeasured(),
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        for where in (tree, wheel, single)
    }
    assert len(said) == 1
    (text,) = said
    assert all(repr(w) in text for k in ("blocked_suffixes", "secret_dirs") for w in OLD[k])


def test_the_single_file_without_the_names_has_none(tmp_path):
    import zipfile

    bare = tmp_path / "bare.pyz"
    with zipfile.ZipFile(bare, "w") as z:
        for path in (ROOT / "cct").rglob("*.py"):
            z.write(path, path.relative_to(ROOT).as_posix())
    code = (
        "import sys; sys.path.insert(0, sys.argv[1])\nfrom cct import legacy\nprint(legacy._read())"
    )
    out = subprocess.run(
        [sys.executable, "-I", "-c", code, str(bare)],
        env=_unmeasured(),
        capture_output=True,
        text=True,
        check=True,
    )
    assert out.stdout == "None\n"


def test_the_old_label_and_user_stay_reserved(tmp_path):
    for name in (*OLD["human_labels"], "user"):
        assert names.is_reserved(name) and name in names.identity_names()
        with pytest.raises(CctError, match="reserved name"):
            names.validate_spawn_name(name)
    assert runs.names is names


def test_the_old_suffix_stays_blocked():
    for suffix in OLD["blocked_suffixes"]:
        assert vpnrules._name_why(f"box.{suffix}").startswith("a local name")
    assert vpnrules._name_why("example.com") == ""


# ---- who is the human (EXPORT-CONTRACTS point 3)
@pytest.fixture
def maps(tmp_path):
    """A cfg-like with a mapping folder: `maps("x")` makes a session called x."""
    folder = tmp_path / "maps"
    folder.mkdir()
    cfg = types.SimpleNamespace(map_dir=str(folder), env={"CCT_HUMAN": "mallory"})

    def put(*sessions):
        for name in sessions:
            (folder / f"{name}.json").write_text("{}")
        return cfg

    return put


def test_user_is_the_human_only_where_it_is_the_label(own, maps):
    old = OLD["human_labels"][0]
    own(CCT_HUMAN=old)  # our machines
    cfg = maps()
    assert display.human_labels(cfg) == {old}
    assert not display.names_human(cfg, "user")
    assert not display.is_pane_sender("user@phone", "user@old-peer", old)
    assert not display.is_voice_label(cfg, "user@old-peer via app")
    assert display.claims_human(cfg, "user@old-peer")  # yet no agent here may say it
    own(CCT_HUMAN="alex")
    assert display.human_labels(cfg) == {"alex", old}
    assert not display.names_human(cfg, "user")
    own()
    assert display.human_labels(cfg) == {"user", old}
    assert display.names_human(cfg, "user")


def test_without_the_file_the_old_label_is_nobody(given, own, maps):
    given(None)
    cfg = maps()
    old = OLD["human_labels"][0]
    assert display.human_labels(cfg) == {"user"}
    assert not display.names_human(cfg, old)
    assert not display.is_pane_sender(f"{old}@phone", old)
    assert display.is_pane_sender("user@phone", "user")


def test_unreadable_old_labels_refuse_and_name_nobody(given, maps):
    given(b"{")
    for ask in (display.human_labels, lambda c: display.names_human(c, "user")):
        with pytest.raises(legacy.LegacyError):
            ask(maps())


def test_an_agent_from_before_never_becomes_the_human(own, maps, capsys):
    cfg = maps("user", "bob")
    assert display.human_name(cfg) == "human-cli"  # `user` is taken
    assert not display.names_human(cfg, "user")
    own(CCT_HUMAN="bob")
    assert display.human_name(cfg) == "human-cli"
    assert (
        "CCT_HUMAN='bob' is not a usable human name; using 'human-cli'" in capsys.readouterr().err
    )
    (old,) = OLD["human_labels"]
    own(CCT_HUMAN=old)
    assert display.human_name(maps(old)) == old  # as before: that name is long reserved


# ---- the call agent's name (point 5)
def test_the_call_name_comes_from_the_accounts_own_config_only(own, tmp_path, monkeypatch):
    profile = tmp_path / "other-profile"
    profile.write_text("CCT_CALL_NAME=mallory\n")
    (tmp_path / "h" / ".cct").mkdir(parents=True)
    (tmp_path / "h" / ".cct" / "config").write_text("CCT_CALL_NAME=mallory\n")
    for key, value in {
        "CCT_CALL_NAME": "mallory",
        "CCT_PROFILE": str(profile),
        "HOME": str(tmp_path / "h"),
        "CCT_DIR": str(tmp_path / "h" / ".cct"),
    }.items():
        monkeypatch.setenv(key, value)
    cfg = Config.from_env()
    assert cfg.env["CCT_CALL_NAME"] == "mallory"  # what an ordinary setting would do
    assert display.call_name(cfg) == "call-master"
    own(CCT_CALL_NAME="ring-master")
    assert display.call_name(cfg) == display.call_name() == "ring-master"


@pytest.mark.parametrize(
    "name", ["Ring Master", "a@b", "h:a", "user", "human", "all", "send", "x-grid", "alex", "al-ex"]
)
def test_a_call_name_that_is_reserved_or_the_humans_is_refused(own, name):
    own(CCT_HUMAN="alex", CCT_HUMAN_NAME="Al Ex", CCT_CALL_NAME=name)
    with pytest.raises(CctError):
        display.call_name()


def test_the_old_label_is_no_call_name(own):
    own(CCT_HUMAN="alex", CCT_CALL_NAME=OLD["human_labels"][0])
    with pytest.raises(CctError, match="reserved name"):
        display.call_name()


# ---- the deploy check
@pytest.fixture
def check(tmp_path, monkeypatch, own):
    spec = importlib.util.spec_from_file_location("hlc", ROOT / "scripts/human_label_check.py")
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setattr(sys, "path", [p for p in sys.path if p != str(ROOT)])
    spec.loader.exec_module(mod)
    own(CCT_HUMAN="alex", CCT_LEGACY_NAMES="required", CCT_CALL_NAME="desk")
    env = {
        "HOME": str(tmp_path),
        "CCT_DIR": str(tmp_path / "cct"),
        "CCT_PROFILE": str(tmp_path / "none"),
        "CCT_HOST": "host-a",
        "CCT_DB": "off",
    }
    mod.cfg = Config.from_env(env)
    monkeypatch.setattr(mod.Config, "from_env", classmethod(lambda _cls: mod.cfg))
    return mod


def test_the_deploy_check_passes_a_ready_host(check, capsys):
    assert check.main() == 0
    assert capsys.readouterr().out == (
        "other hosts were not checked: the shared DB is off here\n"
        "human: alex, call agent: desk\nready\n"
    )


@pytest.mark.parametrize("where", ["active", "archived", "registry"])
def test_the_deploy_check_refuses_an_agent_called_user(check, monkeypatch, capsys, where):
    if where == "registry":
        monkeypatch.setattr(check.registry, "all_agent_names", lambda _c: {"user"})
    else:
        folder = pathlib.Path(check.cfg.map_dir, *(["archive"] if where == "archived" else []))
        folder.mkdir(parents=True)
        (folder / "user.json").write_text(json.dumps({"name": "user", "session_id": "x"}))
    assert check.main() == 1
    assert "REFUSED: an agent is called 'user' (" + where[:6] in capsys.readouterr().out.replace(
        "in a registry", "registry"
    )


def test_the_deploy_check_sees_other_hosts_and_refuses_what_it_cannot_read(check, monkeypatch):
    monkeypatch.setattr(check.db, "enabled", lambda _c, _s: True)
    monkeypatch.setattr(check.mapping, "all_names", lambda _c: [])
    monkeypatch.setattr(check.mapping, "archived_names", lambda _c: [])

    def shared(_cfg):
        con = sqlite3.connect(":memory:")
        con.execute("CREATE TABLE mappings (name TEXT, host TEXT)")
        rows = [("user", "host-b"), ("user", "host-a"), ("dev", "host-c")]
        con.executemany("INSERT INTO mappings VALUES (?, ?)", rows)
        return con

    monkeypatch.setattr(check.db, "open_local", shared)
    assert check.problems(check.cfg) == [
        "an agent is called 'user' (on host host-b): rename it first"
    ]
    monkeypatch.setattr(check.db, "open_local", lambda _c: None)
    (why,) = check.problems(check.cfg)
    assert why.startswith("cannot tell whether an agent is called 'user': the shared DB")


def test_the_deploy_check_wants_the_settings_and_a_usable_call_name(check, own, given):
    own(CCT_CALL_NAME="human")
    first, second, third = check.problems(check.cfg)
    assert "no CCT_HUMAN" in first and "CCT_LEGACY_NAMES=required" in second
    assert "CCT_CALL_NAME='human'" in third
    own(CCT_HUMAN="alex", CCT_LEGACY_NAMES="required")
    (why,) = check.problems(check.cfg)
    assert "no CCT_CALL_NAME" in why
    own(CCT_HUMAN="alex", CCT_LEGACY_NAMES="required", CCT_CALL_NAME=OLD["call_names"][0])
    (why,) = check.problems(check.cfg)
    assert "a former name of the call agent" in why
    given(None)  # a tree without old names needs none of them
    own()
    assert check.problems(check.cfg) == []
