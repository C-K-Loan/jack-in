"""Unit coverage for pure-logic branches (QA-03): fast, in-process, no subprocess
or tmux — so no X-07 surface. Each asserts real behavior (fix-revert honest), it is
NOT a coverage-only smoke: flip the logic and the assertion fails."""

import ast
import dataclasses
import glob
import os
import subprocess
import threading
import time

import pytest

import cct
from cct import branch, broadcast, config, engines, mapping, names, registry, status, tags, throttle
from cct.errors import CctError
from cct.resolve import World

pytestmark = pytest.mark.srcscan  # source-scanning test: runs in `make prepush`


# ── config profile parsing (quote-strip + ~/$VAR expansion) ─────────────────
def _profile(iso, body):
    p = os.path.join(iso.cct_dir, "prof")
    os.makedirs(iso.cct_dir, exist_ok=True)
    with open(p, "w") as fh:
        fh.write(body)
    return p


def test_config_profile_strips_quotes(iso):
    env = dict(iso.env)
    env.pop("CCT_ROOT", None)  # not in env -> the (quoted) profile value is consulted
    env["CCT_PROFILE"] = _profile(iso, 'CCT_ROOT="/q/agent"\n')
    cfg = config.Config.from_env(env)
    assert cfg.agent_root == "/q/agent"  # surrounding quotes stripped (line 82)


def test_config_profile_expands_tilde(iso):
    env = dict(iso.env)
    env.pop("CCT_ROOT", None)  # let the profile supply it so expansion runs
    env["CCT_PROFILE"] = _profile(iso, "CCT_ROOT=~/agent-x\n")
    cfg = config.Config.from_env(env)
    assert cfg.agent_root == os.path.join(os.path.expanduser("~"), "agent-x")  # line 200


# ── names: levenshtein / near_misses / infer_project ────────────────────────
def test_levenshtein_equal_is_zero():
    assert names.levenshtein("abc", "abc") == 0  # line 170 (a == b short-circuit)


def test_near_misses_skips_self_and_empty():
    # target itself and empty candidates are skipped; a 1-edit neighbour is returned.
    assert names.near_misses("dev", ["dev", "", "dew", "zzzzz"]) == ["dew"]  # line 187


def test_infer_project_global_outside_agent_root():
    assert names.infer_project("/some/where/else", "/home/x/Agent") == "global"  # fallthrough
    assert names.infer_project("/home/x/Agent", "/home/x/Agent") == "global"  # cwd==root (202)
    assert (
        names.infer_project("/home/x/Agent/proj/sub", "/home/x/Agent") == "proj"
    )  # under root (204)


# ── engines: launch/resume argv variants + get() refusals ───────────────────
def test_engine_binary_and_nonclaude_model():
    oc = engines.ENGINES["opencode"]
    cfg = config.Config.from_env({"CCT_PROFILE": os.devnull})
    assert oc.binary(cfg) == oc.command(cfg)[0]  # line 53
    assert "-m" in oc.launch_argv(cfg, model="x")  # non-claude uses -m (line 67)


def test_engine_resume_variants():
    cfg = config.Config.from_env({"CCT_PROFILE": os.devnull})
    claude = engines.ENGINES["claude"]
    assert claude.resume_argv(cfg, session_id="") is None  # no uuid -> None (line 85)
    assert "--dangerously-skip-permissions" in claude.resume_argv(
        cfg, session_id="u", yolo=True
    )  # 90
    codex = engines.ENGINES["codex"]
    assert codex.resume_argv(cfg, session_id="u")[-2:] == ["resume", "u"]  # codex resume (93-94)
    assert codex.resume_argv(cfg, session_id="")[-2:] == ["resume", "--last"]  # codex --last


def test_engine_get_refuses_unknown_and_unconfigured_dummy(iso, monkeypatch, tmp_path):
    with pytest.raises(CctError, match="unknown engine 'no-such-engine'"):
        engines.get(iso.cfg, "no-such-engine")  # line 157
    env = dict(iso.env)
    env.pop("CCT_ENGINE_CMD_DUMMY", None)  # dummy needs a binary: override or shipped script
    monkeypatch.setattr(engines, "code_root", lambda: str(tmp_path))  # no shipped script here
    with pytest.raises(CctError, match="needs CCT_ENGINE_CMD_DUMMY"):
        engines.get(config.Config.from_env(env), "dummy")  # line 159


def test_dummy_defaults_to_the_shipped_script_without_the_env_var(iso):
    """A stranger's `--engine dummy` needs no CCT_ENGINE_CMD_DUMMY: the checkout ships it."""
    env = dict(iso.env)
    env.pop("CCT_ENGINE_CMD_DUMMY", None)
    cfg = config.Config.from_env(env)
    eng = engines.get(cfg, "dummy")
    assert eng.binary(cfg).endswith("test/dummy-engine/dummy-engine")
    assert os.access(eng.binary(cfg), os.X_OK)
    env["CCT_ENGINE_CMD_DUMMY"] = "/opt/mine"  # an explicit override still wins
    cfg = config.Config.from_env(env)
    assert engines.get(cfg, "dummy").binary(cfg) == "/opt/mine"


# ── tags: no-mapping + bad-op raises ────────────────────────────────────────
def test_tag_no_mapping_refused(iso):
    with pytest.raises(CctError, match="tag: no mapping for"):
        tags.tag(iso.cfg, World(iso.cfg), iso.name("ghost"), ["+x"])  # line 45


def test_tag_bad_op_refused(iso):
    name = iso.name("tagme")
    mapping.upsert(iso.cfg, name, uuid="", cwd=iso.agent_root)
    with pytest.raises(CctError, match=r"ops must be \+tag or -tag"):
        tags.tag(iso.cfg, World(iso.cfg), name, ["notanop"])  # line 66


# ── mapping: corrupt-prev merge + legacy branch-field carry ─────────────────
def test_mapping_upsert_over_nondict_prev(iso):
    name = iso.name("nondict")
    p = mapping.path(iso.cfg, name)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w") as fh:
        fh.write("[1, 2, 3]")  # valid JSON but NOT a dict: unreadable, so never written over
    with pytest.raises(CctError, match="not an object"):
        mapping.upsert(iso.cfg, name, uuid="u1", cwd=iso.agent_root)
    with open(p) as fh:
        assert fh.read() == "[1, 2, 3]"


def test_mapping_carries_legacy_branch_fields(iso):
    name = iso.name("br")
    p = mapping.path(iso.cfg, name)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    # a legacy branch mapping (is_branch/parent/topic) — a re-upsert must carry them
    import json

    with open(p, "w") as fh:
        json.dump({"is_branch": True, "parent": "main-dev", "topic": "spike"}, fh)
    m = mapping.upsert(iso.cfg, name, uuid="u2", cwd=iso.agent_root)
    assert m["is_branch"] is True and m["parent"] == "main-dev" and m["topic"] == "spike"  # 140-142


# ── status / branch usage guards (raise before any spawn; no tmux) ──────────
def test_agent_status_no_name_refused(iso):
    with pytest.raises(
        CctError, match="agent-status: not inside a tmux session"
    ):  # not in a tmux session, no name passed -> usage (line 42)
        # a VALID state, or the enum refusal would make this pass without reaching the name check
        status.agent_status(iso.cfg, World(iso.cfg), "working")


def test_agent_status_empty_state_refused(iso):
    with pytest.raises(
        CctError, match="usage: cct agent-status <state>"
    ):  # name given but empty state -> usage (line 47)
        status.agent_status(iso.cfg, World(iso.cfg), "", name=iso.name("a"))


def test_branch_no_parent_refused(iso):
    with pytest.raises(
        CctError, match="run inside a session, or pass --from"
    ):  # no --from, not in a session -> usage (line 42)
        branch.branch(iso.cfg, World(iso.cfg), "topic", "q?")


def test_branch_empty_topic_refused(iso):
    with pytest.raises(
        CctError, match="usage: cct branch <topic>"
    ):  # parent given, empty topic -> usage (line 44)
        branch.branch(iso.cfg, World(iso.cfg), "", "q?", parent=iso.name("p"))


# ── throttle: corrupt stamp + unwritable stamp are both non-fatal ───────────
def test_throttle_corrupt_stamp_treated_as_zero(iso):
    env = dict(iso.env, CCT_SEND_THROTTLE="0.01")
    cfg = config.Config.from_env(env)
    os.makedirs(os.path.dirname(cfg.send_stamp), exist_ok=True)
    with open(cfg.send_stamp, "w") as fh:
        fh.write("not-a-number")  # ValueError on float() -> last=0.0 (lines 47-48)
    with throttle.throttle(cfg):
        pass
    assert os.path.exists(cfg.send_stamp)  # a fresh epoch stamp was written


def test_throttle_unwritable_stamp_is_swallowed(iso):
    # stamp path is a DIRECTORY -> open(w) raises OSError, swallowed (lines 57-58).
    cfg = iso.cfg
    os.makedirs(cfg.send_stamp, exist_ok=True)  # make the stamp a dir
    with throttle.throttle(cfg):
        pass  # must not raise


def _throttle_with_stamp(iso, monkeypatch, last, body=None):
    # gap 5s, stamp planted at `last`; time.sleep recorded instead of slept
    cfg = config.Config.from_env(dict(iso.env, CCT_SEND_THROTTLE="5"))
    os.makedirs(os.path.dirname(cfg.send_stamp), exist_ok=True)
    with open(cfg.send_stamp, "w") as fh:
        fh.write(str(last))
    slept = []
    monkeypatch.setattr(throttle.time, "sleep", slept.append)
    with throttle.throttle(cfg):
        if body:
            body(cfg)
    return cfg, slept


def test_throttle_recent_stamp_sleeps_the_remaining_gap(iso, monkeypatch):
    # control for the clock-guard pin below: frozen clock, stamp 1s old -> exactly 4s of 5s
    t0 = 1_700_000_000.0
    monkeypatch.setattr(throttle.time, "time", lambda: t0)
    _, slept = _throttle_with_stamp(iso, monkeypatch, int(t0) - 1)
    assert slept == [4.0]


def test_throttle_future_stamp_never_sleeps(iso, monkeypatch):
    # X-08: a backward clock jump leaves the stamp in the future; no wait at all
    _, slept = _throttle_with_stamp(iso, monkeypatch, int(time.time()) + 3600)
    assert slept == []


def test_throttle_stamp_is_integer_epoch_text(iso, monkeypatch):
    # shared-file format: plain integer epoch seconds (foreign readers do integer math)
    cfg, _ = _throttle_with_stamp(iso, monkeypatch, 0)
    with open(cfg.send_stamp) as fh:
        text = fh.read()
    assert text.isdigit() and abs(int(text) - time.time()) < 5


def test_throttle_stamp_written_after_the_body(iso, monkeypatch):
    # the body still sees the planted stamp; the new one lands only on exit
    t0 = 1_700_000_000.0
    monkeypatch.setattr(throttle.time, "time", lambda: t0)
    seen = []

    def body(cfg):
        with open(cfg.send_stamp) as fh:
            seen.append(fh.read())

    cfg, _ = _throttle_with_stamp(iso, monkeypatch, 123, body)
    with open(cfg.send_stamp) as fh:
        assert (seen, fh.read()) == (["123"], str(int(t0)))


# ── throttle (#99 PR-2): per-pane gap, slept BEFORE the lock, re-checked under it ────────
def test_throttle_gap_is_slept_before_the_lock_is_taken(iso, monkeypatch):
    """#99 PR-2, THE FIX: the min-gap used to be slept while HOLDING the fleet's only injection
    lock, so every injection paid every other injection's 6 s (measured: 1:1 after a brief
    11.5 s, 10-fanout 70 s median / 166 s p95, verify 0.0 s). Order pinned: sleep, THEN
    acquire, then the body. Fix-revert (the sleep back under the lock) flips the first two."""
    t0 = 1_700_000_000.0
    monkeypatch.setattr(throttle.time, "time", lambda: t0)
    cfg = config.Config.from_env(dict(iso.env, CCT_SEND_THROTTLE="5"))
    os.makedirs(os.path.dirname(cfg.send_stamp), exist_ok=True)
    with open(cfg.send_stamp, "w") as fh:
        fh.write(str(int(t0) - 1))
    order = []
    real_acquire = throttle._acquire
    monkeypatch.setattr(throttle.time, "sleep", lambda s: order.append(("sleep", s)))
    monkeypatch.setattr(
        throttle, "_acquire", lambda fh, p, t: (order.append("acquire"), real_acquire(fh, p, t))
    )
    with throttle.throttle(cfg):
        order.append("body")
    assert order == [("sleep", 4.0), "acquire", "body"]


def _record_unlocks(monkeypatch, order):
    real_flock = throttle.fcntl.flock

    def flock(fh, op):
        real_flock(fh, op)
        if op & throttle.fcntl.LOCK_UN:
            order.append("unlock")

    monkeypatch.setattr(throttle.fcntl, "flock", flock)


def test_throttle_recheck_under_the_lock_paces_against_a_stamp_that_moved(iso, monkeypatch):
    """Sleeping before the lock opens a window: a rival can type into the SAME pane between our
    read and our acquire. The stamp is re-read under the lock and a stamp that MOVED buys a
    second sleep -- against THEIR time -- taken with the lock RELEASED and re-acquired after,
    so the pane contract holds under contention and THE LOCK IS NEVER HELD DURING A SLEEP
    (measured: the first cut slept this remainder under the lock and a 10-fanout with briefs in
    flight queued 8-17 s per sender on it). The unchanged-stamp control is
    test_throttle_recent_stamp_sleeps_the_remaining_gap: exactly one sleep, no release."""
    t0 = 1_700_000_000.0
    monkeypatch.setattr(throttle.time, "time", lambda: t0)
    cfg = config.Config.from_env(dict(iso.env, CCT_SEND_THROTTLE="5"))
    os.makedirs(os.path.dirname(cfg.send_stamp), exist_ok=True)
    with open(cfg.send_stamp, "w") as fh:
        fh.write(str(int(t0) - 4))  # 1 s of our gap left
    order = []
    monkeypatch.setattr(throttle.time, "sleep", lambda s: order.append(("sleep", s)))
    _record_unlocks(monkeypatch, order)
    real_acquire = throttle._acquire
    rival = [str(int(t0) - 2)]  # the rival stamps 2 s ago, ONCE, while we slept

    def acquire_after_a_rival_typed(fh, p, t):
        real_acquire(fh, p, t)
        order.append("acquire")
        if rival:
            with open(cfg.send_stamp, "w") as sf:
                sf.write(rival.pop())

    monkeypatch.setattr(throttle, "_acquire", acquire_after_a_rival_typed)
    with throttle.throttle(cfg):
        order.append("body")
    # ours; acquire; the stamp moved -> RELEASE, the remainder of THEIR gap outside the lock,
    # acquire again; body; release
    assert order == [
        ("sleep", 1.0),
        "acquire",
        "unlock",
        ("sleep", 3.0),
        "acquire",
        "body",
        "unlock",
    ]


def test_throttle_recheck_ignores_a_moved_stamp_whose_gap_has_elapsed(iso, monkeypatch):
    """The other arm of the re-check: the stamp changed under us but the rival's gap is already
    over (it moved to a time older than the gap, e.g. a stamp appearing where there was none),
    so there is nothing to wait for and the lock is NOT bounced -- one acquire, no sleep."""
    t0 = 1_700_000_000.0
    monkeypatch.setattr(throttle.time, "time", lambda: t0)
    cfg = config.Config.from_env(dict(iso.env, CCT_SEND_THROTTLE="5"))
    order = []
    monkeypatch.setattr(throttle.time, "sleep", lambda s: order.append(("sleep", s)))
    _record_unlocks(monkeypatch, order)
    real_acquire = throttle._acquire

    def acquire_after_a_stale_rival(fh, p, t):
        real_acquire(fh, p, t)
        order.append("acquire")
        os.makedirs(os.path.dirname(cfg.send_stamp), exist_ok=True)
        with open(cfg.send_stamp, "w") as sf:
            sf.write(str(int(t0) - 9))  # moved (there was no stamp), but 9 s > the 5 s gap

    monkeypatch.setattr(throttle, "_acquire", acquire_after_a_stale_rival)
    with throttle.throttle(cfg):
        order.append("body")
    assert order == ["acquire", "body", "unlock"]


def test_throttle_paces_per_pane_not_across_panes(iso, monkeypatch):
    """Different panes never pay each other's gap (that WAS the fanout cost); the same pane is
    still paced. target=None keeps the legacy global stamp (the C7 shared path), and a pane
    send leaves that global stamp alone. The stamp dir lives under CCT_DIR (sandboxed)."""
    t0 = 1_700_000_000.5
    monkeypatch.setattr(throttle.time, "time", lambda: t0)
    cfg = config.Config.from_env(dict(iso.env, CCT_SEND_THROTTLE="5"))
    slept = []
    monkeypatch.setattr(throttle.time, "sleep", slept.append)
    a, b = iso.name("pane-a"), iso.name("pane-b")
    assert cfg.send_stamp_dir.startswith(iso.cct_dir + os.sep)
    assert throttle.stamp_path(cfg, a) == os.path.join(cfg.send_stamp_dir, f"{a}.last")
    assert throttle.stamp_path(cfg, None) == cfg.send_stamp
    with throttle.throttle(cfg, target=a):
        pass
    with open(throttle.stamp_path(cfg, a)) as fh:
        assert fh.read() == str(int(t0))  # integer epoch text, as the global one
    with throttle.throttle(cfg, target=b):
        pass
    assert slept == []  # b owes a nothing
    with throttle.throttle(cfg, target=a):
        pass
    assert slept == [4.5]  # the same pane is still paced
    assert not os.path.exists(cfg.send_stamp)  # pane sends never touch the global stamp


def test_throttle_call_sites_name_their_pane():
    """#99 PR-2, THE CONTRACT AT EVERY CALL SITE: a per-pane gap only pays off if each injection
    says which pane it types into. Every `throttle(...)` call in cct/ passes `target=name|target`
    (paced against THAT pane, stamping it) or `gap=False` (lock only: a keystroke that is not a
    message) AND a `gap=False` site says why in a `# lock-only: <why>` comment on the line above
    it. The structure is the contract; there is no hand-kept list of sites, so a new compliant site
    (G1: the reaper's kill re-check was one) never fails here, and one back on the bare global
    stamp does."""
    sites = {}
    for path in sorted(glob.glob(os.path.join(os.path.dirname(cct.__file__), "*.py"))):
        with open(path) as fh:
            src = fh.read()
        lines = src.splitlines()
        for node in ast.walk(ast.parse(src)):
            if isinstance(node, ast.Call) and ast.unparse(node.func) == "throttle":
                kws = {k.arg: ast.unparse(k.value) for k in node.keywords}
                sites[(os.path.basename(path), node.lineno)] = (
                    kws,
                    "\n".join(lines[node.lineno - 3 : node.lineno]),
                )
    assert len(sites) >= 8, "the scan found almost no throttle sites: did the walk break?"
    for site, (kws, line) in sites.items():
        lock_only = kws.get("gap") == "False"
        assert lock_only or kws.get("target") in ("name", "target"), (site, kws)
        assert not lock_only or "# lock-only:" in line, (site, "a gap=False site must say why")


# ── registry / broadcast small guards ───────────────────────────────────────
def test_all_agent_names_missing_root_is_empty(iso):
    env = dict(iso.env, CCT_ROOT=os.path.join(iso.state_dir, "no-such-agent-root"))
    cfg = config.Config.from_env(env)
    assert registry.all_agent_names(cfg) == set()  # os.listdir OSError -> {} (lines 56-57)


def test_broadcast_empty_message_refused(iso):
    with pytest.raises(CctError, match="broadcast: empty message"):
        broadcast.broadcast(iso.cfg, World(iso.cfg), "   ")  # blank -> usage (line 89)


def test_broadcast_fleet_filter_skips_nonmatching(iso):
    # _resolve_targets with a fleet filter skips a mapping whose fleet differs (the
    # `if fleet and m.get("fleet") != fleet: continue` branch).
    from cct.broadcast import _resolve_targets

    mapping.upsert(iso.cfg, iso.name("inf"), uuid="", cwd=iso.agent_root, fleet="teamA")
    mapping.upsert(iso.cfg, iso.name("outf"), uuid="", cwd=iso.agent_root, fleet="teamB")
    live, dormant = _resolve_targets(iso.cfg, World(iso.cfg), fleet="teamA")
    assert iso.name("inf") in dormant and iso.name("outf") not in dormant  # teamB skipped


def test_tag_dormant_session_skips_cosmetic(iso):
    # A successful +tag on a DORMANT session (no live tmux) skips the @tags cosmetic
    # set-option (tags.py `if world.tmux.has_session(name)` false edge) and still prints.
    name = iso.name("dorm")
    mapping.upsert(iso.cfg, name, uuid="", cwd=iso.agent_root)
    rc = tags.tag(iso.cfg, World(iso.cfg), name, ["+alpha"])  # no live session
    assert rc == 0
    assert "alpha" in (mapping.load(iso.cfg, name).get("tags") or [])


# ── registry: heal_from_mapping + fleet_agents + all_agent_names edges ───────
def _write_registry(iso, repo, agents):
    import json

    p = registry.path(iso.cfg, repo)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w") as fh:
        json.dump({"version": 4, "project": repo, "agents": agents}, fh)


def test_all_agent_names_add_skip_and_falsy_repo(iso):
    _write_registry(iso, "repoA", {"k1": {"session_id": "s1"}, "k2": {"name": "real-dev"}})
    # a repo whose registry is corrupt -> load() falsy -> the `if not d: continue`
    pc = registry.path(iso.cfg, "corruptrepo")
    os.makedirs(os.path.dirname(pc), exist_ok=True)
    with open(pc, "w") as fh:
        fh.write("{ not json")
    assert registry.all_agent_names(iso.cfg) == {
        "real-dev"
    }  # named added, nameless+corrupt skipped


def test_heal_from_mapping_no_mapping_and_corrupt_and_no_match(iso):
    # no mapping -> [] ; corrupt registry skipped ; a registry with no matching name.
    assert registry.heal_from_mapping(iso.cfg, iso.name("nomap")) == []  # no mapping
    name = iso.name("healme")
    mapping.upsert(iso.cfg, name, uuid="u-real", cwd=iso.agent_root)
    p = registry.path(iso.cfg, "corruptrepo")
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w") as fh:
        fh.write("{ not json")  # corrupt -> 155 continue
    _write_registry(iso, "otherrepo", {"x": {"name": "someone-else"}})  # no match -> 164
    assert registry.heal_from_mapping(iso.cfg, name) == []  # nothing healed


def test_heal_from_mapping_entry_already_correct(iso):
    # entry's session_id already AGREES with the mapping uuid (both empty here, an
    # unmapped session) -> neither contradicts nor phantom -> heal is skipped (174).
    # Empty uuids make this deterministic: no transcript-find dependency.
    name = iso.name("aligned")
    mapping.upsert(iso.cfg, name, uuid="", cwd=iso.agent_root)  # true_uuid == ""
    _write_registry(iso, "repoC", {name: {"name": name, "session_id": ""}})  # reg_uuid == ""
    assert registry.heal_from_mapping(iso.cfg, name) == []  # aligned ("" == "") -> no heal


def test_fleet_agents_repo_and_cross_repo_union(iso):
    # a repo registry (repo_has True) plus a DIFFERENT repo carrying a same-fleet
    # agent (204->203 cross-repo scan) and a non-matching agent (204 false edge).
    _write_registry(iso, "myrepo", {"a": {"name": "a-dev", "session_id": "sa", "fleet": "myrepo"}})
    _write_registry(
        iso,
        "elsewhere",
        {
            "b": {"name": "b-dev", "session_id": "sb", "fleet": "myrepo"},  # matches -> unioned
            "c": {"name": "c-dev", "session_id": "sc", "fleet": "other"},  # 204 false -> skipped
            # SAME session_id as a-dev -> the dedup `if key in seen: continue` skip
            "a2": {"name": "a-dev", "session_id": "sa", "fleet": "myrepo"},
        },
    )
    agents, repo_has = registry.fleet_agents(iso.cfg, "myrepo")
    names_out = [e.get("name") for e in agents]
    assert repo_has is True
    assert sorted(names_out) == ["a-dev", "b-dev"]  # 'a-dev' deduped, c-dev (other fleet) skipped


def test_fleet_agents_target_repo_absent(iso):
    # the target fleet has NO repo registry of its own (repo_has False), but a
    # cross-repo agent carries the fleet tag (fleet_agents `if os.path.exists` false).
    _write_registry(
        iso, "somewhere", {"z": {"name": "z-dev", "session_id": "sz", "fleet": "ghostfleet"}}
    )
    agents, repo_has = registry.fleet_agents(iso.cfg, "ghostfleet")
    assert repo_has is False
    assert [e.get("name") for e in agents] == ["z-dev"]


def test_fleet_agents_corrupt_registries_skipped(iso):
    # a corrupt TARGET repo registry (196->199 isinstance-false) AND a corrupt
    # cross-repo registry (202 continue) are both skipped, not crashed on.
    for repo in ("corrupt-target", "corrupt-other"):
        p = registry.path(iso.cfg, repo)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as fh:
            fh.write("[]")  # valid JSON, not a dict
    agents, repo_has = registry.fleet_agents(iso.cfg, "corrupt-target")
    assert repo_has is False and agents == []


def test_heal_toctou_registry_corrupt_under_lock(iso, monkeypatch):
    # registry:174 — the registry passes the OUTER isinstance(dict) check, then
    # becomes non-dict by the locked RE-READ (a TOCTOU race) -> the inside-lock
    # `continue`. Simulated by making the 2nd read_json return a non-dict.
    name = iso.name("toctou")
    mapping.upsert(iso.cfg, name, uuid="real-uuid", cwd=iso.agent_root)
    _write_registry(iso, "repoT", {"k": {"name": name, "session_id": "old-uuid"}})  # contradicts
    real_read = registry.read_json
    calls = {"n": 0}

    def flaky(path, *a, **k):
        calls["n"] += 1
        return real_read(path, *a, **k) if calls["n"] == 1 else "corrupted-mid-flight"

    monkeypatch.setattr(registry, "read_json", flaky)
    assert registry.heal_from_mapping(iso.cfg, name) == []  # re-read non-dict -> skip, no heal


def test_registry_upsert_carries_tags(iso):
    # upsert with tags takes the `if merged_tags:` true edge (line 132).
    entry = registry.upsert(iso.cfg, "tagrepo", "tagged-dev", session_id="st", tags=["red", "blue"])
    assert entry["tags"] == ["red", "blue"]


# ── OWN: uuid_owner is one tolerant pass; heal shares one registry index per sweep ──────
def test_own_01_uuid_owner_never_refuses_a_newer_record_and_still_finds_the_owner(iso):
    """`load()` forward-refuses a record written by a newer cct; uuid_owner used to call it per
    name, so ONE such record anywhere raised out of every upsert carrying a uuid and nothing
    could spawn or resume. A uniqueness check reads raw records: the newer record still OWNS
    its uuid (so a thief is refused), and a different uuid is simply free."""
    cfg = iso.cfg
    cfg.ensure_dirs()
    future = iso.name("from-the-future")
    iso.write_mapping(future, uuid="u-future", schema=99)  # newer than this cct understands
    assert mapping.uuid_owner(cfg, "u-future") == future  # owned, not a refusal
    assert mapping.uuid_owner(cfg, "u-other") is None
    assert mapping.uuid_owner(cfg, "") is None
    # the guard still bites: nobody may claim the future record's uuid ...
    with pytest.raises(CctError, match="already mapped"):
        mapping.upsert(cfg, iso.name("thief"), cwd=iso.agent_root, uuid="u-future")
    # ... and an unrelated spawn is no longer collateral damage
    mapping.upsert(cfg, iso.name("bystander"), cwd=iso.agent_root, uuid="u-fresh")
    assert mapping.uuid_owner(cfg, "u-fresh", exclude=iso.name("bystander")) is None


def test_own_02_uuid_owner_reads_the_v2_store_once_and_the_mirrors_once(iso, monkeypatch):
    cfg = iso.cfg
    cfg.ensure_dirs()
    for i in range(5):
        mapping.upsert(cfg, iso.name(f"n{i}"), cwd=iso.agent_root, uuid=f"u{i}")
    loads = []
    monkeypatch.setattr(mapping, "load", lambda *a, **k: loads.append(a) or {})
    assert mapping.uuid_owner(cfg, "u3") == iso.name("n3")
    assert loads == []  # never through the refusing, 3-reads-per-name loader
    # exclude applies to the v2 pass too
    assert mapping.uuid_owner(cfg, "u3", exclude=iso.name("n3")) is None
    # v2 disabled: the legacy mirrors alone answer, in sorted order
    monkeypatch.setattr("cct.ids.enabled", lambda cfg: False)
    assert mapping.uuid_owner(cfg, "u4") == iso.name("n4")


def test_own_03_heal_uses_a_shared_index_and_reads_each_registry_once(iso, monkeypatch):
    name = iso.name("indexed")
    mapping.upsert(iso.cfg, name, uuid="", cwd=iso.agent_root)
    _write_registry(iso, "r1", {"k": {"name": name, "session_id": ""}})
    _write_registry(iso, "r2", {"k": {"tmux": name, "session_id": ""}, "k2": {"name": name}})
    _write_registry(iso, "r3", {"k": {"name": "other"}, "bad": "not-a-dict"})
    idx = registry.registry_index(iso.cfg)
    assert sorted(idx) == sorted([name, "other"])
    assert sorted(reg for reg, _k, _e in idx[name]) == sorted(
        [registry.path(iso.cfg, "r1"), registry.path(iso.cfg, "r2"), registry.path(iso.cfg, "r2")]
    )
    reads = []
    real = registry.read_json
    monkeypatch.setattr(
        registry, "read_json", lambda p, *a, **k: reads.append(p) or real(p, *a, **k)
    )
    assert registry.heal_from_mapping(iso.cfg, name, index=idx) == []  # aligned: nothing to heal
    assert reads == []  # with an index, an aligned heal opens NO registry at all
    # a contradiction heals r2 exactly once although the index names it twice (the new uuid
    # has a transcript, so the healed entries are not phantoms on the next pass)
    iso.seed_transcript(iso.agent_root, uuid="u-true")
    mapping.set_fields(iso.cfg, name, uuid="u-true")
    healed = registry.heal_from_mapping(iso.cfg, name, index=registry.registry_index(iso.cfg))
    assert sorted(healed) == sorted([registry.path(iso.cfg, "r1"), registry.path(iso.cfg, "r2")])
    assert healed.count(registry.path(iso.cfg, "r2")) == 1
    # r2 carried TWO entries for the agent: one per pass is healed (the first-match rule the
    # per-registry loop always had), so the next pass -- without an index, building its own --
    # heals r2 once more, and the pass after that finds everything aligned.
    assert registry.heal_from_mapping(iso.cfg, name) == [registry.path(iso.cfg, "r2")]
    assert registry.heal_from_mapping(iso.cfg, name) == []


def test_engine_mcp_config_is_appended_for_claude_and_refused_elsewhere():
    """#101 Unit B: `--mcp-config` rides launch AND resume on claude; agy refuses, never drops."""
    cfg = config.Config.from_env({"CCT_PROFILE": os.devnull})
    claude, codex = engines.ENGINES["claude"], engines.ENGINES["codex"]
    assert claude.launch_argv(cfg, mcp_config="/x/cct.json")[-2:] == ["--mcp-config", "/x/cct.json"]
    assert claude.resume_argv(cfg, session_id="u", mcp_config="/x/cct.json")[-2:] == [
        "--mcp-config",
        "/x/cct.json",
    ]
    assert "--mcp-config" not in claude.launch_argv(cfg)
    agy = engines.ENGINES["agy"]
    for call in (
        lambda: agy.launch_argv(cfg, mcp_config="/x/cct.json"),
        lambda: agy.resume_argv(cfg, session_id="u", mcp_config="/x/cct.json"),
    ):
        with pytest.raises(CctError, match="claude and codex engines only"):
            call()
    assert codex.launch_argv(cfg) == ["codex"]  # no flag, no refusal


# ── throttle: the per-target FIFO ticket (M18) ──────────────────────────────
def _qcfg(iso, tmp_path, **kw):
    cfg = config.Config.from_env(dict(iso.env))
    return dataclasses.replace(cfg, send_stamp_dir=str(tmp_path / "stamps"), **kw)


def _clears_within(ticket, seconds):
    """True if ticket.wait() returns within `seconds` (a wedged wait must fail, not hang)."""
    t = threading.Thread(target=ticket.wait, daemon=True)
    t.start()
    t.join(seconds)
    return not t.is_alive()


def _plant(cfg, target, num, pid, age=0.0):
    qdir = os.path.join(cfg.send_stamp_dir, f"{target}.q")
    os.makedirs(qdir, exist_ok=True)
    path = os.path.join(qdir, f"{num:020d}-{pid}")
    open(path, "w").close()
    if age:
        old = time.time() - age
        os.utime(path, (old, old))
    return path


def test_the_send_throttle_defaults_to_off_and_the_env_still_sets_it(iso):
    env = {k: v for k, v in iso.env.items() if k != "CCT_SEND_THROTTLE"}
    assert config.Config.from_env(env).send_throttle == 0.0
    assert config.Config.from_env(dict(env, CCT_SEND_THROTTLE="2.5")).send_throttle == 2.5
    # the dataclass default is the second site of the default
    assert config.Config.__dataclass_fields__["send_throttle"].default == 0.0


def test_a_ticket_waits_for_every_earlier_live_ticket_and_only_those(iso, tmp_path):
    cfg = _qcfg(iso, tmp_path)
    first = throttle.take_ticket(cfg, "pane")
    second = throttle.take_ticket(cfg, "pane")
    other = throttle.take_ticket(cfg, "elsewhere")
    assert _clears_within(first, 3)  # nobody ahead of the oldest
    assert _clears_within(other, 3)  # another target's queue is a different directory
    done = []
    t = threading.Thread(target=lambda: (second.wait(), done.append(1)), daemon=True)
    t.start()
    time.sleep(0.15)
    assert not done  # held back by `first`
    first.release()
    t.join(5)
    assert done == [1]
    second.release()
    second.release()  # idempotent
    other.release()


def test_a_dead_senders_ticket_never_blocks_and_is_swept(iso, tmp_path):
    cfg = _qcfg(iso, tmp_path)
    gone = subprocess.Popen(["true"])
    gone.wait()
    dead = _plant(cfg, "pane", 0, gone.pid)
    mine = throttle.take_ticket(cfg, "pane")
    assert _clears_within(mine, 3)
    assert not os.path.exists(dead)
    mine.release()


def test_an_expired_ticket_of_a_live_pid_is_ignored(iso, tmp_path):
    cfg = _qcfg(iso, tmp_path, send_lock_timeout=5.0)
    old = _plant(cfg, "pane", 0, os.getpid(), age=3600)  # an hour old; the pid is alive
    mine = throttle.take_ticket(cfg, "pane")
    assert _clears_within(mine, 3)
    assert not os.path.exists(old)
    mine.release()


def test_a_stray_file_in_the_queue_dir_is_neither_waited_on_nor_deleted(iso, tmp_path):
    cfg = _qcfg(iso, tmp_path)
    os.makedirs(os.path.join(cfg.send_stamp_dir, "pane.q"))
    stray = os.path.join(cfg.send_stamp_dir, "pane.q", "!notes")  # sorts BEFORE every ticket
    open(stray, "w").close()
    mine = throttle.take_ticket(cfg, "pane")
    mine.wait()
    assert os.path.exists(stray)
    mine.release()


def test_a_ticket_older_than_the_lock_timeout_stops_blocking_a_live_queue(iso, tmp_path):
    """Aging is driven by the TICKET'S mtime, not by sleeping: the old form (0.3 s of patience and
    `0.25 < elapsed < 3`) failed whenever taking the two tickets ate the 0.3 s (a gate under
    load / coverage), because `ahead` had already expired before `wait` began."""
    cfg = _qcfg(iso, tmp_path, send_lock_timeout=30.0)
    ahead = throttle.take_ticket(cfg, "pane")  # alive, patience 30 s behind it
    mine = throttle.take_ticket(cfg, "pane")
    done = threading.Event()
    threading.Thread(target=lambda: (mine.wait(), done.set()), daemon=True).start()
    assert not done.wait(0.5)  # a fresh ticket ahead blocks us
    assert os.path.exists(ahead.path)
    old = time.time() - 60
    os.utime(ahead.path, (old, old))  # it stopped touching its place: older than the timeout
    assert done.wait(10)  # now we are served
    assert not os.path.exists(ahead.path)
    mine.release()


def test_same_instant_takers_get_distinct_consecutive_numbers_and_are_served_in_order(
    iso, tmp_path
):
    cfg = _qcfg(iso, tmp_path)
    n = 12
    gate = threading.Barrier(n)
    tickets = []
    lock = threading.Lock()

    def taker():
        gate.wait()  # every thread leaves the line at the same instant
        t = throttle.take_ticket(cfg, "pane")
        with lock:
            tickets.append(t)

    threads = [threading.Thread(target=taker) for _ in range(n)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(10)
    numbers = sorted(int(os.path.basename(t.path).split("-")[0]) for t in tickets)
    assert numbers == list(range(1, n + 1))  # a counter, not a clock: no ties, no gaps
    served = []
    for t in sorted(tickets, key=lambda t: t.path):
        t.wait()  # the head is always free, so this never blocks...
        served.append(t.path)
        t.release()  # ...and releasing it frees the next, in number order
    assert served == sorted(served)


def test_a_garbage_counter_file_restarts_the_numbering(iso, tmp_path):
    cfg = _qcfg(iso, tmp_path)
    qdir = os.path.join(cfg.send_stamp_dir, "pane.q")
    os.makedirs(qdir)
    with open(os.path.join(qdir, "next"), "w") as fh:
        fh.write("not-a-number")
    ticket = throttle.take_ticket(cfg, "pane")
    assert os.path.basename(ticket.path).startswith(f"{1:020d}-")
    ticket.release()


def test_an_unwritable_ticket_dir_degrades_to_no_ordering(iso, tmp_path):
    cfg = _qcfg(iso, tmp_path)
    open(cfg.send_stamp_dir, "w").close()  # a FILE where the directory should be
    ticket = throttle.take_ticket(cfg, "pane")
    ticket.wait()  # listdir fails -> nobody ahead
    ticket.release()


def test_a_pid_we_may_not_signal_still_counts_as_alive(monkeypatch):
    def deny(pid, sig):
        raise PermissionError

    monkeypatch.setattr(throttle.os, "kill", deny)
    assert throttle._pid_alive(1) is True


def test_a_ticket_whose_file_is_gone_waits_for_nobody_and_a_vanished_file_has_no_age(iso, tmp_path):
    cfg = _qcfg(iso, tmp_path)
    gone = subprocess.Popen(["true"])
    gone.wait()
    _plant(cfg, "pane", 0, gone.pid)
    mine = throttle.take_ticket(cfg, "pane")
    mine.release()  # swept from under its sender (expiry by a rival)
    mine.wait()  # only a dead sender is listed: nobody ahead
    assert throttle._age(str(tmp_path / "no-such-ticket")) == 0.0


def test_codex_resume_by_id_never_stops_at_the_cwd_prompt():
    cfg = config.Config.from_env({"CCT_PROFILE": os.devnull})
    argv = engines.ENGINES["codex"].resume_argv(cfg, session_id="u")
    assert argv[-4:] == ["-c", "tui.resume_cwd=current", "resume", "u"]
    assert "tui.resume_cwd=current" not in engines.ENGINES["codex"].resume_argv(cfg)  # --last


def test_revive_serialised_returns_the_mapping_when_a_rival_already_woke_it(iso):
    from types import SimpleNamespace

    from cct import messaging

    world = SimpleNamespace(has_live=lambda n: True, mapping=lambda n: {"uuid": "fresh"})
    assert messaging._revive_serialised(iso.cfg, world, "rv-x", {"uuid": "old"}) == {
        "uuid": "fresh"
    }
    world2 = SimpleNamespace(has_live=lambda n: True, mapping=lambda n: None)
    assert messaging._revive_serialised(iso.cfg, world2, "rv-x", {"uuid": "old"}) == {"uuid": "old"}


def test_throttle_defer_unlocked_runs_after_the_lock_is_released(iso):
    """H5: an alert sent under the global send lock waited 300 s on the lock it held."""
    import fcntl

    from cct import throttle as th

    seen = []

    def probe():
        fh = open(iso.cfg.send_lock, "a")
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)  # raises if the lock is still held
            seen.append("lock-free")
        finally:
            fh.close()

    with th.throttle(iso.cfg, gap=False):
        th.defer_unlocked(probe)
        assert seen == []  # not run while the lock is held
    assert seen == ["lock-free"]
    th.defer_unlocked(lambda: seen.append("now"))  # outside a lock: immediately
    assert seen[-1] == "now"
