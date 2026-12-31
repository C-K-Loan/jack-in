"""RSM section — resume/restore/restart/switch replay fidelity (TEST_SPEC §3)."""

import importlib.util
import json
import os
import random
import string

import pytest
from conftest import CCT_BIN, REPO, wait_for

from cct import tmuxctl

pytestmark = pytest.mark.integration


def seed_dormant(iso, suffix, **fields):
    """Mapping + matching transcript for a dormant claude-shaped session."""
    name = iso.name(suffix)
    cwd = fields.pop("cwd", iso.agent_root)
    uuid, _ = iso.seed_transcript(cwd)
    iso.write_mapping(name, uuid=uuid, cwd=cwd, **fields)
    return name, uuid


def test_rsm_01_resume_replays_engine_model_account_cwd(iso):
    repo = iso.repo("replay")
    iso.setup_account("b")
    name, uuid = seed_dormant(iso, "replay-dev", cwd=repo, model="sonnet-test", account="b")
    iso.run(name, "--detach", check=0)
    launch = wait_for(lambda: iso.launch_or_none(uuid, resumed=True), desc="resume launch")
    argv = launch["argv"]
    assert argv[argv.index("--resume") + 1] == uuid
    assert argv[argv.index("--model") + 1] == "sonnet-test"
    assert launch["env"]["CLAUDE_CONFIG_DIR"] == iso.claude_dir + "-b"
    assert launch["cwd"] == repo  # no resume amnesia


def test_rsm_02_resume_does_not_wipe_f6_fields(iso):
    iso.setup_account("b")
    name, uuid = seed_dormant(
        iso,
        "keepme",
        project=iso.name("proj"),
        fleet=iso.name("fl"),
        account="b",
        tags=["urgent", "exp"],
    )
    iso.run(name, "--detach", check=0)
    iso.wait_ready(name)
    m = iso.read_mapping(name)
    assert m["project"] == iso.name("proj")
    assert m["fleet"] == iso.name("fl")
    assert m["account"] == "b"
    assert m["tags"] == ["urgent", "exp"]
    assert m["uuid"] == uuid and m["resume_status"] == "resumed"


def test_rsm_03_04_restore_fleet_resumes_dormant_skips_live(iso):
    fleet = iso.name("fl")
    members, uuids = [], {}
    for i, w in enumerate(["ant", "bee", "cow"]):
        n, u = seed_dormant(iso, f"m-{w}", fleet=fleet, project=iso.name("proj"), tags=["keep"])
        members.append(n)
        uuids[n] = u
    live = iso.name("m-live")
    iso.write_mapping(live, fleet=fleet, uuid="44444444-4444-4444-8444-444444444444")
    iso.raw_session(live)
    pid_before = iso.tmux("display-message", "-p", "-t", f"={live}:", "#{pane_pid}").stdout.strip()

    iso.run("restore", fleet, check=0)
    for n in members:  # RSM-03: 3 up, F6 intact
        assert n in iso.live_sessions()
        wait_for(lambda n=n: iso.launch_or_none(uuids[n], resumed=True), desc=f"resume {n}")
        m = iso.read_mapping(n)
        assert m["fleet"] == fleet and m["project"] == iso.name("proj")
        assert m["tags"] == ["keep"] and m["uuid"] == uuids[n]
    pid_after = iso.tmux("display-message", "-p", "-t", f"={live}:", "#{pane_pid}").stdout.strip()
    assert pid_after == pid_before  # live member untouched

    n_sessions = len(iso.live_sessions())  # RSM-04: idempotent restore
    iso.run("restore", fleet, check=0)
    assert len(iso.live_sessions()) == n_sessions  # no duplicate hosting


def test_rsm_05_restart_other_session(iso):
    name = iso.name("restartee")
    iso.run(name, "--detach", check=0)
    iso.wait_ready(name)
    uuid = iso.read_mapping(name)["uuid"]
    before = iso.read_mapping(name)

    iso.run("restart", name, check=0)
    launch = wait_for(lambda: iso.launch_or_none(uuid, resumed=True), desc="restart resume")
    assert launch["sid"] == uuid
    m = iso.read_mapping(name)
    assert m["uuid"] == before["uuid"]
    rec_lines = [l for l in iso.bus_lines() if '"kind": "restart"' in l]
    assert len(rec_lines) == 1
    rec = json.loads(rec_lines[0])
    assert rec["from"] == "cct" and rec["to"] == name
    assert rec["text"] == "session restarted (engine=claude)"
    assert list(rec.keys()) == [
        "ts",
        "from",
        "to",
        "project",
        "priority",
        "kind",
        "text",
    ]  # C1 field order
    assert rec_lines[0] == json.dumps(rec)  # byte shape (separators/escapes)


def test_rsm_06_restart_self_via_detached_relauncher(iso):
    name, uuid = seed_dormant(iso, "selfres")
    # a pane that restarts ITSELF — the cct child dies with the session
    iso.raw_session(name, f"sh -c 'sleep 0.2; {CCT_BIN} restart {name}; sleep 300'")
    wait_for(
        lambda: iso.launch_or_none(uuid, resumed=True),
        timeout=10,
        desc="self-restart back within 10s",
    )  # RSM-06 bound
    assert name in iso.live_sessions()
    assert iso.read_mapping(name)["uuid"] == uuid


def test_rsm_07_restart_nonexistent(iso):
    r = iso.run("restart", iso.name("ghost"))
    assert r.returncode != 0
    assert "no mapping" in r.stderr and "Traceback" not in r.stderr


def test_rsm_08_switch_account_lossless(iso):
    iso.setup_account("b")
    name = iso.name("switcher")
    iso.run(name, "--detach", check=0)
    iso.wait_ready(name)
    uuid = iso.read_mapping(name)["uuid"]
    tp = iso.transcript_path(iso.agent_root, uuid)
    lines_before = sum(1 for _ in open(tp))

    iso.run("switch", name, "b", check=0)
    launch = wait_for(lambda: iso.launch_or_none(uuid, resumed=True), desc="switch resume")
    assert launch["env"]["CLAUDE_CONFIG_DIR"] == iso.claude_dir + "-b"
    m = iso.read_mapping(name)
    assert m["uuid"] == uuid and m["account"] == "b"
    wait_for(
        lambda: sum(1 for _ in open(tp)) >= lines_before,
        desc="transcript continues (shared projects symlink)",
    )


def test_rsm_09_switch_missing_creds_refused(iso):
    name = iso.name("nocreds")
    iso.run(name, "--detach", check=0)
    iso.wait_ready(name)
    r = iso.run("switch", name, "zz")
    assert r.returncode != 0
    assert "not set up" in r.stderr and "account add" in r.stderr
    assert name in iso.live_sessions()  # untouched


def test_rsm_10_switch_key_based_engine_refused(iso):
    # post-ACC-generalization: opencode is KEY-BASED -> switch refuses with a
    # fleet-key hint (subscription engines claude/codex accept switch).
    name, _ = seed_dormant(iso, "ocsw", engine="opencode")
    r = iso.run("switch", name, "b")
    assert r.returncode != 0 and "key-based" in r.stderr


def test_rsm_11_switch_self_in_place(iso):
    # RSM-11: a SELF-switch (the session switches its own account) reloads IN
    # PLACE via respawn-pane — NO detached relauncher, and it never kills itself
    # pre-resume. The session survives (in place), resumes losslessly (same uuid)
    # under the new account env.
    iso.setup_account("b")
    # its record names the server it runs on: only that one can prove the session is itself
    name, uuid = seed_dormant(iso, "selfsw", tmux_socket=tmuxctl.named_socket(iso.cfg))
    iso.raw_session(name, f"sh -c 'sleep 0.2; {CCT_BIN} switch {name} b; sleep 300'")
    launch = wait_for(
        lambda: iso.launch_or_none(uuid, resumed=True), timeout=10, desc="self-switch in place"
    )
    assert launch["env"]["CLAUDE_CONFIG_DIR"] == iso.claude_dir + "-b"
    assert name in iso.live_sessions()  # in place — did NOT kill itself pre-resume
    assert iso.read_mapping(name)["account"] == "b"
    assert iso.read_mapping(name)["uuid"] == uuid


def test_rsm_11b_relaunch_cli_with_account(iso):
    # `_relaunch --account b` resumes the SAME uuid under account b and (account
    # set) skips the restart log — covers the relaunch account path, reachable via
    # the _relaunch CLI (the switch-self detached-relauncher route was retired for
    # the in-place respawn, so this is now the account path's live caller).
    iso.setup_account("b")
    name, uuid = seed_dormant(iso, "rlacct")
    iso.run("_relaunch", "--cct-dir", iso.cct_dir, name, "--account", "b", check=0)
    launch = wait_for(lambda: iso.launch_or_none(uuid, resumed=True), desc="relaunch under -b")
    assert launch["env"]["CLAUDE_CONFIG_DIR"] == iso.claude_dir + "-b"
    assert iso.read_mapping(name)["account"] == "b"


def test_rsm_12_resume_after_tmux_server_kill(iso):
    names = [iso.name("srv-one"), iso.name("srv-two")]
    uuids = {}
    for n in names:
        iso.run(n, "--detach", check=0)
        iso.wait_ready(n)
        uuids[n] = iso.read_mapping(n)["uuid"]
    iso.tmux("kill-server")
    assert iso.live_sessions() == []
    for n in names:  # ARCH key idea: disk is truth
        iso.run(n, "--detach", check=0)
        launch = wait_for(
            lambda n=n: iso.launch_or_none(uuids[n], resumed=True), desc=f"resume {n}"
        )
        assert launch["sid"] == uuids[n]


def test_rsm_13_resume_from_different_cwd(iso):
    repo_a, repo_b = iso.repo("proj-a"), iso.repo("proj-b")
    name, uuid = seed_dormant(iso, "crosscwd", cwd=repo_a)
    iso.run(name, "--detach", cwd=repo_b, check=0)  # invoked from ELSEWHERE
    launch = wait_for(lambda: iso.launch_or_none(uuid, resumed=True), desc="cross-cwd resume")
    assert launch["cwd"] == repo_a  # SPEC §9.5


class TestRsm14CwdDerivation:
    """[U] — encoded-projects-dir walk + the lossy-encoding refusal."""

    def test_ancestor_walk_dot_and_underscore_dirs(self, iso):
        from cct.transcripts import derive_resume_cwd, encode

        for dirname in ("my.app", "my_app"):
            repo = os.path.join(iso.agent_root, iso.name(dirname))
            sub = os.path.join(repo, "deep", "er")
            os.makedirs(sub, exist_ok=True)
            d = os.path.join(iso.projects_dir, encode(repo))
            os.makedirs(d, exist_ok=True)
            jf = os.path.join(d, "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa.jsonl")
            open(jf, "w").write("{}\n")
            # recorded cwd deeper than the project dir -> walk up to the ancestor
            assert derive_resume_cwd(iso.cfg, jf, sub) == repo
            os.unlink(jf)

    def test_collision_refuses_never_newest_wins(self, iso):
        from cct.errors import CctError
        from cct.transcripts import derive_resume_cwd, encode

        a = os.path.join(iso.agent_root, iso.name("my.app"))
        b = os.path.join(iso.agent_root, iso.name("my-app"))
        os.makedirs(a, exist_ok=True)
        os.makedirs(b, exist_ok=True)
        assert encode(a) == encode(b)  # the lossy collision
        d = os.path.join(iso.projects_dir, encode(a))
        os.makedirs(d, exist_ok=True)
        jf = os.path.join(d, "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb.jsonl")
        open(jf, "w").write("{}\n")  # NO cwd record
        with pytest.raises(CctError) as e:
            derive_resume_cwd(iso.cfg, jf, "")
        assert "COLLISION" in str(e.value)
        assert a in str(e.value) and b in str(e.value)

    def test_unique_candidate_resolves(self, iso):
        from cct.transcripts import derive_resume_cwd, encode

        only = os.path.join(iso.agent_root, iso.name("solo.app"))
        os.makedirs(only, exist_ok=True)
        d = os.path.join(iso.projects_dir, encode(only))
        os.makedirs(d, exist_ok=True)
        jf = os.path.join(d, "cccccccc-cccc-4ccc-8ccc-cccccccccccc.jsonl")
        open(jf, "w").write("{}\n")
        assert derive_resume_cwd(iso.cfg, jf, "") == only

    def test_cmp_08_property_vs_vendored_encoder(self):
        spec = importlib.util.spec_from_file_location(
            "c8", os.path.join(REPO, "test", "fixtures", "cmp", "c8-path-encoding-vendored.py")
        )
        c8 = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(c8)
        from cct.transcripts import encode

        rng = random.Random(20260711)
        alphabet = string.ascii_letters + string.digits + "/._- "
        for _ in range(1000):
            p = "/" + "".join(rng.choice(alphabet) for _ in range(rng.randint(1, 60)))
            assert encode(p) == c8.encode(p), p


def test_rsm_15_opencode_fresh_fallback(iso):
    from conftest import DUMMY

    iso.setup_fleet_key(iso.name("fl"))
    name, uuid = seed_dormant(iso, "ocdev", engine="opencode", fleet=iso.name("fl"))
    r = iso.run(name, "--detach", env={"CCT_ENGINE_CMD_OPENCODE": DUMMY}, check=0)
    assert "WARN" in r.stderr and "cannot reliably resume" in r.stderr
    m = iso.read_mapping(name)
    assert m["resume_status"] == "fresh-fallback"
    assert m["uuid"] == uuid  # identity kept (merge rule)
    rec_lines = [l for l in iso.bus_lines() if '"kind": "resume_fallback"' in l]
    assert len(rec_lines) == 1
    rec = json.loads(rec_lines[0])
    assert rec["to"] == name and rec["priority"] == "high"
    assert f"dropped uuid={uuid}" in rec["text"]
    assert list(rec.keys()) == ["ts", "from", "to", "project", "priority", "kind", "text"]
    assert rec_lines[0] == json.dumps(rec)  # C1 byte shape
    who = iso.run("who", iso.name("fl"), check=0).stdout
    assert name in who and "⚠" in who


def test_rsm_20_switch_in_place_replays_the_mcp_opt_in(iso):
    """#101 Unit B: the in-place switch (live session, respawn-pane) is a resume path too."""
    iso.setup_account("b")
    name = iso.name("mcpsw")
    iso.run(name, "--detach", "--mcp", check=0)
    iso.wait_ready(name)
    uuid = iso.read_mapping(name)["uuid"]
    iso.run("switch", name, "b", check=0)
    launch = wait_for(lambda: iso.launch_or_none(uuid, resumed=True), desc="switch resume")
    argv = launch["argv"]
    assert argv[argv.index("--mcp-config") + 1] == os.path.join(iso.cct_dir, "mcp", "cct.json")
    assert iso.read_mapping(name)["mcp"] is True and iso.read_mapping(name)["account"] == "b"


def _alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def test_rsm_30_switch_in_place_replays_the_pty_wrap_and_supersedes_the_old_pair(iso):
    """RSM-30 [I] (#112 PR-2) an in-place `switch` of a live `--pty` session relaunches the FACE
    with a NEW launch token; the old holder shuts its engine down and the new face waits for
    that before starting fresh, so when the new pen is live the old pair is already gone; the
    switched engine runs under the new account; the mapping keeps `pty: true`; nothing loud."""
    from cct import mapping, ptyhost

    iso.setup_account("b")
    name = iso.name("ptysw")
    iso.run(name, "--detach", "--pty", check=0)
    iso.wait_ready(name)
    m = iso.read_mapping(name)
    ident = mapping.session_ident(m, name)
    rec = wait_for(
        lambda: (r := ptyhost.read_record(iso.cfg, ident)) and r.get("state") == "attached" and r,
        desc="pen",
    )
    engine1, holder1, token1 = rec["engine_pid"], rec["holder_pid"], rec["launch"]
    assert _alive(engine1) and _alive(holder1)  # control: the pair IS up before the switch
    iso.run("switch", name, "b", check=0)
    launch = wait_for(lambda: iso.launch_or_none(m["uuid"], resumed=True), desc="switch resume")
    assert launch["env"]["CLAUDE_CONFIG_DIR"] == iso.claude_dir + "-b"
    rec2 = wait_for(
        lambda: (
            (r := ptyhost.read_record(iso.cfg, ident))
            and r.get("state") == "attached"
            and r["launch"] != token1
            and r
        ),
        desc="new pen",
    )
    assert rec2["engine_pid"] != engine1 and rec2["holder_pid"] != holder1
    assert not _alive(engine1) and not _alive(holder1)  # the old pair went BEFORE the new engine
    m2 = iso.read_mapping(name)
    assert m2["pty"] is True and m2["account"] == "b" and m2["uuid"] == m["uuid"]
    rows = [json.loads(ln) for ln in iso.bus_lines() if '"kind": "pty-host"' in ln]
    assert not [r for r in rows if r["status"] in ("holder-lost", "engine-gone")]


def test_rsm_31_kill_and_wait_outlasts_a_pty_engine_the_holder_is_still_taking_down(iso):
    """RSM-31 [U] (#112 PR-2) `_kill_and_wait` waits for a pty session's ENGINE, not just its tmux
    host: the engine is the holder's child and dies up to ~5 s after the pane (SIGHUP → TERM →
    KILL), and a restart's `--resume` must not open the transcript it still holds. Pinned with a
    stand-in engine that outlives its host by 0.6 s; a stale record (dead pid) never blocks; an
    engine that never dies is reported False at the timeout; a non-pty mapping never looks."""
    import subprocess
    import threading
    import time

    from cct import lifecycle, mapping, outbox, ptyhost
    from cct.jsonio import write_json_atomic

    class _Tmux:  # the host dies at once; the engine is the slow part
        def kill_session(self, name):
            return True

        def has_session(self, name):
            return False

    class _World:
        tmux = _Tmux()
        cfg = iso.cfg

        def mapping(self, n):
            return iso.read_mapping(n)

    def record(ident, pid):
        ptyhost.ensure_dir(iso.cfg)
        write_json_atomic(
            ptyhost.record_path(iso.cfg, ident),
            {"ident": ident, "engine_pid": pid, "engine_start": outbox._proc_start(pid)},
        )

    name = iso.name("kaw")
    iso.write_mapping(name, uuid="u-kaw", engine="dummy", pty=True)
    ident = mapping.session_ident(iso.read_mapping(name), name)
    engine = subprocess.Popen(["sleep", "30"])
    try:
        record(ident, engine.pid)
        # terminate AND reap: a zombie still answers kill(pid, 0), as the holder's waitpid knows
        threading.Timer(0.6, lambda: (engine.terminate(), engine.wait())).start()
        t0 = time.monotonic()
        assert lifecycle._kill_and_wait(_World(), name, timeout=5) is True
        assert time.monotonic() - t0 >= 0.5  # it WAITED for the engine, not just the host
    finally:
        engine.terminate()
        engine.wait()
    # a stale record (that pid is dead) never blocks
    assert lifecycle._kill_and_wait(_World(), name, timeout=0) is True  # 0: any wait is False
    # an engine that never goes: False at the timeout, the caller decides
    engine = subprocess.Popen(["sleep", "30"])
    try:
        record(ident, engine.pid)
        assert lifecycle._kill_and_wait(_World(), name, timeout=0.5) is False
        # control: a mapping WITHOUT the rider never reads the record, live engine or not
        plain = iso.name("kaw-plain")
        iso.write_mapping(plain, uuid="u-plain", engine="dummy")
        record(mapping.session_ident(iso.read_mapping(plain), plain), engine.pid)
        assert lifecycle._kill_and_wait(_World(), plain, timeout=0) is True
    finally:
        engine.terminate()
        engine.wait()


def test_rsm_31b_kill_and_wait_does_not_wait_for_an_orphans_kept_engine(iso):
    """A pty session whose tmux server died keeps its engine on purpose: nothing to kill or wait
    for, the launch that follows reattaches it (PR-2)."""

    from cct import lifecycle, mapping, outbox, ptyhost
    from cct.jsonio import write_json_atomic

    class _World:
        class tmux:  # noqa: N801
            @staticmethod
            def kill_session(_n):
                return False

            @staticmethod
            def has_session(_n):
                return False

        cfg = iso.cfg

        @staticmethod
        def mapping(_n):
            return iso.read_mapping(_n)

    name = iso.name("kawo")
    iso.write_mapping(name, uuid="u-kawo", engine="dummy", pty=True)
    ident = mapping.session_ident(iso.read_mapping(name), name)
    me = os.getpid()
    ptyhost.ensure_dir(iso.cfg)
    write_json_atomic(
        ptyhost.record_path(iso.cfg, ident),
        {
            "state": "orphaned",
            "launch": "t",
            "holder_pid": me,
            "holder_start": outbox._proc_start(me),
            "engine_pid": me,
            "engine_start": outbox._proc_start(me),
        },
    )
    open(ptyhost.holder_path(iso.cfg, ident), "w").close()
    assert lifecycle._kill_and_wait(_World(), name, timeout=0, reattach=True) is True  # no wait


def test_rsm_31c_kill_and_wait_stops_an_orphan_the_launch_will_not_reattach(iso, monkeypatch):
    """Everything but a reattaching restart (--no-pty, a contained agent, --fresh, move,
    rollback) is about to start another writer: the kept engine is stopped, not skipped."""
    from cct import lifecycle, mapping, ptyholder

    class _World:
        class tmux:  # noqa: N801
            @staticmethod
            def kill_session(_n):
                return False

            @staticmethod
            def has_session(_n):
                return False

        cfg = iso.cfg

        @staticmethod
        def mapping(_n):
            return iso.read_mapping(_n)

    name = iso.name("kawp")
    iso.write_mapping(name, uuid="u-kawp", engine="dummy", pty=True)
    ident = mapping.session_ident(iso.read_mapping(name), name)
    kept = [{"holder_pid": 1}]
    stopped = []
    monkeypatch.setattr(ptyholder, "orphan_record", lambda _c, _i: kept[0] if kept else None)
    monkeypatch.setattr(
        lifecycle, "_stop_orphan", lambda c, n, i, o: (stopped.append((n, i, o)), kept.clear())
    )
    assert lifecycle._kill_and_wait(_World(), name, timeout=5) is True
    assert stopped == [(name, ident, {"holder_pid": 1})] and not kept
    kept.append({"holder_pid": 1})
    stopped.clear()
    monkeypatch.setattr(lifecycle, "_stop_orphan", lambda *a: stopped.append(a))  # it stays up
    assert lifecycle._kill_and_wait(_World(), name, timeout=5) is False  # ...and that is said
