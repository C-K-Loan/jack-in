"""Mistyped, half, former and capitalised names: what the refusal says, and that it only SAYS it.

Fakes only: mapping files under a throwaway CCT_DIR, no engine, no agent is ever started.
"""

from __future__ import annotations

import os

import pytest
from conftest import as_host

from cct import (
    cli,
    dbcli,
    isolation,
    lifecycle,
    messaging,
    namehint,
    orgs,
    outbox,
    peek,
    privacy,
    reaper,
    remote,
    sendasync,
    sendledger,
    sendoutcome,
)
from cct import mapping as mapping_mod
from cct.config import Config
from cct.errors import EXIT_FAILED, EXIT_USAGE, CctError
from cct.jsonio import write_json_atomic


class NoPanes:
    def has_session(self, _name):
        return False


class World:
    """No pane unless named in `live`."""

    tmux = NoPanes()

    def __init__(self, cfg, live=()):
        self.cfg, self.live = cfg, set(live)

    def has_live(self, name):
        return name in self.live

    def live_names(self):
        return sorted(self.live)

    def mapping(self, name):
        return mapping_mod.load(self.cfg, name)


def _cfg(tmp_path, **env):
    return Config.from_env(
        {"HOME": str(tmp_path), "CCT_TEST_MODE": "1", "CCT_DIR": str(tmp_path / "cct"), **env}
    )


def _agent(cfg, name, uuid="", **kv):
    mapping_mod.upsert(cfg, name, uuid=uuid or f"u-{name}", cwd=cfg.home, **kv)


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    c = _cfg(tmp_path)
    os.makedirs(c.cct_dir, exist_ok=True)
    as_host(monkeypatch, c.home, c.process_env)
    for name in ("alpha-dev", "alpha-docs", "beta-master"):
        _agent(c, name)
    privacy.reset()
    yield c
    privacy.reset()


def _say(cfg, name, verb="send", world=None, **kw):
    brief = f"cct {verb}: nobody."
    try:
        namehint.unknown(cfg, world or World(cfg), verb, name, brief, **kw)
    except CctError as e:
        return str(e), e.exit_code
    return "", 0


def test_typo_and_half_name_are_suggested_never_acted_on(cfg):
    assert _say(cfg, "alpha-dve")[0] == (
        "cct send: nobody. Did you mean alpha-dev? Nothing was sent."
    )
    assert "Did you mean alpha-dev or alpha-docs?" in _say(cfg, "alpha", "peek")[0]
    assert _say(cfg, "al") == ("", 0)  # under 3 characters: no prefix match
    assert _say(cfg, "zzz-qqq") == ("", 0)  # nothing close: the caller's words stand


def test_known_names_add_nothing(cfg):
    assert _say(cfg, "alpha-dev") == ("", 0)  # a record
    assert _say(cfg, "alpha-dve", world=World(cfg, live=["alpha-dve"])) == ("", 0)  # a pane


def test_kill_and_restart_say_first_that_nothing_was_done_and_give_no_command(cfg):
    for verb, said in (("kill", "nothing was killed"), ("restart", "nothing was restarted")):
        text = _say(cfg, "alpha-dve", verb)[0]
        assert (
            text == f"cct {verb}: {said}. nobody. Did you mean: alpha-dev? Check with cct ls first."
        )
        assert f"cct {verb} alpha" not in text


def test_grid_viewers_are_not_suggested(cfg):
    assert "-grid" not in _say(cfg, "alpha", world=World(cfg, live=["alpha-x-grid"]))[0]


def test_a_voice_front_end_learns_nothing(cfg, monkeypatch):
    said = ("cct send: no such agent 'alpha-dve'", EXIT_FAILED)
    assert _say(cfg, "alpha-dve", from_override="Sam via phone") == said
    monkeypatch.setattr(namehint, "voice_via_ok", lambda _c: "phone")
    assert _say(cfg, "alpha-dve", "peek")[0] == "cct peek: no such agent 'alpha-dve'"
    with pytest.raises(CctError, match=r"^cct kill: no such agent 'Alpha-Dev'$"):
        namehint.check_typed(cfg, World(cfg), "kill", "Alpha-Dev")


def test_the_typed_name_is_echoed_safely():
    assert namehint.shown("Alpha Dev") == "'Alpha Dev'"
    assert namehint.shown("a\x1b[2J") == repr("a\x1b[2J")
    assert len(namehint.shown("é" * 500)) == 66


def test_capitals_and_spaces_are_refused_with_one_sentence(cfg):
    namehint.check_typed(cfg, World(cfg), "send", "alpha-dev")  # nothing to rewrite
    for typed in ("Alpha-Dev", "alpha Dev"):
        with pytest.raises(namehint.NameRefusedError) as e:
            namehint.check_typed(cfg, World(cfg), "send", typed)
        assert e.value.exit_code == EXIT_USAGE
        assert str(e.value) == e.value.brief + " Did you mean alpha-dev?"
    with pytest.raises(namehint.NameRefusedError) as e:
        namehint.check_typed(cfg, World(cfg), "restart", "Nobody")
    assert str(e.value) == (
        "cct restart: nothing was restarted. Names are lowercase with '-' for spaces, "
        "so 'Nobody' is not one."
    )


def _rename(cfg, old, new):
    mapping_mod.rename_mapping(cfg, old, new)


def test_a_former_name_is_named_not_delivered_to(cfg):
    _rename(cfg, "beta-master", "gamma-lead")
    text = _say(cfg, "beta-master")[0]
    assert "'beta-master' was renamed to 'gamma-lead' on 2" in text
    assert text.endswith("; send there. Nothing was sent.")
    assert _say(cfg, "beta-master", "peek")[0].endswith(".")
    assert _say(cfg, "beta-master", "kill")[0].startswith("cct kill: nothing was killed. ")
    assert _say(cfg, "beta-master", "kill")[0].endswith(". Check with cct ls first.")
    _agent(cfg, "beta-master", "u-second")  # the name is in use again: it wins
    assert _say(cfg, "beta-master") == ("", 0)


def test_no_date_is_invented(cfg, monkeypatch):
    from cct import ids

    _rename(cfg, "beta-master", "gamma-lead")
    monkeypatch.setattr(ids, "enabled", lambda _c: False)
    assert "renamed to 'gamma-lead'; send there." in _say(cfg, "beta-master")[0]


def test_two_former_owners_name_nobody(cfg):
    _rename(cfg, "beta-master", "gamma-lead")
    _agent(cfg, "beta-master", "u-second")
    _rename(cfg, "beta-master", "delta-lead")
    assert _say(cfg, "beta-master") == ("", 0)


def test_an_archived_owner_is_said_to_be_archived_and_a_gone_one_not_named(cfg, monkeypatch):
    _rename(cfg, "beta-master", "gamma-lead")
    load = mapping_mod.load
    monkeypatch.setattr(
        mapping_mod, "load", lambda c, n, **kw: None if n == "gamma-lead" else load(c, n, **kw)
    )
    monkeypatch.setattr(
        mapping_mod, "load_archived", lambda _c, n: {} if n == "gamma-lead" else None
    )
    assert "renamed to 'gamma-lead'" in _say(cfg, "beta-master")[0]
    assert ", which is archived." in _say(cfg, "beta-master")[0]
    monkeypatch.setattr(mapping_mod, "load_archived", lambda _c, _n: None)
    assert "renamed" not in _say(cfg, "beta-master")[0]


def _private(cfg, monkeypatch):
    """`dsp-agent` (was `dsp-old`) is in a private fleet."""
    orgs.add_fleet(cfg, "Org-ops", "private-fleet", create_org=True)
    for name in ("dsp-agent", "dsp-was"):
        write_json_atomic(
            mapping_mod.path(cfg, name),
            {"name": name, "tmux_name": name, "fleet": "private-fleet", "uuid": "u-" + name},
        )
    mapping_mod.rename_mapping(cfg, "dsp-was", "dsp-moved")
    monkeypatch.setattr(isolation, "_not_human", lambda _c: "")
    args = ["set-private", "Org-ops", "--fleet", "private-fleet", "on"]
    assert dbcli.cmd_org(cfg, args) == 0
    privacy.reset()


def test_a_hidden_name_reads_exactly_as_an_unknown_one(cfg, monkeypatch):
    _private(cfg, monkeypatch)
    monkeypatch.setattr(privacy, "proven_caller", lambda _c: "")  # an outsider

    def capitals(typed):
        with pytest.raises(CctError) as e:
            namehint.check_typed(cfg, World(cfg), "send", typed)
        return str(e.value).replace(typed, "X"), e.value.exit_code

    assert capitals("Dsp-Agent") == capitals("Dsp-Agenz")
    # renamed-to-private, a private lowercase name, and a name nobody ever had
    assert _say(cfg, "dsp-was") == ("", 0)
    assert _say(cfg, "dsp-agen") == ("", 0)
    assert _say(cfg, "nob-ody") == ("", 0)
    monkeypatch.setattr(privacy, "proven_caller", lambda _c: "dsp-moved")  # a member
    assert "renamed to 'dsp-moved'" in _say(cfg, "dsp-was")[0]
    assert "dsp-agent" in _say(cfg, "dsp-agen")[0]


# ── the verbs ──


def _refused(fn, *args):
    with pytest.raises(CctError) as e:
        fn(*args)
    return str(e.value)


def test_verbs_refuse_at_their_entry_and_touch_nobody(cfg, monkeypatch):
    for name in ("kill", "restart"):
        monkeypatch.setattr(lifecycle, name, lambda *a, **k: pytest.fail("acted"))
    monkeypatch.setattr(peek, "peek", lambda *a, **k: pytest.fail("read"))
    monkeypatch.setattr(messaging, "send", lambda *a, **k: pytest.fail("sent"))
    monkeypatch.setattr(cli, "World", World)
    for fn in (cli.cmd_kill, cli.cmd_restart, cli.cmd_peek, cli.cmd_draft):
        assert "alpha-dev" in _refused(fn, cfg, ["Alpha-Dev"])
    assert "Did you mean alpha-dev?" in _refused(cli.cmd_send, cfg, ["Alpha-Dev", "hi"])
    assert outbox.inflight(cfg, "alpha-dev") == []


def test_a_far_host_judges_its_own_spelling(cfg, monkeypatch):
    seen = []
    monkeypatch.setattr(remote, "parse_addr", lambda _c, t: tuple(t.split(":")))
    monkeypatch.setattr(remote, "simple", lambda c, h, argv, env: seen.append(argv) or 0)
    assert cli.cmd_kill(cfg, ["peer:Alpha-Dev"]) == 0
    assert seen == [["kill", "--", "Alpha-Dev"]]


def test_self_prefixed_names_meet_the_rule_too(cfg, monkeypatch):
    monkeypatch.setattr(remote, "strip_self", lambda _c, t: t.removeprefix("me:"))
    monkeypatch.setattr(cli, "World", World)
    assert "alpha-dev" in _refused(cli.cmd_kill, cfg, ["me:Alpha-Dev"])


def test_the_bus_row_holds_no_suggestion(cfg, monkeypatch):
    rows = []
    monkeypatch.setattr(sendoutcome, "record", lambda c, w, t, rc, note, *a: rows.append(note))
    monkeypatch.setattr(cli, "World", World)
    text = _refused(cli.cmd_send, cfg, ["alpha-dve", "hi"])
    assert "Did you mean alpha-dev?" in text and "no mapping uuid" in text
    assert rows == [
        "cct send: 'alpha-dve' is not live and has no mapping uuid to resume from "
        "— refusing to guess (fork hazard)."
    ]


@pytest.mark.parametrize(
    ("call", "start"),
    [
        (lambda c: peek._gate(c, World(c), "alpha-dve"), "cct peek: no live session 'alpha-dve'."),
        (
            lambda c: lifecycle.kill(c, World(c), "alpha-dve"),
            "cct kill: nothing was killed. no live session 'alpha-dve'.",
        ),
        (
            lambda c: lifecycle.restart(c, World(c), "alpha-dve"),
            "cct restart: nothing was restarted. no mapping for 'alpha-dve'.",
        ),
        (lambda c: cli.cmd_draft(c, ["alpha-dve"]), "cct draft: no live session 'alpha-dve'."),
    ],
)
def test_the_final_refusal_of_each_verb(cfg, call, start):
    text = _refused(call, cfg)
    assert text.startswith(start) and "alpha-dev?" in text


def test_restart_says_at_the_end_that_the_agent_is_up(iso):
    name = iso.name("hint-restart")  # the suite's dummy engine
    iso.run(name, "--detach", check=0)
    iso.wait_ready(name)
    said = iso.run("restart", name, check=0).stderr.strip().splitlines()
    assert said[-1] == f"cct restart: '{name}' restarted and is up"


def test_names_that_are_left_to_their_own_refusals(cfg, monkeypatch):
    monkeypatch.setattr(cli, "World", World)
    assert cli._as_typed(cfg, "kill", str.upper)("alpha-dev") == "ALPHA-DEV"
    assert "no live session 'peer:Alpha'" in _refused(cli.cmd_draft, cfg, ["peer:Alpha"])
    assert "remote address" in _refused(cli.cmd_send, cfg, ["Alpha@nowhere", "hi"])


def test_a_dormant_agent_keeps_the_revive_refusals(cfg, monkeypatch):
    _agent(cfg, "gone-engine", engine_cmd="/nowhere/engine-gone")
    monkeypatch.setattr(cli, "World", World)
    monkeypatch.setattr(messaging, "create_session", lambda *a, **k: pytest.fail("woken"))
    assert "no longer exists" in _refused(cli.cmd_send, cfg, ["gone-engine", "hi"])


def test_no_mapping_folder_means_no_former_owner(tmp_path):
    from cct import resolve

    empty = _cfg(tmp_path / "empty")
    assert resolve.former_name_owners(empty, "alpha-dev") == []
    assert resolve._former_name_owner(empty, "alpha-dev") is None


def test_the_reapers_own_target_is_left_as_typed(cfg, monkeypatch):
    seen = []
    monkeypatch.setattr(cli, "World", World)
    monkeypatch.setattr(messaging, "send", lambda c, w, target, *a, **k: seen.append(target) or 0)
    assert cli.cmd_send(cfg, [reaper.REAPER_TARGET.upper(), "keep"]) == 0
    assert seen == [reaper.REAPER_TARGET.upper()]


def test_the_send_record_holds_no_suggestion(cfg):
    def refuses():
        namehint.unknown(cfg, World(cfg), "send", "alpha-dve", "cct send: nobody.")

    mid = "a" * 32
    with pytest.raises(namehint.NameRefusedError, match="alpha-dev"):
        sendasync.run_recorded(cfg, mid, refuses, create=True)
    assert sendledger._read(cfg, mid)["error"] == "cct send: nobody."


def test_on_wake_to_a_name_with_no_record_tells_a_voice_front_end_nothing(cfg, monkeypatch):
    def send(name, origin=""):
        return messaging.send(cfg, World(cfg), name, "hi", on_wake=True, from_override=origin)

    with pytest.raises(CctError, match=r"^cct send: no such agent 'nob-ody'$") as e:
        send("nob-ody", "Sam via phone")
    assert e.value.exit_code == EXIT_FAILED
    with pytest.raises(CctError, match="has no mapping — refusing to park") as e:
        send("nob-ody")  # not a voice front end: the park's own refusal, as before
    assert e.value.exit_code == EXIT_USAGE
    parked = []
    monkeypatch.setattr(messaging, "_park_on_wake", lambda c, w, t, *a, **k: parked.append(t) or 0)
    assert send("alpha-dev", "Sam via phone") == 0 and parked == ["alpha-dev"]  # a record
