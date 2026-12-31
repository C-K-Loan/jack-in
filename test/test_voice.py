"""The voice profile (`cct mcp --profile voice`): what it may never show, reach or leak.

One private agent (`dsp-agent`, fleet `hush`), one ordinary one (`plain-agent`, fleet `open`), a
throwaway HOME / CCT_DIR and no real tmux. A verb that must not run is recorded, never executed.
"""

import json
import os
import pwd
import types

import pytest
from conftest import VOICE_TOKEN, as_host

from cct import (
    cli,
    display,
    humanproof,
    inbox,
    isolation,
    items,
    legacy,
    mcp,
    messaging,
    orgs,
    privacy,
    provenance,
    remotels,
    secretprov,
)
from cct import mapping as mapping_mod
from cct.config import Config
from cct.errors import EXIT_BLOCKED, EXIT_FAILED, CctError
from cct.jsonio import write_json_atomic
from cct.resolve import World

PRIV, NORM = "dsp-agent", "plain-agent"
PAIR = {"CCT_VOICE_VIA": "claude-desktop", "CCT_VOICE_TOKEN": VOICE_TOKEN}


def _agent(cfg, name, fleet):
    write_json_atomic(
        mapping_mod.path(cfg, name), {"name": name, "fleet": fleet, "uuid": "u-" + name}
    )


@pytest.fixture
def cfg(tmp_path, own, monkeypatch):
    own(CCT_HUMAN="alex")
    c = Config.from_env(
        {
            "HOME": str(tmp_path),
            "CCT_DIR": str(tmp_path / "cct"),
            "CCT_HOST": "here",
            "CCT_TMUX_SOCKET": "cct-test-voice-no-server",
        }
    )
    as_host(monkeypatch, tmp_path, c.env)  # who is an ordinary agent, the host itself says
    orgs.add_fleet(c, "Org", "hush", create_org=True)
    orgs.add_fleet(c, "Org", "open")
    _agent(c, PRIV, "hush")
    _agent(c, NORM, "open")
    monkeypatch.setattr(isolation, "_not_human", lambda cfg: "")
    privacy.reset()
    assert privacy.command(c, ["Org", "on"], "hush") == 0
    yield c
    privacy.reset()


def _call(cfg, tool, answer=(0, "{}", ""), **args):
    """(the tool result, the argvs that ran) of one voice call; no verb is executed."""
    ran = []

    def run(c, argv):
        ran.append(argv)
        return answer

    req = {"jsonrpc": "2.0", "id": 1, "method": "tools/call"}
    req["params"] = {"name": tool, "arguments": args}
    return mcp.handle(cfg, req, run=run, profile="voice")["result"], ran


def _text(res):
    return res["content"][0]["text"]


def _read(cfg, tool, shown, **args):
    """What the profile shows of a verb that printed `shown`."""
    res, ran = _call(cfg, tool, (0, json.dumps(shown), ""), **args)
    assert len(ran) == 1
    return res["structuredContent"].get("result")


# ── 1. the check and the verb read the same name ─────────────────────────────
@pytest.mark.parametrize("tool", ["send", "peek"])
@pytest.mark.parametrize(
    "spelling", [PRIV, "Dsp-Agent", "DSP AGENT", "here:Dsp-Agent", "far:dsp-agent", "a:b:c"]
)
def test_voice_01_no_spelling_of_a_private_name_reaches_the_verb(cfg, tool, spelling):
    extra = {"text": "hi"} if tool == "send" else {}
    res, ran = _call(cfg, tool, name=spelling, **extra)
    assert res["isError"] and ran == []
    # word for word what an agent nobody knows gets
    unknown, ran = _call(cfg, tool, name="nobody", **extra)
    assert ran == [] and _text(unknown).replace("nobody", spelling) == _text(res)


def test_voice_02_an_ordinary_agent_is_reached_in_any_spelling(cfg):
    for name in (NORM, "Plain-Agent", "here:plain-agent"):
        res, ran = _call(cfg, "send", name=name, text="hi")
        assert not res["isError"] and ran == [["send", "--", name, "hi"]]


@pytest.mark.parametrize(
    ("fleets", "reached"), [(["open"], True), (["hush"], False), ([""], False), ([], False)]
)
def test_voice_03_a_remote_agent_is_placed_by_the_shared_mapping_table(
    cfg, monkeypatch, fleets, reached
):
    rows = [{"name": "far-agent", "host": "far", "fleet": f} for f in fleets]
    monkeypatch.setattr(remotels, "remote_agents", lambda c, name="": rows)
    for name in ("far:Far-Agent", "far-agent"):  # addressed, and a bare name a peer has
        _res, ran = _call(cfg, "send", name=name, text="hi")
        assert bool(ran) is reached, name


def test_voice_04_nothing_is_refused_where_no_fleet_is_private(cfg):
    assert privacy.command(cfg, ["Org", "off"], "hush") == 0
    _res, ran = _call(cfg, "send", name="far:whoever", text="hi")
    assert len(ran) == 1


@pytest.mark.parametrize("fleet", ["hush", "Hush", "./hush", "x/../hush"])
def test_voice_05_a_private_fleets_card_reads_like_a_missing_one(cfg, fleet):
    res, ran = _call(cfg, "fleet_report", fleet=fleet)
    assert ran == [] and res["structuredContent"]["rc"] == EXIT_FAILED
    assert res["structuredContent"]["stderr"] == f"cct fleet-report: no report for fleet '{fleet}'"
    # those ARE the verb's words for a fleet without a card
    _res, ran = _call(cfg, "fleet_report", fleet="open")
    assert ran == [["fleet-report", "show", "--fleet", "open", "--json"]]


def test_voice_06_the_verbs_own_private_refusal_is_not_passed_on(cfg):
    """The host a peek is relayed to may know the target is private when this one does not."""
    said = (privacy.EXIT_PRIVATE, "", f"cct peek: {NORM}: {privacy.STUB}")
    res, ran = _call(cfg, "peek", said, name=NORM)
    assert len(ran) == 1 and _text(res) == f"cct peek: no such agent '{NORM}'"


def test_voice_07_a_relayed_voice_send_is_refused_where_the_private_agent_lives(cfg):
    world = World(cfg)
    said = "alex@far via claude-desktop"
    for name in (PRIV, "nobody"):
        with pytest.raises(CctError, match=f"no such agent '{name}'"):
            messaging.send(cfg, world, name, "hi", from_override=said)
    assert messaging._refuse_voice_to_private(cfg, NORM, said) is None
    assert messaging._refuse_voice_to_private(cfg, PRIV, "alex@far") is None  # not a voice send
    assert privacy.command(cfg, ["Org", "off"], "hush") == 0
    assert messaging._refuse_voice_to_private(cfg, PRIV, said) is None


def test_voice_08_a_local_voice_send_meets_the_same_refusal(cfg, account):
    spoken = Config.from_env({**cfg.env, **PAIR})
    with pytest.raises(CctError, match="no such agent"):
        messaging._refuse_voice_to_private(spoken, PRIV, "")


def test_voice_09_while_the_list_is_lost_every_target_reads_like_an_unknown_one(cfg):
    """No fleet is NAMED private any more, but nobody can say that none is."""
    assert privacy.command(cfg, ["Org", "off"], "hush") == 0
    for name in ("settings.json", privacy.MIRROR):
        os.unlink(os.path.join(cfg.cct_dir, name))
    privacy.reset()
    assert privacy.undecided(cfg) and not privacy.private_fleets(cfg)
    for tool, extra in (("send", {"text": "hi"}), ("peek", {})):
        for name in (NORM, "nobody", "far:whoever"):
            res, ran = _call(cfg, tool, name=name, **extra)
            assert ran == [] and _text(res) == f"cct {tool}: no such agent '{name}'"
    res, ran = _call(cfg, "fleet_report", fleet="open")
    said = "cct fleet-report: no report for fleet 'open'"
    assert ran == [] and res["structuredContent"]["stderr"] == said
    with pytest.raises(CctError, match="no such agent"):
        messaging._refuse_voice_to_private(cfg, NORM, "alex@far via claude-desktop")
    assert _read(cfg, "ls", {"live": [{"name": NORM, "fleet": "open"}]}) == {"live": []}


# ── 2 + 3. every row a read shows is judged by the shared rule ───────────────
def test_voice_10_ls_shows_no_private_row_in_any_section(cfg):
    mapping_mod.archive_mapping(cfg, PRIV, check=dict)
    privacy.reset()
    got = _read(
        cfg,
        "ls",
        {
            "schema": 1,
            "live": [{"name": PRIV}, {"name": NORM, "fleet": "open"}, "junk", {"cwd": "/nameless"}],
            "dormant": [{"name": "never-heard-of"}],
            "adoptable": [{"uuid": "u1", "cwd": "/p", "title": "SECRET TITLE"}],
            "broken": "not a list",
            "paneless": [{"name": NORM, "fleet": "hush"}],
            "runs": [
                {"name": "lane-a", "fleet": "hush"},
                {"name": "lane-b", "fleet": "open"},
                {"name": "lane-c", "fleet": ""},
            ],
            "something_new": [{"name": NORM}],
        },
    )
    assert got == {
        "schema": 1,
        "live": [{"name": NORM, "fleet": "open"}],
        "dormant": [],
        "broken": [],
        "paneless": [],
        "runs": [{"name": "lane-b", "fleet": "open"}],
    }


def test_voice_11_a_run_named_like_a_private_agent_is_hidden(cfg):
    assert _read(cfg, "ls", {"runs": [{"name": PRIV, "fleet": "open"}]}) == {"runs": []}


def test_voice_12_status_drops_private_rows(cfg):
    rows = [{"name": PRIV, "fleet": "hush"}, {"name": NORM, "fleet": "open"}]
    assert _read(cfg, "status", rows) == [rows[1]]


def test_voice_13_an_archived_private_agents_inbox_items_stay_hidden(cfg):
    mapping_mod.archive_mapping(cfg, PRIV, check=dict)
    privacy.reset()
    mine = {"id": "q-3", "from": "alex via claude-desktop", "identifier": "alex via claude-desktop"}
    box = {
        "items": [
            {"id": "q-1", "from": PRIV, "identifier": "u-" + PRIV, "text": "x"},
            {"id": "q-2", "from": NORM, "fleet": "open"},
            mine,  # the human's own question, asked through this profile
            {"id": "q-4", "from": NORM, "fleet": "hush"},  # posted while it was in that fleet
            {"id": "q-5", "from": NORM, "private_fleet": "hush"},
        ],
        "segments": [{"who": PRIV, "text": "x"}, {"who": NORM, "text": "y"}],
    }
    got = _read(cfg, "inbox", box)
    assert [r["id"] for r in got["items"]] == ["q-2", "q-3"]
    assert got["segments"] == [{"who": NORM, "text": "y"}]


def test_voice_14_a_peek_names_no_private_peer(cfg):
    recent = [{"from": PRIV, "to": NORM}, {"from": NORM, "to": "human"}]
    got = _read(cfg, "peek", {"name": NORM, "recent": recent}, name=NORM)
    assert got == {"name": NORM, "recent": [recent[1]]}


def test_voice_15_output_that_cannot_be_judged_is_not_shown(cfg):
    res, _ran = _call(cfg, "ls", (0, "a table with dsp-agent", ""))
    assert PRIV not in _text(res)
    res, _ran = _call(cfg, "ls", (0, "7", ""))  # JSON, but not the envelope
    assert "result" not in res["structuredContent"]


# ── 4. closing an item ───────────────────────────────────────────────────────
@pytest.mark.parametrize("status", ["open", "answered"])
def test_voice_20_a_private_item_is_never_returned_whatever_its_status(cfg, status):
    for item_id, who in (("q-1", PRIV), ("q-2", NORM)):
        write_json_atomic(
            os.path.join(items.items_dir(cfg), item_id + ".json"),
            {"id": item_id, "kind": "q", "from": who, "status": status, "text": "SECRET"},
        )
    res, ran = _call(cfg, "inbox_done", item_id="q-1")
    assert ran == [] and _text(res) == "cct inbox done: no such item 'q-1'"
    _res, ran = _call(cfg, "inbox_done", item_id="q-2")
    assert ran == [["inbox", "done", "q-2", "--json"]]


def test_voice_21_only_the_token_outside_any_session_closes_an_item(cfg, account, monkeypatch):
    """`items.closer`: the voice pair is the human, not in an agent's session or strict mode."""
    tree, strict = [""], [False]
    monkeypatch.setattr(provenance, "_by_tree", lambda *_a: (tree[0], "", bool(tree[0])))
    monkeypatch.setattr(provenance, "kernel_agent", lambda _c: "")
    monkeypatch.setattr(isolation, "not_human_typed", lambda _c: "no terminal")
    monkeypatch.setattr(humanproof, "strict", lambda: strict[0])
    theirs, own_item = {"id": "q-1", "from": "peer"}, {"id": "q-2", "from": NORM}

    def close(rec, **env):
        spoken = Config.from_env({**cfg.env, **env})
        try:
            return items.closer(spoken, World(spoken), rec)
        except CctError as e:
            return e.exit_code

    marker = {"CCT_VOICE_VIA": "claude-desktop"}
    assert close(theirs, **PAIR) == items.HUMAN
    assert close(theirs) == close(theirs, **marker) == EXIT_BLOCKED
    assert close(theirs, **{**PAIR, "CCT_VOICE_TOKEN": "not-the-token"}) == EXIT_BLOCKED
    tree[0] = NORM  # an agent that got hold of the token is still that agent
    assert close(theirs, **PAIR) == EXIT_BLOCKED and close(own_item, **PAIR) == NORM
    tree[0], strict[0] = "", True  # only the root-issued proof counts then
    assert close(theirs, **PAIR) == EXIT_BLOCKED


# ── 6. the secret comes from the account, never from the caller ──────────────
def _accepts(cfg, token, **env):
    return display.voice_token_ok(Config.from_env({**cfg.env, "CCT_VOICE_TOKEN": token, **env}))


def test_voice_30_a_caller_cannot_choose_the_secret_its_token_is_checked_against(
    cfg, account, tmp_path
):
    evil = tmp_path / "evil"
    planted = evil / "secrets" / "cct" / "voice_mcp_token"
    planted.parent.mkdir(parents=True)
    planted.write_text("mine")
    planted.chmod(0o600)
    (evil / "config").write_text(f"CCT_DIR={evil}\n")
    (evil / ".cct").symlink_to(evil)
    for how in (
        {"CCT_SECRET_CCT_VOICE_MCP_TOKEN": "mine"},
        {"CCT_SECRET_CMD": "echo mine"},
        {"CCT_VOICE_TOKEN_NAME": "other", "CCT_SECRET_OTHER": "mine"},
        {"CCT_DIR": str(evil)},
        {"CCT_PROFILE": str(evil / "config")},
        {"HOME": str(evil)},
    ):
        assert _accepts(cfg, "mine", **how) is False, how
        assert _accepts(cfg, VOICE_TOKEN, **how) is True, how
    assert _accepts(cfg, "t\u00f6ken") is False  # not ASCII: a no, not a crash


def test_voice_31_the_accounts_own_command_runs_with_the_accounts_own_path(
    account, tmp_path, monkeypatch
):
    def tool(folder, says):
        folder.mkdir(parents=True)
        (folder / "mysecret").write_text(f'#!/bin/sh\necho "{says}:$1:$PWD:$CCT_LEAK"\n')
        (folder / "mysecret").chmod(0o755)

    tool(account / ".local" / "bin", "real")
    tool(tmp_path / "evil", "evil")
    monkeypatch.setenv("PATH", f"{tmp_path / 'evil'}:{os.environ['PATH']}")
    monkeypatch.setenv("CCT_LEAK", "x")
    (account / ".cct" / "config").write_text(
        "CCT_SECRET_CMD=mysecret\nCCT_VOICE_TOKEN_NAME=box/tok\n"
    )
    own = secretprov.own_env()
    assert secretprov.read_own("box/tok", own) == f"real:box/tok:{account}:"
    assert display.voice_token_name() == "box/tok"


@pytest.mark.parametrize("spelled", ["~/state", "$HOME/state", "${HOME}/state", "{home}/state"])
def test_voice_32_the_accounts_own_state_folder_is_honoured(account, spelled):
    line = f"CCT_DIR={spelled.replace('{home}', str(account))}\n"
    (account / ".cct" / "config").write_text(line)
    assert secretprov.own_env()["CCT_DIR"] == f"{account}/state"


def test_only_the_accounts_own_config_can_demand_the_old_names(account, tmp_path, monkeypatch):
    other = tmp_path / "other"
    other.write_text("CCT_LEGACY_NAMES=required\n")
    monkeypatch.setenv("CCT_PROFILE", str(other))
    monkeypatch.setenv("CCT_LEGACY_NAMES", "required")
    (account / ".cct" / "config").write_text("")
    assert not legacy._required()
    (account / ".cct" / "config").write_text("CCT_LEGACY_NAMES=required\n")
    monkeypatch.setenv("CCT_LEGACY_NAMES", "")
    monkeypatch.setenv("HOME", str(tmp_path))
    assert legacy._required()


def test_voice_33_an_account_without_a_home_matches_nothing(cfg, monkeypatch):
    def nobody():
        raise KeyError("getpwuid(): uid not found")

    monkeypatch.setattr(secretprov, "own_home", nobody)
    assert _accepts(cfg, VOICE_TOKEN) is False
    assert display.voice_token_name() == display.VOICE_TOKEN_NAME


def test_voice_34_the_account_home_is_the_password_databases(monkeypatch):
    monkeypatch.setenv("HOME", "/somewhere/else")
    assert secretprov.own_home.__wrapped__() == pwd.getpwuid(os.getuid()).pw_dir


@pytest.mark.parametrize("entry", ["", ".", "home/x"])
def test_voice_35_a_home_that_is_no_absolute_path_raises(monkeypatch, entry):
    """'' would read /.cct/config, and a relative one the caller's folder."""
    monkeypatch.setattr(pwd, "getpwuid", lambda uid: types.SimpleNamespace(pw_dir=entry))
    monkeypatch.setattr(secretprov, "own_home", secretprov.own_home.__wrapped__)
    with pytest.raises(KeyError):
        secretprov.own_home()
    with pytest.raises(secretprov.SecretError):
        secretprov.own_env()
    assert display._own("CCT_HUMAN") == ""


# ── who the profile speaks as ────────────────────────────────────────────────
def test_voice_40_a_display_name_that_is_an_agents_name_is_not_the_human(cfg, own):
    own(CCT_HUMAN="alex", CCT_HUMAN_NAME="Al")
    assert display.human_display(cfg) == "Al"
    own(CCT_HUMAN="alex", CCT_HUMAN_NAME="Dsp-Agent")
    taken = cfg
    assert display.human_display(taken) == "alex"
    assert not display.is_voice_label(taken, "dsp-agent via claude-desktop")
    assert display.is_voice_label(taken, "alex@far via claude-desktop")


def test_voice_41_no_role_widens_the_voice_profile(cfg, monkeypatch):
    asked = []
    monkeypatch.setattr(mcp, "_self_name", lambda c: asked.append(c) or NORM)
    assert mcp._LiveProfile(cfg, "voice")() == "voice" and asked == []


def test_voice_42_an_agents_server_cannot_be_the_voice_profile(cfg):
    with pytest.raises(CctError, match="does not take --require-identity"):
        cli.cmd_mcp(cfg, ["--profile", "voice", "--require-identity"])


@pytest.mark.parametrize(
    ("who", "sender"), [("Al via claude-desktop", "Al via claude-desktop"), (NORM, None)]
)
def test_voice_43_ask_posts_as_the_human_and_never_relabels_an_agent(
    cfg, account, own, monkeypatch, capsys, who, sender
):
    got = []

    def post(c, world, kind, text, **kw):
        got.append((kind, text, kw["sender"]))
        return {"id": "q-1", "from": who, "on": "human"}

    monkeypatch.setattr(items, "post", post)
    monkeypatch.setattr(messaging, "resolved_sender", lambda c, world: who)
    own(CCT_HUMAN="alex", CCT_HUMAN_NAME="Al")
    spoken = Config.from_env({**cfg.env, **PAIR})
    assert cli._inbox_post(spoken, ["--q", "which?", "--json"]) == 0
    assert cli._inbox_post(cfg, ["--q", "plain", "--json"]) == 0  # no marker: the old path
    assert got == [("q", "which?", sender), ("q", "plain", None)]
    assert json.loads(capsys.readouterr().out.split("}")[0] + "}")["id"] == "q-1"


def test_voice_45_an_agents_parked_mail_does_not_carry_the_humans_name(cfg, monkeypatch):
    """`--on-wake --from <human>` from an agent: the parked label is the agent's own."""
    _agent(cfg, NORM, "open")
    monkeypatch.setattr(messaging, "resolved_sender_prov", lambda *a: ("dev1", "established"))
    messaging._park_on_wake(
        cfg, World(cfg), NORM, mapping_mod.load(cfg, NORM), "approved",
        high=False, kind="send", from_override="alex",
    )  # fmt: skip
    (row,) = inbox.rows(cfg, NORM)
    assert row["from"] == "dev1" and not row.get("from_display")


def test_voice_44_a_parked_send_keeps_the_label_the_pane_would_print(cfg, monkeypatch):
    """`cct send --on-wake` to a dormant agent parks the mail under the same sender label a live
    delivery stamps (`_attrib_base`), so the drained row reads like the live one."""
    _agent(cfg, NORM, "open")
    noted = []
    monkeypatch.setattr(messaging.alerts, "note_unknown_sender", lambda *a, **k: noted.append(k))
    rc = messaging._park_on_wake(
        cfg,
        World(cfg),
        NORM,
        mapping_mod.load(cfg, NORM),
        "parked hello",
        high=False,
        kind="send",
        from_override="",
    )
    assert rc == 0 and len(noted) == 1
    rows = inbox.rows(cfg, NORM)
    assert [r["text"] for r in rows] == ["parked hello"]
    assert rows[0]["from"] == noted[0]["sender"]
