"""M23 REVIVE: a `cct send` to a dead agent must revive it with the agent's OWN recorded launch
command, not whatever the sender's env resolves (the sender's CCT_ENGINE_CMD_* / PATH picked the
binary and the sender was not told), and the sender must be told that it revived something."""

import json
import os
import re
import stat
import time
import uuid

from conftest import DUMMY, wait_for


def shim(path, log):
    with open(path, "w") as fh:
        fh.write(f'#!/bin/bash\necho "$0 $*" >> {log}\nexec {DUMMY} "$@"\n')
    os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR)
    return path


def started(log):
    """The launch rows; the send returned only after the revived engine was up."""
    return open(log).read().splitlines() if os.path.exists(log) else []


def test_rev_01_send_revive_uses_the_recorded_command_not_the_senders(iso):
    mine = shim(
        os.path.join(iso.agent_root, "recorded-engine"), os.path.join(iso.agent_root, "a.log")
    )
    other = shim(
        os.path.join(iso.agent_root, "senders-engine"), os.path.join(iso.agent_root, "b.log")
    )
    name = iso.name("rev01")
    iso.write_mapping(name, engine="dummy", uuid=str(uuid.uuid4()), engine_cmd=mine)
    r = iso.run(
        "send",
        "--fast",
        "--",
        name,
        "hello",
        env={"CCT_ENGINE_CMD_DUMMY": other},
        check=None,
        timeout=60,
    )
    a = started(os.path.join(iso.agent_root, "a.log"))
    assert a and mine in a[0], f"the recorded command must start: {a} / {r.stderr}"
    assert not os.path.exists(os.path.join(iso.agent_root, "b.log")), "the sender's binary must not"
    assert "NOT running: REVIVING" in r.stderr and mine in r.stderr, r.stderr


def test_rev_02_a_missing_recorded_binary_refuses(iso):
    name = iso.name("rev02")
    iso.write_mapping(name, engine="dummy", uuid=str(uuid.uuid4()), engine_cmd="/nope/engine-x")
    r = iso.run("send", "--fast", "--", name, "hello", check=None, timeout=60)
    assert r.returncode != 0 and "no longer exists" in r.stderr, r.stderr


def test_rev_03_no_recorded_command_says_so(iso):
    name = iso.name("rev03")
    iso.write_mapping(name, engine="dummy", uuid=str(uuid.uuid4()))
    r = iso.run("send", "--fast", "--", name, "hello", check=None, timeout=60)
    assert "none recorded" in r.stderr and "REVIVING" in r.stderr, r.stderr


def test_rev_04_a_spawn_records_the_command(iso):
    name = iso.name("rev04")
    r = iso.run(name, "--new", "--engine", "dummy", "--detach", "--no-pty", check=None, timeout=60)
    assert iso.read_mapping(name).get("engine_cmd") == DUMMY, r.stderr


def test_rev_05_nothing_to_record_for_an_empty_binary(iso):
    from types import SimpleNamespace

    from cct import lifecycle

    eng = SimpleNamespace(command=lambda cfg: [""])
    assert lifecycle.launch_command(iso.cfg, eng) == ""


def test_rev_06_compose_spawn_carries_and_replaces_the_command():
    from cct import mapping

    prev = {"engine_cmd": "/a/x"}
    assert mapping.compose_spawn("n", prev, cwd="/")["engine_cmd"] == "/a/x"
    assert mapping.compose_spawn("n", prev, cwd="/", engine_cmd="/b/y")["engine_cmd"] == "/b/y"
    assert "engine_cmd" not in mapping.compose_spawn("n", {}, cwd="/")


# ── P0 (12-21, host-A): a revive that does not END with a live tmux session is FAILED ──
# `cct recover` reported engine=vibe agents revived whose pane (and so whole tmux session)
# died ~1 s after launch: vibe refuses `--model` on a resume (MEASURED 3.2.3, "Error: --model
# only applies to a new session"), the engine exited 1, and nothing looked. These run the
# whole chain against the sandbox tmux with the DUMMY engine standing in for the vibe binary
# (DUMMY_VIBE paints its markers; a resume with no transcript exits 1, the same refusal class).


def _crashed(iso, name, sid, *, store=True, transcript=True):
    """A vibe agent that was live and is not hosted now: mapping + fresh status record,
    plus the engine stores its resume needs."""
    iso.write_mapping(name, engine="vibe", uuid=sid, cwd=iso.agent_root, model="mistral-large-4-0")
    os.makedirs(iso.cfg.status_dir, exist_ok=True)
    with open(os.path.join(iso.cfg.status_dir, sid + ".json"), "w") as fh:
        json.dump({"state": "working", "updated_at": _stamp_now()}, fh)
    if store:  # the vibe store dir `--resume <id>` reopens
        d = os.path.join(iso.cfg.home, ".vibe", "logs", "session", "unified", sid)
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "meta.json"), "w") as fh:
            json.dump({"session_id": sid}, fh)
    if transcript:  # the conversation the resumed engine loads
        enc = re.sub(r"[/._]", "-", iso.agent_root)
        p = os.path.join(iso.projects_dir, enc, sid + ".jsonl")
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as fh:
            fh.write(json.dumps({"type": "session-start", "sessionId": sid, "cwd": iso.agent_root}))
            fh.write("\n")


def _stamp_now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def test_rev_07_a_vibe_revive_resumes_and_replays_no_model(iso):
    """THE regression pin: the recorded model must NOT ride a vibe resume (vibe exits 1 on
    `--resume --model`), and the revived agent must actually be up."""
    name, sid = iso.name("rev07"), str(uuid.uuid4())
    _crashed(iso, name, sid)
    r = iso.run(
        "recover",
        "--apply",
        env={"CCT_ENGINE_CMD_VIBE": DUMMY, "DUMMY_VIBE": "1"},
        check=None,
        timeout=90,
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert "1 revived, 0 refused" in r.stdout, r.stdout
    # the suite's confirm window is 0 (flat gate), so the engine only STARTED ~now: the
    # launch record is the test's own sync point, not the confirm's
    launches = wait_for(
        iso.dummy_launches,
        timeout=10,
        desc="dummy launch record",
        diag=lambda: r.stdout + r.stderr,
    )
    argv = launches[-1]["argv"]
    assert "--resume" in argv and argv[argv.index("--resume") + 1] == sid, argv
    assert "--model" not in argv, "vibe refuses --model on a resume: it must not ride one"
    assert iso.read_mapping(name)["resume_status"] == "resumed"
    assert name in iso.live_sessions()


def test_rev_08_a_revive_whose_pane_never_appears_is_failed(iso):
    """The engine refuses the resume (no conversation to load: exit 1, the vibe `--model`
    refusal class) and the pane dies with it — recover must count it refused, not revived."""
    name, sid = iso.name("rev08"), str(uuid.uuid4())
    _crashed(iso, name, sid, transcript=False)
    # the confirm window ends early the moment the pane dies, so a long one costs nothing here
    # and a slow death on a loaded host is still seen (a 1 s window counted it as revived)
    r = iso.run(
        "recover",
        "--apply",
        env={"CCT_ENGINE_CMD_VIBE": DUMMY, "DUMMY_VIBE": "1", "CCT_TEST_REVIVE_CONFIRM_S": "45"},
        check=None,
        timeout=90,
    )
    assert r.returncode == 3, r.stdout + r.stderr
    assert "0 revived, 1 refused" in r.stdout and "NOT revived" in r.stdout, r.stdout
    assert "pane died at launch" in r.stdout, r.stdout
    assert name not in iso.live_sessions()


def test_rev_09_vibe_without_a_resume_store_starts_fresh_and_says_so(iso):
    """No store dir = nothing precise to resume (RSM-15): the agent comes back FRESH in the
    same cwd and the recover line SAYS so, naming the uuid that was dropped."""
    name, sid = iso.name("rev09"), str(uuid.uuid4())
    _crashed(iso, name, sid, store=False, transcript=False)
    r = iso.run(
        "recover",
        "--apply",
        env={"CCT_ENGINE_CMD_VIBE": DUMMY, "DUMMY_VIBE": "1"},
        check=None,
        timeout=90,
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert "1 revived, 0 refused" in r.stdout, r.stdout
    assert f"revived FRESH in {iso.agent_root}" in r.stdout and f"uuid {sid}" in r.stdout
    launches = wait_for(
        iso.dummy_launches,
        timeout=10,
        desc="dummy launch record",
        diag=lambda: r.stdout + r.stderr,
    )
    argv = launches[-1]["argv"]
    assert "--resume" not in argv and "--session-id" in argv, argv
    assert iso.read_mapping(name)["resume_status"] == "fresh-fallback"


def test_rev_10_the_confirm_reads_the_pane_not_the_launch_rc(iso, monkeypatch):
    """Unit pins for the shared check every create_session caller reports through: a session
    that is not there fails, a live one passes, and a pty launch is held to its ENGINE too —
    through the World contract (`has_live`, what the in-process fakes implement), never
    `world.tmux` (review r1 MUST 1). These are the ONLY nonzero confirm windows in the suite
    (SHOULD 1): they keep the poll lines and both failure arms covered while the gate stays
    flat."""
    import dataclasses
    from types import SimpleNamespace

    import pytest

    from cct import lifecycle, ptyhost
    from cct.errors import CctError

    def cfg_of(window, engine):
        return dataclasses.replace(
            iso.cfg,
            env={
                **iso.cfg.env,
                "CCT_TEST_REVIVE_CONFIRM_S": str(window),
                "CCT_TEST_REVIVE_ENGINE_CONFIRM_S": str(engine),
            },
        )

    def confirm(*args):
        lifecycle.run_steps(lifecycle._confirm_steps(*args))

    zero = cfg_of(0, 0)  # the suite setting: one look, engine phase skipped
    dead = SimpleNamespace(has_live=lambda n: False)
    with pytest.raises(CctError, match="pane died at launch"):
        confirm(zero, dead, "n", {})
    with pytest.raises(CctError, match="`cct n --new` retries safely"):
        confirm(zero, dead, "n", {"engine": "codex"})
    with pytest.raises(CctError, match="`cct n` retries safely"):
        confirm(zero, dead, "n", {"engine": "codex", "uuid": "u"})
    alive = SimpleNamespace(has_live=lambda n: True)
    confirm(zero, alive, "n", {})  # a live session is enough, no pty
    monkeypatch.setattr(ptyhost, "engine_pid", lambda cfg, ident: None)
    confirm(zero, alive, "n", {"pty": True, "uuid": "u"})  # bound 0: skip

    slow = cfg_of(0.3, 0.4)  # small real windows: the poll sleeps and both arms run
    confirm(slow, alive, "n", {})  # sleeps through the window, still up
    with pytest.raises(CctError, match="pty-hosted engine is not running"):
        confirm(slow, alive, "n", {"pty": True, "uuid": "u"})
    engine_wait = cfg_of(0, 0.4)  # the session phase is one glance; the engine phase runs
    flips = iter([True, True, False])  # live through the session phase, dead inside phase 2
    waning = SimpleNamespace(has_live=lambda n: next(flips, False))
    with pytest.raises(CctError, match="waiting for its engine"):
        confirm(engine_wait, waning, "n", {"pty": True, "uuid": "u"})
    monkeypatch.setattr(ptyhost, "engine_pid", lambda cfg, ident: 123)
    confirm(slow, alive, "n", {"pty": True, "uuid": "u"})


def test_rev_11_a_pty_revive_waits_for_its_engine_to_be_recorded(iso):
    """The pty half of the confirm against the REAL chain (sandbox tmux + real pty host): the
    engine record is only written at face-attach, so this is the phase a loaded host could
    be slow on (review r1 SHOULD 2) — the revive must wait for it, not fail at first glance."""
    from cct import ptyhost

    name, sid = iso.name("rev11"), str(uuid.uuid4())
    _crashed(iso, name, sid)
    m = iso.read_mapping(name)
    m["pty"] = True
    with open(iso.mapping_path(name), "w") as fh:
        json.dump(m, fh)
    r = iso.run(
        "recover",
        "--apply",
        env={
            "CCT_ENGINE_CMD_VIBE": DUMMY,
            "DUMMY_VIBE": "1",
            "CCT_TEST_REVIVE_CONFIRM_S": "1",
            "CCT_TEST_REVIVE_ENGINE_CONFIRM_S": "8",
        },
        check=None,
        timeout=120,
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert "1 revived, 0 refused" in r.stdout, r.stdout
    assert name in iso.live_sessions()
    from cct import mapping as mapping_mod

    ident = mapping_mod.session_ident(iso.read_mapping(name), name)  # cct_uuid > uuid
    assert ptyhost.engine_pid(iso.cfg, ident) is not None  # the engine the confirm waited for
