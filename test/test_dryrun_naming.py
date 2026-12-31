"""DRYRUN (naming): `--dry-run` on rename, rename-fleet and tag runs every refusal the real verb
runs, says what WOULD change, and changes nothing."""

from __future__ import annotations

import io

import pytest

from cct import cli, lifecycle, mapping, rename, tags
from cct.config import Config
from cct.errors import CctError


class Tmux:
    """Any tmux call on a dry run is a failure: attribute access raises."""


class World:
    def __init__(self, live=()):
        self.live, self.tmux = set(live), Tmux()

    def has_live(self, name):
        return name in self.live


@pytest.fixture
def cfg(tmp_path):
    return Config.from_env(
        {"HOME": str(tmp_path), "CCT_TEST_MODE": "1", "CCT_DIR": str(tmp_path / ".cct")}
    )


def _map(cfg, name, **kw):
    return mapping.upsert(cfg, name, cwd=cfg.agent_root, engine="claude", **kw)


def test_dn_01_rename_says_what_would_change_and_changes_nothing(cfg, capsys):
    _map(cfg, "w1")
    assert rename.rename_session(cfg, World(), "w1", "w2", dry_run=True) == 0
    assert "would rename 'w1' -> 'w2' (mapping and registries)" in capsys.readouterr().out
    assert mapping.exists(cfg, "w1") and not mapping.exists(cfg, "w2")


def test_dn_02_a_live_session_is_named_as_such(cfg, capsys):
    _map(cfg, "w1")
    assert rename.rename_session(cfg, World(live=("w1",)), "w1", "w2", dry_run=True) == 0
    assert "live tmux session, mapping and registries" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("old", "new", "live", "why"),
    [
        ("ghost", "w9", (), "no live session or mapping 'ghost'"),
        ("w1", "w1b", ("w1", "w1b"), "'w1b' is already a live tmux session"),
        ("w1", "w3", (), "a mapping for 'w3' already exists"),
    ],
)
def test_dn_03_the_same_refusals_as_the_real_rename(cfg, old, new, live, why):
    _map(cfg, "w1")
    _map(cfg, "w3")
    with pytest.raises(CctError, match=why):
        rename.rename_session(cfg, World(live=live), old, new, dry_run=True)
    assert mapping.exists(cfg, "w1") and mapping.exists(cfg, "w3")  # and nothing moved


def test_dn_04_rename_fleet_reports_each_member_and_writes_nothing(cfg, monkeypatch):
    monkeypatch.setattr(rename, "_fleet_members", lambda c, f: ["alpha", "alpha-dev", "other"])
    monkeypatch.setattr(lifecycle, "self_session_name", lambda c, w: "")
    for n in ("alpha", "alpha-dev", "beta-dev"):  # beta-dev blocks alpha-dev's new name
        _map(cfg, n)
    _map(cfg, "beta-dev")
    out = io.StringIO()
    assert rename.rename_fleet(cfg, World(), "alpha", "beta", out=out, dry_run=True) == 0
    text = out.getvalue()
    assert "alpha -> beta (3 member(s))" in text
    assert "no 'alpha' prefix; fleet-retag only" in text  # `other`
    assert "would FAIL: alpha-dev -> beta-dev" in text  # the collision the real run would hit
    assert "dry run: nothing renamed" in text
    assert mapping.exists(cfg, "alpha") and mapping.exists(cfg, "alpha-dev")
    assert not mapping.exists(cfg, "beta")


def test_dn_05_rename_fleet_dry_run_of_an_unknown_fleet_still_refuses(cfg):
    with pytest.raises(CctError, match="no agents tagged fleet='nope'"):
        rename.rename_fleet(cfg, World(), "nope", "new", dry_run=True)


def test_dn_06_tag_shows_the_result_and_the_same_notes_and_writes_nothing(cfg, capsys):
    _map(cfg, "w1", tags=["a"])
    out = io.StringIO()
    assert tags.tag(cfg, World(), "w1", ["+b", "+a", "-zz"], out=out, dry_run=True) == 0
    assert out.getvalue() == "cct tag: would set tags of 'w1' to: a b\n"
    err = capsys.readouterr().err
    assert "'a' already set (no-op)" in err and "'zz' not set" in err
    assert (mapping.load(cfg, "w1") or {}).get("tags") == ["a"]


def test_dn_07_tag_with_no_tags_left_says_so(cfg):
    _map(cfg, "w1", tags=["a"])
    out = io.StringIO()
    tags.tag(cfg, World(), "w1", ["-a"], out=out, dry_run=True)
    assert out.getvalue() == "cct tag: would set tags of 'w1' to: (no tags)\n"


def test_dn_08_the_cli_verbs_take_the_flag_and_forward_it(cfg, monkeypatch):
    seen = {}
    monkeypatch.setattr(tags, "tag", lambda c, w, n, ops, **kw: seen.update(tag=(n, ops, kw)) or 0)
    assert cli.cmd_tag(cfg, ["w1", "+x", "--dry-run"]) == 0
    assert seen["tag"] == ("w1", ["+x"], {"dry_run": True})
    monkeypatch.setattr(
        rename, "rename_session", lambda c, w, o, n, **kw: seen.update(rn=(o, n, kw)) or 0
    )
    assert cli.cmd_rename(cfg, ["w1", "--dry-run", "w2"]) == 0
    assert seen["rn"] == ("w1", "w2", {"dry_run": True})
    monkeypatch.setattr(
        rename, "rename_fleet", lambda c, w, o, n, **kw: seen.update(rf=(o, n, kw)) or 0
    )
    assert cli.cmd_rename_fleet(cfg, ["a", "b", "--dry-run"]) == 0
    assert seen["rf"][:2] == ("a", "b") and seen["rf"][2]["dry_run"] is True


def test_dn_09_a_plain_call_is_unchanged(cfg, monkeypatch):
    seen = {}
    monkeypatch.setattr(tags, "tag", lambda c, w, n, ops, **kw: seen.update(tag=kw) or 0)
    cli.cmd_tag(cfg, ["w1", "+x"])
    assert seen["tag"] == {"dry_run": False}
    monkeypatch.setattr(rename, "rename_session", lambda c, w, o, n, **kw: seen.update(rn=kw) or 0)
    cli.cmd_rename(cfg, ["w1", "w2"])
    assert seen["rn"] == {}  # the real call carries no new keyword
    monkeypatch.setattr(rename, "rename_fleet", lambda c, w, o, n, **kw: seen.update(rf=kw) or 0)
    cli.cmd_rename_fleet(cfg, ["a", "b"])
    assert seen["rf"] == {"out": None, "dry_run": False}
    for argv in ([], ["only"]):
        for fn, why in (
            (cli.cmd_rename, "usage: cct rename <old> <new>"),
            (cli.cmd_rename_fleet, "usage: cct rename-fleet <old-fleet>"),
        ):
            with pytest.raises(CctError, match=why):
                fn(cfg, argv)
    with pytest.raises(CctError, match="usage: cct tag <name>"):
        cli.cmd_tag(cfg, ["--dry-run"])


class QuietTmux:
    """Records nothing, answers 'no such session': enough for verbs that find nothing live."""

    def has_session(self, name):
        return False


class QuietWorld(World):
    def __init__(self):
        super().__init__()
        self.tmux = QuietTmux()


def test_dn_10_without_the_flag_the_same_calls_really_change_things(cfg, monkeypatch):
    """The other side of the flag (so a narrow run exercises both): a plain tag and a plain
    rename of a dormant session write the mapping; a plain rename-fleet renames its member."""
    monkeypatch.setattr(lifecycle, "self_session_name", lambda c, w: "")
    _map(cfg, "w1")
    tags.tag(cfg, QuietWorld(), "w1", ["+x"], out=io.StringIO())
    assert (mapping.load(cfg, "w1") or {}).get("tags") == ["x"]
    assert rename.rename_session(cfg, QuietWorld(), "w1", "w2", send_tui=False) == 0
    assert mapping.exists(cfg, "w2") and not mapping.exists(cfg, "w1")
    monkeypatch.setattr(rename, "_fleet_members", lambda c, f: ["alpha-dev"])
    _map(cfg, "alpha-dev")
    assert rename.rename_fleet(cfg, QuietWorld(), "alpha", "beta", out=io.StringIO()) == 0
    assert mapping.exists(cfg, "beta-dev") and not mapping.exists(cfg, "alpha-dev")
