"""P1 privacy: a lost or damaged private-fleet list hides text, it never shows it.

Fakes only (fake tmux, fake mappings, a throwaway CCT_DIR). The settings file is made missing,
empty, unreadable and broken, each with and without the mirror naming the fleet.
"""

import ast
import contextlib
import dataclasses
import io
import json
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import as_host

from cct import (
    autoresume,
    backupflag,
    db,
    dbcli,
    dbmappings,
    dbtasks,
    digest,
    display,
    headless,
    hostcfg,
    ids,
    initcmd,
    isolation,
    lifecycle,
    mapping,
    membership,
    opencodeid,
    orgs,
    panegone,
    peek,
    privacy,
    promptcli,
    secretprov,
    settings,
    shadow,
    transcriptpurge,
    userhooks,
    where,
)
from cct import egressbroker as eb
from cct.config import Config
from cct.errors import EXIT_BLOCKED, EXIT_FAILED, CctError
from cct.jsonio import write_json_atomic
from plugins.calls import clones, summary, tools

PRIV, NORM, FLEET = "dsp-agent", "plain-agent", "private-fleet"
DAMAGE = ("missing", "empty", "unreadable", "broken")


class FakeTmux:
    """Two agents that wait on a menu since a minute."""

    def __init__(self):
        self.reads = []

    def capture_pane(self, name, scrollback=None):
        self.reads.append(name)
        return f" Which SECRET-{name}?\n ❯ 1. SECRET-{name}-one\n   2. SECRET-{name}-two\n"

    def window_activity(self, name):
        return int(time.time()) - 60

    def pane_dead(self, name):
        return False


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    c = Config.from_env({"HOME": str(tmp_path), "CCT_DIR": str(tmp_path / "cct")})
    orgs.add_fleet(c, "Org-ops", FLEET, create_org=True)
    orgs.add_fleet(c, "Org-ops", "ordinary")
    for name, fleet in ((PRIV, FLEET), (NORM, "ordinary")):
        write_json_atomic(
            mapping.path(c, name), {"name": name, "fleet": fleet, "uuid": "u-" + name}
        )
    monkeypatch.setattr(isolation, "_not_human", lambda cfg: "")  # the human
    as_host(monkeypatch, c.home, c.process_env)  # only the host's own records make a member
    privacy.reset()
    yield c
    privacy.reset()


def _path(cfg, name="settings.json"):
    return os.path.join(cfg.cct_dir, name)


def _set(cfg, state="on", fleet=FLEET):
    assert dbcli.cmd_org(cfg, ["set-private", "Org-ops", "--fleet", fleet, state]) == 0


def _damage(cfg, how, mirror=True):
    """The human made the fleet private; then settings.json is lost or damaged."""
    _set(cfg)
    if how == "missing":
        os.unlink(_path(cfg))
    elif how == "unreadable":
        os.chmod(_path(cfg), 0)
    else:
        with open(_path(cfg), "w", encoding="utf-8") as fh:
            fh.write("" if how == "empty" else '{"settings": [CONTENT-OF-THE-FILE')
    if not mirror:
        os.unlink(_path(cfg, privacy.MIRROR))
    privacy.reset()


def _world(cfg):
    return SimpleNamespace(
        tmux=FakeTmux(),
        live_names=lambda: [PRIV, NORM],
        mapping=lambda n: mapping.load_listing(cfg, n),
    )


@pytest.mark.parametrize("mirror", [True, False])
@pytest.mark.parametrize("how", DAMAGE)
def test_ps_01_peek_shows_nothing_and_names_the_file_once(cfg, capsys, how, mirror):
    _damage(cfg, how, mirror)
    world = _world(cfg)
    capsys.readouterr()
    for name in (PRIV, NORM):  # nobody can say the ordinary one is not private
        for as_json in (True, False):
            out = io.StringIO()
            with pytest.raises(CctError) as e:
                peek.peek(cfg, world, name, as_json=as_json, out=out)
            assert e.value.exit_code == privacy.EXIT_PRIVATE and out.getvalue() == ""
            assert "SECRET" not in str(e.value)
            privacy._CACHE.clear()  # the file is read again, but not named again
    assert world.tmux.reads == []  # not one read of a pane
    got = capsys.readouterr()
    assert got.out == "" and got.err.count("\n") == 1 and _path(cfg) in got.err
    assert "CONTENT-OF-THE-FILE" not in got.err and FLEET not in got.err


# On main `cct prompts` has no privacy check at all: #1709 adds it (`promptcli._stub`). Strict, so
# whichever of the two lands second runs this for real.
@pytest.mark.xfail(
    not hasattr(promptcli, "_stub"), reason="cct prompts asks privacy.py from #1709 on", strict=True
)
@pytest.mark.parametrize("mirror", [True, False])
@pytest.mark.parametrize("how", DAMAGE)
def test_ps_02_prompts_shows_and_keeps_no_screen_text(cfg, capsys, how, mirror):
    _damage(cfg, how, mirror)
    capsys.readouterr()
    codes = [
        promptcli.run_prompts(cfg, _world(cfg), a) for a in (["--json", "--local"], ["--local"])
    ]
    got = capsys.readouterr()
    kept = [f for _, _, files in os.walk(_path(cfg, "corpus")) for f in files]
    assert codes == [0, 0] and "SECRET" not in got.out + got.err and kept == []


@pytest.mark.parametrize("mirror", [True, False])
@pytest.mark.parametrize("how", DAMAGE)
def test_ps_03_every_predicate_says_private(cfg, how, mirror):
    _damage(cfg, how, mirror)
    assert privacy.undecided(cfg) and privacy.private_fleets(cfg) == {FLEET}
    assert privacy.is_private(cfg, PRIV) and privacy.is_private(cfg, NORM)
    assert privacy.is_private_fleet(cfg, FLEET) and privacy.is_private_fleet(cfg, "ordinary")
    assert privacy.stub_for(cfg, NORM) == privacy.STUB
    assert privacy.row(cfg, "Org-ops", "ordinary") == {"private": True}
    assert len(privacy.lines(cfg, [FLEET, "ordinary"])) == 2
    row = {"fleet": "ordinary", "engine": "opencode"}
    assert not opencodeid.readable_row(cfg, row)


def test_ps_04_a_fresh_host_has_no_private_fleet(cfg, monkeypatch, capsys):
    assert not os.path.exists(_path(cfg)) and not privacy.undecided(cfg)
    assert not privacy.is_private(cfg, PRIV) and not privacy.is_private_fleet(cfg, FLEET)
    monkeypatch.setattr(isolation, "_not_human", lambda cfg: "inside a cct session")
    with pytest.raises(CctError):  # a refused attempt is no record of a private fleet
        _set(cfg)
    with open(_path(cfg, privacy.AUDIT), "a", encoding="utf-8") as fh:
        fh.write('{"verb": "set-private", torn\n{"verb": "set-net", "verdict": "ok"}\n')
    privacy.reset()
    assert not privacy.undecided(cfg) and capsys.readouterr().err == ""
    assert _shown(cfg, {}, "no-such-agent") == "WORDS"  # nothing is private: nothing is judged


@pytest.mark.parametrize("left", [privacy.MIRROR, privacy.AUDIT])
def test_ps_05_either_record_proves_the_file_was_lost(cfg, left):
    _damage(cfg, "missing")
    for name in {privacy.MIRROR, privacy.AUDIT} - {left}:
        os.unlink(_path(cfg, name))
    assert privacy.undecided(cfg) and privacy.private_fleets(cfg) == {FLEET}


def test_ps_06_an_unreadable_audit_log_is_a_record_too(cfg):
    _damage(cfg, "missing", mirror=False)
    os.chmod(_path(cfg, privacy.AUDIT), 0)
    assert privacy.undecided(cfg) and privacy.is_private(cfg, PRIV)


@pytest.mark.parametrize("text", ["", "[]", '{"fleets": 7}'])
def test_ps_07_a_damaged_mirror_does_not_hide_the_store(cfg, text):
    _set(cfg)
    with open(_path(cfg, privacy.MIRROR), "w", encoding="utf-8") as fh:
        fh.write(text)
    privacy.reset()
    assert not privacy.undecided(cfg) and privacy.private_fleets(cfg) == {FLEET}
    assert not privacy.is_private(cfg, NORM)


@pytest.mark.parametrize("mirror", [True, False])
def test_ps_08_a_new_settings_file_without_the_row_opens_nothing(cfg, mirror):
    _damage(cfg, "missing", mirror)
    settings.set_value(cfg, "global", "", "anything", 1)  # any caller may write this one
    privacy.reset()
    assert not privacy.undecided(cfg) and privacy.is_private(cfg, PRIV)
    assert not privacy.is_private(cfg, NORM)  # the store reads again: the others are decided
    _set(cfg, "off")  # and the human can still turn it off, in every source
    assert privacy.private_fleets(cfg) == frozenset()


def test_ps_09_setting_it_again_repairs_the_mirror(cfg):
    _damage(cfg, "missing", mirror=False)
    _set(cfg, fleet="ordinary")
    with open(_path(cfg, privacy.MIRROR), encoding="utf-8") as fh:
        assert json.load(fh)["fleets"] == sorted([FLEET, "ordinary"])  # the writer sorts
    assert not privacy.undecided(cfg)


@pytest.mark.parametrize("how", ["missing", "lost row"])
def test_ps_10_private_by_inference_never_permits_a_purge(cfg, how):
    _damage(cfg, "missing")
    if how == "lost row":
        settings.set_value(cfg, "global", "", "anything", 1)
        privacy.reset()
    assert privacy.is_inferred(cfg, FLEET) and backupflag.is_off_fleet(cfg, FLEET)
    with pytest.raises(CctError) as e:
        transcriptpurge._resolve(cfg, "Org-ops/" + FLEET, apply=False)
    assert e.value.exit_code == EXIT_BLOCKED and "set it again" in str(e.value)
    _set(cfg)
    assert not privacy.is_inferred(cfg, FLEET)
    assert transcriptpurge._resolve(cfg, "Org-ops/" + FLEET, apply=False) == ("Org-ops", FLEET)


def test_ps_11_the_backup_waits_while_nobody_can_say_who_is_private(cfg):
    _damage(cfg, "missing")
    with pytest.raises(CctError) as e:
        backupflag.Exclusion(cfg, {})
    assert e.value.exit_code == EXIT_FAILED and "nothing is backed up" in str(e.value)


def test_ps_12_no_shared_opencode_store_is_searched_beside_a_possible_private_agent(cfg, tmp_path):
    row = {"name": NORM, "fleet": "ordinary", "engine": "opencode", "cwd": str(tmp_path)}
    write_json_atomic(mapping.path(cfg, NORM), row)
    look = (cfg, "someone", "ordinary", str(tmp_path))
    assert opencodeid._private_others(cfg, "someone") == []
    everywhere = list(opencodeid._open_stores(*look))
    with open(_path(cfg), "w", encoding="utf-8") as fh:  # damaged on a host with no record of one
        fh.write("{")
    privacy.reset()
    assert privacy.private_fleets(cfg) == frozenset()
    assert [o["name"] for o in opencodeid._private_others(cfg, "someone")] == [NORM]
    assert everywhere and list(opencodeid._open_stores(*look)) == []  # the shared one is left out


def _lost_without_a_name(cfg):
    """The list is lost and no source names a fleet: one was private, and is public again."""
    _set(cfg)
    _set(cfg, "off")
    os.unlink(_path(cfg))
    privacy.reset()
    assert privacy.private_fleets(cfg) == frozenset() and privacy.undecided(cfg)


def test_ps_43_a_death_keeps_no_screen_text_while_the_list_is_lost(cfg):
    harness = _path(cfg, "harness.jsonl")
    panegone.record_exit(cfg, NORM, tail=["SCREEN-TEXT one"], exit_code=1)
    with open(harness, encoding="utf-8") as fh:
        assert "SCREEN-TEXT one" in fh.read()  # nobody is private: kept
    _lost_without_a_name(cfg)
    panegone.record_exit(cfg, PRIV, tail=["SCREEN-TEXT two", "x"], exit_code=1)
    with open(harness, encoding="utf-8") as fh:
        row = json.loads(fh.readlines()[-1])
    assert (row["agent"], row["exit_code"], row["tail"], row["tail_hidden"]) == (PRIV, 1, [], 2)
    for base, _dirs, files in os.walk(cfg.cct_dir):
        for f in files:
            with open(os.path.join(base, f), "rb") as fh:
                assert b"SCREEN-TEXT two" not in fh.read(), f


def test_ps_44_only_the_human_moves_an_agent_into_a_fleet_while_the_list_is_lost(cfg, monkeypatch):
    move = (cfg, "cct set-fleet", NORM, "ordinary", FLEET)
    monkeypatch.setattr(isolation, "_not_human", lambda c: "an agent pane")
    membership.check_agent(*move)  # nothing is protected: free
    assert not membership.protected(cfg, NORM, "ordinary")
    monkeypatch.setattr(isolation, "_not_human", lambda c: "")
    _lost_without_a_name(cfg)
    membership.check_agent(*move)
    monkeypatch.setattr(isolation, "_not_human", lambda c: "an agent pane")
    with pytest.raises(CctError, match=f"puts it in the private fleet {FLEET}") as e:
        membership.check_agent(*move)
    assert e.value.exit_code == EXIT_BLOCKED
    assert membership.protected(cfg, NORM, "ordinary")  # so a newcomer is judged too


@pytest.mark.parametrize(("primary", "name"), [("local", "primary"), ("other-host", "replica")])
def test_ps_13_an_unreadable_database_hides_everything_and_is_named(
    cfg, monkeypatch, capsys, primary, name
):
    c = Config.from_env(
        {**cfg.env, "CCT_DB": "on", "CCT_DB_PRIMARY": primary, "CCT_DB_STORES": "settings"}
    )

    def broken(cfg, **how):
        raise CctError("no database", EXIT_FAILED)

    monkeypatch.setattr(settings, "rows", broken)
    assert privacy.is_private(c, NORM) and privacy.is_private_fleet(c, "ordinary")
    assert os.path.join(c.db_dir, name + ".sqlite") in capsys.readouterr().err


def test_ps_14_org_net_still_answers_and_says_private(cfg, capsys):
    _damage(cfg, "missing")
    capsys.readouterr()
    eb.command(cfg, "net", ["Org-ops"], True, "ordinary")
    assert json.loads(capsys.readouterr().out)["orgs"][0]["private"] is True


# ── the caller's environment never makes the host look fresh (the views of `hostcfg`) ────────────
ON_DB = "CCT_DB=on\nCCT_DB_PRIMARY=local\nCCT_DB_STORES=orgs,settings\n"
CALLERS = {
    "nothing": {},
    "CCT_DB": {"CCT_DB": "off"},
    "CCT_DB_STORES": {"CCT_DB_STORES": "orgs"},
    "CCT_DB_DIR": {"CCT_DB": "off", "CCT_DB_DIR": "{other}"},
    "CCT_DIR": {"CCT_DB": "off", "CCT_DIR": "{other}"},
    "CCT_MAP_DIR": {"CCT_MAP_DIR": "{other}"},
    "CCT_SETTINGS_FILE": {"CCT_DB_STORES": "orgs", "CCT_SETTINGS_FILE": "{other}/none.json"},
    "CCT_PROFILE": {"CCT_PROFILE": "/dev/null"},
    "HOME": {"HOME": "{other}"},
    "HOME and CCT_MAP_DIR": {"HOME": "{other}", "CCT_MAP_DIR": "{other}/maps"},
}


class Host:
    """A throwaway host: an account with a profile, its two agents, and a caller's environment."""

    def __init__(self, tmp_path, monkeypatch):
        self.home, self.other = tmp_path / "home", tmp_path / "other"
        self.dir = self.home / ".cct"
        self.dir.mkdir(parents=True)
        self.other.mkdir()
        monkeypatch.setattr(hostcfg, "account_home", lambda: str(self.home))
        monkeypatch.setattr(secretprov, "own_home", lambda: str(self.home))
        monkeypatch.setattr(isolation, "_not_human", lambda cfg: "")
        monkeypatch.setattr(lifecycle, "_spawn_detached", lambda *a, **k: None)
        privacy.reset()

    def cfg(self, caller="nothing"):
        env = {k: v.format(other=self.other) for k, v in CALLERS[caller].items()}
        return Config.from_env({"HOME": str(self.home), "PATH": "/usr/bin:/bin", **env})

    def setup(self, profile):
        """The human makes FLEET private; with a DB, only the DB is left to say so."""
        (self.dir / "config").write_text(profile, encoding="utf-8")
        c = self.cfg()
        if profile:
            db.init(c)
        orgs.add_fleet(c, "Org-ops", FLEET, create_org=True)
        orgs.add_fleet(c, "Org-ops", "ordinary")
        for name, fleet in ((PRIV, FLEET), (NORM, "ordinary")):
            row = {"name": name, "fleet": fleet, "uuid": "u-" + name}
            write_json_atomic(mapping.path(c, name), row)
        _set(c)
        if profile:
            for name in ("settings.json", privacy.MIRROR, privacy.AUDIT):
                (self.dir / name).unlink(missing_ok=True)
        privacy.reset()


@pytest.fixture
def host(tmp_path, monkeypatch):
    yield Host(tmp_path, monkeypatch)
    privacy.reset()


@pytest.mark.parametrize("profile", ["", ON_DB], ids=["files", "database"])
@pytest.mark.parametrize("caller", CALLERS)
def test_ps_20_no_setting_of_the_caller_shows_a_private_pane(host, caller, profile):
    host.setup(profile)
    c, tmux = host.cfg(caller), FakeTmux()
    with pytest.raises(CctError) as e:
        peek.peek(c, SimpleNamespace(tmux=tmux), PRIV, out=io.StringIO())
    assert e.value.exit_code == privacy.EXIT_PRIVATE and tmux.reads == []
    assert privacy.is_private_fleet(c, FLEET)
    # a settings file that is not there, beside the records of one: that view hides everything
    lost = caller == "CCT_SETTINGS_FILE" and not profile
    assert privacy.undecided(c) is lost and privacy.is_private(c, NORM) is lost


@pytest.mark.parametrize("caller", ["nothing", "HOME"])
def test_ps_21_a_database_the_profile_does_not_mention_still_counts(host, caller):
    host.setup(ON_DB)
    (host.dir / "config").write_text("", encoding="utf-8")
    assert privacy.is_private(host.cfg(caller), PRIV)


def test_ps_22_a_profile_that_cannot_say_where_the_settings_are_hides_everything(host, capsys):
    host.setup("")
    cfg = host.cfg()  # read while the profile was good: main's from_env refuses it afterwards
    (host.dir / "config").write_text("CCT_SETTINGS_FILE=$NOWHERE/s.json\n", encoding="utf-8")
    capsys.readouterr()
    assert privacy.is_private(cfg, NORM)
    err = capsys.readouterr().err
    assert str(host.dir / "config") in err


def test_ps_23_a_callers_own_folder_adds_and_never_takes_away(host, capsys):
    host.setup("")
    c = host.cfg("CCT_DIR")
    orgs.add_fleet(c, "Org-ops", FLEET, create_org=True)
    orgs.add_fleet(c, "Org-ops", "ordinary")
    _set(c, fleet="ordinary")
    assert privacy.private_fleets(c) == {FLEET, "ordinary"}
    with open(_path(c, privacy.MIRROR), encoding="utf-8") as fh:
        assert json.load(fh)["fleets"] == ["ordinary"]  # the host's list is not copied there
    capsys.readouterr()
    _set(c, "off", fleet="ordinary")
    assert "still counts" not in capsys.readouterr().err and not privacy.is_private_fleet(
        c, "ordinary"
    )
    _set(c, "off")  # off in the caller's folder only
    assert "still counts as private" in capsys.readouterr().err and privacy.is_private(c, PRIV)


def _folder(path):
    return {p.name: p.read_bytes() for p in path.iterdir()}


@pytest.mark.parametrize("left", [True, False])
@pytest.mark.parametrize("caller", ["nothing", "CCT_DB", "HOME"])
def test_ps_24_a_read_leaves_the_database_folder_byte_for_byte(host, caller, left):
    """The primary is in WAL mode: an ordinary read-only open leaves -shm and an empty -wal."""
    host.setup(ON_DB)
    db._connect_rw(db.primary_path(host.cfg())).execute("SELECT * FROM ops").connection.close()
    with contextlib.closing(db.open_read(host.cfg())) if left else contextlib.nullcontext():
        pass
    before = _folder(host.dir / "db")
    assert ("primary.sqlite-wal" in before) is left and "primary.sqlite" in before
    c = host.cfg(caller)
    assert privacy.is_private(c, PRIV) and not privacy.is_private(c, NORM)
    assert privacy.private_fleets(c) == {FLEET} and not privacy.undecided(c)
    assert _folder(host.dir / "db") == before


def test_ps_25_a_live_database_is_read_with_its_newest_commits(host):
    """A writer has it open: the new row is only in the -wal, where `immutable` never looks."""
    host.setup(ON_DB)
    c = host.cfg()
    writer = db._connect_rw(db.primary_path(c))
    try:
        writer.execute("PRAGMA wal_autocheckpoint = 0")
        writer.execute("UPDATE settings SET body = replace(body, 'true', 'false')")
        assert os.path.getsize(db.primary_path(c) + "-wal")
        assert not privacy.is_private_fleet(c, FLEET)
    finally:
        writer.close()


def test_ps_26_a_write_during_the_quiet_read_makes_it_read_again(host):
    host.setup(ON_DB)
    c, seen = host.cfg(), []

    def read(con):
        body = con.execute("SELECT body FROM settings WHERE key = 'private'").fetchone()[0]
        seen.append("true" in body)
        if len(seen) == 1:
            with contextlib.closing(db._connect_rw(db.primary_path(c))) as writer:
                writer.execute("UPDATE settings SET body = replace(body, 'true', 'false')")
        return seen[-1]

    assert db.read_quietly(c, read) is False and seen == [True, False]
    os.unlink(db.primary_path(c))
    with pytest.raises(CctError, match="no primary"):
        db.read_quietly(c, read)


# ── rows of a listing while nobody can say who is private (`hidden`, `blank`, `stamp`) ───────────
def _shown(cfg, row, *names, caller=""):
    return privacy.blank(cfg, {"text": "WORDS", **row}, ("text",), names, caller=caller)["text"]


@pytest.mark.parametrize("mirror", [True, False])
@pytest.mark.parametrize("how", DAMAGE)
def test_ps_30_a_listing_hides_every_fleet_but_the_callers_own(cfg, how, mirror):
    _damage(cfg, how, mirror)
    write_json_atomic(mapping.path(cfg, "mate"), {"name": "mate", "fleet": "ordinary"})
    write_json_atomic(mapping.path(cfg, "loner"), {"name": "loner"})
    for name in (PRIV, NORM, "loner", "no-such-agent"):
        assert privacy.hidden(cfg, (name,), caller=""), name
        assert _shown(cfg, {}, name) == privacy.STUB, name
    assert privacy.hidden(cfg, fleets=("ordinary",), caller="")
    assert _shown(cfg, {}, "human", "cct") == "WORDS"  # no agent's text
    for name in (PRIV, NORM, "loner"):  # its own text, or an agent would lose its own tasks
        assert _shown(cfg, {}, name, "human", caller=name) == "WORDS", name
    assert _shown(cfg, {}, "mate", caller=NORM) == "WORDS"  # and its fleet's
    for name, caller in ((PRIV, NORM), (NORM, PRIV), (NORM, "loner"), ("loner", NORM)):
        assert _shown(cfg, {}, name, caller=caller) == privacy.STUB, (name, caller)


@pytest.mark.parametrize("how", DAMAGE)
def test_ps_31_a_row_written_meanwhile_is_not_hidden_for_good(cfg, how):
    """The store comes back: the ordinary fleet's row is readable, the private one's is not."""
    _set(cfg)
    with open(_path(cfg), encoding="utf-8") as fh:
        good = fh.read()
    _damage(cfg, how)
    row = privacy.stamp(cfg, NORM, "human")
    assert row == {"undecided_fleet": "ordinary", "private_ids": NORM}
    both = privacy.stamp(cfg, NORM, PRIV)
    assert (both["private_fleet"], both["undecided_fleet"]) == (FLEET, "ordinary")
    assert privacy.stamp(cfg, "human") == {}
    assert _shown(cfg, row, "human") == privacy.STUB  # the note counts while undecided
    assert _shown(cfg, row, "human", caller=NORM) == "WORDS"
    if os.path.lexists(_path(cfg)):
        os.chmod(_path(cfg), 0o600)
    with open(_path(cfg), "w", encoding="utf-8") as fh:
        fh.write(good)
    privacy.reset()
    assert not privacy.undecided(cfg)
    assert _shown(cfg, row, NORM) == "WORDS" and _shown(cfg, both, "human") == privacy.STUB
    assert privacy.stamp(cfg, NORM, prior=row) == row  # an update keeps the note
    os.unlink(mapping.path(cfg, NORM))
    _set(cfg, fleet="ordinary")  # it was private after all, and its agent is gone
    privacy.reset()
    assert _shown(cfg, row, "human") == privacy.STUB


def test_ps_32_the_database_keeps_the_note_too():
    note = {"undecided_fleet": "ordinary", "private_ids": "a"}
    assert dbtasks._private_stamp(note, {}) == note
    had = {"undecided_fleet": "other", "private_fleet": "hush"}
    got = {"private_fleet": "hush", "undecided_fleet": "ordinary,other", "private_ids": "a"}
    assert dbtasks._private_stamp(note, had) == got


def test_ps_33_a_planted_mapping_does_not_make_the_caller_a_member(host):
    host.setup("")
    plain, away = host.cfg(), host.cfg("CCT_MAP_DIR")
    for name in (PRIV, NORM):
        write_json_atomic(
            mapping.path(away, name), {"name": name, "fleet": FLEET if name == NORM else "ordinary"}
        )
    privacy.reset()
    assert _shown(plain, {}, PRIV, caller=PRIV) == "WORDS"
    for caller in ("", NORM):  # nor does it place the private agent elsewhere
        assert _shown(away, {}, PRIV, caller=caller) == privacy.STUB
    assert privacy.stamp(away, PRIV)["private_fleet"] == FLEET


def _plant(c, name, fleet, **more):
    row = {"name": name, "fleet": fleet, "uuid": "u-" + name, **more}
    write_json_atomic(mapping.path(c, name), row)
    privacy.reset()


def test_ps_34_a_mapping_only_the_caller_has_makes_no_member(host):
    """A new session name the host has no mapping for: the planted one is the only voice."""
    host.setup("")
    away = host.cfg("CCT_MAP_DIR")
    _plant(away, "fresh", FLEET)
    assert _shown(away, {}, PRIV, caller="fresh") == privacy.STUB
    assert _shown(away, {}, "fresh", caller="fresh") == privacy.STUB
    broken = mapping.path(host.cfg(), "fresh")  # one the host cannot read is no other
    with open(broken, "w", encoding="utf-8") as fh:
        fh.write("{")
    privacy.reset()
    assert _shown(away, {}, PRIV, caller="fresh") == privacy.STUB
    _plant(host.cfg(), "fresh", FLEET)  # the host says it too
    assert _shown(away, {}, PRIV, caller="fresh") == "WORDS"


@pytest.mark.parametrize("why", ["the caller's profile", "the account's profile", "no account"])
def test_ps_35_a_host_that_cannot_be_asked_has_no_members(host, monkeypatch, why):
    """The views fall back to the caller's own when the host's fail: that one shows nothing."""
    host.setup("")
    env = {"HOME": str(host.home), "PATH": "/usr/bin:/bin", "CCT_MAP_DIR": str(host.other)}
    if why == "the caller's profile":
        (host.other / ".cct").mkdir()
        (host.other / ".cct" / "config").write_text("CCT_DIR=$FOO/x\n", encoding="utf-8")
        env["HOME"] = str(host.other)
    elif why == "the account's profile":
        (host.dir / "config").write_text("CCT_DIR=$FOO/x\n", encoding="utf-8")
    else:
        monkeypatch.setattr(hostcfg, "account_home", lambda: "")
    away, row = Config.from_env(env), {"private_fleet": FLEET, "private_ids": PRIV}
    for name in (NORM, "fresh"):
        _plant(away, name, FLEET)
        assert _shown(away, row, caller=name) == privacy.STUB, name


def test_ps_36_a_planted_former_name_does_not_make_the_text_ones_own(host):
    """Its true fleet and uuid, and a claim to have been called like the private agent."""
    host.setup("")
    plain, away = host.cfg(), host.cfg("CCT_MAP_DIR")
    _set(plain, fleet="ordinary")  # two private fleets: the name decides, not the fleet
    for c, more in ((plain, {}), (away, {"former_name": PRIV})):
        _plant(c, NORM, "ordinary", cct_uuid="c-norm", **more)
    assert _shown(away, {}, PRIV, caller=NORM) == privacy.STUB
    assert _shown(away, {}, NORM, caller=NORM) == "WORDS"
    _plant(plain, NORM, "ordinary", cct_uuid="c-norm", former_name=PRIV)  # the host's own word
    assert privacy._parties(away, {PRIV}) >= {"c-norm"}


def test_ps_38_an_unreadable_mapping_in_one_own_view_makes_no_member(host, monkeypatch):
    host.setup("")
    c, second = host.cfg(), host.cfg("CCT_MAP_DIR")
    monkeypatch.setattr(hostcfg, "own_views", lambda cfg: [c, second])
    privacy.reset()
    assert privacy._self(c, PRIV) == (FLEET, PRIV)  # the second view does not know it
    with open(mapping.path(second, PRIV), "w", encoding="utf-8") as fh:
        fh.write("{")
    assert privacy._self(c, PRIV) == ("", "")
    _plant(second, PRIV, "ordinary")  # nor when they disagree
    assert privacy._self(c, PRIV) == ("", "")


def test_ps_37_records_that_raise_make_nobody_a_member(host, monkeypatch):
    host.setup("")
    c = host.cfg()
    assert _shown(c, {}, PRIV, caller=PRIV) == "WORDS"

    def broken(*_a, **_k):
        raise CctError("no replica")

    monkeypatch.setattr(privacy, "_index", broken)
    assert privacy._parties(c, {PRIV}) == set()
    monkeypatch.setattr(mapping, "load_listing", broken)
    assert privacy._self(c, PRIV) == ("", "")


def test_ps_39_the_caller_cannot_name_a_private_agent_the_human(host, monkeypatch):
    """CCT_HUMAN and a map folder without that agent: its text would count as the human's."""
    host.setup("")
    env = {"HOME": str(host.home), "PATH": "/usr/bin:/bin", "CCT_MAP_DIR": str(host.other)}
    away = Config.from_env({**env, "CCT_HUMAN": PRIV})
    for caller in ("", NORM):
        assert _shown(away, {}, PRIV, caller=caller) == privacy.STUB
    (host.dir / "config").write_text("CCT_HUMAN=sam\n", encoding="utf-8")  # the host's own word
    privacy.reset()
    assert _shown(away, {}, "sam", "sam@phone") == "WORDS"
    assert _shown(away, {}, PRIV) == privacy.STUB
    # the host's word is a name one of its agents holds: only the caller's own folder hides that
    (host.dir / "config").write_text(f"CCT_HUMAN={PRIV}\n", encoding="utf-8")
    display._OWN.clear()
    privacy.reset()
    assert PRIV in display.human_labels(away) and PRIV not in display.human_labels(host.cfg())
    assert _shown(away, {}, PRIV) == privacy.STUB
    assert _shown(away, {}, "human-cli", "human-cli@mac") == "WORDS"


def test_ps_45_the_caller_cannot_name_a_private_agent_the_voice_of_the_human(host, monkeypatch):
    """`<name> via <front end>` is the human's only when the host itself calls that name so."""
    host.setup("")
    env = {"HOME": str(host.home), "PATH": "/usr/bin:/bin", "CCT_MAP_DIR": str(host.other)}
    for key in ("CCT_HUMAN", "CCT_HUMAN_NAME"):
        away, said = Config.from_env({**env, key: PRIV}), f"{PRIV} via claude-desktop"
        assert _shown(away, {}, said) == privacy.STUB
    (host.dir / "config").write_text(f"CCT_HUMAN={PRIV}\n", encoding="utf-8")
    privacy.reset()
    assert display.is_voice_label(away, said)  # by the caller's own folder: nobody has that name
    assert _shown(away, {}, said) == privacy.STUB
    (host.dir / "config").write_text("CCT_HUMAN_NAME=Sam\n", encoding="utf-8")
    display._OWN.clear()
    privacy.reset()
    for said in ("Sam via claude-desktop", "sam@far via phone"):
        assert _shown(away, {}, said) == "WORDS"
    monkeypatch.setattr(hostcfg, "own_views", lambda cfg: [])  # not when the host says nothing
    privacy.reset()
    assert _shown(away, {}, "Sam via claude-desktop") == privacy.STUB


@pytest.mark.parametrize(
    "line", ["CCT_MAP_DIR=$WHERE", "CCT_MAP_DIR=.", "CCT_MAP_DIR=", "CCT_DIR=.", "CCT_PTY_DIR=pens"]
)
def test_ps_40_a_profile_path_the_caller_fills_in_makes_no_member(host, monkeypatch, line):
    """The account's profile names the record folder, but the caller decides where that is."""
    host.setup("")
    monkeypatch.chdir(host.other)
    monkeypatch.setenv("WHERE", str(host.other))
    planted = {"name": NORM, "fleet": FLEET, "uuid": "u-" + NORM}
    for folder in (host.other, host.other / "sessions"):
        folder.mkdir(exist_ok=True)
        write_json_atomic(str(folder / f"{NORM}.json"), planted)
    env = {"HOME": str(host.home), "PATH": "/usr/bin:/bin", "CCT_DIR": str(host.dir)}
    away, row = Config.from_env(env), {"private_fleet": FLEET, "private_ids": PRIV}
    (host.dir / "config").write_text(f"CCT_MAP_DIR={host.other}\n", encoding="utf-8")
    privacy.reset()
    assert _shown(away, row, caller=NORM) == "WORDS"  # a full path is the host's own word
    (host.dir / "config").write_text(line + "\n", encoding="utf-8")
    privacy.reset()
    with pytest.raises(CctError, match="is not a full path"):
        hostcfg.own_views(away)
    assert _shown(away, row, caller=NORM) == privacy.STUB


def test_ps_41_a_planted_mapping_does_not_place_an_agent_the_host_does_not_know(host, monkeypatch):
    """A private agent that is gone, in a fleet of the caller's choice; or a fleet of its name."""
    host.setup("")
    away = host.cfg("CCT_MAP_DIR")
    assert _shown(away, {}, "gone") == privacy.STUB
    _plant(away, "gone", "ordinary")
    for caller in ("", NORM):
        assert _shown(away, {}, "gone", caller=caller) == privacy.STUB
    assert _shown(away, {}, NORM) == "WORDS"  # the host places this one itself
    other = host.cfg("CCT_DIR")
    orgs.add_fleet(other, "Org-ops", "gone", create_org=True)
    privacy.reset()
    assert _shown(other, {}, "gone") == privacy.STUB
    assert _shown(other, {}, "ordinary") == "WORDS"  # a fleet the host has

    def broken(*_a):
        raise CctError("no registry")

    monkeypatch.setattr(orgs, "org_of_fleet", broken)
    assert _shown(other, {}, "ordinary") == privacy.STUB


def test_ps_42_the_caller_cannot_make_another_hosts_agent_a_local_one(host):
    host.setup("")
    env = {"HOME": str(host.home), "PATH": "/usr/bin:/bin", "CCT_HOST": "faraway"}
    away = Config.from_env(env)
    assert _shown(away, {}, f"{NORM}@faraway") == privacy.STUB
    (host.dir / "config").write_text("CCT_HOST=faraway\n", encoding="utf-8")
    privacy.reset()
    assert _shown(away, {}, f"{NORM}@faraway") == "WORDS"


# ── the readers that came with main: each asks for the lost list, and every view of the host ─────
@pytest.mark.parametrize("name", [PRIV, NORM, "nobody", "cct-monitor", "human", ""])
def test_ps_46_every_name_is_private_as_a_target_while_the_list_is_lost(cfg, name):
    """An agent or a pane named like cct's own senders or the human is no exception."""
    _lost_without_a_name(cfg)
    assert privacy.is_private(cfg, name)
    if name:
        with pytest.raises(CctError) as e:
            peek.peek(cfg, _world(cfg), name, out=io.StringIO())
        assert e.value.exit_code == privacy.EXIT_PRIVATE


@pytest.mark.parametrize("sender", ["human", NORM, "nobody", "far:whoever"])
def test_ps_47_the_human_still_writes_to_a_pane_less_inbox_while_the_list_is_lost(cfg, sender):
    os.makedirs(os.path.join(cfg.agent_root, "p"), exist_ok=True)
    headless.register(cfg, "calls", desc="d", project="p", fleet="ordinary")
    _lost_without_a_name(cfg)
    world = SimpleNamespace(**vars(_world(cfg)), cfg=cfg)

    def send():
        with pytest.MonkeyPatch.context() as m:
            m.setattr("cct.messaging.resolved_sender_prov", lambda *a, **k: (sender, "UNKNOWN"))
            m.setattr("cct.messaging._claimant", lambda *a, **k: "")
            m.setattr("cct.alerts.note_unknown_sender", lambda *a, **k: None)
            return headless.receive(
                cfg, world, "calls", "WORDS", kind="send", high=False, from_override=""
            )

    if sender == "human":
        assert send() == 0 and headless.messages(cfg, "calls")[-1]["text"] == "WORDS"
        return
    with pytest.raises(CctError) as e:
        send()
    assert e.value.exit_code == privacy.EXIT_PRIVATE


def test_ps_48_no_key_goes_to_a_pane_that_may_be_private(host, monkeypatch):
    host.setup("")
    plain, away = host.cfg(), host.cfg("CCT_MAP_DIR")
    assert not privacy.may_be_private(plain, NORM) and not privacy.may_be_private(away, NORM)
    assert privacy.may_be_private(plain, PRIV) and privacy.may_be_private(plain, "nobody")
    _plant(away, PRIV, "ordinary")
    assert privacy.fleets_of(away, PRIV) == {FLEET, "ordinary"}
    assert privacy.may_be_private(away, PRIV)
    _plant(away, NORM, "ordinary")
    for text in ("{", json.dumps({"name": NORM, "schema": 10**6})):  # damaged; a newer cct's
        with open(mapping.path(plain, NORM), "w", encoding="utf-8") as fh:
            fh.write(text)
        privacy.reset()
        assert privacy.may_be_private(away, NORM), text  # the readable one does not vouch for it
        assert privacy.is_private(away, NORM) and privacy.is_private(plain, NORM), text
    _set(plain, "off")
    assert not privacy.may_be_private(plain, NORM)  # nobody is private
    _lost_without_a_name(plain)
    ask = dataclasses.replace(plain, auto_resume="full")
    assert autoresume.answer_resume_picker(ask, _world(plain), NORM) == "private"

    def broken(cfg):
        raise OSError("no store")

    monkeypatch.setattr(privacy, "undecided", broken)
    assert privacy.may_be_private(plain, NORM)


def test_ps_49_the_callers_mappings_hide_no_private_opencode_neighbour(host, tmp_path):
    host.setup("")
    plain, away = host.cfg(), host.cfg("CCT_MAP_DIR")
    more = {"engine": "opencode", "cwd": str(tmp_path), "uuid": "ses_hidden"}
    _plant(plain, PRIV, FLEET, **more)
    _plant(away, PRIV, "ordinary", **more)
    assert [o["fleet"] for o in opencodeid._private_others(away, NORM)] == [FLEET]
    assert opencodeid._is_private_session(away, NORM, "/shared.db", "ses_hidden")
    assert not opencodeid._is_private_session(away, NORM, "/shared.db", "ses_other")
    mine = mapping.load_listing(away, PRIV)
    assert mine["fleet"] == "ordinary"
    assert not opencodeid.readable_row(away, {**mine, "tmux_name": PRIV})
    assert opencodeid.readable_row(away, {"tmux_name": NORM, "fleet": "ordinary"})


def test_ps_50_a_newer_record_of_the_host_still_shows_its_session_id(host, monkeypatch):
    host.setup("")
    plain, away = host.cfg(), host.cfg("CCT_MAP_DIR")
    monkeypatch.setattr(opencodeid, "_private_others", lambda c, n: [{}])  # one nobody can read
    folder = ids.ids_dir(plain)
    os.makedirs(folder, exist_ok=True)
    rec = {"name": PRIV, "engine_uuid": "ses_newer", "schema": 10**6}
    write_json_atomic(os.path.join(folder, "c-1.json"), rec)
    assert ids.ids_dir(away) != folder
    assert opencodeid._is_private_session(away, NORM, "/shared.db", "ses_newer")
    assert not opencodeid._is_private_session(away, PRIV, "/shared.db", "ses_newer")  # its own


def test_ps_59_a_damaged_record_file_counts_only_where_the_files_are_the_store(cfg, monkeypatch):
    folder = ids.ids_dir(cfg)
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, "c-broken.json"), "w", encoding="utf-8") as fh:
        fh.write("{")
    assert ("", {}) in opencodeid._all_rows(cfg)
    monkeypatch.setattr(dbmappings, "enabled", lambda c: True)
    monkeypatch.setattr(dbmappings, "load_all", lambda c, archived: {NORM: {"fleet": "ordinary"}})
    assert opencodeid._all_rows(cfg) == [(NORM, {"fleet": "ordinary"})] * 2


def test_ps_51_a_hook_opt_in_covers_every_private_fleet_of_the_agent(host):
    host.setup("")
    orgs.add_fleet(host.cfg(), "Org-ops", "second")
    _set(host.cfg(), fleet="second")
    opted = {"CCT_HOOK_PRIVATE_FLEETS": f"second, {privacy.UNPLACED}"}
    env = {"HOME": str(host.home), "PATH": "/usr/bin:/bin", "CCT_MAP_DIR": str(host.other)}
    away = Config.from_env({**env, **opted})
    _plant(away, PRIV, "second")
    assert userhooks._fleet(away, PRIV) is None  # the host says it is in another one too
    both = {"CCT_HOOK_PRIVATE_FLEETS": f"second,{FLEET}"}
    assert userhooks._fleet(Config.from_env({**env, **both}), PRIV) == "second"
    _plant(away, NORM, "ordinary")
    assert userhooks._fleet(away, NORM) == "ordinary"
    with open(mapping.path(host.cfg(), NORM), "w", encoding="utf-8") as fh:
        fh.write("{")
    assert userhooks._fleet(away, NORM) is None  # "?" is no name to opt in


def test_ps_52_while_the_list_is_lost_only_a_named_fleet_gets_a_hook(cfg):
    _plant(cfg, "loose", "")
    assert userhooks._fleet(cfg, "loose") == ""
    _lost_without_a_name(cfg)
    named = Config.from_env({**cfg.env, "CCT_HOOK_PRIVATE_FLEETS": "ordinary,"})
    assert userhooks._fleet(cfg, NORM) is None
    assert userhooks._fleet(named, NORM) == "ordinary"
    assert userhooks._fleet(named, "loose") is None  # the empty entry opts nobody in
    assert userhooks._fleet(named, "human") == ""


def test_ps_53_a_namesake_without_a_fleet_is_refused_while_the_list_is_lost(cfg):
    ask = (cfg, NORM, "far", {"fleet": "ordinary"}, "")
    where._same_agent(*ask)
    neither = (cfg, "loose", "far", {}, "")
    where._same_agent(*neither)
    _lost_without_a_name(cfg)
    with pytest.raises(CctError, match="is not shown to be the same agent"):
        where._same_agent(*neither)  # two unknown fleets are not one
    with pytest.raises(CctError, match="is not shown to be the same agent"):
        where._same_agent(*ask)
    where._same_agent(cfg, NORM, "far", {"fleet": "ordinary"}, "ordinary")


def test_ps_54_the_corpus_and_the_digest_ask_every_view(host):
    host.setup("")
    away = host.cfg("CCT_MAP_DIR")
    _plant(away, PRIV, "ordinary")
    _plant(away, NORM, "ordinary")
    for name in (PRIV, NORM):
        shadow._corpus(away, "claude", f"screen of {name}", {"kind": "x"}, name=name)
    kept = [p.read_text() for p in Path(away.cct_dir, "corpus").rglob("*.txt")]
    assert any(NORM in t for t in kept) and not any(PRIV in t for t in kept)
    os.makedirs(away.status_dir, exist_ok=True)
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    for name in (PRIV, NORM):
        row = {"session_name": name, "task": f"TASK of {name}", "updated_at": now, "state": "idle"}
        write_json_atomic(os.path.join(away.status_dir, name + ".json"), row)
    boxes = {}
    digest._add_agents(away, boxes, 0)
    said = "\n".join(line for box in boxes.values() for line in box.flight)
    assert f"TASK of {NORM}" in said and f"{PRIV}: private (idle)" in said
    assert f"TASK of {PRIV}" not in said


@pytest.mark.parametrize("lost", [True, False])
def test_ps_55_doctor_says_that_nothing_is_backed_up_and_goes_on(cfg, tmp_path, lost):
    if lost:
        _lost_without_a_name(cfg)
    c = dataclasses.replace(cfg, transcripts_dest=str(tmp_path / "backup"))
    rows = initcmd._backup_check(c)
    assert [r[0] for r in rows] == (["backup"] if lost else [])
    assert all("nothing is backed up" in r[2] and not r[1] for r in rows)
    assert initcmd._backup_check(cfg) == []  # a host that backs nothing up


def test_ps_56_only_the_stores_own_word_would_permit_a_purge(cfg):
    _set(cfg)
    assert transcriptpurge._not_private(cfg, FLEET) == ""
    settings.set_value(cfg, "fleet", FLEET, privacy.SETTING_KEY, {})  # the mirror still names it
    assert privacy.is_private_fleet(cfg, FLEET)
    assert transcriptpurge._not_private(cfg, FLEET) == "the fleet is not private"


def test_ps_57_a_call_knows_nobody_while_the_list_is_lost(cfg, tmp_path):
    """Every reader of the calls plugin (`plugins/calls`)."""
    ident = "u-" + NORM
    note = {"master": ident, "fleet": "ordinary", "kind": "full", "text": "WORDS", "ts": 1}
    file = summary.path(cfg, NORM)
    os.makedirs(os.path.dirname(file), exist_ok=True)
    with open(file, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(note) + "\n")
    assert summary._master(cfg, NORM) == ("ordinary", ident)
    assert [r["text"] for r in summary.rows(cfg, NORM, ident)] == ["WORDS"]
    assert set(tools._visible(cfg)) == {PRIV, NORM} and not tools._sender_hidden(cfg, NORM)
    _lost_without_a_name(cfg)
    assert summary.rows(cfg, NORM, ident) == []
    with pytest.raises(CctError, match=summary.NOBODY):
        summary._master(cfg, NORM)
    with pytest.raises(CctError, match=clones.NOBODY):
        clones.check(cfg, NORM + summary.SUFFIX)
    assert tools._visible(cfg) == {} and tools._sender_hidden(cfg, NORM)
    assert tools.needs_human(cfg, {}) == {"count": {}, "waiting": []}
    got = tools.fleet_overview(cfg, {})
    assert got.pop("fleets") == [] and set(got.values()) == {0}


def test_ps_58_no_reader_stops_at_no_named_fleet_without_asking_for_a_lost_list():
    """`private_fleets` is empty in both cases, so whoever asks it asks `undecided` as well.

    One of these says why it does not: its caller has already asked, or refuses by itself.
    """
    asked_elsewhere = {
        "backupflag.off_fleets",  # `Exclusion` refuses; a purge is refused by inference
        "backupflag.__init__",  # `Whose`: `Exclusion` and `_readable` ask before
        "transcriptpurge._not_private",  # empty = refuse
        "lifecycle.settled",  # a key is moved for a NAMED fleet only
    }
    root, found = Path(privacy.__file__).parent, set()

    def look(node, stem, said):
        """Collect the attributes `node` uses itself; a function inside it is judged apart."""
        for x in ast.iter_child_nodes(node):
            if isinstance(x, ast.FunctionDef):
                mine = set()
                look(x, stem, mine)
                if "private_fleets" in mine and "undecided" not in mine:
                    found.add(f"{stem}.{x.name}")
                continue
            if isinstance(x, ast.Attribute):
                said.add(x.attr)
            look(x, stem, said)

    for path in [*root.glob("*.py"), *root.parent.glob("plugins/*/*.py")]:
        text = path.read_text(encoding="utf-8")
        if path.name != "privacy.py" and "private_fleets" in text:
            look(ast.parse(text), path.stem, set())
    assert found == asked_elsewhere
