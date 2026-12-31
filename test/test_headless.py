"""CALLS re-scope: call-master as a registered PANE-LESS agent (kind=call).

Fakes only: a synthetic cct dir, a dead tmux socket, hand-written mappings. The pin the whole
module rests on: a pane-less identity is a REAL registered agent — mapping, registry row, fleet
— whose sends are stored in its own inbox instead of refused as unmapped-and-lost; and no verb
ever starts a pane for it.
"""

import io
import json
import os
import time

import pytest
from conftest import as_host

from cct import (
    cli,
    compact,
    dbcli,
    display,
    engines,
    headless,
    isolation,
    lifecycle,
    mcp,
    messaging,
    orgs,
    peek,
    privacy,
    provenance,
    rename,
    secretprov,
)
from cct import mapping as mapping_mod
from cct import registry as registry_mod
from cct.config import Config
from cct.errors import EXIT_BLOCKED, EXIT_OK, EXIT_USAGE, CctError
from cct.lifecycle import SELF_RESOLVED
from cct.messaging import UNKNOWN_AGENT, resolved_sender_prov
from cct.messaging import send as messaging_send
from cct.resolve import SpawnArgs, World, resolve
from plugins.calls import native

NAME = display.DEFAULT_CALL
_TS = "%Y-%m-%dT%H:%M:%SZ"


def _env(home, cct_dir, **extra):
    return {
        "HOME": str(home),
        "CCT_DIR": str(cct_dir),
        # a nonexistent profile: a real box's ~/.cct/config would leak CCT_HUMAN into cfg
        "CCT_PROFILE": "/nonexistent/headless-test-profile",
        # a dead socket: every tmux query fails cleanly, no test touches a real server
        "CCT_TMUX_SOCKET": "cct-headless-test-dead-socket",
        **extra,
    }


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    c = Config.from_env(_env(tmp_path, tmp_path / "cct", CCT_SEND_ORIGIN="member-a"))
    os.makedirs(os.path.join(c.agent_root, "proj-a"), exist_ok=True)  # the registry's repo dir
    # r1 finding 1: registering a kind=call identity is HUMAN-ONLY — every test here acts as
    # the human at the terminal (the one shared seam the set-private tests patch the same way)
    monkeypatch.setattr(isolation, "_not_human", lambda cfg: "")
    return c


def _audit_rows(c):
    p = os.path.join(c.cct_dir, "isolation-audit.jsonl")
    with open(p, encoding="utf-8") as fh:
        return [json.loads(line) for line in fh.read().splitlines() if line]


def _register(c, name=NAME, **kw):
    return headless.register(
        c,
        name,
        desc=kw.pop("desc", "the voice call master"),
        project=kw.pop("project", "proj-a"),
        fleet=kw.pop("fleet", "cct"),
        **kw,
    )


def _bus_lines(c):
    with open(c.bus, encoding="utf-8") as fh:
        return [json.loads(line) for line in fh.read().splitlines() if line]


def _ago(seconds):
    return time.strftime(_TS, time.gmtime(time.time() - seconds))


# ── registration: a real identity, just pane-less ───────────────────────────
def test_hd_01_register_creates_a_paneless_identity(cfg, capsys):
    assert (
        cli.cmd_register(
            cfg,
            [
                "the voice call master",
                "--name",
                NAME,
                "--headless",
                "--project",
                "proj-a",
                "--fleet",
                "cct",
            ],
        )
        == EXIT_OK
    )
    assert "pane-less" in capsys.readouterr().out
    m = mapping_mod.load(cfg, NAME)
    assert headless.is_headless(m) and m["uuid"] == "" and m["cwd"] == ""
    assert m["fleet"] == "cct" and m["engine"] == "claude"
    row = registry_mod.load(cfg, "proj-a")["agents"]
    assert any(e.get("name") == NAME for e in row.values())


def test_hd_02_register_refusals(cfg):
    with pytest.raises(CctError) as e:  # --headless without --name: nothing to infer it from
        cli.cmd_register(cfg, ["x", "--headless", "--project", "proj-a"])
    assert e.value.exit_code == EXIT_USAGE
    with pytest.raises(
        CctError, match="pass --project <repo>"
    ):  # no project: a pane-less agent has no cwd to infer one
        _register(cfg, project="")
    with pytest.raises(
        CctError, match="invalid --name value"
    ):  # a bad name is refused at the same choke point as any name
        _register(cfg, name="bad name")
    write_mapping = mapping_mod.set_fields
    write_mapping(
        cfg, "hosted-agent", create=True, tmux_name="hosted-agent", cwd="/home/user/a", uuid="u1"
    )
    with pytest.raises(CctError) as e:  # a live agent's name is not takeable
        _register(cfg, name="hosted-agent")
    assert e.value.exit_code == EXIT_BLOCKED
    assert _register(cfg) == EXIT_OK  # the human creates the identity
    with pytest.raises(CctError) as e:  # r1 finding 1: an existing name of ANY kind is never
        _register(cfg)  # overwritten — re-registering the pane-less identity refuses too
    assert e.value.exit_code == EXIT_BLOCKED and "never overwritten" in str(e.value)
    registry_mod.upsert(  # a plain roster row (no mapping) is an existing name the same way
        cfg, "proj-a", "roster-agent", fleet="cct", session_id="", cwd=""
    )
    with pytest.raises(CctError) as e:
        _register(cfg, name="roster-agent")
    assert e.value.exit_code == EXIT_BLOCKED


def test_hd_02b_only_a_human_may_register(cfg, monkeypatch):
    monkeypatch.setattr(isolation, "_not_human", lambda cfg: "inside a cct session")
    with pytest.raises(CctError) as e:  # an agent is refused, nothing written
        _register(cfg)
    assert e.value.exit_code == EXIT_BLOCKED and "only the human" in str(e.value)
    assert mapping_mod.load(cfg, NAME) is None
    assert not os.path.exists(headless._path(cfg, NAME))
    rows = _audit_rows(cfg)  # every attempt leaves a row, refused included
    assert len(rows) == 1 and rows[0]["verb"] == "register-headless"
    assert rows[0]["by"] == "agent" and rows[0]["verdict"] == "refused"
    assert rows[0]["scope"] == f"headless/{NAME}" and rows[0]["proof"]
    monkeypatch.setattr(isolation, "_not_human", lambda cfg: "")
    assert _register(cfg) == EXIT_OK  # the human at the terminal registers it fine
    rows = _audit_rows(cfg)
    assert len(rows) == 2 and rows[1]["by"] == "unverified" and rows[1]["verdict"] == "ok"
    assert rows[1]["to"] == {"project": "proj-a", "fleet": "cct", "engine": "claude"}


def test_hd_03_predicates_and_the_silent_guard(cfg):
    assert not headless.is_headless(None) and not headless.is_headless({})
    assert not headless.is_headless({"kind": "other"}) and headless.is_headless({"kind": "call"})
    assert not headless.is_headless_name(cfg, "nobody")  # unknown name: not headless, no crash
    headless.refuse_verb(cfg, "nobody", "kill", "nothing to kill")  # silent for a normal name


# ── the send path: stored, not lost ─────────────────────────────────────────
def test_hd_04_a_send_to_the_identity_is_stored_not_refused(cfg, capsys):
    _register(cfg)
    world = World(cfg)
    assert messaging_send(cfg, world, NAME, "the answer is 42") == EXIT_OK
    assert "STORED" in capsys.readouterr().err
    rows = headless.messages(cfg, NAME)
    assert rows == [{"seq": 1, "ts": rows[0]["ts"], "from": "member-a", "text": "the answer is 42"}]
    bus = _bus_lines(cfg)
    assert len(bus) == 1 and bus[0]["kind"] == "send" and bus[0]["status"] == "stored"
    assert bus[0]["target_state"] == "paneless" and bus[0]["from"] == "member-a"
    assert messaging_send(cfg, world, NAME, "a late reply", on_wake=True) == EXIT_OK
    assert [r["seq"] for r in headless.messages(cfg, NAME)] == [1, 2]


def test_hd_05_the_cursor_and_retention_of_the_inbox(cfg):
    _register(cfg)
    mf = headless._path(cfg, NAME)
    os.makedirs(os.path.dirname(mf), exist_ok=True)
    with open(mf, "w", encoding="utf-8") as fh:  # old rows, a ts-less row, a corrupt line
        fh.write(json.dumps({"seq": 1, "ts": _ago(3 * 86400), "from": "a", "text": "stale"}) + "\n")
        fh.write(json.dumps({"seq": 2, "ts": "", "from": "b", "text": "no ts, dropped"}) + "\n")
        fh.write("{not json\n")
        fh.write(json.dumps([1, 2]) + "\n")  # valid JSON, not a row: skipped, not stored
        fh.write("\n")
    row = headless.store(cfg, NAME, "member-a", "fresh")
    assert row["seq"] == 3  # seq never regresses, not even past a prune
    texts = [r["text"] for r in headless.messages(cfg, NAME)]
    # the stale row expired; the ts-less row is dropped by the same prune (r2 nit 5: a row
    # with no ts can never be judged "recent", so the retention window applies to it too);
    # the corrupt line skipped
    assert texts == ["fresh"]
    kept = open(headless.archive_path(cfg, NAME), encoding="utf-8").read().splitlines()
    assert [json.loads(kept[0])["text"], json.loads(kept[1])["text"], *kept[2:]] == [
        "stale",
        "no ts, dropped",
        "{not json",
        "[1, 2]",
    ]  # X38: everything that left the inbox is on disk, the unreadable lines too
    assert [r["seq"] for r in headless.messages(cfg, NAME, since=2)] == [3]  # the cursor
    assert headless.messages(cfg, "never-registered") == []  # no store yet: empty, no crash


def test_hd_06_caps_and_junk_env_values(cfg):
    _register(cfg)
    cfg.env["CCT_HEADLESS_MAX_BYTES"] = "16"
    with pytest.raises(CctError) as e:
        headless.store(cfg, NAME, "member-a", "far over the tiny cap")
    assert e.value.exit_code == EXIT_USAGE
    with pytest.raises(
        CctError, match="not valid UTF-8"
    ):  # a lone surrogate cannot be stored as text
        headless.store(cfg, NAME, "member-a", "lone \udc80 byte")
    cfg.env["CCT_HEADLESS_MAX_BYTES"] = "junk"  # an unparseable knob is the default
    cfg.env["CCT_HEADLESS_RETENTION_HOURS"] = "junk"
    assert headless.store(cfg, NAME, "member-a", "default cap then").get("seq") == 1


def _with_origin(cfg, tmp_path, origin):
    """A Config over the SAME state dir (same mappings, same privacy flags), other sender."""
    return Config.from_env(_env(tmp_path, cfg.cct_dir, CCT_SEND_ORIGIN=origin))


def test_hd_07_private_refused_both_ways(cfg, tmp_path, monkeypatch):
    _register(cfg)
    orgs.add_fleet(cfg, "Ghost", "secret-fleet", create_org=True)
    mapping_mod.set_fields(
        cfg,
        "priv-agent",
        create=True,
        tmux_name="priv-agent",
        cwd="/home/user/p",
        uuid="u-p",
        fleet="secret-fleet",
    )
    monkeypatch.setattr(isolation, "_not_human", lambda cfg: "")  # the human sets privacy
    assert dbcli.cmd_org(cfg, ["set-private", "Ghost", "--fleet", "secret-fleet", "on"]) == 0
    privacy.reset()
    try:
        # receive: a private-fleet sender never reaches the pane-less inbox (rc 10, both
        # refusals come BEFORE anything is stored)
        with pytest.raises(CctError) as e:
            messaging_send(_with_origin(cfg, tmp_path, "priv-agent"), World(cfg), NAME, "private")
        assert e.value.exit_code == privacy.EXIT_PRIVATE
        assert headless.messages(cfg, NAME) == []
        # send: the call identity never messages a private-fleet agent (rc 10, refused
        # BEFORE the revive — waking a private agent is already contact)
        with pytest.raises(CctError) as e:
            messaging_send(_with_origin(cfg, tmp_path, NAME), World(cfg), "priv-agent", "asking")
        assert e.value.exit_code == privacy.EXIT_PRIVATE
        # and the wall does not over-block: a normal sender to a private agent gets the
        # ordinary revive refusal, not the call wall
        with pytest.raises(CctError) as e:
            messaging_send(
                _with_origin(cfg, tmp_path, "member-a"), World(cfg), "priv-agent", "normal"
            )
        assert e.value.exit_code != privacy.EXIT_PRIVATE
    finally:
        privacy.reset()


def test_hd_08_a_normal_send_still_refuses_an_unknown_target(cfg):
    _register(cfg)
    # the headless branch and the private guard sit BEFORE the revive rule: an unknown
    # target still gets the ordinary unmapped refusal, unchanged
    with pytest.raises(CctError) as e:
        messaging_send(cfg, World(cfg), "nobody-home", "anyone?")
    assert e.value.exit_code != EXIT_OK and "nobody-home" in str(e.value)


# ── lifecycle: no verb ever starts a pane for the identity ──────────────────
def test_hd_08b_the_private_guard_is_silent_for_open_targets(cfg):
    _register(cfg)
    headless.refuse_private_target(cfg, World(cfg), "plain-agent")  # no private fleet: no-op


def test_hd_09_every_pane_verb_refuses_clearly(cfg):
    _register(cfg)
    world = World(cfg)
    for call, verb in (
        (lambda: lifecycle.kill(cfg, world, NAME), "kill"),
        (lambda: lifecycle.restart(cfg, world, NAME), "restart"),
        (lambda: peek.peek(cfg, world, NAME), "peek"),
        (lambda: compact.run(cfg, world, [NAME]), "compact"),
        (lambda: resolve(cfg, world, SpawnArgs(positionals=[NAME])), "attach"),
    ):
        with pytest.raises(CctError) as e:
            call()
        assert e.value.exit_code == EXIT_BLOCKED and "pane-less" in str(e.value), verb


def test_hd_10_resolve_still_creates_a_normal_name(cfg):
    from conftest import FakeWorld

    r = resolve(cfg, FakeWorld(cfg), SpawnArgs(positionals=["plain-agent"]))
    assert r.name == "plain-agent" and r.mode == "fresh"  # the guard is silent for it


def test_hd_11_no_revive_plan_ever_lists_the_identity(cfg):
    from conftest import FakeWorld

    from cct import recover

    _register(cfg)
    plan = recover.plan(cfg, FakeWorld(cfg, live=set()))
    assert plan["was_live"] == []  # empty uuid + never a live session: nothing to revive


# ── the call profile: sender pinned to the registered identity ─────────────
def test_hd_12_pin_call_sender(cfg):
    with pytest.raises(CctError) as e:  # serving before registering would mint a ghost
        headless.pin_call_sender(cfg)
    assert e.value.exit_code == EXIT_USAGE
    _register(cfg)
    assert headless.pin_call_sender(cfg) == NAME
    assert cfg.env["CCT_SEND_ORIGIN"] == NAME and cfg.child_env()["CCT_SEND_ORIGIN"] == NAME


def test_hd_13_no_call_profile_tool_surface_in_this_layer(tmp_path):
    # r1 finding 5: the profile surface belongs to the sibling call/voice PR — this layer
    # keeps the identity only, so `call` is no profile value anywhere it was added
    assert "call" not in mcp.PROFILES
    with pytest.raises(CctError, match="CCT_MCP_PROFILE must be"):  # neither a config value...
        Config.from_env(_env(tmp_path, tmp_path / "cct", CCT_MCP_PROFILE="call"))
    cfg = Config.from_env(_env(tmp_path, tmp_path / "cct"))
    with pytest.raises(CctError) as e:  # ...nor a CLI --profile value
        cli.cmd_mcp(cfg, ["--profile", "call"])
    assert e.value.exit_code == EXIT_USAGE


def test_hd_14_profile_wiring_and_server_args(tmp_path):
    for profile, want in (
        ("core", ["mcp"]),
        ("full", ["mcp", "--profile", "full"]),
    ):
        c = Config.from_env(_env(tmp_path, tmp_path / "cct", CCT_MCP_PROFILE=profile))
        assert c.mcp_profile == profile and mcp._server_args(c) == want
    with pytest.raises(
        CctError, match="CCT_MCP_PROFILE must be"
    ):  # an unknown profile value stays a hard config error
        Config.from_env(_env(tmp_path, tmp_path / "cct", CCT_MCP_PROFILE="bogus"))


def test_hd_15_cmd_register_routes_the_normal_path_too(cfg, monkeypatch):
    from cct import fleet

    seen = {}
    monkeypatch.setattr(fleet, "register", lambda *a, **k: seen.update(ok=True) or 0)
    assert cli.cmd_register(cfg, ["just a session"]) == 0 and seen["ok"] is True


def test_hd_16_archive_then_reregister_completes_the_human_workflow(cfg):
    """r2 finding 3: the human's archive -> re-register workflow must COMPLETE. The removal
    is WHOLE (roster row and inbox go with the mapping — cleared rows are never resurrected),
    and the re-register takes the retired name (the archived record is set aside) instead of
    deadlocking on "already in a fleet roster"."""
    from cct import archive
    from cct.resolve import World

    assert _register(cfg) == EXIT_OK
    headless.store(cfg, NAME, "member-a", "one")
    world = World(cfg)
    assert archive.run(cfg, world, [NAME], why="retire", out=io.StringIO()) == 0
    assert mapping_mod.load(cfg, NAME) is None  # the mapping is retired (archived, kept)
    assert NAME not in registry_mod.all_agent_names(cfg)  # the roster row went with it
    assert not os.path.exists(headless._path(cfg, NAME))  # and so did the inbox
    headless.clear_inbox(cfg, NAME)  # clearing again is a no-op, never an error
    assert _register(cfg, fleet="newfleet") == EXIT_OK  # the name is free for the human
    m = mapping_mod.load(cfg, NAME)
    assert headless.is_headless(m) and m["fleet"] == "newfleet"
    assert headless.messages(cfg, NAME) == []  # fresh inbox: cleared rows never rejoin it
    headless.store(cfg, NAME, "member-a", "two")
    assert headless.messages(cfg, NAME)[0]["seq"] == 1  # the seq restarts on the fresh store


def test_hd_17_purge_roster_removes_the_row_and_skips_shapeless_files(cfg):
    """purge_roster (the retire half of r2 finding 3): the row goes from every registry it is
    in; a corrupt file or a shapeless `agents` value is skipped, never a crash."""
    registry_mod.upsert(cfg, "proj-a", "victim", fleet="cct", session_id="", cwd="")
    repo_b = os.path.join(cfg.agent_root, "proj-b")
    os.makedirs(repo_b, exist_ok=True)
    with open(os.path.join(repo_b, "cct-agents.json"), "w", encoding="utf-8") as fh:
        fh.write("{ NOT JSON")  # corrupt: skipped
    repo_c = os.path.join(cfg.agent_root, "proj-c")
    os.makedirs(repo_c, exist_ok=True)
    with open(os.path.join(repo_c, "cct-agents.json"), "w", encoding="utf-8") as fh:
        fh.write('{"agents": "not a dict"}')  # shapeless: skipped
    names = {
        e.get("name") for e in (registry_mod.load(cfg, "proj-a") or {}).get("agents", {}).values()
    }
    assert "victim" in names
    headless.purge_roster(cfg, "victim")
    names = {
        e.get("name") for e in (registry_mod.load(cfg, "proj-a") or {}).get("agents", {}).values()
    }
    assert "victim" not in names
    assert os.path.exists(os.path.join(repo_b, "cct-agents.json"))  # untouched, not crashed on
    assert os.path.exists(os.path.join(repo_c, "cct-agents.json"))


def test_hd_18_clear_inbox_takes_the_debris_and_never_the_lock_file(cfg):
    """r3 finding 2 wanted the orphaned .lock gone too; the review of #1628 showed what that
    costs: a sender waiting on the removed lock and the next one overwrite each other."""
    _register(cfg)
    mf = headless._path(cfg, NAME)
    os.makedirs(os.path.dirname(mf), exist_ok=True)
    with open(mf + ".lock", "w", encoding="utf-8"):
        pass  # a lock, no inbox file
    lock = os.stat(mf + ".lock").st_ino
    assert headless.clear_inbox(cfg, NAME) == 0
    for present in (("", ".tmp"), (".tmp",), ("",)):  # one missing never stops the other
        for suffix in present:
            with open(mf + suffix, "w", encoding="utf-8"):
                pass
        headless.clear_inbox(cfg, NAME)
        assert not any(os.path.exists(mf + s) for s in ("", ".tmp")), present
    assert os.stat(mf + ".lock").st_ino == lock  # the same file, all along


def test_hd_18b_a_killed_stores_tmp_is_kept_aside_never_removed_or_overwritten(cfg):
    _register(cfg)
    mf = headless._path(cfg, NAME)
    kept = os.path.dirname(headless.archive_path(cfg, NAME))
    os.makedirs(os.path.dirname(mf), exist_ok=True)

    def leave(text):
        with open(mf + ".tmp", "w", encoding="utf-8") as fh:
            fh.write(text)

    leave("half of one")
    headless.clear_inbox(cfg, NAME)  # the retire path
    leave("half of two")
    headless.store(cfg, NAME, "sender", "hello")  # the next store writes the same name
    aside = []
    for entry in sorted(os.listdir(kept)):
        assert entry.startswith(f"{NAME}.jsonl.tmp.") and entry.endswith(".unaccepted")
        with open(os.path.join(kept, entry), encoding="utf-8") as fh:
            aside.append(fh.read())
    assert aside == ["half of one", "half of two"]
    assert [r["text"] for r in headless.messages(cfg, NAME)] == ["hello"]


def test_hd_19_the_verb_guard_never_crashes_on_a_minimal_cfg():
    """Gate train 321: `kill` on a unit double's SimpleNamespace cfg crashed inside the
    pane-less guard (the store layer asked for db kill-switch attrs the double lacks). The
    guard reads a cfg that cannot answer the store question as NOT headless — it sits first
    on verb paths shared with such fakes and must never be what crashes them."""
    from types import SimpleNamespace

    bare = SimpleNamespace(cct_dir="/x")
    assert headless.is_headless_name(bare, "anyone") is False
    headless.refuse_verb(bare, "anyone", "kill", "nothing to kill")  # silent, never a crash


def test_hd_02c_register_without_a_project_names_the_flag(cfg):
    with pytest.raises(CctError, match="pass --project"):
        _register(cfg, project="")


# ── outside sessions: the token proof, send as itself, the inbox from a shell ──
TOKEN = "fake-headless-token-7c1"  # noqa: S105 -- a test value


@pytest.fixture
def outside(tmp_path, monkeypatch):
    """A throwaway ACCOUNT whose own cct dir holds the identity, its secret and no agent above."""
    home = tmp_path / "account"
    secret = home / ".cct" / "secrets" / "cct" / "headless" / f"{NAME}_token"
    secret.parent.mkdir(parents=True)
    secret.write_text(TOKEN + "\n")
    secret.chmod(0o600)
    monkeypatch.setattr(secretprov, "own_home", lambda: str(home))
    monkeypatch.setattr(provenance, "kernel_agent", lambda _c: "")
    monkeypatch.setattr(isolation, "_not_human", lambda cfg: "")

    def make(**extra):
        claim = {"CCT_HEADLESS_AS": NAME, "CCT_HEADLESS_TOKEN": TOKEN, **extra}
        env = _env(home, home / ".cct", **claim)
        return Config.from_env({k: v for k, v in env.items() if v is not None})

    c = make()
    os.makedirs(os.path.join(c.agent_root, "proj-a"), exist_ok=True)
    _register(c)
    make.secret = secret
    make.home = home
    return make


def _human(c):
    """The same state, a process that claims nothing: the human at the terminal."""
    env = {k: v for k, v in c.env.items() if not k.startswith("CCT_HEADLESS")}
    return Config.from_env(env)


def _no_token_anywhere(folder, capsys):
    out = capsys.readouterr()
    assert TOKEN not in out.out + out.err
    for root, _dirs, files in os.walk(folder):
        for f in files:
            path = os.path.join(root, f)
            if "secrets" not in path:
                with open(path, "rb") as fh:
                    assert TOKEN.encode() not in fh.read(), path


def test_hd_20_a_proven_session_sends_as_itself(outside, capsys):
    c = outside()
    mapping_mod.set_fields(
        c, "other-call", create=True, tmux_name="other-call", uuid="", kind="call"
    )
    assert headless.proven(c) == NAME
    assert cli.cmd_send(c, ["other-call", "hello"]) == EXIT_OK
    assert headless.messages(c, "other-call")[0]["from"] == NAME
    assert _bus_lines(c)[0]["from"] == NAME
    assert resolved_sender_prov(c, World(c)) == (NAME, provenance.CLAIMED)
    # an explicit origin is cct's own relay: the ladder as before
    assert resolved_sender_prov(c, World(c), "member-b@host-a")[0] == "member-b@host-a"
    # nothing this verb starts inherits the proof
    child = c.child_env()
    assert "CCT_HEADLESS_AS" not in child and "CCT_HEADLESS_TOKEN" not in child
    assert c.env["CCT_HEADLESS_AS"] == NAME
    _no_token_anywhere(outside.home, capsys)


def test_hd_21_every_failed_proof_is_one_refusal(outside, tmp_path, monkeypatch, capsys):
    bad = [
        outside(CCT_HEADLESS_TOKEN="wrong"),  # noqa: S106
        outside(CCT_HEADLESS_TOKEN=None),
        outside(CCT_HEADLESS_AS="../x"),
        outside(CCT_HEADLESS_AS="alex", CCT_HUMAN="alex"),
        outside(CCT_HEADLESS_AS="nobody-here"),
    ]
    said = set()
    for c in bad:
        assert headless.proven(c) == ""
        for verb in (cli.cmd_send, cli.cmd_send_human, cli.cmd_inbox):
            with pytest.raises(CctError) as e:
                verb(c, [NAME, "hello"] if verb is not cli.cmd_inbox else [])
            assert e.value.exit_code == EXIT_BLOCKED
            said.add(str(e.value))
    c = outside()
    for claim in (["--from", "member-b"], ["--as-worker-of", "member-b"]):
        with pytest.raises(CctError) as e:
            cli.cmd_send(c, [*claim, NAME, "two claims"])
        said.add(str(e.value))
    second = outside(CCT_SEND_ORIGIN="member-b")
    with pytest.raises(CctError) as e:
        cli.cmd_send(second, [NAME, "two claims"])
    said.add(str(e.value))
    assert resolved_sender_prov(second, World(second))[0] == UNKNOWN_AGENT
    assert said == {headless.UNPROVEN}
    assert headless.messages(c, NAME) == [] and not os.path.exists(c.bus)
    with pytest.raises(CctError, match="--async"):
        cli.cmd_send(c, ["--async", NAME, "x"])
    outside.secret.write_text("\n")  # an empty secret proves nothing
    assert headless.proven(c) == ""
    outside.secret.write_text("rotated\n")
    assert headless.proven(c) == ""
    _no_token_anywhere(outside.home, capsys)


def test_hd_22_a_bad_proof_is_never_the_human(outside, monkeypatch):
    c = outside(CCT_HEADLESS_TOKEN="wrong", CCT_HUMAN="alex")  # noqa: S106
    monkeypatch.setattr(messaging, "has_controlling_tty", lambda: True)
    assert resolved_sender_prov(c, World(c)) == (UNKNOWN_AGENT, provenance.UNKNOWN)


def test_hd_22b_an_agent_cannot_hide_behind_a_bad_claim(outside, monkeypatch, capsys):
    monkeypatch.setattr(provenance, "kernel_agent", lambda _c: "member-a")
    monkeypatch.setattr(lifecycle, "_self_by_ancestry", lambda _w: ("member-a", SELF_RESOLVED))
    c = outside(CCT_HEADLESS_TOKEN="wrong")  # noqa: S106
    got = resolved_sender_prov(c, World(c))
    assert got[0] == "member-a" and got == resolved_sender_prov(_human(c), World(c))
    with pytest.raises(CctError) as e:  # a broadcast carries text as a send does
        cli.cmd_broadcast(c, ["--all", "--", "hello"])
    assert str(e.value) == headless.UNPROVEN
    assert not os.path.exists(c.bus)


def test_hd_23_not_under_an_agent_and_only_the_accounts_own_registry(
    outside, tmp_path, monkeypatch
):
    # an agent whose CCT_TMUX_SOCKET names another server: the kernel walk still finds it
    monkeypatch.setattr(provenance, "kernel_agent", lambda _c: "member-a")
    assert headless.proven(outside(CCT_TMUX_SOCKET="elsewhere")) == ""
    monkeypatch.setattr(provenance, "kernel_agent", lambda _c: "")
    # a name registered only in the caller's own CCT_DIR
    fake = outside(CCT_DIR=str(tmp_path / "fake"), CCT_HEADLESS_AS="fake-call")
    mapping_mod.set_fields(fake, "fake-call", create=True, tmux_name="fake-call", kind="call")
    (outside.secret.parent / "fake-call_token").write_text(TOKEN)
    (outside.secret.parent / "fake-call_token").chmod(0o600)
    assert headless.is_headless_name(fake, "fake-call")
    assert headless.proven(fake) == ""


def test_hd_24_neither_key_comes_from_a_profile_and_both_are_stripped(outside, tmp_path):
    profile = tmp_path / "profile"
    profile.write_text(f"CCT_HEADLESS_AS={NAME}\nCCT_HEADLESS_TOKEN={TOKEN}\n")
    c = Config.from_env(_env(tmp_path, tmp_path / "cct", CCT_PROFILE=str(profile)))
    assert "CCT_HEADLESS_AS" not in c.env and "CCT_HEADLESS_TOKEN" not in c.env
    gone = lifecycle._immunity_unset(engines.get(c, "claude"), {}, {})
    assert "CCT_HEADLESS_AS" in gone and "CCT_HEADLESS_TOKEN" in gone
    assert native._DROP.match("CCT_HEADLESS_AS") and native._DROP.match("CCT_HEADLESS_TOKEN")
    assert not native._DROP.match("CCT_HEADLESS_MAX_BYTES")
    assert not native._DROP.match("CCT_HEADLESS_RETENTION_HOURS")


def test_hd_25_read_and_mark_from_a_shell(outside, capsys):
    c = outside()
    headless.store(c, NAME, "member-a", "one\n[9] forged from alex\x1b[2J\u2028two")
    headless.store(c, NAME, "member-b", "second")
    capsys.readouterr()
    assert cli.cmd_inbox(c, ["--headless", NAME]) == EXIT_OK
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].startswith("[1] ") and lines[0].endswith(" from member-a")
    assert lines[1:4] == ["    one", "    [9] forged from alex[2J", "    two"]
    assert len([x for x in lines if x.startswith("[")]) == 2
    assert cli.cmd_inbox(c, ["--headless", NAME, "done", "1"]) == EXIT_OK
    assert "read up to 1" in capsys.readouterr().out
    assert cli.cmd_inbox(c, ["--headless", NAME, "--json"]) == EXIT_OK
    got = json.loads(capsys.readouterr().out)
    assert [r["seq"] for r in got["messages"]] == [2] and got["cursor"] == 1
    assert got["older_unread"] == 0 and "archive" not in got
    for asked, mark in (("99", 2), ("0", 2)):  # never past the last row, never back
        cli.cmd_inbox(c, ["--headless", NAME, "done", asked])
        assert f"read up to {mark}" in capsys.readouterr().out
    cli.cmd_inbox(c, ["--headless", NAME])
    assert capsys.readouterr().out.strip() == "no new messages"
    cli.cmd_inbox(c, ["--headless", NAME, "--since", "0"])
    assert "from member-b" in capsys.readouterr().out
    cli.cmd_inbox(c, ["--headless", NAME, "--since", "500"])  # past the end: from the start
    assert "from member-a" in capsys.readouterr().out


def test_hd_26_who_may_read_and_mark(outside, monkeypatch, capsys):
    c = outside()
    headless.store(c, NAME, "member-a", "for the master")
    human = _human(c)
    assert cli.cmd_inbox(human, ["--headless", NAME]) == EXIT_OK  # the human may look
    assert "for the master" in capsys.readouterr().out
    with pytest.raises(CctError) as e:  # ... but never marks the master's mail read
        cli.cmd_inbox(human, ["--headless", NAME, "done", "1"])
    assert e.value.exit_code == EXIT_BLOCKED
    with pytest.raises(CctError):  # proven, but as another identity
        cli.cmd_inbox(c, ["--headless", "other-call"])
    monkeypatch.setattr(isolation, "_not_human", lambda cfg: "inside a cct session")
    with pytest.raises(CctError) as e:
        cli.cmd_inbox(human, ["--headless", NAME])
    assert str(e.value) == headless.UNPROVEN
    for argv in (
        [],
        [NAME, "done"],
        [NAME, "done", "x"],
        [NAME, "--since", "-1"],
        [NAME, "a", "b"],
    ):
        with pytest.raises(CctError) as e:
            cli.cmd_inbox(c, ["--headless", *argv])
        assert e.value.exit_code == EXIT_USAGE
    monkeypatch.setattr(isolation, "_not_human", lambda cfg: "")
    with pytest.raises(CctError, match="not a registered pane-less agent"):
        cli.cmd_inbox(human, ["--headless", "nobody-here"])


def test_hd_27_old_unread_rows_are_named_and_private_senders_stay_hidden(
    outside, monkeypatch, capsys
):
    c = outside()
    as_host(monkeypatch, str(outside.home), {**c.process_env, "CCT_DB": "off"})
    orgs.add_fleet(c, "Ghost", "secret-fleet", create_org=True)
    mapping_mod.set_fields(
        c, "priv-agent", create=True, tmux_name="priv-agent", uuid="u-p", fleet="secret-fleet"
    )
    mapping_mod.set_fields(
        c, "member-a", create=True, tmux_name="member-a", uuid="u-a", fleet="cct"
    )
    mf = headless._path(c, NAME)
    os.makedirs(os.path.dirname(mf), exist_ok=True)
    with open(mf, "w", encoding="utf-8") as fh:
        for seq, sender in ((1, "member-a"), (2, "member-a"), (3, "priv-agent")):
            row = {"seq": seq, "ts": _ago(3 * 86400), "from": sender, "text": f"old {seq}"}
            fh.write(json.dumps(row) + "\n")
        fh.write("{torn\n")
    headless.store(c, NAME, "priv-agent", "fresh private")
    assert dbcli.cmd_org(_human(c), ["set-private", "Ghost", "--fleet", "secret-fleet", "on"]) == 0
    privacy.reset()
    try:
        capsys.readouterr()
        cli.cmd_inbox(c, ["--headless", NAME])
        out = capsys.readouterr().out
        assert "fresh private" not in out and "no new messages" in out
        assert f"2 unread messages are older and in {headless.archive_path(c, NAME)}" in out
        cli.cmd_inbox(c, ["--headless", NAME, "--json"])
        got = json.loads(capsys.readouterr().out)
        assert got["older_unread"] == 2 and got["archive"] == headless.archive_path(c, NAME)
        with pytest.raises(CctError) as e:  # the proof does not open a private fleet
            cli.cmd_send(c, ["priv-agent", "hello"])
        assert e.value.exit_code == privacy.EXIT_PRIVATE
    finally:
        privacy.reset()


def test_hd_28_a_new_identity_starts_with_a_new_read_mark(outside, capsys):
    c = outside()
    for n in range(3):
        headless.store(c, NAME, "member-a", f"old {n}")
    cli.cmd_inbox(c, ["--headless", NAME, "done", "3"])
    assert headless.clear_inbox(c, NAME) == 3  # what `cct archive` does
    kept = os.listdir(os.path.dirname(headless.archive_path(c, NAME)))
    assert any(f.startswith(f"{NAME}.jsonl.cursor.") for f in kept)
    headless.store(c, NAME, "member-a", "first of the new one")
    capsys.readouterr()
    cli.cmd_inbox(c, ["--headless", NAME])
    out = capsys.readouterr().out
    assert "first of the new one" in out and "older" not in out
    assert headless.clear_inbox(c, NAME) == 1  # again, with no read mark to move


def test_hd_29_the_read_mark_moves_with_a_renamed_identity(outside):
    c = outside()
    headless.store(c, NAME, "member-a", "x")
    cli.cmd_inbox(c, ["--headless", NAME, "done", "1"])
    orgs.add_fleet(c, "Org-a", "cct", create_org=True)
    rename.move_paneless(c, NAME, "new-call", fleet="cct")
    assert headless._cursor(c, "new-call") == 1
