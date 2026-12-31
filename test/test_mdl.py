"""MDL: `cct model <name|host:name> <model-id>` types ONLY `/model <id>`, unstamped.

The id comes from a fixed allowlist, the origin must be the human, the target a live claude session,
and a remote target is relayed over ONE guarded ssh hop."""

import dataclasses
import errno
import json
import os
import pathlib
import types

import pytest
from conftest import OLD_LABEL
from test_snd import bus_sends, spawn_ready, wait_for

from cct import mapping, modelswitch, prompts
from cct.errors import EXIT_BLOCKED, EXIT_FAILED, EXIT_OK, EXIT_UNCONFIRMED, EXIT_USAGE, CctError

# captured BEFORE the autouse `_human` fixture patches the seam: the dash tests need the real gate
_REAL_NOT_HUMAN = modelswitch._not_human

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def _labelled(own, old_names):
    """The account's own config names the human as our machines do."""
    own(CCT_HUMAN=OLD_LABEL)


HUMAN = {"CCT_SEND_ORIGIN": "oldhuman"}
OPUS, HAIKU = "claude-opus-5-5", "claude-haiku-5-5"


def dialog(label):
    """The dialog as claude 2.1 draws it."""
    return (
        "❯ /model x\n────────────────\n  Switch model?\n\n  Your next response will be slower and"
        f" use more tokens\n\n  ❯ 1. Yes, switch to {label}\n    2. No, go back\n\n"
        "  Enter to confirm · Esc to cancel\n"
    )


def applied(model):
    return f"❯ /model {model}\n  ⎿  Set model to {modelswitch.LABELS[model]}\n\n❯ \n"


def run_here(iso, *args, env=None, check=None):
    """`cct <args>` IN-PROCESS (cli.main, the bin/cct dispatch), env-swapped to the iso's.

    The tightened bare rule (a controlling terminal plus a login/terminal ancestor) cannot be
    held honestly by this harness — every child it spawns carries the fleet server or the shed
    shape, and both are REFUSED, correctly — so the switch-SEMANTICS tests run the real
    dispatch in-process, where the autouse `_human` seam patch allows the gate. cmd_model
    forks its own tmux/ssh children, so the typing, the dialogs and the recorded ssh argv are
    still the real thing; only the caller's own /proc shape is the seam's, never a claim the
    gate could be tricked with in production (no env knob reaches it — test_mdl_23)."""
    import contextlib
    import io

    from cct.cli import main as cli_main

    e = dict(iso.env)
    e.update(env or {})
    old_env = dict(os.environ)
    os.environ.clear()
    os.environ.update(e)
    out, err = io.StringIO(), io.StringIO()
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli_main(list(args))
    finally:
        os.environ.clear()
        os.environ.update(old_env)
    r = types.SimpleNamespace(returncode=rc, stdout=out.getvalue(), stderr=err.getvalue())
    if check is not None:
        assert r.returncode == check, (
            f"cct {' '.join(args)} -> rc={r.returncode}\nstdout: {r.stdout}\nstderr: {r.stderr}"
        )
    return r


def model(iso, *args, env=None, **kw):
    return run_here(
        iso, "model", *args, env={**HUMAN, **(env or {}), "CCT_MODEL_SETTLE_S": "1"}, **kw
    )


def typed(iso, uuid):
    return [r["text"] for r in iso.dummy_received(uuid) if r["text"].startswith("/model ")]


def test_mdl_01_types_exactly_the_slash_command_unstamped(iso):
    name, uuid = spawn_ready(iso, "plain")
    r = model(iso, name, OPUS, check=0)
    assert r.returncode == EXIT_OK, r.stderr
    wait_for(lambda: typed(iso, uuid) == ["/model claude-opus-5-5"], desc="/model typed")
    assert all("[from" not in t for t in typed(iso, uuid))  # NOT stamped: it must run as a command
    assert "Set model to Opus 5.5" in iso.pane_text(name)
    assert iso.tmux("show-options", "-v", "-t", name, "@model").stdout.strip() == "opus-5.5"
    row = [b for b in bus_sends(iso) if b["text"] == "/model claude-opus-5-5"][-1]
    assert (row["from"], row["to"]) == ("oldhuman", name)  # the bus row is attributed to the human


def test_mdl_02_the_cached_conversation_dialog_is_confirmed(iso):
    name, uuid = spawn_ready(iso, "dialog", DUMMY_MODEL_DIALOG="1")
    r = model(iso, name, HAIKU, check=0)
    assert r.returncode == EXIT_OK, r.stderr
    wait_for(lambda: "Set model to Haiku 5.5" in iso.pane_text(name), desc="confirmed")


def test_mdl_03_a_dialog_for_another_model_is_cancelled_not_confirmed(iso):
    name, uuid = spawn_ready(
        iso, "other", DUMMY_MODEL_DIALOG="1", DUMMY_MODEL_DIALOG_LABEL="Opus 5.5"
    )
    r = model(iso, name, HAIKU, check=None)
    assert r.returncode == EXIT_FAILED
    assert "different model" in r.stderr
    assert "Switch model?" in iso.pane_text(name)  # left for the human: never answered Yes
    assert "Set model to" not in iso.pane_text(name)


@pytest.mark.parametrize(
    "bad", ["claude-opus-5-5 && rm -rf x", "opus", "claude-opus-9-9", "--help"]
)
def test_mdl_04_an_id_outside_the_allowlist_types_nothing(iso, bad):
    name, uuid = spawn_ready(iso, "allow")
    r = model(iso, name, bad, check=None)
    assert r.returncode == EXIT_USAGE, r.stderr
    assert "is not one of" in r.stderr or "unknown flag" in r.stderr
    assert typed(iso, uuid) == []


@pytest.mark.parametrize("claim", [["--from", "oldhuman"], ["--from", "oldhuman@host-a"], []])
def test_mdl_05_an_agent_cannot_claim_to_be_the_human(iso, claim):
    name, uuid = spawn_ready(iso, "human")
    agent, _ = spawn_ready(iso, "agent")
    # from INSIDE an agent pane, with the human's name in --from and in CCT_SEND_ORIGIN
    r = iso.run_under_server("model", *claim, name, OPUS, env=HUMAN, check=EXIT_BLOCKED)
    assert r.returncode == EXIT_BLOCKED and "refused" in r.stdout
    assert typed(iso, uuid) == []
    # an agent runtime marker in an otherwise bare environment is refused too
    r = iso.run("model", *claim, name, OPUS, env={**HUMAN, "CLAUDECODE": "1"}, check=None)
    assert r.returncode == EXIT_BLOCKED and "agent runtime" in r.stderr
    assert typed(iso, uuid) == []
    # the shed shape (setsid -f) is honestly REFUSED by the tightened bare rule: the harness
    # cannot hold a controlling terminal plus a login/terminal ancestor, and neither can a
    # same-uid helper that sheds its ancestry
    r = iso.run_orphan(
        "model",
        "--from",
        "some-agent",
        name,
        OPUS,
        env={"CCT_MODEL_SETTLE_S": "1"},
        check=EXIT_BLOCKED,
    )
    assert r.returncode == EXIT_BLOCKED and "no controlling terminal" in r.stderr
    assert typed(iso, uuid) == []
    # the same shed shape without the helper's own rc assert (its check=None arm)
    r = iso.run_orphan("model", name, OPUS, env={"CCT_MODEL_SETTLE_S": "1"}, check=None)
    assert r.returncode == EXIT_BLOCKED
    # an ALLOWED caller passes whatever label it wrote (here: another agent's name is relabelled)
    r = run_here(
        iso,
        "model",
        "--from",
        "some-agent",
        name,
        OPUS,
        env={"CCT_MODEL_SETTLE_S": "1"},
        check=EXIT_OK,
    )
    wait_for(lambda: typed(iso, uuid) == ["/model claude-opus-5-5"], desc="typed")
    assert [b["from"] for b in bus_sends(iso) if b["text"].startswith("/model")] == ["oldhuman"]


def test_mdl_05b_a_relayed_switch_must_have_an_sshd_ancestor(monkeypatch):
    """Faked sshd ancestry (the real tree of a test run over ssh HAS an sshd ancestor).

    The chain is the bare-human one (no tmux server in it); only the sshd arm is faked,
    exactly as before the gate's rework. THE ROOT-PARENT RULE (Sonnet review, 2026-12-21):
    the sshd ancestor only counts when its OWN parent is the root-owned sshd (uid 0) — comm
    and exe basename are both chosen by whoever exec'd the binary, so the Sonnet repro (a
    same-uid agent exec'ing a copy it named sshd itself, parented to its own shell) must be
    refused, as must a whole user-owned "sshd" chain and an unreadable uid.
    """
    from cct import provenance

    cfg = types.SimpleNamespace(env={"CCT_ROUTED": "1"})
    # no sshd ancestor at all
    _chain(monkeypatch)
    monkeypatch.setattr(provenance, "_ancestor_sshd", lambda parents, pid: 0)
    assert "over ssh" in modelswitch._not_human(cfg, None)
    # the REAL relay shape: caller <- sshd(4242, the user-side child) <- sshd(4243, ROOT)
    _chain(
        monkeypatch,
        parents_extra={4242: (4243, "?"), 4243: (1, "?")},
        comms={4242: "sshd", 4243: "sshd"},
        uids={4243: 0},
    )
    monkeypatch.setattr(provenance, "_ancestor_sshd", lambda parents, pid: 4242)
    assert modelswitch._not_human(cfg, None) == ""  # routed: exempt from the ctty rule
    _w, proof, ev = modelswitch._human_gate(cfg, None)
    assert proof == modelswitch.PROOF_LEGACY_BARE
    assert (ev["verdict"], ev["routed"]) == ("bare", True)
    assert (ev["sshd"], ev["sshd_parent"]) == (4242, 4243)  # the row records the evidence
    # FORGED, shape 1 (the Sonnet repro): an sshd the agent named and exec'd itself —
    # parented to its own shell, no root sshd anywhere above it
    _chain(monkeypatch, parents_extra={4242: (1, "?")}, comms={4242: "sshd"})
    assert "over ssh" in modelswitch._not_human(cfg, None)
    _w, proof, ev = modelswitch._human_gate(cfg, None)
    assert proof == modelswitch.PROOF_LEGACY
    assert (ev["verdict"], ev["sshd"], ev["sshd_parent"]) == ("routed-sshd-unproven", 4242, 1)
    # FORGED, shape 2: an sshd parented to a USER-OWNED "sshd" (the whole chain uid 1000)
    _chain(
        monkeypatch,
        parents_extra={4242: (4243, "?"), 4243: (1, "?")},
        comms={4242: "sshd", 4243: "sshd"},
    )
    assert "over ssh" in modelswitch._not_human(cfg, None)
    # the root sshd's uid unreadable: undecidable is never proven human
    _chain(
        monkeypatch,
        parents_extra={4242: (4243, "?"), 4243: (1, "?")},
        comms={4242: "sshd", 4243: "sshd"},
        uids={4243: -1},
    )
    assert "over ssh" in modelswitch._not_human(cfg, None)
    # not relayed: the LOCAL tightened rule (a terminal plus a login above it)
    _chain(monkeypatch, caller_tty="pts/9", launcher_comm="gnome-terminal-server")
    assert modelswitch._not_human(types.SimpleNamespace(env={}), None) == ""


def test_mdl_06_a_dormant_session_is_not_woken(iso):
    from test_inb import _dormant

    name = _dormant(iso, "dorm")
    r = model(iso, name, OPUS, check=None)
    assert r.returncode == EXIT_FAILED and "not running" in r.stderr
    assert not iso.tmux_has(name) if hasattr(iso, "tmux_has") else True


def test_mdl_07_usage_errors(iso):
    for argv in ((), ("only-one",), ("a", "b", "c")):
        assert model(iso, *argv, check=None).returncode == EXIT_USAGE
    assert model(iso, "--from", check=None).returncode == EXIT_USAGE
    assert model(iso, "--bogus", "x", OPUS, check=None).returncode == EXIT_USAGE
    assert model(iso, "--", "-dash", OPUS, check=None).returncode != EXIT_OK  # a flag-shaped target
    assert (
        model(iso, "--from", "oldhuman", "--", "a", OPUS, check=None).returncode != EXIT_OK
    )  # parsed ok, no such session


def test_mdl_08_version_advertises_the_feature(iso):
    r = iso.run("--version", "--json", check=0)
    assert "model-switch" in json.loads(r.stdout)["features"]


# ── remote: one guarded ssh hop ──────────────────────────────────────────────
def rec(iso, **kw):
    return {"CCT_SSH": iso.ssh_recorder(**kw), **HUMAN}


def test_mdl_09_remote_is_one_guarded_hop_with_the_human_origin(iso):
    r = run_here(
        iso, "model", "somehost:agent", OPUS, env={**rec(iso), "CCT_SEND_DEVICE": "iphone"}, check=0
    )
    assert r.returncode == EXIT_OK
    (argv,) = iso.ssh_argv_lines()
    line = argv[-1]
    assert "grep -q '\"model-switch\"'" in line  # the far side checks it can switch a model first
    assert "cct model --from oldhuman@" in line and f"-- agent {OPUS}" in line
    assert "CCT_ROUTED=1" in line and "CCT_SEND_DEVICE=iphone" in line
    assert (
        "exit 1" in line
    )  # an old peer answers 1, never runs `cct model` (it would be a NAME to spawn)


def test_mdl_10_remote_refused_old_peer_and_unreachable(iso):
    env = rec(iso, exit_code=1, stdout="")
    r = run_here(iso, "model", "somehost:agent", OPUS, env=env, check=None)
    assert r.returncode == 1  # what the far side said is passed through
    env = rec(iso, exit_code=255)
    r = run_here(iso, "model", "somehost:agent", OPUS, env=env, check=None)
    assert (
        r.returncode == EXIT_FAILED
        and "unreachable" in r.stderr
        and "nothing was typed" in r.stderr
    )
    r = run_here(iso, "model", "somehost:-bad", OPUS, env=rec(iso), check=None)
    assert r.returncode != EXIT_OK  # a leading-dash remote name is refused before ssh


def test_mdl_11_remote_by_an_agent_is_refused_before_ssh(iso):
    agent, _ = spawn_ready(iso, "ragent")
    env = {"CCT_SSH": iso.ssh_recorder(), **HUMAN}
    r = iso.run_under_server("model", "somehost:agent", OPUS, env=env, check=None)
    assert r.returncode == EXIT_BLOCKED
    assert iso.ssh_argv_lines() == []


# ── edge branches with a fake world (no tmux) ────────────────────────────────
class FakeTmux:
    def __init__(self, panes):
        self.panes, self.keys, self.opts = list(panes), [], []

    def set_option(self, name, opt, value):
        self.opts.append((name, opt, value))

    def capture_pane(self, name):
        return self.panes.pop(0) if len(self.panes) > 1 else self.panes[0]

    def send_enter(self, name):
        self.keys.append("Enter")

    def send_key(self, name, key):
        self.keys.append(key)


def fake_world(engine="claude", live=True, panes=("",)):
    return types.SimpleNamespace(
        has_live=lambda n: live,
        mapping=lambda n: {"engine": engine} if engine else None,
        tmux=FakeTmux(panes),
    )


@pytest.fixture(autouse=True)
def _no_real_mapping_for_fakes(monkeypatch, request):
    """A fake world's agent has no mapping: its record is not written (see RECORDED)."""
    RECORDED.clear()
    if "iso" in request.fixturenames:
        real = mapping.set_fields

        def record(cfg, name, **kw):
            if name in ("x", "y"):
                RECORDED.append((name, kw))
                return {}
            return real(cfg, name, **kw)

        monkeypatch.setattr(mapping, "set_fields", record)


RECORDED: list[tuple[str, dict]] = []


@pytest.fixture(autouse=True)
def _human(monkeypatch, request):
    """The fake-world tests skip the tmux identity probe: the sender is simply the human."""
    if "05b" not in request.node.name:
        monkeypatch.setattr(modelswitch, "_not_human", lambda cfg, world: "")


def test_mdl_12_a_non_claude_session_is_refused(iso):
    cfg = iso.cfg
    with pytest.raises(CctError) as e:
        modelswitch.run(cfg, fake_world(engine="codex"), ["--from", "oldhuman", "x", OPUS])
    assert e.value.exit_code == EXIT_USAGE and "codex" in str(e.value)


def test_mdl_13_a_failed_type_is_not_confirmed(iso, monkeypatch):
    monkeypatch.setattr(modelswitch.messaging, "send", lambda *a, **k: EXIT_FAILED)
    world = fake_world(panes=(dialog("Opus 5.5"),))
    assert modelswitch.run(iso.cfg, world, ["--from", "oldhuman", "x", OPUS]) == EXIT_FAILED
    assert world.tmux.keys == []  # nothing typed -> no key pressed


def test_mdl_14_settle_confirms_waits_then_gives_up_unconfirmed(iso, monkeypatch):
    monkeypatch.setattr(modelswitch, "SETTLE_S", 0.5)
    monkeypatch.setattr(modelswitch.messaging, "send", lambda *a, **k: EXIT_UNCONFIRMED)
    late = fake_world(panes=("", dialog("Haiku 5.5"), "❯ "))
    assert modelswitch.run(iso.cfg, late, ["--from", "oldhuman", "x", HAIKU]) == EXIT_OK
    assert late.tmux.keys == ["Enter"]
    assert late.tmux.opts == [("x", "@model", "haiku-5.5")]  # the footer follows the switch
    none = fake_world(panes=("a calm pane",))
    assert modelswitch.run(iso.cfg, none, ["x", HAIKU]) == EXIT_UNCONFIRMED
    assert none.tmux.keys == [] and none.tmux.opts == []  # nothing shows it: the footer stays
    wrong = fake_world(panes=(dialog("Sonnet 5.5"),))
    with pytest.raises(CctError, match="different model than Haiku"):
        modelswitch.run(iso.cfg, wrong, ["--from", "oldhuman", "x", HAIKU])
    assert wrong.tmux.keys == ["Escape"]


def test_mdl_15_a_bad_settle_override_falls_back(iso):
    cfg = types.SimpleNamespace(env={"CCT_MODEL_SETTLE_S": "soon"})
    assert modelswitch._settle_s(cfg) == modelswitch.SETTLE_S
    assert modelswitch._settle_s(types.SimpleNamespace(env={"CCT_MODEL_SETTLE_S": "2"})) == 2.0


def test_mdl_15_the_slash_command_send_uses_one_short_verify_window(iso, monkeypatch):
    # a slash command starts no turn, so send can only time out: it must not sit 3 x 8 s
    monkeypatch.setattr(modelswitch, "SETTLE_S", 0.2)
    seen = []
    monkeypatch.setattr(
        modelswitch.messaging, "send", lambda cfg, *a, **k: seen.append(cfg) or EXIT_UNCONFIRMED
    )
    for budget in (8.0, 0.5):  # the default is capped; an operator's smaller value wins
        cfg = dataclasses.replace(iso.cfg, send_verify_timeout=budget, send_max_attempts=3)
        world = fake_world(panes=(applied(OPUS),))
        assert modelswitch.run(cfg, world, ["--from", "oldhuman", "x", OPUS]) == EXIT_OK
    assert [(c.send_verify_timeout, c.send_max_attempts) for c in seen] == [(2.0, 1), (0.5, 1)]


# ── a bare name that is live on a peer: resolved like `cct send` does (central DB) ───────────
class _NoWorld:
    def __init__(self, cfg=None):
        pass

    def has_live(self, name):
        return False

    def mapping(self, name):
        return None


def _peer_cfg(tmp_path):
    from cct.config import Config

    return Config.from_env(
        {"HOME": str(tmp_path), "CCT_TEST_MODE": "1", "CCT_SEND_ORIGIN": "oldhuman"}
    )


def test_mdl_12_a_bare_name_live_on_a_peer_goes_there_through_the_shared_resolver(
    tmp_path, monkeypatch
):
    from cct import cli, cluster, mapping, remote, where

    cfg = _peer_cfg(tmp_path)
    hops = []
    monkeypatch.setattr(modelswitch, "_not_human", lambda cfg, world: "")
    monkeypatch.setattr(cli, "World", _NoWorld)
    monkeypatch.setattr(where, "reroute", lambda cfg, world, name: None)
    monkeypatch.setattr(mapping, "refuse_archived", lambda cfg, name: None)
    monkeypatch.setattr(cluster, "route", lambda cfg, name: "host-b")
    monkeypatch.setattr(
        remote, "parse_addr", lambda cfg, t: tuple(t.split(":", 1)) if ":" in t else None
    )
    monkeypatch.setattr(remote, "model_switch", lambda *a: hops.append(a[1:4]) or 0)
    assert cli.cmd_model(cfg, ["agent-x", OPUS]) == 0
    assert hops == [("host-b", "agent-x", OPUS)]  # one hop, the model id unchanged
    # no host has it: the old answer, nothing typed and no hop
    monkeypatch.setattr(cluster, "route", lambda cfg, name: None)
    with pytest.raises(CctError, match="not running"):
        cli.cmd_model(cfg, ["agent-x", OPUS])
    assert len(hops) == 1


def test_mdl_13_routing_never_widens_who_may_switch(tmp_path, monkeypatch):
    from cct import cli, cluster

    cfg = _peer_cfg(tmp_path)
    monkeypatch.setattr(modelswitch, "_not_human", lambda cfg, world: "an agent may not")
    monkeypatch.setattr(cli, "World", _NoWorld)
    monkeypatch.setattr(
        cluster, "route", lambda cfg, name: pytest.fail("asked the DB before the human check")
    )
    with pytest.raises(CctError, match="refused"):
        cli.cmd_model(cfg, ["agent-x", OPUS])


# ── the audit log: one journal row per switch a human did, read back by `cct model --log` ────
def _switch(iso, world, *argv):
    return modelswitch.run(iso.cfg, world, ["--from", "oldhuman", *argv])


def test_mdl_16_every_switch_leaves_an_audit_row_with_who_from_to_why(iso, monkeypatch):
    monkeypatch.setattr(modelswitch.messaging, "send", lambda *a, **k: EXIT_UNCONFIRMED)
    monkeypatch.setattr(modelswitch, "SETTLE_S", 0.1)
    launched = fake_world(panes=(applied(OPUS),))
    launched.mapping = lambda n: {"engine": "claude", "model": "claude-fable-5-2"}
    assert _switch(iso, launched, "--why", "  queue   empty ", "x", OPUS) == EXIT_OK
    assert _switch(iso, fake_world(panes=(applied(HAIKU),)), "x", HAIKU) == EXIT_OK
    assert (
        _switch(iso, fake_world(panes=(applied(HAIKU),)), "y", HAIKU) == EXIT_OK
    )  # no launch model
    one, two, other = modelswitch.rows(iso.cfg)
    assert (one["who"], one["agent"], one["frm"], one["to"], one["why"]) == (
        "oldhuman", "x", "claude-fable-5-2", OPUS, "queue empty",
    )  # fmt: skip
    assert (two["frm"], two["to"], two["why"]) == (OPUS, HAIKU, "")  # from = the last switch
    assert (other["agent"], other["frm"]) == ("y", "")
    assert [r["agent"] for r in modelswitch.rows(iso.cfg, "x")] == ["x", "x"]
    assert all(r["op"] == "model-switch" and r["at"] and r["rc"] == EXIT_OK for r in (one, two))


def test_mdl_17_log_prints_one_line_per_switch_json_and_filter(iso, monkeypatch, capsys):
    monkeypatch.setattr(modelswitch.messaging, "send", lambda *a, **k: EXIT_UNCONFIRMED)
    monkeypatch.setattr(modelswitch, "SETTLE_S", 0.1)
    assert modelswitch.run(iso.cfg, fake_world(), ["--log"]) == EXIT_OK
    assert "no switch recorded yet" in capsys.readouterr().out
    _switch(iso, fake_world(panes=(applied(HAIKU),)), "--why", "save quota", "x", HAIKU)
    _switch(iso, fake_world(panes=(applied(OPUS),)), "y", OPUS)
    capsys.readouterr()
    assert modelswitch.run(iso.cfg, fake_world(), ["--log"]) == EXIT_OK
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 2
    assert lines[0].endswith('oldhuman  x  ? -> Haiku 5.5 "save quota"') and lines[1].endswith(
        "oldhuman  y  ? -> Opus 5.5"
    )
    modelswitch.run(iso.cfg, fake_world(), ["--log", "y", "--json"])
    (row,) = json.loads(capsys.readouterr().out)
    assert (row["agent"], row["to"]) == ("y", OPUS)
    for bad in (["--log", "a", "b"], ["--log", "--nope"]):
        with pytest.raises(CctError) as e:
            modelswitch.run(iso.cfg, fake_world(), bad)
        assert e.value.exit_code == EXIT_USAGE


def test_mdl_18_log_is_readable_by_an_agent_but_a_switch_still_is_not(iso, monkeypatch):
    monkeypatch.setattr(modelswitch, "_not_human", lambda cfg, world: "an agent may not")
    assert modelswitch.run(iso.cfg, fake_world(), ["--log"]) == EXIT_OK  # read-only
    with pytest.raises(CctError, match="refused"):
        modelswitch.run(iso.cfg, fake_world(), ["x", OPUS])
    assert modelswitch.rows(iso.cfg) == []  # a refused switch is not a switch: no row


def test_mdl_19_no_row_for_a_cancelled_or_unsent_switch(iso, monkeypatch):
    monkeypatch.setattr(modelswitch.messaging, "send", lambda *a, **k: EXIT_FAILED)
    assert _switch(iso, fake_world(), "x", OPUS) == EXIT_FAILED  # never typed
    monkeypatch.setattr(modelswitch.messaging, "send", lambda *a, **k: EXIT_UNCONFIRMED)
    wrong = fake_world(panes=(dialog("Sonnet 5.5"),))
    with pytest.raises(CctError, match="different model than Haiku"):
        _switch(iso, wrong, "x", HAIKU)  # dialog for another model: cancelled
    assert modelswitch.rows(iso.cfg) == []


def test_mdl_20_journal_off_or_broken_never_fails_the_switch(iso, monkeypatch, capsys):
    from cct import journal

    monkeypatch.setattr(modelswitch.messaging, "send", lambda *a, **k: EXIT_UNCONFIRMED)
    monkeypatch.setattr(modelswitch, "SETTLE_S", 0.1)
    off = dataclasses.replace(iso.cfg, env={**iso.cfg.env, "CCT_JOURNAL": "off"})
    assert modelswitch.run(off, fake_world(panes=(applied(OPUS),)), ["x", OPUS]) == EXIT_OK
    assert modelswitch.rows(iso.cfg) == []

    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(journal, "append_annotation", boom)
    assert _switch(iso, fake_world(panes=(applied(OPUS),)), "x", OPUS) == EXIT_OK
    assert "audit row not written: disk full" in capsys.readouterr().err


def test_mdl_21_why_parsing(iso):
    assert modelswitch.parse(["--why", "a  b", "x", OPUS]) == ("", "x", OPUS, "a b")
    for bad in (["--why"], ["--why", "z" * 201, "x", OPUS]):
        with pytest.raises(CctError) as e:
            modelswitch.parse(bad)
        assert e.value.exit_code == EXIT_USAGE


def test_mdl_22_remote_relays_why_only_when_given(iso):
    run_here(iso, "model", "--why", "save quota", "somehost:agent", OPUS, env=rec(iso), check=0)
    run_here(iso, "model", "somehost:agent", OPUS, env=rec(iso), check=0)
    with_why, without = (a[-1] for a in iso.ssh_argv_lines())
    assert "--why 'save quota' -- agent" in with_why and "--why" not in without


# ── P1 2026-12-21: the human gate FAILS CLOSED (verdict from /proc ancestry, never env) ──────
# The verdict comes from the caller's /proc parent chain (modelswitch._human_gate): a chain
# holding a tmux server = an agent pane caller (WHOEVER owns the server — a same-uid process
# can start its own); a chain walked to init with no server = a bare human; anything less is
# refused. NO environment variable reaches the verdict (TMUX, TMUX_PANE, TMUX_TMPDIR,
# CCT_TMUX_SOCKET are all caller-settable), and the audit row records the measured evidence.
def _gate_cfg(tmp_path, **env):
    from cct.config import Config

    return Config.from_env(
        {
            "HOME": str(tmp_path),
            "CCT_DIR": str(tmp_path / "cct"),
            "CCT_PROFILE": "/nonexistent/mdl-profile",
            "PATH": "/usr/bin:/bin",
            **env,
        }
    )


LAUNCHER_PID = 8001  # the fake terminal-emulator ancestor's pid


def _chain(
    monkeypatch,
    *,
    server_pid=0,
    pane_pid=0,
    socket="",
    table=(),
    terr="",
    parents_extra=None,
    comms=None,
    socket_of=None,
    tables=None,
    caller_tty="?",
    launcher_comm="",
    uids=None,
):
    """Fake the gate's /proc reads: the parent chain, the server's comm, its socket, its panes.

    ``parents_extra`` extends the parent map beyond the caller's own chain (the SERVER'S own
    ancestry, for modelswitch._server_started); ``comms`` overrides the comm map;
    ``socket_of`` gives a second server's socket per pid; ``tables`` gives per-socket pane
    tables ``{socket: ({pane_pid: session}, err)}`` so two servers can answer differently.
    ``caller_tty`` is the CALLER'S OWN controlling terminal in the walk map ("?" = none: the
    setsid/systemd-run/cron shape); ``launcher_comm`` puts a login/terminal ancestor
    (pid 8001) at the top of a server-free chain — the human-at-a-terminal shape;
    ``uids`` overrides the uid map (default 1000: every pid is user-owned — the ROOT-parent
    sshd a relayed hop needs must be named explicitly, never the default)."""
    from cct import lifecycle

    me = os.getpid()
    if server_pid:
        mid = pane_pid or me  # the pane process directly under the server in OUR chain
        if mid == me:
            parents = {server_pid: (1, "?"), me: (server_pid, caller_tty)}
        else:
            parents = {server_pid: (1, "?"), mid: (server_pid, "?"), me: (mid, caller_tty)}
    elif launcher_comm:
        parents = {me: (LAUNCHER_PID, caller_tty), LAUNCHER_PID: (1, "?")}
    else:
        parents = {me: (1, caller_tty)}
    parents.update(parents_extra or {})
    monkeypatch.setattr(lifecycle, "_ancestor_parents", lambda pid: parents)
    comm_map = dict.fromkeys(parents, "sh")
    if server_pid:
        comm_map[server_pid] = "tmux: server"
    if launcher_comm:
        comm_map[LAUNCHER_PID] = launcher_comm
    comm_map.update(comms or {})
    monkeypatch.setattr(lifecycle, "_proc_comm", lambda pid: comm_map.get(pid, "sh"))
    monkeypatch.setattr(lifecycle, "_proc_uid", lambda pid: (uids or {}).get(pid, 1000))
    monkeypatch.setattr(
        lifecycle, "tmux_server_socket", lambda pid: (socket_of or {}).get(pid, socket)
    )
    by_pid = dict(table)
    tables = tables or {}

    def _table_on(cfg, sock):
        if sock in tables:
            by, err = tables[sock]
            return {}, dict(by), err
        return {}, by_pid, terr

    monkeypatch.setattr(lifecycle, "pane_table_on", _table_on)


def test_mdl_23_no_environment_override_can_change_the_verdict(tmp_path, monkeypatch):
    """CCT_TMUX_SOCKET, TMUX and TMUX_PANE are all ignored: same chain, same verdict, byte
    for byte, whatever they say (they are caller-settable, and the old gate could be pointed
    anywhere with them)."""
    overrides = [
        {},
        {"CCT_TMUX_SOCKET": "does-not-exist"},
        {"TMUX": "/forged/socket,1,0,1", "TMUX_PANE": "%9"},
        {"CCT_TMUX_SOCKET": "x", "TMUX": "y", "TMUX_PANE": "z", "TMUX_TMPDIR": "/nope"},
    ]
    # an agent under a pane: refused identically under every override
    _chain(monkeypatch, server_pid=4242, pane_pid=4243, socket="/tmp/tmux-1000/x")
    refusals = [modelswitch._human_gate(_gate_cfg(tmp_path, **env), None) for env in overrides]
    assert all(r == refusals[0] for r in refusals), "an env override changed the verdict"
    who, proof, ev = refusals[0]
    assert "inside a tmux pane" in who and proof == "legacy" and ev["verdict"] == "agent-pane"
    # a bare human at a terminal: allowed identically under the same overrides
    _chain(monkeypatch, caller_tty="pts/9", launcher_comm="gnome-terminal-server")
    allowed = [modelswitch._human_gate(_gate_cfg(tmp_path, **env), None) for env in overrides]
    bare = ("", "legacy-bare")
    assert {(w, p) for w, p, _e in allowed} == {bare}, "an env override changed the verdict"


def test_mdl_24_a_bare_allow_needs_a_terminal_and_a_login_above_it(tmp_path, monkeypatch):
    """The TIGHTENED bare rule: a server-free chain alone is no longer the human — the caller
    needs their OWN controlling terminal (the setsid/systemd-run/cron shapes have none) and
    a login/terminal ancestor (the process that allocated that pty); a chain that ends at
    the user systemd manager with nothing in between — the dash's shape — is refused."""
    _chain(monkeypatch)  # no ctty: the shed shape
    who, proof, ev = modelswitch._human_gate(_gate_cfg(tmp_path), None)
    assert proof == "legacy" and ev["verdict"] == "no-ctty" and "no controlling terminal" in who
    _chain(monkeypatch, caller_tty="pts/9")  # a ctty but no login/terminal above it
    who, proof, ev = modelswitch._human_gate(_gate_cfg(tmp_path), None)
    assert (
        proof == "legacy" and ev["verdict"] == "no-login-terminal" and "no login or terminal" in who
    )
    _chain(monkeypatch, caller_tty="pts/9", launcher_comm="gnome-terminal-server")
    who, proof, ev = modelswitch._human_gate(_gate_cfg(tmp_path), None)
    assert (who, proof) == ("", "legacy-bare")
    assert ev["verdict"] == "bare" and ev["tty"] == "pts/9"
    assert ev["via"] == "gnome-terminal-server"
    assert {c["pid"] for c in ev["chain"]} >= {os.getpid()}


def test_mdl_25_a_server_that_does_not_answer_is_a_refusal_never_a_proof(tmp_path, monkeypatch):
    """A dead or wedged server in the caller's chain: the refusal stands (fail-closed) and
    the evidence records why the socket could not be read."""
    _chain(monkeypatch, server_pid=4242, socket="")  # the socket unreadable from /proc
    who, proof, ev = modelswitch._human_gate(_gate_cfg(tmp_path), None)
    assert "socket unreadable" in who and proof == "legacy"
    assert ev["verdict"] == "agent-pane" and ev["socket"] == ""
    # the socket reads, but the server does not answer (no server running / a wedged server)
    _chain(
        monkeypatch,
        server_pid=4242,
        pane_pid=4243,
        socket="/tmp/tmux-1000/x",
        terr="no server running on /tmp/tmux-1000/x",
    )
    who, proof, ev = modelswitch._human_gate(_gate_cfg(tmp_path), None)
    assert "server pid 4242" in who and proof == "legacy"
    assert ev["socket_err"] == "no server running on /tmp/tmux-1000/x"
    assert "sudo -k cct-human-proof" in who, "the refusal must say how a human proves it"


def test_mdl_26_a_caller_inside_tmux_is_never_proven_human(tmp_path, monkeypatch):
    """An UNRELATED LIVE server — a `tmux -L x` the caller started itself two commands ago —
    is not distinguished from the fleet's: a caller under ANY tmux server is an agent, because
    server ownership can never prove humanness (a same-uid process can start one). The refusal
    names the server pid, socket and session; the evidence records them."""
    _chain(
        monkeypatch,
        server_pid=5555,
        pane_pid=5556,
        socket="/tmp/tmux-1000/my-own-x",
        table=[(5556, "session-x")],
    )
    who, proof, ev = modelswitch._human_gate(_gate_cfg(tmp_path), None)
    assert "server pid 5555" in who and "session 'session-x'" in who
    assert proof == "legacy"
    assert (ev["server_pid"], ev["socket"], ev["session"]) == (
        5555,
        "/tmp/tmux-1000/my-own-x",
        "session-x",
    )
    assert "no tmux server" in who, "the refusal must say what the human's shape is"


def test_mdl_27_the_marker_and_the_unwalkable_tree_come_first_and_never_pass(tmp_path, monkeypatch):
    """An agent-runtime marker refuses BEFORE any /proc walk; a chain that cannot be walked
    is undecidable, and undecidable is never proven human."""
    from cct import lifecycle

    def _bomb(pid):
        raise AssertionError(  # pragma: no cover  # defensive-unreachable
            "the marker arm must refuse before any ancestry read"
        )

    monkeypatch.setattr(lifecycle, "_ancestor_parents", _bomb)
    who, proof, ev = modelswitch._human_gate(_gate_cfg(tmp_path, CLAUDECODE="1"), None)
    assert "agent runtime marker" in who and proof == "legacy" and ev["verdict"] == "agent-marker"
    monkeypatch.setattr(lifecycle, "_ancestor_parents", lambda pid: {})
    who, proof, ev = modelswitch._human_gate(_gate_cfg(tmp_path), None)
    assert "could not be walked" in who and proof == "legacy" and ev["verdict"] == "unknown"
    assert "sudo -k cct-human-proof" in who


def test_mdl_28_a_deep_chain_still_names_the_right_pane_and_the_row_keeps_the_server(
    tmp_path, monkeypatch
):
    """The chain is capped for the audit row, but the pane attribution is NOT read back out of
    the capped list (a server deeper than the cap would otherwise name a stale, unrelated
    ancestor as the pane), and the server itself is always the chain's last entry."""
    me = os.getpid()
    mid = 1112  # the true pane child of the server, DEEPER than the 12-entry cap
    parents = {me: (1101, "?")}
    p = 1101
    while p < mid:
        parents[p] = (p + 1, "?")
        p += 1
    _chain(
        monkeypatch,
        server_pid=4242,
        pane_pid=mid,
        socket="/tmp/tmux-1000/x",
        table=[(mid, "deep-session")],
        parents_extra=parents,
    )
    who, proof, ev = modelswitch._human_gate(_gate_cfg(tmp_path), None)
    assert proof == "legacy" and ev["verdict"] == "agent-pane"
    assert ev["session"] == "deep-session", "the pane child must be the walk's own memory"
    assert "session 'deep-session'" in who
    chain_pids = [c["pid"] for c in ev["chain"]]
    assert chain_pids[-1] == 4242 and chain_pids[-1] == ev["server_pid"]
    assert len(chain_pids) == 13, "12 bounded entries plus the server that ended the walk"


def test_mdl_29_a_registered_agents_session_is_named_in_the_refusal_and_the_row(
    tmp_path, monkeypatch
):
    """How the gate tells the caller apart without trusting a name it was TOLD: the session the
    caller's own pane resolves to on the ancestry-derived socket, checked against cct's
    registry. A registered agent's session is named as such; anything else is not — and the
    verdict is a refusal either way (the classification never decides)."""
    _chain(
        monkeypatch,
        server_pid=4242,
        pane_pid=4243,
        socket="/tmp/tmux-1000/x",
        table=[(4243, "vibe-rogue-g")],
    )
    monkeypatch.setattr(modelswitch, "_agent_names", lambda cfg: {"vibe-rogue-g"})
    who, proof, ev = modelswitch._human_gate(_gate_cfg(tmp_path), None)
    assert proof == "legacy" and ev["session_agent"] is True
    assert "a registered agent's session" in who
    _chain(
        monkeypatch,
        server_pid=4242,
        pane_pid=4243,
        socket="/tmp/tmux-1000/x",
        table=[(4243, "nobody-knows-this-one")],
    )
    monkeypatch.setattr(modelswitch, "_agent_names", lambda cfg: {"vibe-rogue-g"})
    who, proof, ev = modelswitch._human_gate(_gate_cfg(tmp_path), None)
    assert proof == "legacy" and ev["session_agent"] is False
    assert "a registered agent's session" not in who and "nobody-knows-this-one" in who


def test_mdl_30_the_servers_own_ancestry_is_walked_not_the_environments(tmp_path, monkeypatch):
    """The requested 'how you tell an agent-started server': walk the SERVER'S OWN /proc chain
    (never an env-picked socket). A second server there names the starter's pane; that pane's
    session on ITS socket, checked against the registry, marks the agent-started shape. The
    tmux CLIENT that forked the server (comm 'tmux') must not be mistaken for a server in
    that walk, and none of this can flip the refusal."""
    _chain(
        monkeypatch,
        server_pid=4242,
        pane_pid=4243,
        socket="/tmp/tmux-1000/my-own",
        table=[(4243, "own-srv")],
        parents_extra={4242: (7000, "?"), 7000: (9000, "?"), 9000: (8000, "?"), 8000: (1, "?")},
        comms={7000: "tmux", 9000: "sh", 8000: "tmux: server"},
        socket_of={8000: "/tmp/tmux-1000/default"},
        tables={"/tmp/tmux-1000/default": ({9000: "vibe-rogue-g"}, "")},
    )
    monkeypatch.setattr(modelswitch, "_agent_names", lambda cfg: {"vibe-rogue-g"})
    who, proof, ev = modelswitch._human_gate(_gate_cfg(tmp_path), None)
    assert proof == "legacy" and "inside a tmux pane" in who
    assert ev["server_started"] == {
        "from_server_pid": 8000,
        "from_session": "vibe-rogue-g",
        "from_agent_pane": True,
    }, "the walk must skip the CLIENT (comm 'tmux') and attribute the starter's real pane"
    # the same shape with a starter session nobody registered: still refused, still recorded
    _chain(
        monkeypatch,
        server_pid=4242,
        pane_pid=4243,
        socket="/tmp/tmux-1000/my-own",
        table=[(4243, "own-srv")],
        parents_extra={4242: (7000, "?"), 7000: (9000, "?"), 9000: (8000, "?"), 8000: (1, "?")},
        comms={7000: "tmux", 9000: "sh", 8000: "tmux: server"},
        socket_of={8000: "/tmp/tmux-1000/default"},
        tables={"/tmp/tmux-1000/default": ({9000: "some-human-session"}, "")},
    )
    who, proof, ev = modelswitch._human_gate(_gate_cfg(tmp_path), None)
    assert proof == "legacy" and ev["server_started"]["from_agent_pane"] is False


def test_mdl_31_the_bare_tmux_comm_is_a_server_the_environment_is_not_consulted(
    tmp_path, monkeypatch
):
    """macOS has no /proc and its ps shows the executable name: a server there reads 'tmux', and
    an in-pane caller on that shape of host must still be refused (not graded bare). Only the
    exact 'tmux' or the 'tmux: server' title matches — 'tmuxfoo' in a chain is not a server."""
    _chain(
        monkeypatch,
        server_pid=4242,
        pane_pid=4243,
        socket="/tmp/tmux-1000/x",
        comms={4242: "tmux"},
    )
    who, proof, ev = modelswitch._human_gate(_gate_cfg(tmp_path), None)
    assert proof == "legacy" and ev["server_pid"] == 4242
    me = os.getpid()
    _chain(
        monkeypatch,
        caller_tty="pts/9",
        launcher_comm="gnome-terminal-server",
        parents_extra={me: (9001, "pts/9"), 9001: (LAUNCHER_PID, "?")},
        comms={9001: "tmuxfoo"},
    )
    who, proof, ev = modelswitch._human_gate(_gate_cfg(tmp_path), None)
    assert (who, proof) == ("", "legacy-bare"), "a lookalike comm must not fabricate a server"


def test_mdl_32_no_proc_and_the_launcher_rule(tmp_path, monkeypatch):
    """The gate is /proc-anchored END TO END: a host without /proc (the ps fallbacks' comm
    spellings cannot be verified from this Linux box) gets a refusal, never a bare verdict.
    The launcher rung accepts exactly the login/terminal family and nothing that merely
    looks like a shell or a helper."""
    monkeypatch.setattr(modelswitch, "_proc_mounted", lambda: False)
    who, proof, ev = modelswitch._human_gate(_gate_cfg(tmp_path), None)
    assert proof == "legacy" and ev["verdict"] == "no-proc" and "no /proc" in who
    monkeypatch.setattr(modelswitch, "_proc_mounted", lambda: True)
    assert modelswitch._is_login_or_terminal("sshd")
    assert modelswitch._is_login_or_terminal("login")
    assert modelswitch._is_login_or_terminal("agetty")
    assert modelswitch._is_login_or_terminal("gnome-terminal-server")
    assert modelswitch._is_login_or_terminal("xterm")
    assert not modelswitch._is_login_or_terminal("sh")
    assert not modelswitch._is_login_or_terminal("python3")
    assert not modelswitch._is_login_or_terminal("systemd")
    # the launcher must be ABOVE the caller in the chain, and the ctty is the CALLER'S OWN:
    # a helper's pty (ctty present, launcher absent) and the dash's shape both refuse
    _chain(monkeypatch, caller_tty="pts/9", launcher_comm="xterm")
    who, proof, ev = modelswitch._human_gate(_gate_cfg(tmp_path), None)
    assert (who, proof) == ("", "legacy-bare") and ev["via"] == "xterm"


# ── the NARROW dash exception: answer/model only, one authenticated-dash token ────────────────
def test_mdl_33_the_dash_token_is_one_time_and_liftable_by_nothing(tmp_path, monkeypatch):
    """cct-master decision: only `answer`/`model`, only for an AUTHENTICATED dash request —
    the dash's own login/session check mints a one-time token in-process and passes it on the
    subprocess's STDIN (never env, never argv). The token opens ONLY the bare path the dash's
    shape lands in: the marker and pane refusals fire before it, a replay is just invalid, an
    expired token likewise, and strict mode has no exception at all."""
    import io

    from cct import dashproof, humanproof

    monkeypatch.setattr(modelswitch, "_not_human", _REAL_NOT_HUMAN)  # the real gate, faked /proc
    _chain(monkeypatch)  # the dash's own subprocess shape: no ctty, no login/terminal ancestor
    cfg = _gate_cfg(tmp_path)

    token = dashproof.mint(cfg)
    assert token
    who, proof, ev = modelswitch._human_gate(cfg, None, token)
    assert (who, proof) == ("", modelswitch.PROOF_DASH) and ev["verdict"] == "dash"
    # REPLAYED: consumed on first use — the same token again gets the dash shape's refusal
    who, proof, ev = modelswitch._human_gate(cfg, None, token)
    assert proof == "legacy" and ev["verdict"] == "no-ctty" and "no controlling terminal" in who
    # EXPIRED (minted with no TTL left): refused like any invalid token
    stale = dashproof.mint(cfg, ttl_s=-1.0)
    who, proof, ev = modelswitch._human_gate(cfg, None, stale)
    assert proof == "legacy" and ev["verdict"] == "no-ctty"
    # an agent pane WITH a fresh token: the pane refusal stands (the token never lifts it)
    _chain(monkeypatch, server_pid=4242, pane_pid=4243, socket="/tmp/tmux-1000/x")
    who, proof, ev = modelswitch._human_gate(cfg, None, dashproof.mint(cfg))
    assert proof == "legacy" and ev["verdict"] == "agent-pane" and "inside a tmux pane" in who
    # the agent-runtime marker outranks it too
    _chain(monkeypatch)
    who, proof, ev = modelswitch._human_gate(
        _gate_cfg(tmp_path, CLAUDECODE="1"), None, dashproof.mint(cfg)
    )
    assert ev["verdict"] == "agent-marker"
    # STRICT MODE: the root proof is the only way in; the exception does not exist
    _chain(monkeypatch)
    monkeypatch.setattr(humanproof, "strict", lambda: True)
    who, proof, ev = modelswitch._human_gate(cfg, None, dashproof.mint(cfg))
    assert proof == "legacy" and ev["verdict"] == "no-ctty"
    monkeypatch.setattr(humanproof, "strict", lambda: False)
    # the flag itself is inert without a token: stdin never touched when the flag is absent,
    # the token only rides stdin, and after `--` the word is a positional, not the flag
    monkeypatch.setattr("sys.stdin", io.StringIO(token + "\n"))
    tok, rest = modelswitch.take_dash_proof(["--dash-proof", "--", "a", "b"])
    assert tok == token and rest == ["--", "a", "b"]
    tok, rest = modelswitch.take_dash_proof(["--", "--dash-proof"])
    assert tok is None and rest == ["--", "--dash-proof"]
    tok, rest = modelswitch.take_dash_proof(["x", "y"])
    assert tok is None and rest == ["x", "y"]
    monkeypatch.setattr("sys.stdin", io.StringIO("\n"))  # an empty stdin line: no token
    tok, rest = modelswitch.take_dash_proof(["--dash-proof"])
    assert tok is None and rest == []


def test_mdl_34_an_authenticated_dash_request_may_switch_a_model(iso, monkeypatch):
    """End to end through the real dispatch: the dash's subprocess shape + a one-time token
    minted for the request -> `cct model --dash-proof` (token on stdin) types the switch; the
    same call WITHOUT the token is refused with the dash shape's message."""
    import io

    from cct import dashproof

    monkeypatch.setattr(modelswitch, "_not_human", _REAL_NOT_HUMAN)  # the real gate
    name, uuid = spawn_ready(iso, "dashmdl")
    from cct.config import Config

    cfg = Config.from_env(dict(iso.env))  # the token store lives in the iso's own CCT_DIR
    # the dash's own subprocess shape (a systemd --user child: no ctty, no terminal ancestor)
    _chain(monkeypatch, parents_extra={os.getpid(): (1, "?")})
    token = dashproof.mint(cfg)
    assert token
    monkeypatch.setattr("sys.stdin", io.StringIO(token + "\n"))
    r = run_here(
        iso, "model", "--dash-proof", "--", name, OPUS, env={"CCT_MODEL_SETTLE_S": "1"}, check=0
    )
    wait_for(lambda: typed(iso, uuid) == [f"/model {OPUS}"], desc="typed")
    # without the token the same verb is refused (the dash shape, honestly)
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    r = run_here(iso, "model", "--", name, OPUS, env={"CCT_MODEL_SETTLE_S": "1"}, check=None)
    assert r.returncode == EXIT_BLOCKED and "no controlling terminal" in r.stderr


def test_mdl_35_the_answer_verb_carries_the_same_exception_and_nothing_else(iso, monkeypatch):
    """`cct answer` takes the same flag and the same stdin token (the dash's answer buttons),
    and the flag changes nothing for a caller the gate refuses: no token, no pass."""
    import io

    from cct import dashproof, promptcli

    monkeypatch.setattr(modelswitch, "_not_human", _REAL_NOT_HUMAN)
    _chain(monkeypatch, parents_extra={os.getpid(): (1, "?")})  # the dash's shape
    from cct.config import Config

    cfg = Config.from_env(dict(iso.env))
    seen = []
    monkeypatch.setattr(promptcli, "answer_local", lambda *a, **k: seen.append(a) or 0)
    token = dashproof.mint(cfg)
    monkeypatch.setattr("sys.stdin", io.StringIO(token + "\n"))
    argv = ["--dash-proof", "--hash", "a1b2c3d4", "--pick", "1", "--", "agent-x"]
    world = types.SimpleNamespace(has_live=lambda n: False, mapping=lambda n: None)
    rc = promptcli.run_answer(cfg, world, list(argv))
    assert rc == 0 and seen, "a valid one-time token must carry the answer through the gate"
    # the same request again: the token is consumed, the dash shape is refused
    monkeypatch.setattr("sys.stdin", io.StringIO(token + "\n"))
    argv = ["--dash-proof", "--hash", "a1b2c3d4", "--pick", "1", "--", "agent-x"]
    with pytest.raises(CctError) as e:
        promptcli.run_answer(cfg, world, list(argv))
    assert e.value.exit_code == EXIT_BLOCKED and "no controlling terminal" in str(e.value)


def test_mdl_36_the_uid_read_is_pinned_directly(monkeypatch):
    """lifecycle._proc_uid, the routed rule's one /proc read the faked chains never make:
    the real status file of a live pid, a vanished pid (read error -> ps fails -> -1), the
    ps fallback's arms (a real uid, a non-numeric answer, a ps that dies), and a status line
    that is not a uid row at all. -1 everywhere means NOT proven, fail closed."""
    import subprocess as _sub

    from cct import lifecycle

    uid_map = pathlib.Path("/proc/self/uid_map")
    full = not uid_map.exists() or uid_map.read_text().split() == ["0", "0", "4294967295"]
    assert lifecycle._first_userns() == full
    monkeypatch.setattr(lifecycle, "_first_userns", lambda: True)  # mdl_41/42 hold the refusal
    me = os.getpid()
    assert lifecycle._proc_uid(me) == os.getuid()  # the real /proc status of a live pid
    assert lifecycle._proc_uid(2**22 + 7) == -1  # vanished: read error, ps knows nothing
    fake = types.SimpleNamespace(returncode=0, stdout="  1234 \n")
    monkeypatch.setattr(lifecycle.subprocess, "run", lambda *a, **k: fake)
    assert lifecycle._proc_uid(2**22 + 7) == 1234  # the ps fallback answers
    fake = types.SimpleNamespace(returncode=0, stdout="weird")
    monkeypatch.setattr(lifecycle.subprocess, "run", lambda *a, **k: fake)
    assert lifecycle._proc_uid(2**22 + 7) == -1  # a non-numeric ps answer is not a uid

    def _die(*a, **k):
        raise _sub.TimeoutExpired("ps", 10)

    monkeypatch.setattr(lifecycle.subprocess, "run", _die)
    assert lifecycle._proc_uid(2**22 + 7) == -1  # a dead ps: refused, never guessed
    import builtins
    import io

    real_open = builtins.open

    def _weird_status(path, *a, **kw):
        if path == f"/proc/{me}/status":
            return io.StringIO("Uid:\tnot-a-number\n")
        return real_open(path, *a, **kw)

    monkeypatch.setattr(builtins, "open", _weird_status)
    monkeypatch.setattr(
        lifecycle.subprocess, "run", lambda *a, **k: types.SimpleNamespace(returncode=1, stdout="")
    )
    assert lifecycle._proc_uid(me) == -1  # a malformed Uid row: not a uid, not a proof
    assert lifecycle._proc_uid(2**22 + 7) == -1  # every OTHER path passes through unwrapped


def test_mdl_37_the_dash_flag_survives_an_unreadable_stdin(monkeypatch):
    """take_dash_proof's one error arm: a stdin that cannot be read (a closed pipe) is no
    token — the exception arm yields None, never a pass."""
    import sys

    class _ClosedStdin:
        def readline(self):
            raise OSError("closed")

    monkeypatch.setattr(sys, "stdin", _ClosedStdin())
    tok, rest = modelswitch.take_dash_proof(["--dash-proof", "--", "a"])
    assert tok is None and rest == ["--", "a"]


def test_mdl_38_the_server_started_walk_pins_its_rare_arms(monkeypatch):
    """modelswitch._server_started (the pane refusal's who-started-it evidence), each rare
    arm faked at the /proc seam: a server pid the walk cannot see, a starter whose socket
    cannot be read, and a pane table that does not know the pane child. No arm can flip the
    verdict (the refusal was decided before the evidence walk runs) — this pins the ROW."""
    cfg = types.SimpleNamespace()
    _chain(monkeypatch)  # the walk map holds only the caller
    assert modelswitch._server_started(cfg, 4242) == {}  # a server the map cannot see
    # the starter shape: pane child(500) <- starter server(600) <- init, socket unreadable
    _chain(
        monkeypatch,
        parents_extra={500: (600, "?"), 600: (1, "?")},
        comms={600: "tmux: server"},
    )
    assert modelswitch._server_started(cfg, 500) == {"from_server_pid": 600}
    # the same shape with a socket, but a pane table that does not know the pane child
    _chain(
        monkeypatch,
        parents_extra={500: (601, "?"), 601: (600, "?"), 600: (1, "?")},
        comms={600: "tmux: server"},
        socket="/tmp/tmux-1000/x",
    )
    assert modelswitch._server_started(cfg, 500) == {"from_server_pid": 600}


def test_mdl_39_the_harness_poll_helper_pins_both_its_arms():
    """conftest._poll_val (the orphan/pane runners' read-retry loop, hoisted module-level
    for exactly this): a value that appears after failed reads, and a file that never
    appears — None, never a guess."""
    from conftest import _poll_val

    calls = []

    def _late():
        calls.append(1)
        if len(calls) < 3:
            raise OSError("not yet")
        return 42

    assert _poll_val(_late, tries=10, interval=0.0) == 42 and len(calls) == 3

    def _never():
        raise ValueError("never")

    assert _poll_val(_never, tries=3, interval=0.0) is None
    assert _poll_val(_never, tries=3, interval=0.0, default=-1) == -1  # the caller's default


def test_mdl_40_a_non_numeric_pane_pid_row_is_skipped(tmp_path, monkeypatch):
    """pane_table_on's row loop at the int() seam: a list-panes line whose pid field is not a
    number is skipped (the ValueError arm), the valid rows around it are kept — one malformed
    row never empties the table and never turns the read into an error."""
    from cct import lifecycle

    fake = types.SimpleNamespace(
        returncode=0,
        stdout="/dev/pts/9|notapid|s1\n/dev/pts/10|31|s2\n",
        stderr="",
    )
    monkeypatch.setattr(lifecycle.subprocess, "run", lambda *a, **k: fake)
    by_tty, by_pid, err = lifecycle.pane_table_on(_gate_cfg(tmp_path), "/tmp/x")
    assert err == ""
    assert by_tty == {"/dev/pts/10": ("s2", 31)} and by_pid == {31: "s2"}


def _userns_ioctl(monkeypatch, *, inode=0, err=0):
    """Fake the kernel's answer to "which user namespace is this process in"; returns its fds."""
    import fcntl

    fds, real_fstat = [], os.fstat

    def _ioctl(fd, op, arg=0):
        assert op == 0xFF09  # PIDFD_GET_USER_NAMESPACE
        if err:
            raise OSError(err, "faked")
        fds.append(os.open(os.devnull, os.O_RDONLY))
        return fds[-1]

    monkeypatch.setattr(
        os, "pidfd_open", lambda pid: os.open(os.devnull, os.O_RDONLY), raising=False
    )
    monkeypatch.setattr(fcntl, "ioctl", _ioctl)
    monkeypatch.setattr(
        os,
        "fstat",
        lambda fd: types.SimpleNamespace(st_ino=inode) if fd in fds else real_fstat(fd),
    )
    return fds


@pytest.mark.parametrize(
    ("uid_map", "uid"),
    [
        ("         0          0 4294967295\n", 0),
        ("         0       1000          1\n", -1),  # `unshare -r`: our own processes read as 0
        ("0 100000 65536\n", -1),
        (None, 0),  # not readable: the status row decides, as before
    ],
)
def test_mdl_41_a_uid_read_in_a_user_namespace_proves_nothing(monkeypatch, uid_map, uid):
    """Two own programs named sshd under `unshare -r` had a root sshd above them."""
    import builtins
    import io

    from cct import lifecycle

    real_open = builtins.open

    def _fake(path, *a, **kw):
        if path == "/proc/self/uid_map":
            if uid_map is None:
                raise FileNotFoundError(path)
            return io.StringIO(uid_map)
        return (
            io.StringIO("Uid:\t0\t0\t0\t0\n")
            if path == "/proc/4243/status"
            else real_open(path, *a, **kw)
        )

    monkeypatch.setattr(builtins, "open", _fake)
    _userns_ioctl(monkeypatch, err=errno.ENOTTY)  # a kernel before 6.11
    assert lifecycle._proc_uid(4243) == uid
    monkeypatch.delattr(os, "pidfd_open", raising=False)  # no such call at all (macOS)
    assert lifecycle._proc_uid(4243) == uid


@pytest.mark.parametrize(
    ("answer", "uid"),
    [
        ({"inode": 0xEFFFFFFD}, 0),  # the host's first user namespace
        ({"inode": 0xF0000123}, -1),  # any other: `unshare -rm` with a full map laid over uid_map
        ({"err": errno.EPERM}, -1),  # refused: never guessed
    ],
)
def test_mdl_42_the_kernel_names_the_user_namespace_not_a_file(monkeypatch, answer, uid):
    """uid_map reads as the host's full map every time; only the syscalls decide."""
    import builtins
    import io

    from cct import lifecycle

    files = {
        "/proc/self/uid_map": "0 0 4294967295\n",
        "/proc/4243/status": "Uid:\t0\t0\t0\t0\n",
    }
    real_open = builtins.open
    monkeypatch.setattr(
        builtins,
        "open",
        lambda p, *a, **k: io.StringIO(files[p]) if p in files else real_open(p, *a, **k),
    )
    fds = _userns_ioctl(monkeypatch, **answer)
    assert lifecycle._proc_uid(4243) == uid
    for fd in fds:
        with pytest.raises(OSError, match="Bad file descriptor"):  # closed again
            os.dup(fd)


# ── sweep 12-25: the switch is recorded, and a key is sent to the real dialog only ───────────
def test_mdl_40_a_switch_is_recorded_so_the_next_resume_passes_it(iso):
    from cct import lifecycle

    name, _uuid = spawn_ready(iso, "keeps")
    model(iso, name, OPUS, check=0)
    m = iso.read_mapping(name)
    assert m["model"] == OPUS
    assert lifecycle.spawn_model(iso.cfg, "claude", "resume", "", m, name) == OPUS


def test_mdl_41_an_unconfirmed_switch_records_nothing_but_is_in_the_log(iso, monkeypatch, capsys):
    monkeypatch.setattr(modelswitch.messaging, "send", lambda *a, **k: EXIT_UNCONFIRMED)
    monkeypatch.setattr(modelswitch, "SETTLE_S", 0.1)
    queued = fake_world(panes=(f"{applied(HAIKU)}✻ Thinking…\n❯ /model {HAIKU}\n",))
    assert _switch(iso, queued, "x", HAIKU) == EXIT_UNCONFIRMED  # an OLDER switch's answer
    assert RECORDED == [] and queued.tmux.opts == [] and queued.tmux.keys == []
    assert "did not confirm" in capsys.readouterr().err
    modelswitch.log(iso.cfg, ["--log"])
    assert "(typed, not confirmed)" in capsys.readouterr().out
    assert _switch(iso, fake_world(panes=(applied(OPUS),)), "x", OPUS) == EXIT_OK
    assert RECORDED == [("x", {"model": OPUS})]
    assert modelswitch.rows(iso.cfg, "x")[-1]["frm"] == ""  # it never ran haiku


def test_mdl_42_a_mapping_that_cannot_be_written_is_said(iso, monkeypatch, capsys):
    def full(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(mapping, "set_fields", full)
    monkeypatch.setattr(modelswitch.messaging, "send", lambda *a, **k: EXIT_UNCONFIRMED)
    assert _switch(iso, fake_world(panes=(applied(OPUS),)), "x", OPUS) == EXIT_OK  # it did switch
    assert "NOT recorded (disk full)" in capsys.readouterr().err


COMPOSER = "\n────────────────\n❯ \n────────────────\n  ⏵⏵ bypass permissions on\n"


@pytest.mark.parametrize(
    "pane",
    [
        '● Read(modelswitch.py)\n  DIALOG = "Switch model?"\n✻ Thinking…',
        '  DIALOG = "Switch model?"\n  ❯ 1. Yes, switch to Opus 5.5\n    2. No, go back',
        "  Switch model?\n  ❯ 1. Yes, switch to Opus 5.5",  # one option: still being drawn
        "  Switch model?\n    1. Yes, switch to Opus 5.5\n  ❯ 2. No, go back",  # Enter = No
        "  Switch model?\n  ❯ 1. Yes, switch to Opus 5.5\n    2. Maybe",
        "  Switch model?\n  ❯ 1. Yes, delete it\n    2. No, go back",
        dialog("Opus 5.5") + COMPOSER,  # the whole dialog quoted in a reply
        dialog("Opus 5.5") + "❯ and now?\n",
        dialog("Sonnet 5.5") + "a\nb\nc\nd\n",
    ],
)
def test_mdl_43_the_dialogs_words_elsewhere_on_the_pane_get_no_key(iso, monkeypatch, pane):
    monkeypatch.setattr(modelswitch, "SETTLE_S", 0.0)
    world = fake_world(panes=(pane,))
    assert modelswitch._settle(iso.cfg, world, "x", OPUS) == EXIT_UNCONFIRMED
    assert world.tmux.keys == []


def test_mdl_44_enter_is_pressed_once_even_when_the_dialog_stays(iso, monkeypatch):
    monkeypatch.setattr(modelswitch, "SETTLE_S", 0.4)
    stuck = fake_world(panes=(dialog("Opus 5.5"),))
    assert modelswitch._settle(iso.cfg, stuck, "x", OPUS) == EXIT_UNCONFIRMED
    assert stuck.tmux.keys == ["Enter"]


def test_mdl_90_the_real_dialog_names_its_target():
    assert prompts.model_switch_target(dialog("Opus 5.5")) == "Opus 5.5"
