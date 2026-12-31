"""P1 privacy: a private fleet's agents have no pane or transcript text read, shown or stored.

Fakes only: fake tmux, fake mappings, fake reports. Every blocked path refuses for a private
fleet and still works for a normal one; the delivery path (draft guard, pane classification)
keeps working for a private agent; `set-private` is human only.
"""

import io
import json
import os
import time
from types import SimpleNamespace

import pytest
from conftest import as_host

from cct import (
    cli,
    dbcli,
    digest,
    errlog,
    errors,
    fleetreport,
    isolation,
    orgs,
    panegone,
    peek,
    privacy,
    promptcli,
    ptyholder,
    rollback,
    shadow,
    transcripts,
)
from cct import egressbroker as eb
from cct import mapping as mapping_mod
from cct.config import Config
from cct.errors import CctError
from cct.jsonio import write_json_atomic

PRIV, NORM = "dsp-agent", "plain-agent"


class FakeTmux:
    """A tmux whose every pane read is counted: a private agent must cost zero reads."""

    def __init__(self, panes):
        self.panes, self.reads = dict(panes), []

    def has_session(self, name):
        return name in self.panes

    def capture_pane(self, name, scrollback=None):
        self.reads.append(name)
        return self.panes.get(name, "")

    def window_activity(self, name):
        return None

    def cursor(self, name):
        return (2, 1)

    def capture_pane_esc(self, name):
        self.reads.append(name)
        return self.panes.get(name, "")


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    c = Config.from_env({"HOME": str(tmp_path), "CCT_DIR": str(tmp_path / "cct")})
    orgs.add_fleet(c, "Org-ops", "private-fleet", create_org=True)
    orgs.add_fleet(c, "Org-ops", "ordinary")
    for name, fleet in ((PRIV, "private-fleet"), (NORM, "ordinary")):
        write_json_atomic(
            mapping_mod.path(c, name), {"name": name, "fleet": fleet, "uuid": "u-" + name}
        )
    monkeypatch.setattr(isolation, "_not_human", lambda cfg: "")  # the human by default
    as_host(monkeypatch, c.home, c.process_env)  # only the host's own records place an agent
    privacy.reset()
    yield c
    privacy.reset()


def _on(cfg, state="on"):
    assert dbcli.cmd_org(cfg, ["set-private", "Org-ops", "--fleet", "private-fleet", state]) == 0


def test_pv_01_default_off_and_the_predicate(cfg):
    assert not privacy.is_private(cfg, PRIV) and not privacy.is_private_fleet(cfg, "ordinary")
    _on(cfg)
    assert privacy.is_private(cfg, PRIV)
    assert not privacy.is_private(cfg, NORM) and not privacy.is_private(cfg, "no-such-agent")
    assert privacy.stub_for(cfg, PRIV) == privacy.STUB and privacy.stub_for(cfg, NORM) == ""
    _on(cfg, "off")
    assert not privacy.is_private(cfg, PRIV)


def test_pv_02_set_private_is_human_only_and_audited(cfg, monkeypatch):
    monkeypatch.setattr(isolation, "_not_human", lambda cfg: "inside a cct session")
    with pytest.raises(CctError) as e:
        _on(cfg)
    assert e.value.exit_code == errors.EXIT_BLOCKED and not privacy.is_private(cfg, PRIV)
    monkeypatch.setattr(isolation, "_not_human", lambda cfg: "")
    _on(cfg)
    monkeypatch.setattr(isolation, "_not_human", lambda cfg: "inside a cct session")
    with pytest.raises(
        CctError, match="only the human may turn a fleet's privacy"
    ):  # an agent may never turn it off either
        _on(cfg, "off")
    assert privacy.is_private(cfg, PRIV)
    rows = [json.loads(x) for x in open(os.path.join(cfg.cct_dir, "isolation-audit.jsonl"))]
    assert [(r["verb"], r["by"], r["verdict"]) for r in rows] == [
        ("set-private", "agent", "refused"),
        ("set-private", "unverified", "ok"),
        ("set-private", "agent", "refused"),
    ]
    with pytest.raises(
        CctError, match="'private' is a sandbox cell key"
    ):  # the generic settings writer does not reach it either
        isolation.refuse_generic("private")


def test_pv_03_bad_input_and_the_dash_mirror(cfg):
    for rest, why in (
        (["Org-ops", "on"], r"set-private: <org> --fleet <fleet> on\|off"),
        (
            ["Org-ops", "--fleet", "private-fleet", "maybe"],
            r"set-private: <org> --fleet <fleet> on\|off",
        ),
        (["nope", "--fleet", "private-fleet", "on"], "no such org 'nope'"),
        (["Org-ops", "--fleet", "not-a-member", "on"], "fleet 'not-a-member' is not in org"),
    ):
        with pytest.raises(CctError, match=why):
            dbcli.cmd_org(cfg, ["set-private", *rest])
    _on(cfg)
    mirror = os.path.join(cfg.cct_dir, privacy.MIRROR)
    assert json.load(open(mirror))["fleets"] == ["private-fleet"]
    _on(cfg, "off")
    assert json.load(open(mirror))["fleets"] == []


def test_pv_04_net_and_show_display_it(cfg, capsys):
    _on(cfg)
    capsys.readouterr()
    eb.command(cfg, "net", ["Org-ops"], False)
    assert "[private fleets: private-fleet]" in capsys.readouterr().out
    eb.command(cfg, "net", ["Org-ops"], True, "private-fleet")
    assert json.loads(capsys.readouterr().out)["orgs"][0]["private"] is True
    eb.command(cfg, "net", ["Org-ops"], False, "private-fleet")
    assert "[private fleet]" in capsys.readouterr().out
    eb.command(cfg, "net", ["Org-ops"], False, "ordinary")
    assert "private" not in capsys.readouterr().out
    assert dbcli.cmd_org(cfg, ["show", "Org-ops"]) == 0
    out = capsys.readouterr().out
    assert "fleet private-fleet: private" in out and "fleet ordinary" not in out


def test_pv_05_peek_refuses_private_and_works_for_a_normal_agent(cfg):
    _on(cfg)
    tmux = FakeTmux({PRIV: "secret pane text", NORM: "ordinary output\n❯\n"})
    world = SimpleNamespace(tmux=tmux)
    for as_json in (True, False):
        with pytest.raises(CctError) as e:
            peek.peek(cfg, world, PRIV, as_json=as_json, out=io.StringIO())
        assert e.value.exit_code == privacy.EXIT_PRIVATE and privacy.STUB in str(e.value)
        assert "secret" not in str(e.value)
    assert tmux.reads == []  # not one tmux read for the private agent
    buf = io.StringIO()
    assert peek.peek(cfg, world, NORM, out=buf, full=True) == 0
    assert "ordinary output" in buf.getvalue()


def test_pv_06_draft_refuses_every_mode_for_private(cfg):
    _on(cfg)
    for flags in ([], ["--recover"], ["--restore"]):
        with pytest.raises(CctError) as e:
            cli.cmd_draft(cfg, [PRIV, *flags])
        assert e.value.exit_code == privacy.EXIT_PRIVATE
    with pytest.raises(CctError) as e:  # a normal agent gets past the gate (no live session here)
        cli.cmd_draft(cfg, [NORM])
    assert e.value.exit_code == errors.EXIT_FAILED and "no live session" in str(e.value)


def test_pv_06b_rollback_refuses_every_mode_for_private(cfg, tmp_path, monkeypatch, capsys):
    jf = tmp_path / "chat.jsonl"
    row = {"type": "user", "uuid": "m1", "message": {"role": "user", "content": "SECRET-PLAN"}}
    jf.write_text(json.dumps(row) + "\n", encoding="utf-8")
    monkeypatch.setattr(transcripts, "terminal_uuid", lambda c, u: (u, 0))
    found = []
    monkeypatch.setattr(transcripts, "find_transcript", lambda c, u: found.append(u) or str(jf))
    world = SimpleNamespace(mapping=lambda n: mapping_mod.load_listing(cfg, n))
    _on(cfg)
    capsys.readouterr()
    for kw in ({}, {"n": 1}, {"as_json": True}, {"n": 1, "apply": True}):
        with pytest.raises(CctError) as e:
            rollback.run(cfg, world, PRIV, **kw)
        assert e.value.exit_code == privacy.EXIT_PRIVATE and "SECRET" not in str(e.value)
    assert found == [] and capsys.readouterr().out == ""  # the transcript is not even looked up
    assert rollback.run(cfg, world, NORM) == 0  # a normal agent is still listed
    assert found == ["u-" + NORM] and "SECRET-PLAN" in capsys.readouterr().out


def test_pv_07_fleet_report_show_refuses_a_private_fleet(cfg, capsys):
    _on(cfg)
    os.makedirs(cfg.fleet_report_dir, exist_ok=True)
    for fleet in ("private-fleet", "ordinary"):
        write_json_atomic(
            fleetreport.report_path(cfg, fleet),
            {"v": 1, "fleet": fleet, "cooking": "SECRET-" + fleet},
        )
    with pytest.raises(CctError) as e:
        cli.cmd_fleet_report(cfg, ["show", "--fleet", "private-fleet", "--json"])
    assert e.value.exit_code == privacy.EXIT_PRIVATE
    assert cli.cmd_fleet_report(cfg, ["show", "--fleet", "ordinary", "--json"]) == 0
    assert "SECRET-ordinary" in capsys.readouterr().out


def test_pv_08_digest_shows_name_and_state_only(cfg, monkeypatch):
    _on(cfg)
    now = time.time()
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
    cards = {"private-fleet": "PRIVATE-COOKING", "ordinary": "ORDINARY-COOKING"}
    monkeypatch.setattr(digest, "_fleet_names", lambda cfg: list(cards))
    monkeypatch.setattr(digest, "_read_report", lambda cfg, f: {"cooking": cards[f]})
    monkeypatch.setattr(
        digest.tasks,
        "rows",
        lambda cfg: [
            {"id": 1, "fleet": f, "title": f"TASK-{f}", "status": "in_progress"} for f in cards
        ],
    )
    monkeypatch.setattr(
        digest,
        "_agent_records",
        lambda cfg: [
            {"session_name": n, "task": "TASK-OF-" + n, "updated_at": stamp, "state": "working"}
            for n in (PRIV, NORM)
        ],
    )
    monkeypatch.setattr(
        digest.items,
        "rows",
        lambda cfg: [
            {"kind": "q", "from": n, "fleet": f, "text": "ASK-" + n, "ts": stamp}
            for n, f in ((PRIV, "private-fleet"), (NORM, "ordinary"))
        ],
    )
    monkeypatch.setattr(digest, "merged_prs", lambda cfg, since: [])
    text, _counts = digest.build(cfg, now)
    for seen in ("ORDINARY-COOKING", "TASK-ordinary", "TASK-OF-" + NORM, "ASK-" + NORM):
        assert seen in text
    for hidden in ("PRIVATE-COOKING", "TASK-" + list(cards)[0], "TASK-OF-" + PRIV, "ASK-" + PRIV):
        assert hidden not in text
    assert f"{PRIV}: private (working)" in text and privacy.STUB in text


def test_pv_09_panegone_stores_nothing_for_a_private_agent(cfg):
    _on(cfg)
    tmux = FakeTmux({PRIV: "PRIVATE-SCREEN\n", NORM: "ORDINARY-SCREEN\n"})
    world = SimpleNamespace(tmux=tmux)
    panegone.sweep(cfg, world, [PRIV, NORM], now=100.0)
    assert tmux.reads == [NORM]
    seen = open(os.path.join(cfg.cct_dir, "monitor", "panes-seen.json")).read()
    assert "ORDINARY-SCREEN" in seen and "PRIVATE-SCREEN" not in seen
    assert PRIV in json.loads(seen)  # the name stays: the vanish still gets its harness row
    del tmux.panes[PRIV]
    assert panegone.sweep(cfg, world, [NORM], now=160.0) == [PRIV]
    (row,) = [json.loads(x) for x in open(os.path.join(cfg.cct_dir, "harness.jsonl"))]
    assert row["agent"] == PRIV and row["tail"] == []


def _die(cfg, tmp_path, name, ident, screen="SCREEN-TEXT one\nSCREEN-TEXT two\n", drained=b""):
    """A holder whose engine crashes with `screen` on its pane; its (harness, errors) rows."""
    facts = ptyholder.HolderFacts(str(tmp_path / "pty"), cfg.cct_dir, dict(cfg.env))
    h = ptyholder.Holder(facts, ident)
    h.session, h.pane_id, h.tmux_sock = name, "%1", "/x"
    h._tmux = lambda *a: SimpleNamespace(returncode=0, stdout=screen)
    h.buffer += drained
    panegone.started(cfg, name, time.time())  # launched again: its earlier death is over
    harness = os.path.join(cfg.cct_dir, "harness.jsonl")
    open(harness, "a").close()
    before = len(open(harness).readlines())
    h._engine_exited(1)
    rows = [json.loads(x) for x in open(harness)]
    assert len(rows) == before + 1  # this death's own row, never the one before it
    return rows[-1], errlog.read(cfg.cct_dir)[-1]


def _no_text(cfg):
    for base, _dirs, files in os.walk(cfg.cct_dir):
        for f in files:
            assert b"SCREEN-TEXT" not in open(os.path.join(base, f), "rb").read(), f


def test_pv_09b_the_holder_s_death_record_keeps_no_private_screen_text(cfg, tmp_path):
    """The holder writes the death. FIX-REVERT: drop the check in `record_exit` -> RED."""
    _on(cfg)
    row, err = _die(cfg, tmp_path, PRIV, "u-" + PRIV)
    assert row["tail"] == [] and row["tail_hidden"] == 2
    assert row["agent"] == PRIV and row["exit_code"] == 1 and row["source"] == "holder"
    assert "exit code 1" in err["detail"] and "2 screen line(s) not kept" in err["detail"]
    row, _ = _die(cfg, tmp_path, PRIV, "u-" + PRIV, screen="", drained=b"SCREEN-TEXT drained\n")
    assert row["tail_hidden"] == 1  # the holder's own buffer is screen text too
    _no_text(cfg)
    row, err = _die(cfg, tmp_path, NORM, "u-" + NORM)
    assert row["tail"][-1] == "SCREEN-TEXT two" and "tail_hidden" not in row
    assert "SCREEN-TEXT two" in err["detail"]


def test_pv_09c_a_renamed_or_unplaceable_agent_is_judged_by_its_id_or_hidden(cfg, tmp_path):
    """The holder keeps the name its face attached with; a rename moves the mapping away."""
    _on(cfg)
    assert _die(cfg, tmp_path, "old-name", "u-" + PRIV)[0]["tail_hidden"] == 2
    assert _die(cfg, tmp_path, NORM, "u-" + PRIV)[0]["tail_hidden"] == 2  # the name was reused
    assert _die(cfg, tmp_path, "old-name", "u-nobody")[0]["tail_hidden"] == 2
    panegone.record_exit(cfg, "gone", tail=["SCREEN-TEXT"])  # no id to look up either
    _no_text(cfg)
    assert _die(cfg, tmp_path, "old-name", "u-" + NORM)[0]["tail"][-1] == "SCREEN-TEXT two"


def test_pv_09d_a_failed_lookup_hides_the_text_and_still_records_the_death(
    cfg, tmp_path, monkeypatch
):
    def broken(c):
        raise OSError("settings unreadable")

    monkeypatch.setattr(privacy, "private_fleets", broken)
    row, _ = _die(cfg, tmp_path, NORM, "u-" + NORM)
    assert row["tail"] == [] and row["exit_code"] == 1
    _no_text(cfg)


def test_pv_09e_a_tail_kept_before_the_fleet_went_private_is_not_recorded(cfg):
    tmux = FakeTmux({PRIV: "SCREEN-TEXT\n"})
    world = SimpleNamespace(tmux=tmux)
    panegone.sweep(cfg, world, [PRIV], now=100.0)
    _on(cfg)
    del tmux.panes[PRIV]
    assert panegone.sweep(cfg, world, [], now=160.0) == [PRIV]
    (row,) = [json.loads(x) for x in open(os.path.join(cfg.cct_dir, "harness.jsonl"))]
    assert row["tail"] == [] and row["tail_hidden"] == 1
    _no_text(cfg)  # the sweep also rewrote its own panes-seen.json without it


def test_pv_10_a_dead_private_pane_records_no_tail(cfg, monkeypatch):
    _on(cfg)
    kept = []
    monkeypatch.setattr(panegone, "record_exit", lambda cfg, name, **kw: kept.append((name, kw)))
    monkeypatch.setattr(panegone.exitwrap, "read", lambda d, n: {})
    tmux = FakeTmux({PRIV: "PRIVATE-SCREEN", NORM: "ORDINARY-SCREEN"})
    tmux.pane_dead = lambda n: True
    tmux.display = lambda n, fmt: ""
    tmux.kill_session = lambda n: True
    world = SimpleNamespace(tmux=tmux)
    for name in (PRIV, NORM):
        assert panegone.bury(cfg, world, name)
    tails = {n: kw["tail"] for n, kw in kept}
    assert tails[PRIV] == [] and tails[NORM] == ["ORDINARY-SCREEN"]


def test_pv_11_delivery_path_still_reads_a_private_pane(cfg):
    """The draft guard and the pane classification need the pane; they store and show nothing."""
    from cct import drafts

    _on(cfg)
    pane = "some output\n❯ \n"
    assert peek.pane_state("claude", pane)  # monitor-style classification, no privacy gate
    world = SimpleNamespace(tmux=FakeTmux({PRIV: pane}))
    assert drafts.classify(world, PRIV, "claude")[0] in (drafts.EMPTY, drafts.UNDECIDABLE)
    assert world.tmux.reads  # the delivery-side read happened for the private agent


# ── P1 2026-12-21: the human gate FAILS CLOSED (end to end over the real CLI) ─────────────────
# The gate (isolation._not_human -> modelswitch._human_gate) reads the caller's /proc parent
# chain; NO environment variable reaches the verdict. These drive set-private through the
# real verb with the gate's /proc reads faked, and assert the audit row carries the measured
# evidence (verdict, server pid/socket, chain) — the row can no longer launder a refusal as a
# human write.
_REAL_NOT_HUMAN = isolation._not_human  # captured at import, before the fixture patches it


def _priv_cfg(tmp_path, **env):
    c = Config.from_env({"HOME": str(tmp_path), "CCT_DIR": str(tmp_path / "cct"), **env})
    orgs.add_fleet(c, "Org-ops", "private-fleet", create_org=True)
    write_json_atomic(
        mapping_mod.path(c, PRIV), {"name": PRIV, "fleet": "private-fleet", "uuid": "u-" + PRIV}
    )
    privacy.reset()
    return c


LAUNCHER_PID = 8001  # the fake terminal-emulator ancestor's pid


def _chain(
    monkeypatch,
    *,
    server_pid=0,
    socket="",
    table=(),
    terr="",
    caller_tty="?",
    launcher_comm="",
    parents_extra=None,
    comms=None,
    uids=None,
):
    """Fake the gate's /proc reads: the caller's parent chain, the server, its panes.

    ``caller_tty`` is the CALLER'S OWN controlling terminal in the walk map ("?" = none: the
    tightened bare rule refuses it); ``launcher_comm`` puts a login/terminal ancestor at the
    top of a server-free chain — the human-at-a-terminal shape the bare allow needs;
    ``parents_extra``/``comms``/``uids`` extend the maps for the relayed-hop shapes (uids
    default 1000: user-owned, so a root sshd parent must be named explicitly)."""
    from cct import lifecycle

    me = os.getpid()
    if server_pid:
        parents = {me: (server_pid, caller_tty), server_pid: (1, "?")}
    elif launcher_comm:
        parents = {me: (LAUNCHER_PID, caller_tty), LAUNCHER_PID: (1, "?")}
    else:
        parents = {me: (1, caller_tty)}
    parents.update(parents_extra or {})
    monkeypatch.setattr(isolation, "_not_human", _REAL_NOT_HUMAN)  # undo the fixture's seam patch
    monkeypatch.setattr(lifecycle, "_ancestor_parents", lambda pid: parents)
    comm_map = dict.fromkeys(parents, "sh")
    if server_pid:
        comm_map[server_pid] = "tmux: server"
    if launcher_comm:
        comm_map[LAUNCHER_PID] = launcher_comm
    comm_map.update(comms or {})
    monkeypatch.setattr(lifecycle, "_proc_comm", lambda pid: comm_map.get(pid, "sh"))
    monkeypatch.setattr(lifecycle, "_proc_uid", lambda pid: (uids or {}).get(pid, 1000))
    monkeypatch.setattr(lifecycle, "tmux_server_socket", lambda pid: socket)
    by_pid = dict(table)
    monkeypatch.setattr(lifecycle, "pane_table_on", lambda cfg, sock: ({}, by_pid, terr))


def _audit_rows(cfg):
    return [json.loads(x) for x in open(os.path.join(cfg.cct_dir, "isolation-audit.jsonl"))]


def test_pv_12_an_agent_pane_cannot_launder_itself_as_the_human(tmp_path, monkeypatch):
    """The caller's chain holds a tmux server: refused whatever the env says, and the audit
    row records the measured evidence (agent-pane, server pid, socket), never `by: human`."""
    _chain(monkeypatch, server_pid=4242, socket="/tmp/tmux-1000/prod")
    cfg = _priv_cfg(
        tmp_path, CCT_TMUX_SOCKET="does-not-exist", TMUX="/forged,1,0,1", TMUX_PANE="%9"
    )
    with pytest.raises(CctError) as e:
        dbcli.cmd_org(cfg, ["set-private", "Org-ops", "--fleet", "private-fleet", "on"])
    assert e.value.exit_code == errors.EXIT_BLOCKED and not privacy.is_private(cfg, PRIV)
    (row,) = _audit_rows(cfg)
    assert (row["verb"], row["by"], row["verdict"], row["proof"]) == (
        "set-private",
        "agent",
        "refused",
        "legacy",
    )
    assert (row["evidence"]["verdict"], row["evidence"]["server_pid"]) == ("agent-pane", 4242)
    assert row["evidence"]["socket"] == "/tmp/tmux-1000/prod"


def test_pv_13_a_server_free_chain_is_allowed_and_the_row_records_the_evidence(
    tmp_path, monkeypatch
):
    """The bare-human shape (a terminal, plus the login that allocated it): the row says
    unverified/ok (no strict proof) and the chain that carried the verdict — and
    the env overrides change nothing about it."""
    _chain(monkeypatch, caller_tty="pts/9", launcher_comm="gnome-terminal-server")
    cfg = _priv_cfg(tmp_path, CCT_TMUX_SOCKET="does-not-exist")  # and still: the knob is dead
    assert dbcli.cmd_org(cfg, ["set-private", "Org-ops", "--fleet", "private-fleet", "on"]) == 0
    assert privacy.is_private(cfg, PRIV)
    (row,) = _audit_rows(cfg)
    assert (row["verb"], row["by"], row["verdict"], row["proof"]) == (
        "set-private",
        "unverified",
        "ok",
        "legacy-unverified",
    )
    assert row["evidence"]["verdict"] == "bare" and any(
        c["pid"] == os.getpid() for c in row["evidence"]["chain"]
    )


def test_pv_14_a_server_that_does_not_answer_refuses_and_audits_it(tmp_path, monkeypatch):
    """The server in the chain is dead or wedged: NOT proven human — the write is refused,
    the row records the refusal with the socket error as evidence."""
    _chain(monkeypatch, server_pid=4242, socket="/tmp/tmux-1000/prod", terr="no server running")
    cfg = _priv_cfg(tmp_path)
    with pytest.raises(CctError) as e:
        dbcli.cmd_org(cfg, ["set-private", "Org-ops", "--fleet", "private-fleet", "on"])
    assert e.value.exit_code == errors.EXIT_BLOCKED and not privacy.is_private(cfg, PRIV)
    assert "sudo -k cct-human-proof" in str(e.value)  # the refusal says how a human proves it
    (row,) = _audit_rows(cfg)
    assert (row["by"], row["verdict"], row["proof"]) == ("agent", "refused", "legacy")
    assert row["evidence"]["socket_err"] == "no server running"


def test_pv_15_set_private_gets_no_dash_exception(tmp_path, monkeypatch):
    """The narrow dash exception is answer/model ONLY (cct-master decision): set-private has
    no flag, no token path — the dash's own shape is refused, and an attempted `--dash-proof`
    on the verb is a usage error, never a pass."""
    import sys as _sys

    from cct import dashproof

    _chain(monkeypatch)  # the dash's subprocess shape: no ctty, no login/terminal ancestor
    cfg = _priv_cfg(tmp_path)
    # the token the dash itself could have minted changes NOTHING for this verb
    token = dashproof.mint(cfg)
    assert token
    monkeypatch.setattr(_sys, "stdin", io.StringIO(token + "\n"))
    with pytest.raises(CctError) as e:
        dbcli.cmd_org(
            cfg, ["set-private", "Org-ops", "--fleet", "private-fleet", "on", "--dash-proof"]
        )
    # no token path exists for this verb: the flag is inert and the refusal stands
    assert e.value.exit_code == errors.EXIT_BLOCKED and "no controlling terminal" in str(e.value)
    # and the verb without any flag: the dash's shape is refused (the tightened bare rule)
    with pytest.raises(CctError) as e:
        dbcli.cmd_org(cfg, ["set-private", "Org-ops", "--fleet", "private-fleet", "on"])
    assert e.value.exit_code == errors.EXIT_BLOCKED
    assert not privacy.is_private(cfg, PRIV)


def test_pv_16_the_relay_marker_does_not_open_set_private(tmp_path, monkeypatch):
    """CCT_ROUTED selects the relay rule (an sshd ancestor under the root-owned sshd, no
    terminal needed). cct relays no `cct org` verb and any caller can set the marker, so it does
    not count on the private-fleet wall: a forged and a real relay shape both meet the terminal
    rule. `cct model` / `cct answer`, which cct does relay, keep the relay rule."""
    from cct import provenance

    cfg = _priv_cfg(tmp_path, CCT_ROUTED="1")
    set_private = ["set-private", "Org-ops", "--fleet", "private-fleet", "on"]
    # FORGED: caller <- "sshd"(4242, user-owned, named by the agent)
    forged = {"parents_extra": {4242: (1, "?")}, "comms": {4242: "sshd"}}
    # the REAL relay shape: caller <- sshd(4242, user) <- sshd(4243, ROOT) <- init
    real = {
        "parents_extra": {4242: (4243, "?"), 4243: (1, "?")},
        "comms": {4242: "sshd", 4243: "sshd"},
        "uids": {4243: 0},
    }
    for shape, relay_verdict in ((forged, "routed-sshd-unproven"), (real, "bare")):
        _chain(monkeypatch, **shape)
        monkeypatch.setattr(provenance, "_ancestor_sshd", lambda parents, pid: 4242)
        with pytest.raises(CctError) as e:
            dbcli.cmd_org(cfg, set_private)
        assert e.value.exit_code == errors.EXIT_BLOCKED and not privacy.is_private(cfg, PRIV)
        assert "sudo -k cct-human-proof" in str(e.value)  # the refusal says how a human proves it
        row = _audit_rows(cfg)[-1]
        assert (row["verb"], row["by"], row["verdict"], row["proof"]) == (
            "set-private",
            "agent",
            "refused",
            "legacy",
        )
        assert row["evidence"]["verdict"] == "no-ctty"
        typed = isolation.not_human_typed(cfg)  # what model / answer ask
        assert typed.evidence["verdict"] == relay_verdict
        assert bool(typed) is (shape is forged)
    assert len(_audit_rows(cfg)) == 2


# ── cct prompts and the corpus ─────────────────────────────────────────────────────────────────
CHOICE = " Which SECRET-{0}?\n ❯ 1. SECRET-{0}-one\n   2. SECRET-{0}-two\n"
SHAPE = "loading SECRET-{0}...\nresolving workspace\n"


class PromptTmux(FakeTmux):
    """Every pane was last drawn a minute ago and is alive."""

    def window_activity(self, name):
        return int(time.time()) - 60

    def pane_dead(self, name):
        return False


def _waiting(cfg, screen):
    world = SimpleNamespace(
        tmux=PromptTmux({n: screen.format(n) for n in (PRIV, NORM)}),
        live_names=lambda: [PRIV, NORM],
        mapping=lambda n: mapping_mod.load_listing(cfg, n),
    )
    write_json_atomic(  # sends wait behind the open form: said for an ordinary agent only
        promptcli.boxstuck._held_path(cfg, PRIV), {"first": 5, "count": 2, "by": "form-open:x"}
    )
    return world


def _all_files(cfg):
    out = {}
    for folder, _, names in os.walk(cfg.cct_dir):
        for n in names:
            path = os.path.join(folder, n)
            with open(path, encoding="utf-8", errors="replace") as fh:
                out[os.path.relpath(path, cfg.cct_dir)] = fh.read()
    return out


@pytest.mark.parametrize(("screen", "kind"), [(CHOICE, "choice"), (SHAPE, "unknown")])
def test_pv_40_prompts_gives_name_host_engine_kind_and_age_only(
    cfg, monkeypatch, capsys, screen, kind
):
    monkeypatch.setattr(promptcli, "_idle_map", lambda w, names: dict.fromkeys(names, True))
    _on(cfg)
    world = _waiting(cfg, screen)
    capsys.readouterr()
    assert promptcli.run_prompts(cfg, world, ["--json", "--local"]) == 0
    js = capsys.readouterr()
    assert promptcli.run_prompts(cfg, world, ["--local"]) == 0
    text = capsys.readouterr()
    row, norm = (next(r for r in json.loads(js.out) if r["name"] == n) for n in (PRIV, NORM))
    assert row["kind"] == norm["kind"] == kind and row["age_s"] >= 60
    assert (row["host"], row["engine"]) == (cfg.host_label, "claude")
    # everything else is the stub or empty: no options, no hash of the screen, no held sends
    said = {k: v for k, v in row.items() if v and k not in ("since", "age_s")}
    assert said == {
        "name": PRIV, "host": cfg.host_label, "engine": "claude", "kind": kind,
        "tail": privacy.STUB,
    }  # fmt: skip
    assert set(norm) == set(row)  # an older reader still finds every key
    # the ordinary agent is listed and catalogued as before
    assert f"SECRET-{NORM}" in js.out and f"SECRET-{NORM}" in text.out
    assert PRIV in text.out and privacy.STUB in text.out and text.out.count("    hash ") == 1
    files = _all_files(cfg)
    assert [p for p, t in files.items() if f"SECRET-{NORM}" in t and p.startswith("corpus")]
    for where in (js.out, js.err, text.out, text.err, *files.values()):
        assert f"SECRET-{PRIV}" not in where
    assert not [p for p, t in files.items() if p.startswith("corpus") and PRIV in t]


@pytest.mark.parametrize("gone", ["rename", "archive"])
def test_pv_43_an_agent_renamed_or_archived_during_the_scan_stays_private(
    cfg, monkeypatch, capsys, gone
):
    _on(cfg)
    world = _waiting(cfg, SHAPE)

    def probe(w, names):
        for n in (PRIV, NORM):
            if gone == "rename":
                mapping_mod.rename_mapping(cfg, n, n + "-new")
            else:
                mapping_mod.archive_mapping(cfg, n, check=lambda m: None)
            assert mapping_mod.load_listing(cfg, n) is None
        return dict.fromkeys(names, True)

    monkeypatch.setattr(promptcli, "_idle_map", probe)
    capsys.readouterr()
    assert promptcli.run_prompts(cfg, world, ["--json", "--local"]) == 0
    got = capsys.readouterr()
    rows = {r["name"]: r for r in json.loads(got.out)}
    assert rows[PRIV]["tail"] == privacy.STUB and f"SECRET-{NORM}" in rows[NORM]["tail"]
    for where in (got.out, got.err, *_all_files(cfg).values()):
        assert f"SECRET-{PRIV}" not in where
    assert not [p for p in _all_files(cfg) if p.startswith("corpus")]  # no mapping: not kept


def test_pv_44_the_corpus_takes_no_screen_of_a_name_without_a_mapping(cfg):
    shadow._corpus(cfg, "claude", "some screen\n", {"engine": "claude"}, name="no-such-agent")
    assert not [p for p in _all_files(cfg) if p.startswith("corpus")]


def test_pv_45_an_agent_moved_into_a_private_fleet_during_the_scan_is_blanked(cfg, monkeypatch):
    _on(cfg)
    world = _waiting(cfg, SHAPE)

    def probe(w, names):
        row = {"name": NORM, "fleet": "private-fleet", "uuid": "u-" + NORM}
        write_json_atomic(mapping_mod.path(cfg, NORM), row)
        return dict.fromkeys(names, True)

    monkeypatch.setattr(promptcli, "_idle_map", probe)
    assert [r["tail"] for r in promptcli.scan(cfg, world)] == [privacy.STUB] * 2
    assert not [p for p in _all_files(cfg) if p.startswith("corpus")]


def test_pv_41_a_fleet_that_is_not_private_keeps_its_prompt(cfg):
    rows = promptcli.scan(cfg, _waiting(cfg, CHOICE))
    row = next(r for r in rows if r["name"] == PRIV)
    assert row["screen_hash"] and len(row["options"]) == 2 and row["held_sends"] == 2


def test_pv_42_the_one_corpus_writer_skips_a_private_agent(cfg):
    _on(cfg)
    for name in (PRIV, NORM):
        shadow._corpus(cfg, "claude", CHOICE.format(name), {"engine": "claude"}, name=name)
    kept = "".join(t for p, t in _all_files(cfg).items() if p.startswith("corpus"))
    assert f"SECRET-{NORM}" in kept and PRIV not in kept


@pytest.mark.parametrize("raw", [b"{", None])
def test_pv_46_a_row_written_while_the_old_names_are_unreadable_stays_hidden(cfg, monkeypatch, raw):
    """The file is broken, or demanded and missing: the row is marked, and stays so."""
    from cct import legacy, secretprov

    _on(cfg)
    prior = {"private_fleet": "private-fleet", "private_ids": "id-0"}
    with monkeypatch.context() as m:
        m.setattr(legacy, "_read", lambda: raw)
        m.setattr(secretprov, "own_env", lambda: {"CCT_LEGACY_NAMES": "required"})
        legacy._load.cache_clear()
        row = privacy.stamp(cfg, PRIV, NORM)
        updated = privacy.stamp(cfg, PRIV, prior=prior)
    legacy._load.cache_clear()
    assert row["private_fleet"] == privacy.UNPLACED
    assert updated == {"private_fleet": "?,private-fleet", "private_ids": "id-0"}
    # repaired, and a public agent holds the name now
    write_json_atomic(mapping_mod.path(cfg, PRIV), {"name": PRIV, "fleet": "ordinary"})
    privacy.reset()
    assert not privacy.row_hidden(cfg, {}, (PRIV, NORM), caller="")
    assert privacy.row_hidden(cfg, row, (PRIV, NORM), caller="")
    # an installation without a private fleet marks nothing
    _on(cfg, "off")
    assert privacy.stamp(cfg, PRIV, NORM) == {}


def test_pv_03b_set_private_refuses_an_unknown_org(cfg):
    with pytest.raises(CctError, match="set-private: no such org 'nope'"):
        dbcli.cmd_org(cfg, ["set-private", "nope", "--fleet", "private-fleet", "on"])
