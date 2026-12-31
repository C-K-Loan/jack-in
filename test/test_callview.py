"""`cct ls` on a call (cct/callview.py): everything a normal `ls` lists, but no private agent.

One private agent (fleet `hush`, one running and one not), ordinary ones, a throwaway HOME and
CCT_DIR, no tmux server. Nothing here starts an engine or a session.
"""

import json
import os

import pytest
from conftest import as_host

from cct import callview, cli, daemon, headless, isolation, orgs, privacy, remotels
from cct import mapping as mapping_mod
from cct.config import Config
from cct.errors import CctError
from cct.jsonio import write_json_atomic
from cct.tmuxctl import Tmux
from plugins.calls import native

SECRET = ("hush-agent", "hush-asleep", "stray-shell")
ORDINARY = ("disk-master", "disk-asleep", "web-dev")
LIVE = ["disk-master", "web-dev", "hush-agent", "stray-shell"]
HOME_ENV = {"CCT_HOST": "here", "CCT_TMUX_SOCKET": "cct-test-callview-no-server"}


def _agent(cfg, name, fleet):
    write_json_atomic(
        mapping_mod.path(cfg, name),
        {"name": name, "fleet": fleet, "uuid": "u-" + name, "cwd": cfg.home, "engine": "claude"},
    )


@pytest.fixture
def views(tmp_path, own, monkeypatch):
    """(the config of a normal `ls`, the one of a call's) over one fake registry."""
    own(CCT_HUMAN="alex")
    env = {
        "HOME": str(tmp_path),
        "CCT_DIR": str(tmp_path / "cct"),
        "CCT_PROFILE": "/nonexistent/callview-test-profile",
        **HOME_ENV,
    }
    c = Config.from_env(env)
    as_host(monkeypatch, str(tmp_path / "account"), {**c.process_env, "CCT_HUMAN": "alex"})
    os.makedirs(c.agent_root, exist_ok=True)
    monkeypatch.setattr(isolation, "_not_human", lambda _cfg: "")
    orgs.add_fleet(c, "Org", "hush", create_org=True)
    orgs.add_fleet(c, "Org", "Disks")
    orgs.add_fleet(c, "Org", "web")
    headless.register(c, "call-master", desc="calls", project="x", fleet="web")
    for name, fleet in (
        ("hush-agent", "hush"),
        ("hush-asleep", "hush"),
        ("disk-master", "Disks"),
        ("disk-asleep", "Disks"),
        ("web-dev", "web"),
    ):
        _agent(c, name, fleet)
    privacy.reset()
    assert privacy.command(c, ["Org", "on"], "hush") == 0
    monkeypatch.setattr(Tmux, "list_session_names", lambda _self: list(LIVE))
    yield c, Config.from_env({**env, "AI_AGENT": "cct-call"})
    privacy.reset()


def _ls(cfg, capsys, *argv):
    capsys.readouterr()
    privacy.reset()
    assert cli._dispatch(cfg, ["ls", *argv]) in (0, None)
    return capsys.readouterr().out


def test_a_call_lists_what_the_normal_ls_lists_but_no_private_agent(views, capsys):
    normal, call = views
    whole = json.loads(_ls(normal, capsys, "--json"))
    got = json.loads(_ls(call, capsys, "--json"))
    for mine, theirs in (("live", ("live",)), ("dormant", ("dormant", "paneless"))):
        want = {r["name"] for b in theirs for r in whole[b]} - set(SECRET)
        assert {r["name"] for r in got[mine]} == want, mine
    assert {r["name"] for r in got["live"]} == {"disk-master", "web-dev"}
    assert "call-master" in {r["name"] for r in got["dormant"]}
    assert got["note"] == callview.NOTE


@pytest.mark.parametrize(
    "argv",
    [
        (),
        ("--plain",),
        ("--table",),
        ("--all",),
        ("--all", "--unscoped"),
        ("--json",),
        ("--json", "--groups"),
        ("--names",),
        ("--names", "--live"),
        ("--names", "--json"),
        ("--names", "--remote"),
        ("--host", "here"),
        ("--fleet", "hush"),
        ("--fleet", "Disks"),
        ("--org", "Org"),
        ("--active",),
    ],
)
def test_no_form_of_ls_names_a_private_agent_or_its_fleet_on_a_call(views, capsys, argv):
    capsys.readouterr()
    privacy.reset()
    assert cli._dispatch(views[1], ["ls", *argv]) == 0
    got = capsys.readouterr()
    for word in (*SECRET, "hush"):
        assert word not in got.out + got.err
    assert callview.NOTE in got.out + got.err


def test_a_call_says_the_note_also_when_there_is_no_private_agent(views, capsys):
    normal, call = views
    before = _ls(call, capsys)
    assert privacy.command(normal, ["Org", "off"], "hush") == 0
    after = _ls(call, capsys)
    assert callview.NOTE in before and callview.NOTE in after
    assert "hush-agent" in after and "hush-agent" not in before


def test_a_test_call_counts_the_rows_and_gets_no_note(views, capsys):
    env = {**views[1].process_env, callview.TEST_CALL: "1"}
    out = _ls(Config.from_env(env), capsys, "--plain", "--host", "here", "--fleet", "web")
    assert "# live (1) " in out and callview.NOTE not in out


def test_another_computers_agents_are_left_out_and_the_computer_is_named(
    views, capsys, monkeypatch
):
    row = {"name": "far-agent", "host": "far", "fleet": "web", "cwd": "", "mtime": 0.0}
    monkeypatch.setattr(remotels, "remote_agents", lambda _cfg: [row])
    out = _ls(views[1], capsys)
    assert "far-agent" not in out and "not shown: the agents of far (another computer)" in out
    assert json.loads(_ls(views[1], capsys, "--json"))["not_shown_hosts"] == ["far"]
    assert "far" not in _ls(views[1], capsys, "--host", "here")


@pytest.mark.parametrize("argv", ["--archived", "--no-fleet", "--write-cache"])
def test_the_other_listings_are_refused_on_a_call(views, argv):
    with pytest.raises(CctError, match="not listed on a call"):
        cli._dispatch(views[1], ["ls", argv])


def test_the_daemon_never_answers_a_call_from_a_normal_callers_cache():
    env = {"HOME": "/h"}
    other = {**env, "AI_AGENT": "cct-call"}
    assert daemon.cache_key(["ls"], "/h", env) != daemon.cache_key(["ls"], "/h", other)


def test_a_calls_commands_keep_where_the_tmux_server_is(monkeypatch):
    for key in ("TMUX", "TMUX_PANE", "TMUX_TMPDIR", "CCT_DASH_PORT", "CCT_SEND_DEVICE"):
        monkeypatch.setenv(key, "x")
    monkeypatch.setenv("CCT_VOICE", "x")
    env = native.environment("call-master")
    assert env["TMUX_TMPDIR"] == "x" and env["AI_AGENT"] == "cct-call"
    assert not {"TMUX", "TMUX_PANE", "CCT_DASH_PORT", "CCT_SEND_DEVICE", "CCT_VOICE"} & set(env)


def test_a_sleeping_agent_without_a_transcript_is_there_unless_it_is_private(views, capsys):
    got = json.loads(_ls(views[1], capsys, "--json"))
    named = {r["name"] for r in got["broken"]}
    assert "disk-asleep" in named and "hush-asleep" not in named
    assert "# broken (" in _ls(views[1], capsys)


def test_a_fleet_filter_says_nothing_about_that_fleet_elsewhere(views, capsys, monkeypatch):
    row = {"name": "far-agent", "host": "far", "fleet": "hush", "cwd": "", "mtime": 0.0}
    monkeypatch.setattr(remotels, "remote_agents", lambda _cfg: [row])
    had, hadnt = (_ls(views[1], capsys, "--fleet", f) for f in ("hush", "nobodys"))
    assert had == hadnt and "not shown: the agents of far" in had


def test_off_a_call_the_other_listings_work_as_before(views, capsys):
    normal = views[0]
    for argv in (
        ["--archived"],
        ["--archived", "--json"],
        ["--no-fleet"],
        ["--names", "--remote", "--write-cache"],
    ):
        _ls(normal, capsys, *argv)
    with pytest.raises(CctError, match="--archived combines only with --json"):
        cli._dispatch(normal, ["ls", "--archived", "--all"])


def _who(cfg, capsys, *argv):
    capsys.readouterr()
    privacy.reset()
    assert cli._dispatch(cfg, ["who", *argv]) == 0
    got = capsys.readouterr()
    return got.out + got.err


@pytest.mark.parametrize(
    "argv", [("hush",), ("hush", "--json"), ("hush-agent",), ("Disks",), ("Disks", "--json")]
)
def test_who_on_a_call_names_no_private_agent(views, capsys, argv):
    out = _who(views[1], capsys, *argv)
    assert callview.NOTE in out
    assert "u-hush" not in out and "hush-asleep" not in out
    if "hush-agent" not in argv:  # the word the caller typed may come back
        assert "hush-agent" not in out


def test_who_on_a_call_answers_a_private_fleet_like_an_unknown_one(views, capsys):
    private, unknown = _who(views[1], capsys, "hush"), _who(views[1], capsys, "husk")
    assert private.replace("hush", "husk") == unknown


def test_who_on_a_call_lists_the_ordinary_agents(views, capsys):
    out = _who(views[1], capsys, "Disks")
    assert "disk-master" in out and "disk-asleep" in out


def test_who_of_another_computer_is_refused_on_a_call(views):
    with pytest.raises(CctError, match="not listed on a call"):
        cli._dispatch(views[1], ["who", "--host", "far"])
